from datetime import datetime
from typing import Annotated, Literal, Optional
from pydantic import BaseModel, PlainSerializer

from backend.timeutil import utc_iso

# The DB stores naive UTC. Serializing that bare gives an offset-less string
# that JS parses as local time, shifting every rendered timestamp by the
# viewer's UTC offset. Use this alias for every outbound datetime field so the
# zone is always explicit; tz-aware values (APScheduler next-run times) keep
# their own offset.
UtcDateTime = Annotated[datetime, PlainSerializer(utc_iso, return_type=Optional[str], when_used="json")]


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    username: str
    password: str
    totp_code: Optional[str] = None  # required when user has TOTP enabled (issue #18)


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class UserOut(BaseModel):
    id: int
    username: str
    is_admin: bool
    created_at: UtcDateTime
    last_login: Optional[UtcDateTime] = None
    is_default_password: bool = False
    totp_enabled: bool = False  # issue #18

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Tags
# ---------------------------------------------------------------------------

class TagOut(BaseModel):
    id: int
    name: str
    color: str
    sort_order: int
    server_count: int = 0

    model_config = {"from_attributes": True}


class TagCreate(BaseModel):
    name: str
    color: str = '#6366f1'
    sort_order: int = 0


class TagUpdate(BaseModel):
    name: Optional[str] = None
    color: Optional[str] = None
    sort_order: Optional[int] = None


# ---------------------------------------------------------------------------
# Server Groups
# ---------------------------------------------------------------------------

class ServerGroupCreate(BaseModel):
    name: str
    color: Optional[str] = None
    sort_order: int = 0


class ServerGroupUpdate(BaseModel):
    name: Optional[str] = None
    color: Optional[str] = None
    sort_order: Optional[int] = None


class ServerGroupOut(BaseModel):
    id: int
    name: str
    color: Optional[str] = None
    sort_order: int
    server_count: int = 0

    model_config = {"from_attributes": True}


class GroupRef(BaseModel):
    id: int
    name: str
    color: Optional[str] = None

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Servers
# ---------------------------------------------------------------------------

class ServerCreate(BaseModel):
    name: str
    hostname: str
    username: str
    ssh_port: int = 22
    group_id: Optional[int] = None
    group_ids: list[int] = []
    tags: list[str] = []
    tag_ids: list[int] = []
    tag_names: list[str] = []
    ssh_private_key: Optional[str] = None  # write-only; stored encrypted
    notes: Optional[str] = None


class ServerUpdate(BaseModel):
    name: Optional[str] = None
    hostname: Optional[str] = None
    username: Optional[str] = None
    ssh_port: Optional[int] = None
    group_id: Optional[int] = None
    group_ids: Optional[list[int]] = None
    is_enabled: Optional[bool] = None
    tags: Optional[list[str]] = None
    tag_ids: Optional[list[int]] = None
    tag_names: Optional[list[str]] = None
    ssh_private_key: Optional[str] = None  # write-only; stored encrypted
    notes: Optional[str] = None
    allow_readonly_root: Optional[bool] = None  # opt a read-only root back in (issue #86)


class LatestCheckOut(BaseModel):
    checked_at: Optional[UtcDateTime] = None
    status: Optional[str] = None
    packages_available: int = 0
    security_packages: int = 0
    regular_packages: int = 0
    held_packages: int = 0
    autoremove_count: int = 0
    reboot_required: bool = False
    error_message: Optional[str] = None
    warning_message: Optional[str] = None  # e.g. apt-get update failed → stale lists (issue #86)
    # Detected from dist-upgrade dry-run; signals that plain `apt-get upgrade`
    # will skip these and dist-upgrade is required.
    kept_back_count: int = 0
    new_packages_count: int = 0

    model_config = {"from_attributes": True}


class ServerOrderUpdate(BaseModel):
    """New manual dashboard order (issue #110): server ids, first to last."""
    server_ids: list[int]


class ServerOut(BaseModel):
    id: int
    name: str
    hostname: str
    username: str
    ssh_port: int
    group_id: Optional[int] = None
    group_name: Optional[str] = None
    group_color: Optional[str] = None
    groups: list[GroupRef] = []
    os_info: Optional[str] = None
    tags: list[TagOut] = []
    is_enabled: bool
    sort_order: int = 0               # manual dashboard order (issue #110)
    ssh_key_configured: bool = False  # true if a per-server encrypted key is stored
    created_at: UtcDateTime
    updated_at: UtcDateTime
    latest_check: Optional[LatestCheckOut] = None
    # Stats fields from latest ServerStats row
    cpu_count: Optional[int] = None
    mem_total_mb: Optional[int] = None
    kernel_version: Optional[str] = None
    uptime_seconds: Optional[int] = None
    virt_type: Optional[str] = None
    auto_security_updates: Optional[str] = None  # not_installed / disabled / enabled
    eeprom_update_available: Optional[str] = None  # up_to_date / update_available / update_staged / error / frozen
    eeprom_current_version: Optional[str] = None  # unix timestamp string
    eeprom_latest_version: Optional[str] = None   # unix timestamp string
    last_apt_update: Optional[UtcDateTime] = None    # mtime of apt package cache on remote
    notes: Optional[str] = None                   # free-text notes for this server
    is_docker_host: bool = False                  # true when this server is the Docker host running this container
    apt_proxy: Optional[str] = None               # apt HTTP proxy URL if configured (e.g. apt-cacher-ng), else None
    is_proxmox: bool = False                      # true when os_info starts with "Proxmox VE"
    is_reachable: bool = True                     # updated by background TCP ping job
    last_seen: Optional[UtcDateTime] = None          # timestamp of last successful TCP connect
    kernel_install_date: Optional[UtcDateTime] = None  # when running kernel was installed (issue #44)
    boot_free_mb: Optional[int] = None              # free MB on /boot (issue #43)
    boot_total_mb: Optional[int] = None             # total MB on /boot
    snapshot_capability: Optional[str] = None       # 'btrfs' | 'zfs' | 'container' | 'none' (issue #35)
    root_fs_mode: Optional[str] = None              # 'rw' | 'ro' | 'overlay' (issue #86)
    allow_readonly_root: bool = False               # admin opt-in for a read-only root (issue #86)
    drift_count: Optional[int] = None                # unmerged conffiles (issue #62)
    drift_files: Optional[list[str]] = None          # the actual drifted conffile paths (capped) (issue #62)
    os_eol_date: Optional[str] = None                # ISO date string of OS EOL (issue #57)
    os_eol_days_remaining: Optional[int] = None      # negative when past EOL
    os_eol_severity: Optional[str] = None            # 'ok' | 'warning' | 'alert' | 'expired' | 'unknown'

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Update checks / packages
# ---------------------------------------------------------------------------

class PackageInfo(BaseModel):
    name: str
    current_version: str
    available_version: str
    repository: str
    is_security: bool
    is_phased: bool
    description: str = ""


class UpdateCheckOut(BaseModel):
    id: int
    server_id: int
    checked_at: UtcDateTime
    status: str
    error_message: Optional[str] = None
    warning_message: Optional[str] = None
    packages_available: int
    security_packages: int
    regular_packages: int
    held_packages: int
    held_packages_list: Optional[list[str]] = None
    reboot_required: bool
    packages_json: Optional[list[PackageInfo]] = None

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Package search (for package install feature)
# ---------------------------------------------------------------------------

class PackageSearchResult(BaseModel):
    name: str
    description: str
    installed_size: int
    download_size: int
    version: str
    section: str
    is_installed: bool


# ---------------------------------------------------------------------------
# Upgrade / history
# ---------------------------------------------------------------------------

class UpgradeRequest(BaseModel):
    action: Literal["upgrade", "dist-upgrade"] = "upgrade"
    allow_phased: bool = False
    # "confdef_confold" | "confold" | "confnew"; unset → the configured policy
    conffile_action: Optional[str] = None
    reboot_if_required: bool = False  # auto-reboot after successful upgrade if /var/run/reboot-required exists


class UpdateHistoryOut(BaseModel):
    id: int
    server_id: int
    started_at: UtcDateTime
    completed_at: Optional[UtcDateTime] = None
    status: str
    action: str
    phased_updates: bool
    packages_upgraded: Optional[list] = None
    log_output: Optional[str] = None
    initiated_by: str

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

class FleetOverview(BaseModel):
    total_servers: int
    up_to_date: int
    updates_available: int
    security_servers: int
    errors: int
    reboot_required: int
    held_packages_total: int
    autoremove_total: int = 0
    last_check_time: Optional[UtcDateTime] = None
    next_check_time: Optional[UtcDateTime] = None


# ---------------------------------------------------------------------------
# Check-all progress
# ---------------------------------------------------------------------------

class CheckAllProgress(BaseModel):
    running: bool
    total: int
    done: int
    current_servers: list[str]
    results: dict[str, str]


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

class ScheduleConfigOut(BaseModel):
    id: int
    check_enabled: bool
    check_cron: str
    auto_upgrade_enabled: bool
    auto_upgrade_cron: Optional[str] = None
    allow_phased_on_auto: bool
    upgrade_concurrency: int
    log_retention_days: int
    next_check_time: Optional[UtcDateTime] = None
    next_upgrade_time: Optional[UtcDateTime] = None
    timezone: str = ""
    auto_tag_os: bool = False
    auto_tag_virt: bool = False
    run_apt_update_before_upgrade: bool = False
    snapshot_before_upgrade: bool = False
    canary_health_check: bool = False
    conffile_action: str = "confdef_confold"
    reachability_ttl_minutes: int = 5
    queue_for_next_window: bool = False
    staged_rollout_enabled: bool = False
    ring_promotion_delay_hours: int = 24
    weekly_digest_enabled: bool = False
    weekly_digest_day_of_week: int = 0   # 0=Mon … 6=Sun
    weekly_digest_hour: int = 9
    weekly_digest_minute: int = 0
    next_weekly_digest_time: Optional[UtcDateTime] = None
    # Rolling reboot orchestration (issue #56)
    reboot_batch_size: int = 3
    reboot_batch_wait_minutes: int = 5
    reboot_timeout_minutes: int = 10

    model_config = {"from_attributes": True}


class ScheduleConfigUpdate(BaseModel):
    check_enabled: Optional[bool] = None
    check_cron: Optional[str] = None
    auto_upgrade_enabled: Optional[bool] = None
    auto_upgrade_cron: Optional[str] = None
    allow_phased_on_auto: Optional[bool] = None
    upgrade_concurrency: Optional[int] = None
    log_retention_days: Optional[int] = None
    auto_tag_os: Optional[bool] = None
    auto_tag_virt: Optional[bool] = None
    run_apt_update_before_upgrade: Optional[bool] = None
    snapshot_before_upgrade: Optional[bool] = None
    canary_health_check: Optional[bool] = None
    conffile_action: Optional[str] = None
    reachability_ttl_minutes: Optional[int] = None
    queue_for_next_window: Optional[bool] = None
    staged_rollout_enabled: Optional[bool] = None
    ring_promotion_delay_hours: Optional[int] = None
    weekly_digest_enabled: Optional[bool] = None
    weekly_digest_day_of_week: Optional[int] = None
    weekly_digest_hour: Optional[int] = None
    weekly_digest_minute: Optional[int] = None
    # Rolling reboot orchestration (issue #56)
    reboot_batch_size: Optional[int] = None
    reboot_batch_wait_minutes: Optional[int] = None
    reboot_timeout_minutes: Optional[int] = None


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

class NotificationConfigOut(BaseModel):
    id: int
    email_enabled: bool
    smtp_host: Optional[str] = None
    smtp_port: int
    smtp_use_tls: bool
    smtp_username: Optional[str] = None
    smtp_password: Optional[str] = None  # masked in responses
    email_from: Optional[str] = None
    email_to: Optional[str] = None
    telegram_enabled: bool
    telegram_bot_token: Optional[str] = None  # masked in responses
    telegram_chat_id: Optional[str] = None
    daily_summary_enabled: bool
    daily_summary_time: str
    notify_on_upgrade_complete: bool
    notify_on_error: bool
    daily_summary_email: bool = True
    daily_summary_telegram: bool = True
    notify_upgrade_email: bool = True
    notify_upgrade_telegram: bool = True
    notify_error_email: bool = True
    notify_error_telegram: bool = True
    webhook_enabled: bool = False
    webhook_url: Optional[str] = None
    webhook_secret: Optional[str] = None
    daily_summary_webhook: bool = True
    notify_upgrade_webhook: bool = True
    notify_error_webhook: bool = True
    notify_security_updates: bool = True
    notify_security_email: bool = True
    notify_security_telegram: bool = True
    notify_security_webhook: bool = True
    notify_reboot_required: bool = True
    notify_reboot_email: bool = True
    notify_reboot_telegram: bool = True
    notify_reboot_webhook: bool = True
    # Slack (issue #53)
    slack_enabled: bool = False
    slack_webhook_url: Optional[str] = None
    slack_channel: Optional[str] = None
    daily_summary_slack: bool = True
    notify_upgrade_slack: bool = True
    notify_error_slack: bool = True
    notify_security_slack: bool = True
    notify_reboot_slack: bool = True
    # Weekly digest (issue #58)
    notify_weekly_digest_email: bool = True
    notify_weekly_digest_telegram: bool = True
    notify_weekly_digest_webhook: bool = True
    notify_weekly_digest_slack: bool = True

    model_config = {"from_attributes": True}


class NotificationConfigUpdate(BaseModel):
    email_enabled: Optional[bool] = None
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = None
    smtp_use_tls: Optional[bool] = None
    smtp_username: Optional[str] = None
    smtp_password: Optional[str] = None
    email_from: Optional[str] = None
    email_to: Optional[str] = None
    telegram_enabled: Optional[bool] = None
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    daily_summary_enabled: Optional[bool] = None
    daily_summary_time: Optional[str] = None
    notify_on_upgrade_complete: Optional[bool] = None
    notify_on_error: Optional[bool] = None
    daily_summary_email: Optional[bool] = None
    daily_summary_telegram: Optional[bool] = None
    notify_upgrade_email: Optional[bool] = None
    notify_upgrade_telegram: Optional[bool] = None
    notify_error_email: Optional[bool] = None
    notify_error_telegram: Optional[bool] = None
    webhook_enabled: Optional[bool] = None
    webhook_url: Optional[str] = None
    webhook_secret: Optional[str] = None
    daily_summary_webhook: Optional[bool] = None
    notify_upgrade_webhook: Optional[bool] = None
    notify_error_webhook: Optional[bool] = None
    notify_security_updates: Optional[bool] = None
    notify_security_email: Optional[bool] = None
    notify_security_telegram: Optional[bool] = None
    notify_security_webhook: Optional[bool] = None
    notify_reboot_required: Optional[bool] = None
    notify_reboot_email: Optional[bool] = None
    notify_reboot_telegram: Optional[bool] = None
    notify_reboot_webhook: Optional[bool] = None
    # Slack (issue #53)
    slack_enabled: Optional[bool] = None
    slack_webhook_url: Optional[str] = None
    slack_channel: Optional[str] = None
    daily_summary_slack: Optional[bool] = None
    notify_upgrade_slack: Optional[bool] = None
    notify_error_slack: Optional[bool] = None
    notify_security_slack: Optional[bool] = None
    notify_reboot_slack: Optional[bool] = None
    # Weekly digest (issue #58)
    notify_weekly_digest_email: Optional[bool] = None
    notify_weekly_digest_telegram: Optional[bool] = None
    notify_weekly_digest_webhook: Optional[bool] = None
    notify_weekly_digest_slack: Optional[bool] = None


class NotificationLogOut(BaseModel):
    id: int
    sent_at: UtcDateTime
    channel: str
    event_type: str
    summary: str
    success: bool
    error_message: Optional[str] = None

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------

class TemplatePackageOut(BaseModel):
    id: int
    template_id: int
    package_name: str
    notes: Optional[str] = None

    model_config = {"from_attributes": True}


class TemplatePackageCreate(BaseModel):
    package_name: str
    notes: Optional[str] = None


class TemplateOut(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    created_at: UtcDateTime
    packages: list[TemplatePackageOut] = []

    model_config = {"from_attributes": True}


class TemplateCreate(BaseModel):
    name: str
    description: Optional[str] = None
    packages: list[TemplatePackageCreate] = []


class TemplateUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
