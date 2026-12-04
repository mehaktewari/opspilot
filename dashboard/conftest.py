import os

# Importing app.main builds a module-level app; keep it off the disk during tests.
os.environ.setdefault("DASHBOARD_DB", ":memory:")
