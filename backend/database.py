import os
from pathlib import Path
from dotenv import load_dotenv

# Ensure environment variables are loaded immediately
env_file = Path(__file__).resolve().parent / ".env"
if env_file.exists():
    load_dotenv(env_file)
else:
    load_dotenv()

from sqlalchemy import create_engine, text, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.pool import NullPool


def is_production_env() -> bool:
    """Return True when APP_ENV or ENVIRONMENT indicates production."""
    app_env = os.getenv("APP_ENV", os.getenv("ENVIRONMENT", "development")).strip().lower()
    return app_env in ("production", "prod")


def _is_transaction_pooler_url(url: str) -> bool:
    """Detect Supabase/PgBouncer transaction-mode pooler URLs."""
    lower = (url or "").lower()
    return ":6543" in lower or "pooler.supabase.com" in lower


def _should_use_null_pool(url: str) -> bool:
    """Use NullPool in serverless / production / transaction-pooler environments."""
    if not url.startswith("postgresql"):
        return False
    mode = os.getenv("DB_POOL_MODE", "").strip().lower()
    if mode in ("null", "serverless", "transaction"):
        return True
    return is_production_env() or bool(os.getenv("VERCEL")) or _is_transaction_pooler_url(url)


def _pg_connect_args(url: str, *, is_ai_reader: bool = False) -> dict:
    """Build driver-compatible PostgreSQL connect_args for direct or transaction-pooled connections."""
    args: dict = {}
    is_pg8000 = "+pg8000" in url or "pg8000" in url
    is_psycopg3 = "+psycopg://" in url or url.startswith("postgresql+psycopg:")

    if is_psycopg3 and _is_transaction_pooler_url(url):
        # PgBouncer transaction pooling does not preserve server-side prepared statements
        args["prepare_threshold"] = None

    if is_ai_reader and not is_pg8000 and not _is_transaction_pooler_url(url):
        # Startup options are rejected by PgBouncer transaction poolers; direct connections can enforce both
        args["options"] = "-c default_transaction_read_only=on"

    return args

DB_PATH = Path(__file__).resolve().parent / "eduduty.db"


def _normalize_postgres_url(url: str) -> str:
    """Normalize PostgreSQL scheme and driver for Vercel/Supabase compatibility."""
    clean = (url or "").strip()
    if clean.startswith("postgres://"):
        clean = "postgresql://" + clean[len("postgres://"):]
    if clean.startswith("postgresql://"):
        # Default SQLAlchemy dialect uses psycopg2; fall back to psycopg (v3) when psycopg2 is absent
        try:
            import psycopg2  # noqa: F401
        except ImportError:
            clean = "postgresql+psycopg://" + clean[len("postgresql://"):]
    elif clean.startswith("postgresql+psycopg2://"):
        try:
            import psycopg2  # noqa: F401
        except ImportError:
            clean = "postgresql+psycopg://" + clean[len("postgresql+psycopg2://"):]

    # Strip Vercel-Supabase integration's non-standard &supa=... parameter if copied verbatim
    if "supa=" in clean and "?" in clean:
        base, query = clean.split("?", 1)
        params = [p for p in query.split("&") if p and not p.startswith("supa=")]
        clean = f"{base}?{'&'.join(params)}" if params else base
    return clean


def _resolve_database_url() -> str:
    """Pick a working database.

    1. DATABASE_URL env var wins if set (mandatory PostgreSQL in production).
    2. In non-production, try local PostgreSQL (Supabase-local default port 54322).
    3. In non-production, fall back to a local SQLite file so dev boots with zero setup.
    """
    env_url = os.getenv("DATABASE_URL")
    if env_url:
        env_url = env_url.strip()
        if is_production_env() and not (env_url.startswith("postgresql") or env_url.startswith("postgres://")):
            raise RuntimeError(
                "CONFIGURATION ERROR: Production deployments require a PostgreSQL DATABASE_URL. "
                "SQLite databases are forbidden in production."
            )
        if env_url.startswith("sqlite:///") and (env_url.endswith("./eduduty.db") or env_url.endswith("eduduty.db")):
            return f"sqlite:///{DB_PATH.as_posix()}"
        if env_url.startswith("postgres"):
            env_url = _normalize_postgres_url(env_url)
        print("database: using DATABASE_URL from environment", flush=True)
        return env_url

    if is_production_env():
        raise RuntimeError(
            "CONFIGURATION ERROR: DATABASE_URL is mandatory in production environments. "
            "Failing closed instead of falling back to local development databases."
        )

    pg_url = "postgresql+psycopg2://postgres:postgres@localhost:54322/postgres"
    try:
        import psycopg2
        conn = psycopg2.connect(
            host="localhost",
            port=54322,
            user="postgres",
            password="postgres",
            dbname="postgres",
            connect_timeout=2,
        )
        conn.close()
        print("database: using PostgreSQL at localhost:54322", flush=True)
        return pg_url
    except Exception:
        print(
            "database: PostgreSQL not reachable; "
            "using local SQLite file eduduty.db",
            flush=True,
        )
        return f"sqlite:///{DB_PATH.as_posix()}"


SQLALCHEMY_DATABASE_URL = _resolve_database_url()
print(f"database: using {SQLALCHEMY_DATABASE_URL}", flush=True)

connect_args = {}
engine_kwargs = {}
if SQLALCHEMY_DATABASE_URL.startswith("sqlite"):
    # Needed for FastAPI's threaded request handling
    connect_args = {"check_same_thread": False}
elif SQLALCHEMY_DATABASE_URL.startswith("postgresql"):
    connect_args = _pg_connect_args(SQLALCHEMY_DATABASE_URL, is_ai_reader=False)
    if _should_use_null_pool(SQLALCHEMY_DATABASE_URL):
        engine_kwargs["poolclass"] = NullPool
    else:
        engine_kwargs["pool_pre_ping"] = True

engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args=connect_args, **engine_kwargs)

# SQLite performance tuning applied once per new connection
if SQLALCHEMY_DATABASE_URL.startswith('sqlite'):
    from sqlalchemy import event as _sa_event

    @_sa_event.listens_for(engine, 'connect')
    def _set_sqlite_pragmas(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute('PRAGMA journal_mode=WAL;')
        cur.execute('PRAGMA cache_size=-65536;')
        cur.execute('PRAGMA synchronous=NORMAL;')
        cur.execute('PRAGMA temp_store=MEMORY;')
        cur.execute('PRAGMA mmap_size=268435456;')
        cur.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_readonly_engine():
    url = _resolve_database_url()
    if url.startswith("sqlite"):
        ro_uri = f"file:{DB_PATH.as_posix()}?mode=ro&uri=true"
        return create_engine(f"sqlite:///{ro_uri}", connect_args={"uri": True, "check_same_thread": False})
    else:
        return create_engine(url, connect_args=_pg_connect_args(url, is_ai_reader=True))

_readonly_engine = None


def get_readonly_connection():
    global _readonly_engine
    if _readonly_engine is None:
        _readonly_engine = get_readonly_engine()
    conn = _readonly_engine.connect()
    if str(_readonly_engine.url).startswith("sqlite"):
        conn.execute(text("PRAGMA query_only=ON;"))
    return conn


def _resolve_ai_reader_database_url() -> str:
    """
    Pick a dedicated read-only database URL for AI read query execution.

    1. AI_READER_DATABASE_URL or AI_DATABASE_URL env var wins if set.
    2. In production PostgreSQL environments, a dedicated AI_READER_DATABASE_URL is mandatory.
       Fails closed with a RuntimeError if missing to prevent superuser privilege leakage.
    3. In local dev/test or SQLite environments, falls back with session-level read-only enforcement.
    """
    env_url = os.getenv("AI_READER_DATABASE_URL") or os.getenv("AI_DATABASE_URL")
    if env_url:
        env_url = env_url.strip()
        if is_production_env() and not (env_url.startswith("postgresql") or env_url.startswith("postgres://")):
            raise RuntimeError(
                "CONFIGURATION ERROR: Production AI_READER_DATABASE_URL must be a PostgreSQL URL."
            )
        if env_url.startswith("postgres"):
            env_url = _normalize_postgres_url(env_url)
        print("database: using AI_READER_DATABASE_URL from environment", flush=True)
        return env_url

    # Check if primary database is PostgreSQL
    if SQLALCHEMY_DATABASE_URL.startswith("postgresql"):
        app_env = os.getenv("APP_ENV", os.getenv("ENVIRONMENT", "production")).strip().lower()
        if app_env not in ("development", "dev", "test", "testing"):
            raise RuntimeError(
                "CONFIGURATION ERROR: Dedicated AI_READER_DATABASE_URL is mandatory for "
                "PostgreSQL operation in production. Falling back to primary application "
                "credentials is strictly forbidden."
            )
        print("database: warning: using primary database URL for AI reader in development/test", flush=True)

    return SQLALCHEMY_DATABASE_URL


AI_READER_DATABASE_URL = _resolve_ai_reader_database_url()

ai_reader_connect_args = {}
ai_reader_execution_options = {}
ai_reader_engine_kwargs = {}

if AI_READER_DATABASE_URL.startswith("sqlite"):
    ai_reader_connect_args = {"check_same_thread": False}
elif AI_READER_DATABASE_URL.startswith("postgresql"):
    # Enforce PostgreSQL server-side read-only transactions across all PostgreSQL dialects and poolers
    ai_reader_execution_options = {"postgresql_readonly": True}
    ai_reader_connect_args = _pg_connect_args(AI_READER_DATABASE_URL, is_ai_reader=True)
    if _should_use_null_pool(AI_READER_DATABASE_URL):
        ai_reader_engine_kwargs["poolclass"] = NullPool
    else:
        ai_reader_engine_kwargs["pool_pre_ping"] = True

ai_reader_engine = create_engine(
    AI_READER_DATABASE_URL,
    connect_args=ai_reader_connect_args,
    execution_options=ai_reader_execution_options,
    **ai_reader_engine_kwargs,
)

# If SQLite is used (local dev/test), enforce PRAGMA query_only = ON at engine level
if AI_READER_DATABASE_URL.startswith("sqlite"):
    @event.listens_for(ai_reader_engine, "connect")
    def _set_sqlite_read_only(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA query_only = ON;")
        cursor.close()

AIReaderSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=ai_reader_engine)


def get_ai_db():
    """
    FastAPI dependency for obtaining an isolated read-only AI reader database session.
    Routes all AI read operations exclusively through ai_reader_engine.
    """
    db = AIReaderSessionLocal()
    try:
        yield db
    finally:
        db.close()