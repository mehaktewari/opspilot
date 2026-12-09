"""Connect GitHub (Step 21): an admin signs in with GitHub, picks repositories, and maps each one to
the services it deploys. OpsPilot keeps its own clone of each repository and fixes bad deploys there,
either by opening a pull request or by pushing to the default branch (chosen per repository).

  1. Admin presses "Connect GitHub" -> GitHub's consent page (OAuth App, scope `repo`), with a random
     `state` tied to this browser by a cookie, and PKCE.
  2. GitHub sends the browser back with a one-time code; OpsPilot swaps it for a token over HTTPS
     and stores the token encrypted (secretbox.py). The token never reaches the browser or the log.
  3. Git talks to GitHub with the token in an HTTP header given through the environment, so it is
     never written into a URL, a command line or .git/config.

Settings (.env): GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET, OPSPILOT_URL (callback address),
OPSPILOT_WORKDIR (where the clones live, default ./opspilot-repos).
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import google

CALLBACK = "/auth/github/callback"
COOKIE = "opspilot_gh"
SCOPE = "repo read:user"
REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
SERVICE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
MODES = ("pr", "push")
LOCAL_BRANCH = "main"


class GitHubConfigError(ValueError):
    pass


class GitHubError(Exception):
    """Something the admin should be told, in plain words."""


@dataclass(frozen=True)
class GitHubSettings:
    client_id: str
    client_secret: str
    base_url: str = "http://localhost:8080"
    workdir: Path = Path("opspilot-repos")
    web_url: str = "https://github.com"
    api_url: str = "https://api.github.com"
    git_url: str = "https://github.com/{repo}.git"   # tests point this at local bare repositories

    @property
    def redirect_uri(self) -> str:
        return self.base_url + CALLBACK

    @classmethod
    def from_env(cls, env: dict | None = None) -> "GitHubSettings | None":
        env = os.environ if env is None else env
        get = lambda k: (env.get(k) or "").strip()   # noqa: E731
        cid, secret = get("GITHUB_CLIENT_ID"), get("GITHUB_CLIENT_SECRET")
        if not cid and not secret:
            return None
        if not (cid and secret):
            raise GitHubConfigError("set both GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET")
        if not re.fullmatch(r"[A-Za-z0-9._-]{8,64}", cid):
            raise GitHubConfigError("GITHUB_CLIENT_ID does not look like a GitHub OAuth App client ID")
        base = (get("OPSPILOT_URL") or "http://localhost:8080").rstrip("/")
        if not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d{1,5})?(/[A-Za-z0-9._~/-]*)?", base):
            raise GitHubConfigError("OPSPILOT_URL must be a plain address like http://localhost:8080")
        return cls(cid, secret, base, Path(get("OPSPILOT_WORKDIR") or "opspilot-repos").expanduser().resolve())


# ---------- OAuth ----------
def login_url(s: GitHubSettings, flow: dict) -> str:
    q = {"client_id": s.client_id, "redirect_uri": s.redirect_uri, "scope": SCOPE, "state": flow["state"],
         "allow_signup": "false", "code_challenge": google.challenge(flow["verifier"]),
         "code_challenge_method": "S256"}
    return f"{s.web_url}/login/oauth/authorize?" + urllib.parse.urlencode(q)


Transport = Callable[[str, str, dict | None, dict], tuple[int, dict | list]]


def _http(method: str, url: str, body: dict | None, headers: dict) -> tuple[int, dict | list]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Accept": "application/json", "User-Agent": "OpsPilot", **headers,
        **({"Content-Type": "application/json"} if data else {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:   # noqa: S310 (fixed https URLs)
            raw = r.read(5_000_000)
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read(100_000) or b"{}")
        except ValueError:
            return e.code, {}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise GitHubError("Could not reach GitHub. Check the internet connection and try again.") from None


def exchange(s: GitHubSettings, code: str, verifier: str, transport: Transport | None = None) -> dict:
    """Swap the one-time code for an access token. Returns {"token", "scopes"}."""
    status, body = (transport or _http)("POST", f"{s.web_url}/login/oauth/access_token", {
        "client_id": s.client_id, "client_secret": s.client_secret, "code": code,
        "redirect_uri": s.redirect_uri, "code_verifier": verifier}, {})
    if status != 200 or not isinstance(body, dict) or not isinstance(body.get("access_token"), str):
        err = body.get("error") if isinstance(body, dict) else None
        raise GitHubError(f"GitHub refused the connection ({err or f'HTTP {status}'}). Try again.")
    scopes = {x.strip() for x in str(body.get("scope") or "").split(",") if x.strip()}
    if "repo" not in scopes:
        raise GitHubError("GitHub did not grant access to repositories. Connect again and allow it.")
    return {"token": body["access_token"], "scopes": sorted(scopes)}


class GitHubAPI:
    """The few REST calls OpsPilot needs, with the token in the Authorization header."""

    def __init__(self, s: GitHubSettings, token: str, transport: Transport | None = None):
        self.s, self.token, self.transport = s, token, transport or _http

    def _call(self, method: str, path: str, body: dict | None = None) -> dict | list:
        status, data = self.transport(method, self.s.api_url + path, body, {
            "Authorization": f"Bearer {self.token}", "X-GitHub-Api-Version": "2022-11-28",
            "Accept": "application/vnd.github+json"})
        if status == 401:
            raise GitHubError("GitHub no longer accepts OpsPilot's token. An admin should connect GitHub again.")
        if status == 403 or status == 429:
            raise GitHubError("GitHub said no (rate limit or missing permission). Try again in a minute.")
        if status == 404:
            raise GitHubError("GitHub could not find that repository, or the connected account cannot see it.")
        if status >= 300:
            msg = data.get("message") if isinstance(data, dict) else None
            raise GitHubError(f"GitHub returned an error: {msg or f'HTTP {status}'}")
        return data

    def me(self) -> dict:
        u = self._call("GET", "/user")
        return {"login": str(u.get("login", "")), "name": str(u.get("name") or u.get("login") or "")}

    def repos(self, pages: int = 3) -> list[dict]:
        """Repositories the connected account can push to, most recently pushed first."""
        out: list[dict] = []
        for page in range(1, pages + 1):
            batch = self._call("GET", f"/user/repos?per_page=100&sort=pushed&page={page}")
            if not isinstance(batch, list):
                break
            out += [summary(r) for r in batch if isinstance(r, dict) and (r.get("permissions") or {}).get("push")]
            if len(batch) < 100:
                break
        return [r for r in out if REPO_NAME.match(r["full_name"])]

    def repo(self, full_name: str) -> dict:
        return summary(self._call("GET", f"/repos/{full_name}"))

    def open_pr(self, full_name: str, head: str, base: str, title: str, body: str) -> str:
        pr = self._call("POST", f"/repos/{full_name}/pulls", {"title": title, "head": head, "base": base, "body": body})
        url = pr.get("html_url") if isinstance(pr, dict) else None
        if not isinstance(url, str) or not url.startswith("https://"):
            raise GitHubError("GitHub did not return the pull request link.")
        return url

    def revoke(self) -> None:
        """Best effort: tell GitHub to forget this grant (needs the app's own credentials)."""
        basic = base64.b64encode(f"{self.s.client_id}:{self.s.client_secret}".encode()).decode()
        try:
            self.transport("DELETE", f"{self.s.api_url}/applications/{self.s.client_id}/grant",
                           {"access_token": self.token}, {"Authorization": f"Basic {basic}"})
        except GitHubError:
            pass


def summary(r: dict) -> dict:
    return {"full_name": str(r.get("full_name", "")), "private": bool(r.get("private")),
            "default_branch": str(r.get("default_branch") or "main"),
            "description": str(r.get("description") or "")[:140],
            "can_push": bool((r.get("permissions") or {}).get("push"))}


def parse_services(text: str) -> list[str]:
    """'inventory, Orders ,payments' -> ['inventory', 'orders', 'payments']. ValueError on bad names."""
    names = [t.strip().lower() for t in re.split(r"[,\s]+", text or "") if t.strip()]
    bad = [n for n in names if not SERVICE.match(n)]
    if bad:
        raise ValueError(f"not a service name: {', '.join(bad[:3])}")
    return sorted(set(names))[:50]


# ---------- git with the token ----------
def git_env(token: str) -> dict:
    """Environment for git: the token goes in an HTTP header via GIT_CONFIG_*, never in a URL or argv."""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
    env.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GIT_CONFIG_COUNT": "2",
                "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
                "GIT_CONFIG_KEY_1": "credential.helper", "GIT_CONFIG_VALUE_1": ""})
    return env


def remove_tree(path: Path) -> None:
    """Delete a clone. On Windows git marks its object files read-only, so clear that flag and retry."""
    def retry(func, target, *_):
        os.chmod(target, stat.S_IWRITE)
        func(target)
    if path.exists():
        shutil.rmtree(path, onexc=retry) if sys.version_info >= (3, 12) else shutil.rmtree(path, onerror=retry)


def clone_dir(s: GitHubSettings, full_name: str) -> Path:
    return s.workdir / full_name.replace("/", "__")


def sync(s: GitHubSettings, full_name: str, branch: str, token: str) -> Path:
    """Make OpsPilot's own clone match the remote default branch exactly. Returns its path."""
    if not REPO_NAME.match(full_name) or not re.fullmatch(r"[A-Za-z0-9._/-]{1,200}", branch) or ".." in branch:
        raise GitHubError("Unexpected repository or branch name.")
    env, path = git_env(token), clone_dir(s, full_name)
    url = s.git_url.format(repo=full_name)

    def git(*args, cwd=None, timeout=180):
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=env, timeout=timeout)
        if r.returncode != 0:
            last = ((r.stderr or r.stdout).strip().splitlines() or ["no output"])[-1][:200]
            raise GitHubError(f"git {args[0]} failed: {last.replace(token, '***')}")
        return r

    s.workdir.mkdir(parents=True, exist_ok=True)
    if not (path / ".git").is_dir():
        remove_tree(path)
        git("clone", "--quiet", "--branch", branch, "--", url, str(path), timeout=600)
    git("remote", "set-url", "origin", url, cwd=path)
    git("fetch", "--quiet", "--prune", "origin", cwd=path)
    # The local branch is always called "main", whatever GitHub's default branch is called, so the
    # safety policy (which only allows fixes on main) reads the same for every repository.
    git("checkout", "--quiet", "-B", LOCAL_BRANCH, f"origin/{branch}", cwd=path)
    git("reset", "--quiet", "--hard", f"origin/{branch}", cwd=path)
    git("clean", "--quiet", "-fdx", cwd=path)
    for user, email in (("user.name", "OpsPilot"), ("user.email", "opspilot@users.noreply.github.com")):
        subprocess.run(["git", "config", user, email], cwd=path, env=env, capture_output=True)
    return path


def branch_for(iid: int, sha: str) -> str:
    return f"opspilot/revert-{sha[:7]}-incident-{iid}-{secrets.token_hex(2)}"
