export interface User {
  id: number
  username: string
  is_admin: boolean
  created_at: string
  last_login: string | null
  is_default_password: boolean
  totp_enabled: boolean   // issue #18
}

export interface Tag {
  id: number
  name: string
  color: string
  sort_order: number
  server_count: number
}

export interface GroupRef {
  id: number
  name: string
  color: string | null
}

export interface ServerGroup {
  id: number
  name: string
  color: string | null
  sort_order: number
  server_count: number
}

export interface LatestCheck {
  checked_at: string | null
  status: string | null
  packages_available: number
  security_packages: number
  regular_packages: number
  held_packages: number
  autoremove_count: number
  reboot_required: boolean
  error_message: string | null
  warning_message: string | null  // non-fatal, e.g. apt-get update failed → stale package lists (issue #86)
  kept_back_count: number       // packages blocked by plain apt-get upgrade (need dist-upgrade)
  new_packages_count: number    // packages installed as new dependencies during upgrade
}

export interface Server {
  id: number
  name: string
  hostname: string
  username: string
  ssh_port: number
  group_id: number | null
  group_name: string | null
  group_color: string | null
  groups: GroupRef[]
  os_info: string | null
  tags: Tag[]
  is_enabled: boolean
  sort_order: number  // manual dashboard order, shared by all users (issue #110)
  ssh_key_configured: boolean
  created_at: string
  updated_at: string
  latest_check: LatestCheck | null
  cpu_count: number | null
  mem_total_mb: number | null
  kernel_version: string | null
  uptime_seconds: number | null
  virt_type: string | null
  auto_security_updates: string | null  // not_installed / disabled / enabled
  eeprom_update_available: string | null  // up_to_date / update_available / update_staged / error / frozen
  eeprom_current_version: string | null   // unix timestamp string
  eeprom_latest_version: string | null    // unix timestamp string
  last_apt_update: string | null          // ISO datetime when apt cache was last refreshed on the server
  notes: string | null                    // free-text admin notes
  is_docker_host: boolean                 // true when this server is the Docker host running this container
  apt_proxy: string | null               // apt HTTP proxy URL if configured (e.g. apt-cacher-ng), else null
  is_proxmox: boolean                    // true when os_info starts with "Proxmox VE"
  is_reachable: boolean                  // updated by background TCP ping job (every 5 min)
  last_seen: string | null               // ISO timestamp of last successful TCP connect
  kernel_install_date: string | null     // when the running kernel was installed (issue #44)
  boot_free_mb: number | null            // free MB on /boot (issue #43)
  boot_total_mb: number | null           // total MB on /boot
  snapshot_capability: 'btrfs' | 'zfs' | 'container' | 'none' | null  // (issue #35)
  root_fs_mode: 'rw' | 'ro' | 'overlay' | null  // root filesystem mode (issue #86)
  allow_readonly_root: boolean           // admin opt-in: allow package changes on a read-only root (issue #86)
  drift_count: number | null              // unmerged conffiles (issue #62)
  drift_files: string[] | null            // the actual drifted conffile paths, capped (issue #62)
  os_eol_date: string | null              // ISO date when OS reaches EOL (issue #57)
  os_eol_days_remaining: number | null    // negative when past EOL; null when unknown
  os_eol_severity: 'ok' | 'warning' | 'alert' | 'expired' | 'unknown' | null
}

export interface CveRef {
  usn: string                  // e.g. "1234-1"
  url: string                  // ubuntu.com URL
  severity: 'critical' | 'high' | 'medium' | 'low' | 'unknown'
  ids: string[]                // CVE-IDs covered by this USN
  fixed_version: string
}

export type CveSeverity = 'critical' | 'high' | 'medium' | 'low' | 'unknown'
export type CveRowStatus = 'pending' | 'partial' | 'fixed'

export interface CveAffectedServer {
  id: number
  name: string
  hostname: string
  installed_version: string
  fixed_version: string
  status: 'pending' | 'fixed'
}

export interface CveInventoryRow {
  cve_id: string                  // e.g. "CVE-2025-12345" or "USN-1234-1" if no CVE id
  usn_ids: string[]               // ["USN-1234-1", ...]
  severity: CveSeverity
  package: string
  fixed_version: string
  url: string
  first_seen_in_fleet: string | null   // ISO datetime (UTC)
  status: CveRowStatus
  affected_servers: CveAffectedServer[]
  affected_count: number
  pending_count: number
}

export interface CveSummary {
  open_total: number
  critical: number
  high: number
  fixed_last_7d: number
}

export interface PackageInfo {
  name: string
  current_version: string
  available_version: string
  repository: string
  is_security: boolean
  is_phased: boolean
  is_new?: boolean             // new install pulled in as a dep (e.g. new kernel version)
  is_kernel?: boolean          // matches linux-image/headers/modules-* pattern
  needs_dist_upgrade?: boolean // kept back by apt-get upgrade; requires dist-upgrade
  cves?: CveRef[]              // matched USNs from the CVE feed (issue #37)
  description?: string
}

export interface PackageSearchResult {
  name: string
  description: string
  installed_size: number
  download_size: number
  version: string
  section: string
  is_installed: boolean
}

export interface UpdateHistory {
  id: number
  server_id: number
  started_at: string
  completed_at: string | null
  status: string
  action: string
  phased_updates: boolean
  packages_upgraded: Array<{ name: string; from_version: string; to_version: string; is_security?: boolean; is_kernel?: boolean; is_new?: boolean }> | null
  log_output: string | null
  initiated_by: string
  snapshot_name?: string | null
}

export interface FleetOverview {
  total_servers: number
  up_to_date: number
  updates_available: number
  security_servers: number
  errors: number
  reboot_required: number
  held_packages_total: number
  autoremove_total: number
  last_check_time: string | null
  next_check_time: string | null
}

export interface ScheduleConfig {
  id: number
  check_enabled: boolean
  check_cron: string
  auto_upgrade_enabled: boolean
  auto_upgrade_cron: string | null
  allow_phased_on_auto: boolean
  upgrade_concurrency: number
  log_retention_days: number
  next_check_time: string | null
  next_upgrade_time: string | null
  timezone: string
  auto_tag_os: boolean
  auto_tag_virt: boolean
  run_apt_update_before_upgrade: boolean
  snapshot_before_upgrade: boolean
  canary_health_check: boolean
  conffile_action: string
  reachability_ttl_minutes: number
  // When auto-upgrade hits a server inside a deny window, queue it for the
  // window's next opening instead of skipping the run (issue #62).
  queue_for_next_window: boolean
  staged_rollout_enabled: boolean        // issue #41
  ring_promotion_delay_hours: number     // issue #41
  weekly_digest_enabled: boolean         // issue #58
  weekly_digest_day_of_week: number      // 0=Mon … 6=Sun (APScheduler convention)
  weekly_digest_hour: number
  weekly_digest_minute: number
  next_weekly_digest_time: string | null
  reboot_batch_size: number              // issue #56
  reboot_batch_wait_minutes: number      // issue #56
  reboot_timeout_minutes: number         // issue #56
}

export interface NotificationConfig {
  id: number
  email_enabled: boolean
  smtp_host: string | null
  smtp_port: number
  smtp_use_tls: boolean
  smtp_username: string | null
  smtp_password: string | null
  email_from: string | null
  email_to: string | null
  telegram_enabled: boolean
  telegram_bot_token: string | null
  telegram_chat_id: string | null
  daily_summary_enabled: boolean
  daily_summary_time: string
  notify_on_upgrade_complete: boolean
  notify_on_error: boolean
  daily_summary_email: boolean
  daily_summary_telegram: boolean
  notify_upgrade_email: boolean
  notify_upgrade_telegram: boolean
  notify_error_email: boolean
  notify_error_telegram: boolean
  webhook_enabled: boolean
  webhook_url: string | null
  webhook_secret: string | null
  daily_summary_webhook: boolean
  notify_upgrade_webhook: boolean
  notify_error_webhook: boolean
  notify_security_updates: boolean
  notify_security_email: boolean
  notify_security_telegram: boolean
  notify_security_webhook: boolean
  notify_reboot_required: boolean
  notify_reboot_email: boolean
  notify_reboot_telegram: boolean
  notify_reboot_webhook: boolean
  // Slack (issue #53)
  slack_enabled: boolean
  slack_webhook_url: string | null
  slack_channel: string | null
  daily_summary_slack: boolean
  notify_upgrade_slack: boolean
  notify_error_slack: boolean
  notify_security_slack: boolean
  notify_reboot_slack: boolean
  // Weekly digest (issue #58)
  notify_weekly_digest_email: boolean
  notify_weekly_digest_telegram: boolean
  notify_weekly_digest_webhook: boolean
  notify_weekly_digest_slack: boolean
}

export interface TemplatePackage {
  id: number
  template_id: number
  package_name: string
  notes: string | null
}

export interface Template {
  id: number
  name: string
  description: string | null
  created_at: string
  packages: TemplatePackage[]
}

export interface CheckAllProgress {
  running: boolean
  total: number
  done: number
  current_servers: string[]
  results: Record<string, string>
}

export type ServerStatus = 'up_to_date' | 'updates_available' | 'error' | 'checking' | 'upgrading' | 'disabled' | 'unknown'

export interface AptCacheServer {
  id: number
  label: string
  host: string
  port: number
  enabled: boolean
}

export interface AptCacheDailyRow {
  period: string
  date: string
  hit_requests: number
  hit_req_pct: number
  miss_requests: number
  total_requests: number
  hits_data: string
  hits_data_pct: number
  misses_data: string
  total_data: string
}

export interface AptCacheStats extends AptCacheServer {
  ok: boolean
  error?: string
  data_fetched_startup: string
  data_fetched_recent: string
  data_served_startup: string
  data_served_recent: string
  daily?: AptCacheDailyRow[]   // absent when the server is unreachable (ok: false)
}

export interface NotificationLog {
  id: number
  sent_at: string
  channel: string       // email / telegram / slack / webhook
  event_type: string    // upgrade_complete / upgrade_error / security_updates_found / reboot_required / daily_summary / test
  summary: string
  success: boolean
  error_message: string | null
}

export interface TailscaleStatus {
  available: boolean
  backend_state?: string
  tailscale_ips?: string[]
  ipv4?: string | null
  ipv6?: string | null
  hostname?: string
  dns_name?: string
  online?: boolean
}
