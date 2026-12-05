import { useState, useEffect, useRef, useCallback, useMemo } from 'react'
import ContainerBadge from '@/components/ContainerBadge'
import { useParams, Link, useLocation } from 'react-router-dom'
import { servers as serversApi, groups as groupsApi, tags as tagsApi, config as configApi } from '@/api/client'
import type { DpkgLogEntry, AptRepoFile, ServerCommands } from '@/api/client'
import type { Server, PackageInfo, UpdateHistory, ServerGroup, Tag } from '@/types'
import { useJobStore } from '@/hooks/useJobStore'
import { confirmDialog } from '@/hooks/useConfirm'
import { toast } from '@/hooks/useToast'
import { useAuthStore } from '@/hooks/useAuth'
import { createUpgradeWebSocket, createSelectiveUpgradeWebSocket, createAutoremoveWebSocket, createAptUpdateWebSocket, createAutoSecurityUpdatesWebSocket, createAptProxyWebSocket, createEepromUpdateWebSocket, createDryRunWebSocket, createAptReposTestWebSocket, createPveUpgradeWebSocket } from '@/api/client'
import DebInstallModal from '@/components/DebInstallModal'
import { LineChart, Line, XAxis, YAxis, Tooltip, ResponsiveContainer } from 'recharts'
import Convert from 'ansi-to-html'
import StatusDot from '@/components/StatusDot'
import PackageInstallModal from '@/components/PackageInstallModal'
import CopySshButton from '@/components/CopySshButton'
import { pushRecentServer } from '@/components/CommandPalette'
import { formatDateTime, formatDate } from '@/utils/datetime'
import { ArrowLeft, Camera, Check, ChevronDown, ChevronUp, CircleArrowUp, Container, Cpu, FileText, Info, LoaderCircle, Lock, Pin, RefreshCw, RotateCcw, RotateCw, ServerCog, Shield, SkipForward, TriangleAlert, X, Zap } from 'lucide-react'

const ansiConvert = new Convert({ escapeXML: true })

// Handle \r (carriage return) in terminal output so apt progress lines
// overwrite in place rather than accumulating into one long concatenated line.
// \r\n (Windows / dpkg line endings) is treated as a plain newline so that
// lines like "Preparing to unpack ...\r\n" are not silently dropped.
function applyChunk(lines: string[], chunk: string): string[] {
  const result = [...lines]
  let current = result.length > 0 ? result.pop()! : ''
  let i = 0
  while (i < chunk.length) {
    const ch = chunk[i]
    if (ch === '\n') {
      result.push(current)
      current = ''
      i++
    } else if (ch === '\r') {
      if (chunk[i + 1] === '\n') {
        // \r\n — treat as a regular newline, preserve content
        result.push(current)
        current = ''
        i += 2
      } else {
        // bare \r — carriage return, overwrite current line
        current = ''
        i++
      }
    } else {
      // Scan forward to the next control character
      let end = i + 1
      while (end < chunk.length && chunk[end] !== '\r' && chunk[end] !== '\n') end++
      current += chunk.slice(i, end)
      i = end
    }
  }
  result.push(current)
  return result
}

// A stream socket that closes without ever having sent a terminal
// `complete` / `error` message was cut short (network blip, backend restart,
// expired auth) — the run did NOT finish cleanly. Treating that as a clean
// finish silently dropped the spinner and left bell jobs "running" forever.
// (`wsClose` in api/client.ts already redirects to /login?expired=1 on code
// 1008, so that case only needs an honest message here.)
function abnormalCloseMessage(ev?: CloseEvent): string {
  if (ev?.code === 1008) return 'Session expired — redirecting to login…'
  const code = ev?.code ? ` (code ${ev.code})` : ''
  return `Connection closed before the run finished${code} — it may still be running on the server.`
}

const TABS = ['Packages', 'Upgrade', 'Apt Repos', 'Health', 'History', 'dpkg Log', 'Stats', 'Commands', 'Shell'] as const
type Tab = typeof TABS[number]

export default function ServerDetail() {
  const { id } = useParams<{ id: string }>()
  const serverId = parseInt(id!)
  const location = useLocation()

  const [server, setServer] = useState<Server | null>(null)
  const [loaded, setLoaded] = useState(false)
  const [groupList, setGroupList] = useState<ServerGroup[]>([])
  const { user: currentUser } = useAuthStore()
  const isAdmin = !!currentUser?.is_admin
  // Shell is admin-only server-side (interactive root shell) — don't offer the tab.
  const visibleTabs = TABS.filter(t => t !== 'Shell' || isAdmin)
  const [tab, setTab] = useState<Tab>('Packages')
  const [checking, setChecking] = useState(false)
  // A non-admin who deep-links to (or was left on) the Shell tab falls back to Packages.
  const effectiveTab: Tab = tab === 'Shell' && !isAdmin ? 'Packages' : tab
  // 'waiting'/'back'/'failed' track the post-reboot "did it come back" indicator (issue #62)
  const [rebootState, setRebootState] = useState<'idle' | 'confirm' | 'rebooting' | 'waiting' | 'back' | 'failed'>('idle')
  const alwaysShowReboot = localStorage.getItem('dashboard:alwaysShowReboot') === 'true'
  const [rebootMsg, setRebootMsg] = useState<string | null>(null)
  const [rebootStartedAt, setRebootStartedAt] = useState<number | null>(null)
  const [rebootElapsedSec, setRebootElapsedSec] = useState(0)
  const [checkError, setCheckError] = useState<string | null>(null)
  const [showEdit, setShowEdit] = useState(false)
  const { addJob, updateJob } = useJobStore()

  const load = useCallback(async () => {
    try {
      const [list, glist] = await Promise.all([serversApi.list(), groupsApi.list()])
      const s = list.find(x => x.id === serverId) || null
      setServer(s)
      setGroupList(glist)
      // Only mark loaded on a successful fetch, so a transient/network error keeps
      // showing "Loading…" rather than a misleading "Server not found".
      setLoaded(true)
    } catch {
      // Swallow so the effect's load() doesn't produce an unhandled rejection.
    }
  }, [serverId])

  useEffect(() => { load() }, [load])

  // Track this visit in the command palette's recent-servers list
  useEffect(() => {
    if (!Number.isNaN(serverId)) pushRecentServer(serverId)
  }, [serverId])

  useEffect(() => {
    if ((location.state as any)?.openEdit) {
      setShowEdit(true)
    }
  }, [location.state])

  // Auto-select tab from navigation state
  useEffect(() => {
    if ((location.state as any)?.tab) {
      setTab((location.state as any).tab as Tab)
    }
  }, [location.state])

  async function handleCheck() {
    const jobId = `check-${serverId}`
    setChecking(true)
    setCheckError(null)
    addJob({ id: jobId, type: 'check', label: `Check ${server?.name ?? serverId}`, status: 'running', link: `/servers/${serverId}`, startedAt: Date.now() })
    try {
      await serversApi.check(serverId)
      updateJob(jobId, { status: 'complete', completedAt: Date.now() })
      await load()
    } catch (err: unknown) {
      // Surface the failure on the page too — the bell job alone is easy to miss,
      // and a silent no-op looks like "Check Now" simply did nothing.
      updateJob(jobId, { status: 'error', completedAt: Date.now() })
      setCheckError(err instanceof Error ? err.message : String(err))
    } finally {
      setChecking(false)
    }
  }

  // Post-reboot "back online" indicator (issue #62). The backend already schedules its own
  // post-reboot check server-side (POST /api/servers/{id}/reboot -> schedule_reboot_check,
  // see backend/scheduler.py) which polls SSH every 30s for up to 10 minutes and then runs a
  // full update check. We can't add a dedicated WS/REST endpoint here (this agent only owns
  // this file + backend/routers/apt_repos.py), so this reuses the existing lightweight
  // `serversApi.test` SSH-connect probe and mirrors the cadence of ws_reboot_all's
  // TCP-reachability loop in backend/routers/upgrades.py (15s initial delay, 10s poll
  // interval, 10 min timeout) rather than inventing new polling behavior.
  const REBOOT_INITIAL_DELAY_MS = 15_000
  const REBOOT_POLL_INTERVAL_MS = 10_000
  const REBOOT_TIMEOUT_MS = 10 * 60 * 1000

  // setTimeout chain (not setInterval) driven by a cancel token, so a server switch or
  // unmount can never leak a timer or fire a setState after this component is gone.
  const rebootTrackRef = useRef<{ cancelled: boolean; timeoutId?: ReturnType<typeof setTimeout>; followupId?: ReturnType<typeof setTimeout> } | null>(null)

  const stopRebootTracking = useCallback(() => {
    const t = rebootTrackRef.current
    if (t) {
      t.cancelled = true
      if (t.timeoutId) clearTimeout(t.timeoutId)
      if (t.followupId) clearTimeout(t.followupId)
    }
    rebootTrackRef.current = null
  }, [])

  const startRebootTracking = useCallback(() => {
    stopRebootTracking()
    const token: { cancelled: boolean; timeoutId?: ReturnType<typeof setTimeout>; followupId?: ReturnType<typeof setTimeout> } = { cancelled: false }
    rebootTrackRef.current = token
    const startedAt = Date.now()
    setRebootStartedAt(startedAt)
    setRebootElapsedSec(0)
    setRebootState('waiting')

    const poll = async () => {
      if (token.cancelled) return
      if (Date.now() - startedAt >= REBOOT_TIMEOUT_MS) {
        setRebootElapsedSec(Math.floor((Date.now() - startedAt) / 1000))
        setRebootState('failed')
        return
      }
      let reachable = false
      try {
        const res = await serversApi.test(serverId)
        reachable = res.success
      } catch {
        reachable = false
      }
      if (token.cancelled) return
      if (reachable) {
        setRebootElapsedSec(Math.floor((Date.now() - startedAt) / 1000))
        setRebootState('back')
        // Refresh now, and once more shortly after — the backend's own scheduled
        // post-reboot check (schedule_reboot_check) may still be finishing its full apt
        // check even after SSH answers again, so a single immediate refresh can still show
        // stale reboot_required.
        load()
        token.followupId = setTimeout(() => { if (!token.cancelled) load() }, 20_000)
        return
      }
      token.timeoutId = setTimeout(poll, REBOOT_POLL_INTERVAL_MS)
    }

    token.timeoutId = setTimeout(poll, REBOOT_INITIAL_DELAY_MS)
  }, [serverId, load, stopRebootTracking])

  useEffect(() => stopRebootTracking, [stopRebootTracking])

  // Elapsed-time ticker, only while actively waiting — frozen once 'back'/'failed' is set.
  useEffect(() => {
    if (rebootState !== 'waiting' || rebootStartedAt == null) return
    const id = setInterval(() => {
      setRebootElapsedSec(Math.floor((Date.now() - rebootStartedAt) / 1000))
    }, 1000)
    return () => clearInterval(id)
  }, [rebootState, rebootStartedAt])

  async function handleReboot() {
    setRebootState('rebooting')
    setRebootMsg(null)
    try {
      const res = await serversApi.reboot(serverId)
      if (res.success) {
        startRebootTracking()
      } else {
        setRebootMsg(res.detail)
        setRebootState('idle')
      }
    } catch (err: unknown) {
      setRebootMsg((err as Error).message)
      setRebootState('idle')
    }
  }

  function dismissRebootTracking() {
    stopRebootTracking()
    setRebootState('idle')
    setRebootStartedAt(null)
  }

  if (!server) {
    // Distinguish "still fetching" from "no such server" (bad/non-numeric/deleted id)
    // so an unknown /servers/:id doesn't spin forever.
    if (!loaded && !Number.isNaN(serverId)) return (
      <div className="flex items-center justify-center py-20 text-text-muted font-mono text-sm">Loading…</div>
    )
    return (
      <div className="flex flex-col items-center justify-center py-20 gap-3 text-text-muted font-mono text-sm">
        <span>Server not found.</span>
        <Link to="/" className="text-green hover:underline"><ArrowLeft /> Back to dashboard</Link>
      </div>
    )
  }

  const c = server.latest_check
  const statusVal = checking ? 'checking' : (!c ? 'unknown' : c.status === 'error' ? 'error' : c.packages_available > 0 ? 'updates_available' : 'up_to_date')

  return (
    <div className="max-w-5xl mx-auto space-y-4">
      {/* Header */}
      <div className="flex items-center justify-between flex-wrap gap-3">
        <div className="flex items-center gap-3">
          <Link to="/" className="text-text-muted hover:text-text-primary text-sm"><ArrowLeft /> Dashboard</Link>
          <StatusDot status={statusVal as any} size="md" />
          <div>
            <h1 className="font-mono text-lg text-text-primary">{server.name}</h1>
            <p className="text-text-muted text-xs font-mono flex items-center gap-1.5">
              {server.hostname}:{server.ssh_port} · {server.username}
              <CopySshButton username={server.username} hostname={server.hostname} port={server.ssh_port} />
            </p>
          </div>
          {server.group_name && (
            <span
              className="badge text-xs"
              style={{ background: (server.group_color || '#3b82f6') + '22', color: server.group_color || '#3b82f6', border: `1px solid ${server.group_color || '#3b82f6'}44` }}
            >
              {server.group_name}
            </span>
          )}
        </div>
        <div className="flex gap-2 flex-wrap">
          <button onClick={handleCheck} disabled={checking} className="btn-secondary text-xs">
            {checking ? 'Checking…' : 'Check Now'}
          </button>
          {(c?.reboot_required || alwaysShowReboot) && rebootState === 'idle' && (
            <button onClick={() => setRebootState('confirm')} className="btn-secondary text-xs text-amber border-amber/40 hover:border-amber/70">
              <RotateCw /> Reboot
            </button>
          )}
          {(c?.reboot_required || alwaysShowReboot) && rebootState === 'confirm' && (
            <>
              <span className="text-xs text-amber font-mono self-center">Reboot {server.name}?</span>
              <button onClick={handleReboot} className="btn-danger text-xs">Yes, reboot</button>
              <button onClick={() => setRebootState('idle')} className="btn-secondary text-xs">Cancel</button>
            </>
          )}
          {rebootState === 'rebooting' && (
            <span className="text-xs text-text-muted font-mono self-center">Sending reboot…</span>
          )}
          {rebootState === 'waiting' && (
            <span className="text-xs text-amber font-mono self-center flex items-center gap-1.5">
              <span className="inline-block w-2 h-2 rounded-full bg-amber-400 animate-pulse" />
              Rebooting… waiting for {server.name} ({rebootElapsedSec}s)
            </span>
          )}
          {rebootState === 'back' && (
            <span className="text-xs text-green font-mono self-center flex items-center gap-1.5">
              <Check /> Back online ({rebootElapsedSec}s)
              <button onClick={dismissRebootTracking} className="text-text-muted hover:text-text-primary" title="Dismiss" aria-label="Dismiss"><X /></button>
            </span>
          )}
          {rebootState === 'failed' && (
            <span className="text-xs text-red font-mono self-center flex items-center gap-1.5">
              <X /> {server.name} did not come back within 10 minutes — check it manually.
              <button onClick={dismissRebootTracking} className="text-text-muted hover:text-text-primary" title="Dismiss" aria-label="Dismiss"><X /></button>
            </span>
          )}
          {rebootMsg && (
            <span className="text-xs text-text-muted font-mono self-center">{rebootMsg}</span>
          )}
          {checkError && (
            <span className="text-xs text-red font-mono self-center max-w-xs truncate" title={checkError}>
              <X /> Check failed: {checkError}
            </span>
          )}
          <button onClick={() => setShowEdit(v => !v)} className="btn-secondary text-xs">
            {showEdit ? 'Cancel Edit' : 'Edit'}
          </button>
        </div>
      </div>

      {/* Stats bar */}
      {c && (
        <div className="flex flex-wrap gap-3 text-xs font-mono text-text-muted">
          {server.os_info && <span className="text-text-primary">{server.os_info}</span>}
          <ContainerBadge virtType={server.virt_type} />
          {c.packages_available > 0 && (
            <span className="text-amber">{c.packages_available} updates ({c.security_packages} security)</span>
          )}
          {c.reboot_required && <span className="text-amber"><RotateCw /> reboot required</span>}
          {c.held_packages > 0 && <span className="text-blue">{c.held_packages} held packages</span>}
          {c.autoremove_count > 0 && <span className="text-amber">{c.autoremove_count} auto-removable</span>}
          {c.checked_at && <span>checked {formatDateTime(c.checked_at)}</span>}
          {server.last_apt_update && (
            <span title="Last time apt-get update was run on this server">
              apt index: {formatDateTime(server.last_apt_update)}
            </span>
          )}
          {server.apt_proxy && (
            <span className="text-cyan" title={`apt HTTP proxy: ${server.apt_proxy}`}><Zap /> proxy: {server.apt_proxy}</span>
          )}
        </div>
      )}
      {server.notes && (
        <div className="text-xs text-text-muted font-mono bg-surface-2 border border-border rounded px-3 py-2 whitespace-pre-wrap">
          <FileText /> {server.notes}
        </div>
      )}
      {/* Read-only / overlay root filesystem (issue #86) */}
      {server.root_fs_mode === 'overlay' && (
        <div className="text-xs bg-red/10 border border-red/30 text-red rounded px-3 py-2 space-y-1">
          <p className="font-medium"><Lock /> Root filesystem is a RAM-backed overlay — package changes are blocked</p>
          <p className="text-text-muted">
            Writes go to memory and are discarded at the next reboot (Raspberry Pi OS overlay file system,
            Ubuntu overlayroot), so an upgrade would report success and then silently revert. To patch this host,
            disable the overlay (e.g. <code className="font-mono">sudo raspi-config nonint do_overlayfs 1</code>),
            reboot, upgrade, then re-enable it and reboot again.
          </p>
        </div>
      )}
      {server.root_fs_mode === 'ro' && (
        <div className={`text-xs rounded px-3 py-2 space-y-1 border ${server.allow_readonly_root ? 'bg-blue/10 border-blue/30 text-blue' : 'bg-amber/10 border-amber/30 text-amber'}`}>
          <p className="font-medium">
            <Lock /> Root filesystem is mounted read-only{server.allow_readonly_root ? ' — upgrades allowed' : ' — package changes are blocked'}
          </p>
          <p className="text-text-muted">
            {server.allow_readonly_root
              ? 'Upgrades are allowed because this server is marked as remounted read-write around upgrades (e.g. via pre/post-upgrade hooks). If that isn\'t set up, they will fail.'
              : 'apt and dpkg can\'t write here, so upgrades would fail every time. If you remount it read-write around upgrades (e.g. pre/post-upgrade hooks), enable "Allow upgrades on a read-only root" under Edit.'}
          </p>
        </div>
      )}
      {c?.warning_message && (
        <div className="text-xs bg-amber/10 border border-amber/30 text-amber rounded px-3 py-2 font-mono break-words">
          <TriangleAlert /> {c.warning_message}
        </div>
      )}

      {/* Edit form */}
      {showEdit && (
        <EditServerForm
          server={server}
          groupList={groupList}
          onSaved={() => { load(); setShowEdit(false) }}
          onCancel={() => setShowEdit(false)}
        />
      )}

      {/* Tabs */}
      <div className="flex gap-1 border-b border-border">
        {visibleTabs.map(t => (
          <button
            key={t}
            onClick={() => setTab(t)}
            className={`px-4 py-2 text-sm transition-colors -mb-px border-b-2 ${
              effectiveTab === t ? 'border-green text-text-primary' : 'border-transparent text-text-muted hover:text-text-primary'
            }`}
          >
            {t}
          </button>
        ))}
      </div>

      {effectiveTab === 'Packages' && <PackagesTab serverId={serverId} server={server} onRefresh={load} />}
      {effectiveTab === 'Upgrade' && <UpgradePanel serverId={serverId} server={server} onRefresh={load} />}
      {effectiveTab === 'Shell' && <SshShellPanelWrapper serverId={serverId} />}
      {effectiveTab === 'History' && <HistoryTab serverId={serverId} />}
      {effectiveTab === 'Stats' && <StatsTab serverId={serverId} />}
      {effectiveTab === 'dpkg Log' && <DpkgLogTab serverId={serverId} />}
      {effectiveTab === 'Apt Repos' && <AptReposTab serverId={serverId} />}
      {effectiveTab === 'Health' && <HealthTab serverId={serverId} />}
      {effectiveTab === 'Commands' && <CommandsTab serverId={serverId} />}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Edit server form
// ---------------------------------------------------------------------------
function EditServerForm({ server, groupList, onSaved, onCancel }: {
  server: Server
  groupList: ServerGroup[]
  onSaved: () => void
  onCancel: () => void
}) {
  const [tagList, setTagList] = useState<Tag[]>([])
  const [editForm, setEditForm] = useState({
    name: server.name,
    hostname: server.hostname,
    username: server.username,
    ssh_port: String(server.ssh_port),
    is_enabled: server.is_enabled,
    group_ids: (server.groups || []).map(g => g.id),
    tag_ids: (server.tags || []).map(t => t.id),
    notes: server.notes ?? '',
    allow_readonly_root: server.allow_readonly_root ?? false,
  })
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [autoSecState, setAutoSecState] = useState(server.auto_security_updates)
  const [autoSecLines, setAutoSecLines] = useState<string[]>([])
  const [autoSecRunning, setAutoSecRunning] = useState(false)
  const [eepromState, setEepromState] = useState(server.eeprom_update_available)
  const [eepromLines, setEepromLines] = useState<string[]>([])
  const [eepromRunning, setEepromRunning] = useState(false)
  const eepromWsRef = useRef<WebSocket | null>(null)
  const eepromTermRef = useRef<HTMLDivElement | null>(null)
  const autoSecTermRef = useRef<HTMLDivElement>(null)
  const autoSecWsRef = useRef<WebSocket | null>(null)
  const [aptProxyState, setAptProxyState] = useState(server.apt_proxy)
  const [aptProxyInput, setAptProxyInput] = useState(
    server.apt_proxy && server.apt_proxy !== 'auto-apt-proxy' ? server.apt_proxy : ''
  )
  const [aptProxyMode, setAptProxyMode] = useState<'manual' | 'auto'>(
    server.apt_proxy === 'auto-apt-proxy' ? 'auto' : 'manual'
  )
  const [aptProxyLines, setAptProxyLines] = useState<string[]>([])
  const [aptProxyRunning, setAptProxyRunning] = useState(false)
  const aptProxyTermRef = useRef<HTMLDivElement>(null)
  const aptProxyWsRef = useRef<WebSocket | null>(null)

  useEffect(() => {
    tagsApi.list().then(setTagList)
  }, [])

  // Close any in-flight per-form streams on unmount (Cancel edit / Save / navigate away).
  useEffect(() => () => {
    eepromWsRef.current?.close()
    autoSecWsRef.current?.close()
    aptProxyWsRef.current?.close()
  }, [])

  useEffect(() => {
    setEditForm({
      name: server.name,
      hostname: server.hostname,
      username: server.username,
      ssh_port: String(server.ssh_port),
      is_enabled: server.is_enabled,
      group_ids: (server.groups || []).map(g => g.id),
      tag_ids: (server.tags || []).map(t => t.id),
      notes: server.notes ?? '',
      allow_readonly_root: server.allow_readonly_root ?? false,
    })
    setAutoSecState(server.auto_security_updates)
    setAptProxyState(server.apt_proxy)
    setAptProxyInput(server.apt_proxy && server.apt_proxy !== 'auto-apt-proxy' ? server.apt_proxy : '')
    setAptProxyMode(server.apt_proxy === 'auto-apt-proxy' ? 'auto' : 'manual')
  }, [server])

  function toggleGroup(id: number) {
    setEditForm(f => ({
      ...f,
      group_ids: f.group_ids.includes(id) ? f.group_ids.filter(x => x !== id) : [...f.group_ids, id],
    }))
  }

  function toggleTag(id: number) {
    setEditForm(f => ({
      ...f,
      tag_ids: f.tag_ids.includes(id) ? f.tag_ids.filter(x => x !== id) : [...f.tag_ids, id],
    }))
  }

  async function handleSave() {
    setSaving(true)
    setError(null)
    try {
      await serversApi.update(server.id, {
        name: editForm.name,
        hostname: editForm.hostname,
        username: editForm.username,
        ssh_port: parseInt(editForm.ssh_port) || 22,
        group_id: editForm.group_ids[0] ?? null,
        group_ids: editForm.group_ids,
        is_enabled: editForm.is_enabled,
        tag_ids: editForm.tag_ids,
        // Always send the field (even when empty) — `undefined` is dropped by
        // JSON.stringify, so clearing the textarea never reached the backend.
        notes: editForm.notes,
        allow_readonly_root: editForm.allow_readonly_root,
      })
      onSaved()
    } catch (err: unknown) {
      setError((err as Error).message)
    } finally {
      setSaving(false)
    }
  }

  function handleAutoSecToggle(enable: boolean) {
    setAutoSecLines([])
    setAutoSecRunning(true)
    autoSecWsRef.current?.close()
    const ws = createAutoSecurityUpdatesWebSocket(server.id, { enable }, (msg) => {
      if (msg.type === 'output') {
        setAutoSecLines(l => applyChunk(l, msg.data as string))
      } else if (msg.type === 'status') {
        setAutoSecLines(l => [...l, `\x1b[36m[${msg.data}]\x1b[0m\n`])
      } else if (msg.type === 'error') {
        setAutoSecLines(l => [...l, `\x1b[31m[error] ${msg.data}\x1b[0m\n`])
      } else if (msg.type === 'complete') {
        const d = msg.data as { success: boolean; auto_security_updates: string | null }
        if (d.success && d.auto_security_updates) setAutoSecState(d.auto_security_updates)
        setAutoSecLines(l => [...l, `\x1b[${d.success ? '32' : '31'}m\n[complete] ${d.success ? '✓ Done' : '✗ Failed'}\x1b[0m\n`])
      }
      setTimeout(() => {
        if (autoSecTermRef.current) autoSecTermRef.current.scrollTop = autoSecTermRef.current.scrollHeight
      }, 0)
    }, () => setAutoSecRunning(false))
    autoSecWsRef.current = ws
  }

  function handleAptProxyToggle(enable: boolean) {
    setAptProxyLines([])
    setAptProxyRunning(true)
    aptProxyWsRef.current?.close()
    const ws = createAptProxyWebSocket(server.id, { enable, mode: aptProxyMode, proxy_url: aptProxyInput.trim() }, (msg) => {
      if (msg.type === 'output') {
        setAptProxyLines(l => applyChunk(l, msg.data as string))
      } else if (msg.type === 'status') {
        setAptProxyLines(l => [...l, `\x1b[36m[${msg.data}]\x1b[0m\n`])
      } else if (msg.type === 'error') {
        setAptProxyLines(l => [...l, `\x1b[31m[error] ${msg.data}\x1b[0m\n`])
      } else if (msg.type === 'complete') {
        const d = msg.data as { success: boolean; apt_proxy: string | null }
        if (d.success) setAptProxyState(d.apt_proxy)
        setAptProxyLines(l => [...l, `\x1b[${d.success ? '32' : '31'}m\n[complete] ${d.success ? '✓ Done' : '✗ Failed'}\x1b[0m\n`])
      }
      setTimeout(() => {
        if (aptProxyTermRef.current) aptProxyTermRef.current.scrollTop = aptProxyTermRef.current.scrollHeight
      }, 0)
    }, () => setAptProxyRunning(false))
    aptProxyWsRef.current = ws
  }

  function handleEepromUpdate() {
    setEepromLines([])
    setEepromRunning(true)
    eepromWsRef.current?.close()
    const ws = createEepromUpdateWebSocket(server.id, (msg) => {
      if (msg.type === 'output') {
        setEepromLines(l => applyChunk(l, msg.data as string))
      } else if (msg.type === 'status') {
        setEepromLines(l => [...l, `\x1b[36m[${msg.data}]\x1b[0m\n`])
      } else if (msg.type === 'error') {
        setEepromLines(l => [...l, `\x1b[31m[error] ${msg.data}\x1b[0m\n`])
      } else if (msg.type === 'complete') {
        const d = msg.data as { success: boolean }
        if (d.success) setEepromState('update_staged')
        setEepromLines(l => [...l, `\x1b[${d.success ? '32' : '31'}m\n[complete] ${d.success ? '✓ Update staged — reboot to apply' : '✗ Failed'}\x1b[0m\n`])
      }
      setTimeout(() => {
        if (eepromTermRef.current) eepromTermRef.current.scrollTop = eepromTermRef.current.scrollHeight
      }, 0)
    }, () => setEepromRunning(false))
    eepromWsRef.current = ws
  }

  return (
    <div className="card p-4 space-y-3">
      <h3 className="text-xs text-text-muted uppercase tracking-wide">Edit Server</h3>
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
        <div>
          <label className="label">Display Name</label>
          <input className="input w-full text-sm" value={editForm.name}
            onChange={e => setEditForm(f => ({ ...f, name: e.target.value }))} />
        </div>
        <div>
          <label className="label">Hostname</label>
          <input className="input w-full text-sm" value={editForm.hostname}
            onChange={e => setEditForm(f => ({ ...f, hostname: e.target.value }))} />
        </div>
        <div>
          <label className="label">SSH User</label>
          <input className="input w-full text-sm" value={editForm.username}
            onChange={e => setEditForm(f => ({ ...f, username: e.target.value }))} />
        </div>
        <div>
          <label className="label">Port</label>
          <input className="input w-full text-sm" type="number" value={editForm.ssh_port}
            onChange={e => setEditForm(f => ({ ...f, ssh_port: e.target.value }))} />
        </div>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <div>
          <label className="label">Groups</label>
          <div className="flex flex-wrap gap-1.5">
            {groupList.map(g => {
              const sel = editForm.group_ids.includes(g.id)
              const c = g.color || '#3b82f6'
              return (
                <button key={g.id} type="button" onClick={() => toggleGroup(g.id)}
                  className="px-2 py-0.5 rounded text-xs border transition-all"
                  style={{
                    background: sel ? c + '33' : 'transparent',
                    color: sel ? c : undefined,
                    borderColor: sel ? c + '88' : c + '44',
                    opacity: sel ? 1 : 0.55,
                  }}>
                  {g.name}
                </button>
              )
            })}
            {groupList.length === 0 && <span className="text-xs text-text-muted">No groups defined</span>}
          </div>
        </div>

        <div>
          <label className="label">Tags</label>
          <div className="flex flex-wrap gap-1.5">
            {tagList.map(t => {
              const sel = editForm.tag_ids.includes(t.id)
              const c = t.color || '#6366f1'
              return (
                <button key={t.id} type="button" onClick={() => toggleTag(t.id)}
                  className="px-2 py-0.5 rounded text-xs border transition-all"
                  style={{
                    background: sel ? c + '33' : 'transparent',
                    color: sel ? c : undefined,
                    borderColor: sel ? c + '88' : c + '44',
                    opacity: sel ? 1 : 0.55,
                  }}>
                  # {t.name}
                </button>
              )
            })}
            {tagList.length === 0 && <span className="text-xs text-text-muted">No tags defined</span>}
          </div>
        </div>
      </div>

      <div>
        <label className="flex items-center gap-2 text-sm text-text-muted cursor-pointer w-fit">
          <input type="checkbox" checked={editForm.is_enabled}
            onChange={e => setEditForm(f => ({ ...f, is_enabled: e.target.checked }))}
            className="w-4 h-4 accent-green" />
          Enabled
        </label>
      </div>

      <div>
        <label className="label">Notes</label>
        <textarea
          className="input w-full text-sm resize-y"
          rows={2}
          placeholder="Optional notes about this server…"
          value={editForm.notes}
          onChange={e => setEditForm(f => ({ ...f, notes: e.target.value }))}
        />
      </div>

      {/* Read-only root opt-in (issue #86) */}
      {(server.root_fs_mode === 'ro' || server.allow_readonly_root) && (
        <label className="flex items-start gap-2 text-sm text-text-muted">
          <input type="checkbox" checked={editForm.allow_readonly_root}
            onChange={e => setEditForm(f => ({ ...f, allow_readonly_root: e.target.checked }))}
            className="w-4 h-4 mt-0.5 accent-amber" />
          <span>
            Allow upgrades on a read-only root
            <span className="block text-xs">
              Only tick this if you remount the root filesystem read-write around upgrades yourself,
              e.g. a pre-upgrade hook running <code className="font-mono">mount -o remount,rw /</code> and a
              post-upgrade hook running <code className="font-mono">mount -o remount,ro /</code>.
            </span>
          </span>
        </label>
      )}

      {/* Auto security updates */}
      {autoSecState !== null && (
        <div className="border border-border rounded p-3 space-y-2">
          <div className="flex items-center justify-between">
            <div>
              <span className="text-xs text-text-muted uppercase tracking-wide">Auto Security Updates</span>
              <div className="flex items-center gap-2 mt-0.5">
                {autoSecState === 'enabled' && <span className="text-xs text-green font-mono"><Shield /> enabled</span>}
                {autoSecState === 'disabled' && <span className="text-xs text-text-muted font-mono">disabled</span>}
                {autoSecState === 'not_installed' && <span className="text-xs text-amber font-mono">unattended-upgrades not installed</span>}
              </div>
            </div>
            <div className="flex gap-2">
              {autoSecState !== 'enabled' && (
                <button onClick={() => handleAutoSecToggle(true)} disabled={autoSecRunning} className="btn-primary text-xs py-0.5">
                  {autoSecRunning ? '…' : 'Enable'}
                </button>
              )}
              {autoSecState === 'enabled' && (
                <button onClick={() => handleAutoSecToggle(false)} disabled={autoSecRunning} className="btn-secondary text-xs py-0.5">
                  {autoSecRunning ? '…' : 'Disable'}
                </button>
              )}
            </div>
          </div>
          {autoSecLines.length > 0 && (
            <div
              ref={autoSecTermRef}
              className="bg-bg border border-border rounded p-2 font-mono text-xs text-text-primary overflow-y-auto"
              style={{ maxHeight: '200px' }}
            >
              {autoSecLines.map((line, i) => (
                <div key={i} dangerouslySetInnerHTML={{ __html: ansiConvert.toHtml(line) }} />
              ))}
              {autoSecRunning && <span className="text-cyan animate-pulse">▋</span>}
            </div>
          )}
        </div>
      )}

      {/* apt Proxy configuration */}
      <div className="border border-border rounded p-3 space-y-2">
        <div className="space-y-2">
          <span className="text-xs text-text-muted uppercase tracking-wide">apt HTTP Proxy</span>
          <div className="flex items-center gap-2">
            {aptProxyState
              ? <span className="text-xs text-cyan font-mono"><Zap /> {aptProxyState === 'auto-apt-proxy' ? 'auto-apt-proxy (DNS)' : aptProxyState}</span>
              : <span className="text-xs text-text-muted font-mono">not configured</span>}
          </div>
          {/* Mode selector */}
          <div className="flex gap-3 text-xs">
            <label className="flex items-center gap-1.5 cursor-pointer">
              <input type="radio" name="apt-proxy-mode" value="manual" checked={aptProxyMode === 'manual'} onChange={() => setAptProxyMode('manual')} disabled={aptProxyRunning} className="accent-cyan" />
              <span className="text-text-primary">Manual URL</span>
            </label>
            <label className="flex items-center gap-1.5 cursor-pointer">
              <input type="radio" name="apt-proxy-mode" value="auto" checked={aptProxyMode === 'auto'} onChange={() => setAptProxyMode('auto')} disabled={aptProxyRunning} className="accent-cyan" />
              <span className="text-text-primary">auto-apt-proxy <span className="text-text-muted">(DNS / mDNS discovery)</span></span>
            </label>
          </div>
          {aptProxyMode === 'manual' && (
            <div className="flex gap-2 items-center flex-wrap">
              <input
                className="input text-xs py-1 w-64 font-mono"
                placeholder="http://192.168.1.10:3142/"
                value={aptProxyInput}
                onChange={e => setAptProxyInput(e.target.value)}
                disabled={aptProxyRunning}
              />
              <button
                onClick={() => handleAptProxyToggle(true)}
                disabled={aptProxyRunning || !aptProxyInput.trim()}
                className="btn-primary text-xs py-0.5"
              >
                {aptProxyRunning ? '…' : aptProxyState && aptProxyState !== 'auto-apt-proxy' ? 'Update' : 'Enable'}
              </button>
            </div>
          )}
          {aptProxyMode === 'auto' && (
            <div className="flex gap-2 items-center">
              <button
                onClick={() => handleAptProxyToggle(true)}
                disabled={aptProxyRunning || aptProxyState === 'auto-apt-proxy'}
                className="btn-primary text-xs py-0.5"
              >
                {aptProxyRunning ? '…' : 'Install auto-apt-proxy'}
              </button>
              <span className="text-xs text-text-muted">Installs package, discovers proxy via DNS SRV record or mDNS</span>
            </div>
          )}
          {aptProxyState && (
            <button
              onClick={() => handleAptProxyToggle(false)}
              disabled={aptProxyRunning}
              className="btn-secondary text-xs py-0.5"
            >
              {aptProxyRunning ? '…' : 'Disable / Remove'}
            </button>
          )}
        </div>
        {aptProxyLines.length > 0 && (
          <div
            ref={aptProxyTermRef}
            className="bg-bg border border-border rounded p-2 font-mono text-xs text-text-primary overflow-y-auto"
            style={{ maxHeight: '200px' }}
          >
            {aptProxyLines.map((line, i) => (
              <div key={i} dangerouslySetInnerHTML={{ __html: ansiConvert.toHtml(line) }} />
            ))}
            {aptProxyRunning && <span className="text-cyan animate-pulse">▋</span>}
          </div>
        )}
      </div>

      {/* EEPROM firmware update (Raspberry Pi 4/400/CM4/5 only) */}
      {eepromState !== null && (
        <div className="border border-border rounded p-3 space-y-2">
          <div className="flex items-center justify-between">
            <div>
              <span className="text-xs text-text-muted uppercase tracking-wide">EEPROM Firmware</span>
              <div className="flex items-center gap-2 mt-0.5">
                {eepromState === 'up_to_date' && <span className="text-xs text-green font-mono"><Check /> up to date</span>}
                {eepromState === 'update_available' && <span className="text-xs text-amber font-mono"><CircleArrowUp /> update available</span>}
                {eepromState === 'update_staged' && <span className="text-xs text-blue font-mono"><CircleArrowUp /> staged — reboot to apply</span>}
                {eepromState === 'frozen' && <span className="text-xs text-text-muted font-mono">frozen</span>}
                {eepromState === 'error' && <span className="text-xs text-red font-mono">error</span>}
                {server.eeprom_current_version && (
                  <span className="text-xs text-text-muted font-mono">
                    current: {new Date(parseInt(server.eeprom_current_version) * 1000).toLocaleDateString()}
                    {server.eeprom_latest_version && server.eeprom_latest_version !== server.eeprom_current_version && (
                      <> → latest: {new Date(parseInt(server.eeprom_latest_version) * 1000).toLocaleDateString()}</>
                    )}
                  </span>
                )}
              </div>
            </div>
            {eepromState === 'update_available' && (
              <button onClick={handleEepromUpdate} disabled={eepromRunning} className="btn-primary text-xs py-0.5">
                {eepromRunning ? '…' : 'Apply Update'}
              </button>
            )}
          </div>
          {eepromState === 'update_staged' && (
            <p className="text-xs text-blue font-mono">Reboot required to complete firmware update.</p>
          )}
          {eepromLines.length > 0 && (
            <div
              ref={eepromTermRef}
              className="bg-bg border border-border rounded p-2 font-mono text-xs text-text-primary overflow-y-auto"
              style={{ maxHeight: '200px' }}
            >
              {eepromLines.map((line, i) => (
                <div key={i} dangerouslySetInnerHTML={{ __html: ansiConvert.toHtml(line) }} />
              ))}
              {eepromRunning && <span className="text-cyan animate-pulse">▋</span>}
            </div>
          )}
        </div>
      )}

      {error && <p className="text-xs text-red font-mono">{error}</p>}
      <div className="flex gap-2">
        <button onClick={handleSave} disabled={saving} className="btn-primary text-sm">
          {saving ? 'Saving…' : 'Save'}
        </button>
        <button onClick={onCancel} className="btn-secondary text-sm">Cancel</button>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// ---------------------------------------------------------------------------
// Reboot heuristic — packages that typically require a restart
// ---------------------------------------------------------------------------
const REBOOT_PATTERNS = [
  /^linux-image/, /^linux-headers/, /^linux-modules/, /^linux-firmware/,
  /^proxmox-kernel/, /^pve-kernel/, /^raspberrypi-kernel/, /^rpi-/,
  /^libc6$/, /^libc-bin$/, /^libc-dev/, /^libc6-dev/,
  /^libssl/, /^openssl$/,
  /^systemd$/, /^systemd-sysv$/, /^udev$/, /^dbus$/,
  /^initramfs-tools/, /^linux-libc-dev/,
  /^libgcc-s/, /^gcc-[0-9]+-base/,
]
function likelyRequiresReboot(name: string): boolean {
  return REBOOT_PATTERNS.some(p => p.test(name))
}

// Packages tab
// ---------------------------------------------------------------------------
function PackagesTab({ serverId, server, onRefresh }: { serverId: number; server: Server; onRefresh: () => void }) {
  const [packages, setPackages] = useState<PackageInfo[]>([])
  const [held, setHeld] = useState<string[]>([])
  const [autoremove, setAutoremove] = useState<string[]>([])
  const [sortCol, setSortCol] = useState<'name' | 'security'>('security')
  const [filterSec, setFilterSec] = useState(false)
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [loadError, setLoadError] = useState<string | null>(null)
  const [upgradeModal, setUpgradeModal] = useState(false)
  // Packages the upgrade modal acts on, captured at click time — kept separate
  // from `selected` so "Upgrade All" isn't affected by the "Security only" filter.
  const [upgradeTarget, setUpgradeTarget] = useState<string[]>([])
  const [allowPhased, setAllowPhased] = useState(false)
  const [selectedRemove, setSelectedRemove] = useState<Set<string>>(new Set())
  const [removeTarget, setRemoveTarget] = useState<string[] | null>(null)
  const [removeModal, setRemoveModal] = useState(false)
  const [showInstallModal, setShowInstallModal] = useState(false)
  const [showDebModal, setShowDebModal] = useState(false)
  // Installing a .deb runs maintainer scripts as root, so it is admin-only server-side.
  const { user: debUser } = useAuthStore()

  const loadPackages = useCallback(async () => {
    try {
      const data = await serversApi.packages(serverId)
      setPackages(data.packages)
      setHeld(data.held)
      setAutoremove(data.autoremove ?? [])
      setSelected(new Set())
      setSelectedRemove(new Set())
      setLoadError(null)
    } catch (e: unknown) {
      // Distinguish a failed fetch from "nothing pending" — an empty list used to
      // render "No pending updates." even when the request had errored out.
      setLoadError(e instanceof Error ? e.message : String(e))
    }
  }, [serverId])

  // Re-fetch whenever the check timestamp changes (e.g. after "Check Now")
  const checkedAt = server.latest_check?.checked_at
  useEffect(() => { loadPackages() }, [loadPackages, checkedAt])

  const upgradable = packages.filter(p => !p.is_new)
  const newPkgs = packages.filter(p => p.is_new)
  const hasNewKernels = newPkgs.some(p => p.is_kernel)
  const keptBackCount = upgradable.filter(p => p.needs_dist_upgrade).length

  const sorted = [...upgradable]
    .filter(p => !filterSec || p.is_security)
    .sort((a, b) => {
      if (sortCol === 'security') return (b.is_security ? 1 : 0) - (a.is_security ? 1 : 0)
      return a.name.localeCompare(b.name)
    })

  function toggleOne(name: string) {
    setSelected(s => {
      const n = new Set(s)
      n.has(name) ? n.delete(name) : n.add(name)
      return n
    })
  }

  function selectAll() { setSelected(new Set(sorted.map(p => p.name))) }
  function selectSecurity() { setSelected(new Set(sorted.filter(p => p.is_security).map(p => p.name))) }
  function clearSelection() { setSelected(new Set()) }

  // Turning "Security only" on hides rows — drop any selection it hides so
  // "Upgrade Selected" can never act on (or count) packages that aren't visible.
  function toggleSecurityFilter(on: boolean) {
    setFilterSec(on)
    if (!on) return
    setSelected(s => {
      if (s.size === 0) return s
      const visible = new Set(upgradable.filter(p => p.is_security).map(p => p.name))
      const next = new Set([...s].filter(n => visible.has(n)))
      return next.size === s.size ? s : next
    })
  }

  // apt-mark hold/unhold. The packages list this tab renders comes from the last
  // check, so reflect the change locally right away and then reconcile with the
  // refetch — otherwise a held package stays listed as upgradable and invites a
  // repeat click.
  async function setHold(pkg: string, hold: boolean) {
    try {
      const r = await serversApi.holdPackage(serverId, pkg, hold)
      if (!r.success) {
        toast.error(`${hold ? 'Hold' : 'Unhold'} failed: ${r.stderr || r.stdout || 'unknown error'}`)
        return
      }
      toast.success(hold ? `Held ${pkg}` : `Unheld ${pkg}`)
      if (hold) {
        setPackages(prev => prev.filter(p => p.name !== pkg))
        setHeld(prev => prev.includes(pkg) ? prev : [...prev, pkg].sort())
      } else {
        setHeld(prev => prev.filter(h => h !== pkg))
      }
      onRefresh()
      await loadPackages()
    } catch (e: unknown) {
      toast.error(e instanceof Error ? e.message : String(e))
    }
  }

  const allChecked = sorted.length > 0 && sorted.every(p => selected.has(p.name))
  const someChecked = sorted.some(p => selected.has(p.name))

  return (
    <div className="space-y-4">
      {/* Install buttons — always visible */}
      <div className="flex justify-end gap-2">
        {debUser?.is_admin && (
          <button
            onClick={() => setShowDebModal(true)}
            className="btn-secondary text-xs"
          >
            + Install .deb
          </button>
        )}
        <button
          onClick={() => setShowInstallModal(true)}
          className="btn-secondary text-xs"
        >
          + Install Package
        </button>
      </div>

      {loadError ? (
        <div className="card border-red/40 bg-red/5 p-3 text-sm text-red font-mono flex items-center justify-between gap-3">
          <span className="truncate" title={loadError}><X /> Failed to load packages: {loadError}</span>
          <button onClick={() => loadPackages()} className="btn-secondary text-xs shrink-0">Retry</button>
        </div>
      ) : packages.length === 0 ? (
        <p className="text-text-muted text-sm py-8 text-center">No pending updates.</p>
      ) : (
        <>
          {/* Dist-upgrade required banner */}
          {(keptBackCount > 0 || newPkgs.length > 0) && (
            <div className="rounded border border-amber/30 bg-amber/5 px-3 py-2 text-xs space-y-1">
              <p className="font-medium text-amber">
                {keptBackCount > 0
                  ? <><TriangleAlert /> {keptBackCount} package{keptBackCount > 1 ? 's' : ''} require dist-upgrade to install</>
                  : <><TriangleAlert /> {newPkgs.length} new package{newPkgs.length > 1 ? 's' : ''} will be installed as dependencies</>}
              </p>
              <p className="text-text-muted">
                {keptBackCount > 0
                  ? <>Packages marked <span className="font-mono text-amber">kept back</span> have new dependencies and cannot be installed with a plain upgrade. Use the <span className="font-mono">Upgrade</span> tab and select the <span className="font-mono">dist-upgrade</span> action.</>
                  : <>These packages are pulled in as new dependencies when upgrading (e.g. a new kernel version). Use the <span className="font-mono">Upgrade</span> tab with the <span className="font-mono">dist-upgrade</span> action to install them. A reboot will be required; old packages can be removed via autoremove afterward.</>
                }
              </p>
            </div>
          )}

          {/* Toolbar */}
          <div className="flex items-center gap-2 flex-wrap">
            <select className="input w-auto text-xs py-1" value={sortCol} onChange={e => setSortCol(e.target.value as any)}>
              <option value="security">Sort: Security first</option>
              <option value="name">Sort: Name</option>
            </select>
            <label className="flex items-center gap-2 text-xs text-text-muted">
              <input type="checkbox" checked={filterSec} onChange={e => toggleSecurityFilter(e.target.checked)} className="w-3 h-3 accent-red" />
              Security only
            </label>
            <div className="flex gap-1 ml-2">
              <button onClick={selectAll} className="btn-secondary text-xs py-0.5">All</button>
              <button onClick={selectSecurity} className="btn-secondary text-xs py-0.5">Security</button>
              <button onClick={clearSelection} className="btn-secondary text-xs py-0.5">Clear</button>
            </div>
            <span className="text-xs text-text-muted ml-auto">{sorted.length} packages</span>
            <button
              onClick={() => { setUpgradeTarget(upgradable.map(p => p.name)); setUpgradeModal(true) }}
              disabled={upgradable.length === 0}
              className="btn-amber text-xs"
            >
              Upgrade All ({upgradable.length})
            </button>
            {someChecked && (
              <button
                onClick={() => { setUpgradeTarget([...selected]); setUpgradeModal(true) }}
                className="btn-amber text-xs"
              >
                Upgrade Selected ({selected.size})
              </button>
            )}
          </div>

          <div className="card overflow-hidden">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-border text-text-muted uppercase text-xs">
                  <th className="px-3 py-2 w-8">
                    <input
                      type="checkbox"
                      checked={allChecked}
                      onChange={e => e.target.checked ? selectAll() : clearSelection()}
                      className="w-3 h-3 accent-green"
                    />
                  </th>
                  <th className="text-left px-3 py-2">Package</th>
                  <th className="text-left px-3 py-2">Current</th>
                  <th className="text-left px-3 py-2">Available</th>
                  <th className="text-left px-3 py-2">Repo</th>
                  <th className="text-left px-3 py-2">Phased</th>
                  <th className="px-3 py-2 w-8"></th>
                </tr>
              </thead>
              <tbody>
                {sorted.map(p => {
                  const reboot = likelyRequiresReboot(p.name)
                  const isPve = server.is_proxmox && /^(pve-|proxmox-|pve-kernel-|pvetest-)/.test(p.name)
                  return (
                  <tr
                    key={p.name}
                    onClick={() => toggleOne(p.name)}
                    className={`border-b border-border/30 cursor-pointer transition-colors
                      ${selected.has(p.name) ? 'bg-green/5 border-green/20' : p.is_security ? 'bg-red/5' : p.needs_dist_upgrade ? 'bg-amber/5' : isPve ? 'bg-orange-500/5' : ''}
                      hover:bg-surface-2/60`}
                  >
                    <td className="px-3 py-1.5" onClick={e => e.stopPropagation()}>
                      <input
                        type="checkbox"
                        checked={selected.has(p.name)}
                        onChange={() => toggleOne(p.name)}
                        className="w-3 h-3 accent-green"
                      />
                    </td>
                    <td className="px-3 py-1.5 font-mono">
                      {p.is_security && <span className="text-red mr-1" title="Security update"><Lock aria-label="Security update" /></span>}
                      {reboot && <span className="text-amber mr-1" title="Likely requires reboot"><RotateCw aria-label="Likely requires reboot" /></span>}
                      {isPve && <span className="text-orange-400 mr-1" title="Proxmox VE package — use pveupgrade"><ServerCog aria-label="Proxmox VE package" /></span>}
                      {p.name}
                    </td>
                    <td className="px-3 py-1.5 font-mono text-text-muted">{p.current_version}</td>
                    <td className="px-3 py-1.5 font-mono text-text-primary">→ {p.available_version}</td>
                    <td className="px-3 py-1.5 font-mono text-text-muted text-xs">{p.repository}</td>
                    <td className="px-3 py-1.5 text-center">
                      {p.is_phased && <span className="badge bg-blue/10 text-blue border border-blue/30 text-xs">phased</span>}
                      {p.needs_dist_upgrade && <span className="badge bg-amber/10 text-amber border border-amber/30 text-xs" title="Requires dist-upgrade — has new dependencies">kept back</span>}
                      {p.cves && p.cves.length > 0 && (() => {
                        const worst = p.cves.reduce((acc, c) => {
                          const order = { critical: 4, high: 3, medium: 2, low: 1, unknown: 0 } as const
                          return order[c.severity] > order[acc] ? c.severity : acc
                        }, 'unknown' as typeof p.cves[number]['severity'])
                        const cls = worst === 'critical' ? 'bg-red/15 text-red border-red/40'
                          : worst === 'high' ? 'bg-orange-500/10 text-orange-400 border-orange-500/40'
                          : worst === 'medium' ? 'bg-amber/10 text-amber border-amber/30'
                          : 'bg-cyan/10 text-cyan border-cyan/30'
                        const totalCves = p.cves.reduce((n, c) => n + c.ids.length, 0)
                        return <span className={`badge border text-xs ${cls}`} title={`${totalCves} CVE${totalCves !== 1 ? 's' : ''} — worst severity: ${worst}`}><Shield /> {totalCves}</span>
                      })()}
                    </td>
                    <td className="px-3 py-1.5 text-right" onClick={e => e.stopPropagation()}>
                      {(p.description || reboot || (p.cves && p.cves.length > 0)) && (
                        <span className="relative group/info inline-block">
                          <span className="text-text-muted/50 hover:text-cyan cursor-default select-none text-xs font-mono"><Info aria-label="Details" /></span>
                          <div className="absolute right-0 bottom-full mb-1 z-50 hidden group-hover/info:block w-80 pointer-events-auto">
                            <div className="bg-surface border border-border rounded shadow-lg p-3 text-xs space-y-1.5">
                              <p className="font-mono font-medium text-text-primary">{p.name}</p>
                              {p.description && <p className="text-text-muted leading-snug">{p.description}</p>}
                              <div className="border-t border-border/50 pt-1.5 space-y-0.5 font-mono">
                                <p className="text-text-muted">{p.current_version} <span className="text-text-muted/50">→</span> <span className="text-green">{p.available_version}</span></p>
                                <p className="text-text-muted/70">{p.repository}</p>
                                {p.is_security && <p className="text-red"><Lock /> Security update</p>}
                                {p.is_phased && <p className="text-text-muted">Phased rollout</p>}
                                {p.needs_dist_upgrade && <p className="text-amber"><TriangleAlert /> Kept back — requires dist-upgrade</p>}
                                {reboot && <p className="text-amber"><RotateCw /> Likely requires reboot</p>}
                              </div>
                              {p.cves && p.cves.length > 0 && (
                                <div className="border-t border-border/50 pt-1.5 space-y-1">
                                  <p className="text-text-muted text-[10px] uppercase tracking-wide">Recent advisories</p>
                                  {p.cves.slice(0, 3).map(c => (
                                    <div key={c.usn} className="font-mono text-[11px]">
                                      <a href={c.url} target="_blank" rel="noopener noreferrer" className={
                                        c.severity === 'critical' ? 'text-red hover:underline'
                                        : c.severity === 'high' ? 'text-orange-400 hover:underline'
                                        : c.severity === 'medium' ? 'text-amber hover:underline'
                                        : 'text-cyan hover:underline'
                                      }>USN-{c.usn}</a>
                                      <span className="text-text-muted/60"> — {c.severity}</span>
                                      {c.ids.length > 0 && (
                                        <span className="text-text-muted/70 ml-1 break-all">({c.ids.slice(0, 3).join(', ')}{c.ids.length > 3 ? '…' : ''})</span>
                                      )}
                                    </div>
                                  ))}
                                </div>
                              )}
                              {/* Hold action (issue #26) */}
                              {!p.is_new && (
                                <div className="border-t border-border/50 pt-1.5">
                                  <button
                                    onClick={async (e) => {
                                      e.stopPropagation()
                                      if (!await confirmDialog({ message: `Hold ${p.name} at version ${p.current_version}? It will be excluded from future upgrades.`, confirmLabel: 'Hold' })) return
                                      await setHold(p.name, true)
                                    }}
                                    className="text-blue/80 hover:text-blue text-[11px] font-mono"
                                    title="Pin this package to its current version (apt-mark hold)"
                                  >
                                    <Pin /> Hold this package
                                  </button>
                                </div>
                              )}
                            </div>
                          </div>
                        </span>
                      )}
                    </td>
                  </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </>
      )}

      {newPkgs.length > 0 && (
        <div>
          <h3 className="text-xs text-text-muted uppercase tracking-wide mb-2">
            New Packages ({newPkgs.length})
            <span className="ml-2 normal-case font-normal text-text-muted/70">— will be installed as dependencies when upgrading</span>
          </h3>
          <div className="card overflow-hidden">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-border text-text-muted uppercase text-xs">
                  <th className="text-left px-3 py-2">Package</th>
                  <th className="px-3 py-2 w-8"></th>
                </tr>
              </thead>
              <tbody>
                {newPkgs.map(p => (
                  <tr key={p.name} className={`border-b border-border/30 ${p.is_kernel ? 'bg-cyan/5' : ''}`}>
                    <td className="px-3 py-1.5 font-mono">
                      {p.is_kernel && <span className="text-cyan mr-1" title="New kernel package"><Cpu aria-label="New kernel package" /></span>}
                      {p.name}
                    </td>
                    <td className="px-3 py-1.5 text-right">
                      {p.description && (
                        <span className="relative group/info inline-block">
                          <span className="text-text-muted/50 hover:text-cyan cursor-default select-none text-xs font-mono"><Info aria-label="Details" /></span>
                          <div className="absolute right-0 bottom-full mb-1 z-50 hidden group-hover/info:block w-72 pointer-events-none">
                            <div className="bg-surface border border-border rounded shadow-lg p-3 text-xs space-y-1.5">
                              <p className="font-mono font-medium text-text-primary">{p.name}</p>
                              <p className="text-text-muted leading-snug">{p.description}</p>
                              <p className="text-cyan text-xs">New install (dependency)</p>
                            </div>
                          </div>
                        </span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {held.length > 0 && (
        <div>
          <h3 className="text-xs text-text-muted uppercase tracking-wide mb-2">Held Packages ({held.length})</h3>
          <p className="text-xs text-text-muted mb-2">These packages are pinned to their current version via <span className="font-mono">apt-mark hold</span> and will not be upgraded automatically.</p>
          <div className="card p-3 flex flex-wrap gap-1.5">
            {held.map(h => (
              <span key={h} className="inline-flex items-center gap-1.5 badge bg-blue/10 text-blue border border-blue/30 text-xs font-mono pl-2 pr-1 py-0.5">
                {h}
                <button
                  onClick={async () => {
                    if (!await confirmDialog({ message: `Unhold ${h}? It will be eligible for upgrades again.`, confirmLabel: 'Unhold' })) return
                    await setHold(h, false)
                  }}
                  className="hover:text-red text-blue/70"
                  title="Unhold (allow upgrades again)"
                  aria-label="Unhold (allow upgrades again)"
                >
                  <X />
                </button>
              </span>
            ))}
          </div>
        </div>
      )}

      {autoremove.length > 0 && (
        <div className="card overflow-hidden">
          <div className="px-3 py-2 border-b border-border flex items-center justify-between flex-wrap gap-2">
            <span className="text-xs font-mono text-amber">
              {autoremove.length} package{autoremove.length !== 1 ? 's' : ''} can be auto-removed
            </span>
            <div className="flex gap-2 flex-wrap">
              <button
                onClick={() => setSelectedRemove(new Set(autoremove))}
                className="btn-secondary text-xs py-0.5"
              >
                Select All
              </button>
              {selectedRemove.size > 0 && (
                <button
                  onClick={() => { setRemoveTarget([...selectedRemove]); setRemoveModal(true) }}
                  className="btn-danger text-xs py-0.5"
                >
                  Remove Selected ({selectedRemove.size})
                </button>
              )}
              <button
                onClick={() => { setRemoveTarget(null); setRemoveModal(true) }}
                className="btn-secondary text-xs py-0.5 text-amber border-amber/40"
              >
                Remove All
              </button>
            </div>
          </div>
          <table className="w-full text-sm">
            <tbody>
              {autoremove.map(pkg => (
                <tr
                  key={pkg}
                  className="border-b border-border/50 hover:bg-surface-2/50 cursor-pointer"
                  onClick={() => setSelectedRemove(s => {
                    const n = new Set(s)
                    n.has(pkg) ? n.delete(pkg) : n.add(pkg)
                    return n
                  })}
                >
                  <td className="px-3 py-1.5 w-8">
                    <input
                      type="checkbox"
                      readOnly
                      checked={selectedRemove.has(pkg)}
                      className="w-4 h-4 accent-green pointer-events-none"
                    />
                  </td>
                  <td className="px-3 py-1.5 font-mono text-xs text-text-muted">{pkg}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {upgradeModal && (
        <SelectiveUpgradeModal
          serverId={serverId}
          packages={upgradeTarget}
          allowPhased={allowPhased}
          onClose={() => { setUpgradeModal(false); setUpgradeTarget([]); loadPackages(); onRefresh() }}
        />
      )}

      {removeModal && (
        <AutoremoveModal
          serverId={serverId}
          packages={removeTarget}
          knownPackages={autoremove}
          onClose={() => { setRemoveModal(false); setRemoveTarget(null); loadPackages(); onRefresh() }}
        />
      )}

      {showInstallModal && (
        <PackageInstallModal
          serverId={serverId}
          serverName={server.name}
          onClose={() => { setShowInstallModal(false); loadPackages(); onRefresh() }}
        />
      )}

      {showDebModal && (
        <DebInstallModal
          serverId={serverId}
          onClose={() => { setShowDebModal(false); loadPackages(); onRefresh() }}
        />
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Selective upgrade modal
// ---------------------------------------------------------------------------
function SelectiveUpgradeModal({ serverId, packages, allowPhased, onClose }: {
  serverId: number
  packages: string[]
  allowPhased: boolean
  onClose: () => void
}) {
  const [lines, setLines] = useState<string[]>([])
  const [done, setDone] = useState(false)
  const [phasedOpt, setPhasedOpt] = useState(allowPhased)
  const [started, setStarted] = useState(false)
  const wsRef = useRef<WebSocket | null>(null)
  const termRef = useRef<HTMLDivElement>(null)
  // Set when *we* tear the socket down (modal closed), so that close isn't
  // reported as a dropped connection.
  const teardownRef = useRef(false)

  useEffect(() => () => { teardownRef.current = true; wsRef.current?.close() }, [])
  useEffect(() => {
    if (termRef.current) termRef.current.scrollTop = termRef.current.scrollHeight
  }, [lines])

  function start() {
    setStarted(true)
    setLines([])
    let sawTerminal = false
    const ws = createSelectiveUpgradeWebSocket(
      serverId,
      { packages, allow_phased: phasedOpt },
      (msg) => {
        if (msg.type === 'output') setLines(l => applyChunk(l, msg.data as string))
        else if (msg.type === 'status') setLines(l => [...l, `\x1b[36m[${msg.data}]\x1b[0m\n`])
        else if (msg.type === 'error') {
          sawTerminal = true
          setLines(l => [...l, `\x1b[31m[error] ${msg.data}\x1b[0m\n`])
        } else if (msg.type === 'skipped') {
          sawTerminal = true
          setLines(l => [...l, `\x1b[33m\n[skipped] ${msg.data}\x1b[0m\n`])
        } else if (msg.type === 'complete') {
          sawTerminal = true
          const d = msg.data as { success: boolean; packages_upgraded: number }
          setLines(l => [...l, `\x1b[${d.success ? '32' : '31'}m\n[complete] ${d.success ? '✓' : '✗'} ${d.packages_upgraded} packages upgraded\x1b[0m\n`])
        }
      },
      (ev) => {
        setDone(true)
        if (!sawTerminal) setLines(l => [...l, `\x1b[31m\n[error] ${abnormalCloseMessage(ev)}\x1b[0m\n`])
        window.dispatchEvent(new CustomEvent('apt:refresh'))
      },
    )
    wsRef.current = ws
  }

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
      <div className="bg-surface border border-border rounded-lg w-full max-w-2xl max-h-[85vh] flex flex-col">
        <div className="p-4 border-b border-border flex items-center justify-between">
          <h2 className="font-mono text-sm text-text-primary">Upgrade Selected Packages</h2>
          <button onClick={onClose} className="text-text-muted hover:text-red" aria-label="Close"><X /></button>
        </div>

        {!started ? (
          <div className="p-4 space-y-4">
            <div className="card p-3 max-h-48 overflow-y-auto">
              {packages.map(p => (
                <div key={p} className="font-mono text-xs text-text-muted py-0.5">{p}</div>
              ))}
            </div>
            <label className="flex items-center gap-2 text-sm text-text-muted">
              <input type="checkbox" checked={phasedOpt} onChange={e => setPhasedOpt(e.target.checked)} className="w-4 h-4 accent-green" />
              Allow phased updates
            </label>
            <div className="flex gap-2">
              <button onClick={start} className="btn-amber">Upgrade {packages.length} package{packages.length !== 1 ? 's' : ''}</button>
              <button onClick={onClose} className="btn-secondary">Cancel</button>
            </div>
          </div>
        ) : (
          <div className="flex-1 flex flex-col p-4 gap-3 min-h-0">
            <div
              ref={termRef}
              className="flex-1 overflow-y-auto bg-bg border border-border rounded p-2 font-mono text-xs text-text-primary"
              style={{ minHeight: '200px' }}
            >
              {lines.map((line, i) => (
                <div key={i} dangerouslySetInnerHTML={{ __html: ansiConvert.toHtml(line) }} />
              ))}
              {!done && <span className="text-cyan animate-pulse">▋</span>}
            </div>
            {done && <button onClick={onClose} className="btn-primary">Done</button>}
          </div>
        )}
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Autoremove modal
// ---------------------------------------------------------------------------
function AutoremoveModal({ serverId, packages, knownPackages = [], onClose }: {
  serverId: number
  packages: string[] | null  // null = remove all autoremovable packages
  // The auto-removable list from the last check — display only, so "Remove all"
  // shows what will go. The run itself still sends null (a plain apt-get autoremove).
  knownPackages?: string[]
  onClose: () => void
}) {
  const [lines, setLines] = useState<string[]>([])
  const [done, setDone] = useState(false)
  const [started, setStarted] = useState(false)
  const wsRef = useRef<WebSocket | null>(null)
  const termRef = useRef<HTMLDivElement>(null)

  useEffect(() => () => { wsRef.current?.close() }, [])
  useEffect(() => {
    if (termRef.current) termRef.current.scrollTop = termRef.current.scrollHeight
  }, [lines])

  function start() {
    setStarted(true)
    setLines([])
    let sawTerminal = false
    const ws = createAutoremoveWebSocket(
      serverId,
      { packages },
      (msg) => {
        if (msg.type === 'output') setLines(l => applyChunk(l, msg.data as string))
        else if (msg.type === 'status') setLines(l => [...l, `\x1b[36m[${msg.data}]\x1b[0m\n`])
        else if (msg.type === 'error') {
          sawTerminal = true
          setLines(l => [...l, `\x1b[31m[error] ${msg.data}\x1b[0m\n`])
        } else if (msg.type === 'skipped') {
          sawTerminal = true
          setLines(l => [...l, `\x1b[33m\n[skipped] ${msg.data}\x1b[0m\n`])
        } else if (msg.type === 'complete') {
          sawTerminal = true
          const d = msg.data as { success: boolean }
          setLines(l => [...l, `\x1b[${d.success ? '32' : '31'}m\n[complete] ${d.success ? '✓ Autoremove successful' : '✗ Autoremove failed'}\x1b[0m\n`])
        }
      },
      (ev) => {
        setDone(true)
        if (!sawTerminal) setLines(l => [...l, `\x1b[31m\n[error] ${abnormalCloseMessage(ev)}\x1b[0m\n`])
        window.dispatchEvent(new CustomEvent('apt:refresh'))
      },
    )
    wsRef.current = ws
  }

  const shownPackages = packages ?? knownPackages
  const label = packages === null
    ? `Remove all auto-removable packages${knownPackages.length ? ` (${knownPackages.length})` : ''}`
    : `Remove ${packages.length} selected package${packages.length !== 1 ? 's' : ''}`

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
      <div className="bg-surface border border-border rounded-lg w-full max-w-2xl max-h-[85vh] flex flex-col">
        <div className="p-4 border-b border-border flex items-center justify-between">
          <h2 className="font-mono text-sm text-text-primary">Autoremove Packages</h2>
          <button onClick={onClose} className="text-text-muted hover:text-red" aria-label="Close"><X /></button>
        </div>

        {!started ? (
          <div className="p-4 space-y-4">
            <p className="text-sm text-text-muted">{label}</p>
            {shownPackages.length > 0 && (
              <div className="card p-3 max-h-48 overflow-y-auto">
                {shownPackages.map(p => (
                  <div key={p} className="font-mono text-xs text-text-muted py-0.5">{p}</div>
                ))}
              </div>
            )}
            {packages === null && knownPackages.length > 0 && (
              <p className="text-xs text-text-muted">
                As of the last check — <span className="font-mono">apt-get autoremove</span> removes whatever is orphaned when it runs.
              </p>
            )}
            <p className="text-xs text-amber">
              <TriangleAlert /> These packages will be permanently removed from the server.
            </p>
            <div className="flex gap-2">
              <button onClick={start} className="btn-danger">{label}</button>
              <button onClick={onClose} className="btn-secondary">Cancel</button>
            </div>
          </div>
        ) : (
          <div className="flex-1 flex flex-col p-4 gap-3 min-h-0">
            <div
              ref={termRef}
              className="flex-1 overflow-y-auto bg-bg border border-border rounded p-2 font-mono text-xs text-text-primary"
              style={{ minHeight: '200px' }}
            >
              {lines.map((line, i) => (
                <div key={i} dangerouslySetInnerHTML={{ __html: ansiConvert.toHtml(line) }} />
              ))}
              {!done && <span className="text-cyan animate-pulse">▋</span>}
            </div>
            {done && <button onClick={onClose} className="btn-primary">Done</button>}
          </div>
        )}
      </div>
    </div>
  )
}


// ---------------------------------------------------------------------------
// Shell panel wrapper (checks feature flag)
// ---------------------------------------------------------------------------
function SshShellPanelWrapper({ serverId }: { serverId: number }) {
  const [terminalEnabled, setTerminalEnabled] = useState<boolean | null>(null)

  useEffect(() => {
    configApi.features().then(f => setTerminalEnabled(f.enable_terminal)).catch(() => setTerminalEnabled(false))
  }, [])

  if (terminalEnabled === null) {
    return <div className="text-text-muted text-sm py-8 text-center font-mono">Loading…</div>
  }

  if (!terminalEnabled) {
    return (
      <div className="card p-6 text-center space-y-2">
        <p className="text-text-muted text-sm">Shell access is disabled.</p>
        <p className="text-text-muted text-xs font-mono">Set <span className="text-cyan">ENABLE_TERMINAL=true</span> in your docker-compose.yml to enable it.</p>
      </div>
    )
  }

  return <SshShellPanel serverId={serverId} />
}

// ---------------------------------------------------------------------------
// Upgrade panel (extracted from old TerminalTab body)
// ---------------------------------------------------------------------------
const CONTAINER_RUNTIME_PKGS = /^(docker-ce|docker-ce-cli|docker-ce-rootless-extras|docker\.io|containerd|containerd\.io|docker-buildx-plugin|docker-compose-plugin|moby-engine|podman|podman-compose|buildah|runc|crun|lxd|lxc|lxc-utils|lxcfs)$/

function UpgradePanel({ serverId, server, onRefresh }: { serverId: number; server: Server; onRefresh: () => void }) {
  // Auto-default to dist-upgrade when this server has new dependency packages
  // (e.g. a new kernel) or kept-back packages — plain `apt-get upgrade` would skip them.
  const serverNeedsDist =
    (server.latest_check?.kept_back_count ?? 0) > 0 ||
    (server.latest_check?.new_packages_count ?? 0) > 0
  const { user } = useAuthStore()
  // Only admins may bypass a maintenance freeze (the backend enforces this too).
  const canOverrideWindow = !!user?.is_admin
  const [action, setAction] = useState(serverNeedsDist ? 'dist-upgrade' : 'upgrade')
  const [allowPhased, setAllowPhased] = useState(false)
  const [rebootIfRequired, setRebootIfRequired] = useState(false)
  const [overrideWindow, setOverrideWindow] = useState(false)
  const [lines, setLines] = useState<string[]>([])
  const [running, setRunning] = useState(false)
  const [done, setDone] = useState(false)
  const [dryRunLines, setDryRunLines] = useState<string[]>([])
  const [dryRunning, setDryRunning] = useState(false)
  const [showDryRun, setShowDryRun] = useState(false)
  const [impact, setImpact] = useState<Awaited<ReturnType<typeof serversApi.impact>> | null>(null)
  const [impactLoading, setImpactLoading] = useState(false)
  const [runtimePkgs, setRuntimePkgs] = useState<string[]>([])
  // False until the container-runtime probe below has settled, so "Run Upgrade"
  // can't be clicked during the window where runtimePkgs is still an empty [].
  const [runtimeProbed, setRuntimeProbed] = useState(!server.is_docker_host)
  const [pveUpgrading, setPveUpgrading] = useState(false)
  const dryWsRef = useRef<WebSocket | null>(null)
  const wsRef = useRef<WebSocket | null>(null)
  const pveWsRef = useRef<WebSocket | null>(null)
  const termRef = useRef<HTMLDivElement>(null)
  const dryTermRef = useRef<HTMLDivElement>(null)
  const { addJob, updateJob } = useJobStore()

  useEffect(() => () => { wsRef.current?.close(); dryWsRef.current?.close(); pveWsRef.current?.close() }, []) // eslint-disable-line react-hooks/exhaustive-deps

  // Detect container-runtime packages in the upgrade list.
  // Re-runs whenever the check timestamp changes — a "Check Now" that pulls
  // docker-ce into the pending list must re-arm the guard, otherwise a stale
  // empty result leaves "Run Upgrade" enabled and the upgrade can restart Docker
  // and kill this container mid-run.
  const checkedAt = server.latest_check?.checked_at
  useEffect(() => {
    if (!server.is_docker_host) { setRuntimeProbed(true); return }
    let cancelled = false
    setRuntimeProbed(false)
    serversApi.packages(serverId).then(data => {
      if (cancelled) return
      const found = (data.packages as PackageInfo[])
        .map(p => p.name)
        .filter(n => CONTAINER_RUNTIME_PKGS.test(n))
      setRuntimePkgs(found)
    }).catch(() => {}).finally(() => {
      if (!cancelled) setRuntimeProbed(true)
    })
    return () => { cancelled = true }
  }, [serverId, server.is_docker_host, checkedAt]) // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (termRef.current) termRef.current.scrollTop = termRef.current.scrollHeight
  }, [lines])
  useEffect(() => {
    if (dryTermRef.current) dryTermRef.current.scrollTop = dryTermRef.current.scrollHeight
  }, [dryRunLines])

  function runDryRun() {
    setDryRunLines([])
    setDryRunning(true)
    setShowDryRun(true)
    dryWsRef.current?.close()
    const ws = createDryRunWebSocket(serverId, { action, allow_phased: allowPhased }, (msg) => {
      if (msg.type === 'output') setDryRunLines(l => applyChunk(l, msg.data as string))
      else if (msg.type === 'status') setDryRunLines(l => [...l, `\x1b[36m[${msg.data}]\x1b[0m\n`])
      else if (msg.type === 'error') setDryRunLines(l => [...l, `\x1b[31m[error] ${msg.data}\x1b[0m\n`])
      else if (msg.type === 'complete') setDryRunLines(l => [...l, `\x1b[32m\n[dry-run complete]\x1b[0m\n`])
    }, () => setDryRunning(false))
    dryWsRef.current = ws
  }

  function runAptUpdate() {
    setLines([])
    setDone(false)
    setRunning(true)
    let sawTerminal = false
    const ws = createAptUpdateWebSocket(serverId, (msg) => {
      if (msg.type === 'output') {
        setLines(l => applyChunk(l, msg.data as string))
      } else if (msg.type === 'status') {
        setLines(l => [...l, `\x1b[36m[status] ${msg.data}\x1b[0m\n`])
      } else if (msg.type === 'error') {
        sawTerminal = true
        setLines(l => [...l, `\x1b[31m[error] ${msg.data}\x1b[0m\n`])
      } else if (msg.type === 'complete') {
        sawTerminal = true
        setLines(l => [...l, `\x1b[32m\n[complete] ✓ apt-get update finished\x1b[0m\n`])
      }
    }, (ev) => {
      setRunning(false)
      setDone(true)
      if (!sawTerminal) setLines(l => [...l, `\x1b[31m\n[error] ${abnormalCloseMessage(ev)}\x1b[0m\n`])
      onRefresh()
    })
    wsRef.current = ws
  }

  function startPveUpgrade() {
    setLines([])
    setDone(false)
    setRunning(true)
    setPveUpgrading(true)
    const jobId = `upgrade-${serverId}`
    addJob({ id: jobId, type: 'upgrade', label: `pveupgrade ${server.name}`, status: 'running', link: `/servers/${serverId}`, startedAt: Date.now() })
    let sawTerminal = false
    const ws = createPveUpgradeWebSocket(serverId, (msg) => {
      if (msg.type === 'output') setLines(l => applyChunk(l, msg.data as string))
      else if (msg.type === 'status') setLines(l => [...l, `\x1b[36m[${msg.data}]\x1b[0m\n`])
      else if (msg.type === 'error') { sawTerminal = true; setLines(l => [...l, `\x1b[31m[error] ${msg.data}\x1b[0m\n`]); updateJob(jobId, { status: 'error', completedAt: Date.now() }) }
      else if (msg.type === 'skipped') {
        sawTerminal = true
        setLines(l => [...l, `\x1b[33m\n[skipped] ${msg.data}\x1b[0m\n`])
        updateJob(jobId, { status: 'complete', completedAt: Date.now() })
      }
      else if (msg.type === 'complete') {
        sawTerminal = true
        const d = msg.data as { success: boolean }
        setLines(l => [...l, `\x1b[${d.success ? '32' : '31'}m\n[complete] ${d.success ? '✓ pveupgrade successful' : '✗ pveupgrade failed'}\x1b[0m\n`])
        updateJob(jobId, { status: d.success ? 'complete' : 'error', completedAt: Date.now() })
      }
    }, (ev) => {
      setRunning(false)
      setPveUpgrading(false)
      setDone(true)
      if (!sawTerminal) {
        setLines(l => [...l, `\x1b[31m\n[error] ${abnormalCloseMessage(ev)}\x1b[0m\n`])
        updateJob(jobId, { status: 'error', completedAt: Date.now() })
      }
      onRefresh()
      window.dispatchEvent(new CustomEvent('apt:refresh'))
    })
    pveWsRef.current = ws
  }

  function startUpgrade() {
    setLines([])
    setDone(false)
    setRunning(true)
    const jobId = `upgrade-${serverId}`
    addJob({ id: jobId, type: 'upgrade', label: `Upgrading ${server.name}`, status: 'running', link: `/servers/${serverId}`, startedAt: Date.now() })

    // `override_window` is admin-only and enforced server-side; typed locally
    // because the shared helper's param type doesn't carry the optional flag.
    const params: Parameters<typeof createUpgradeWebSocket>[1] & { override_window?: boolean } = {
      action, allow_phased: allowPhased, reboot_if_required: rebootIfRequired,
    }
    if (canOverrideWindow && overrideWindow) params.override_window = true

    let sawTerminal = false
    const ws = createUpgradeWebSocket(serverId, params, (msg) => {
      if (msg.type === 'output') {
        setLines(l => applyChunk(l, msg.data as string))
      } else if (msg.type === 'status') {
        setLines(l => [...l, `\x1b[36m[status] ${msg.data}\x1b[0m\n`])
      } else if (msg.type === 'error') {
        sawTerminal = true
        setLines(l => [...l, `\x1b[31m[error] ${msg.data}\x1b[0m\n`])
        updateJob(jobId, { status: 'error', completedAt: Date.now() })
      } else if (msg.type === 'skipped') {
        // Maintenance-window skip — not a failure, so don't mark the job errored.
        sawTerminal = true
        setLines(l => [...l, `\x1b[33m\n[skipped] ${msg.data}\x1b[0m\n`])
        updateJob(jobId, { status: 'complete', completedAt: Date.now() })
      } else if (msg.type === 'complete') {
        sawTerminal = true
        const data = msg.data as { success: boolean; packages_upgraded: number }
        setLines(l => [...l, `\x1b[${data.success ? '32' : '31'}m\n[complete] ${data.success ? '✓ Upgrade successful' : '✗ Upgrade failed'} — ${data.packages_upgraded} packages\x1b[0m\n`])
        updateJob(jobId, { status: data.success ? 'complete' : 'error', completedAt: Date.now() })
      }
    }, (ev) => {
      setRunning(false)
      setDone(true)
      if (!sawTerminal) {
        setLines(l => [...l, `\x1b[31m\n[error] ${abnormalCloseMessage(ev)}\x1b[0m\n`])
        updateJob(jobId, { status: 'error', completedAt: Date.now() })
      }
      onRefresh()
      window.dispatchEvent(new CustomEvent('apt:refresh'))
    })
    wsRef.current = ws
  }

  const hasUpdates = (server.latest_check?.packages_available ?? 0) > 0
  // Mirrors backend/fs_guard.py (issue #86) so the button explains itself instead of failing.
  const rootFsBlocked = server.root_fs_mode === 'overlay' || (server.root_fs_mode === 'ro' && !server.allow_readonly_root)

  return (
    <div className="space-y-3">
      {server.is_docker_host && runtimePkgs.length > 0 && (
        <div className="rounded border border-red/50 bg-red/10 px-4 py-3 text-sm space-y-2">
          <p className="font-semibold text-red"><Container /> Upgrade blocked — Docker host</p>
          <p className="text-text-muted">
            <span className="font-mono text-red">{runtimePkgs.join(', ')}</span>{' '}
            are in the upgrade list. Upgrading these will restart Docker and kill this container mid-upgrade. <strong className="text-text-primary">Run Upgrade is disabled.</strong>
          </p>
          <p className="text-text-muted">
            Use <strong className="text-text-primary">Selective Upgrade</strong> on the Packages tab to upgrade everything else, then handle these packages directly on the host:
          </p>
          <pre className="bg-bg rounded px-3 py-2 text-xs font-mono text-text-primary overflow-x-auto select-all">{`ssh ${server.username}@${server.hostname}${server.ssh_port !== 22 ? ` -p ${server.ssh_port}` : ''}\nsudo apt-get install --only-upgrade ${runtimePkgs.join(' ')}`}</pre>
        </div>
      )}
      {server.is_docker_host && runtimeProbed && runtimePkgs.length === 0 && (server.latest_check?.packages_available ?? 0) > 0 && (
        <div className="rounded border border-purple/30 bg-purple/5 px-4 py-2 text-xs text-text-muted">
          <Container /> This is the Docker host. No container-runtime packages in the current upgrade list.
        </div>
      )}
      {server.is_proxmox && (
        <div className="rounded border border-orange-500/40 bg-orange-500/5 px-4 py-3 text-sm space-y-2">
          <p className="font-semibold text-orange-400"><ServerCog /> Proxmox VE node</p>
          <p className="text-text-muted text-xs">
            Proxmox VE uses <code className="font-mono bg-bg px-1 rounded">pveupgrade</code> which runs{' '}
            <code className="font-mono bg-bg px-1 rounded">apt dist-upgrade</code> with PVE-specific pre/post hooks.
            Using plain <code className="font-mono bg-bg px-1 rounded">apt-get upgrade</code> may skip PVE meta-packages or miss
            post-install steps. Use <strong className="text-orange-300">Run pveupgrade</strong> for safer upgrades.
          </p>
          {!running && (
            <button
              onClick={startPveUpgrade}
              disabled={!hasUpdates || rootFsBlocked}
              title={rootFsBlocked ? 'Blocked: read-only / overlay root filesystem — see banner above' : undefined}
              className="btn text-xs px-3 py-1.5 border border-orange-500/50 text-orange-300 hover:bg-orange-500/10 disabled:opacity-50 disabled:cursor-not-allowed"
            >
              Run pveupgrade
            </button>
          )}
          {pveUpgrading && running && (
            <span className="text-xs text-orange-300 font-mono flex items-center gap-1">
              <span className="w-3 h-3 border-2 border-orange-300 border-t-transparent rounded-full animate-spin" />
              pveupgrade running…
            </span>
          )}
        </div>
      )}
      {!running && server.snapshot_capability && server.snapshot_capability !== 'none' && (
        <div className="rounded border border-cyan/30 bg-cyan/5 px-3 py-2 text-xs text-cyan flex items-start gap-2">
          <Camera className="mt-0.5" />
          <div className="flex-1">
            <p className="font-medium">Snapshot-capable filesystem detected: <span className="font-mono">{server.snapshot_capability}</span></p>
            <p className="text-text-muted mt-0.5">
              {server.snapshot_capability === 'btrfs' && (
                <>Add a pre-upgrade hook in Settings → Schedule → Hooks with command <span className="font-mono text-cyan">btrfs subvolume snapshot / /.snapshots/apt-ui-$(date +%s)</span> to take a snapshot before each upgrade. (Requires <span className="font-mono">/.snapshots</span> as a writable subvolume.)</>
              )}
              {server.snapshot_capability === 'zfs' && (
                <>Add a pre-upgrade hook with command <span className="font-mono text-cyan">zfs snapshot $(zfs list -H -o name / | head -1)@apt-ui-$(date +%s)</span> to snapshot the root dataset before each upgrade.</>
              )}
              {server.snapshot_capability === 'container' && (
                <>This is a container; rollbacks are typically managed by the host (e.g. <span className="font-mono">pct snapshot</span> for Proxmox LXC) — configure a pre-upgrade hook on the host instead.</>
              )}
            </p>
          </div>
        </div>
      )}
      {!running && (
        <div className="card p-4 space-y-3">
          <div className="flex flex-wrap gap-4 items-end">
            <div>
              <label className="label">Mode</label>
              <div className="flex gap-3">
                {['upgrade', 'dist-upgrade'].map(m => (
                  <label key={m} className="flex items-center gap-1.5 text-sm text-text-muted cursor-pointer">
                    <input type="radio" name="mode" value={m} checked={action === m} onChange={() => setAction(m)} className="accent-green" />
                    <span className="font-mono">{m}</span>
                  </label>
                ))}
              </div>
              {action === 'dist-upgrade' && (
                <p className="text-xs text-amber mt-1"><TriangleAlert /> dist-upgrade may remove or install packages.</p>
              )}
              {action === 'upgrade' && serverNeedsDist && (
                <p className="text-xs text-red mt-1"><TriangleAlert /> This server has kernel/kept-back packages — plain upgrade will skip them. Use dist-upgrade.</p>
              )}
            </div>
            <label className="flex items-center gap-2 text-sm text-text-muted">
              <input type="checkbox" checked={allowPhased} onChange={e => setAllowPhased(e.target.checked)} className="w-4 h-4 accent-green" />
              Allow phased updates
            </label>
            <label className="flex items-center gap-2 text-sm text-text-muted" title="Reboot the server when /var/run/reboot-required exists after a successful upgrade">
              <input type="checkbox" checked={rebootIfRequired} onChange={e => setRebootIfRequired(e.target.checked)} className="w-4 h-4 accent-amber" />
              Reboot if required
            </label>
            {canOverrideWindow && (
              <label
                className="flex items-center gap-2 text-sm text-text-muted"
                title="Run now even if this server is outside its maintenance window. Admin-only, and recorded in the audit log."
              >
                <input type="checkbox" checked={overrideWindow} onChange={e => setOverrideWindow(e.target.checked)} className="w-4 h-4 accent-red" />
                Override maintenance window
              </label>
            )}
            <button
              onClick={runAptUpdate}
              className="btn-secondary"
              title="Refresh package lists from remote repositories"
            >
              apt-get update
            </button>
            <button
              onClick={runDryRun}
              disabled={dryRunning || !hasUpdates}
              className="btn-secondary"
              title="Preview what would be upgraded without making any changes"
            >
              {dryRunning ? 'Previewing…' : 'Preview'}
            </button>
            <button
              onClick={async () => {
                setImpactLoading(true)
                try { setImpact(await serversApi.impact(serverId)) }
                catch (e) { toast.error(e instanceof Error ? e.message : String(e)) }
                finally { setImpactLoading(false) }
              }}
              disabled={impactLoading}
              className="btn-secondary"
              title="Which services restart, and whether a reboot is truly required (needrestart)"
            >
              {impactLoading ? 'Checking…' : 'Impact'}
            </button>
            <button
              onClick={startUpgrade}
              disabled={!hasUpdates || rootFsBlocked || (server.is_docker_host && (!runtimeProbed || runtimePkgs.length > 0))}
              className="btn-amber"
              title={
                !hasUpdates ? 'No updates available'
                : rootFsBlocked ? 'Blocked: read-only / overlay root filesystem — see banner above'
                : server.is_docker_host && !runtimeProbed ? 'Checking for container-runtime packages…'
                : server.is_docker_host && runtimePkgs.length > 0 ? 'Blocked: container-runtime packages would be upgraded — see warning above'
                : ''
              }
            >
              Run Upgrade
            </button>
          </div>
          {canOverrideWindow && overrideWindow && (
            <p className="text-xs text-red">
              <TriangleAlert /> Maintenance window will be ignored — this upgrade runs immediately, even during a freeze. The override is recorded in the audit log.
            </p>
          )}
        </div>
      )}

      {/* Impact preview (needrestart) */}
      {impact && (
        <div className="card p-3 space-y-2">
          <div className="flex items-center justify-between">
            <span className="text-xs text-text-muted uppercase tracking-wide">Impact preview</span>
            <button onClick={() => setImpact(null)} className="text-text-muted hover:text-text-primary text-xs"><X /> close</button>
          </div>
          {!impact.available ? (
            <p className="text-xs text-text-muted">{impact.detail || 'needrestart not available'}</p>
          ) : (
            <div className="space-y-1 text-xs font-mono">
              <p className={impact.reboot_required ? 'text-red' : 'text-green'}>
                {impact.reboot_required ? <><RotateCw /> Reboot required (kernel)</> : <><Check /> No reboot required</>}
                {impact.kernel_current && impact.kernel_expected && impact.kernel_current !== impact.kernel_expected && (
                  <span className="text-text-muted"> — running {impact.kernel_current}, expected {impact.kernel_expected}</span>
                )}
              </p>
              {impact.services && impact.services.length > 0 ? (
                <div>
                  <span className="text-text-muted">{impact.services.length} service(s) would restart:</span>
                  <div className="text-text-primary mt-0.5">{impact.services.join(', ')}</div>
                </div>
              ) : (
                <p className="text-text-muted">No services flagged for restart.</p>
              )}
            </div>
          )}
        </div>
      )}

      {/* Dry-run output */}
      {showDryRun && dryRunLines.length > 0 && (
        <div className="card p-3 space-y-2">
          <div className="flex items-center justify-between">
            <span className="text-xs text-text-muted uppercase tracking-wide">Dry-run preview</span>
            <button onClick={() => setShowDryRun(false)} className="text-text-muted hover:text-text-primary text-xs"><X /> close</button>
          </div>
          <div
            ref={dryTermRef}
            className="bg-bg border border-border rounded p-2 font-mono text-xs text-text-primary overflow-y-auto"
            style={{ maxHeight: '300px' }}
          >
            {dryRunLines.map((line, i) => (
              <div key={i} dangerouslySetInnerHTML={{ __html: ansiConvert.toHtml(line) }} />
            ))}
            {dryRunning && <span className="text-cyan animate-pulse">▋</span>}
          </div>
        </div>
      )}

      <div
        ref={termRef}
        className="bg-bg border border-border rounded p-3 font-mono text-xs text-text-primary overflow-y-auto"
        style={{ minHeight: '300px', maxHeight: '60vh' }}
      >
        {lines.length === 0 && !running && (
          <span className="text-text-muted">Terminal output will appear here when an upgrade runs.</span>
        )}
        {lines.map((line, i) => (
          <div key={i} dangerouslySetInnerHTML={{ __html: ansiConvert.toHtml(line) }} />
        ))}
        {running && <span className="text-cyan animate-pulse">▋</span>}
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// SSH Shell panel
// ---------------------------------------------------------------------------
function SshShellPanel({ serverId }: { serverId: number }) {
  const containerRef = useRef<HTMLDivElement>(null)
  const termRef = useRef<any>(null)   // Terminal instance
  const fitRef = useRef<any>(null)    // FitAddon instance
  const wsRef = useRef<WebSocket | null>(null)
  const roRef = useRef<ResizeObserver | null>(null)
  const [status, setStatus] = useState<'idle' | 'connecting' | 'connected' | 'disconnected'>('idle')
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    return () => {
      wsRef.current?.close()
      roRef.current?.disconnect()
      roRef.current = null
      // Null the ref *before* disposing: the socket's onclose fires asynchronously
      // after unmount and used to write() into an already-disposed xterm (throws).
      const term = termRef.current
      termRef.current = null
      fitRef.current = null
      term?.dispose()
    }
  }, [])

  async function connect() {
    if (!containerRef.current) return
    setStatus('connecting')
    setError(null)

    // Dispose any existing session
    wsRef.current?.close()
    roRef.current?.disconnect()
    if (termRef.current) {
      termRef.current.dispose()
      termRef.current = null
    }

    // Dynamically import xterm to avoid SSR issues
    const { Terminal } = await import('@xterm/xterm')
    const { FitAddon } = await import('@xterm/addon-fit')


    const term = new Terminal({
      theme: {
        background: '#0f1117',
        foreground: '#e2e8f0',
        cursor: '#22c55e',
        selectionBackground: '#22c55e44',
      },
      fontFamily: '"JetBrains Mono", "Fira Code", monospace',
      fontSize: 13,
      lineHeight: 1.4,
      cursorBlink: true,
      scrollback: 5000,
    })
    const fit = new FitAddon()
    term.loadAddon(fit)
    term.open(containerRef.current)
    fit.fit()
    termRef.current = term
    fitRef.current = fit

    const ro = new ResizeObserver(() => fitRef.current?.fit())
    ro.observe(containerRef.current)
    roRef.current = ro

    const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/ws/shell/${serverId}`
    const ws = new WebSocket(url)
    wsRef.current = ws

    ws.onopen = () => {
      ws.send(JSON.stringify({ cols: term.cols, rows: term.rows }))
      setStatus('connected')
    }

    ws.onmessage = (e) => {
      try {
        const msg = JSON.parse(e.data)
        if (msg.type === 'output') term.write(msg.data)
        else if (msg.type === 'error') {
          term.write(`\r\n\x1b[31m[error] ${msg.data}\x1b[0m\r\n`)
          setError(msg.data)
        }
      } catch {}
    }

    ws.onclose = (ev) => {
      setStatus('disconnected')
      // This socket is created directly rather than through api/client.ts, so the
      // expired-auth close (1008) has to be handled here like every other stream.
      if (ev.code === 1008 && !window.location.pathname.startsWith('/login')) {
        window.location.href = '/login?expired=1'
        return
      }
      termRef.current?.write('\r\n\x1b[33m[disconnected]\x1b[0m\r\n')
    }

    term.onData((data: string) => {
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'input', data }))
      }
    })

    term.onResize(({ cols, rows }: { cols: number; rows: number }) => {
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'resize', cols, rows }))
      }
    })
  }

  function disconnect() {
    wsRef.current?.close()
    // Stop observing too — connect() installs a fresh observer, so leaving this
    // one attached leaked one ResizeObserver per connect/disconnect cycle.
    roRef.current?.disconnect()
    roRef.current = null
    setStatus('disconnected')
  }

  return (
    <div className="space-y-3">
      <div className="flex items-center gap-3">
        {status === 'connected' ? (
          <button onClick={disconnect} className="btn-secondary text-xs">Disconnect</button>
        ) : (
          <button onClick={connect} disabled={status === 'connecting'} className="btn-secondary text-xs">
            {status === 'connecting' ? 'Connecting…' : status === 'disconnected' ? 'Reconnect' : 'Connect Shell'}
          </button>
        )}
        {status === 'connected' && <span className="text-xs text-green font-mono">● connected</span>}
        {status === 'disconnected' && <span className="text-xs text-text-muted font-mono">● disconnected</span>}
        {error && <span className="text-xs text-red font-mono truncate max-w-xs">{error}</span>}
      </div>
      {status === 'idle' && (
        <div className="bg-bg border border-border rounded flex items-center justify-center text-text-muted text-sm font-mono" style={{ height: '200px' }}>
          Click "Connect Shell" to open an interactive SSH terminal
        </div>
      )}
      <div
        ref={containerRef}
        className="rounded border border-border overflow-hidden"
        style={{ height: '480px', display: status === 'idle' ? 'none' : 'block' }}
      />
    </div>
  )
}

// ---------------------------------------------------------------------------
// History tab
// ---------------------------------------------------------------------------
function HistoryTab({ serverId }: { serverId: number }) {
  const { user } = useAuthStore()
  const [items, setItems] = useState<UpdateHistory[]>([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(1)
  const [expanded, setExpanded] = useState<number | null>(null)

  useEffect(() => {
    serversApi.history(serverId, page).then(data => {
      setItems(data.items)
      setTotal(data.total)
    })
  }, [serverId, page])

  async function rollback(snapshot: string) {
    if (!await confirmDialog({
      message: `Roll ${'this server'} back to snapshot "${snapshot}"?\n\nThis restores the filesystem via timeshift and typically reboots the server. Only do this if the upgrade caused a problem.`,
      confirmLabel: 'Roll back', danger: true,
    })) return
    try {
      const r = await serversApi.rollback(serverId, snapshot)
      r.success ? toast.success('Rollback initiated — the server may reboot.') : toast.error(r.detail || 'Rollback failed')
    } catch (e) { toast.error(e instanceof Error ? e.message : String(e)) }
  }

  if (items.length === 0) return <p className="text-text-muted text-sm py-8 text-center">No upgrade history.</p>

  return (
    <div className="space-y-2">
      {items.map(h => (
        <div key={h.id} className="card overflow-hidden">
          <button
            className="w-full text-left px-3 py-2 flex items-center justify-between gap-2 hover:bg-surface-2/50 transition-colors"
            onClick={() => setExpanded(expanded === h.id ? null : h.id)}
          >
            <div className="flex items-center gap-3 text-sm">
              <span className={h.status === 'success' ? 'text-green' : h.status === 'error' ? 'text-red' : h.status === 'skipped' ? 'text-text-muted' : 'text-cyan'}>
                {h.status === 'success' ? <Check aria-label="success" /> : h.status === 'error' ? <X aria-label="error" /> : h.status === 'skipped' ? <SkipForward aria-label="skipped" /> : <LoaderCircle className="animate-spin" aria-label="running" />}
              </span>
              <span className="font-mono">{h.action}</span>
              <span className="text-text-muted">{formatDateTime(h.started_at)}</span>
            </div>
            <div className="flex items-center gap-3 text-xs text-text-muted">
              {h.packages_upgraded && <span>{h.packages_upgraded.length} pkgs</span>}
              {h.initiated_by && <span className="font-mono">{h.initiated_by}</span>}
              {h.phased_updates && <span className="badge bg-blue/10 text-blue border border-blue/30">phased</span>}
              {h.snapshot_name && <span className="badge bg-cyan/10 text-cyan border border-cyan/30" title={h.snapshot_name}>snapshot</span>}
              {expanded === h.id ? <ChevronUp /> : <ChevronDown />}
            </div>
          </button>
          {expanded === h.id && (h.log_output || h.snapshot_name) && (
            <div className="border-t border-border bg-bg px-3 py-2 space-y-2">
              {h.snapshot_name && (
                <div className="flex items-center gap-2 text-xs font-mono">
                  <span className="text-text-muted">pre-upgrade snapshot:</span>
                  <span className="text-cyan">{h.snapshot_name}</span>
                  {user?.is_admin && (
                    <button onClick={() => rollback(h.snapshot_name!)} className="btn-danger text-xs py-0.5 ml-1">Roll back to this</button>
                  )}
                </div>
              )}
              {h.log_output && (
                <pre className="whitespace-pre-wrap font-mono text-xs text-text-primary overflow-x-auto max-h-64 overflow-y-auto">{h.log_output}</pre>
              )}
            </div>
          )}
        </div>
      ))}

      {total > 20 && (
        <div className="flex gap-2 justify-center text-sm">
          <button disabled={page === 1} onClick={() => setPage(p => p - 1)} className="btn-secondary">Prev</button>
          <span className="text-text-muted self-center">{page} / {Math.ceil(total / 20)}</span>
          <button disabled={page >= Math.ceil(total / 20)} onClick={() => setPage(p => p + 1)} className="btn-secondary">Next</button>
        </div>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Stats tab
// ---------------------------------------------------------------------------
const STATS_PAGE_SIZE = 20      // matches the history endpoint's default per_page
const STATS_MAX_PAGES = 3       // up to 60 runs scanned for 30 successful ones
const STATS_POINTS = 30

// ---------------------------------------------------------------------------
// Commands tab (issue #110) — read-only: what apt-ui runs on this host
// ---------------------------------------------------------------------------

function CopyText({ text }: { text: string }) {
  const [copied, setCopied] = useState(false)
  async function copy() {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text)
      } else {
        const ta = document.createElement('textarea')
        ta.value = text
        ta.style.position = 'fixed'
        ta.style.opacity = '0'
        document.body.appendChild(ta)
        ta.select()
        document.execCommand('copy')
        document.body.removeChild(ta)
      }
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch {
      toast.error('Could not copy to the clipboard')
    }
  }
  return (
    <button type="button" onClick={copy} className="btn-secondary text-xs py-0.5 px-2 shrink-0" title="Copy command">
      {copied ? 'Copied' : 'Copy'}
    </button>
  )
}

function CommandsTab({ serverId }: { serverId: number }) {
  const [data, setData] = useState<ServerCommands | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    setError(null)
    serversApi.commands(serverId)
      .then(d => { if (!cancelled) setData(d) })
      .catch(err => { if (!cancelled) setError((err as Error)?.message || 'Failed to load commands') })
    return () => { cancelled = true }
  }, [serverId])

  if (error) return <div className="card p-4 text-sm text-red font-mono">{error}</div>
  if (!data) return <div className="card p-4 text-sm text-text-muted">Loading…</div>

  return (
    <div className="space-y-4">
      <div className="card p-4 space-y-1 text-xs text-text-muted">
        <p>
          The exact shell commands apt-ui runs on this server, built by the same code that runs them.
          This page is read-only. You can copy a command to try it yourself over SSH
          (<span className="font-mono text-text-primary">{data.connection}</span>).
        </p>
        <p>
          The <span className="font-mono">sudo $(…)</span> part checks whether sudo lets apt-ui set
          <span className="font-mono"> DEBIAN_FRONTEND</span> and leaves it out when it doesn't.
          Conffile policy: <span className="font-mono text-text-primary">{data.conffile_action}</span> (Settings → Schedule).
          Each command runs after <span className="font-mono text-text-primary">{data.locale_prefix}</span>,
          so apt's output is in English whatever the host's language.
          Every command that actually ran is recorded under History → SSH Audit Log, and pre/post-upgrade hooks are under Settings → Hooks.
        </p>
      </div>
      {data.sections.map(sec => (
        <div key={sec.title} className="card p-4 space-y-3">
          <div>
            <h3 className="text-sm font-medium text-text-primary">{sec.title}</h3>
            {sec.description && <p className="text-xs text-text-muted mt-0.5">{sec.description}</p>}
          </div>
          {sec.commands.map(c => (
            <div key={c.label} className="space-y-1">
              <div className="text-xs text-text-muted">{c.label}</div>
              <div className="flex items-start gap-2">
                <pre className="flex-1 min-w-0 bg-surface-2 rounded px-2 py-1.5 text-xs font-mono text-text-primary whitespace-pre-wrap break-all">{c.command}</pre>
                <CopyText text={c.command} />
              </div>
              {c.note && <div className="text-xs text-text-muted">{c.note}</div>}
            </div>
          ))}
        </div>
      ))}
    </div>
  )
}

function StatsTab({ serverId }: { serverId: number }) {
  const [data, setData] = useState<{ date: string; packages: number; security: number }[]>([])
  const [runCount, setRunCount] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    setError(null)
    // Build the trend from upgrade history — genuinely fetch multiple pages, since
    // one page of 20 rows can't fill a 30-point chart (and failed runs are dropped
    // from the series, so a page of failures used to yield an empty chart).
    ;(async () => {
      try {
        const first = await serversApi.history(serverId, 1)
        const rows = [...first.items]
        const pages = Math.min(STATS_MAX_PAGES, Math.ceil(first.total / STATS_PAGE_SIZE))
        for (let p = 2; p <= pages; p++) {
          const next = await serversApi.history(serverId, p)
          rows.push(...next.items)
        }
        if (cancelled) return
        const points = rows
          .filter(h => h.status === 'success')
          .slice(0, STATS_POINTS)
          .reverse()
          .map(h => ({
            date: formatDate(h.started_at),
            packages: h.packages_upgraded?.length ?? 0,
            security: (h.packages_upgraded ?? []).filter(p => p.is_security).length,
          }))
        setData(points)
        setRunCount(first.total)
      } catch (e: unknown) {
        if (!cancelled) setError(e instanceof Error ? e.message : String(e))
      } finally {
        if (!cancelled) setLoading(false)
      }
    })()
    return () => { cancelled = true }
  }, [serverId])

  if (loading) return <p className="text-text-muted text-sm py-8 text-center font-mono">Loading…</p>
  if (error) return <div className="card border-red/40 bg-red/5 p-3 text-sm text-red font-mono"><X /> Failed to load stats: {error}</div>
  if (data.length === 0) {
    // Be honest about *why* there's nothing to plot — a server whose upgrades all
    // failed has plenty of history, just none that belongs on this chart.
    return (
      <p className="text-text-muted text-sm py-8 text-center">
        {runCount > 0
          ? `No successful upgrades to chart — all ${runCount} recorded run${runCount === 1 ? '' : 's'} failed or are still in progress. See the History tab.`
          : 'No stats available yet.'}
      </p>
    )
  }

  return (
    <div className="space-y-4">
      <div className="card p-4">
        <div className="flex items-center justify-between mb-4">
          <h3 className="text-xs text-text-muted uppercase tracking-wide">Packages upgraded per run (recent)</h3>
          <div className="flex items-center gap-3 text-[10px] text-text-muted font-mono">
            <span className="flex items-center gap-1"><span className="w-2 h-2 rounded-full inline-block" style={{ background: '#22c55e' }} />total</span>
            <span className="flex items-center gap-1"><span className="w-2 h-2 rounded-full inline-block" style={{ background: '#ef4444' }} />security</span>
          </div>
        </div>
        <ResponsiveContainer width="100%" height={200}>
          <LineChart data={data}>
            <XAxis dataKey="date" tick={{ fill: '#6b7280', fontSize: 11 }} />
            <YAxis tick={{ fill: '#6b7280', fontSize: 11 }} allowDecimals={false} />
            <Tooltip
              contentStyle={{ background: '#1a1d27', border: '1px solid #2e3347', borderRadius: '4px', fontSize: '12px' }}
              labelStyle={{ color: '#e5e7eb' }}
            />
            <Line type="monotone" dataKey="packages" name="total" stroke="#22c55e" dot={data.length <= 2} strokeWidth={1.5} />
            <Line type="monotone" dataKey="security" name="security" stroke="#ef4444" dot={data.length <= 2} strokeWidth={1.5} />
          </LineChart>
        </ResponsiveContainer>
      </div>
    </div>
  )
}


// ---------------------------------------------------------------------------
// dpkg Log tab
// ---------------------------------------------------------------------------
const ACTION_COLORS: Record<string, string> = {
  install: 'text-green bg-green/10 border-green/30',
  upgrade: 'text-cyan-400 bg-cyan-400/10 border-cyan-400/30',
  remove:  'text-amber bg-amber/10 border-amber/30',
  purge:   'text-red-400 bg-red-400/10 border-red-400/30',
}

function DpkgLogTab({ serverId }: { serverId: number }) {
  const [loaded, setLoaded] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [items, setItems] = useState<DpkgLogEntry[]>([])
  const [total, setTotal] = useState(0)
  const [offset, setOffset] = useState(0)
  const LIMIT = 200

  // Filters
  const [pkgFilter, setPkgFilter] = useState('')
  const [actionFilter, setActionFilter] = useState('')
  const [daysFilter, setDaysFilter] = useState('')

  async function fetchLog(newOffset = 0) {
    setLoading(true)
    setError(null)
    try {
      const params: Parameters<typeof serversApi.dpkgLog>[1] = { limit: LIMIT, offset: newOffset }
      if (pkgFilter.trim()) params.package = pkgFilter.trim()
      if (actionFilter) params.action = actionFilter
      if (daysFilter) params.days = parseInt(daysFilter)
      const result = await serversApi.dpkgLog(serverId, params)
      setItems(result.items)
      setTotal(result.total)
      setOffset(newOffset)
      setLoaded(true)
    } catch (e: unknown) {
      setError(String(e))
    } finally {
      setLoading(false)
    }
  }

  function formatTs(iso: string) {
    // iso is YYYY-MM-DDTHH:MM:SS
    return iso.replace('T', ' ')
  }

  const totalPages = Math.max(1, Math.ceil(total / LIMIT))
  const currentPage = Math.floor(offset / LIMIT) + 1

  return (
    <div className="space-y-3">
      {/* Controls */}
      <div className="flex flex-wrap items-center gap-2">
        <input
          type="text"
          placeholder="Filter by package…"
          value={pkgFilter}
          onChange={e => setPkgFilter(e.target.value)}
          className="input text-xs py-1 w-48"
        />
        <select value={actionFilter} onChange={e => setActionFilter(e.target.value)} className="input text-xs py-1 w-auto">
          <option value="">All actions</option>
          <option value="install">Install</option>
          <option value="upgrade">Upgrade</option>
          <option value="remove">Remove</option>
          <option value="purge">Purge</option>
        </select>
        <select value={daysFilter} onChange={e => setDaysFilter(e.target.value)} className="input text-xs py-1 w-auto">
          <option value="">All time</option>
          <option value="7">Last 7 days</option>
          <option value="30">Last 30 days</option>
          <option value="90">Last 90 days</option>
          <option value="365">Last year</option>
        </select>
        <button
          onClick={() => fetchLog(0)}
          disabled={loading}
          className="btn-primary text-xs py-1"
        >
          {loading ? 'Loading…' : loaded ? 'Reload' : 'Load History'}
        </button>
        {loaded && <span className="text-xs text-text-muted">{total.toLocaleString()} entries</span>}
      </div>

      {error && (
        <div className="text-xs text-red-400 bg-red-400/10 border border-red-400/30 rounded px-3 py-2">{error}</div>
      )}

      {!loaded && !loading && (
        <p className="text-text-muted text-sm py-8 text-center">
          Click <strong>Load History</strong> to fetch dpkg.log from the server.
        </p>
      )}

      {loaded && items.length === 0 && (
        <p className="text-text-muted text-sm py-8 text-center">No entries match the current filters.</p>
      )}

      {loaded && items.length > 0 && (
        <>
          <div className="card overflow-hidden">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-border text-text-muted">
                  <th className="text-left px-3 py-2 font-medium">Date/Time</th>
                  <th className="text-left px-3 py-2 font-medium">Action</th>
                  <th className="text-left px-3 py-2 font-medium">Package</th>
                  <th className="text-left px-3 py-2 font-medium hidden sm:table-cell">Arch</th>
                  <th className="text-left px-3 py-2 font-medium">From</th>
                  <th className="text-left px-3 py-2 font-medium">To</th>
                </tr>
              </thead>
              <tbody>
                {items.map((entry, i) => (
                  <tr key={i} className="border-b border-border/50 hover:bg-white/5">
                    <td className="px-3 py-1.5 font-mono text-text-muted whitespace-nowrap">{formatTs(entry.timestamp)}</td>
                    <td className="px-3 py-1.5">
                      <span className={`inline-block px-1.5 py-0.5 rounded border text-xs font-medium ${ACTION_COLORS[entry.action] ?? ''}`}>
                        {entry.action}
                      </span>
                    </td>
                    <td className="px-3 py-1.5 font-mono text-text-primary">{entry.package}</td>
                    <td className="px-3 py-1.5 text-text-muted hidden sm:table-cell">{entry.arch}</td>
                    <td className="px-3 py-1.5 font-mono text-text-muted">{entry.old_version || '—'}</td>
                    <td className="px-3 py-1.5 font-mono text-text-muted">{entry.new_version || '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {totalPages > 1 && (
            <div className="flex gap-2 items-center justify-center">
              <button disabled={currentPage === 1} onClick={() => fetchLog(offset - LIMIT)} className="btn-secondary text-xs">Prev</button>
              <span className="text-text-muted text-xs">{currentPage} / {totalPages}</span>
              <button disabled={currentPage >= totalPages} onClick={() => fetchLog(offset + LIMIT)} className="btn-secondary text-xs">Next</button>
            </div>
          )}
        </>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Apt Repos Tab
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Apt Repos tab helpers — diff preview + syntax lint (issue #62)
//
// backend/routers/apt_repos.py's `AptRepoFile` (client.ts) doesn't yet declare
// `backup_content` — the backend response includes it, but api/client.ts is owned by
// another agent in this round, so the field is added locally here rather than there.
// ---------------------------------------------------------------------------

interface AptRepoFileWithBackup extends AptRepoFile {
  backup_content?: string | null
}

type DiffOp = { type: 'same' | 'add' | 'del'; text: string }
type DiffRow = DiffOp | { type: 'skip'; count: number }

// Simple O(n*m) LCS-based line diff — no new dependency, and apt sources files are small
// (typically tens of lines), so the naive DP table is more than fast enough.
function computeLineDiff(oldText: string, newText: string): DiffOp[] {
  const a = oldText.split('\n')
  const b = newText.split('\n')
  const n = a.length
  const m = b.length
  const dp: number[][] = Array.from({ length: n + 1 }, () => new Array<number>(m + 1).fill(0))
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1])
    }
  }
  const ops: DiffOp[] = []
  let i = 0, j = 0
  while (i < n && j < m) {
    if (a[i] === b[j]) {
      ops.push({ type: 'same', text: a[i] }); i++; j++
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      ops.push({ type: 'del', text: a[i] }); i++
    } else {
      ops.push({ type: 'add', text: b[j] }); j++
    }
  }
  while (i < n) { ops.push({ type: 'del', text: a[i] }); i++ }
  while (j < m) { ops.push({ type: 'add', text: b[j] }); j++ }
  return ops
}

// Collapse long unchanged runs to a couple of lines of context, like a normal unified diff,
// so a one-line edit in a 100-line sources file doesn't bury the change.
function buildDiffRows(ops: DiffOp[]): DiffRow[] {
  const CONTEXT = 2
  const rows: DiffRow[] = []
  let i = 0
  while (i < ops.length) {
    if (ops[i].type !== 'same') { rows.push(ops[i]); i++; continue }
    let j = i
    while (j < ops.length && ops[j].type === 'same') j++
    const runLen = j - i
    if (runLen <= CONTEXT * 2) {
      for (let k = i; k < j; k++) rows.push(ops[k])
    } else {
      for (let k = i; k < i + CONTEXT; k++) rows.push(ops[k])
      rows.push({ type: 'skip', count: runLen - CONTEXT * 2 })
      for (let k = j - CONTEXT; k < j; k++) rows.push(ops[k])
    }
    i = j
  }
  return rows
}

interface LintResult { errors: string[]; warnings: string[] }

// One-line format: `deb [options] URI distribution [component1] [component2] ...`
function lintOneLineSources(content: string): LintResult {
  const errors: string[] = []
  const warnings: string[] = []
  content.split('\n').forEach((raw, idx) => {
    const line = raw.trim()
    const n = idx + 1
    if (line === '' || line.startsWith('#')) return
    // Pull the bracketed [options] group out first (it may contain spaces, e.g.
    // "[arch=amd64 signed-by=/path]") and strip those internal spaces so the group
    // survives as a single token below instead of getting split into extra fields.
    const masked = line.replace(/\[[^\]]*\]/, m => m.replace(/\s+/g, ''))
    const tokens = masked.split(/\s+/).filter(Boolean)
    const type = tokens[0]
    if (type !== 'deb' && type !== 'deb-src') {
      errors.push(`Line ${n}: does not start with "deb" or "deb-src" — apt will fail to parse this line.`)
      return
    }
    const rest = tokens.slice(1)
    const hasOptions = rest[0]?.startsWith('[')
    const afterOptions = hasOptions ? rest.slice(1) : rest
    if (afterOptions.length < 2) {
      errors.push(`Line ${n}: expected a URI and a distribution after "${type}" — found ${afterOptions.length} field(s).`)
      return
    }
    const uri = afterOptions[0]
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(uri)) {
      warnings.push(`Line ${n}: "${uri}" doesn't look like a URI (expected a scheme like http:// or https://).`)
    }
    const dist = afterOptions[1]
    const isFlat = dist.endsWith('/')
    if (!isFlat && afterOptions.length < 3) {
      warnings.push(`Line ${n}: no component listed after distribution "${dist}" — only valid for a flat repo (distribution ending in "/").`)
    }
  })
  return { errors, warnings }
}

// deb822 (.sources) format: RFC822-style stanzas separated by blank lines, each requiring
// Types/URIs/Suites (and Components unless it's a flat repo, i.e. Suites ends in "/").
function lintDeb822Sources(content: string): LintResult {
  const errors: string[] = []
  const warnings: string[] = []
  const rawLines = content.split('\n')
  const stanzas: { start: number; lines: string[] }[] = []
  let current: { start: number; lines: string[] } | null = null
  rawLines.forEach((line, idx) => {
    if (line.trim() === '') { current = null; return }
    if (!current) { current = { start: idx + 1, lines: [] }; stanzas.push(current) }
    current.lines.push(line)
  })
  if (stanzas.length === 0) {
    warnings.push('No stanzas found — file appears to be empty or all comments.')
    return { errors, warnings }
  }
  const REQUIRED = ['Types', 'URIs', 'Suites']
  stanzas.forEach(st => {
    // Comment-only stanzas are allowed and ignored.
    const contentLines = st.lines.filter(l => !l.trim().startsWith('#'))
    if (contentLines.length === 0) return
    const keys = new Set(
      contentLines.filter(l => /^[A-Za-z-]+:/.test(l)).map(l => l.split(':')[0].trim())
    )
    for (const req of REQUIRED) {
      if (!keys.has(req)) {
        errors.push(`Stanza at line ${st.start}: missing required field "${req}:".`)
      }
    }
    const suitesLine = contentLines.find(l => /^Suites:/.test(l))
    const isFlat = suitesLine?.slice(suitesLine.indexOf(':') + 1).trim().endsWith('/')
    if (!isFlat && !keys.has('Components')) {
      warnings.push(`Stanza at line ${st.start}: no "Components:" field — only valid for a flat repo (Suites ending in "/").`)
    }
  })
  return { errors, warnings }
}

function lintAptSource(content: string, format: 'one-line' | 'deb822'): LintResult {
  return format === 'deb822' ? lintDeb822Sources(content) : lintOneLineSources(content)
}

function AptReposTab({ serverId }: { serverId: number }) {
  const [loaded, setLoaded] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [files, setFiles] = useState<AptRepoFileWithBackup[]>([])
  const [selectedPath, setSelectedPath] = useState<string | null>(null)
  // Tracks unsaved edits per file path — cleared on save
  const [pendingEdits, setPendingEdits] = useState<Record<string, string>>({})
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [saveOk, setSaveOk] = useState(false)
  const [deleting, setDeleting] = useState(false)
  // Diff + lint preview gate (issue #62) — Save no longer writes directly, it opens this
  // review step first. Errors block; warnings need an explicit override.
  const [previewing, setPreviewing] = useState(false)
  const [overrideWarnings, setOverrideWarnings] = useState(false)

  // New file form
  const [showNewForm, setShowNewForm] = useState(false)
  const [newFilename, setNewFilename] = useState('')
  const [newFileError, setNewFileError] = useState<string | null>(null)

  // apt-get update test terminal
  const [testLines, setTestLines] = useState<string[]>([])
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<boolean | null>(null)
  const wsRef = useRef<WebSocket | null>(null)
  const termRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (termRef.current) termRef.current.scrollTop = termRef.current.scrollHeight
  }, [testLines])

  useEffect(() => {
    return () => { wsRef.current?.close() }
  }, [])

  async function loadRepos() {
    setLoading(true)
    setError(null)
    // A reload can only be reached from the same server's tab (this whole page remounts on
    // server switch — see ServerDetailRoute's key={id} in App.tsx), but the previous
    // preview/lint result was computed against the pre-reload content, so drop it.
    setPreviewing(false)
    setOverrideWarnings(false)
    try {
      const result = await serversApi.aptRepos(serverId)
      const withBackup = result.files as AptRepoFileWithBackup[]
      setFiles(withBackup)
      setSelectedPath(prev => {
        // Keep current selection if still present, otherwise pick first
        if (prev && withBackup.some(f => f.path === prev)) return prev
        return withBackup[0]?.path ?? null
      })
      setLoaded(true)
    } catch (e: unknown) {
      setError(String(e))
    } finally {
      setLoading(false)
    }
  }

  const currentFile = files.find(f => f.path === selectedPath) ?? null
  const currentContent = selectedPath != null
    ? (pendingEdits[selectedPath] ?? currentFile?.content ?? '')
    : ''

  function isDirty(path: string): boolean {
    if (pendingEdits[path] === undefined) return false
    const file = files.find(f => f.path === path)
    return pendingEdits[path] !== file?.content
  }

  // Diff preview + syntax lint (issue #62), recomputed whenever the selected file or its
  // pending content changes.
  const diffRows = useMemo(
    () => (currentFile ? buildDiffRows(computeLineDiff(currentFile.content, currentContent)) : []),
    [currentFile, currentContent]
  )
  const lint = useMemo(
    () => (currentFile ? lintAptSource(currentContent, currentFile.format) : { errors: [], warnings: [] }),
    [currentFile, currentContent]
  )

  function openPreview() {
    setSaveError(null)
    setSaveOk(false)
    setOverrideWarnings(false)
    setPreviewing(true)
  }

  function closePreview() {
    setPreviewing(false)
    setOverrideWarnings(false)
  }

  // One-click restore of the previous content (issue #62). Populates the editor from the
  // server-side single-generation backup write_apt_repo() keeps (survives a page reload);
  // still has to go through the same diff-preview + lint gate before it's actually written,
  // same as any other edit.
  function restorePrevious() {
    if (!selectedPath || currentFile?.backup_content == null) return
    setPendingEdits(prev => ({ ...prev, [selectedPath]: currentFile.backup_content as string }))
    setSaveError(null)
    setSaveOk(false)
    setPreviewing(false)
  }

  async function commitSave() {
    if (!selectedPath) return
    if (lint.errors.length > 0) return
    if (lint.warnings.length > 0 && !overrideWarnings) return
    setSaving(true)
    setSaveError(null)
    setSaveOk(false)
    try {
      await serversApi.saveAptRepo(serverId, selectedPath, currentContent)
      setFiles(prev => prev.map(f =>
        // The content we're replacing becomes the new "previous version" — mirrors the
        // backup write_apt_repo() just wrote server-side, so Restore Previous stays correct
        // without waiting for a reload.
        f.path === selectedPath ? { ...f, content: currentContent, backup_content: f.content } : f
      ))
      setPendingEdits(prev => { const next = { ...prev }; delete next[selectedPath!]; return next })
      setSaveOk(true)
      setPreviewing(false)
      setOverrideWarnings(false)
      setTimeout(() => setSaveOk(false), 3000)
    } catch (e: unknown) {
      setSaveError(String(e))
    } finally {
      setSaving(false)
    }
  }

  async function deleteFile() {
    if (!selectedPath || !currentFile?.deletable) return
    if (!await confirmDialog({ message: `Delete ${selectedPath}?\n\nThis cannot be undone.`, confirmLabel: 'Delete', danger: true })) return
    setDeleting(true)
    setSaveError(null)
    try {
      await serversApi.deleteAptRepo(serverId, selectedPath)
      const remaining = files.filter(f => f.path !== selectedPath)
      setFiles(remaining)
      setPendingEdits(prev => { const next = { ...prev }; delete next[selectedPath!]; return next })
      setSelectedPath(remaining[0]?.path ?? null)
    } catch (e: unknown) {
      setSaveError(String(e))
    } finally {
      setDeleting(false)
    }
  }

  function addNewFile() {
    const filename = newFilename.trim()
    if (!filename) return
    if (!/^[a-zA-Z0-9._\-]+\.(list|sources)$/.test(filename)) {
      setNewFileError('Filename must end in .list or .sources and contain only letters, numbers, dots, hyphens, underscores.')
      return
    }
    const path = `/etc/apt/sources.list.d/${filename}`
    if (files.some(f => f.path === path)) {
      setNewFileError('A file with that name already exists.')
      return
    }
    const newFile: AptRepoFile = {
      path,
      content: '',
      format: filename.endsWith('.sources') ? 'deb822' : 'one-line',
      deletable: true,
    }
    setFiles(prev => [...prev, newFile])
    setSelectedPath(path)
    setShowNewForm(false)
    setNewFilename('')
    setNewFileError(null)
    setSaveError(null)
    setSaveOk(false)
    setPreviewing(false)
    setOverrideWarnings(false)
  }

  function runTest() {
    if (testing) return
    setTestLines([])
    setTestResult(null)
    setTesting(true)
    wsRef.current?.close()
    wsRef.current = createAptReposTestWebSocket(serverId, (msg) => {
      if (msg.type === 'output') {
        setTestLines(prev => applyChunk(prev, msg.data as string))
      } else if (msg.type === 'complete') {
        const ok = (msg.data as Record<string, unknown>).success as boolean
        setTestResult(ok)
        setTesting(false)
      } else if (msg.type === 'error') {
        setTestLines(prev => [...prev, `ERROR: ${msg.data as string}`])
        setTestResult(false)
        setTesting(false)
      }
    }, () => {
      // Socket closed: clear the spinner, and if no complete/error arrived
      // (auth drop / dropped connection) surface it as a failure.
      setTesting(false)
      setTestResult(prev => (prev === null ? false : prev))
    })
  }

  return (
    <div className="space-y-4">
      {/* Warning */}
      <div className="flex items-start gap-2 bg-amber-500/10 border border-amber-500/30 rounded px-3 py-2 text-xs text-amber-400">
        <TriangleAlert className="shrink-0 mt-0.5" />
        <span>
          Changes to apt sources take effect the next time{' '}
          <code className="bg-black/30 px-1 rounded">apt-get update</code> runs.
          Invalid sources will break package management on this server.
        </span>
      </div>

      {/* Load button */}
      {!loaded && (
        <div className="flex items-center gap-3">
          <button onClick={loadRepos} disabled={loading} className="btn-primary text-xs py-1">
            {loading ? 'Loading…' : 'Load Repos'}
          </button>
          {!loading && (
            <p className="text-text-muted text-sm">
              Reads <code className="text-xs bg-black/30 px-1 rounded">/etc/apt/sources.list</code> and{' '}
              <code className="text-xs bg-black/30 px-1 rounded">sources.list.d/</code> from the server.
            </p>
          )}
        </div>
      )}

      {error && (
        <div className="text-xs text-red-400 bg-red-400/10 border border-red-400/30 rounded px-3 py-2">{error}</div>
      )}

      {loaded && files.length === 0 && (
        <p className="text-text-muted text-sm py-4 text-center">No apt source files found on this server.</p>
      )}

      {loaded && (
        <>
          {/* File tabs */}
          <div className="flex flex-wrap items-center gap-0 border-b border-border">
            {files.map(f => {
              const name = f.path.split('/').pop() ?? f.path
              const dirty = isDirty(f.path)
              return (
                <button
                  key={f.path}
                  onClick={() => { setSelectedPath(f.path); setSaveError(null); setSaveOk(false); setPreviewing(false); setOverrideWarnings(false) }}
                  title={f.path}
                  className={`px-3 py-1.5 text-xs -mb-px border-b-2 transition-colors font-mono whitespace-nowrap ${
                    selectedPath === f.path
                      ? 'border-green text-text-primary'
                      : 'border-transparent text-text-muted hover:text-text-primary'
                  }`}
                >
                  {name}
                  {dirty && <span className="text-amber-400 ml-1">•</span>}
                </button>
              )
            })}

            {/* New file inline form */}
            {!showNewForm ? (
              <button
                onClick={() => { setShowNewForm(true); setNewFilename(''); setNewFileError(null) }}
                className="px-3 py-1.5 text-xs -mb-px border-b-2 border-transparent text-text-muted hover:text-green transition-colors"
              >
                + New File
              </button>
            ) : (
              <div className="flex items-center gap-1 px-2 py-1 -mb-px">
                <input
                  type="text"
                  autoFocus
                  placeholder="myrepo.list"
                  value={newFilename}
                  onChange={e => { setNewFilename(e.target.value); setNewFileError(null) }}
                  onKeyDown={e => { if (e.key === 'Enter') addNewFile(); if (e.key === 'Escape') setShowNewForm(false) }}
                  className="input text-xs py-0.5 w-40 font-mono"
                />
                <button onClick={addNewFile} className="text-xs text-green hover:text-green/80 px-1" title="Create file" aria-label="Create file"><Check /></button>
                <button onClick={() => setShowNewForm(false)} className="text-xs text-text-muted hover:text-text-primary px-1" title="Cancel" aria-label="Cancel"><X /></button>
              </div>
            )}

            {/* Reload */}
            <button
              onClick={loadRepos}
              disabled={loading}
              className="ml-auto px-2 py-1.5 text-xs -mb-px text-text-muted hover:text-text-primary transition-colors"
              title="Reload all files from server"
            >
              {loading ? <><RefreshCw className="animate-spin" />…</> : <><RefreshCw /> Reload</>}
            </button>
          </div>

          {newFileError && (
            <div className="text-xs text-red-400">{newFileError}</div>
          )}

          {/* Editor */}
          {selectedPath && currentFile && (
            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-xs font-mono text-text-muted">{selectedPath}</span>
                <span className={`text-xs px-1.5 py-0.5 rounded border ${
                  currentFile.format === 'deb822'
                    ? 'border-blue-500/40 text-blue-400 bg-blue-500/10'
                    : 'border-border text-text-muted bg-black/20'
                }`}>
                  {currentFile.format === 'deb822' ? 'DEB822' : 'one-line'}
                </span>
              </div>
              <textarea
                value={currentContent}
                onChange={e => {
                  setSaveError(null)
                  setPendingEdits(prev => ({ ...prev, [selectedPath]: e.target.value }))
                }}
                readOnly={previewing}
                rows={Math.max(8, (currentContent.match(/\n/g)?.length ?? 0) + 3)}
                spellCheck={false}
                className={`w-full bg-black/40 border border-border rounded px-3 py-2 text-xs font-mono text-text-primary focus:outline-none focus:border-green resize-y ${previewing ? 'opacity-60' : ''}`}
              />

              {!previewing && (
                <div className="flex items-center gap-2 flex-wrap">
                  <button
                    onClick={openPreview}
                    disabled={saving || !isDirty(selectedPath)}
                    className="btn-primary text-xs py-1 disabled:opacity-40 disabled:cursor-not-allowed"
                  >
                    Review &amp; Save…
                  </button>
                  {currentFile.backup_content != null && (
                    <button
                      onClick={restorePrevious}
                      disabled={saving}
                      className="btn-secondary text-xs py-1 disabled:opacity-40"
                      title="Load the version saved before your last edit back into the editor"
                    >
                      <RotateCcw /> Restore Previous
                    </button>
                  )}
                  {currentFile.deletable && (
                    <button
                      onClick={deleteFile}
                      disabled={deleting}
                      className="px-3 py-1 text-xs bg-red-500/10 border border-red-500/30 text-red-400 hover:bg-red-500/20 rounded disabled:opacity-40"
                    >
                      {deleting ? 'Deleting…' : 'Delete File'}
                    </button>
                  )}
                  {saveOk && <span className="text-xs text-green"><Check /> Saved</span>}
                  {saveError && <span className="text-xs text-red-400">{saveError}</span>}
                </div>
              )}

              {/* Diff preview + syntax lint — must be reviewed before Save actually writes
                  anything (issue #62). Errors block Save outright; warnings need the
                  explicit override checkbox below. */}
              {previewing && (
                <div className="space-y-3 border border-border rounded p-3 bg-black/20">
                  <span className="text-xs font-mono text-text-muted uppercase tracking-wide">Review changes</span>

                  <div className="bg-black rounded p-2 max-h-72 overflow-y-auto font-mono text-xs leading-relaxed">
                    {diffRows.length === 0 ? (
                      <p className="text-text-muted px-1 py-2">No changes.</p>
                    ) : diffRows.map((row, i) => (
                      row.type === 'skip' ? (
                        <div key={i} className="text-text-muted/60 px-1">
                          ⋯ {row.count} unchanged line{row.count === 1 ? '' : 's'} ⋯
                        </div>
                      ) : (
                        <div
                          key={i}
                          className={`px-1 whitespace-pre-wrap break-all ${
                            row.type === 'add' ? 'bg-green-500/10 text-green' :
                            row.type === 'del' ? 'bg-red-500/10 text-red-400' :
                            'text-text-muted'
                          }`}
                        >
                          {row.type === 'add' ? '+ ' : row.type === 'del' ? '- ' : '  '}{row.text}
                        </div>
                      )
                    ))}
                  </div>

                  {lint.errors.length > 0 && (
                    <div className="bg-red-400/10 border border-red-400/30 rounded px-3 py-2 space-y-1">
                      <p className="text-xs text-red-400 font-medium"><X /> This will likely break apt — fix before saving:</p>
                      {lint.errors.map((e, i) => <p key={i} className="text-xs text-red-400">{e}</p>)}
                    </div>
                  )}

                  {lint.warnings.length > 0 && (
                    <div className="bg-amber-500/10 border border-amber-500/30 rounded px-3 py-2 space-y-2">
                      <p className="text-xs text-amber-400 font-medium"><TriangleAlert /> Possible issues:</p>
                      {lint.warnings.map((w, i) => <p key={i} className="text-xs text-amber-400">{w}</p>)}
                      {lint.errors.length === 0 && (
                        <label className="flex items-center gap-2 text-xs text-text-muted">
                          <input
                            type="checkbox"
                            checked={overrideWarnings}
                            onChange={e => setOverrideWarnings(e.target.checked)}
                            className="w-3.5 h-3.5 accent-amber"
                          />
                          I&apos;ve reviewed these warnings — save anyway
                        </label>
                      )}
                    </div>
                  )}

                  <div className="flex items-center gap-2">
                    <button
                      onClick={commitSave}
                      disabled={saving || lint.errors.length > 0 || (lint.warnings.length > 0 && !overrideWarnings)}
                      className="btn-primary text-xs py-1 disabled:opacity-40 disabled:cursor-not-allowed"
                    >
                      {saving ? 'Saving…' : 'Confirm & Save'}
                    </button>
                    <button onClick={closePreview} disabled={saving} className="btn-secondary text-xs py-1 disabled:opacity-40">
                      Back to Editor
                    </button>
                    {saveError && <span className="text-xs text-red-400">{saveError}</span>}
                  </div>
                </div>
              )}
            </div>
          )}

          {/* Test section */}
          <div className="border-t border-border pt-4 space-y-2">
            <div className="flex items-center gap-3">
              <button
                onClick={runTest}
                disabled={testing}
                className="btn-secondary text-xs py-1"
              >
                {testing ? (
                  <>
                    <span className="inline-block w-2 h-2 rounded-full bg-amber-400 animate-pulse mr-1.5" />
                    Running apt-get update…
                  </>
                ) : 'Test with apt-get update'}
              </button>
              {testResult !== null && !testing && (
                <span className={`text-xs font-medium ${testResult ? 'text-green' : 'text-red-400'}`}>
                  {testResult ? <><Check /> Update succeeded</> : <><X /> Update failed — check sources above</>}
                </span>
              )}
            </div>
            {testLines.length > 0 && (
              <div
                ref={termRef}
                className="bg-black rounded p-3 h-48 overflow-y-auto font-mono text-xs leading-relaxed"
              >
                {/* One <div> per line, like every other terminal in this file —
                    joining them into a single innerHTML blob lost all line breaks. */}
                {testLines.map((line, i) => (
                  <div key={i} dangerouslySetInnerHTML={{ __html: ansiConvert.toHtml(line) }} />
                ))}
              </div>
            )}
          </div>
        </>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Health tab (issue #42) — failed services, recent errors, recent reboots
// ---------------------------------------------------------------------------

function HealthTab({ serverId }: { serverId: number }) {
  const [data, setData] = useState<{
    failed_services: { unit: string; load: string; active: string; sub: string; description: string }[]
    recent_errors: string[]
    reboots: string[]
    collected_at: string
  } | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [restarting, setRestarting] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const r = await serversApi.health(serverId)
      setData(r)
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Failed to fetch health')
    } finally {
      setLoading(false)
    }
  }, [serverId])

  useEffect(() => { load() }, [load])

  async function restart(unit: string) {
    if (!await confirmDialog({ message: `Restart ${unit}?`, confirmLabel: 'Restart' })) return
    setRestarting(unit)
    try {
      const r = await serversApi.restartService(serverId, unit)
      if (!r.success) toast.error(`Restart failed: ${r.stderr || r.stdout || 'unknown error'}`)
      else toast.success(`Restarted ${unit}`)
      await load()
    } catch (e: unknown) {
      toast.error(e instanceof Error ? e.message : String(e))
    } finally {
      setRestarting(null)
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <p className="text-sm text-text-muted">
          On-demand SSH probe — failed services, recent boot errors, reboot history.
        </p>
        <button onClick={load} disabled={loading} className="btn-secondary text-xs">
          {loading ? 'Refreshing…' : 'Refresh'}
        </button>
      </div>

      {error && <div className="card border-red/40 bg-red/5 p-3 text-sm text-red font-mono">{error}</div>}

      {data && (
        <>
          <div className="card p-4">
            <h3 className="text-xs uppercase tracking-wide text-text-muted mb-3">
              Failed services {data.failed_services.length > 0 && <span className="text-red">({data.failed_services.length})</span>}
            </h3>
            {data.failed_services.length === 0 ? (
              <p className="text-sm text-green"><Check /> No failed services</p>
            ) : (
              <table className="w-full text-xs font-mono">
                <thead>
                  <tr className="text-text-muted text-left">
                    <th className="font-normal py-1">Unit</th>
                    <th className="font-normal py-1">State</th>
                    <th className="font-normal py-1">Description</th>
                    <th className="font-normal py-1"></th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border/30">
                  {data.failed_services.map(s => (
                    <tr key={s.unit}>
                      <td className="py-1.5 pr-3 text-text-primary">{s.unit}</td>
                      <td className="py-1.5 pr-3 text-red">{s.active}/{s.sub}</td>
                      <td className="py-1.5 pr-3 text-text-muted truncate max-w-md">{s.description}</td>
                      <td className="py-1.5 text-right">
                        <button
                          onClick={() => restart(s.unit)}
                          disabled={restarting === s.unit}
                          className="text-cyan/80 hover:text-cyan text-xs"
                        >
                          {restarting === s.unit ? '…' : 'Restart'}
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>

          <div className="card p-4">
            <h3 className="text-xs uppercase tracking-wide text-text-muted mb-3">Recent boot errors</h3>
            {data.recent_errors.length === 0 ? (
              <p className="text-sm text-green"><Check /> No high-priority errors since last boot</p>
            ) : (
              <pre className="bg-bg/50 rounded p-3 text-[11px] font-mono text-text-primary overflow-x-auto whitespace-pre-wrap max-h-72 overflow-y-auto">
                {data.recent_errors.join('\n')}
              </pre>
            )}
          </div>

          <div className="card p-4">
            <h3 className="text-xs uppercase tracking-wide text-text-muted mb-3">Reboot history</h3>
            {data.reboots.length === 0 ? (
              <p className="text-sm text-text-muted">No data</p>
            ) : (
              <pre className="bg-bg/50 rounded p-3 text-[11px] font-mono text-text-muted overflow-x-auto whitespace-pre">
                {data.reboots.join('\n')}
              </pre>
            )}
          </div>
        </>
      )}
    </div>
  )
}
