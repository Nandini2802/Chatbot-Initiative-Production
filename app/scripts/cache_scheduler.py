import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from app.scripts.refresh_api_cache import *
from app.core.service_health_monitor import check_all_services
from app.core.config import get_settings

logger = logging.getLogger(__name__)


def create_cache_scheduler(clients, secrets):
    scheduler = AsyncIOScheduler(timezone="UTC")

    # Marketing API: every 6 hours
    scheduler.add_job(
        refresh_marketing_cache,
        trigger="cron",
        hour="0,6,12,18",
        minute=0,
        args=[clients, secrets],
        id="marketing_cache_refresh",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )

    logger.info(
        "MARKETING_CACHE_SCHEDULE_CONFIGURED | every_6_hours"
    )

    # Currency Rate API: every 24 hours
    scheduler.add_job(
        refresh_currency_cache,
        trigger="cron",
        hour=0,
        minute=15,
        args=[clients, secrets],
        id="currency_cache_refresh",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )

    logger.info(
        "API_CACHE_SCHEDULES_CONFIGURED | "
        "marketing=12h | currency=24h | how_to_videos=24h"
    )

    # How To Videos API: every 24 hours
    scheduler.add_job(
        refresh_how_to_videos_cache,
        trigger="cron",
        hour=0,
        minute=30,
        args=[clients, secrets],
        id="how_to_videos_cache_refresh",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )

    logger.info(
        "HOW_TO_VIDEOS_CACHE_SCHEDULED | every_24_hours"
    )

    scheduler.add_job(
        refresh_faq_cache,
        trigger="cron",
        hour=0,
        minute=45,
        args=[clients, secrets],
        id="faq_cache_refresh",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )

    logger.info(
        "FAQ_CACHE_SCHEDULED | every_24_hours"
    )


    scheduler.add_job(
        check_all_services,
        trigger="interval",
        seconds=get_settings().monitor_interval_seconds,
        args=[clients],
        id="service_health_monitor",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=30,
    )

    logger.info(
        "SERVICE_HEALTH_MONITOR_SCHEDULED | interval_seconds=%s",
        get_settings().monitor_interval_seconds,
    )

    return scheduler