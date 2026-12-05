from datetime import datetime
from sqlalchemy import (
    Boolean, DateTime, Float, ForeignKey, Integer, Text, func
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from backend.database import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    last_login: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # TOTP 2FA (issue #18) — secret stored Fernet-encrypted via backend.crypto
    totp_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # Bumped whenever the password changes; session JWTs carry the value they were
    # issued under, so every older session stops working at that moment.
    token_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Set while the account still has the well-known default password ("admin").
    # A browser session for such an account may only change the password — see
    # auth.enforce_password_change(). Cleared by any password change.
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Last TOTP step counter accepted at login — blocks code replay (issue #62).
    totp_last_counter: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # SSO (issue #62). 'local' users authenticate with password_hash; 'oidc' users
    # are provisioned just-in-time and carry the provider's stable subject claim.
    # An OIDC user still has a password_hash column (it is NOT NULL) — it is filled
    # with an unusable random value so password login can never succeed for them.
    auth_provider: Mapped[str] = mapped_column(Text, default="local", nullable=False)
    oidc_subject: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)


class MaintenanceWindow(Base):
    """Time window during which auto-upgrades are blocked (issue #40).

    server_id is nullable — a NULL means a global (fleet-wide) window.
    days_of_week is a bitmask: bit 0 = Monday, ..., bit 6 = Sunday.
    Times are stored as minutes-since-midnight in the configured TZ.
    """
    __tablename__ = "maintenance_windows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    server_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("servers.id"), nullable=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    start_minutes: Mapped[int] = mapped_column(Integer, nullable=False)  # 0..1439
    end_minutes: Mapped[int] = mapped_column(Integer, nullable=False)    # 0..1439
    days_of_week: Mapped[int] = mapped_column(Integer, default=127)      # bitmask: 127 = all days
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # 'deny'  — the default: actions are blocked *inside* the window (a freeze).
    # 'allow' — inverted: actions are permitted *only* inside the window, and
    #           blocked at all other times (a permitted-maintenance period).
    # A deny window still wins inside an allow window, so an emergency freeze
    # cannot be defeated by an overlapping allow period.
    mode: Mapped[str] = mapped_column(Text, default="deny", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())


class SshAuditLog(Base):
    """SSH command audit log (issue #30).

    Records every command apt-ui runs on a managed server. WebSocket streams
    record a summary entry on completion; one-shot run_command calls record
    the full output (capped at 4 KB).
    """
    __tablename__ = "ssh_audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    server_id: Mapped[int] = mapped_column(Integer, ForeignKey("servers.id"), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    initiated_by: Mapped[str] = mapped_column(Text, nullable=False, default="system")  # username, "scheduler", "system"
    command: Mapped[str] = mapped_column(Text, nullable=False)
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)  # first 4KB of combined output


class UpgradeHook(Base):
    """Pre/post-upgrade hook commands (issue #29).

    server_id is nullable — NULL means a global (fleet-wide) hook.
    `phase` is 'pre' (run before apt-get) or 'post' (after, regardless of success).
    `command` is a shell command run on the managed server via SSH.
    Hooks are run sequentially in `sort_order`; a non-zero exit on a pre-hook
    aborts the upgrade. Post-hooks are run for both success and failure paths
    so they can clean up state.
    """
    __tablename__ = "upgrade_hooks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    server_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("servers.id"), nullable=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    phase: Mapped[str] = mapped_column(Text, nullable=False)  # 'pre' | 'post'
    command: Mapped[str] = mapped_column(Text, nullable=False)  # shell command, OR URL when hook_type='http'
    hook_type: Mapped[str] = mapped_column(Text, default="shell")  # 'shell' | 'http' (issue #62)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())


class ApiToken(Base):
    """Long-lived API token for automation (issue #38).

    Storage: only the SHA-256 hash of the token is persisted; the user sees
    the raw value once at creation. Token format: `aptui_<32 url-safe bytes>`.
    """
    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    token_prefix: Mapped[str] = mapped_column(Text, nullable=False)  # e.g. "aptui_abc123" — first 12 chars for display
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # CSV of scopes (read/check/upgrade/calendar). NULL/empty = full access (issue #62).
    scopes: Mapped[str | None] = mapped_column(Text, nullable=True)


class ServerGroup(Base):
    __tablename__ = "server_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    color: Mapped[str | None] = mapped_column(Text, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    servers: Mapped[list["Server"]] = relationship("Server", back_populates="group")
    memberships: Mapped[list["ServerGroupMembership"]] = relationship(
        "ServerGroupMembership", back_populates="group", cascade="all, delete-orphan"
    )


class Tag(Base):
    __tablename__ = "tags"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    color: Mapped[str] = mapped_column(Text, default='#6366f1')
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    server_tags: Mapped[list["ServerTag"]] = relationship(
        "ServerTag", back_populates="tag", cascade="all, delete-orphan"
    )


class ServerTag(Base):
    __tablename__ = "server_tags"

    server_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("servers.id", ondelete="CASCADE"), primary_key=True
    )
    tag_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True
    )
    # 'os' / 'virt' when the assignment was made by the auto-tagger after a
    # check; NULL for tags a person assigned. Only auto assignments are ever
    # removed automatically (when the host's OS or virt type changes).
    auto_kind: Mapped[str | None] = mapped_column(Text, nullable=True)

    server: Mapped["Server"] = relationship("Server", back_populates="server_tags")
    tag: Mapped["Tag"] = relationship("Tag", back_populates="server_tags")


class ServerGroupMembership(Base):
    __tablename__ = "server_group_memberships"

    server_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("servers.id", ondelete="CASCADE"), primary_key=True
    )
    group_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("server_groups.id", ondelete="CASCADE"), primary_key=True
    )

    server: Mapped["Server"] = relationship("Server", back_populates="group_memberships")
    group: Mapped["ServerGroup"] = relationship("ServerGroup", back_populates="memberships")


class Server(Base):
    __tablename__ = "servers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    hostname: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    username: Mapped[str] = mapped_column(Text, nullable=False)
    ssh_port: Mapped[int] = mapped_column(Integer, default=22)
    group_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("server_groups.id"), nullable=True)
    os_info: Mapped[str | None] = mapped_column(Text, nullable=True)
    tags: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON list of tag strings (legacy)
    ssh_private_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)  # Fernet-encrypted PEM key
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)  # free-text admin notes
    # Opt-in for hosts whose root is mounted read-only (issue #86): the admin
    # handles remounting rw (e.g. pre/post-upgrade hooks), so apt-ui should not
    # refuse package changes. Never applies to overlay roots — see fs_guard.py.
    allow_readonly_root: Mapped[bool] = mapped_column(Boolean, default=False)
    # Manual dashboard order (issue #110), shared by every user and set by an
    # admin. Ties (e.g. every pre-existing row is 0) fall back to the name.
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    is_reachable: Mapped[bool] = mapped_column(Boolean, default=True)   # updated by ping job
    last_seen: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # last successful TCP connect
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), onupdate=func.now())

    group: Mapped["ServerGroup | None"] = relationship("ServerGroup", back_populates="servers")
    server_tags: Mapped[list["ServerTag"]] = relationship(
        "ServerTag", back_populates="server", cascade="all, delete-orphan"
    )
    group_memberships: Mapped[list["ServerGroupMembership"]] = relationship(
        "ServerGroupMembership", back_populates="server", cascade="all, delete-orphan"
    )
    update_checks: Mapped[list["UpdateCheck"]] = relationship(
        "UpdateCheck", back_populates="server", cascade="all, delete-orphan"
    )
    update_history: Mapped[list["UpdateHistory"]] = relationship(
        "UpdateHistory", back_populates="server", cascade="all, delete-orphan"
    )
    server_stats: Mapped[list["ServerStats"]] = relationship(
        "ServerStats", back_populates="server", cascade="all, delete-orphan"
    )


class UpdateCheck(Base):
    __tablename__ = "update_checks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    server_id: Mapped[int] = mapped_column(Integer, ForeignKey("servers.id"), nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    status: Mapped[str] = mapped_column(Text, nullable=False)  # success / error
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Non-fatal problem with a successful check, e.g. `apt-get update` failed so the
    # result is based on stale package lists (issue #86).
    warning_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    packages_available: Mapped[int] = mapped_column(Integer, default=0)
    security_packages: Mapped[int] = mapped_column(Integer, default=0)
    regular_packages: Mapped[int] = mapped_column(Integer, default=0)
    held_packages: Mapped[int] = mapped_column(Integer, default=0)
    held_packages_list: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON list
    autoremove_count: Mapped[int] = mapped_column(Integer, default=0)
    autoremove_packages: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON list of names
    reboot_required: Mapped[bool] = mapped_column(Boolean, default=False)
    raw_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    packages_json: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON array

    server: Mapped["Server"] = relationship("Server", back_populates="update_checks")


class UpdateHistory(Base):
    __tablename__ = "update_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    server_id: Mapped[int] = mapped_column(Integer, ForeignKey("servers.id"), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)  # running / success / error
    action: Mapped[str] = mapped_column(Text, nullable=False)  # upgrade / dist-upgrade
    phased_updates: Mapped[bool] = mapped_column(Boolean, default=False)
    packages_upgraded: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON list
    log_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    initiated_by: Mapped[str] = mapped_column(Text, default="manual")  # manual / scheduled
    snapshot_name: Mapped[str | None] = mapped_column(Text, nullable=True)  # pre-upgrade snapshot (issue #62)

    server: Mapped["Server"] = relationship("Server", back_populates="update_history")


class ServerStats(Base):
    __tablename__ = "server_stats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    server_id: Mapped[int] = mapped_column(Integer, ForeignKey("servers.id"), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    uptime_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kernel_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    disk_usage_percent: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_apt_update: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    total_packages: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cpu_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mem_total_mb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    virt_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    auto_security_updates: Mapped[str | None] = mapped_column(Text, nullable=True)  # not_installed / disabled / enabled
    eeprom_update_available: Mapped[str | None] = mapped_column(Text, nullable=True)  # up_to_date / update_available / update_staged / error / frozen
    eeprom_current_version: Mapped[str | None] = mapped_column(Text, nullable=True)  # unix timestamp string of current bootloader version
    eeprom_latest_version: Mapped[str | None] = mapped_column(Text, nullable=True)   # unix timestamp string of latest available version
    host_ips: Mapped[str | None] = mapped_column(Text, nullable=True)               # JSON list of IPs from `hostname -I` — used for Docker host detection
    apt_proxy: Mapped[str | None] = mapped_column(Text, nullable=True)             # apt HTTP proxy URL if configured (e.g. apt-cacher-ng), else None
    kernel_install_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # mtime of /lib/modules/<running-kernel> — used for kernel age badge
    boot_free_mb: Mapped[int | None] = mapped_column(Integer, nullable=True)        # free MB on /boot (issue #43)
    boot_total_mb: Mapped[int | None] = mapped_column(Integer, nullable=True)       # total MB on /boot
    snapshot_capability: Mapped[str | None] = mapped_column(Text, nullable=True)    # 'btrfs' | 'zfs' | 'container' | 'none' (issue #35)
    drift_count: Mapped[int | None] = mapped_column(Integer, nullable=True)         # unmerged conffiles (.dpkg-dist/.ucf-dist) (issue #62)
    drift_files: Mapped[str | None] = mapped_column(Text, nullable=True)            # JSON list of the actual drifted conffile paths (capped) (issue #62)
    root_fs_mode: Mapped[str | None] = mapped_column(Text, nullable=True)           # 'rw' | 'ro' | 'overlay' (issue #86)

    server: Mapped["Server"] = relationship("Server", back_populates="server_stats")


class NotificationConfig(Base):
    __tablename__ = "notification_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    email_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    smtp_host: Mapped[str | None] = mapped_column(Text, nullable=True)
    smtp_port: Mapped[int] = mapped_column(Integer, default=587)
    smtp_use_tls: Mapped[bool] = mapped_column(Boolean, default=True)
    smtp_username: Mapped[str | None] = mapped_column(Text, nullable=True)
    smtp_password: Mapped[str | None] = mapped_column(Text, nullable=True)
    email_from: Mapped[str | None] = mapped_column(Text, nullable=True)
    email_to: Mapped[str | None] = mapped_column(Text, nullable=True)
    telegram_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    telegram_bot_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    telegram_chat_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    daily_summary_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    daily_summary_time: Mapped[str] = mapped_column(Text, default="07:00")
    notify_on_upgrade_complete: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_on_error: Mapped[bool] = mapped_column(Boolean, default=True)
    daily_summary_email: Mapped[bool] = mapped_column(Boolean, default=True)
    daily_summary_telegram: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_upgrade_email: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_upgrade_telegram: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_error_email: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_error_telegram: Mapped[bool] = mapped_column(Boolean, default=True)
    webhook_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    webhook_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    webhook_secret: Mapped[str | None] = mapped_column(Text, nullable=True)  # optional HMAC-SHA256 secret
    daily_summary_webhook: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_upgrade_webhook: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_error_webhook: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_security_updates: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_security_email: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_security_telegram: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_security_webhook: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_reboot_required: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_reboot_email: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_reboot_telegram: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_reboot_webhook: Mapped[bool] = mapped_column(Boolean, default=True)
    # Slack channel (issue #53) — incoming-webhook URL, optional channel override.
    slack_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    slack_webhook_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    slack_channel: Mapped[str | None] = mapped_column(Text, nullable=True)
    daily_summary_slack: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_upgrade_slack: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_error_slack: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_security_slack: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_reboot_slack: Mapped[bool] = mapped_column(Boolean, default=True)
    # Weekly digest (issue #58) — per-channel opt-in toggles. Master enable lives in ScheduleConfig.
    notify_weekly_digest_email: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_weekly_digest_telegram: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_weekly_digest_webhook: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_weekly_digest_slack: Mapped[bool] = mapped_column(Boolean, default=True)


class ScheduleConfig(Base):
    __tablename__ = "schedule_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    check_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    check_cron: Mapped[str] = mapped_column(Text, default="0 6 * * *")
    auto_upgrade_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_upgrade_cron: Mapped[str | None] = mapped_column(Text, nullable=True)
    allow_phased_on_auto: Mapped[bool] = mapped_column(Boolean, default=False)
    upgrade_concurrency: Mapped[int] = mapped_column(Integer, default=5)
    log_retention_days: Mapped[int] = mapped_column(Integer, default=90)
    auto_tag_os: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_tag_virt: Mapped[bool] = mapped_column(Boolean, default=False)
    run_apt_update_before_upgrade: Mapped[bool] = mapped_column(Boolean, default=False)
    snapshot_before_upgrade: Mapped[bool] = mapped_column(Boolean, default=False)  # timeshift pre-upgrade snapshot (issue #62)
    canary_health_check: Mapped[bool] = mapped_column(Boolean, default=False)  # health-gate staged rollout (issue #62)
    conffile_action: Mapped[str] = mapped_column(Text, default="confdef_confold")
    reachability_ttl_minutes: Mapped[int] = mapped_column(Integer, default=5)
    # Staged rollout (issue #41) — group servers by `ring:*` tag and upgrade in order
    # When the unattended auto-upgrade hits a server inside a deny window, queue it
    # for the window's next opening instead of skipping the run entirely (issue #62).
    # Defaults off: the long-standing behaviour is "skip and log", and changing that
    # silently would surprise anyone relying on the job staying hands-off.
    queue_for_next_window: Mapped[bool] = mapped_column(Boolean, default=False)
    staged_rollout_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    ring_promotion_delay_hours: Mapped[int] = mapped_column(Integer, default=24)
    # Weekly patch digest (issue #58) — separate cron from the daily summary so
    # ops teams can run a richer "what changed last week" report on a quieter cadence.
    weekly_digest_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    weekly_digest_day_of_week: Mapped[int] = mapped_column(Integer, default=0)  # 0=Mon … 6=Sun (APScheduler day_of_week)
    weekly_digest_hour: Mapped[int] = mapped_column(Integer, default=9)
    weekly_digest_minute: Mapped[int] = mapped_column(Integer, default=0)
    # Rolling reboot orchestration (issue #56) — fleet-wide rolling reboot of
    # servers with reboot_required, processed by ring in batches with waits.
    reboot_batch_size: Mapped[int] = mapped_column(Integer, default=3)
    reboot_batch_wait_minutes: Mapped[int] = mapped_column(Integer, default=5)
    reboot_timeout_minutes: Mapped[int] = mapped_column(Integer, default=10)
    # conffile_action controls what apt-get does when a package ships a new version
    # of a config file that has been locally modified:
    #   confdef_confold — use the package's default answer; if none, keep existing (safest)
    #   confold         — always keep the existing file
    #   confnew         — always take the new file from the package


class AppConfig(Base):
    """Generic key-value store for app-wide persistent settings (e.g. JWT secret)."""
    __tablename__ = "app_config"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)


class AptCacheServer(Base):
    __tablename__ = "apt_cache_servers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    host: Mapped[str] = mapped_column(Text, nullable=False)
    port: Mapped[int] = mapped_column(Integer, default=3142)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())


class Template(Base):
    __tablename__ = "templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())

    packages: Mapped[list["TemplatePackage"]] = relationship(
        "TemplatePackage", back_populates="template", cascade="all, delete-orphan"
    )


class NotificationLog(Base):
    """Audit trail of every notification send attempt (email / Telegram / webhook)."""
    __tablename__ = "notification_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    channel: Mapped[str] = mapped_column(Text, nullable=False)   # email / telegram / webhook
    event_type: Mapped[str] = mapped_column(Text, nullable=False)  # upgrade_complete / upgrade_error / security_updates_found / reboot_required / daily_summary / test
    summary: Mapped[str] = mapped_column(Text, nullable=False)    # subject or short description
    success: Mapped[bool] = mapped_column(Boolean, default=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class TemplatePackage(Base):
    __tablename__ = "template_packages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    template_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("templates.id", ondelete="CASCADE"), nullable=False
    )
    package_name: Mapped[str] = mapped_column(Text, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    template: Mapped["Template"] = relationship("Template", back_populates="packages")


class NotificationDestination(Base):
    """Extra on-call / chat notification targets beyond the built-in email/telegram/
    slack/webhook (issue #62). Each has a type-specific adapter; `events` is an
    optional CSV of event types to route (empty = all events)."""
    __tablename__ = "notification_destinations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    type: Mapped[str] = mapped_column(Text, nullable=False)  # discord/mattermost/ntfy/webhook/pagerduty/opsgenie
    url: Mapped[str] = mapped_column(Text, nullable=False)    # webhook URL / ntfy topic URL / integration key holder
    events: Mapped[str | None] = mapped_column(Text, nullable=True)  # CSV of event types, empty = all
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())


class AuthEventLog(Base):
    """Security/auth audit trail: logins, failures, logout, token + user + 2FA changes,
    lockouts. Surfaced as a History sub-tab."""
    __tablename__ = "auth_event_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), index=True)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)  # login / login_failed / logout / ...
    username: Mapped[str | None] = mapped_column(Text, nullable=True)   # subject of the event
    actor: Mapped[str | None] = mapped_column(Text, nullable=True)      # who performed it (admin actions)
    ip_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    success: Mapped[bool] = mapped_column(Boolean, default=True)


class FleetSnapshot(Base):
    """Point-in-time fleet aggregate, written after each scheduled check-all so the
    dashboard can plot trends (the donut is point-in-time and raw rows get purged)."""
    __tablename__ = "fleet_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), nullable=False, index=True)
    total_servers: Mapped[int] = mapped_column(Integer, default=0)
    up_to_date: Mapped[int] = mapped_column(Integer, default=0)
    updates_available: Mapped[int] = mapped_column(Integer, default=0)
    security_servers: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[int] = mapped_column(Integer, default=0)
    reboot_required: Mapped[int] = mapped_column(Integer, default=0)
    pending_packages_total: Mapped[int] = mapped_column(Integer, default=0)
    security_packages_total: Mapped[int] = mapped_column(Integer, default=0)


# ---------------------------------------------------------------------------
# Roadmap #62 — persistent job control plane, durable rollouts, package watches
# ---------------------------------------------------------------------------

class Task(Base):
    """A long-running background operation, persisted so it survives a restart.

    Replaces the module-global progress dicts and fire-and-forget ``gather``
    calls: a Task row is the single source of truth for "what is running", which
    lets the UI re-attach after a page reload and lets a restart reconcile work
    that was interrupted. ``server_id`` is null for fleet-wide operations.
    """
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_type: Mapped[str] = mapped_column(Text, nullable=False)   # upgrade / upgrade_all / reboot_all / check_all / autoremove_all / template_apply
    # queued -> running -> success | error | cancelled | interrupted
    status: Mapped[str] = mapped_column(Text, nullable=False, default="queued", index=True)
    server_id: Mapped[int | None] = mapped_column(ForeignKey("servers.id", ondelete="SET NULL"), nullable=True, index=True)
    rollout_id: Mapped[int | None] = mapped_column(ForeignKey("rollouts.id", ondelete="SET NULL"), nullable=True, index=True)
    label: Mapped[str | None] = mapped_column(Text, nullable=True)
    initiated_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), nullable=False, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    progress_done: Mapped[int] = mapped_column(Integer, default=0)
    progress_total: Mapped[int] = mapped_column(Integer, default=0)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Rolling transcript so a re-attaching client can catch up on what it missed.
    log_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)


class Rollout(Base):
    """A staged, ring-by-ring rollout that outlives the process that started it.

    The auto-upgrade staging used an in-process ``await asyncio.sleep(24h)``, so a
    restart silently dropped every pending ring. Persisting the plan lets
    DateTrigger jobs drive each step and lets startup reconcile anything that was
    due while the process was down.
    """
    __tablename__ = "rollouts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)          # auto_upgrade / reboot_all
    # pending -> running -> paused | complete | aborted | cancelled
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), nullable=False, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    initiated_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    config_json: Mapped[str | None] = mapped_column(Text, nullable=True)   # action, reboot flags, ring wait, etc.
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)


class RolloutStep(Base):
    """One ring of a :class:`Rollout`, scheduled independently so a promote-now /
    pause / abort decision can be applied between rings."""
    __tablename__ = "rollout_steps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rollout_id: Mapped[int] = mapped_column(ForeignKey("rollouts.id", ondelete="CASCADE"), nullable=False, index=True)
    step_index: Mapped[int] = mapped_column(Integer, nullable=False)
    ring_name: Mapped[str] = mapped_column(Text, nullable=False)
    # pending -> scheduled -> running -> success | error | skipped | cancelled
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending", index=True)
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    server_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)   # JSON list of server ids in this ring
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)


class PackageWatch(Base):
    """Watch a package across the fleet and alert when its versions diverge or a
    new version appears (issue #62). Evaluated after each fleet check."""
    __tablename__ = "package_watches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    package_name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), nullable=False)
    created_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_on_divergence: Mapped[bool] = mapped_column(Boolean, default=True)
    notify_on_new_version: Mapped[bool] = mapped_column(Boolean, default=True)
    # JSON {server_name: version} from the last evaluation — the comparison baseline.
    last_versions_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_notified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
