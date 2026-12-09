# Connect GitHub

An admin connects a GitHub account once, picks the repositories that hold your deployments (Helm
charts, manifests), and says which services each one deploys. When an incident's fix is approved,
OpsPilot reverts the bad commit in that repository, in one of two ways you choose per repository:

| Mode | What happens | Good for |
|---|---|---|
| **Open a pull request** (default) | The revert goes on a new branch `opspilot/revert-<sha>-incident-<n>-…` and a pull request is opened. A person merges it. | Teams with branch protection and code review |
| **Push to the default branch** | The revert is pushed straight to `main`, and Argo CD rolls it out | The fastest fix, when approval in OpsPilot is enough |

Either way the approval, the safety policy (`policies/execute.rego`) and the audit log work as before.

## Set it up (about 5 minutes)

1. On GitHub: **Settings** → **Developer settings** → **OAuth Apps** → **New OAuth App**.
   - Application name `OpsPilot`, homepage `http://localhost:8080`.
   - **Authorization callback URL**: `http://localhost:8080/auth/github/callback`
     (on a server: `https://<your OpsPilot>/auth/github/callback`, and set `OPSPILOT_URL` to match).
   - **Register application**, then **Generate a new client secret**.
2. Add to `.env` (git-ignored, never paste these in chat or commit them):

   ```bash
   GITHUB_CLIENT_ID=Ov23li...
   GITHUB_CLIENT_SECRET=...
   OPSPILOT_URL=http://localhost:8080
   # optional: where OpsPilot keeps its clones (default ./opspilot-repos)
   OPSPILOT_WORKDIR=
   ```

3. Restart the dashboard. As an admin, open **GitHub** in the left menu → **Connect GitHub** →
   approve on GitHub. Then **Add** your deploy repository, list its services (for example
   `inventory, orders`), pick the fix mode, and **Save**.

For an organization's private repositories, the organization may need to approve the OAuth App
(GitHub shows a **Request** / **Grant** button on the consent page).

## How the token is protected

- It is stored **encrypted** (Fernet) in the database. The key is `OPSPILOT_SECRET_KEY` if set,
  otherwise a file `opspilot-secret.key` next to the database, created readable only by its owner.
  Both `*.key` and `opspilot-repos/` are git-ignored. Without the key the token cannot be read:
  connect GitHub again.
- It never reaches the browser or the log, and git gets it as an HTTP header through environment
  variables, so it is never written into a URL, a command line or `.git/config`. Error messages have
  it masked.
- **Disconnect** deletes it and asks GitHub to revoke the grant.
- Only admins can see or change the GitHub page. Connecting uses `state` (tied to the browser by a
  cookie, single use, 10 minutes) and PKCE, and must be finished by the admin who started it.

OpsPilot works on its own clone of each repository, reset to GitHub's default branch before every
fix, so local leftovers never end up in a fix. Locally that branch is always called `main` (even
if GitHub's is `master`), so the safety policy reads the same everywhere.
