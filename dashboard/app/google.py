"""Sign in with Google (OpenID Connect, authorization code flow with PKCE).

  1. /auth/google sends the browser to Google with a random `state`, `nonce` and PKCE challenge.
     The state is also put in a short-lived cookie, so the answer can only finish in the same browser
     that started (stops "log in as the attacker" tricks).
  2. Google sends the browser back to /auth/google/callback with a one-time code.
  3. OpsPilot swaps the code for an ID token by calling Google directly over HTTPS (with the client
     secret and the PKCE verifier), then checks: issuer, audience, expiry, nonce, verified email and,
     if set, the company domain. Because the token comes straight from Google over TLS, its signature
     does not need checking (OpenID Connect Core 1.0, section 3.1.3.7).

Settings (.env): GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, OPSPILOT_URL (for the redirect address),
GOOGLE_ALLOWED_DOMAINS (e.g. "acme.com": only those Google accounts), OPSPILOT_ADMIN_EMAILS
(these people become admin on their first Google sign-in).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
STATE_TTL = 600
COOKIE = "opspilot_oauth"
CALLBACK = "/auth/google/callback"


class GoogleConfigError(ValueError):
    pass


class GoogleError(Exception):
    """Something the person should be told, in plain words."""


def _list(value: str | None) -> tuple[str, ...]:
    return tuple(sorted({v.strip().lower() for v in (value or "").split(",") if v.strip()}))


@dataclass(frozen=True)
class GoogleSettings:
    client_id: str
    client_secret: str
    base_url: str = "http://localhost:8080"
    allowed_domains: tuple[str, ...] = ()
    admin_emails: tuple[str, ...] = ()
    auth_url: str = AUTH_URL
    token_url: str = TOKEN_URL

    @property
    def redirect_uri(self) -> str:
        return self.base_url + CALLBACK

    @classmethod
    def from_env(cls, env: dict | None = None) -> "GoogleSettings | None":
        env = os.environ if env is None else env
        get = lambda k: (env.get(k) or "").strip()   # noqa: E731
        cid, secret = get("GOOGLE_CLIENT_ID"), get("GOOGLE_CLIENT_SECRET")
        if not cid and not secret:
            return None
        if not (cid and secret):
            raise GoogleConfigError("set both GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET")
        if not cid.endswith(".apps.googleusercontent.com"):
            raise GoogleConfigError("GOOGLE_CLIENT_ID should end with .apps.googleusercontent.com")
        base = (get("OPSPILOT_URL") or "http://localhost:8080").rstrip("/")
        if not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d{1,5})?(/[A-Za-z0-9._~/-]*)?", base):
            raise GoogleConfigError("OPSPILOT_URL must be a plain address like http://localhost:8080")
        domains = _list(get("GOOGLE_ALLOWED_DOMAINS"))
        if any(not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", d) for d in domains):
            raise GoogleConfigError("GOOGLE_ALLOWED_DOMAINS: comma-separated domains like acme.com")
        return cls(cid, secret, base, domains, _list(get("OPSPILOT_ADMIN_EMAILS")),
                   (get("GOOGLE_AUTH_URL") or AUTH_URL), (get("GOOGLE_TOKEN_URL") or TOKEN_URL))


def new_flow() -> dict:
    """Fresh state, nonce and PKCE verifier for one sign-in attempt."""
    return {"state": secrets.token_urlsafe(32), "nonce": secrets.token_urlsafe(32),
            "verifier": secrets.token_urlsafe(64)}


def challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def state_hash(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


def login_url(s: GoogleSettings, flow: dict) -> str:
    q = {"client_id": s.client_id, "redirect_uri": s.redirect_uri, "response_type": "code",
         "scope": "openid email profile", "state": flow["state"], "nonce": flow["nonce"],
         "code_challenge": challenge(flow["verifier"]), "code_challenge_method": "S256",
         "prompt": "select_account"}
    if len(s.allowed_domains) == 1:
        q["hd"] = s.allowed_domains[0]   # a hint for Google's account picker; still checked below
    return s.auth_url + "?" + urllib.parse.urlencode(q)


def _post_form(url: str, data: dict, timeout: float = 15) -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:   # noqa: S310 (fixed https URL)
            return json.loads(r.read(1_000_000))
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read(10_000)).get("error", f"HTTP {e.code}")
        except ValueError:
            err = f"HTTP {e.code}"
        raise GoogleError(f"Google refused the sign-in ({err}). Try again.") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise GoogleError("Could not reach Google. Check the internet connection and try again.") from None


def exchange(s: GoogleSettings, code: str, verifier: str,
             transport: Callable[[str, dict], dict] | None = None) -> dict:
    """Swap the one-time code for the ID token's claims (straight from Google, over HTTPS)."""
    body = (transport or _post_form)(s.token_url, {
        "code": code, "client_id": s.client_id, "client_secret": s.client_secret,
        "redirect_uri": s.redirect_uri, "grant_type": "authorization_code", "code_verifier": verifier})
    token = body.get("id_token") if isinstance(body, dict) else None
    if not isinstance(token, str) or token.count(".") != 2:
        raise GoogleError("Google did not send an ID token. Try again.")
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except ValueError:
        raise GoogleError("Google sent an ID token OpsPilot could not read.") from None
    if not isinstance(claims, dict):
        raise GoogleError("Google sent an ID token OpsPilot could not read.")
    return claims


def check(s: GoogleSettings, claims: dict, nonce: str, now: float | None = None) -> dict:
    """The person, if the token is for us, fresh, for this attempt, with a verified allowed email."""
    now = time.time() if now is None else now
    aud = claims.get("aud")
    if claims.get("iss") not in ISSUERS:
        raise GoogleError("That sign-in did not come from Google.")
    if aud != s.client_id and not (isinstance(aud, list) and s.client_id in aud):
        raise GoogleError("That sign-in was meant for another app.")
    if isinstance(aud, list) and claims.get("azp") != s.client_id:
        raise GoogleError("That sign-in was meant for another app.")
    if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] < now - 60:
        raise GoogleError("That sign-in is too old. Try again.")
    if not isinstance(claims.get("nonce"), str) or not secrets.compare_digest(claims["nonce"], nonce):
        raise GoogleError("That sign-in does not belong to this attempt. Try again.")
    sub, email = claims.get("sub"), str(claims.get("email") or "").lower()
    if not isinstance(sub, str) or not re.fullmatch(r"[0-9A-Za-z_-]{1,255}", sub):
        raise GoogleError("Google did not say which account this is.")
    if claims.get("email_verified") not in (True, "true") or "@" not in email:
        raise GoogleError("This Google account's email address is not verified.")
    domain = email.rsplit("@", 1)[1]
    if s.allowed_domains and domain not in s.allowed_domains and email not in s.admin_emails:
        raise GoogleError(f"Only {', '.join('@' + d for d in s.allowed_domains)} Google accounts can sign in here.")
    name = " ".join(str(claims.get("name") or email.split("@")[0]).split())[:64] or email
    return {"sub": sub, "email": email, "name": name, "domain": domain}


def username_from(email: str, taken: Callable[[str], bool], reserved: re.Pattern) -> str:
    """A valid, free username from the email's first part: 'Mehak.T+ops@x.com' -> 'mehak.t'."""
    base = re.sub(r"[^a-z0-9._-]", "", email.split("@")[0].split("+")[0].lower())
    base = re.sub(r"^[._-]+", "", base)[:28] or "user"
    if len(base) < 3:
        base = (base + "-user")[:28]
    for n in range(1, 1000):
        name = base if n == 1 else f"{base[:28 - len(str(n))]}-{n}"
        if not reserved.match(name) and not taken(name):
            return name
    return "user-" + secrets.token_hex(4)
