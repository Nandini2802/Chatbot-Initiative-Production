"""
Automatic PostgreSQL data retention cleanup.

Responsibilities:
- Delete expired conversation messages.
- Delete expired query logs.
- Delete inactive sessions with no remaining records.
- Prevent concurrent cleanup across application instances.
- Support dry-run execution.
- Log cleanup results without exposing user data.
"""

import asyncio
import logging
import time

from datetime import datetime, timezone, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import settings


logger = logging.getLogger("app.data_retention")


DATA_RETENTION_LOCK_ID = 90202601


async def cleanup_expired_data(
    engine: AsyncEngine,
) -> None:

    retention_days = settings.data_retention_days
    dry_run = settings.data_retention_dry_run

    cutoff = datetime.now(timezone.utc) - timedelta(
        days=retention_days
    )

    started_at = time.monotonic()

    logger.info(
        "DATA_RETENTION_CLEANUP_STARTED | "
        "retention_days=%s | cutoff=%s | dry_run=%s",
        retention_days,
        cutoff.isoformat(),
        dry_run,
    )

    params = {
        "cutoff": cutoff,
    }

    async with engine.begin() as connection:

        # Avoid prolonged blocking of chatbot requests.
        await connection.execute(
            text("SET LOCAL lock_timeout = '5s'")
        )

        await connection.execute(
            text("SET LOCAL statement_timeout = '120s'")
        )

        # Prevent simultaneous cleanup execution
        # across multiple workers or App Service instances.
        lock_result = await connection.execute(
            text(
                """
                SELECT pg_try_advisory_xact_lock(
                    :lock_id
                )
                """
            ),
            {
                "lock_id": DATA_RETENTION_LOCK_ID,
            },
        )

        lock_acquired = lock_result.scalar_one()

        if not lock_acquired:

            logger.info(
                "DATA_RETENTION_CLEANUP_SKIPPED | "
                "reason=another_instance_running"
            )

            return

        # ------------------------------------------
        # DRY RUN: Count records without deleting.
        # ------------------------------------------

        if dry_run:

            messages_result = await connection.execute(
                text(
                    """
                    SELECT COUNT(*)
                    FROM messages
                    WHERE created_at < :cutoff
                    """
                ),
                params,
            )

            query_logs_result = await connection.execute(
                text(
                    """
                    SELECT COUNT(*)
                    FROM query_log
                    WHERE created_at < :cutoff
                    """
                ),
                params,
            )

            sessions_result = await connection.execute(
                text(
                    """
                    SELECT COUNT(*)
                    FROM sessions AS s
                    WHERE s.last_activity_at < :cutoff

                    AND NOT EXISTS (
                        SELECT 1
                        FROM messages AS m
                        WHERE m.session_id = s.id
                        AND m.created_at >= :cutoff
                    )

                    AND NOT EXISTS (
                        SELECT 1
                        FROM query_log AS q
                        WHERE q.session_id = s.id
                        AND q.created_at >= :cutoff
                    )
                    """
                ),
                params,
            )

            logger.info(
                "DATA_RETENTION_DRY_RUN_COMPLETED | "
                "retention_days=%s | "
                "eligible_messages=%s | "
                "eligible_query_logs=%s | "
                "eligible_sessions=%s",
                retention_days,
                messages_result.scalar_one(),
                query_logs_result.scalar_one(),
                sessions_result.scalar_one(),
            )

            return

        # ------------------------------------------
        # STEP 1: Delete expired messages.
        # ------------------------------------------

        deleted_messages_result = await connection.execute(
            text(
                """
                DELETE FROM messages
                WHERE created_at < :cutoff
                """
            ),
            params,
        )

        deleted_messages = deleted_messages_result.rowcount

        # ------------------------------------------
        # STEP 2: Delete expired query logs.
        # ------------------------------------------

        deleted_query_logs_result = await connection.execute(
            text(
                """
                DELETE FROM query_log
                WHERE created_at < :cutoff
                """
            ),
            params,
        )

        deleted_query_logs = deleted_query_logs_result.rowcount

        # ------------------------------------------
        # STEP 3: Lock eligible inactive sessions.
        # Skip sessions currently being modified.
        # ------------------------------------------

        await connection.execute(
            text(
                """
                SELECT s.id
                FROM sessions AS s
                WHERE s.last_activity_at < :cutoff

                AND NOT EXISTS (
                    SELECT 1
                    FROM messages AS m
                    WHERE m.session_id = s.id
                )

                AND NOT EXISTS (
                    SELECT 1
                    FROM query_log AS q
                    WHERE q.session_id = s.id
                )

                FOR UPDATE OF s SKIP LOCKED
                """
            ),
            params,
        )

        # ------------------------------------------
        # STEP 4: Delete locked, inactive sessions.
        # Recheck activity and remaining records.
        # ------------------------------------------

        deleted_sessions_result = await connection.execute(
            text(
                """
                WITH eligible_sessions AS (
                    SELECT s.id
                    FROM sessions AS s
                    WHERE s.last_activity_at < :cutoff

                    AND NOT EXISTS (
                        SELECT 1
                        FROM messages AS m
                        WHERE m.session_id = s.id
                    )

                    AND NOT EXISTS (
                        SELECT 1
                        FROM query_log AS q
                        WHERE q.session_id = s.id
                    )

                    FOR UPDATE OF s SKIP LOCKED
                )

                DELETE FROM sessions AS s
                USING eligible_sessions AS e
                WHERE s.id = e.id

                AND s.last_activity_at < :cutoff

                AND NOT EXISTS (
                    SELECT 1
                    FROM messages AS m
                    WHERE m.session_id = s.id
                )

                AND NOT EXISTS (
                    SELECT 1
                    FROM query_log AS q
                    WHERE q.session_id = s.id
                )
                """
            ),
            params,
        )

        deleted_sessions = deleted_sessions_result.rowcount

    # The transaction has committed successfully
    # before the success event is logged.

    duration_ms = int(
        (time.monotonic() - started_at) * 1000
    )

    logger.info(
        "DATA_RETENTION_CLEANUP_COMPLETED | "
        "retention_days=%s | "
        "deleted_messages=%s | "
        "deleted_query_logs=%s | "
        "deleted_sessions=%s | "
        "duration_ms=%s",
        retention_days,
        deleted_messages,
        deleted_query_logs,
        deleted_sessions,
        duration_ms,
    )


async def run_data_retention_cleanup(
    engine: AsyncEngine,
) -> None:
    """
    Run retention cleanup periodically in the background.

    The first cleanup runs immediately after startup.
    Subsequent executions follow the configured interval.
    """

    interval_seconds = (
        settings.data_cleanup_interval_seconds
    )

    logger.info(
        "DATA_RETENTION_SCHEDULER_STARTED | "
        "retention_days=%s | "
        "interval_seconds=%s | "
        "dry_run=%s",
        settings.data_retention_days,
        interval_seconds,
        settings.data_retention_dry_run,
    )

    try:

        while True:

            try:

                await cleanup_expired_data(
                    engine=engine,
                )

            except asyncio.CancelledError:
                raise

            except Exception:

                logger.exception(
                    "DATA_RETENTION_CLEANUP_FAILED"
                )

            await asyncio.sleep(
                interval_seconds
            )

    except asyncio.CancelledError:

        logger.info(
            "DATA_RETENTION_SCHEDULER_STOPPED"
        )

        raise