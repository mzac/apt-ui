import logging
import os

from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from backend.config import DATABASE_PATH, DATABASE_URL

_db_logger = logging.getLogger(__name__)


def _migrate_db_path() -> None:
    """Rename apt-dashboard.db → apt-ui.db on first boot after the rename.

    Only runs when DATABASE_PATH is the new default; skips if the operator
    has overridden DATABASE_PATH, if the new file already exists, or if the
    old file doesn't exist.
    """
    old = os.path.join(os.path.dirname(DATABASE_PATH), "apt-dashboard.db")
    if (
        DATABASE_PATH.endswith("/apt-ui.db")
        and not os.path.exists(DATABASE_PATH)
        and os.path.exists(old)
    ):
        try:
            os.rename(old, DATABASE_PATH)
            _db_logger.info("Migrated database: %s → %s", old, DATABASE_PATH)
        except OSError as exc:
            _db_logger.warning("Could not rename database file: %s", exc)


_migrate_db_path()


engine = create_async_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False},
    echo=False,
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    pass


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session


async def _migrate_string_tags(conn):
    """
    Migrate legacy string tags from servers.tags (JSON list of strings) into the
    tags + server_tags tables.  Runs idempotently — already-migrated tags are skipped.
    """
    import json
    import sqlalchemy as sa

    PALETTE = [
        '#3b82f6', '#10b981', '#f59e0b', '#ef4444', '#8b5cf6',
        '#ec4899', '#06b6d4', '#f97316', '#14b8a6', '#a3e635',
        '#e879f9', '#fb7185', '#34d399', '#60a5fa', '#fbbf24',
    ]

    # Fetch all servers that have a non-null legacy tags column
    rows = (await conn.execute(sa.text("SELECT id, tags FROM servers WHERE tags IS NOT NULL"))).fetchall()

    # Build a mapping: tag_name -> tag_id (pre-existing)
    existing = (await conn.execute(sa.text("SELECT id, name FROM tags"))).fetchall()
    tag_map: dict[str, int] = {r[1]: r[0] for r in existing}

    color_idx = len(tag_map)  # pick colors after existing ones

    for server_id, tags_json in rows:
        try:
            tag_names: list[str] = json.loads(tags_json) if tags_json else []
        except Exception:
            tag_names = []

        for name in tag_names:
            name = name.strip()
            if not name:
                continue

            # Create tag if it doesn't exist
            if name not in tag_map:
                color = PALETTE[color_idx % len(PALETTE)]
                color_idx += 1
                result = await conn.execute(
                    sa.text("INSERT OR IGNORE INTO tags (name, color, sort_order) VALUES (:name, :color, 0)"),
                    {"name": name, "color": color},
                )
                # Fetch the id (may have been inserted by a previous iteration)
                tid_row = (await conn.execute(sa.text("SELECT id FROM tags WHERE name = :name"), {"name": name})).fetchone()
                if tid_row:
                    tag_map[name] = tid_row[0]

            tag_id = tag_map.get(name)
            if tag_id is None:
                continue

            # Create server_tag association if it doesn't exist
            await conn.execute(
                sa.text(
                    "INSERT OR IGNORE INTO server_tags (server_id, tag_id) VALUES (:sid, :tid)"
                ),
                {"sid": server_id, "tid": tag_id},
            )


async def _migrate_primary_group_to_memberships(conn):
    """
    Migrate existing servers.group_id into server_group_memberships so the new
    multi-group system reflects the existing primary group assignment.
    """
    import sqlalchemy as sa

    rows = (await conn.execute(
        sa.text("SELECT id, group_id FROM servers WHERE group_id IS NOT NULL")
    )).fetchall()

    for server_id, group_id in rows:
        await conn.execute(
            sa.text(
                "INSERT OR IGNORE INTO server_group_memberships (server_id, group_id) "
                "VALUES (:sid, :gid)"
            ),
            {"sid": server_id, "gid": group_id},
        )


async def init_db():
    from backend import models  # noqa: F401 — ensure models are registered
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Apply incremental column migrations for existing databases.
        # SQLite supports ALTER TABLE ADD COLUMN but not IF NOT EXISTS,
        # so we catch the error when a column already exists.
        migrations = [
            "ALTER TABLE update_checks ADD COLUMN autoremove_count INTEGER DEFAULT 0",
            "ALTER TABLE update_checks ADD COLUMN autoremove_packages TEXT",
            "ALTER TABLE servers ADD COLUMN os_info TEXT",
            "ALTER TABLE servers ADD COLUMN is_enabled BOOLEAN DEFAULT 1",
            "ALTER TABLE servers ADD COLUMN tags TEXT",
            "ALTER TABLE server_stats ADD COLUMN cpu_count INTEGER",
            "ALTER TABLE server_stats ADD COLUMN mem_total_mb INTEGER",
            "ALTER TABLE server_stats ADD COLUMN virt_type TEXT",
            "ALTER TABLE notification_config ADD COLUMN daily_summary_email BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN daily_summary_telegram BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_upgrade_email BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_upgrade_telegram BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_error_email BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_error_telegram BOOLEAN DEFAULT 1",
            "ALTER TABLE schedule_config ADD COLUMN auto_tag_os BOOLEAN DEFAULT 0",
            "ALTER TABLE schedule_config ADD COLUMN auto_tag_virt BOOLEAN DEFAULT 0",
            "ALTER TABLE schedule_config ADD COLUMN run_apt_update_before_upgrade BOOLEAN DEFAULT 0",
            "ALTER TABLE schedule_config ADD COLUMN conffile_action TEXT DEFAULT 'confdef_confold'",
            "ALTER TABLE servers ADD COLUMN ssh_private_key_enc TEXT",
            "ALTER TABLE server_stats ADD COLUMN auto_security_updates TEXT",
            "ALTER TABLE schedule_config ADD COLUMN reachability_ttl_minutes INTEGER DEFAULT 5",
            "ALTER TABLE server_stats ADD COLUMN eeprom_update_available TEXT",
            "ALTER TABLE server_stats ADD COLUMN eeprom_current_version TEXT",
            "ALTER TABLE server_stats ADD COLUMN eeprom_latest_version TEXT",
            "ALTER TABLE server_stats ADD COLUMN host_ips TEXT",
            "ALTER TABLE servers ADD COLUMN notes TEXT",
            "ALTER TABLE notification_config ADD COLUMN webhook_enabled BOOLEAN DEFAULT 0",
            "ALTER TABLE notification_config ADD COLUMN webhook_url TEXT",
            "ALTER TABLE notification_config ADD COLUMN webhook_secret TEXT",
            "ALTER TABLE notification_config ADD COLUMN daily_summary_webhook BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_upgrade_webhook BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_error_webhook BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_security_updates BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_security_email BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_security_telegram BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_security_webhook BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_reboot_required BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_reboot_email BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_reboot_telegram BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_reboot_webhook BOOLEAN DEFAULT 1",
            "ALTER TABLE server_stats ADD COLUMN apt_proxy TEXT",
            "ALTER TABLE servers ADD COLUMN is_reachable BOOLEAN DEFAULT 1",
            "ALTER TABLE servers ADD COLUMN last_seen DATETIME",
            "ALTER TABLE server_stats ADD COLUMN kernel_install_date DATETIME",
            "ALTER TABLE server_stats ADD COLUMN boot_free_mb INTEGER",
            "ALTER TABLE server_stats ADD COLUMN boot_total_mb INTEGER",
            "ALTER TABLE users ADD COLUMN totp_secret_enc TEXT",
            "ALTER TABLE users ADD COLUMN totp_enabled BOOLEAN DEFAULT 0",
            "ALTER TABLE schedule_config ADD COLUMN staged_rollout_enabled BOOLEAN DEFAULT 0",
            "ALTER TABLE schedule_config ADD COLUMN ring_promotion_delay_hours INTEGER DEFAULT 24",
            "ALTER TABLE server_stats ADD COLUMN snapshot_capability TEXT",
            # Slack notifications (issue #53)
            "ALTER TABLE notification_config ADD COLUMN slack_enabled BOOLEAN DEFAULT 0",
            "ALTER TABLE notification_config ADD COLUMN slack_webhook_url TEXT",
            "ALTER TABLE notification_config ADD COLUMN slack_channel TEXT",
            "ALTER TABLE notification_config ADD COLUMN daily_summary_slack BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_upgrade_slack BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_error_slack BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_security_slack BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_reboot_slack BOOLEAN DEFAULT 1",
            # Weekly patch digest (issue #58)
            "ALTER TABLE schedule_config ADD COLUMN weekly_digest_enabled BOOLEAN DEFAULT 0",
            "ALTER TABLE schedule_config ADD COLUMN weekly_digest_day_of_week INTEGER DEFAULT 0",
            "ALTER TABLE schedule_config ADD COLUMN weekly_digest_hour INTEGER DEFAULT 9",
            "ALTER TABLE schedule_config ADD COLUMN weekly_digest_minute INTEGER DEFAULT 0",
            "ALTER TABLE notification_config ADD COLUMN notify_weekly_digest_email BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_weekly_digest_telegram BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_weekly_digest_webhook BOOLEAN DEFAULT 1",
            "ALTER TABLE notification_config ADD COLUMN notify_weekly_digest_slack BOOLEAN DEFAULT 1",
            # Rolling reboot orchestration (issue #56)
            "ALTER TABLE schedule_config ADD COLUMN reboot_batch_size INTEGER DEFAULT 3",
            "ALTER TABLE schedule_config ADD COLUMN reboot_batch_wait_minutes INTEGER DEFAULT 5",
            "ALTER TABLE schedule_config ADD COLUMN reboot_timeout_minutes INTEGER DEFAULT 10",
            # TOTP replay protection (issue #62)
            "ALTER TABLE users ADD COLUMN totp_last_counter INTEGER",
            # Scoped API tokens (issue #62)
            "ALTER TABLE api_tokens ADD COLUMN scopes TEXT",
            # Snapshot-and-rollback (issue #62)
            "ALTER TABLE update_history ADD COLUMN snapshot_name TEXT",
            "ALTER TABLE schedule_config ADD COLUMN snapshot_before_upgrade BOOLEAN DEFAULT 0",
            "ALTER TABLE schedule_config ADD COLUMN canary_health_check BOOLEAN DEFAULT 0",
            # HTTP hook type (issue #62)
            "ALTER TABLE upgrade_hooks ADD COLUMN hook_type TEXT DEFAULT 'shell'",
            # Config drift detection (issue #62)
            "ALTER TABLE server_stats ADD COLUMN drift_count INTEGER",
            # Config drift — the actual drifted conffile paths (JSON list, capped) (issue #62)
            "ALTER TABLE server_stats ADD COLUMN drift_files TEXT",
            # Roadmap #62 — SSO identities and job/rollout linkage. New *tables*
            # are created by Base.metadata.create_all(); only new columns on
            # existing tables need an entry here.
            "ALTER TABLE users ADD COLUMN auth_provider TEXT DEFAULT 'local'",
            "ALTER TABLE users ADD COLUMN oidc_subject TEXT",
            "ALTER TABLE users ADD COLUMN token_version INTEGER DEFAULT 0",
            "ALTER TABLE users ADD COLUMN must_change_password BOOLEAN DEFAULT 0",
            # Which server_tags rows the auto-tagger made, so they can be
            # replaced when a host's OS / virt type changes
            "ALTER TABLE server_tags ADD COLUMN auto_kind TEXT",
            "ALTER TABLE update_history ADD COLUMN task_id INTEGER",
            "ALTER TABLE update_history ADD COLUMN rollout_id INTEGER",
            "ALTER TABLE maintenance_windows ADD COLUMN mode TEXT DEFAULT 'deny'",
            "ALTER TABLE schedule_config ADD COLUMN queue_for_next_window BOOLEAN DEFAULT 0",
            # Read-only / overlay root filesystems (issue #86)
            "ALTER TABLE server_stats ADD COLUMN root_fs_mode TEXT",
            "ALTER TABLE servers ADD COLUMN allow_readonly_root BOOLEAN DEFAULT 0",
            "ALTER TABLE update_checks ADD COLUMN warning_message TEXT",
            # Manual dashboard order (issue #110)
            "ALTER TABLE servers ADD COLUMN sort_order INTEGER DEFAULT 0",
            # api_tokens table is created by Base.metadata.create_all (new table — no migration needed)
            # auth_event_log + fleet_snapshots are new tables — created by create_all, no migration needed
        ]
        for sql in migrations:
            try:
                await conn.execute(__import__('sqlalchemy').text(sql))
            except Exception:
                pass  # Column already exists — ignore

        # Migrate legacy string tags to the new tags/server_tags tables
        try:
            await _migrate_string_tags(conn)
        except Exception:
            pass

        # Migrate existing primary group_id to server_group_memberships
        try:
            await _migrate_primary_group_to_memberships(conn)
        except Exception:
            pass
