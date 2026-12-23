import { useCallback, useEffect, useRef, useState } from "react"
import { Loader2 } from "lucide-react"
import { api, type UpdatePhase } from "@/lib/api"
import { ApiResponseError, UnauthorizedError } from "@/lib/api/core"
import type { UpdateStatus, UpdateSubmission } from "@/lib/api/updates"
import { useLatestRequest } from "@/lib/useLatestRequest"
import { reportAppVersion } from "@/lib/useAppVersion"
import { useResource } from "@/lib/useResource"
import { errorMessage } from "@/lib/utils"

const phaseLabels: Record<UpdatePhase, string> = {
  queued: "Queued",
  pulling: "Downloading image",
  backing_up: "Backing up database",
  switching: "Restarting tailBale",
  rolling_back: "Rolling back",
  succeeded: "Update succeeded",
  rolled_back: "Update rolled back",
  failed: "Update failed",
}

const sessionExpiredMessage = "Your session expired. Sign in to see the current update status."
const mapStatusError = (error: unknown) =>
  error instanceof UnauthorizedError ? sessionExpiredMessage : errorMessage(error)

const pendingKey = "tailbale.pendingUpdate"

function readPendingSubmission(): UpdateSubmission | null {
  try {
    const saved = sessionStorage.getItem(pendingKey)
    return saved ? JSON.parse(saved) as UpdateSubmission : null
  } catch {
    return null
  }
}

export function UpdatesTab() {
  const [queueing, setQueueing] = useState(false)
  const [pendingSubmission, setPendingSubmission] = useState(readPendingSubmission)
  const savePending = useCallback((submission: UpdateSubmission | null) => {
    setPendingSubmission(submission)
    try {
      if (submission) sessionStorage.setItem(pendingKey, JSON.stringify(submission))
      else sessionStorage.removeItem(pendingKey)
    } catch {
      // Retry still works within this view when storage is disabled.
    }
  }, [])
  const [submissionError, setSubmissionError] = useState<{ message: string; priorJobId: string | null } | null>(null)
  const queueRequest = useLatestRequest()
  const queueInFlight = useRef(false)
  const reportedVersion = useRef<string | null>(null)
  const statusFetcher = useCallback(() => api.updates.status(), [])
  const onStatus = useCallback((next: UpdateStatus) => {
    if (reportedVersion.current !== next.current_version) {
      reportedVersion.current = next.current_version
      reportAppVersion(next.current_version)
    }
    // A changed job means this submission was accepted or lost the race.
    // The server rejects stale retries if another job has taken its place.
    const jobId = next.job?.id ?? null
    if (pendingSubmission && jobId !== pendingSubmission.prior_job_id) savePending(null)
    setSubmissionError(previous => previous?.priorJobId === jobId ? previous : null)
  }, [pendingSubmission, savePending])
  const { data: status, loading, error, refresh, setData } = useResource(statusFetcher, {
    mapError: mapStatusError, onData: onStatus,
  })
  const phase = status?.job?.phase
  const active = !!phase && phase !== "succeeded" && phase !== "rolled_back" && phase !== "failed"
  const sessionExpired = error === sessionExpiredMessage
  const pollMs = sessionExpired ? undefined : active || error || pendingSubmission ? 2000 : 15000

  // Keep the last known job visible while the main container is unavailable.
  // Pausing during POST lets its authoritative response invalidate older GETs.
  useEffect(() => {
    if (!pollMs || queueing) return
    let stopped = false
    let timer: number
    const poll = async () => {
      await refresh({ background: true })
      if (!stopped) timer = window.setTimeout(poll, pollMs)
    }
    timer = window.setTimeout(poll, pollMs)
    return () => {
      stopped = true
      clearTimeout(timer)
    }
  }, [pollMs, queueing, refresh])

  const releaseFetcher = useCallback(() => api.updates.release(), [])
  const onRelease = useCallback((result: Awaited<ReturnType<typeof api.updates.release>>) => {
    if (result.current_version !== status?.current_version) void refresh({ background: true })
  }, [status?.current_version, refresh])
  const {
    data: checked,
    loading: checking,
    error: checkError,
    refresh: checkRelease,
  } = useResource(releaseFetcher, { immediate: false, onData: onRelease })
  const currentCheck = !checkError && checked?.current_version === status?.current_version ? checked : null
  const release = currentCheck?.release
  const canUpdate = !!status?.enabled && status.helper_online && !status.job?.recovery_required &&
    !active && !queueing && !error

  const install = async (retry = false) => {
    if (!status || !canUpdate || queueInFlight.current) return
    let submission = pendingSubmission
    if (retry) {
      if (!submission || (status.job?.id ?? null) !== submission.prior_job_id) return
    } else {
      if (submission || !release) return
      if (!window.confirm(`Update tailBale to ${release.version}? tailBale will restart and this page will temporarily lose connection. Existing edge services keep running. A database backup is taken first; automatic rollback is attempted only when compatible. Continue?`)) return
      const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join("")
      submission = { id, version: release.version, prior_job_id: status.job?.id ?? null }
    }
    queueInFlight.current = true
    const token = queueRequest.next()
    setQueueing(true)
    setSubmissionError(null)
    savePending(submission)
    setData(status)
    try {
      const job = await api.updates.queue(submission)
      if (!queueRequest.isCurrent(token)) return
      savePending(null)
      setData({ ...status, job })
    } catch (e) {
      if (!queueRequest.isCurrent(token)) return
      setSubmissionError({
        message: errorMessage(e, "Could not confirm the update request."),
        priorJobId: submission.prior_job_id,
      })
      if (e instanceof ApiResponseError && e.status === 410) {
        savePending(null)
        void checkRelease()
      } else if (e instanceof ApiResponseError && [409, 415, 422].includes(e.status)) {
        if (!retry) savePending(null)
        if (e.status === 409) await refresh({ background: true })
      }
    } finally {
      queueInFlight.current = false
      if (queueRequest.isCurrent(token)) setQueueing(false)
    }
  }

  return (
    <div className="space-y-4">
      <div>
        <h2 className="text-base font-semibold text-zinc-900">tailBale updates</h2>
        <p className="mt-1 text-sm text-zinc-500">Current version: <span className="font-medium text-zinc-800">{status?.current_version ?? "Unknown"}</span></p>
      </div>

      {loading && !status && <p role="status" className="text-sm text-zinc-500">Loading update status...</p>}

      {status && !status.enabled && (
        <div className="rounded-md border border-zinc-200 p-4 text-sm text-zinc-600">
          <p>In-app updates are not enabled. They are opt-in for Linux Docker Compose installations.</p>
          <p className="mt-2">On the Docker host, configure <code>docker-compose.update.yml</code> and the <code>tailbale-update.timer</code> host helper. Enabling updates grants the helper permission to replace the tailBale container.</p>
          <a className="mt-2 inline-block font-medium text-blue-700 underline" href="https://github.com/yichenchong/tailbale/blob/main/DEPLOY.md#in-app-updates-linux-compose" target="_blank" rel="noreferrer">Host setup instructions</a>
        </div>
      )}

      {status?.enabled && !status.helper_online && (
        <p className="rounded-md bg-amber-50 px-4 py-3 text-sm text-amber-900">The host update helper is offline. Check tailbale-update.timer on the Docker host before starting an update.</p>
      )}

      <div className="rounded-md border border-zinc-200 p-4">
        <button
          type="button"
          onClick={() => { if (!checking) void checkRelease() }}
          disabled={!status || active || queueing || !!error}
          aria-disabled={checking}
          aria-busy={checking}
          className="inline-flex items-center gap-2 rounded-md border border-zinc-300 px-3 py-2 text-sm font-medium text-zinc-700 hover:bg-zinc-50 disabled:opacity-50 aria-disabled:opacity-50"
        >
          {checking && <Loader2 className="h-4 w-4 animate-spin" />}
          {checking ? "Checking..." : "Check for updates"}
        </button>
        <p role="status" className={!checking && currentCheck ? "mt-3 text-sm text-zinc-600" : "sr-only"}>
          {!checking && currentCheck && (release ? `Version ${release.version} is available.` : "No installable update was found.")}
        </p>
        {!checking && release && (
          <div className="mt-3 space-y-3 text-sm">
            <p><a className="text-blue-700 underline" href={release.url} target="_blank" rel="noreferrer">Release notes</a></p>
            <p className="text-zinc-500">Updating restarts tailBale. This page reconnects automatically; existing edge services keep running.</p>
            <button
              type="button"
              onClick={() => { void install() }}
              disabled={!canUpdate || !!pendingSubmission}
              aria-busy={queueing}
              className="rounded-md bg-zinc-900 px-4 py-2 font-medium text-white hover:bg-zinc-800 disabled:opacity-50"
            >
              {queueing ? "Queueing update..." : `Update to ${release.version}`}
            </button>
          </div>
        )}
        {checkError && <p role="alert" className="mt-3 text-sm text-red-800">{checkError}</p>}
      </div>

      {status?.job && (
        <div role="status" aria-live="polite" className="rounded-md border border-zinc-200 p-4 text-sm">
          <h3 className="font-semibold text-zinc-800">{phaseLabels[status.job.phase]} — {status.job.version}</h3>
          <p className="mt-1 whitespace-pre-wrap text-zinc-600">{status.job.message}</p>
          {active && <p className="mt-2 text-zinc-500">Progress is saved on the host. You can return to this tab after the restart.</p>}
        </div>
      )}

      {sessionExpired && (
        <p role="alert" className="rounded-md bg-amber-50 px-4 py-3 text-sm text-amber-900">
          {sessionExpiredMessage} <a className="font-medium underline" href="/login">Sign in</a>{" "}
          <button type="button" className="font-medium underline" onClick={() => { void refresh({ background: true }) }}>Retry status</button>
        </p>
      )}
      {error && !sessionExpired && (
        <div role="alert" className="rounded-md bg-amber-50 px-4 py-3 text-sm text-amber-900">
          <p>Cannot reach update status: {error}</p>
          <p className="mt-1">Retrying automatically. During an update, tailBale may be restarting; the last known result is shown above.</p>
          <button type="button" className="mt-2 font-medium underline" onClick={() => { void refresh({ background: true }) }}>Retry now</button>
        </div>
      )}
      {submissionError && <p role="alert" className="text-sm text-red-800">{submissionError.message}</p>}
      {pendingSubmission && !queueing && (
        <div className="text-sm text-zinc-600">
          <p>Waiting to confirm the request for version {pendingSubmission.version}. Retrying uses the same request.</p>
          <button type="button" disabled={!canUpdate} className="mt-1 font-medium underline disabled:opacity-50" onClick={() => { void install(true) }}>
            Retry same request
          </button>
        </div>
      )}
    </div>
  )
}
