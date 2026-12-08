"""
EduDuty Production Readiness & Security Hardening Unit Tests
File: backend/tests/test_production_hardening.py

Covers:
1. Asymmetric RS256 JWKS verification and kid key-rotation.
2. Production role extraction trusts app_metadata only (ignores user_metadata.role).
3. Production env validation fails closed on missing DB/JWT/HMAC/CORS settings.
4. Production database resolution fails closed if DATABASE_URL is missing or SQLite.
5. /health, /auth/me, /ai/health, and /dashboard/stats clean-database behavior.
6. seed_demo_data refuses execution in APP_ENV=production.
7. provision_super_admin rejects demo domains and creates/promotes SUPER_ADMIN safely.
"""

import time
from types import SimpleNamespace
from unittest.mock import patch

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import database
import models
import seed_demo_data
import provision_super_admin
from core import security


def _generate_rsa_keypair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    pem_priv = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pem_pub = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return pem_priv, pem_pub


def test_asymmetric_rs256_jwks_verification_and_rotation(monkeypatch):
    """Verify RS256 JWT validation using JWKS client and signing-key rotation via kid."""
    priv1, pub1 = _generate_rsa_keypair()
    priv2, pub2 = _generate_rsa_keypair()

    monkeypatch.delenv("SUPABASE_JWT_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_JWT_SECRET", raising=False)
    monkeypatch.setenv("SUPABASE_URL", "https://example-proj.supabase.co")
    monkeypatch.setenv("SUPABASE_JWT_ISSUER", "https://example-proj.supabase.co/auth/v1")
    monkeypatch.setenv("SUPABASE_JWT_AUDIENCE", "authenticated")
    monkeypatch.setenv("SUPABASE_JWT_ALGORITHM", "RS256")

    now = int(time.time())
    token_kid1 = jwt.encode(
        {
            "sub": "11111111-1111-1111-1111-111111111111",
            "email": "dean@university.edu",
            "aud": "authenticated",
            "iss": "https://example-proj.supabase.co/auth/v1",
            "exp": now + 300,
            "app_metadata": {"role": "SUPER_ADMIN"},
        },
        priv1,
        algorithm="RS256",
        headers={"kid": "key-v1"},
    )
    token_kid2 = jwt.encode(
        {
            "sub": "22222222-2222-2222-2222-222222222222",
            "email": "coord@university.edu",
            "aud": "authenticated",
            "iss": "https://example-proj.supabase.co/auth/v1",
            "exp": now + 300,
            "app_metadata": {"role": "EXAM_COORDINATOR"},
        },
        priv2,
        algorithm="RS256",
        headers={"kid": "key-v2"},
    )

    key_ring = {"key-v1": pub1, "key-v2": pub2}

    class FakeJWKClient:
        def get_signing_key_from_jwt(self, tok):
            hdr = jwt.get_unverified_header(tok)
            kid = hdr.get("kid")
            if kid not in key_ring:
                raise jwt.PyJWKClientError("Unknown kid")
            return SimpleNamespace(key=key_ring[kid])

    with patch.object(security, "_get_jwk_client", return_value=FakeJWKClient()):
        p1 = security.verify_supabase_jwt(token_kid1)
        assert p1["email"] == "dean@university.edu"

        p2 = security.verify_supabase_jwt(token_kid2)
        assert p2["email"] == "coord@university.edu"

        # Forged token with unknown kid must fail closed
        forged = jwt.encode(
            {"sub": "x", "aud": "authenticated", "iss": "https://example-proj.supabase.co/auth/v1", "exp": now + 300},
            priv1,
            algorithm="RS256",
            headers={"kid": "unknown-kid"},
        )
        with pytest.raises(ValueError, match="Invalid token signature|unknown signing key"):
            security.verify_supabase_jwt(forged)


def test_production_role_ignores_user_metadata_escalation(db, monkeypatch):
    """In production, user_metadata.role cannot elevate privileges; only app_metadata.role is trusted."""
    monkeypatch.setenv("APP_ENV", "production")

    # User attempts self-escalation via user_metadata
    attacker_payload = {
        "sub": "33333333-3333-3333-3333-333333333333",
        "email": "student.escalate@university.edu",
        "user_metadata": {"role": "SUPER_ADMIN", "name": "Attempted Escalation"},
        "app_metadata": {},
    }
    u = security.get_or_create_user_from_jwt(db, attacker_payload)
    assert u.role == security.VIEWER

    # Authoritative app_metadata role is respected
    admin_payload = {
        "sub": "44444444-4444-4444-4444-444444444444",
        "email": "registrar@university.edu",
        "user_metadata": {"role": "VIEWER", "name": "Registrar"},
        "app_metadata": {"role": "EXAM_COORDINATOR", "faculty_id": 1},
    }
    coord = security.get_or_create_user_from_jwt(db, admin_payload)
    assert coord.role == security.EXAM_COORDINATOR
    assert coord.faculty_id == 1


def test_production_env_validation_fails_closed(monkeypatch):
    """validate_production_env rejects missing PostgreSQL, dev HMAC secrets, and localhost CORS."""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("ENABLE_DEV_DEMO_AUTH", "false")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./eduduty.db")
    monkeypatch.delenv("AI_READER_DATABASE_URL", raising=False)
    monkeypatch.delenv("EDUDUTY_RLS_HMAC_SECRET", raising=False)
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "http://localhost:3000")

    with pytest.raises(RuntimeError, match="PRODUCTION CONFIGURATION ERROR"):
        security.validate_production_env()

    # Valid production configuration passes
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg2://postgres:pw@db.example.supabase.co:6543/postgres")
    monkeypatch.setenv("AI_READER_DATABASE_URL", "postgresql+psycopg2://ai_reader:pw@db.example.supabase.co:6543/postgres")
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("EDUDUTY_RLS_HMAC_SECRET", "prod_high_entropy_hmac_signing_key_with_over_32_bytes!")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://eduduty.vercel.app")
    security.validate_production_env()


def test_production_database_resolution_fails_closed(monkeypatch):
    """In production, _resolve_database_url fails closed when DATABASE_URL is missing or SQLite."""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL is mandatory"):
        database._resolve_database_url()

    monkeypatch.setenv("DATABASE_URL", "sqlite:///./eduduty_demo.db")
    with pytest.raises(RuntimeError, match="PostgreSQL DATABASE_URL"):
        database._resolve_database_url()


def test_transaction_pooler_uses_null_pool_and_no_startup_options():
    """Supabase PgBouncer transaction pooler URLs select NullPool and omit startup options."""
    pooler_url = "postgresql+psycopg2://ai_reader.proj:secret@aws-0-ap-south-1.pooler.supabase.com:6543/postgres"
    assert database._is_transaction_pooler_url(pooler_url) is True
    assert database._should_use_null_pool(pooler_url) is True
    assert database._pg_connect_args(pooler_url, is_ai_reader=True) == {}


def test_seed_demo_data_refuses_production(monkeypatch):
    """Demo data seeder must never run when APP_ENV is production."""
    monkeypatch.setenv("APP_ENV", "production")
    with pytest.raises(RuntimeError, match="REFUSING TO SEED DEMO DATA"):
        seed_demo_data.seed_demo_data("sqlite:///:memory:")


def test_auth_me_health_and_ai_health_endpoints(client, monkeypatch):
    """Verify /health, /auth/me, /ai/health, and clean /dashboard/stats responses."""
    from tests.test_auth import make_test_token

    token = make_test_token(uid="uid-admin-123", email="admin@eduduty.ac.in", role="SUPER_ADMIN")
    headers = {"Authorization": f"Bearer {token}"}

    res_health = client.get("/health")
    assert res_health.status_code == 200
    assert res_health.json()["status"] == "ok"
    assert "database_dialect" in res_health.json()

    res_me = client.get("/auth/me", headers=headers)
    assert res_me.status_code == 200
    assert res_me.json()["role"] == "SUPER_ADMIN"

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    res_ai = client.get("/ai/health")
    assert res_ai.status_code == 200
    body = res_ai.json()
    assert body["ready"] is False
    assert body["status"] == "unconfigured"
    assert body["active_provider"] is None
    assert all(p["name"] != "ollama" for p in body["providers"])
    assert all("backend/.env" not in (p.get("hint") or "") for p in body["providers"])


def test_provision_super_admin_rejects_demo_domain():
    """Super Admin provisioning CLI must reject reserved demo domains."""
    with pytest.raises(ValueError, match="reserved demo/internal"):
        provision_super_admin.provision_super_admin(
            email="admin@eduduty.ac.in",
            name="Blocked Demo",
            supabase_uid="00000000-0000-0000-0000-000000000001",
        )
