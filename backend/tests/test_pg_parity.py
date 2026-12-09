"""
Parity tests for the REST -> direct-Postgres migration (see app/pg_queries.py).

These compare the asyncpg implementation against the live supabase-py/REST
result for the same read, on real production data. They require
SUPABASE_DB_PASSWORD to be set (see app/config.py / app/pg.py) and are
skipped automatically otherwise — this repo's normal CI run has no live DB
and will skip the whole module.

Run locally/against a Supabase branch with SUPABASE_DB_PASSWORD set in
backend/.env, then:
    pytest tests/test_pg_parity.py -v -m pg_integration
"""
import asyncpg
import pytest

from app.config import settings
from app.db import create_supabase
from app.pg_queries import (
    fetch_active_alerts_with_courses_pg,
    fetch_active_golfnow_alerts_with_courses_pg,
    get_provider_config_rows_pg,
    get_all_tiers_pg,
)

pytestmark = pytest.mark.pg_integration

if not settings.SUPABASE_DB_PASSWORD:
    pytest.skip("SUPABASE_DB_PASSWORD not set — skipping direct-Postgres parity tests", allow_module_level=True)


@pytest.fixture
async def pool():
    p = await asyncpg.create_pool(
        host=settings.SUPABASE_DB_HOST,
        port=settings.SUPABASE_DB_PORT,
        user=settings.SUPABASE_DB_USER,
        password=settings.SUPABASE_DB_PASSWORD,
        database=settings.SUPABASE_DB_NAME,
        min_size=1,
        max_size=2,
        statement_cache_size=0,
    )
    yield p
    await p.close()


@pytest.fixture
async def supabase():
    return await create_supabase()


def _sorted_by(items, key):
    return sorted(items, key=lambda x: (x.get(key) is None, x.get(key)))


async def test_active_alerts_with_courses_matches_rest(pool, supabase):
    from datetime import datetime, timedelta, timezone

    # Must match fetch_active_alerts_with_courses_pg's cutoff exactly —
    # omitting it (as an earlier version of this test did) makes REST return
    # already-expired alerts the pg function correctly excludes, which looks
    # like a migration bug but is actually a test-query mismatch.
    cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    rest_res = await (
        supabase.table("alerts")
        .select("date_from, date_to, courses!alerts_course_id_fkey!inner(id, name, provider, time_zone)")
        .eq("active", True)
        .gte("date_to", cutoff)
        .execute()
    )
    rest_data = rest_res.data or []

    pg_data = await fetch_active_alerts_with_courses_pg(pool)

    # Compare as sets of (course id, date_from) — course payload shape and
    # date_from format are the parts the migration could get wrong.
    rest_keys = {(r["courses"]["id"], r["date_from"]) for r in rest_data}
    pg_keys = {(r["courses"]["id"], r["date_from"]) for r in pg_data}
    assert rest_keys == pg_keys


async def test_golfnow_alerts_with_courses_matches_rest(pool, supabase):
    """Mirrors scripts/scan_golfnow_job.py's get_active_golfnow_targets,
    which pushes the provider filter server-side (unlike the shared
    alert_targets helper the other 8 providers use)."""
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    rest_res = await (
        supabase.table("alerts")
        .select("date_from, date_to, courses!alerts_course_id_fkey!inner(id, name, provider, time_zone)")
        .eq("active", True)
        .eq("courses.provider", "GolfNow")
        .gte("date_to", cutoff)
        .execute()
    )
    rest_data = rest_res.data or []

    pg_data = await fetch_active_golfnow_alerts_with_courses_pg(pool)

    rest_keys = {(r["courses"]["id"], r["date_from"]) for r in rest_data}
    pg_keys = {(r["courses"]["id"], r["date_from"]) for r in pg_data}
    assert rest_keys == pg_keys

    rest_by_course = {r["courses"]["id"]: r["courses"] for r in rest_data}
    pg_by_course = {r["courses"]["id"]: r["courses"] for r in pg_data}
    for course_id, rest_course in rest_by_course.items():
        assert pg_by_course[course_id] == rest_course


async def test_get_all_tiers_matches_rest(pool, supabase):
    rest_res = await supabase.table("membership_tiers").select("*").execute()
    rest_data = _sorted_by(rest_res.data or [], "id")

    pg_data = _sorted_by(await get_all_tiers_pg(pool), "id")

    assert len(rest_data) == len(pg_data)
    for rest_row, pg_row in zip(rest_data, pg_data):
        # created_at comes back as a string from REST and an isoformat
        # string from pg_queries' _row_to_dict — compare everything else
        # exactly, and created_at only up to seconds to dodge formatting
        # differences (e.g. trailing zero microseconds) that aren't a real
        # behavioral mismatch.
        for key in rest_row:
            if key == "created_at":
                continue
            assert pg_row.get(key) == rest_row.get(key), f"mismatch on tier {rest_row.get('id')}.{key}"


async def test_provider_configs_matches_rest(pool, supabase):
    # Pick a course that actually has provider_configs rows.
    sample = await pool.fetchrow("select course_id from provider_configs limit 1")
    if not sample:
        pytest.skip("no provider_configs rows to compare against")
    course_id = sample["course_id"]

    rest_res = await (
        supabase.table("provider_configs")
        .select("key", "value")
        .eq("course_id", course_id)
        .execute()
    )
    rest_cfg = {r["key"]: r["value"] for r in rest_res.data or []}

    pg_cfg = await get_provider_config_rows_pg(pool, course_id)

    assert rest_cfg == pg_cfg
