"""Connect GitHub: pick repositories, then fix a bad deploy with a pull request or a push.

GitHub's API is faked; git is real, against local bare repositories standing in for GitHub."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app import github, secretbox
from app.executor import Settings
from app.main import create_app
from app.store import Store

from .web import sign_in

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "policies" / "execute.rego"
TOKEN = "gho_FAKE_TOKEN_1234567890abcdef"
spec = importlib.util.spec_from_file_location("demo_sandbox", ROOT / "dashboard" / "demo_sandbox.py")
demo_sandbox = importlib.util.module_from_spec(spec)
spec.loader.exec_module(demo_sandbox)


def sh(*args, cwd=None) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class FakeGitHub:
    """GitHub's OAuth and REST endpoints, as much as OpsPilot uses."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict | None, dict]] = []
        self.scope = "repo,read:user"
        self.push = True
        self.prs: list[dict] = []
        self.repos = [{"full_name": "acme/deploy", "private": True, "default_branch": "main",
                       "description": "Helm charts", "permissions": {"push": True}},
                      {"full_name": "acme/website", "private": False, "default_branch": "main",
                       "description": "", "permissions": {"push": True}},
                      {"full_name": "other/readonly", "private": False, "default_branch": "main",
                       "permissions": {"push": False}}]

    def __call__(self, method, url, body, headers):
        self.calls.append((method, url, body, headers))
        path = urlparse(url).path
        authed = headers.get("Authorization") == f"Bearer {TOKEN}"
        if path == "/login/oauth/access_token":
            if body.get("code") != "gh-code":
                return 200, {"error": "bad_verification_code"}
            return 200, {"access_token": TOKEN, "scope": self.scope, "token_type": "bearer"}
        if path.startswith("/applications/"):
            return 204, {}
        if not authed:
            return 401, {"message": "Bad credentials"}
        if path == "/user":
            return 200, {"login": "mehak-bot", "name": "Mehak"}
        if path == "/user/repos":
            return 200, self.repos
        if path.startswith("/repos/") and path.endswith("/pulls") and method == "POST":
            self.prs.append({"repo": path.split("/")[2] + "/" + path.split("/")[3], **body})
            return 201, {"html_url": f"https://github.com/acme/deploy/pull/{len(self.prs)}"}
        if path.startswith("/repos/"):
            name = path[len("/repos/"):]
            r = next((r for r in self.repos if r["full_name"] == name), None)
            if not r:
                return 404, {"message": "Not Found"}
            return 200, {**r, "permissions": {"push": self.push and r["permissions"]["push"]}}
        return 404, {"message": "Not Found"}


@pytest.fixture
def world(tmp_path):
    """A 'GitHub' bare repository holding the sandbox history (with the bad commit), and the app."""
    sandbox = tmp_path / "sandbox"
    body = demo_sandbox.build(sandbox)
    remote_root = tmp_path / "github"
    (remote_root / "acme").mkdir(parents=True)
    sh("git", "clone", "-q", "--bare", str(sandbox), str(remote_root / "acme" / "deploy.git"))
    settings = github.GitHubSettings("Iv1.testclientid", "gh-secret", "https://ops.test", tmp_path / "work",
                                     git_url=(remote_root.as_uri() + "/{repo}.git"))
    fake = FakeGitHub()
    store = Store(str(tmp_path / "ops.db"))
    app = create_app(store, ROOT / "agent" / "scenarios", seed=False, llm_config=None, api_token="tok",
                     slack_settings=None, google_settings=None, github_settings=settings, github_transport=fake,
                     settings=Settings(None, False, POLICY))
    c = TestClient(app, base_url="https://ops.test")
    with c:
        yield {"c": c, "fake": fake, "body": body, "remote": remote_root / "acme" / "deploy.git",
               "settings": settings, "store": store, "tmp": tmp_path}


def connect(c, fake=None):
    csrf = c.headers["X-CSRF-Token"]
    r = c.post("/app/github/connect", data={"csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303
    q = {k: v[0] for k, v in parse_qs(urlparse(r.headers["location"]).query).items()}
    return r, q, c.get(github.CALLBACK, params={"state": q["state"], "code": "gh-code"}, follow_redirects=False)


def add(c, name="acme/deploy"):
    return c.post("/app/github/repos/add", data={"csrf": c.headers["X-CSRF-Token"], "full_name": name},
                  follow_redirects=False)


def save(c, name="acme/deploy", mode="pr", services=""):
    return c.post("/app/github/repos/save", data={"csrf": c.headers["X-CSRF-Token"], "full_name": name,
                                                  "fix_mode": mode, "services": services}, follow_redirects=False)


def incident_and_approve(c, body) -> int:
    iid = c.post("/api/incidents", json=body).json()["id"]
    assert c.post(f"/app/incidents/{iid}/approve", data={"csrf": c.headers["X-CSRF-Token"]}).status_code in (200, 303)
    return iid


def run_fix(c, iid):
    return c.post(f"/app/incidents/{iid}/execute", data={"csrf": c.headers["X-CSRF-Token"]}, follow_redirects=False)


# ---------- connecting ----------
def test_admin_connects_github(world):
    c, fake = world["c"], world["fake"]
    sign_in(c, "mehak", "admin")
    assert "Connect GitHub" in c.get("/app/github").text
    r, q, back = connect(c)
    assert r.headers["location"].startswith("https://github.com/login/oauth/authorize?")
    assert q["client_id"] == "Iv1.testclientid" and q["scope"] == "repo read:user"
    assert q["redirect_uri"] == "https://ops.test/auth/github/callback" and q["code_challenge_method"] == "S256"
    assert "gh-secret" not in r.headers["location"]
    assert back.status_code == 303 and back.headers["location"] == "/app/github"
    sent = fake.calls[0][2]
    assert sent["client_secret"] == "gh-secret" and sent["code_verifier"]
    page = c.get("/app/github").text
    assert "@mehak-bot" in page and "acme/deploy" in page and "acme/website" in page
    assert "other/readonly" not in page                                  # cannot push there
    assert TOKEN not in page
    row = world["store"].github()
    assert TOKEN not in json.dumps(row) and row["login"] == "mehak-bot"     # stored encrypted


def test_only_admins_see_or_change_github(world):
    c = world["c"]
    sign_in(c, "boss", "admin")
    sign_in(c, "riya", "approver")
    assert c.get("/app/github").status_code == 403
    assert c.post("/app/github/connect", data={"csrf": c.headers["X-CSRF-Token"]}).status_code == 403
    assert c.post("/app/github/repos/add", data={"csrf": c.headers["X-CSRF-Token"], "full_name": "acme/deploy"}).status_code == 403
    assert 'href="/app/github"' not in c.get("/app").text


def test_connect_needs_csrf_and_the_same_browser(world):
    c = world["c"]
    sign_in(c, "mehak", "admin")
    assert c.post("/app/github/connect", data={"csrf": "nope"}).status_code == 403
    r = c.post("/app/github/connect", data={"csrf": c.headers["X-CSRF-Token"]}, follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    c.cookies.delete(github.COOKIE, domain="ops.test", path="/auth/github")
    back = c.get(github.CALLBACK, params={"state": state, "code": "gh-code"})
    assert back.status_code == 400 and "another browser" in back.text and world["store"].github() is None


def test_connect_finished_by_another_admin_is_refused(world):
    c = world["c"]
    sign_in(c, "mehak", "admin")
    r = c.post("/app/github/connect", data={"csrf": c.headers["X-CSRF-Token"]}, follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    sign_in(c, "boss", "admin")
    c.cookies.set(github.COOKIE, state, domain="ops.test", path="/auth/github")
    back = c.get(github.CALLBACK, params={"state": state, "code": "gh-code"})
    assert "someone else" in back.text and world["store"].github() is None


def test_bad_code_or_missing_scope_is_refused(world):
    c, fake = world["c"], world["fake"]
    sign_in(c, "mehak", "admin")
    r = c.post("/app/github/connect", data={"csrf": c.headers["X-CSRF-Token"]}, follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    back = c.get(github.CALLBACK, params={"state": state, "code": "wrong"})
    assert "bad_verification_code" in back.text and world["store"].github() is None
    fake.scope = "read:user"
    _, _, back = connect(c)
    assert "did not grant access to repositories" in back.text and world["store"].github() is None


def test_disconnect_revokes_and_forgets(world):
    c, fake = world["c"], world["fake"]
    sign_in(c, "mehak", "admin")
    connect(c)
    c.post("/app/github/disconnect", data={"csrf": c.headers["X-CSRF-Token"]})
    assert world["store"].github() is None
    method, url, body, headers = fake.calls[-1]
    assert method == "DELETE" and url.endswith("/applications/Iv1.testclientid/grant") and body == {"access_token": TOKEN}
    assert "Connect GitHub" in c.get("/app/github").text


# ---------- repositories ----------
def test_add_clones_and_lists_the_repository(world):
    c = world["c"]
    sign_in(c, "mehak", "admin")
    connect(c)
    assert add(c).status_code == 303
    clone = github.clone_dir(world["settings"], "acme/deploy")
    assert (clone / ".git").is_dir()
    assert sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=clone) == "main"
    config = (clone / ".git" / "config").read_text()
    assert TOKEN not in config and "extraheader" not in config
    page = c.get("/app/github").text
    assert "Repositories OpsPilot fixes" in page and "Open a pull request" in page
    assert world["store"].repo("acme/deploy")["fix_mode"] == "pr"           # the safe choice by default


def test_cannot_add_what_the_account_cannot_push_to(world):
    c, fake = world["c"], world["fake"]
    sign_in(c, "mehak", "admin")
    connect(c)
    fake.push = False
    r = add(c)
    assert r.status_code == 400 and "cannot push" in r.text and world["store"].repos() == []
    for bad in ("acme", "../etc/passwd", "acme/deploy; rm -rf /", "a/b/c"):
        assert add(c, bad).status_code == 400
    assert add(c, "acme/missing").status_code == 400


def test_services_and_modes_are_checked(world):
    c = world["c"]
    sign_in(c, "mehak", "admin")
    connect(c)
    add(c)
    store = world["store"]
    store.add_repo("acme/website", "main", False, "mehak")
    assert save(c, services="Inventory, orders").status_code == 303
    assert store.repo("acme/deploy")["services"] == ["inventory", "orders"]
    r = save(c, "acme/website", services="orders")
    assert r.status_code == 400 and "already belongs to acme/deploy" in r.text
    assert save(c, services="bad name!").status_code == 400
    assert save(c, mode="force-push").status_code == 400
    assert store.repo("acme/deploy")["fix_mode"] == "pr"


def test_remove_deletes_only_our_copy(world):
    c = world["c"]
    sign_in(c, "mehak", "admin")
    connect(c)
    add(c)
    c.post("/app/github/repos/remove", data={"csrf": c.headers["X-CSRF-Token"], "full_name": "acme/deploy"})
    assert world["store"].repos() == []
    assert not github.clone_dir(world["settings"], "acme/deploy").exists()
    assert world["remote"].is_dir()


# ---------- fixing a bad deploy ----------
def test_fix_opens_a_pull_request_and_leaves_main_alone(world):
    c, fake, remote = world["c"], world["fake"], world["remote"]
    sign_in(c, "mehak", "admin")
    connect(c)
    add(c)
    main_before = sh("git", "rev-parse", "main", cwd=remote)
    iid = incident_and_approve(c, world["body"])
    page = c.get(f"/app/incidents/{iid}").text
    assert "acme/deploy" in page and "open a pull request" in page
    r = run_fix(c, iid)
    assert r.status_code in (200, 303), r.text
    got = c.get(f"/api/incidents/{iid}").json()
    assert got["status"] == "fixed", got["audit"][-1]
    note = got["audit"][-1]["note"]
    assert "opened a pull request: https://github.com/acme/deploy/pull/1" in note
    assert sh("git", "rev-parse", "main", cwd=remote) == main_before          # untouched
    pr = fake.prs[0]
    assert pr["repo"] == "acme/deploy" and pr["base"] == "main" and pr["head"].startswith("opspilot/revert-")
    assert f"#{iid}" in pr["title"] and "Approved by: mehak" in pr["body"]
    branch_tip = sh("git", "show", f"{pr['head']}:{demo_sandbox.VALUES}", cwd=remote)
    assert 'BUGGY: "false"' in branch_tip                                     # the revert is on the branch
    clone = github.clone_dir(world["settings"], "acme/deploy")
    assert sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=clone) == "main"


def test_fix_can_push_straight_to_the_default_branch(world):
    c, remote = world["c"], world["remote"]
    sign_in(c, "mehak", "admin")
    connect(c)
    add(c)
    save(c, mode="push")
    iid = incident_and_approve(c, world["body"])
    run_fix(c, iid)
    got = c.get(f"/api/incidents/{iid}").json()
    assert got["status"] == "fixed" and "pushed to acme/deploy" in got["audit"][-1]["note"]
    assert 'BUGGY: "false"' in sh("git", "show", f"main:{demo_sandbox.VALUES}", cwd=remote)
    assert "OpsPilot incident" in sh("git", "log", "-1", "--format=%B", "main", cwd=remote)
    assert not world["fake"].prs


def test_the_safety_policy_still_decides(world):
    c, remote = world["c"], world["remote"]
    sign_in(c, "mehak", "admin")
    connect(c)
    add(c)
    save(c, mode="push")
    iid = c.post("/api/incidents", json=world["body"]).json()["id"]      # not approved
    run_fix(c, iid)
    assert c.get(f"/api/incidents/{iid}").json()["status"] == "open"
    assert 'BUGGY: "true"' in sh("git", "show", f"main:{demo_sandbox.VALUES}", cwd=remote)


def test_services_pick_the_repository(world):
    c = world["c"]
    sign_in(c, "mehak", "admin")
    connect(c)
    add(c)
    save(c, services="payments")                                         # the incident's service is not listed
    iid = incident_and_approve(c, world["body"])
    page = c.get(f"/app/incidents/{iid}").text
    assert "not set (connect GitHub, or set OPSPILOT_REPO)" in page


def test_github_being_disconnected_stops_fixes_safely(world):
    c, remote = world["c"], world["remote"]
    sign_in(c, "mehak", "admin")
    connect(c)
    add(c)
    save(c, mode="push")
    c.post("/app/github/disconnect", data={"csrf": c.headers["X-CSRF-Token"]})
    iid = incident_and_approve(c, world["body"])
    run_fix(c, iid)
    assert c.get(f"/api/incidents/{iid}").json()["status"] == "approved"
    assert 'BUGGY: "true"' in sh("git", "show", f"main:{demo_sandbox.VALUES}", cwd=remote)


# ---------- building blocks ----------
def test_remove_tree_clears_read_only_files(tmp_path):
    """Git's object files are read-only on Windows; removing a clone must still work."""
    d = tmp_path / "clone" / ".git" / "objects" / "ab"
    d.mkdir(parents=True)
    f = d / "cdef"
    f.write_text("x")
    os.chmod(f, 0o444)
    github.remove_tree(tmp_path / "clone")
    assert not (tmp_path / "clone").exists()
    github.remove_tree(tmp_path / "clone")          # already gone: fine


def test_token_never_goes_into_argv_urls_or_errors(tmp_path):
    env = github.git_env(TOKEN)
    assert TOKEN not in json.dumps({k: v for k, v in env.items() if not k.startswith("GIT_CONFIG_VALUE")})
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader" and env["GIT_TERMINAL_PROMPT"] == "0"
    s = github.GitHubSettings("Iv1.testclientid", "x", workdir=tmp_path / "w",
                              git_url=(tmp_path / "nothing").as_uri() + "/{repo}.git")
    with pytest.raises(github.GitHubError) as e:
        github.sync(s, "acme/deploy", "main", TOKEN)
    assert TOKEN not in str(e.value)
    with pytest.raises(github.GitHubError):
        github.sync(s, "acme/deploy", "main; rm -rf /", TOKEN)


def test_secretbox(tmp_path):
    db = str(tmp_path / "x.db")
    box = secretbox.SecretBox.for_store(db, env={})
    sealed = box.seal(TOKEN)
    assert TOKEN not in sealed and box.open(sealed) == TOKEN
    keyfile = tmp_path / secretbox.KEY_FILE
    assert keyfile.exists()
    if os.name == "posix":
        assert oct(keyfile.stat().st_mode & 0o777) == "0o600"
    assert secretbox.SecretBox.for_store(db, env={}).open(sealed) == TOKEN          # same key next start
    other = secretbox.SecretBox.for_store(db, env={"OPSPILOT_SECRET_KEY": secretbox.Fernet.generate_key().decode()})
    assert other.open(sealed) is None


def test_settings_from_env(tmp_path):
    assert github.GitHubSettings.from_env({}) is None
    s = github.GitHubSettings.from_env({"GITHUB_CLIENT_ID": "Iv1.abcdef123", "GITHUB_CLIENT_SECRET": "x",
                                        "OPSPILOT_URL": "http://localhost:8080/", "OPSPILOT_WORKDIR": str(tmp_path)})
    assert s.redirect_uri == "http://localhost:8080/auth/github/callback" and s.workdir == tmp_path.resolve()
    for env in ({"GITHUB_CLIENT_ID": "Iv1.abcdef123"}, {"GITHUB_CLIENT_ID": "bad id!", "GITHUB_CLIENT_SECRET": "x"}):
        with pytest.raises(github.GitHubConfigError):
            github.GitHubSettings.from_env(env)


def test_page_without_github_settings():
    app = create_app(Store(":memory:"), seed=False, llm_config=None, api_token=None, slack_settings=None,
                     google_settings=None, github_settings=None)
    with TestClient(app) as c:
        sign_in(c, "mehak", "admin")
        assert "docs/github.md" in c.get("/app/github").text
        assert c.post("/app/github/connect", data={"csrf": c.headers["X-CSRF-Token"]}).status_code == 404
        assert c.get(github.CALLBACK).status_code == 404
