"""Create an administrator. Set ADMIN_PASSWORD in the environment instead of the shell history."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.database.models import UserRole
from backend.database.session import session_scope
from backend.services.auth_service import create_user
from backend.services.errors import AuthError


def main() -> int:
    parser = argparse.ArgumentParser(description="Create an administrator account.")
    parser.add_argument("--email", required=True)
    parser.add_argument("--username", required=True)
    parser.add_argument("--full-name", required=True)
    parser.add_argument("--password", default=os.environ.get("ADMIN_PASSWORD"))
    args = parser.parse_args()
    if not args.password:
        print("Set ADMIN_PASSWORD or pass --password.", file=sys.stderr)
        return 2
    try:
        with session_scope() as session:
            user = create_user(
                session,
                email=args.email,
                username=args.username,
                full_name=args.full_name,
                password=args.password,
                role=UserRole.ADMIN,
                allow_admin=True,
                respect_registration_flag=False,
            )
    except AuthError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"Created {user.email} with role {user.role.value}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
