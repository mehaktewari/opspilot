# Slack approvals

OpsPilot posts each new incident to a Slack channel with the diagnosis and **Approve** / **Reject**
buttons. After approval the message gets a **Run the fix** button. Everything goes through the same
checks as the web app: the person's OpsPilot role, the audit log, and the safety policy
(`policies/execute.rego`). The message updates for everyone, whether the decision was made in Slack
or on the web.

```
 OpsPilot  APP
 #12 OpsPilotHighErrorRate on orders
 inventory started failing right after deploy 9f3c2ab; orders only fails because it calls inventory.
 Verdict: Bad deploy        Confidence: 87%
 Root cause: inventory      Suspect commit: 9f3c2ab      Proposed fix: Revert 9f3c2ab
 🚨 Waiting for a decision  ·  Open #12 in OpsPilot
 [ Approve ]  [ Reject ]
 Latest: opspilot-agent created — verdict bad_deploy, confidence 87%
```

## Set it up (about 5 minutes, free Slack workspace is fine)

1. **Create the app from the manifest.** Go to <https://api.slack.com/apps> → **Create New App** →
   **From a manifest** → pick your workspace → paste [`deploy/slack/manifest.yaml`](../deploy/slack/manifest.yaml)
   → **Create**. Then **Install to Workspace** → **Allow**.
2. **Copy two tokens.**
   - **OAuth & Permissions** → *Bot User OAuth Token* (starts with `xoxb-`).
   - **Basic Information** → *App-Level Tokens* → **Generate Token and Scopes** → name it `socket`,
     add the scope `connections:write` → **Generate** → copy it (starts with `xapp-`).
3. **Pick the channel.** In Slack, create a channel such as `#incidents`, type `/invite @OpsPilot` in it,
   then open the channel name → at the bottom of the *About* tab copy the **Channel ID** (`C0...`).
4. **Put them in `.env`** (git-ignored, never paste tokens in chat or commit them):

   ```bash
   SLACK_BOT_TOKEN=xoxb-...
   SLACK_APP_TOKEN=xapp-...
   SLACK_CHANNEL=C0123456789
   OPSPILOT_URL=http://localhost:8080
   ```

5. **Restart the dashboard.** The first log lines say `Slack on (channel C0...; buttons: Socket Mode)`.
6. **Link your account.** In OpsPilot open **Account** → **Get a Slack code**. Create an incident
   (for example `python dashboard/demo_sandbox.py ...`), press **Approve** in Slack, paste the code
   into the form that opens, press **Link**, then press **Approve** again.

## How it decides who you are

A Slack account means nothing to OpsPilot until it is linked to an OpsPilot account, and the link
can only start from OpsPilot: the code is shown to the signed-in person, works once, for 10 minutes,
and is stored only as a hash. So nobody can tie their own Slack account to someone else's OpsPilot
account by sending them a link. After 5 wrong codes, that Slack user waits 5 minutes.

A pressed button then counts as that OpsPilot user, with their role: viewers get a private
"you need the approver role" reply; approvers and admins decide. The audit log records the OpsPilot
username with the note `via Slack`. Admins can see and remove links on the **Users** page, and each
person can unlink on their **Account** page. The same Slack user ID in another workspace is a
different person.

## Socket Mode or HTTP

| | Socket Mode (default) | HTTP |
|---|---|---|
| Needs | `SLACK_APP_TOKEN` (`xapp-`) | `SLACK_SIGNING_SECRET` and a public HTTPS address |
| Network | OpsPilot connects out to Slack; nothing is exposed | Slack POSTs to `https://<opspilot>/api/slack/actions` |
| Good for | laptops, private networks, firewalls | servers behind a load balancer |

In HTTP mode every request must carry Slack's signature (HMAC-SHA256 with the signing secret, from
**Basic Information** → *Signing Secret*) and be at most 5 minutes old, or it is refused with 401.
Set `socket_mode_enabled: false` and `request_url` in the manifest.

## When something is wrong

| You see | Fix |
|---|---|
| Log says `Slack off (SLACK_CHANNEL must be a channel ID ...)` | Use the `C0...` ID, not `#incidents`. |
| Users page shows `Last Slack error: chat.postMessage: not_in_channel` | `/invite @OpsPilot` in the channel. |
| `invalid_auth` | The bot token is wrong or the app was reinstalled: copy it again. |
| Buttons show a warning triangle | Socket Mode is not connected: check `SLACK_APP_TOKEN` and the log. |
| Nothing is posted for a false alarm | On purpose: there is nothing to decide. |

Slack being down never stops OpsPilot: incidents are still created and the web page still works.
