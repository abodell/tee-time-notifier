from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    """
    Central configuration for environment variables
    """

    ENABLE_SCHEDULER: bool = False
    SCAN_INTERVAL_SECONDS: int = 60
    ENVIRONMENT: str = "development"
    GOOGLE_MAPS_API_KEY: str = ""
    GITHUB_PAT: str = ""
    GITHUB_OWNER: str = "abodell"
    GITHUB_REPO: str = "tee-time-notifier"
    FOREUP_USERNAME: str = ""
    FOREUP_PASSWORD: str = ""
    FREE_LIFETIME_ALERT_LIMIT: int = 3
    # An alert only counts toward the lifetime cap once it's survived this long.
    # Deleting a mistaken/test alert shortly after creating it shouldn't cost
    # a free user one of their 3 lifetime slots.
    FREE_LIFETIME_ALERT_GRACE_HOURS: int = 36
    WEEKEND_PASS_PRODUCT_ID: str = "teesignal_weekend_pass"
    WEEKEND_PASS_DAYS: int = 7

    # Use the server-side prune_stale_availability() RPC instead of the old
    # select-then-diff-in-python-then-delete pattern. Flip to False to
    # instantly revert to the old behavior without a redeploy.
    SERVER_SIDE_PRUNE: bool = True

    # Session-pooler Postgres connection, as discrete fields rather than a
    # single DSN string — the DB password can contain characters (!, ?)
    # that are easy to mis-percent-encode in a URL; asyncpg takes these
    # directly with no encoding involved. Required when USE_DIRECT_PG or
    # PG_SHADOW_VERIFY is on. Not the REST/PostgREST URL/key.
    SUPABASE_DB_HOST: str = "aws-0-us-west-2.pooler.supabase.com"
    SUPABASE_DB_PORT: int = 5432
    SUPABASE_DB_USER: str = "postgres.qyelxuobyauwsvcqpwxa"
    SUPABASE_DB_NAME: str = "postgres"
    SUPABASE_DB_PASSWORD: str = ""

    # Route the scheduler's own DB traffic (scans + alert engine) through a
    # direct asyncpg connection instead of supabase-py/REST, so it stops
    # counting against Supabase's Log Ingestion (edge_logs) quota. Flip to
    # False to instantly revert to REST without a redeploy. See
    # app/pg_queries.py and the USE_DIRECT_PG branches next to each migrated
    # call site.
    USE_DIRECT_PG: bool = False

    # When True, every migrated call site ALSO runs the asyncpg version of a
    # read query and diffs it against the REST result, logging any mismatch.
    # Purely observational — never affects which result is actually used.
    # Meant to be run in prod with USE_DIRECT_PG=False to prove parity before
    # flipping USE_DIRECT_PG on.
    PG_SHADOW_VERIFY: bool = False

    class Config:
        env_file = ".env"
        case_sensitive = True
        extra = "ignore"

settings = Settings()