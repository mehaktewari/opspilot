import os

# Importing app.main builds a module-level app; keep it off the disk during tests.
os.environ.setdefault("DASHBOARD_DB", ":memory:")
# Tests never call a real AI, even if your .env has a key (values already set win over .env).
os.environ["LLM_PROVIDER"] = "none"
