import { useState, useRef, useEffect, useMemo } from 'react'
import type { Server, ScheduleConfig } from '@/types'
import { createRebootAllWebSocket, scheduler as schedulerApi } from '@/api/client'
import { useJobStore } from '@/hooks/useJobStore'
import { useEscapeKey } from '@/hooks/useEscapeKey'
import { confirmDialog } from '@/hooks/useConfirm'
import { Ban, Check, CircleStop, Hourglass, RotateCw, TriangleAlert, X } from 'lucide-react'

interface Props {
  servers: Server[]
  onClose: () => void
}

type RebootPhase = 'pending' | 'rebooting' | 'waiting' | 'back' | 'failed' | 'error' | 'skipped' | 'cancelled'

interface ServerProgress {
  phase: RebootPhase
  message?: string
}

// Phases a server can't move back out of — a late 'status' message must not
// reset a host that already came back / timed out / errored.
const TERMINAL_PHASES: RebootPhase[] = ['back', 'failed', 'error', 'skipped', 'cancelled']

// Group servers by their first ring:* tag (or "ring:default") — mirrors the
// backend grouping used by /api/ws/reboot-all so the confirm step shows the
// same plan that will execute.
function groupByRing(servers: Server[]): Record<string, Server[]> {
  const rings: Record<string, Server[]> = {}
  for (const s of servers) {
    const ringTags = (s.tags ?? [])
      .map(t => t.name)
      .filter(n => n.startsWith('ring:'))
      .sort()
    const ring = ringTags[0] ?? 'ring:default'
    if (!rings[ring]) rings[ring] = []
    rings[ring].push(s)
  }
  return rings
}

export default function RollingRebootModal({ servers, onClose }: Props) {
  const [started, setStarted] = useState(false)
  // Snapshot of targets at start() so the dashboard poll mutating the live `servers`
  // prop can't make rows vanish from the running view mid-reboot.
  const [runServers, setRunServers] = useState<Server[]>([])
  const [progress, setProgress] = useState<Record<number, ServerProgress>>({})
  const [done, setDone] = useState(false)
  const [filterServer, setFilterServer] = useState<number | null>(null)
  const [activeRing, setActiveRing] = useState<string | null>(null)
  const [activeBatch, setActiveBatch] = useState<number[] | null>(null)
  const [waitingSeconds, setWaitingSeconds] = useState(0)
  const [aborted, setAborted] = useState(false)
  const [abortReason, setAbortReason] = useState<string | null>(null)
  const [cancelled, setCancelled] = useState(false)
  const [cancelRequested, setCancelRequested] = useState(false)
  const [logs, setLogs] = useState<string[]>([])
  const [cfg, setCfg] = useState<ScheduleConfig | null>(null)
  const wsRef = useRef<WebSocket | null>(null)
  const { addJob, updateJob } = useJobStore()
  // Completion is tracked per server id, not as a counter: the backend sends BOTH
  // 'error' and 'complete' for a server that failed to come back, and double-counting
  // it defeated the "socket dropped before everyone reported" check below.
  const completedIdsRef = useRef<Set<number>>(new Set())
  const abortedRef = useRef(false)
  // The batch_wait countdown ticker — kept in a ref so a new wait (or unmount)
  // clears the previous one instead of leaving overlapping intervals running.
  const waitTickRef = useRef<ReturnType<typeof setInterval> | null>(null)

  function stopWaitTick() {
    if (waitTickRef.current) {
      clearInterval(waitTickRef.current)
      waitTickRef.current = null
    }
  }

  useEffect(() => {
    schedulerApi.status().then(setCfg).catch(() => {})
    return () => {
      wsRef.current?.close()
      if (waitTickRef.current) clearInterval(waitTickRef.current)
    }
  }, [])

  // Escape closes the modal before start or once done (not mid-rollout).
  useEscapeKey(handleClose, !started || done)

  const rings = useMemo(() => groupByRing(servers), [servers])
  const ringNames = useMemo(() => Object.keys(rings).sort(), [rings])

  const batchSize = cfg?.reboot_batch_size ?? cfg?.upgrade_concurrency ?? 3
  const waitMinutes = cfg?.reboot_batch_wait_minutes ?? 5
  const timeoutMinutes = cfg?.reboot_timeout_minutes ?? 10

  function start() {
    const snapshot = servers
    setStarted(true)
    setRunServers(snapshot)
    completedIdsRef.current = new Set()
    abortedRef.current = false
    stopWaitTick()
    const initial: Record<number, ServerProgress> = {}
    snapshot.forEach(s => { initial[s.id] = { phase: 'pending' } })
    setProgress(initial)

    addJob({
      id: 'reboot-all',
      type: 'upgrade-all',
      label: `Rolling Reboot (${snapshot.length} servers)`,
      status: 'running',
      link: '/',
      startedAt: Date.now(),
    })

    const ws = createRebootAllWebSocket((msg) => {
      const t = msg.type as string
      const sid = msg.server_id as number | undefined

      if (t === 'plan') {
        // initial plan summary — log it
        setLogs(l => [...l, `[plan] rings: ${ringNames.join(' → ')}, batch=${batchSize}, wait=${waitMinutes}m`])
        return
      }
      if (t === 'ring_start') {
        const data = msg.data as { name: string; server_count: number; ring_index: number; ring_total: number }
        setActiveRing(data.name)
        setLogs(l => [...l, `[ring] starting ${data.name} (${data.server_count} servers, ${data.ring_index + 1}/${data.ring_total})`])
        return
      }
      if (t === 'batch_start') {
        const data = msg.data as { ring: string; size: number; server_ids: number[] }
        setActiveBatch(data.server_ids)
        setLogs(l => [...l, `[batch] ${data.ring} — rebooting ${data.size} server(s)`])
        return
      }
      if (t === 'batch_wait') {
        const data = msg.data as { seconds: number }
        setWaitingSeconds(data.seconds)
        setLogs(l => [...l, `[wait] sleeping ${Math.round(data.seconds / 60)}m before next batch`])
        // Tick down the wait counter for the UI
        stopWaitTick()
        const startedAt = Date.now()
        waitTickRef.current = setInterval(() => {
          const remaining = Math.max(0, data.seconds - Math.floor((Date.now() - startedAt) / 1000))
          setWaitingSeconds(remaining)
          if (remaining === 0) stopWaitTick()
        }, 1000)
        return
      }
      if (t === 'abort') {
        const data = msg.data as { ring: string; reason: string }
        abortedRef.current = true
        stopWaitTick()
        setWaitingSeconds(0)
        // A deliberate "Stop after current" reuses this same abort path (backend
        // reason "cancelled") but must never read as a failure: distinct state,
        // distinct log line, and the job bell is marked complete, not error.
        if (data.reason === 'cancelled') {
          setCancelled(true)
          setLogs(l => [...l, `[cancelled] ring ${data.ring}: stopped by admin request`])
          updateJob('reboot-all', { status: 'complete', completedAt: Date.now() })
        } else {
          setAborted(true)
          setAbortReason(data.reason)
          setLogs(l => [...l, `[abort] ring ${data.ring}: ${data.reason}`])
          updateJob('reboot-all', { status: 'error', completedAt: Date.now() })
        }
        return
      }
      if (t === 'complete' && !sid) {
        const data = msg.data as { success: boolean; aborted?: boolean }
        if (!data.aborted) {
          updateJob('reboot-all', { status: data.success ? 'complete' : 'error', completedAt: Date.now() })
        }
        return
      }
      if (!sid) return

      if (t === 'status') {
        const phase = (msg.phase as RebootPhase) ?? 'rebooting'
        // Never downgrade a server that already reported a terminal phase — the
        // backend can emit a trailing status after 'complete'/'error'.
        setProgress(p => (TERMINAL_PHASES.includes(p[sid]?.phase) ? p : { ...p, [sid]: { phase } }))
      } else if (t === 'complete') {
        const data = msg.data as { success: boolean; phase?: RebootPhase }
        const finalPhase: RebootPhase = data.phase ?? (data.success ? 'back' : 'failed')
        // A server that already errored keeps its error phase/message — the backend
        // sends 'error' followed by 'complete' for a host that never came back.
        setProgress(p => (p[sid]?.phase === 'error' ? p : { ...p, [sid]: { phase: finalPhase } }))
        completedIdsRef.current.add(sid)
      } else if (t === 'error') {
        setProgress(p => ({ ...p, [sid]: { phase: 'error', message: msg.data as string } }))
        completedIdsRef.current.add(sid)
      } else if (t === 'skipped') {
        // The backend drops disabled servers, hosts that need no reboot, and — once
        // a "Stop after current" request lands — servers that never got dispatched.
        // Terminal, but NOT a failure — without this the socket-close repair below
        // would redden them and fail the whole job. The 'cancelled' flag on the
        // latter distinguishes it so it renders distinctly from a plain skip.
        const phase: RebootPhase = msg.cancelled ? 'cancelled' : 'skipped'
        setProgress(p => ({ ...p, [sid]: { phase, message: msg.data as string } }))
        completedIdsRef.current.add(sid)
      }
    }, (ev) => {
      setDone(true)
      stopWaitTick()
      setWaitingSeconds(0)
      // If the socket dropped before every server came back (and we didn't already
      // abort), mark the unfinished servers as errored rather than implying success.
      if (!abortedRef.current && completedIdsRef.current.size < snapshot.length) {
        updateJob('reboot-all', { status: 'error', completedAt: Date.now() })
        const note = ev && !ev.wasClean ? 'connection closed before completion' : 'stream ended early'
        setProgress(p => {
          const next: Record<number, ServerProgress> = {}
          for (const [k, v] of Object.entries(p)) {
            next[+k] = (v.phase === 'pending' || v.phase === 'rebooting' || v.phase === 'waiting')
              ? { phase: 'error', message: note }
              : v
          }
          return next
        })
      }
    }, { server_ids: snapshot.map(s => s.id) })

    wsRef.current = ws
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
      message: 'Stop this rolling reboot? The current batch will finish coming back; servers not yet started will be skipped.',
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

  const phaseColor = (phase: RebootPhase): string => {
    switch (phase) {
      case 'back': return '#22c55e'        // green
      case 'skipped': return '#6b7280'     // gray
      case 'cancelled': return '#6b7280'   // gray
      case 'rebooting':
      case 'waiting': return '#06b6d4'     // cyan
      case 'failed':
      case 'error': return '#ef4444'       // red
      case 'pending':
      default: return '#374151'            // gray
    }
  }

  const phaseIcon = (phase: RebootPhase) => {
    const Icon = { pending: Hourglass, rebooting: RotateCw, waiting: Hourglass, back: Check, failed: X, error: X, skipped: Ban, cancelled: CircleStop }[phase]
    return <Icon className={phase === 'rebooting' ? 'animate-spin' : undefined} aria-label={phaseLabel(phase)} />
  }

  const phaseLabel = (phase: RebootPhase): string =>
    ({ pending: 'pending', rebooting: 'rebooting', waiting: 'waiting', back: 'back', failed: 'timed out', error: 'error', skipped: 'skipped', cancelled: 'cancelled' }[phase])

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
      <div className="bg-surface border border-border rounded-lg w-full max-w-3xl max-h-[90vh] flex flex-col">
        <div className="p-4 border-b border-border flex items-center justify-between">
          <h2 className="font-mono text-sm text-text-primary">Rolling Reboot</h2>
          <div className="flex items-center gap-2">
            {started && !done && (
              <button
                onClick={handleStop}
                disabled={cancelRequested}
                className="btn-secondary text-xs text-red disabled:opacity-50 disabled:cursor-not-allowed"
                title="Stop after the current batch comes back"
              >
                {cancelRequested ? 'Stopping…' : 'Stop after current'}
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
              Reboot <span className="text-amber font-mono">{servers.length} server{servers.length !== 1 ? 's' : ''}</span>{' '}
              with <span className="font-mono text-text-primary">reboot_required</span>.
              Servers are processed by ring tag in alphabetical order, in batches of{' '}
              <span className="font-mono text-text-primary">{batchSize}</span>, waiting{' '}
              <span className="font-mono text-text-primary">{waitMinutes} min</span> between batches.
              Each server has up to <span className="font-mono text-text-primary">{timeoutMinutes} min</span> to come back.
            </p>

            <div className="rounded border border-amber/30 bg-amber/5 px-3 py-2 text-xs space-y-1">
              <p className="font-medium text-amber"><TriangleAlert /> This will reboot production servers</p>
              <p className="text-text-muted">
                The rollout aborts before the next batch if any server fails to come back within timeout
                or has a recent error in its update history.
              </p>
            </div>

            <div className="space-y-3">
              {ringNames.map(ring => (
                <div key={ring} className="border border-border rounded">
                  <div className="px-3 py-1.5 border-b border-border bg-surface-2 text-xs font-mono text-text-primary flex items-center justify-between">
                    <span>{ring}</span>
                    <span className="text-text-muted">{rings[ring].length} server{rings[ring].length !== 1 ? 's' : ''}</span>
                  </div>
                  <ul className="divide-y divide-border">
                    {rings[ring].map(s => (
                      <li key={s.id} className="px-3 py-1.5 text-xs font-mono text-text-muted flex items-center justify-between">
                        <span>{s.name}</span>
                        <span className="text-text-muted/70">{s.hostname}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              ))}
            </div>
          </div>
          <div className="p-4 border-t border-border flex gap-2 shrink-0">
            <button onClick={start} className="btn-amber">Start Rolling Reboot</button>
            <button onClick={handleClose} className="btn-secondary">Cancel</button>
          </div>
          </>
        ) : (
          <div className="flex-1 overflow-hidden flex flex-col p-4 gap-3">
            <div className="text-xs font-mono text-text-muted flex flex-wrap items-center gap-x-3 gap-y-1">
              {activeRing && <span>ring: <span className="text-text-primary">{activeRing}</span></span>}
              {activeBatch && <span>batch: <span className="text-text-primary">{activeBatch.length} server(s)</span></span>}
              {waitingSeconds > 0 && (
                <span className="text-cyan">waiting {Math.floor(waitingSeconds / 60)}m {waitingSeconds % 60}s</span>
              )}
              {aborted && <span className="text-red">aborted ({abortReason})</span>}
              {cancelled && <span className="text-text-muted"><CircleStop /> stopped by admin request</span>}
              {done && !aborted && !cancelled && <span className="text-green">complete</span>}
            </div>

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
                const phase: RebootPhase = p?.phase ?? 'pending'
                const active = filterServer === s.id
                const color = phaseColor(phase)
                return (
                  <button
                    key={s.id}
                    onClick={() => setFilterServer(active ? null : s.id)}
                    className={`px-2 py-1 rounded text-xs font-mono border transition-colors flex items-center gap-1.5 ${
                      active ? 'bg-surface text-text-primary' : 'text-text-muted hover:text-text-primary'
                    }`}
                    style={{ borderColor: active ? color : undefined, color: active ? color : undefined }}
                    title={phaseLabel(phase)}
                  >
                    {phaseIcon(phase)}
                    <span className="truncate max-w-[100px]">{s.name}</span>
                  </button>
                )
              })}
            </div>

            <div
              className="flex-1 overflow-y-auto bg-bg border border-border rounded p-2 font-mono text-xs text-text-primary min-h-0"
              style={{ maxHeight: '40vh' }}
            >
              {runServers
                .filter(s => filterServer === null || filterServer === s.id)
                .map(s => {
                  const p = progress[s.id]
                  const phase: RebootPhase = p?.phase ?? 'pending'
                  return (
                    <div key={s.id} className="flex items-center gap-2 py-0.5">
                      <span style={{ color: phaseColor(phase) }} className="w-4 text-center">{phaseIcon(phase)}</span>
                      <span className="text-text-muted w-32 truncate">[{s.name}]</span>
                      <span style={{ color: phaseColor(phase) }}>{phaseLabel(phase)}</span>
                      {p?.message && <span className="text-text-muted">— {p.message}</span>}
                    </div>
                  )
                })}
              {filterServer === null && logs.length > 0 && (
                <div className="mt-2 pt-2 border-t border-border space-y-0.5">
                  {logs.map((line, i) => (
                    <div key={i} className="text-text-muted">{line}</div>
                  ))}
                </div>
              )}
            </div>

            {done && (
              <button onClick={handleClose} className="btn-primary">Done</button>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
