# Sign in with Google

People can sign in with their Google account instead of a username and password. OpsPilot uses
OpenID Connect with PKCE: it never sees the Google password, and it only asks for the name and
email address (`openid email profile`).

## Set it up (about 10 minutes)

1. Open <https://console.cloud.google.com/>, create a project (for example `opspilot`).
2. Go to **APIs & Services** → **OAuth consent screen** (also shown as **Google Auth Platform**):
   - App name `OpsPilot`, your email as support and developer contact.
   - Audience **External**. While it is in **Testing**, add the Google accounts that may sign in
     under **Test users**.
3. Go to **Credentials** (or **Clients**) → **Create credentials** → **OAuth client ID**:
   - Application type **Web application**, name `OpsPilot`.
   - **Authorized redirect URIs**: `http://localhost:8080/auth/google/callback`
     (on a server: `https://<your OpsPilot>/auth/google/callback`, and set `OPSPILOT_URL` to match).
   - **Create**, then copy the **Client ID** and **Client secret**.
4. Add them to `.env` (git-ignored, never paste them in chat or commit them):

   ```bash
   GOOGLE_CLIENT_ID=1234-abc.apps.googleusercontent.com
   GOOGLE_CLIENT_SECRET=GOCSPX-...
   OPSPILOT_URL=http://localhost:8080
   # optional: only these company domains may sign in
   GOOGLE_ALLOWED_DOMAINS=
   # optional: these people become admin on their first Google sign-in
   OPSPILOT_ADMIN_EMAILS=
   ```

5. Restart the dashboard. The first log line says `Google sign-in on`, and the sign-in page shows
   **Continue with Google**.

## Who gets in, and with which role

| Situation | Result |
|---|---|
| First account on a new OpsPilot | admin |
| Email in `OPSPILOT_ADMIN_EMAILS` | admin |
| Anyone else | viewer (an admin can promote them on the Users page) |
| Sign-ups closed (`OPSPILOT_REGISTRATION=closed`) | only `GOOGLE_ALLOWED_DOMAINS` and admin emails can create an account |
| Email domain not in `GOOGLE_ALLOWED_DOMAINS` (when set) | refused |
| Email not verified by Google | refused |

The username is made from the email (`mehak.t@acme.com` becomes `mehak.t`). An existing password
account can add Google on its **Account** page (**Connect Google**), and then use either.

## The admin account before anyone signs up

```bash
.venv/Scripts/python dashboard/create_admin.py                 # asks for username, name, password
.venv/Scripts/python dashboard/create_admin.py --promote riya  # make an existing account admin
```

Run it from the folder you start the dashboard in (it uses the same `opspilot-dashboard.db`).

## What is checked

- The answer must come back to the browser that started the sign-in (a `state` value in a
  10-minute cookie), and each attempt works once.
- The ID token comes straight from Google over HTTPS in exchange for a one-time code plus the client
  secret and the PKCE verifier. OpsPilot checks issuer, audience, expiry, the per-attempt nonce,
  that the email is verified, and the allowed domains.
- Accounts made with Google have no password at all, and cannot disconnect Google (they would lock
  themselves out). One Google account belongs to one OpsPilot account.
