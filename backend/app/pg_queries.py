"""
Direct-Postgres equivalents of the supabase-py/REST calls used by the
scheduler (provider scanners + alert engine). Every function here is a 1:1
behavioral mirror of a specific REST call site — same filters, same joins,
same return shape (dicts keyed the same way the supabase-py response.data
rows are) — so call sites can branch on settings.USE_DIRECT_PG without
changing any downstream logic.

Each function takes an asyncpg Pool (see app/pg.py) as its first argument.
"""
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional, Set, Tuple

import asyncpg


def _normalize_value(v):
    """asyncpg auto-decodes uuid/timestamptz columns into UUID/datetime
    objects; REST returns plain strings for both. UUID('x') == 'x' is False
    in Python, so leaving these undecoded is a real equality-breaking bug
    waiting to happen wherever an id crosses between a pg-sourced and a
    REST-sourced value (e.g. dict lookups, caching) — not just a shadow-mode
    cosmetic mismatch."""
    if isinstance(v, (datetime, uuid.UUID)):
        return str(v) if isinstance(v, uuid.UUID) else v.isoformat()
    return v


def _row_to_dict(row: asyncpg.Record) -> dict:
    return {k: _normalize_value(v) for k, v in dict(row).items()}


# ---------------------------------------------------------------------------
# availability_sync.prune_stale
# ---------------------------------------------------------------------------

def _keep_payload(scanned_keys: Iterable[Tuple[str, int]]) -> str:
    return json.dumps([{"tee_time": t, "holes": h} for t, h in scanned_keys])


async def prune_stale_candidates_pg(
    pool: asyncpg.Pool,
    course_id: int,
    start_utc: datetime,
    end_utc: datetime,
    scanned_keys: Set[Tuple[str, int]],
) -> list:
    """Read-only dry run of prune_stale_availability's DELETE predicate — same
    WHERE clause, no mutation. Used only for shadow-mode comparison: must be
    called BEFORE the real (REST) delete runs, since calling it after would
    find nothing left to delete and look like a false mismatch."""
    rows = await pool.fetch(
        """
        select a.id
        from availability a
        where a.course_id = $1
          and a.tee_time >= $2 and a.tee_time <= $3
          and not exists (
            select 1 from jsonb_to_recordset($4::jsonb) as k(tee_time timestamptz, holes int)
            where k.tee_time = a.tee_time and k.holes = a.holes
          )
        """,
        course_id,
        start_utc,
        end_utc,
        _keep_payload(scanned_keys),
    )
    return [r[0] for r in rows]


async def prune_stale_pg(
    pool: asyncpg.Pool,
    course_id: int,
    start_utc: datetime,
    end_utc: datetime,
    scanned_keys: Set[Tuple[str, int]],
) -> list:
    """Mirrors availability_sync.prune_stale's RPC branch — calls the same
    prune_stale_availability() Postgres function directly instead of via
    supabase.rpc(). Returns the list of deleted ids (RPC returns SETOF bigint)."""
    rows = await pool.fetch(
        "select * from prune_stale_availability($1, $2, $3, $4::jsonb)",
        course_id,
        start_utc,
        end_utc,
        _keep_payload(scanned_keys),
    )
    return [r[0] for r in rows]


# ---------------------------------------------------------------------------
# availability upsert (every provider's normalize_and_store)
# ---------------------------------------------------------------------------

async def upsert_availability_pg(pool: asyncpg.Pool, rows: list[dict]) -> None:
    """Mirrors `supabase.table("availability").upsert(payload,
    on_conflict="course_id, tee_time, holes", returning="minimal")`.
    `rows` are TeeTime.to_dict()-shaped dicts: course_id, tee_time (iso str),
    price, holes, available, data, spots_available — `data` is optional
    (EagleClub's rows omit it). PostgREST's upsert only sets columns present
    in the payload, so on conflict it leaves `data` untouched when a row
    omits it rather than nulling it out; coalesce replicates that exactly
    (no provider in this codebase ever sends an explicit null `data`, so
    "missing" and "None" are the same case here)."""
    if not rows:
        return
    await pool.executemany(
        """
        insert into availability (course_id, tee_time, price, holes, available, data, spots_available)
        values ($1, $2, $3, $4, $5, $6::jsonb, $7)
        on conflict (course_id, tee_time, holes) do update set
            price = excluded.price,
            available = excluded.available,
            data = coalesce(excluded.data, availability.data),
            spots_available = excluded.spots_available
        """,
        [
            (
                r["course_id"],
                datetime.fromisoformat(r["tee_time"]) if isinstance(r["tee_time"], str) else r["tee_time"],
                r["price"],
                r["holes"],
                r["available"],
                # True SQL NULL (not the JSON-null string "null") when `data`
                # is absent, so coalesce() above actually falls through to
                # the existing column value instead of comparing a jsonb
                # null against it.
                json.dumps(r["data"]) if r.get("data") is not None else None,
                r.get("spots_available"),
            )
            for r in rows
        ],
    )


# ---------------------------------------------------------------------------
# provider_configs (shared shape across all 8 provider services)
# ---------------------------------------------------------------------------

async def get_provider_config_rows_pg(pool: asyncpg.Pool, course_id: int) -> dict:
    """Mirrors `supabase.table("provider_configs").select("key","value").eq("course_id", course_id)`.
    Returns the raw key->value dict; callers that need ForeUp's JSON-string
    parsing do it themselves, same as the REST path."""
    rows = await pool.fetch(
        "select key, value from provider_configs where course_id = $1",
        course_id,
    )
    return {r["key"]: r["value"] for r in rows}


async def find_provider_config_id_pg(pool: asyncpg.Pool, course_id: int, key: str) -> Optional[int]:
    row = await pool.fetchrow(
        "select id from provider_configs where course_id = $1 and key = $2",
        course_id,
        key,
    )
    return row["id"] if row else None


async def upsert_provider_config_value_pg(
    pool: asyncpg.Pool, course_id: int, key: str, value: str, provider: str
) -> None:
    """Mirrors ChronoGolf's course_uuid cache write (update-if-exists else insert)."""
    existing_id = await find_provider_config_id_pg(pool, course_id, key)
    if existing_id is not None:
        await pool.execute(
            "update provider_configs set value = $1 where course_id = $2 and key = $3",
            value,
            course_id,
            key,
        )
    else:
        await pool.execute(
            "insert into provider_configs (course_id, key, value, provider) values ($1, $2, $3, $4)",
            course_id,
            key,
            value,
            provider,
        )


# ---------------------------------------------------------------------------
# alert_targets.get_active_alerts_with_courses
# ---------------------------------------------------------------------------

async def fetch_active_alerts_with_courses_pg(pool: asyncpg.Pool) -> list[dict]:
    """Mirrors `alerts.select("date_from, date_to, courses!alerts_course_id_fkey!inner(id, name, provider, time_zone)").eq("active", True).gte("date_to", cutoff)`.
    `!inner` means an INNER join — alerts whose course is missing are excluded."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=1)
    rows = await pool.fetch(
        """
        select a.date_from, a.date_to,
               c.id as c_id, c.name as c_name, c.provider as c_provider, c.time_zone as c_time_zone
        from alerts a
        join courses c on c.id = a.course_id
        where a.active = true and a.date_to >= $1
        """,
        cutoff,
    )
    out = []
    for r in rows:
        out.append({
            "date_from": r["date_from"].isoformat() if isinstance(r["date_from"], datetime) else r["date_from"],
            "date_to": r["date_to"].isoformat() if isinstance(r["date_to"], datetime) else r["date_to"],
            "courses": {
                "id": r["c_id"],
                "name": r["c_name"],
                "provider": r["c_provider"],
                "time_zone": r["c_time_zone"],
            },
        })
    return out


async def fetch_active_golfnow_alerts_with_courses_pg(pool: asyncpg.Pool) -> list[dict]:
    """Mirrors scripts/scan_golfnow_job.py's get_active_golfnow_targets query:
    same inner join as fetch_active_alerts_with_courses_pg, but with the
    provider filter pushed server-side (`c.provider = 'GolfNow'`) rather than
    filtered in Python, matching `.eq("courses.provider", "GolfNow")`."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=1)
    rows = await pool.fetch(
        """
        select a.date_from, a.date_to,
               c.id as c_id, c.name as c_name, c.provider as c_provider, c.time_zone as c_time_zone
        from alerts a
        join courses c on c.id = a.course_id
        where a.active = true and a.date_to >= $1 and c.provider = 'GolfNow'
        """,
        cutoff,
    )
    out = []
    for r in rows:
        out.append({
            "date_from": r["date_from"].isoformat() if isinstance(r["date_from"], datetime) else r["date_from"],
            "date_to": r["date_to"].isoformat() if isinstance(r["date_to"], datetime) else r["date_to"],
            "courses": {
                "id": r["c_id"],
                "name": r["c_name"],
                "provider": r["c_provider"],
                "time_zone": r["c_time_zone"],
            },
        })
    return out


# ---------------------------------------------------------------------------
# alert_service._load_active_alerts_for_engine
# ---------------------------------------------------------------------------

async def load_active_alerts_for_engine_pg(pool: asyncpg.Pool, start_time: datetime) -> list[dict]:
    """Mirrors the alerts query in alert_service._load_active_alerts_for_engine:
    LEFT JOIN courses (for time_zone) and LEFT JOIN user_profiles (for tier
    resolution), matching the embedded-resource (non !inner) REST select, plus
    the muted_until OR-clause and the date_to >= cutoff filter."""
    cutoff = start_time - timedelta(days=1)
    rows = await pool.fetch(
        """
        select
            a.id, a.user_id, a.course_id, a.holes, a.players,
            a.start_time, a.end_time, a.date_from, a.date_to,
            c.time_zone as c_time_zone,
            up.membership_tier_id as up_membership_tier_id,
            up.bonus_tier_id as up_bonus_tier_id,
            up.bonus_expires_at as up_bonus_expires_at
        from alerts a
        left join courses c on c.id = a.course_id
        left join user_profiles up on up.id = a.user_id
        where a.active = true
          and a.date_to >= $1
          and (a.muted_until is null or a.muted_until <= $2)
        """,
        cutoff,
        start_time,
    )
    out = []
    for r in rows:
        out.append({
            "id": r["id"],
            "user_id": str(r["user_id"]),
            "course_id": r["course_id"],
            "holes": r["holes"],
            "players": r["players"],
            "start_time": r["start_time"].isoformat() if isinstance(r["start_time"], datetime) else r["start_time"],
            "end_time": r["end_time"].isoformat() if isinstance(r["end_time"], datetime) else r["end_time"],
            "date_from": r["date_from"].isoformat() if isinstance(r["date_from"], datetime) else r["date_from"],
            "date_to": r["date_to"].isoformat() if isinstance(r["date_to"], datetime) else r["date_to"],
            "courses": {"time_zone": r["c_time_zone"]} if r["c_time_zone"] is not None else {},
            "user_profiles": {
                "membership_tier_id": r["up_membership_tier_id"],
                "bonus_tier_id": r["up_bonus_tier_id"],
                "bonus_expires_at": (
                    r["up_bonus_expires_at"].isoformat()
                    if isinstance(r["up_bonus_expires_at"], datetime)
                    else r["up_bonus_expires_at"]
                ),
            },
        })
    return out


# ---------------------------------------------------------------------------
# alert_service._fetch_availability_for_group
# ---------------------------------------------------------------------------

async def fetch_availability_for_group_pg(
    pool: asyncpg.Pool, course_id: int, holes, min_start: datetime, max_end: datetime
) -> list[dict]:
    rows = await pool.fetch(
        """
        select id, course_id, tee_time, holes, spots_available
        from availability
        where course_id = $1 and holes = $2 and available = true
          and tee_time >= $3 and tee_time <= $4
        """,
        course_id,
        holes,
        min_start,
        max_end,
    )
    return [_row_to_dict(r) for r in rows]


# ---------------------------------------------------------------------------
# alert_service.process_single_alert — existing-notification lookup + insert
# ---------------------------------------------------------------------------

async def existing_notifications_pg(
    pool: asyncpg.Pool, alert_id: int, availability_ids: list
) -> list[dict]:
    rows = await pool.fetch(
        """
        select availability_id, spots_available, sent_at
        from alert_notifications
        where alert_id = $1 and availability_id = any($2::bigint[])
        order by sent_at desc
        """,
        alert_id,
        availability_ids,
    )
    return [_row_to_dict(r) for r in rows]


async def insert_notifications_pg(pool: asyncpg.Pool, inserts: list[dict]) -> None:
    if not inserts:
        return
    await pool.executemany(
        """
        insert into alert_notifications (alert_id, availability_id, spots_available, via, status, sent_at)
        values ($1, $2, $3, $4, $5, $6)
        """,
        [
            (
                i["alert_id"],
                i["availability_id"],
                i["spots_available"],
                i["via"],
                i["status"],
                datetime.fromisoformat(i["sent_at"]) if isinstance(i["sent_at"], str) else i["sent_at"],
            )
            for i in inserts
        ],
    )


# ---------------------------------------------------------------------------
# alert_service batch course-name / push-token lookups
# ---------------------------------------------------------------------------

async def course_names_pg(pool: asyncpg.Pool, course_ids: list) -> dict:
    rows = await pool.fetch("select id, name from courses where id = any($1::bigint[])", course_ids)
    return {r["id"]: r["name"] for r in rows}


async def push_tokens_pg(pool: asyncpg.Pool, user_ids: list) -> dict:
    rows = await pool.fetch(
        "select id, expo_push_token from user_profiles where id = any($1::uuid[])", user_ids
    )
    return {str(r["id"]): r["expo_push_token"] for r in rows}


# ---------------------------------------------------------------------------
# alert_service.count_lifetime_alerts
# ---------------------------------------------------------------------------

async def uncounted_alerts_pg(pool: asyncpg.Pool, cutoff: datetime) -> list[dict]:
    rows = await pool.fetch(
        "select id, user_id from alerts where counted_toward_lifetime = false and created_at <= $1",
        cutoff,
    )
    return [_row_to_dict(r) for r in rows]


async def get_lifetime_alerts_created_pg(pool: asyncpg.Pool, user_id) -> int:
    row = await pool.fetchrow(
        "select lifetime_alerts_created from user_profiles where id = $1", user_id
    )
    return (row["lifetime_alerts_created"] if row else None) or 0


async def set_lifetime_alerts_created_pg(pool: asyncpg.Pool, user_id, new_count: int) -> None:
    await pool.execute(
        "update user_profiles set lifetime_alerts_created = $1 where id = $2", new_count, user_id
    )


async def mark_alerts_counted_pg(pool: asyncpg.Pool, alert_ids: list) -> None:
    await pool.execute(
        "update alerts set counted_toward_lifetime = true where id = any($1::bigint[])", alert_ids
    )


# ---------------------------------------------------------------------------
# alert_service.rollover_recurring_alerts
# ---------------------------------------------------------------------------

async def expired_recurring_alerts_pg(pool: asyncpg.Pool, now: datetime) -> list[dict]:
    rows = await pool.fetch(
        """
        select a.id, a.date_from, a.date_to, a.start_time, a.end_time,
               c.time_zone as c_time_zone
        from alerts a
        left join courses c on c.id = a.course_id
        where a.active = true and a.is_recurring = true and a.end_time < $1
        """,
        now,
    )
    out = []
    for r in rows:
        out.append({
            "id": r["id"],
            "date_from": r["date_from"].isoformat() if isinstance(r["date_from"], datetime) else r["date_from"],
            "date_to": r["date_to"].isoformat() if isinstance(r["date_to"], datetime) else r["date_to"],
            "start_time": r["start_time"].isoformat() if isinstance(r["start_time"], datetime) else r["start_time"],
            "end_time": r["end_time"].isoformat() if isinstance(r["end_time"], datetime) else r["end_time"],
            "courses": {"time_zone": r["c_time_zone"]} if r["c_time_zone"] is not None else {},
        })
    return out


async def update_alert_rollover_pg(
    pool: asyncpg.Pool, alert_id: int, new_date_from: str, new_date_to: str, new_start: str, new_end: str
) -> None:
    await pool.execute(
        """
        update alerts set date_from = $1, date_to = $2, start_time = $3, end_time = $4
        where id = $5
        """,
        datetime.fromisoformat(new_date_from),
        datetime.fromisoformat(new_date_to),
        datetime.fromisoformat(new_start),
        datetime.fromisoformat(new_end),
        alert_id,
    )


# ---------------------------------------------------------------------------
# membership_service.expire_bonus_access / get_all_tiers_map, scheduler tiers
# ---------------------------------------------------------------------------

async def expired_bonus_profile_ids_pg(pool: asyncpg.Pool, now: datetime) -> list:
    """Read-only dry run of expire_bonus_access_pg's predicate, for shadow
    comparison — must be called BEFORE the real (REST) update runs, same
    reasoning as prune_stale_candidates_pg."""
    rows = await pool.fetch(
        "select id from user_profiles where bonus_expires_at < $1", now
    )
    return [r["id"] for r in rows]


async def expire_bonus_access_pg(pool: asyncpg.Pool, now: datetime) -> int:
    rows = await pool.fetch(
        """
        update user_profiles set bonus_tier_id = null, bonus_expires_at = null
        where bonus_expires_at < $1
        returning id
        """,
        now,
    )
    return len(rows)


async def get_all_tiers_pg(pool: asyncpg.Pool) -> list[dict]:
    """Mirrors `supabase.table("membership_tiers").select("*")`, used both by
    scheduler.py's startup tier fetch and membership_service.get_all_tiers_map."""
    rows = await pool.fetch("select * from membership_tiers")
    return [_row_to_dict(r) for r in rows]
