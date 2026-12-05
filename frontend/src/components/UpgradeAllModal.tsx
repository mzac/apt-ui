import { useState, useRef, useEffect } from 'react'
import type { Server } from '@/types'
import { createUpgradeWebSocket } from '@/api/client'
import { useJobStore } from '@/hooks/useJobStore'
import { useEscapeKey } from '@/hooks/useEscapeKey'
import { confirmDialog } from '@/hooks/useConfirm'
import Convert from 'ansi-to-html'
import { Check, CircleStop, Download, Hourglass, LoaderCircle, Minus, SkipForward, TriangleAlert, X } from 'lucide-react'

const ansiConvert = new Convert({ escapeXML: true })

interface Props {
  servers: Server[]
  onClose: () => void
  onMinimize?: () => void
}

interface ServerProgress {
  status: 'pending' | 'running' | 'done' | 'error' | 'skipped' | 'cancelled'
  lines: string[]
  packagesUpgraded?: number
}

// The backend keeps streaming for a server *after* its 'complete' message —
// post-upgrade hook output, the auto-reboot status, and the "Server is rebooting"
// line (backend/upgrade_manager.py). A late 'output'/'status' must therefore never
// downgrade a server that already reported a terminal result back to "running",
// or every ✓ chip flips to ⚙️ and stays that way in the final Done view.
const TERMINAL: ServerProgress['status'][] = ['done', 'error', 'skipped', 'cancelled']
const liveStatus = (prev?: ServerProgress): ServerProgress['status'] =>
  prev && TERMINAL.includes(prev.status) ? prev.status : 'running'

export default function UpgradeAllModal({ servers, onClose, onMinimize }: Props) {
  // Auto-default to dist-upgrade when any server has new dependency packages
  // (e.g. new kernel) or kept-back packages — plain `apt-get upgrade` would skip them.
  const needsDistUpgrade = servers.some(s =>
    (s.latest_check?.kept_back_count ?? 0) > 0 ||
    (s.latest_check?.new_packages_count ?? 0) > 0
  )
  const serversNeedingDist = servers.filter(s =>
    (s.latest_check?.kept_back_count ?? 0) > 0 ||
    (s.latest_check?.new_packages_count ?? 0) > 0
  )
  const [action, setAction] = useState(needsDistUpgrade ? 'dist-upgrade' : 'upgrade')
  const [allowPhased, setAllowPhased] = useState(false)
  const [rebootIfRequired, setRebootIfRequired] = useState(false)
  const [started, setStarted] = useState(false)
  // Snapshot of the target servers taken at start(); the running view renders from this
  // so the 30s dashboard poll mutating the live `servers` prop can't make rows vanish.
  const [runServers, setRunServers] = useState<Server[]>([])
  const [progress, setProgress] = useState<Record<number, ServerProgress>>({})
  const [done, setDone] = useState(false)
  const [filterServer, setFilterServer] = useState<number | null>(null)
  const [cancelRequested, setCancelRequested] = useState(false)
  const [runCancelled, setRunCancelled] = useState(false)
  const wsRef = useRef<WebSocket | null>(null)
  const termRef = useRef<HTMLDivElement>(null)
  const { addJob, updateJob } = useJobStore()
  const pendingRef = useRef(0)

  const totalPackages = servers.reduce((sum, s) => sum + (s.latest_check?.packages_available ?? 0), 0)

  useEffect(() => {
    return () => { wsRef.current?.close() }
  }, [])

  // Keep the terminal pinned to the newest line as output streams in.
  useEffect(() => {
    if (termRef.current) {
      termRef.current.scrollTop = termRef.current.scrollHeight
    }
  }, [progress])

  // Escape closes the modal before start or once the run is done (not mid-run).
  useEscapeKey(handleClose, !started || done)

  function start() {
    const snapshot = servers
    setStarted(true)
    setRunServers(snapshot)
    pendingRef.current = snapshot.length
    const initial: Record<number, ServerProgress> = {}
    snapshot.forEach(s => { initial[s.id] = { status: 'pending', lines: [] } })
    setProgress(initial)

    addJob({
      id: 'upgrade-all',
      type: 'upgrade-all',
      label: `Upgrade All (${snapshot.length} servers)`,
      status: 'running',
      link: '/',
      action: 'restore-upgrade-all',
      startedAt: Date.now(),
    })

    // Send the explicit target ids so the backend upgrades exactly the filtered set,
    // not every enabled server. Without this, "Upgrade All (3)" upgraded the whole fleet.
    const ws = createUpgradeWebSocket('all', { action, allow_phased: allowPhased, reboot_if_required: rebootIfRequired, server_ids: snapshot.map(s => s.id) }, (msg) => {
      const sid = msg.server_id as number

      // Fleet-level terminal message — sent once, right before the socket closes,
      // only when a stop request was actually honoured. Distinguishes a deliberate
      // cancel from a normal finish so the Done view doesn't read as a plain success.
      if (msg.type === 'complete' && !sid) {
        const data = msg.data as { cancelled?: boolean }
        if (data?.cancelled) setRunCancelled(true)
        return
      }
      if (!sid) return

      if (msg.type === 'output') {
        setProgress(p => ({
          ...p,
          [sid]: { ...p[sid], status: liveStatus(p[sid]), lines: [...(p[sid]?.lines || []), msg.data as string] },
        }))
      } else if (msg.type === 'status') {
        setProgress(p => ({ ...p, [sid]: { ...p[sid], status: liveStatus(p[sid]) } }))
      } else if (msg.type === 'complete') {
        const data = msg.data as { success: boolean; packages_upgraded: number }
        setProgress(p => ({
          ...p,
          [sid]: { ...p[sid], status: data.success ? 'done' : 'error', packagesUpgraded: data.packages_upgraded },
        }))
        pendingRef.current -= 1
        if (pendingRef.current <= 0) {
          updateJob('upgrade-all', { status: 'complete', completedAt: Date.now(), action: undefined })
        }
      } else if (msg.type === 'skipped') {
        // Maintenance-window skip, or a not-yet-started server dropped by a "Stop
        // after current" request — either way terminal, but NOT a failure. The
        // 'cancelled' flag distinguishes the latter so it renders distinctly.
        const status: ServerProgress['status'] = msg.cancelled ? 'cancelled' : 'skipped'
        setProgress(p => ({
          ...p,
          [sid]: { ...p[sid], status, lines: [...(p[sid]?.lines || []), msg.data as string] },
        }))
        pendingRef.current -= 1
        if (pendingRef.current <= 0) {
          updateJob('upgrade-all', { status: 'complete', completedAt: Date.now(), action: undefined })
        }
      } else if (msg.type === 'error') {
        setProgress(p => ({
          ...p,
          [sid]: { ...p[sid], status: 'error', lines: [...(p[sid]?.lines || []), msg.data as string] },
        }))
        pendingRef.current -= 1
        if (pendingRef.current <= 0) {
          updateJob('upgrade-all', { status: 'error', completedAt: Date.now(), action: undefined })
        }
      }
    }, (ev) => {
      setDone(true)
      // If the socket closed before every server reported back, the run did NOT fully
      // succeed — mark the stragglers as errored instead of showing a clean "Done".
      if (pendingRef.current > 0) {
        pendingRef.current = 0
        updateJob('upgrade-all', { status: 'error', completedAt: Date.now(), action: undefined })
        const note = ev && !ev.wasClean
          ? '✗ Connection closed before this server finished.'
          : '✗ Stream ended without a completion message.'
        setProgress(p => {
          const next: Record<number, ServerProgress> = {}
          for (const [k, v] of Object.entries(p)) {
            next[+k] = (v.status === 'pending' || v.status === 'running')
              ? { ...v, status: 'error', lines: [...v.lines, note] }
              : v
          }
          return next
        })
      }
    })

    wsRef.current = ws
  }

  // The fleet terminal is the only record of a bulk run — per-server history keeps
  // its own logs, but this combined view is lost the moment the modal closes.
  function downloadLog() {
    const lines: string[] = []
    for (const s of runServers) {
      const p = progress[s.id]
      lines.push(`===== ${s.name} (${s.hostname}) — ${p?.status ?? 'pending'} =====`)
      for (const l of p?.lines || []) lines.push(l.replace(/\u001b\[[0-9;]*m/g, ''))
      lines.push('')
    }
    const stamp = new Date().toISOString().replace(/[:.]/g, '-')
    const url = URL.createObjectURL(new Blob([lines.join('\n')], { type: 'text/plain' }))
    const a = document.createElement('a')
    a.href = url
    a.download = `apt-ui-upgrade-all-${stamp}.log`
    a.click()
    URL.revokeObjectURL(url)
  }

  function handleClose() {
    window.dispatchEvent(new CustomEvent('apt:refresh'))
    onClose()
  }

  // "Stop after current" — asks for confirmation, then sends a cancel frame over
  // the already-open socket. cancelRequested guards against double-submit; the
  // button itself is also hidden once the run finishes.
  async function handleStop() {
    if (cancelRequested) return
    const ok = await confirmDialog({
      message: 'Stop this upgrade run? Servers already upgrading will finish; servers not yet started will be skipped.',
      confirmLabel: 'Stop',
      danger: true,
    })
    if (!ok) return
    setCancelRequested(true)
    try {
      wsRef.current?.send(JSON.stringify({ action: 'cancel' }))
    } catch {
      // socket already closed — nothing to do, the run has already ended
    }
  }

  // Icon per server state; aria-label keeps the state readable without the glyph.
  const statusIcon = (s: ServerProgress['status']) => {
    const Icon = { pending: Hourglass, running: LoaderCircle, done: Check, error: X, skipped: SkipForward, cancelled: CircleStop }[s]
    return <Icon className={s === 'running' ? 'animate-spin' : undefined} aria-label={s} />
  }

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
      <div className="bg-surface border border-border rounded-lg w-full max-w-3xl max-h-[90vh] flex flex-col">
        <div className="p-4 border-b border-border flex items-center justify-between">
          <h2 className="font-mono text-sm text-text-primary">Upgrade All Servers</h2>
          <div className="flex items-center gap-2">
            {started && !done && (
              <button
                onClick={handleStop}
                disabled={cancelRequested}
                className="btn-secondary text-xs text-red disabled:opacity-50 disabled:cursor-not-allowed"
                title="Stop after the currently upgrading server(s) finish"
              >
                {cancelRequested ? 'Stopping…' : 'Stop after current'}
              </button>
            )}
            {started && !done && onMinimize && (
              <button
                onClick={onMinimize}
                className="text-text-muted hover:text-text-primary text-lg leading-none"
                title="Minimize"
                aria-label="Minimize"
              >
                <Minus />
              </button>
            )}
            {(!started || done) && (
              <button onClick={handleClose} className="text-text-muted hover:text-red" aria-label="Close"><X /></button>
            )}
          </div>
        </div>

        {!started ? (
          <>
          {/* Body scrolls; the action buttons stay pinned below it so a long
              server list can never push them off-screen (issue #93). */}
          <div className="p-4 space-y-4 flex-1 min-h-0 overflow-y-auto">
            <p className="text-sm text-text-muted">
              This will upgrade <span className="text-amber font-mono">{servers.length} servers</span> ({totalPackages} total packages).
            </p>

            {needsDistUpgrade && (
              <div className="rounded border border-amber/30 bg-amber/5 px-3 py-2 text-xs space-y-1">
                <p className="font-medium text-amber">
                  <TriangleAlert /> {serversNeedingDist.length} server{serversNeedingDist.length > 1 ? 's' : ''} require dist-upgrade
                </p>
                <p className="text-text-muted">
                  These servers have packages that would be skipped by plain <span className="font-mono">apt-get upgrade</span> —
                  typically new kernel versions pulled in as dependencies, or packages held back due to new deps.
                  The mode below has been pre-selected to <span className="font-mono text-amber">dist-upgrade</span> so they install correctly.
                </p>
                <details className="text-text-muted/70">
                  <summary className="cursor-pointer hover:text-text-muted">Affected servers</summary>
                  <ul className="mt-1 space-y-0.5 font-mono">
                    {serversNeedingDist.map(s => {
                      const kb = s.latest_check?.kept_back_count ?? 0
                      const np = s.latest_check?.new_packages_count ?? 0
                      return (
                        <li key={s.id}>
                          {s.name}{' '}
                          {kb > 0 && <span className="text-amber">{kb} kept back</span>}
                          {kb > 0 && np > 0 && <span>, </span>}
                          {np > 0 && <span className="text-cyan">{np} new</span>}
                        </li>
                      )
                    })}
                  </ul>
                </details>
              </div>
            )}

            <div className="space-y-2">
              <label className="label">Upgrade mode</label>
              <div className="flex gap-3">
                {['upgrade', 'dist-upgrade'].map(m => (
                  <label key={m} className="flex items-center gap-2 text-sm text-text-muted cursor-pointer">
                    <input type="radio" name="action" value={m} checked={action === m} onChange={() => setAction(m)} className="accent-green" />
                    <span className="font-mono">{m}</span>
                  </label>
                ))}
              </div>
              {action === 'dist-upgrade' && (
                <p className="text-xs text-amber"><TriangleAlert /> dist-upgrade may remove or install packages to resolve dependencies.</p>
              )}
              {action === 'upgrade' && needsDistUpgrade && (
                <p className="text-xs text-red"><TriangleAlert /> Switching to plain upgrade will skip kernel/kept-back packages on the listed servers.</p>
              )}
            </div>

            <div className="flex items-center gap-2">
              <input type="checkbox" id="phased-all" checked={allowPhased} onChange={e => setAllowPhased(e.target.checked)} className="w-4 h-4 accent-green" />
              <label htmlFor="phased-all" className="text-sm text-text-muted">Allow phased updates</label>
            </div>

            <div className="flex items-center gap-2">
              <input type="checkbox" id="reboot-all" checked={rebootIfRequired} onChange={e => setRebootIfRequired(e.target.checked)} className="w-4 h-4 accent-amber" />
              <label htmlFor="reboot-all" className="text-sm text-text-muted" title="Auto-reboot any server with /var/run/reboot-required after a successful upgrade">
                Reboot servers if required after upgrade
              </label>
            </div>

            <div className="space-y-1">
              {servers.map(s => (
                <div key={s.id} className="flex items-center justify-between text-xs font-mono text-text-muted">
                  <span>{s.name} ({s.hostname})</span>
                  <span className="text-amber">{s.latest_check?.packages_available} pkgs</span>
                </div>
              ))}
            </div>
          </div>
          <div className="p-4 border-t border-border flex gap-2 shrink-0">
            <button onClick={start} className="btn-amber">Start Upgrade</button>
            <button onClick={handleClose} className="btn-secondary">Cancel</button>
          </div>
          </>
        ) : (
          <div className="flex-1 overflow-hidden flex flex-col p-4 gap-3">
            {/* Server status chips — click to filter terminal output */}
            <div className="flex flex-wrap gap-2">
              <button
                onClick={() => setFilterServer(null)}
                className={`px-2 py-1 rounded text-xs font-mono border transition-colors ${
                  filterServer === null
                    ? 'bg-surface border-text-muted text-text-primary'
                    : 'border-border text-text-muted hover:border-text-muted'
                }`}
              >
                All
              </button>
              {runServers.map(s => {
                const p = progress[s.id]
                const active = filterServer === s.id
                const borderColor =
                  p?.status === 'done' ? '#22c55e' :
                  p?.status === 'error' ? '#ef4444' :
                  p?.status === 'running' ? '#06b6d4' :
                  p?.status === 'cancelled' ? '#6b7280' : '#374151'
                return (
                  <button
                    key={s.id}
                    onClick={() => setFilterServer(active ? null : s.id)}
                    className={`px-2 py-1 rounded text-xs font-mono border transition-colors flex items-center gap-1.5 ${
                      active ? 'bg-surface text-text-primary' : 'text-text-muted hover:text-text-primary'
                    }`}
                    style={{ borderColor: active ? borderColor : undefined }}
                  >
                    {statusIcon(p?.status || 'pending')}
                    <span className="truncate max-w-[100px]">{s.name}</span>
                    {p?.packagesUpgraded != null && <span className="text-text-muted">{p.packagesUpgraded}↑</span>}
                  </button>
                )
              })}
            </div>

            {/* Terminal output — filtered by selected server or all */}
            <div
              ref={termRef}
              className="flex-1 overflow-y-auto bg-bg border border-border rounded p-2 font-mono text-xs text-text-primary min-h-0"
              style={{ maxHeight: '40vh' }}
            >
              {runServers.flatMap(s => {
                if (filterServer !== null && filterServer !== s.id) return []
                return (progress[s.id]?.lines || []).map((line, i) => (
                  <div key={`${s.id}-${i}`}>
                    {filterServer === null && <span className="text-text-muted">[{s.name}] </span>}
                    <span dangerouslySetInnerHTML={{ __html: ansiConvert.toHtml(line) }} />
                  </div>
                ))
              })}
            </div>

            {done && (
              <div className="space-y-2">
                {runCancelled && (
                  <p className="text-xs text-text-muted"><CircleStop /> Run stopped — servers not yet started were skipped.</p>
                )}
                <div className="flex items-center gap-2">
                  <button onClick={handleClose} className="btn-primary">Done</button>
                  <button onClick={downloadLog} className="btn-secondary text-sm" title="Save the combined fleet output as a .log file">
                    <Download /> Download log
                  </button>
                </div>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
