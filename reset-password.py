#!/usr/bin/env python3
"""Set or reset the webchat login password from the shell (lockout recovery).

Run it with any Python 3.10+ that can see this directory — the hermes venv
python is the safe choice:

    python ~/dev/hermes-webchat/reset-password.py            # prompt for a new one
    python ~/dev/hermes-webchat/reset-password.py --status   # show current state

Honours HERMES_HOME (defaults to ~/.hermes), so it always writes the same
auth.json the gateway reads.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from auth import AuthStore  # noqa: E402  (sibling module)


def home() -> Path:
    try:
        from hermes_constants import get_hermes_home  # type: ignore

        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def main() -> int:
    ap = argparse.ArgumentParser(description="webchat credential management")
    ap.add_argument("--username", default=None, help="login name (default: keep existing, else 'admin')")
    ap.add_argument("--status", action="store_true", help="show the store state and exit")
    ap.add_argument("--from-env", action="store_true",
                    help="read the new password from $WEBCHAT_NEW_PASSWORD (no prompt)")
    args = ap.parse_args()

    store = AuthStore(home() / "webchat")
    print(f"auth store : {store.path}")
    print(f"configured : {store.configured}")

    if args.status:
        print(f"username   : {store.username or '<unset>'}")
        return 0

    if args.from_env:
        new = os.environ.get("WEBCHAT_NEW_PASSWORD", "")
        if not new:
            print("WEBCHAT_NEW_PASSWORD is empty", file=sys.stderr)
            return 2
    else:
        new = getpass.getpass("New password: ")
        again = getpass.getpass("Repeat: ")
        if new != again:
            print("passwords do not match", file=sys.stderr)
            return 2

    if len(new) < 8:
        print("password must be at least 8 characters", file=sys.stderr)
        return 2

    username = args.username or store.username or "admin"
    if store.configured:
        store.set_password(new)  # rotates the session secret: every browser is signed out
        print(f"password updated for {store.username!r}; all sessions invalidated")
    else:
        store.ensure(username, new)
        print(f"credential record created for {username!r}")
    print(json.dumps({"username": store.username, "configured": store.configured}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
