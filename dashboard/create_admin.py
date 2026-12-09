"""Create the admin account from the command line, before anyone signs up (or make someone admin).

    .venv/Scripts/python dashboard/create_admin.py                 # asks for username, name, password
    .venv/Scripts/python dashboard/create_admin.py --promote riya  # make an existing account admin

Uses the same database as the dashboard (DASHBOARD_DB, default opspilot-dashboard.db in the current
folder), so run it from the folder you start the dashboard in. The password is typed hidden and is
only stored as a scrypt hash. Nothing is printed or logged except the username.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app import auth  # noqa: E402
from app.store import Store  # noqa: E402


def main(argv: list[str] | None = None, ask=input, ask_secret=getpass.getpass) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--promote", metavar="USERNAME", help="make this existing account an admin")
    p.add_argument("--db", default=os.environ.get("DASHBOARD_DB", "opspilot-dashboard.db"))
    a = p.parse_args(argv)
    store = Store(a.db)

    if a.promote:
        found = store.password_hash(a.promote.strip().lower())
        if not found:
            print(f"No account called {a.promote!r}.", file=sys.stderr)
            return 1
        store.set_role(found[0], "admin")
        print(f"{a.promote} is now an admin.")
        return 0

    username = ask("Username for the admin: ").strip().lower()
    name = ask("Full name: ").strip()
    password = ask_secret("Password (12+ characters, mix of letters, digits, symbols; hidden): ")
    confirm = ask_secret("Password again: ")
    errors = auth.validate_new_account(username, name, password, confirm)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    try:
        store.create_user(username, name, auth.hash_password(password), role="admin")
    except ValueError:
        print(f"{username!r} is taken. Use --promote {username} to make that account an admin.", file=sys.stderr)
        return 1
    print(f"Admin account {username!r} created. Start the dashboard and sign in.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
