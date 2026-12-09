import asyncio
import zoneinfo
from datetime import datetime, timezone, timedelta
from app.db import create_supabase
from collections import defaultdict
from app.services.push_service import send_push_notification
from app.config import settings
from app.services.membership_service import get_all_tiers_map, resolve_effective_tier_id
from app.services import scan_cache
from app.pg import get_pool
from app.pg_queries import (
    load_active_alerts_for_engine_pg,
    fetch_availability_for_group_pg,
    existing_notifications_pg,
    insert_notifications_pg,
    course_names_pg,
    push_tokens_pg,
    uncounted_alerts_pg,
    get_lifetime_alerts_created_pg,
    set_lifetime_alerts_created_pg,
    mark_alerts_counted_pg,
    expired_recurring_alerts_pg,
    update_alert_rollover_pg,
    get_all_tiers_pg,
)
from app.pg_verify import compare as pg_compare


async def count_lifetime_alerts():
    """
    Flip counted_toward_lifetime -> true for any alert that has survived the
    grace period, incrementing the owning user's lifetime_alerts_created by
    however many cleared the window since the last run.

    Runs hourly (see scheduler/jobs.py). This is the only writer of
    lifetime_alerts_created, so the read-then-write per user below can't race.
    """
    supabase = await create_supabase()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=settings.FREE_LIFETIME_ALERT_GRACE_HOURS)

    if settings.USE_DIRECT_PG:
        pool = get_pool()
        rows = await uncounted_alerts_pg(pool, cutoff)
        if not rows:
            return
        alert_ids_by_user = defaultdict(list)
        for row in rows:
            alert_ids_by_user[row["user_id"]].append(row["id"])
        for user_id, alert_ids in alert_ids_by_user.items():
            current = await get_lifetime_alerts_created_pg(pool, user_id)
            await set_lifetime_alerts_created_pg(pool, user_id, current + len(alert_ids))
            await mark_alerts_counted_pg(pool, alert_ids)
        print(f"[LifetimeAlerts] Counted {len(rows)} alert(s) across {len(alert_ids_by_user)} user(s).")
        return

    cutoff_iso = cutoff.isoformat()
    res = await (
        supabase.table("alerts")
        .select("id, user_id")
        .eq("counted_toward_lifetime", False)
        .lte("created_at", cutoff_iso)
        .execute()
    )
    rows = res.data or []

    if settings.PG_SHADOW_VERIFY:
        try:
            pg_rows = await uncounted_alerts_pg(get_pool(), cutoff)
            pg_compare("uncounted_alerts", rows, pg_rows)
        except Exception as e:
            print(f"[PGVerify] uncounted_alerts shadow call failed: {e}")

    if not rows:
        return

    alert_ids_by_user = defaultdict(list)
    for row in rows:
        alert_ids_by_user[row["user_id"]].append(row["id"])

    for user_id, alert_ids in alert_ids_by_user.items():
        profile_res = await (
            supabase.table("user_profiles")
            .select("lifetime_alerts_created")
            .eq("id", user_id)
            .single()
            .execute()
        )
        current = (profile_res.data or {}).get("lifetime_alerts_created") or 0

        await (
            supabase.table("user_profiles")
            .update({"lifetime_alerts_created": current + len(alert_ids)})
            .eq("id", user_id)
            .execute()
        )
        await (
            supabase.table("alerts")
            .update({"counted_toward_lifetime": True})
            .in_("id", alert_ids)
            .execute()
        )

    print(f"[LifetimeAlerts] Counted {len(rows)} alert(s) across {len(alert_ids_by_user)} user(s).")

async def rollover_recurring_alerts(supabase, now: datetime):
    """
    Find active recurring alerts that have expired, and roll them forward 7 days.
    """
    try:
        if settings.USE_DIRECT_PG:
            expired_alerts = await expired_recurring_alerts_pg(get_pool(), now)
        else:
            res = await (
                supabase.table("alerts")
                .select("id, date_from, date_to, start_time, end_time, courses!alerts_course_id_fkey(time_zone)")
                .eq("active", True)
                .eq("is_recurring", True)
                .lt("end_time", now.isoformat())
                .execute()
            )
            expired_alerts = res.data or []

            if settings.PG_SHADOW_VERIFY:
                try:
                    pg_rows = await expired_recurring_alerts_pg(get_pool(), now)
                    pg_compare("expired_recurring_alerts", expired_alerts, pg_rows)
                except Exception as e:
                    print(f"[PGVerify] expired_recurring_alerts shadow call failed: {e}")

        for alert in expired_alerts:
            tz_str = alert.get("courses", {}).get("time_zone", "UTC")
            tz = zoneinfo.ZoneInfo(tz_str)
            
            def add_7_days_local(iso_str):
                # Clean off 'Z' replacing it with +00:00 to use standard fromisoformat if needed,
                # but standard tee-time backend saves it as normal isoformat.
                # Just parse it and attach UTC:
                dt_utc = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
                if dt_utc.tzinfo is None:
                    dt_utc = dt_utc.replace(tzinfo=timezone.utc)
                # Convert to local timezone, add 7 days (preserves local wall time), convert back to UTC
                dt_local = dt_utc.astimezone(tz)
                dt_next_week = dt_local + timedelta(days=7)
                return dt_next_week.astimezone(timezone.utc).isoformat()
                
            def add_168_hours_utc(iso_str):
                dt_utc = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
                if dt_utc.tzinfo is None:
                    dt_utc = dt_utc.replace(tzinfo=timezone.utc)
                dt_next_utc = dt_utc + timedelta(days=7)
                return dt_next_utc.isoformat()

            new_date_from = add_168_hours_utc(alert["date_from"])
            new_date_to = add_168_hours_utc(alert["date_to"])
            new_start = add_7_days_local(alert["start_time"])
            new_end = add_7_days_local(alert["end_time"])
            
            if settings.USE_DIRECT_PG:
                await update_alert_rollover_pg(get_pool(), alert["id"], new_date_from, new_date_to, new_start, new_end)
            else:
                await (
                    supabase.table("alerts")
                    .update({
                        "date_from": new_date_from,
                        "date_to": new_date_to,
                        "start_time": new_start,
                        "end_time": new_end
                    })
                    .eq("id", alert["id"])
                    .execute()
                )
            print(f"[AlertRollover] Rolled over recurring alert {alert['id']} to next week.")
    except Exception as e:
        print(f"[AlertRollover] Error during recurring alert rollover: {e}")

def _matches_alert(row, start_dt, end_dt, players):
    """ In-memory filter so multiple alerts can share one fetched row set. """
    tee_dt = datetime.fromisoformat(row["tee_time"])
    if tee_dt.tzinfo is None:
        tee_dt = tee_dt.replace(tzinfo=timezone.utc)
    if tee_dt < start_dt or tee_dt > end_dt:
        return False
    if players is not None:
        # Pass through slots where spots_available is unknown (NULL) so providers
        # without player count data don't silently block notifications.
        spots = row.get("spots_available")
        if spots is not None and spots < players:
            return False
    return True


async def _fetch_availability_for_group(supabase, course_id, holes, min_start, max_end):
    """ One availability fetch shared by every alert on the same (course_id, holes). """
    if settings.USE_DIRECT_PG:
        data = await fetch_availability_for_group_pg(get_pool(), course_id, holes, min_start, max_end)
        return (course_id, holes), data

    res = await (
        supabase.table("availability")
        .select("id, course_id, tee_time, holes, spots_available")
        .eq("course_id", course_id)
        .eq("holes", holes)
        .eq("available", True)
        .gte("tee_time", min_start.isoformat())
        .lte("tee_time", max_end.isoformat())
        .execute()
    )
    data = res.data or []

    if settings.PG_SHADOW_VERIFY:
        try:
            pg_data = await fetch_availability_for_group_pg(get_pool(), course_id, holes, min_start, max_end)
            pg_compare(f"fetch_availability_for_group[{course_id},{holes}]", data, pg_data)
        except Exception as e:
            print(f"[PGVerify] fetch_availability_for_group shadow call failed: {e}")

    return (course_id, holes), data


async def process_single_alert(supabase, alert, now, summaries, rows=None):
    """
    Check one alert against already-fetched availability rows (or fetch them
    itself if `rows` isn't supplied) and queue any new notifications.

    `rows` lets run_alert_engine share a single availability fetch across every
    alert on the same (course_id, holes) instead of querying per alert.
    """
    course_id = alert["course_id"]
    holes = alert.get("holes")
    players = alert.get("players")  # None = Any
    alert_id = alert["id"]
    user_id = alert["user_id"]

    # User selected day in UTC
    start_dt = datetime.fromisoformat(alert['start_time']).astimezone(timezone.utc)
    end_dt = datetime.fromisoformat(alert['end_time']).astimezone(timezone.utc)

    if rows is None:
        _, rows = await _fetch_availability_for_group(supabase, course_id, holes, start_dt, end_dt)

    tee_times = [r for r in rows if _matches_alert(r, start_dt, end_dt, players)]
    if not tee_times:
        return

    # One query to fetch every existing notification for this alert's candidate
    # tee times, instead of one query per tee time.
    availability_ids = [t["id"] for t in tee_times]

    if settings.USE_DIRECT_PG:
        existing_rows = await existing_notifications_pg(get_pool(), alert_id, availability_ids)
    else:
        existing_res = await (
            supabase.table("alert_notifications")
            .select("availability_id, spots_available, sent_at")
            .eq("alert_id", alert_id)
            .in_("availability_id", availability_ids)
            .order("sent_at", desc=True)
            .execute()
        )
        existing_rows = existing_res.data or []

        if settings.PG_SHADOW_VERIFY:
            try:
                pg_rows = await existing_notifications_pg(get_pool(), alert_id, availability_ids)
                pg_compare(f"existing_notifications[{alert_id}]", existing_rows, pg_rows)
            except Exception as e:
                print(f"[PGVerify] existing_notifications shadow call failed: {e}")

    latest_by_availability_id = {}
    for row in existing_rows:
        aid = row["availability_id"]
        if aid not in latest_by_availability_id:  # first hit is latest (desc order)
            latest_by_availability_id[aid] = row.get("spots_available")

    inserts = []
    new_ids = []
    for tee in tee_times:
        current_spots = tee.get("spots_available")

        if tee["id"] in latest_by_availability_id:
            last_spots = latest_by_availability_id[tee["id"]]
            # Only re-notify if both values are known and spots increased
            # (e.g. a cancellation freed up more spots than before).
            if not (current_spots is not None and last_spots is not None and current_spots > last_spots):
                continue

        inserts.append({
            "alert_id": alert_id,
            "availability_id": tee["id"],
            "spots_available": current_spots,
            "via": "push",
            "status": "sent",
            "sent_at": now.isoformat()
        })
        new_ids.append(tee["id"])

    if inserts:
        # One bulk insert instead of one insert per tee time. Never dual-run
        # during shadow mode — this is a real write that drives push sends,
        # so it only ever executes on exactly one path.
        if settings.USE_DIRECT_PG:
            await insert_notifications_pg(get_pool(), inserts)
        else:
            await supabase.table("alert_notifications").insert(inserts).execute()

    if new_ids:
        summaries[alert_id] = {
            "course_id": course_id,
            "count": len(new_ids),
            "user_id": user_id
        }

async def _load_active_alerts_for_engine(supabase, start_time):
    """
    Roll over expired recurring alerts, then fetch every active alert (all
    tiers) joined with its course/profile info. Shared via scan_cache since
    every membership tier currently runs this on the same 60s cadence — this
    is the one call that actually hits the DB; the other tiers' invocations
    within the same cycle reuse its result instead of re-querying.
    """
    await rollover_recurring_alerts(supabase, start_time)

    if settings.USE_DIRECT_PG:
        return await load_active_alerts_for_engine_pg(get_pool(), start_time)

    cutoff = (start_time - timedelta(days=1)).isoformat()
    query = (
        supabase.table("alerts")
        .select(
            "id, user_id, course_id, holes, players, start_time, end_time, date_from, date_to, "
            "courses!alerts_course_id_fkey(time_zone), "
            "user_profiles!alerts_user_id_fkey(membership_tier_id, bonus_tier_id, bonus_expires_at)"
        )
        .eq("active", True)
        .gte("date_to", cutoff)
        # Skip alerts the user manually muted (e.g. already booked elsewhere
        # that day) — excluded at the query level so they cost nothing in
        # this scan, not just filtered out after fetching.
        .or_(f"muted_until.is.null,muted_until.lte.{start_time.isoformat()}")
    )

    query_execute = await query.execute()
    data = query_execute.data or []

    if settings.PG_SHADOW_VERIFY:
        try:
            pg_data = await load_active_alerts_for_engine_pg(get_pool(), start_time)
            pg_compare("load_active_alerts_for_engine", data, pg_data)
        except Exception as e:
            print(f"[PGVerify] load_active_alerts_for_engine shadow call failed: {e}")

    return data


async def run_alert_engine(tier_id: int | None = None):
    """ Check all alerts vs. availability and queue new notifications. """
    start_time = datetime.now(timezone.utc)
    supabase = await create_supabase()
    summaries = {} # alert_id -> info

    print(f"[AlertEngine] Starting scan for tier={tier_id} at {start_time.isoformat()}...")

    alerts = await scan_cache.get_or_fetch(
        "active_alerts_for_engine",
        lambda: _load_active_alerts_for_engine(supabase, start_time),
    )

    if tier_id is not None:
        # A user on a temporary bonus grant (Weekend Pass, referral reward)
        # should get scanned at the bonus tier's frequency for as long as
        # it's active, not their real (slower) base tier.
        #
        # get_all_tiers_map itself is shared with user-facing routes (left on
        # REST, out of scope), so branch here rather than inside it.
        if settings.USE_DIRECT_PG:
            tiers_by_id = {t["id"]: t for t in await get_all_tiers_pg(get_pool())}
        else:
            tiers_by_id = await get_all_tiers_map(supabase)
            if settings.PG_SHADOW_VERIFY:
                try:
                    pg_tiers = {t["id"]: t for t in await get_all_tiers_pg(get_pool())}
                    pg_compare("get_all_tiers", tiers_by_id, pg_tiers)
                except Exception as e:
                    print(f"[PGVerify] get_all_tiers shadow call failed: {e}")

        def effective_tier_for(alert):
            prof = alert.get("user_profiles") or {}
            return resolve_effective_tier_id(
                tiers_by_id, prof.get("membership_tier_id"), prof.get("bonus_tier_id"), prof.get("bonus_expires_at")
            )

        alerts = [a for a in alerts if effective_tier_for(a) == tier_id]
        print(f"[AlertEngine] Processing tier {tier_id}: {len(alerts)} alerts")

    if not alerts:
        return

    # Group alerts sharing a (course_id, holes) pair so they share a single
    # availability fetch instead of one query per alert.
    windows = {}  # alert_id -> (start_dt, end_dt)
    groups = defaultdict(list)  # (course_id, holes) -> [alert_id, ...]
    for alert in alerts:
        start_dt = datetime.fromisoformat(alert["start_time"]).astimezone(timezone.utc)
        end_dt = datetime.fromisoformat(alert["end_time"]).astimezone(timezone.utc)
        windows[alert["id"]] = (start_dt, end_dt)
        groups[(alert["course_id"], alert.get("holes"))].append(alert["id"])

    by_id = {a["id"]: a for a in alerts}
    fetches = [
        _fetch_availability_for_group(
            supabase,
            course_id,
            holes,
            min(windows[aid][0] for aid in alert_ids),
            max(windows[aid][1] for aid in alert_ids),
        )
        for (course_id, holes), alert_ids in groups.items()
    ]
    group_rows = dict(await asyncio.gather(*fetches))

    # Parallelize alert checks, each reusing its group's already-fetched rows.
    tasks = [
        process_single_alert(
            supabase,
            by_id[aid],
            start_time,
            summaries,
            rows=group_rows[(by_id[aid]["course_id"], by_id[aid].get("holes"))],
        )
        for aid in by_id
    ]
    await asyncio.gather(*tasks)

    # Batch-fetch course names and push tokens once for this whole cycle
    # instead of two queries per matched alert — this runs every scan
    # interval (as tight as 60s on Pro), so avoiding N*2 round trips here
    # matters a lot more than it would on a one-off endpoint.
    if summaries:
        course_ids = list({info["course_id"] for info in summaries.values()})
        user_ids = list({info["user_id"] for info in summaries.values()})

        if settings.USE_DIRECT_PG:
            pool = get_pool()
            course_names = await course_names_pg(pool, course_ids)
            push_tokens = await push_tokens_pg(pool, user_ids)
        else:
            courses_res = await supabase.table("courses").select("id, name").in_("id", course_ids).execute()
            course_names = {c["id"]: c["name"] for c in (courses_res.data or [])}

            tokens_res = await supabase.table("user_profiles").select("id, expo_push_token").in_("id", user_ids).execute()
            push_tokens = {u["id"]: u.get("expo_push_token") for u in (tokens_res.data or [])}

            if settings.PG_SHADOW_VERIFY:
                try:
                    pool = get_pool()
                    pg_compare("course_names", course_names, await course_names_pg(pool, course_ids))
                    pg_compare("push_tokens", push_tokens, await push_tokens_pg(pool, user_ids))
                except Exception as e:
                    print(f"[PGVerify] course_names/push_tokens shadow call failed: {e}")

        notif_tasks = [
            send_summary_notification(alert_id, info, start_time, course_names, push_tokens)
            for alert_id, info in summaries.items()
        ]
        await asyncio.gather(*notif_tasks)

async def send_summary_notification(alert_id, info, engine_start_time, course_names, push_tokens):
    """ Helper to send push using the caller's already-fetched course/token maps. """
    course_name = course_names.get(info["course_id"], "Course")
    user_id = info["user_id"]
    title = f"{course_name}: {info['count']} opening(s)!"
    body = f"We found {info['count']} new tee time(s) matching your alert."

    token = push_tokens.get(user_id)
    if token:
        try:
            # We must pass the alert_id explicitly in the 'data' structure
            extra_data = {"alertId": str(alert_id)}
            await send_push_notification(token, title, body, data=extra_data)
            now = datetime.now(timezone.utc)
            latency = (now - engine_start_time).total_seconds()
            print(f"[AlertEngine] Latency: {latency:.2f}s | Notified alert {alert_id} for user {user_id}")
        except Exception as e:
            print(f"[AlertEngine] Error sending for alert {alert_id}: {e}")
    else:
        print(f"[AlertEngine] No token for user {user_id}")

async def get_user_push_token(user_id: str) -> str | None:
    """ Fetch saved Expo push token for a user. """
    supabase = await create_supabase()
    res = await (
        supabase.table("user_profiles")
        .select("expo_push_token")
        .eq("id", user_id)
        .single()
        .execute()
    )

    return (res.data or {}).get("expo_push_token")