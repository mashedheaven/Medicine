"""In-process background jobs: notification digest, nightly backup, orphan photo cleanup.

The loop ticks every minute and remembers the last run of each job in the
database, so jobs catch up after the Pi was switched off and never run twice
in a day. Run uvicorn with a single worker so only one scheduler exists.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from .config import Settings
from .db import Database
from .services import alerts, backup, photos, prefs

log = logging.getLogger(__name__)


def _due_daily(now: datetime, hhmm: str, last_run: str | None) -> bool:
    try:
        hh, mm = (int(x) for x in hhmm.split(":"))
    except ValueError:
        hh, mm = 3, 30
    if now < now.replace(hour=hh, minute=mm, second=0, microsecond=0):
        return False
    return not (last_run and last_run[:10] == now.date().isoformat())


def tick(database: Database, settings: Settings, now: datetime | None = None) -> list[str]:
    """Run whatever is due. Returns the names of jobs that ran (for logs/tests)."""
    now = now or datetime.now()
    ran: list[str] = []
    with database.session() as db:
        p = prefs.load(db)
        last_digest = prefs.get_value(db, "last_digest_at")
        last_backup = prefs.get_value(db, "last_backup_at")
        last_cleanup = prefs.get_value(db, "last_cleanup_at")

    if alerts.digest_due(now, p, last_digest):
        result = alerts.run_digest(database, settings, now=now)
        log.info("Digest: %s", result.get("reason") or result.get("results"))
        ran.append("digest")

    if _due_daily(now, settings.backup_time, last_backup):
        path = backup.create_backup(settings, with_photos=False, label="nightly")
        removed = backup.prune_backups(settings, settings.backup_keep, "nightly")
        with database.session() as db:
            prefs.set_value(db, "last_backup_at", now.isoformat(timespec="seconds"))
        log.info("Nightly backup %s (pruned %d)", path.name, removed)
        ran.append("backup")

    if not (last_cleanup and last_cleanup[:10] == now.date().isoformat()):
        with database.session() as db:
            removed = photos.cleanup_orphans(db, settings.photos_dir)
            alerts.refresh(db, now.date())
            prefs.set_value(db, "last_cleanup_at", now.isoformat(timespec="seconds"))
        if removed:
            log.info("Removed %d unsaved scan photos", removed)
        ran.append("cleanup")
    return ran


async def run_forever(database: Database, settings: Settings, interval: float = 60.0) -> None:
    while True:
        try:
            await asyncio.to_thread(tick, database, settings)
        except asyncio.CancelledError:
            raise
        except Exception:  # keep the loop alive
            log.exception("Scheduled job failed")
        await asyncio.sleep(interval)
