import os

# Importing app.main builds a module-level app; keep it off the disk during tests.
os.environ.setdefault("DASHBOARD_DB", ":memory:")
# Tests never call a real AI, even if your .env has a key (values already set win over .env).
os.environ["LLM_PROVIDER"] = "none"
# ...and never talk to a real Slack (empty values win over .env and mean "Slack off").
for _k in ("SLACK_BOT_TOKEN", "SLACK_CHANNEL", "SLACK_APP_TOKEN", "SLACK_SIGNING_SECRET",
           "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET"):
    os.environ[_k] = ""
