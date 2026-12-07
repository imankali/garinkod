"""Database connection tuning used by the development SQLite configuration."""

import logging

from django.db.backends.signals import connection_created
from django.dispatch import receiver

logger = logging.getLogger(__name__)


@receiver(connection_created)
def configure_sqlite_connection(sender, connection, **_kwargs):
    """Make file-backed SQLite safer for concurrent local smoke tests.

    Production is configured for PostgreSQL and is unaffected. WAL lets readers
    and the one SQLite writer proceed concurrently; the busy timeout gives a
    short write queue instead of returning an immediate database-locked error.
    """
    if connection.vendor != "sqlite":
        return

    name = str(connection.settings_dict.get("NAME") or "")
    if name in {":memory:", ""}:
        return

    try:
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA busy_timeout=30000;")
    except Exception:
        logger.warning("Failed to configure SQLite pragmas", exc_info=True)
