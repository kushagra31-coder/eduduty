"""
EduDuty — Safe Initial Super Admin Provisioning CLI
File: backend/provision_super_admin.py

Operator-invoked script for bootstrapping the first SUPER_ADMIN user in a clean
production database and (optionally) syncing Supabase Auth app_metadata.role.

Never invoked automatically at application startup. Contains no hardcoded credentials.
"""

import argparse
import os
import re
import sys
import httpx
from dotenv import load_dotenv

load_dotenv()

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)

from database import SessionLocal  # noqa: E402
import models  # noqa: E402
from core import security  # noqa: E402

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _lookup_or_update_supabase_user(email: str, name: str, role: str) -> str:
    """
    Create or update a user in Supabase Auth Admin API with authoritative app_metadata.role.
    Requires SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY in the operator's shell environment.
    """
    supabase_url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    service_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not supabase_url or not service_key:
        raise RuntimeError(
            "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required when --supabase-uid is not supplied."
        )

    headers = {
        "apikey": service_key,
        "Authorization": f"Bearer {service_key}",
        "Content-Type": "application/json",
    }

    with httpx.Client(timeout=15.0) as client:
        # 1. Search existing users by email
        resp = client.get(
            f"{supabase_url}/auth/v1/admin/users",
            headers=headers,
            params={"filter": email},
        )
        resp.raise_for_status()
        users = resp.json().get("users", [])
        existing = next((u for u in users if (u.get("email") or "").lower() == email), None)

        if existing:
            uid = existing["id"]
            app_meta = dict(existing.get("app_metadata") or {})
            app_meta["role"] = role
            upd = client.put(
                f"{supabase_url}/auth/v1/admin/users/{uid}",
                headers=headers,
                json={"app_metadata": app_meta},
            )
            upd.raise_for_status()
            return uid

        # 2. Invite user via Supabase Auth Admin API (operator sets password via invite link)
        inv = client.post(
            f"{supabase_url}/auth/v1/invite",
            headers=headers,
            json={
                "email": email,
                "data": {"name": name},
                "app_metadata": {"role": role},
            },
        )
        if inv.status_code in (200, 201):
            return inv.json()["id"]
        inv.raise_for_status()
        return ""


def provision_super_admin(email: str, name: str, supabase_uid: str | None = None) -> models.User:
    """Idempotently provision or promote a SUPER_ADMIN record in public.users."""
    email_clean = (email or "").strip().lower()
    if not EMAIL_RE.match(email_clean):
        raise ValueError(f"Invalid email address: '{email}'")
    if email_clean.endswith("@eduduty.ac.in") or email_clean.endswith("@eduduty.internal"):
        raise ValueError("Refusing to provision reserved demo/internal email domain in production.")

    uid = (supabase_uid or "").strip() or None
    if not uid:
        uid = _lookup_or_update_supabase_user(email_clean, name.strip(), security.SUPER_ADMIN)

    db = SessionLocal()
    try:
        user = db.query(models.User).filter(models.User.supabase_uid == uid).first()
        if not user:
            user = db.query(models.User).filter(models.User.email == email_clean).first()

        if user:
            user.supabase_uid = uid
            user.name = name.strip()
            user.role = security.SUPER_ADMIN
            user.email = email_clean
        else:
            user = models.User(
                supabase_uid=uid,
                name=name.strip(),
                role=security.SUPER_ADMIN,
                email=email_clean,
                faculty_id=None,
            )
            db.add(user)

        db.commit()
        db.refresh(user)
        return user
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Provision initial EduDuty SUPER_ADMIN user")
    parser.add_argument("--email", required=True, help="Institutional email of the initial Super Admin")
    parser.add_argument("--name", required=True, help="Display name of the initial Super Admin")
    parser.add_argument(
        "--supabase-uid",
        default=None,
        help="Existing Supabase Auth user UUID (if omitted, uses SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY)",
    )
    args = parser.parse_args()

    try:
        user = provision_super_admin(args.email, args.name, args.supabase_uid)
        print(
            f"[OK] Provisioned SUPER_ADMIN id={user.id} email={user.email} supabase_uid={user.supabase_uid}"
        )
        print(
            "Ensure Supabase Auth user app_metadata contains {\"role\": \"SUPER_ADMIN\"}."
        )
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
