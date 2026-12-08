import os
import time
import jwt
from typing import Set, Dict, Optional
from sqlalchemy.orm import Session
import models

# ── 1. Roles & Permission System ──────────────────────────────────────────────

SUPER_ADMIN = "SUPER_ADMIN"
ADMIN = "ADMIN"
EXAM_COORDINATOR = "EXAM_COORDINATOR"
FACULTY = "FACULTY"
INVIGILATOR = "INVIGILATOR"
VIEWER = "VIEWER"

ALL_ROLES = {SUPER_ADMIN, ADMIN, EXAM_COORDINATOR, FACULTY, INVIGILATOR, VIEWER}

# Centralized Role -> Permissions Mapping Matrix
ROLE_PERMISSIONS: Dict[str, Set[str]] = {
    SUPER_ADMIN: {
        "student.read", "student.create", "student.update", "student.delete",
        "faculty.read", "faculty.manage",
        "exam.read", "exam.create", "exam.update", "exam.approve",
        "attendance.read", "attendance.import", "attendance.mark",
        "eligibility.read", "eligibility.override",
        "seating.read", "seating.generate", "seating.manage",
        "duty.read", "duty.generate", "duty.assign", "duty.override",
        "vt.read", "vt.override",
        "reports.read", "reports.export",
        "audit.read",
        "ai.read", "ai.write",
        "system.manage",
    },
    ADMIN: {
        "student.read", "student.create", "student.update",
        "faculty.read", "faculty.manage",
        "exam.read", "exam.create", "exam.update", "exam.approve",
        "attendance.read", "attendance.import", "attendance.mark",
        "eligibility.read", "eligibility.override",
        "seating.read", "seating.generate", "seating.manage",
        "duty.read", "duty.generate", "duty.assign", "duty.override",
        "vt.read", "vt.override",
        "reports.read", "reports.export",
        "audit.read",
        "ai.read", "ai.write",
    },
    EXAM_COORDINATOR: {
        "student.read",
        "faculty.read",
        "exam.read", "exam.create", "exam.update",
        "attendance.read", "attendance.import", "attendance.mark",
        "eligibility.read", "eligibility.override",
        "seating.read", "seating.generate", "seating.manage",
        "duty.read", "duty.generate", "duty.assign", "duty.override",
        "vt.read", "vt.override",
        "reports.read", "reports.export",
        "audit.read",
        "ai.read", "ai.write",
    },
    FACULTY: {
        "student.read",
        "faculty.read",
        "exam.read",
        "attendance.read", "attendance.mark",
        "seating.read",
        "duty.read",
        "vt.read",
        "reports.read",
        "ai.read",
    },
    INVIGILATOR: {
        "student.read",
        "exam.read",
        "attendance.mark",
        "seating.read",
        "duty.read",
        "reports.read",
    },
    VIEWER: {
        "student.read",
        "faculty.read",
        "exam.read",
        "eligibility.read",
        "seating.read",
        "duty.read",
        "vt.read",
        "reports.read",
    },
}


def has_permission(user_role: str, permission: str) -> bool:
    """Check if the given user role possesses the required permission."""
    if not user_role or user_role not in ROLE_PERMISSIONS:
        return False
    # SUPER_ADMIN retains unrestricted permissions
    if user_role == SUPER_ADMIN:
        return True
    return permission in ROLE_PERMISSIONS.get(user_role, set())


# ── 2. JWT Verification & Identity Resolution ────────────────────────────────

_JWK_CLIENTS: Dict[str, jwt.PyJWKClient] = {}


def is_production_env() -> bool:
    """Return True when APP_ENV or ENVIRONMENT indicates production."""
    app_env = os.getenv("APP_ENV", os.getenv("ENVIRONMENT", "development")).strip().lower()
    return app_env in ("production", "prod")


def get_supabase_jwt_secret() -> Optional[str]:
    """Retrieve trusted HMAC secret key. Rejects empty, missing, or fallback anon key strings."""
    secret = os.getenv("SUPABASE_JWT_SECRET")
    if secret:
        secret = secret.strip()
    # Require at least 16 chars for HMAC key; never accept SUPABASE_ANON_KEY as a secret
    if secret and len(secret) >= 16:
        return secret
    return None


def get_jwks_url() -> Optional[str]:
    """Resolve Supabase JWKS endpoint for asymmetric (RS256/ES256) key rotation."""
    explicit = os.getenv("SUPABASE_JWKS_URL", "").strip()
    if explicit:
        return explicit
    supabase_url = os.getenv("SUPABASE_URL", "").strip()
    if supabase_url:
        return f"{supabase_url.rstrip('/')}/auth/v1/.well-known/jwks.json"
    issuer = os.getenv("SUPABASE_JWT_ISSUER", "").strip()
    if issuer.startswith("http") and "/auth/v1" in issuer:
        return f"{issuer.rstrip('/')}/.well-known/jwks.json"
    return None


def _get_jwk_client(jwks_url: str) -> jwt.PyJWKClient:
    """Return a cached PyJWKClient (5-minute cache TTL; refreshes on unknown kid)."""
    client = _JWK_CLIENTS.get(jwks_url)
    if client is None:
        client = jwt.PyJWKClient(jwks_url, cache_jwk_set=True, lifespan=300, timeout=5)
        _JWK_CLIENTS[jwks_url] = client
    return client


def is_supabase_auth_configured() -> bool:
    """Return True if symmetric JWT secret, static public key, or JWKS URL is configured."""
    return bool(
        get_supabase_jwt_secret()
        or (os.getenv("SUPABASE_JWT_PUBLIC_KEY") or "").strip()
        or get_jwks_url()
    )


def get_allowed_algorithms() -> list[str]:
    """Retrieve allowed JWT signing algorithms."""
    alg_env = os.getenv("SUPABASE_JWT_ALGORITHM", "").strip()
    if alg_env:
        algs = [a.strip().upper() for a in alg_env.split(",") if a.strip()]
        return algs if algs else ["ES256", "RS256", "HS256"]
    return ["ES256", "RS256", "HS256"]


def get_expected_audience() -> Optional[str]:
    """Retrieve expected audience claim (defaults to 'authenticated')."""
    aud = os.getenv("SUPABASE_JWT_AUDIENCE", "authenticated")
    if aud:
        aud = aud.strip()
        if aud.lower() in ("none", "false", ""):
            return None
        return aud
    return None


def get_expected_issuer() -> Optional[str]:
    """Retrieve expected issuer claim (derived from SUPABASE_URL or SUPABASE_JWT_ISSUER)."""
    iss = os.getenv("SUPABASE_JWT_ISSUER")
    if iss:
        return iss.strip()
    supabase_url = os.getenv("SUPABASE_URL")
    if supabase_url:
        return f"{supabase_url.strip().rstrip('/')}/auth/v1"
    return None


def verify_supabase_jwt(token: str) -> dict:
    """
    Verify and decode a Bearer JWT token issued by Supabase Auth or local dev provider.
    Supports Supabase asymmetric JWKS (ES256/RS256 with key rotation), static public key,
    and symmetric HS256 secret verification.
    Fails closed: signature verification is strictly enforced.
    """
    if not token or not token.strip():
        raise ValueError("Missing authentication token")

    token = token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    try:
        header = jwt.get_unverified_header(token)
    except Exception as e:
        raise ValueError(f"Invalid JWT header: {e}")

    alg = header.get("alg")
    allowed_algs = get_allowed_algorithms()
    if not alg or alg.upper() not in allowed_algs or alg.upper() == "NONE":
        raise ValueError(f"Unsupported JWT algorithm '{alg}'")

    alg_upper = alg.upper()
    public_key = (os.getenv("SUPABASE_JWT_PUBLIC_KEY") or "").strip() or None
    secret = get_supabase_jwt_secret()

    if alg_upper in ("RS256", "ES256"):
        if public_key:
            verification_key = public_key
        else:
            jwks_url = get_jwks_url()
            if not jwks_url:
                raise ValueError(
                    "Authentication configuration missing: SUPABASE_JWT_PUBLIC_KEY or SUPABASE_URL/SUPABASE_JWKS_URL is not configured"
                )
            try:
                signing_key = _get_jwk_client(jwks_url).get_signing_key_from_jwt(token)
                verification_key = signing_key.key
            except Exception as e:
                raise ValueError(f"Invalid token signature or unknown signing key: {e}")
    else:
        if not secret:
            raise ValueError(
                "Authentication configuration missing: SUPABASE_JWT_SECRET or public key is not configured"
            )
        verification_key = secret

    expected_aud = get_expected_audience()
    expected_iss = get_expected_issuer()

    decode_kwargs = {
        "algorithms": [alg_upper],
        "options": {
            "verify_signature": True,
            "verify_exp": True,
            "verify_aud": bool(expected_aud),
            "verify_iss": bool(expected_iss),
        }
    }
    if expected_aud:
        decode_kwargs["audience"] = expected_aud
    if expected_iss:
        decode_kwargs["issuer"] = expected_iss

    try:
        payload = jwt.decode(token, verification_key, **decode_kwargs)
        return payload
    except jwt.ExpiredSignatureError:
        raise ValueError("Token has expired")
    except jwt.InvalidAudienceError:
        raise ValueError("Invalid token audience")
    except jwt.InvalidIssuerError:
        raise ValueError("Invalid token issuer")
    except jwt.InvalidAlgorithmError:
        raise ValueError(f"Unsupported JWT algorithm '{alg}'")
    except jwt.InvalidSignatureError:
        raise ValueError("Invalid token signature")
    except jwt.InvalidTokenError as e:
        raise ValueError(f"Invalid token signature: {e}")


def validate_production_env() -> None:
    """
    Validate mandatory security and database configuration in production environments.
    Fails closed with RuntimeError if any critical control is missing or misconfigured.
    """
    if not is_production_env():
        return

    errors: list[str] = []
    db_url = os.getenv("DATABASE_URL", "").strip()
    ai_db_url = (os.getenv("AI_READER_DATABASE_URL") or os.getenv("AI_DATABASE_URL") or "").strip()

    if not db_url.startswith("postgresql"):
        errors.append("DATABASE_URL must be a PostgreSQL connection string")
    if not ai_db_url.startswith("postgresql"):
        errors.append("AI_READER_DATABASE_URL must be a dedicated PostgreSQL connection string")
    if not is_supabase_auth_configured():
        errors.append("Supabase JWT verification is unconfigured (set SUPABASE_URL/SUPABASE_JWKS_URL or SUPABASE_JWT_SECRET)")
    if not get_expected_issuer():
        errors.append("SUPABASE_JWT_ISSUER or SUPABASE_URL must be configured")

    rls_secret = os.getenv("EDUDUTY_RLS_HMAC_SECRET", "").strip()
    if not rls_secret or rls_secret == "eduduty_insecure_default_hmac_secret_for_dev_only_32b" or len(rls_secret) < 32:
        errors.append("EDUDUTY_RLS_HMAC_SECRET must be set to a unique secret of at least 32 characters")

    cors_raw = (os.getenv("CORS_ALLOWED_ORIGINS") or os.getenv("CORS_ORIGINS") or "").strip()
    origins = [o.strip() for o in cors_raw.split(",") if o.strip()]
    if not origins or "*" in origins or any("localhost" in o.lower() or "127.0.0.1" in o for o in origins):
        errors.append("CORS_ALLOWED_ORIGINS must be explicitly set to non-wildcard production origins")

    if is_demo_auth_enabled():
        errors.append("Demo authentication must be disabled in production")

    if errors:
        raise RuntimeError(
            "PRODUCTION CONFIGURATION ERROR: " + "; ".join(errors)
        )


def get_or_create_user_from_jwt(db: Session, payload: dict) -> models.User:
    """
    Map verified JWT claims to an EduDuty application User model.
    Derives user identity from 'sub' (Supabase UID), 'email', and trusted metadata.
    In production, ONLY app_metadata.role is trusted (never user-editable user_metadata).
    Unknown or unmapped roles default to VIEWER (read-only, minimal privilege).
    """
    sub = payload.get("sub") or payload.get("user_id")
    email = payload.get("email") or (f"user_{sub[:8]}@eduduty.internal" if sub else "unknown@eduduty.internal")

    user_metadata = payload.get("user_metadata") or {}
    app_metadata = payload.get("app_metadata") or {}

    if not isinstance(user_metadata, dict):
        user_metadata = {}
    if not isinstance(app_metadata, dict):
        app_metadata = {}

    name = user_metadata.get("name") or user_metadata.get("full_name") or email.split("@")[0]

    # Security hardening: in production, never trust user-editable user_metadata for RBAC roles.
    if is_production_env():
        role = app_metadata.get("role")
    else:
        role = app_metadata.get("role") or user_metadata.get("role") or payload.get("role")

    # Fail-safe RBAC rule: Unknown or unmapped roles default to VIEWER (no elevated permissions)
    if not role or role not in ALL_ROLES:
        role = VIEWER

    app_faculty_id = app_metadata.get("faculty_id")
    if isinstance(app_faculty_id, bool) or not isinstance(app_faculty_id, int):
        app_faculty_id = None

    # 1. Lookup by supabase_uid
    if sub:
        user = db.query(models.User).filter(models.User.supabase_uid == sub).first()
        if user:
            if user.faculty_id is None and app_faculty_id is not None:
                user.faculty_id = app_faculty_id
                db.commit()
            return user

    # 2. Lookup by email
    user = db.query(models.User).filter(models.User.email == email).first()
    if user:
        changed = False
        if sub and not user.supabase_uid:
            user.supabase_uid = sub
            changed = True
        if user.faculty_id is None and app_faculty_id is not None:
            user.faculty_id = app_faculty_id
            changed = True
        if changed:
            db.commit()
        return user

    # 3. Create fresh EduDuty user
    user = models.User(
        supabase_uid=sub,
        name=name,
        role=role,
        email=email,
        faculty_id=app_faculty_id,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


# ── 3. Development-Only Demo Identity Provider ────────────────────────────────

DEMO_ACCOUNTS = {
    "coord@eduduty.ac.in": {
        "sub": "00000000-0000-0000-0000-000000000002",
        "name": "Coordinator Demo",
        "role": EXAM_COORDINATOR,
        "faculty_id": None,
    },
    "faculty@eduduty.ac.in": {
        "sub": "00000000-0000-0000-0000-000000000003",
        "name": "Prof. Test Faculty",
        "role": FACULTY,
        "faculty_id": 1,
    },
    "admin@eduduty.ac.in": {
        "sub": "00000000-0000-0000-0000-000000000001",
        "name": "Admin Demo",
        "role": SUPER_ADMIN,
        "faculty_id": None,
    },
    "viewer@eduduty.ac.in": {
        "sub": "00000000-0000-0000-0000-000000000004",
        "name": "Viewer Demo",
        "role": VIEWER,
        "faculty_id": None,
    },
}


def is_demo_auth_enabled() -> bool:
    """
    Check if development-only demo authentication is permitted.
    Strictly disabled by default.
    Hard-disabled if APP_ENV or ENVIRONMENT is production.
    """
    app_env = os.getenv("APP_ENV", os.getenv("ENVIRONMENT", "development")).strip().lower()
    if app_env in ("production", "prod"):
        return False
    val = os.getenv("ENABLE_DEV_DEMO_AUTH", "false").strip().lower()
    return val in ("true", "1", "yes")


def create_demo_jwt(email: str) -> dict:
    """
    Generate a signed JWT for a predefined demo identity.
    Fails closed:
    - Verifies demo auth is explicitly enabled.
    - Strictly checks email against predefined DEMO_ACCOUNTS.
    - Client CANNOT select role, permissions, or sub.
    """
    if not is_demo_auth_enabled():
        raise PermissionError("Demo authentication is disabled in this environment.")

    email_clean = (email or "").strip().lower()
    if email_clean not in DEMO_ACCOUNTS:
        raise ValueError("Invalid demo account. Only preconfigured demo identities are allowed.")

    account = DEMO_ACCOUNTS[email_clean]
    secret = get_supabase_jwt_secret()
    if not secret:
        raise ValueError("Authentication configuration missing: SUPABASE_JWT_SECRET is not configured.")

    now = int(time.time())
    aud = get_expected_audience() or "authenticated"
    iss = get_expected_issuer() or "https://test.supabase.co/auth/v1"

    payload = {
        "sub": account["sub"],
        "email": email_clean,
        "aud": aud,
        "iss": iss,
        "iat": now,
        "exp": now + 3600,
        "role": "authenticated",
        "user_metadata": {
            "name": account["name"],
            "role": account["role"],
        },
        "app_metadata": {
            "role": account["role"],
            "provider": "eduduty-dev-demo",
        },
    }

    token = jwt.encode(payload, secret, algorithm="HS256")
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": 3600,
        "user": {
            "id": account["sub"],
            "email": email_clean,
            "name": account["name"],
            "role": account["role"],
            "faculty_id": account["faculty_id"],
        },
    }


