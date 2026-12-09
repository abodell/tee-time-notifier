from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import FastAPI
from .jobs import (
    scan_foreup_job,
    scan_chronogolf_job,
    scan_quick18_job,
    scan_golfnow_job,
    scan_eagleclub_job,
    scan_webtrac_job,
    scan_cps_job,
    scan_teeitup_job,
    scan_whoosh_job,
    run_alert_engine_for_tier,
    count_lifetime_alerts_job,
    expire_bonus_access_job,
)
from app.db import create_supabase
from app.config import settings
from app.pg import get_pool
from app.pg_queries import get_all_tiers_pg
from app.pg_verify import compare as pg_compare

async def start_scheduler(app: FastAPI):
    """
    Starts the APScheduler if ENABLE_SCHEDULER=true in environment.
    Should be called inside FastAPI startup event
    """
    if not settings.ENABLE_SCHEDULER:
        print("[Scheduler] Disabled (ENABLE_SCHEDULER != true)")
        return
    
    supabase = await create_supabase()
    
    print("[Scheduler] ENABLED - starting AsyncIOScheduler")

    scheduler = AsyncIOScheduler()

    if settings.USE_DIRECT_PG:
        tiers = await get_all_tiers_pg(get_pool())
    else:
        query = await supabase.table("membership_tiers").select("*").execute() or []
        tiers = query.data
        if settings.PG_SHADOW_VERIFY:
            try:
                pg_compare("get_all_tiers[startup]", tiers, await get_all_tiers_pg(get_pool()))
            except Exception as e:
                print(f"[PGVerify] get_all_tiers[startup] shadow call failed: {e}")

    from datetime import datetime, timedelta

    # Align to the next clean minute boundary
    next_minute = (datetime.now() + timedelta(minutes=1)).replace(second=0, microsecond=0)
    print(f"[Scheduler] Aligning all jobs to start at: {next_minute.isoformat()}")

    scheduler.add_job(
        scan_foreup_job,
        trigger=IntervalTrigger(seconds=45, start_date=next_minute),
        name="ForeUp_GLOBAL_scan",
    )

    scheduler.add_job(
        scan_chronogolf_job,
        trigger=IntervalTrigger(seconds=45, start_date=next_minute),
        name="ChronoGolf_GLOBAL_scan",
    )

    scheduler.add_job(
        scan_quick18_job,
        trigger=IntervalTrigger(seconds=45, start_date=next_minute),
        name="Quick18_GLOBAL_scan",
    )

    scheduler.add_job(
        scan_golfnow_job,
        trigger=IntervalTrigger(minutes=5, start_date=next_minute),
        name="GolfNow_GITHUB_dispatch",
    )

    scheduler.add_job(
        scan_eagleclub_job,
        trigger=IntervalTrigger(seconds=45, start_date=next_minute),
        name="EagleClub_GLOBAL_scan",
    )

    scheduler.add_job(
        scan_webtrac_job,
        trigger=IntervalTrigger(seconds=45, start_date=next_minute),
        name="WebTrac_GLOBAL_scan",
    )

    scheduler.add_job(
        scan_cps_job,
        trigger=IntervalTrigger(seconds=45, start_date=next_minute),
        name="CPS_GLOBAL_scan",
    )

    scheduler.add_job(
        scan_teeitup_job,
        trigger=IntervalTrigger(seconds=45, start_date=next_minute),
        name="TeeItUp_GLOBAL_scan",
    )

    scheduler.add_job(
        scan_whoosh_job,
        trigger=IntervalTrigger(seconds=45, start_date=next_minute),
        name="Whoosh_GLOBAL_scan",
    )

    scheduler.add_job(
        count_lifetime_alerts_job,
        trigger=IntervalTrigger(hours=1, start_date=next_minute),
        name="FreeTier_LifetimeAlert_GracePeriod",
    )

    for tier in tiers:
        tier_id = tier["id"]
        interval = tier["scan_interval_seconds"]

        scheduler.add_job(
            run_alert_engine_for_tier,
            trigger=IntervalTrigger(seconds=interval, start_date=next_minute),
            args=[tier_id],
            misfire_grace_time=10,
            name=f"AlertEngine_Tier_{tier_id}"
        )

        print(
            f"[Scheduler] Registered alert job for tier {tier['name']} "
            f"every {interval} seconds (aligned to clock)"
        )
    
    scheduler.add_job(
        expire_bonus_access_job,
        trigger=IntervalTrigger(minutes=60, start_date=next_minute),
        name="ExpireBonusAccess",
    )

    scheduler.start()
    print("[Scheduler] All jobs scheduled successfully.")