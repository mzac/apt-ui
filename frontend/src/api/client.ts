import type {
  CheckAllProgress, FleetOverview, NotificationConfig, NotificationLog, PackageInfo,
  PackageSearchResult, ScheduleConfig, Server, ServerGroup, Tag, Template,
  TemplatePackage, UpdateHistory, User,
} from '@/types'

export interface AptRepoFile {
  path: string
  content: string
  format: 'one-line' | 'deb822'
  deletable: boolean
}

export interface DpkgLogEntry {
  timestamp: string
  action: 'install' | 'upgrade' | 'remove' | 'purge'
  package: string
  arch: string
  old_version: string
  new_version: string
}

// Persistent job / control-plane Task (issue #62) — backend/routers/tasks.py.
// `task_type` is a free-form string (upgrade / upgrade_all / reboot_all /
// autoremove_all today; the model docstring reserves check_all / template_apply
// for later), so it's typed loosely rather than as a union — render it
// defensively (fall back to the raw string) rather than assuming a closed set.
export interface Task {
  id: number
  task_type: string
  status: 'queued' | 'running' | 'success' | 'error' | 'cancelled' | 'interrupted'
  server_id: number | null
  server_name: string | null
  rollout_id: number | null
  label: string | null
  initiated_by: string | null
  created_at: string | null
  started_at: string | null
  finished_at: string | null
  progress_done: number
  progress_total: number
  detail: string | null
  cancel_requested: boolean
}

// GET /api/tasks/{id} shape: the base Task plus an incremental log slice —
// `log` is only the new text since the `log_offset` that was requested, and
// `log_next_offset` is the offset to pass next time to fetch just the delta.
export interface TaskDetail extends Task {
  log: string
  log_length: number
  log_next_offset: number
}

// ---------------------------------------------------------------------------
// Core fetch wrapper
// ---------------------------------------------------------------------------

class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message)
  }
}

// True once any API call in this page's lifetime has come back with a non-401
// status — i.e. the cookie was actually accepted, so there really was a session.
// Before that, a 401 is just the boot-time `auth.me()` probe of someone who has
// never logged in: hard-redirecting there greeted a first-ever visitor with an
// amber "Session expired" banner and, being a document navigation, threw away the
// deep link RequireAuth stashes in `state.from`.
let sessionEstablished = false

// Full-page redirect to the login form, carrying the page the user asked for in a
// query param. Router state can't survive a document navigation, so `?next=` is
// how Login gets the user back where they were.
function redirectToLogin(expired: boolean) {
  if (window.location.pathname.startsWith('/login')) return
  const next = window.location.pathname + window.location.search + window.location.hash
  const q = new URLSearchParams()
  if (expired) q.set('expired', '1')
  if (next && next !== '/') q.set('next', next)
  window.location.href = `/login${q.toString() ? `?${q}` : ''}`
}

async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  const res = await fetch(path, {
    credentials: 'include',
    headers: { 'Content-Type': 'application/json', ...options.headers },
    ...options,
  })

  if (res.status === 401) {
    // Preserve the backend's detail (e.g. "2FA code required", "Invalid credentials",
    // "Invalid 2FA code") so callers like Login can react. Without this, every 401 was
    // flattened to "Session expired", which made 2FA login impossible.
    let detail = 'Session expired'
    try {
      const body = await res.json()
      if (body?.detail) detail = body.detail
    } catch {}
    // Only a session that actually existed can *expire*. Without an established
    // session this is the logged-out boot probe — leave the navigation to
    // RequireAuth, which keeps the requested route in router state.
    if (sessionEstablished) {
      sessionEstablished = false
      redirectToLogin(true)
    }
    throw new ApiError(401, detail)
  }

  // Any non-401 response means the cookie was accepted, so a later 401 is a real
  // expiry rather than "never logged in".
  sessionEstablished = true

  if (!res.ok) {
    let detail = `HTTP ${res.status}`
    try {
      const body = await res.json()
      detail = body.detail || detail
    } catch {}
    throw new ApiError(res.status, detail)
  }

  if (res.status === 204) return undefined as unknown as T
  return res.json()
}

// The FormData / blob endpoints can't go through request() (which assumes JSON in
// and out) but must still honour res.ok and the 401 handling. Without this a 401 or
// 422 error body was blobbed straight into a ".csv" download, or rendered as a
// successful import ("Imported: undefined added, undefined skipped").
async function assertOk(res: Response): Promise<Response> {
  if (res.ok) {
    sessionEstablished = true
    return res
  }
  let detail = res.status === 401 ? 'Session expired' : `HTTP ${res.status}`
  try {
    const body = await res.json()
    if (typeof body?.detail === 'string') detail = body.detail
  } catch {}
  if (res.status === 401) {
    if (sessionEstablished) {
      sessionEstablished = false
      redirectToLogin(true)
    }
  } else {
    sessionEstablished = true
  }
  throw new ApiError(res.status, detail)
}

const get = <T>(path: string) => request<T>(path)
const post = <T>(path: string, body?: unknown) =>
  request<T>(path, { method: 'POST', body: body !== undefined ? JSON.stringify(body) : undefined })
const put = <T>(path: string, body: unknown) =>
  request<T>(path, { method: 'PUT', body: JSON.stringify(body) })
const del = <T>(path: string) => request<T>(path, { method: 'DELETE' })

// ---------------------------------------------------------------------------
// Auth
// ---------------------------------------------------------------------------

export interface ApiTokenSummary {
  id: number
  name: string
  prefix: string
  created_at: string
  last_used_at: string | null
  expires_at: string | null
  scopes?: string | null
}

export interface UserSummary {
  id: number
  username: string
  is_admin: boolean
  created_at: string
  last_login: string | null
}

export const auth = {
  login: (username: string, password: string, totp_code?: string) =>
    post<User>('/api/auth/login', { username, password, totp_code }),
  logout: () => post('/api/auth/logout'),
  me: () => get<User>('/api/auth/me'),
  changePassword: (current_password: string, new_password: string) =>
    put('/api/auth/password', { current_password, new_password }),
  listTokens: () => get<ApiTokenSummary[]>('/api/auth/tokens'),
  createToken: (data: string | { name: string; scopes?: string[]; expires_days?: number }) =>
    post<ApiTokenSummary & { token: string }>('/api/auth/tokens',
      typeof data === 'string' ? { name: data } : data),
  revokeToken: (id: number) => del(`/api/auth/tokens/${id}`),
  // 2FA — issue #18
  totpSetup: () => post<{ secret: string; uri: string; qr_svg: string }>('/api/auth/2fa/setup'),
  totpVerify: (code: string) => post<{ detail: string }>('/api/auth/2fa/verify', { code }),
  totpDisable: (password: string) => post<{ detail: string }>('/api/auth/2fa/disable', { password }),
  totpStatus: () => get<{ enabled: boolean }>('/api/auth/2fa/status'),
  // User management (admin only) — issue #39
  listUsers: () => get<UserSummary[]>('/api/auth/users'),
  createUser: (data: { username: string; password: string; is_admin: boolean }) =>
    post<UserSummary>('/api/auth/users', data),
  updateUser: (id: number, data: { is_admin?: boolean; password?: string }) =>
    put<UserSummary>(`/api/auth/users/${id}`, data),
  deleteUser: (id: number) => del(`/api/auth/users/${id}`),
  events: (page = 1, limit = 50) =>
    get<{ total: number; page: number; limit: number; items: AuthEvent[] }>(
      `/api/auth/events?page=${page}&limit=${limit}`
    ),
  // Password policy (issue #62) — configurable minimum length
  getPasswordPolicy: () => get<{ min_length: number }>('/api/auth/password-policy'),
  updatePasswordPolicy: (min_length: number) =>
    put<{ min_length: number }>('/api/auth/password-policy', { min_length }),
}

export interface AuthEvent {
  id: number
  created_at: string
  event_type: string
  username: string | null
  actor: string | null
  ip_address: string | null
  detail: string | null
  success: boolean
}

// ---------------------------------------------------------------------------
// Servers
// ---------------------------------------------------------------------------

export interface ServerCommands {
  connection: string
  conffile_action: string  // configured policy (Settings → Schedule), used by every upgrade
  locale_prefix: string    // prepended to every command so apt's output is untranslated (#108)
  sections: {
    title: string
    description: string | null
    commands: { label: string; command: string; note: string | null }[]
  }[]
}

export const servers = {
  list: (params?: { group_id?: number; status?: string }) => {
    const q = new URLSearchParams()
    if (params?.group_id != null) q.set('group_id', String(params.group_id))
    if (params?.status) q.set('status', params.status)
    return get<Server[]>(`/api/servers${q.toString() ? '?' + q : ''}`)
  },
  create: (data: {
    name: string
    hostname: string
    username: string
    ssh_port?: number
    group_id?: number
    group_ids?: number[]
    tag_ids?: number[]
    tag_names?: string[]
    ssh_private_key?: string
    notes?: string
  }) => post<Server>('/api/servers', data),
  update: (id: number, data: Partial<Server> & {
    tag_ids?: number[]
    tag_names?: string[]
    group_ids?: number[]
    ssh_private_key?: string
    notes?: string
  }) => put<Server>(`/api/servers/${id}`, data),
  /** Save the shared manual dashboard order (admin only), first to last. */
  setOrder: (serverIds: number[]) => put<{ success: boolean; count: number }>('/api/servers/order', { server_ids: serverIds }),
  /** Read-only preview of the shell commands apt-ui runs on this server. */
  commands: (id: number) => get<ServerCommands>(`/api/servers/${id}/commands`),
  clearSshKey: (id: number) => del(`/api/servers/${id}/ssh-key`),
  generateSshKey: () => post<{ private_key: string; public_key: string }>('/api/servers/generate-ssh-key', {}),
  remove: (id: number) => del(`/api/servers/${id}`),
  reboot: (id: number) => post<{ success: boolean; detail: string }>(`/api/servers/${id}/reboot`),
  rollback: (id: number, snapshot: string) => post<{ success: boolean; detail: string }>(`/api/servers/${id}/rollback`, { snapshot }),
  impact: (id: number) => get<{ available: boolean; detail?: string; reboot_required?: boolean; kernel_current?: string | null; kernel_expected?: string | null; services?: string[] }>(`/api/servers/${id}/impact`),
  runCommand: (server_ids: number[], command: string) =>
    post<{ command: string; grouped: { output: string; servers: string[]; count: number }[] }>(
      '/api/servers/run-command', { server_ids, command }
    ),
  test: (id: number) => post<{ success: boolean; detail: string }>(`/api/servers/${id}/test`),
  reachability: () => get<Record<string, boolean>>('/api/servers/reachability'),
  check: (id: number) => post<{ status: string; packages_available: number }>(`/api/servers/${id}/check`),
  checkAll: () => post<{ detail: string; total: number }>('/api/servers/check-all'),
  refreshAll: () => post<{ detail: string; total: number }>('/api/servers/refresh-all'),
  refresh: (id: number) => post<{ status: string; packages_available: number }>(`/api/servers/${id}/refresh`, {}),
  checkProgress: () => get<CheckAllProgress>('/api/servers/check-all/progress'),
  upgrade: (id: number, action: string, allow_phased: boolean) =>
    post(`/api/servers/${id}/upgrade`, { action, allow_phased }),
  upgradeAll: (action: string, allow_phased: boolean) =>
    post('/api/servers/upgrade-all', { action, allow_phased }),
  packages: (id: number) =>
    get<{ packages: PackageInfo[]; held: string[]; autoremove: string[]; checked_at: string }>(`/api/servers/${id}/packages`),
  packageSearch: (id: number, q: string) =>
    get<PackageSearchResult[]>(`/api/servers/${id}/packages/search?q=${encodeURIComponent(q)}`),
  history: (id: number, page = 1) =>
    get<{ total: number; page: number; items: UpdateHistory[] }>(`/api/servers/${id}/history?page=${page}`),
  setAutoSecurityUpdates: (id: number, enable: boolean) =>
    post<{ success: boolean; auto_security_updates: string }>(`/api/servers/${id}/auto-security-updates`, { enable }),
  dpkgLog: (id: number, params?: { package?: string; action?: string; days?: number; limit?: number; offset?: number }) => {
    const q = new URLSearchParams()
    if (params?.package) q.set('package', params.package)
    if (params?.action) q.set('action', params.action)
    if (params?.days != null) q.set('days', String(params.days))
    if (params?.limit != null) q.set('limit', String(params.limit))
    if (params?.offset != null) q.set('offset', String(params.offset))
    return get<{ total: number; offset: number; limit: number; items: DpkgLogEntry[] }>(
      `/api/servers/${id}/dpkg-log${q.toString() ? '?' + q : ''}`
    )
  },
  validateDebUrl: (id: number, url: string) =>
    post<{ valid: boolean; filename?: string; content_length?: number | null; error?: string }>(
      `/api/servers/${id}/validate-deb-url`, { url }
    ),
  aptRepos: (id: number) =>
    get<{ files: AptRepoFile[] }>(`/api/servers/${id}/apt-repos`),
  saveAptRepo: (id: number, path: string, content: string) =>
    request<{ ok: boolean }>(`/api/servers/${id}/apt-repos`, {
      method: 'PUT',
      body: JSON.stringify({ path, content }),
    }),
  deleteAptRepo: (id: number, path: string) =>
    request<{ ok: boolean }>(`/api/servers/${id}/apt-repos`, {
      method: 'DELETE',
      body: JSON.stringify({ path }),
    }),
  compare: (server_ids: number[]) =>
    post<{
      servers: { id: number; name: string; hostname: string }[]
      packages: Record<string, Record<string, string | null>>
      errors: Record<string, string>
    }>('/api/servers/compare', { server_ids }),
  searchPackage: (name: string, mode: 'exact' | 'contains' | 'starts-with' | 'ends-with' | 'regex' = 'contains') =>
    post<{
      servers: { id: number; name: string; hostname: string }[]
      matches: Record<string, Record<string, string>>  // pkg → { server_id: version }
      errors: Record<string, string>
    }>('/api/servers/search-package', { name, mode }),
  health: (id: number) =>
    get<{
      failed_services: { unit: string; load: string; active: string; sub: string; description: string }[]
      recent_errors: string[]
      reboots: string[]
      collected_at: string
    }>(`/api/servers/${id}/health`),
  restartService: (id: number, unit: string) =>
    post<{ success: boolean; unit: string; stdout: string; stderr: string }>(
      `/api/servers/${id}/restart-service`, { unit }
    ),
  holdPackage: (id: number, pkg: string, hold: boolean) =>
    post<{ success: boolean; package: string; hold: boolean; stdout: string; stderr: string }>(
      `/api/servers/${id}/hold-package`, { package: pkg, hold }
    ),
  bulkHold: (server_ids: number[], pkg: string, hold: boolean) =>
    post<{ package: string; hold: boolean; results: Record<string, { success: boolean; stdout: string; stderr: string }> }>(
      '/api/servers/bulk-hold', { server_ids, package: pkg, hold }
    ),
  uploadDeb: (id: number, file: File, signal?: AbortSignal) => {
    const form = new FormData()
    form.append('file', file)
    return fetch(`/api/servers/${id}/upload-deb`, {
      method: 'POST', credentials: 'include', body: form, signal,
    }).then(async r => {
      if (!r.ok) {
        const body = await r.json().catch(() => ({}))
        throw new Error(body.detail || `HTTP ${r.status}`)
      }
      return r.json() as Promise<{ remote_path: string; filename: string; size: number }>
    })
  },
}

// ---------------------------------------------------------------------------
// Groups
// ---------------------------------------------------------------------------

export const groups = {
  list: () => get<ServerGroup[]>('/api/groups'),
  create: (data: { name: string; color?: string; sort_order?: number }) =>
    post<ServerGroup>('/api/groups', data),
  update: (id: number, data: Partial<ServerGroup>) => put<ServerGroup>(`/api/groups/${id}`, data),
  remove: (id: number) => del(`/api/groups/${id}`),
}

// ---------------------------------------------------------------------------
// Tags
// ---------------------------------------------------------------------------

export const tags = {
  list: () => get<Tag[]>('/api/tags'),
  create: (data: { name: string; color?: string; sort_order?: number }) =>
    post<Tag>('/api/tags', data),
  update: (id: number, data: Partial<Tag>) => put<Tag>(`/api/tags/${id}`, data),
  remove: (id: number) => del(`/api/tags/${id}`),
}

// ---------------------------------------------------------------------------
// Templates
// ---------------------------------------------------------------------------

export const templates = {
  list: () => get<Template[]>('/api/templates'),
  create: (data: { name: string; description?: string; packages?: { package_name: string; notes?: string }[] }) =>
    post<Template>('/api/templates', data),
  update: (id: number, data: { name?: string; description?: string }) =>
    put<Template>(`/api/templates/${id}`, data),
  remove: (id: number) => del(`/api/templates/${id}`),
  addPackage: (id: number, data: { package_name: string; notes?: string }) =>
    post<TemplatePackage>(`/api/templates/${id}/packages`, data),
  removePackage: (templateId: number, pkgId: number) =>
    del(`/api/templates/${templateId}/packages/${pkgId}`),
}

// ---------------------------------------------------------------------------
// Stats
// ---------------------------------------------------------------------------

export interface PendingUpdatePkg {
  name: string
  current_version: string
  available_version: string
  is_security: boolean
  is_phased: boolean
  is_kernel?: boolean
}

export interface FleetTrendPoint {
  recorded_at: string
  total_servers: number
  up_to_date: number
  updates_available: number
  security_servers: number
  errors: number
  reboot_required: number
  pending_packages_total: number
  security_packages_total: number
  pct_up_to_date: number | null
}

export const stats = {
  overview: () => get<FleetOverview>('/api/stats/overview'),
  trend: (days = 30) => get<{ points: FleetTrendPoint[] }>(`/api/stats/trend?days=${days}`),
  pendingUpdates: () =>
    get<{ servers: { id: number; packages: PendingUpdatePkg[] }[] }>('/api/stats/pending-updates'),
  pendingAutoremove: () =>
    get<{ servers: { id: number; packages: string[]; checked_at: string | null }[] }>('/api/stats/pending-autoremove'),
  globalHistory: (page = 1, serverId?: number, status?: string) => {
    const params = new URLSearchParams({ page: String(page) })
    if (serverId !== undefined) params.set('server_id', String(serverId))
    if (status) params.set('status', status)
    return get<{ total: number; page: number; per_page: number; items: (UpdateHistory & { server_name: string })[] }>(`/api/history?${params}`)
  },
}

// ---------------------------------------------------------------------------
// Scheduler
// ---------------------------------------------------------------------------

export interface SchedulerHealth {
  running: boolean
  healthy: boolean
  issues: { job: string; label: string; reason: string }[]
}

export const scheduler = {
  status: () => get<ScheduleConfig>('/api/scheduler/status'),
  update: (data: Partial<ScheduleConfig>) => put<ScheduleConfig>('/api/scheduler/config', data),
  health: () => get<SchedulerHealth>('/api/scheduler/health'),
}

export interface MaintenanceWindow {
  id: number
  server_id: number | null   // null = global
  name: string
  start_minutes: number       // 0..1439
  end_minutes: number         // 0..1439
  days_of_week: number        // bitmask: bit 0=Mon ... bit 6=Sun
  enabled: boolean
  // 'deny' (default) blocks actions *inside* the window; 'allow' inverts it —
  // actions are permitted only inside, and blocked at all other times.
  // A deny window always wins over an overlapping allow window.
  mode: 'deny' | 'allow'
  created_at: string
}

export const maintenance = {
  list: () => get<MaintenanceWindow[]>('/api/maintenance'),
  create: (data: Omit<MaintenanceWindow, 'id' | 'created_at'>) =>
    post<MaintenanceWindow>('/api/maintenance', data),
  update: (id: number, data: Partial<Omit<MaintenanceWindow, 'id' | 'created_at'>>) =>
    put<MaintenanceWindow>(`/api/maintenance/${id}`, data),
  remove: (id: number) => del(`/api/maintenance/${id}`),
  active: () => get<{ blocked: Record<string, { window_id: number; name: string }>; checked_at: string }>('/api/maintenance/active'),
}

// ---------------------------------------------------------------------------
// Notifications
// ---------------------------------------------------------------------------

export const notifications = {
  getConfig: () => get<NotificationConfig>('/api/notifications/config'),
  updateConfig: (data: Partial<NotificationConfig>) =>
    put<NotificationConfig>('/api/notifications/config', data),
  // Test endpoints accept the current (unsaved) form values so "Send Test" exercises
  // what's on screen rather than the last-saved DB row (issue #62). The backend falls
  // back to the stored config for any field omitted, and for a masked secret placeholder.
  testEmail: (data?: Partial<NotificationConfig>) => post('/api/notifications/test/email', data),
  testTelegram: (data?: Partial<NotificationConfig>) => post('/api/notifications/test/telegram', data),
  testSlack: (data?: Partial<NotificationConfig>) => post('/api/notifications/test/slack', data),
  testWeeklyDigest: (data?: Partial<NotificationConfig>) =>
    post<{ detail: string; results: Record<'email' | 'telegram' | 'webhook' | 'slack', string> }>(
      '/api/notifications/test-weekly-digest', data
    ),
  // POST: the candidate bot token is a credential and must not travel in a query string.
  detectChatId: (telegram_bot_token?: string) =>
    post<{ chats: { id: number; title: string }[] }>(
      '/api/notifications/telegram/detect-chat-id',
      telegram_bot_token ? { telegram_bot_token } : undefined,
    ),
  history: (page = 1, limit = 50) =>
    get<{ total: number; page: number; limit: number; items: NotificationLog[] }>(
      `/api/notifications/history?page=${page}&limit=${limit}`
    ),
  listDestinations: () => get<NotificationDestination[]>('/api/notifications/destinations'),
  createDestination: (data: Partial<NotificationDestination>) =>
    post<NotificationDestination>('/api/notifications/destinations', data),
  updateDestination: (id: number, data: Partial<NotificationDestination>) =>
    put<NotificationDestination>(`/api/notifications/destinations/${id}`, data),
  deleteDestination: (id: number) => del(`/api/notifications/destinations/${id}`),
  testDestination: (id: number) => post(`/api/notifications/destinations/${id}/test`),
}

export interface NotificationDestination {
  id: number
  name: string
  type: 'discord' | 'mattermost' | 'ntfy' | 'webhook' | 'pagerduty' | 'opsgenie'
  url: string
  events: string | null
  enabled: boolean
  created_at: string
}

// ---------------------------------------------------------------------------
// Config export / import
// ---------------------------------------------------------------------------

export const config = {
  export: () => get<Record<string, unknown>>('/api/config/export'),
  import: (data: Record<string, unknown>, opts?: { overwrite_servers?: boolean; overwrite_schedule?: boolean; overwrite_notifications?: boolean }) =>
    post<{ imported: Record<string, unknown> }>('/api/config/import', { data, ...opts }),
  features: () => get<{ enable_terminal: boolean }>('/api/config/features'),
  exportCsv: () =>
    fetch('/api/config/servers/csv', { credentials: 'include' }).then(assertOk),
  importCsv: (file: File, overwrite = false) => {
    const form = new FormData()
    form.append('file', file)
    return fetch(`/api/config/servers/csv?overwrite=${overwrite}`, {
      method: 'POST', credentials: 'include', body: form,
    }).then(assertOk).then(r => r.json() as Promise<{ added: number; skipped: number }>)
  },
}

export const tailscale = {
  status: () => get<import('@/types').TailscaleStatus>('/api/tailscale/status'),
}

export interface ReleaseCheckResult {
  current: string
  latest: string | null
  url?: string
  published_at?: string | null
  update_available: boolean
  error: string | null
}

export const releaseCheck = {
  status: () => get<ReleaseCheckResult>('/api/release-check'),
}

export interface UpgradeHook {
  id: number
  server_id: number | null  // null = global
  name: string
  phase: 'pre' | 'post'
  command: string
  hook_type: 'shell' | 'http'
  sort_order: number
  enabled: boolean
  created_at: string
}

export const hooks = {
  list: () => get<UpgradeHook[]>('/api/hooks'),
  create: (data: Omit<UpgradeHook, 'id' | 'created_at'>) =>
    post<UpgradeHook>('/api/hooks', data),
  update: (id: number, data: Partial<Omit<UpgradeHook, 'id' | 'created_at'>>) =>
    put<UpgradeHook>(`/api/hooks/${id}`, data),
  remove: (id: number) => del(`/api/hooks/${id}`),
}

export interface SshAuditEntry {
  id: number
  server_id: number
  server_name: string
  started_at: string
  duration_ms: number | null
  initiated_by: string
  command: string
  exit_code: number | null
  output_excerpt: string | null
}

export const reports = {
  patchCoverage: () => get<{
    generated_at: string
    total_enabled_servers: number
    summary: { checked_in_24h: number; checked_in_7d: number; checked_in_30d: number; pct_24h: number; pct_7d: number; pct_30d: number }
    servers: { server: string; hostname: string; last_check: string | null; in_24h: boolean; in_7d: boolean; in_30d: boolean }[]
  }>('/api/reports/patch-coverage'),
  upgradeSuccessRate: (days = 30) => get<{
    generated_at: string
    window_days: number
    summary: { total_success: number; total_error: number; overall_rate: number | null }
    servers: { server: string; hostname: string; success: number; error: number; running: number; success_rate: number | null }[]
  }>(`/api/reports/upgrade-success-rate?days=${days}`),
  securitySla: (slaDays = 7, windowDays = 90) => get<{
    generated_at: string
    sla_days: number
    window_days: number
    summary: { in_sla: number; out_of_sla: number; no_security_seen: number; pct_in_sla: number | null }
    servers: { server: string; hostname: string; first_security_seen: string | null; cleared_at: string | null; days_to_clear: number | null; in_sla: boolean | null }[]
  }>(`/api/reports/security-sla?sla_days=${slaDays}&window_days=${windowDays}`),
}

// ---------------------------------------------------------------------------
// Security / CVE inventory (issue #54)
// ---------------------------------------------------------------------------

export interface CveListParams {
  status?: 'pending' | 'fixed' | 'all'
  severity?: string         // CSV: "critical,high"
  group_id?: number
  tag?: string
  since?: string            // ISO date
  until?: string            // ISO date
}

// --- CVE remediation planner (issue #62) -----------------------------------
export interface RemediationMatchedPackage {
  name: string
  current_version: string
  available_version: string
  required_fixed_version: string
}

export interface RemediationServerEntry {
  server_id: number
  name: string
  hostname: string
  ubuntu_codename: string | null
  status: 'fix_pending' | 'not_pending'
  version_confidence: 'exact' | 'approximate' | null
  matched_packages: RemediationMatchedPackage[]
  note: string | null
}

export interface RemediationPlanServer {
  server_id: number
  name: string
  packages: string[]
}

export interface RemediationPlan {
  identifier: string
  found: boolean
  message?: string
  cve_id?: string | null
  usn_ids?: string[]
  expected_packages?: string[]
  affected_servers?: RemediationServerEntry[]
  pending_count?: number
  not_pending_count?: number
  remediation_plan?: RemediationPlanServer[]
}

export const security = {
  remediation: (identifier: string) =>
    get<RemediationPlan>(`/api/security/remediation/${encodeURIComponent(identifier)}`),
  list: (params?: CveListParams) => {
    const q = new URLSearchParams()
    if (params?.status) q.set('status', params.status)
    if (params?.severity) q.set('severity', params.severity)
    if (params?.group_id != null) q.set('group_id', String(params.group_id))
    if (params?.tag) q.set('tag', params.tag)
    if (params?.since) q.set('since', params.since)
    if (params?.until) q.set('until', params.until)
    return get<import('@/types').CveInventoryRow[]>(
      `/api/security/cves${q.toString() ? '?' + q : ''}`
    )
  },
  summary: () => get<import('@/types').CveSummary>('/api/security/summary'),
}

export const sshAudit = {
  list: (params?: { server_id?: number; page?: number; limit?: number }) => {
    const q = new URLSearchParams()
    if (params?.server_id != null) q.set('server_id', String(params.server_id))
    if (params?.page) q.set('page', String(params.page))
    if (params?.limit) q.set('limit', String(params.limit))
    return get<{ total: number; page: number; limit: number; items: SshAuditEntry[] }>(
      `/api/servers/audit-log${q.toString() ? '?' + q : ''}`
    )
  },
}

// ---------------------------------------------------------------------------
// Persistent task queue / reattach-to-in-flight-operations (issue #62)
// ---------------------------------------------------------------------------

export const tasks = {
  list: (params?: { status?: string; task_type?: string; server_id?: number; page?: number; per_page?: number }) => {
    const q = new URLSearchParams()
    if (params?.status) q.set('status', params.status)
    if (params?.task_type) q.set('task_type', params.task_type)
    if (params?.server_id != null) q.set('server_id', String(params.server_id))
    if (params?.page) q.set('page', String(params.page))
    if (params?.per_page) q.set('per_page', String(params.per_page))
    return get<{ total: number; page: number; per_page: number; items: Task[] }>(
      `/api/tasks${q.toString() ? '?' + q : ''}`
    )
  },
  // `log_offset` defaults to 0 (full transcript); pass the previous response's
  // `log_next_offset` to fetch only what's new since then.
  get: (id: number, logOffset = 0) =>
    get<TaskDetail>(`/api/tasks/${id}?log_offset=${logOffset}`),
  cancel: (id: number) => post<Task>(`/api/tasks/${id}/cancel`),
}

export const aptcache = {
  list:       () => get<import('@/types').AptCacheServer[]>('/api/aptcache'),
  add:        (data: { label: string; host: string; port: number }) =>
                post<import('@/types').AptCacheServer>('/api/aptcache', data),
  update:     (id: number, data: Partial<{ label: string; host: string; port: number; enabled: boolean }>) =>
                put<import('@/types').AptCacheServer>(`/api/aptcache/${id}`, data),
  remove:     (id: number) => del(`/api/aptcache/${id}`),
  stats:      (id: number) => get<import('@/types').AptCacheStats>(`/api/aptcache/${id}/stats`),
  allStats:   () => get<import('@/types').AptCacheStats[]>('/api/aptcache/stats/all'),
}

// ---------------------------------------------------------------------------
// WebSocket helpers
// ---------------------------------------------------------------------------

// Shared onclose wrapper: forwards the CloseEvent to the caller (so consumers can
// distinguish a clean completion from a failure via ev.wasClean / ev.code) and, on
// an auth-failure close (server sends 1008), redirects to login like an HTTP 401 does.
function wsClose(onClose?: (ev?: CloseEvent) => void) {
  return (ev: CloseEvent) => {
    if (ev.code === 1008) {
      redirectToLogin(true)
    }
    onClose?.(ev)
  }
}

export function createUpgradeWebSocket(
  serverId: number | 'all',
  params: { action: string; allow_phased: boolean; reboot_if_required?: boolean; server_ids?: number[] },
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
): WebSocket {
  const url = serverId === 'all'
    ? `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/upgrade-all`
    : `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/upgrade/${serverId}`

  const ws = new WebSocket(url)

  ws.onopen = () => {
    ws.send(JSON.stringify(params))
  }

  ws.onmessage = (event) => {
    try {
      onMessage(JSON.parse(event.data))
    } catch {}
  }

  ws.onclose = wsClose(onClose)

  return ws
}

export function createSelectiveUpgradeWebSocket(
  serverId: number,
  params: { packages: string[]; allow_phased: boolean },
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
): WebSocket {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/upgrade-selective/${serverId}`
  const ws = new WebSocket(url)
  ws.onopen = () => { ws.send(JSON.stringify(params)) }
  ws.onmessage = (event) => { try { onMessage(JSON.parse(event.data)) } catch {} }
  ws.onclose = wsClose(onClose)
  return ws
}

export function createAptUpdateWebSocket(
  serverId: number,
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
): WebSocket {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/apt-update/${serverId}`
  const ws = new WebSocket(url)
  ws.onmessage = (event) => { try { onMessage(JSON.parse(event.data)) } catch {} }
  ws.onclose = wsClose(onClose)
  return ws
}

export function createAutoremoveWebSocket(
  serverId: number,
  params: { packages: string[] | null },
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
): WebSocket {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/autoremove/${serverId}`
  const ws = new WebSocket(url)
  ws.onopen = () => { ws.send(JSON.stringify(params)) }
  ws.onmessage = (event) => { try { onMessage(JSON.parse(event.data)) } catch {} }
  ws.onclose = wsClose(onClose)
  return ws
}

export function createAutoremoveAllWebSocket(
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
  params?: { server_ids?: number[] },
): WebSocket {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/autoremove-all`
  const ws = new WebSocket(url)
  ws.onopen = () => { ws.send(JSON.stringify(params ?? {})) }
  ws.onmessage = (event) => { try { onMessage(JSON.parse(event.data)) } catch {} }
  ws.onclose = wsClose(onClose)
  return ws
}

export function createRebootAllWebSocket(
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
  params?: { server_ids?: number[] },
): WebSocket {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/reboot-all`
  const ws = new WebSocket(url)
  ws.onopen = () => { ws.send(JSON.stringify(params ?? {})) }
  ws.onmessage = (event) => { try { onMessage(JSON.parse(event.data)) } catch {} }
  ws.onclose = wsClose(onClose)
  return ws
}

export function createInstallWebSocket(
  serverId: number,
  packages: string[],
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
): WebSocket {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/install/${serverId}`
  const ws = new WebSocket(url)
  ws.onopen = () => { ws.send(JSON.stringify({ packages })) }
  ws.onmessage = (event) => { try { onMessage(JSON.parse(event.data)) } catch {} }
  ws.onclose = wsClose(onClose)
  return ws
}

export function createDryRunWebSocket(
  serverId: number,
  params: { action: string; allow_phased: boolean },
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
): WebSocket {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/dry-run/${serverId}`
  const ws = new WebSocket(url)
  ws.onopen = () => { ws.send(JSON.stringify(params)) }
  ws.onmessage = (event) => { try { onMessage(JSON.parse(event.data)) } catch {} }
  ws.onclose = wsClose(onClose)
  return ws
}

export function createEepromUpdateWebSocket(
  serverId: number,
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
): WebSocket {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/eeprom-update/${serverId}`
  const ws = new WebSocket(url)
  ws.onmessage = (event) => { try { onMessage(JSON.parse(event.data)) } catch {} }
  ws.onclose = wsClose(onClose)
  return ws
}

export function createPveUpgradeWebSocket(
  serverId: number,
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
): WebSocket {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/pveupgrade/${serverId}`
  const ws = new WebSocket(url)
  ws.onmessage = (event) => { try { onMessage(JSON.parse(event.data)) } catch {} }
  ws.onclose = wsClose(onClose)
  return ws
}

export function createAptProxyWebSocket(
  serverId: number,
  params: { enable: boolean; mode?: 'manual' | 'auto'; proxy_url?: string },
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
): WebSocket {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/apt-proxy/${serverId}`
  const ws = new WebSocket(url)
  ws.onopen = () => { ws.send(JSON.stringify(params)) }
  ws.onmessage = (event) => { try { onMessage(JSON.parse(event.data)) } catch {} }
  ws.onclose = wsClose(onClose)
  return ws
}

export function createAutoSecurityUpdatesWebSocket(
  serverId: number,
  params: { enable: boolean },
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
): WebSocket {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/auto-security-updates/${serverId}`
  const ws = new WebSocket(url)
  ws.onopen = () => { ws.send(JSON.stringify(params)) }
  ws.onmessage = (event) => { try { onMessage(JSON.parse(event.data)) } catch {} }
  ws.onclose = wsClose(onClose)
  return ws
}

export function createTemplateApplyWebSocket(
  templateId: number,
  serverIds: number[],
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
): WebSocket {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/template-apply/${templateId}`
  const ws = new WebSocket(url)
  ws.onopen = () => { ws.send(JSON.stringify({ server_ids: serverIds })) }
  ws.onmessage = (event) => { try { onMessage(JSON.parse(event.data)) } catch {} }
  ws.onclose = wsClose(onClose)
  return ws
}

export function createInstallDebWebSocket(
  serverId: number,
  params: { source: 'url'; url: string } | { source: 'remote'; path: string },
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
): WebSocket {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/install-deb/${serverId}`
  const ws = new WebSocket(url)
  ws.onopen = () => { ws.send(JSON.stringify(params)) }
  ws.onmessage = (event) => { try { onMessage(JSON.parse(event.data)) } catch {} }
  ws.onclose = wsClose(onClose)
  return ws
}

export function createAptReposTestWebSocket(
  serverId: number,
  onMessage: (msg: Record<string, unknown>) => void,
  onClose?: (ev?: CloseEvent) => void,
): WebSocket {
  const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/apt-repos-test/${serverId}`
  const ws = new WebSocket(url)
  ws.onmessage = (event) => { try { onMessage(JSON.parse(event.data)) } catch {} }
  ws.onclose = wsClose(onClose)
  return ws
}
