import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { act, fireEvent, render, screen } from "@testing-library/react"
import { api, type UpdateJob, type UpdateStatus } from "@/lib/api"
import { ApiResponseError, UnauthorizedError } from "@/lib/api/core"
import { UpdatesTab } from "@/pages/settings/UpdatesTab"

const initial: UpdateStatus = {
  enabled: true,
  helper_online: true,
  current_version: "1.0.0",
  job: null,
}
const release = { version: "1.1.0", url: "https://github.com/yichenchong/tailbale/releases/tag/v1.1.0" }
const offer = { current_version: initial.current_version, release }
const queued: UpdateJob = {
  id: "update-1", version: "1.1.0", phase: "queued",
  message: "Waiting for host helper", updated_at: 100, recovery_required: false,
}
const flush = async () => { await act(async () => { await Promise.resolve() }) }
const tick = async (ms: number) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms) }) }
const check = async () => {
  fireEvent.click(screen.getByRole("button", { name: "Check for updates" }))
  await flush()
}

beforeEach(() => {
  sessionStorage.clear()
  vi.useFakeTimers()
  vi.spyOn(api.updates, "status").mockResolvedValue(initial)
  vi.spyOn(api.updates, "release").mockResolvedValue(offer)
  vi.spyOn(api.updates, "queue").mockResolvedValue(queued)
  vi.spyOn(window, "confirm").mockReturnValue(true)
})

afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe("Settings Updates tab", () => {
  it("explains host opt-in and does not permit updates when disabled", async () => {
    vi.mocked(api.updates.status).mockResolvedValue({ ...initial, enabled: false, helper_online: false })
    render(<UpdatesTab />)
    await flush()
    expect(screen.getByText("1.0.0")).toBeInTheDocument()
    expect(screen.getByText(/In-app updates are not enabled/)).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Host setup instructions" })).toHaveAttribute("href", expect.stringContaining("#in-app-updates-linux-compose"))
    expect(api.updates.release).not.toHaveBeenCalled()
    await check()
    expect(screen.getByRole("link", { name: "Release notes" })).toHaveAttribute("href", release.url)
    expect(screen.getByRole("button", { name: "Update to 1.1.0" })).toBeDisabled()
  })

  it("detects same-version opt-in without reopening the tab", async () => {
    vi.mocked(api.updates.status).mockResolvedValueOnce({ ...initial, enabled: false, helper_online: false })
    render(<UpdatesTab />)
    await flush()
    await check()
    expect(screen.getByRole("button", { name: "Update to 1.1.0" })).toBeDisabled()
    await tick(15000)
    expect(screen.getByRole("button", { name: "Update to 1.1.0" })).toBeEnabled()
  })

  it.each([
    { result: release, message: "Version 1.1.0 is available." },
    { result: null, message: "No installable update was found." },
  ])("announces $message without moving focus", async ({ result, message }) => {
    const reply = Promise.withResolvers<{ current_version: string; release: typeof release | null }>()
    vi.mocked(api.updates.release).mockReturnValue(reply.promise)
    render(<UpdatesTab />)
    await flush()
    const status = screen.getByRole("status")
    const button = screen.getByRole("button", { name: "Check for updates" })
    button.focus()
    fireEvent.click(button)
    expect(button).toHaveFocus()
    await act(async () => { reply.resolve({ ...offer, release: result }) })
    expect(status).toHaveTextContent(message)
    expect(button).toHaveFocus()
  })

  it("prevents installation while the host helper is offline", async () => {
    vi.mocked(api.updates.status).mockResolvedValue({ ...initial, helper_online: false })
    render(<UpdatesTab />)
    await flush()
    await check()
    expect(screen.getByText(/host update helper is offline/)).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Update to 1.1.0" })).toBeDisabled()
  })

  it("requires restart confirmation and does not queue a cancelled update", async () => {
    vi.mocked(window.confirm).mockReturnValue(false)
    render(<UpdatesTab />)
    await flush()
    await check()
    fireEvent.click(screen.getByRole("button", { name: "Update to 1.1.0" }))
    expect(window.confirm).toHaveBeenCalledWith(expect.stringContaining("will restart"))
    expect(api.updates.queue).not.toHaveBeenCalled()
  })

  it("keeps queued status over a stale GET and recovers after restart connection loss", async () => {
    render(<UpdatesTab />)
    await flush()
    await check()
    const stale = Promise.withResolvers<UpdateStatus>()
    vi.mocked(api.updates.status).mockReturnValueOnce(stale.promise)
    await tick(15000)
    fireEvent.click(screen.getByRole("button", { name: "Update to 1.1.0" }))
    await flush()
    expect(api.updates.queue).toHaveBeenCalledWith({
      id: expect.stringMatching(/^[0-9a-f]{32}$/), version: "1.1.0", prior_job_id: null,
    })
    expect(screen.getByText("Queued — 1.1.0")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Update to 1.1.0" })).toBeDisabled()
    await act(async () => { stale.resolve(initial) })
    expect(screen.getByText("Queued — 1.1.0")).toBeInTheDocument()

    vi.mocked(api.updates.status).mockRejectedValueOnce(new Error("Failed to fetch"))
    await tick(2000)
    expect(screen.getByText(/Retrying automatically/)).toBeInTheDocument()
    expect(screen.getByText("Queued — 1.1.0")).toBeInTheDocument()

    vi.mocked(api.updates.status).mockResolvedValue({
      ...initial,
      current_version: "1.1.0",
      job: { ...queued, phase: "succeeded", message: "Health and version verified", updated_at: 200 },
    })
    await tick(2000)
    expect(screen.getByText("Update succeeded — 1.1.0")).toBeInTheDocument()
    expect(screen.getByText("Health and version verified")).toBeInTheDocument()
    expect(screen.queryByText(/Retrying automatically/)).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Update to 1.1.0" })).not.toBeInTheDocument()
  })

  it("recovers the accepted job when the queue response is lost", async () => {
    render(<UpdatesTab />)
    await flush()
    await check()
    vi.mocked(api.updates.queue).mockRejectedValueOnce(new Error("Connection interrupted"))
    vi.mocked(api.updates.status).mockResolvedValue({
      ...initial,
      job: { ...queued, phase: "switching", message: "Restart in progress" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Update to 1.1.0" }))
    await flush()
    await tick(2000)
    expect(screen.getByText("Restarting tailBale — 1.1.0")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Update to 1.1.0" })).toBeDisabled()
    expect(api.updates.queue).toHaveBeenCalledTimes(1)
  })

  it("does not supersede a slow successful status poll", async () => {
    const status = vi.mocked(api.updates.status)
    status.mockResolvedValueOnce({ ...initial, job: queued })
    status.mockImplementation(() => {
      const { promise, resolve } = Promise.withResolvers<UpdateStatus>()
      setTimeout(() => resolve({
        ...initial, current_version: "1.1.0", job: { ...queued, phase: "succeeded" },
      }), 3000)
      return promise
    })
    render(<UpdatesTab />)
    await flush()
    await tick(2000)
    await tick(2000)
    expect(status).toHaveBeenCalledTimes(2)
    await tick(1000)
    expect(screen.getByText("Update succeeded — 1.1.0")).toBeInTheDocument()
  })

  it("recovers an accepted update after the POST deadline", async () => {
    vi.mocked(api.updates.queue).mockRestore()
    const fetch = vi.fn((_url: string, options: RequestInit) => {
      const { promise, reject } = Promise.withResolvers<Response>()
      options.signal!.addEventListener("abort", () => reject(options.signal!.reason), { once: true })
      return promise
    })
    vi.stubGlobal("fetch", fetch)
    render(<UpdatesTab />)
    await flush()
    await check()
    fireEvent.click(screen.getByRole("button", { name: "Update to 1.1.0" }))
    expect(screen.getByRole("button", { name: "Queueing update..." })).toBeDisabled()
    await tick(15000)
    await tick(2000)
    expect(screen.getByRole("button", { name: "Update to 1.1.0" })).toBeDisabled()
    expect(screen.getByRole("button", { name: "Retry same request" })).toBeEnabled()

    fireEvent.click(screen.getByRole("button", { name: "Retry same request" }))
    await flush()
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(fetch.mock.calls[1][1].body).toBe(fetch.mock.calls[0][1].body)
    const { id } = JSON.parse(String(fetch.mock.calls[0][1].body))
    vi.mocked(api.updates.status).mockResolvedValue({ ...initial, job: { ...queued, id } })
    await tick(15000)
    await tick(2000)
    expect(screen.getByText("Queued — 1.1.0")).toBeInTheDocument()
    expect(screen.queryByText("Update request timed out")).not.toBeInTheDocument()

    vi.mocked(api.updates.status).mockResolvedValue({
      ...initial, job: { ...queued, id: "another-job", version: "1.2.0" },
    })
    await tick(2000)
    expect(screen.getByText("Queued — 1.2.0")).toBeInTheDocument()
    expect(screen.queryByText("Update request timed out")).not.toBeInTheDocument()
  })

  it.each([false, true])("retries the original submission after returning to the tab, timeout=%s", async (timeout) => {
    const queue = vi.mocked(api.updates.queue)
    if (timeout) queue.mockRejectedValueOnce(new Error("Update request timed out"))
    else queue.mockReturnValueOnce(new Promise<UpdateJob>(() => {}))
    const first = render(<UpdatesTab />)
    await flush()
    await check()
    fireEvent.click(screen.getByRole("button", { name: "Update to 1.1.0" }))
    await flush()
    first.unmount()

    const status = Promise.withResolvers<UpdateStatus>()
    vi.mocked(api.updates.status).mockReturnValueOnce(status.promise)
    render(<UpdatesTab />)
    expect(screen.getByRole("button", { name: "Retry same request" })).toBeDisabled()
    await act(async () => { status.resolve(initial) })
    fireEvent.click(screen.getByRole("button", { name: "Retry same request" }))
    await flush()
    expect(queue).toHaveBeenCalledTimes(2)
    expect(queue.mock.calls[1]).toEqual(queue.mock.calls[0])
    expect(screen.getByText("Queued — 1.1.0")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Retry same request" })).not.toBeInTheDocument()
  })

  it("refreshes and shows a competing job immediately on a queue conflict", async () => {
    render(<UpdatesTab />)
    await flush()
    await check()
    const competingStatus = Promise.withResolvers<UpdateStatus>()
    vi.mocked(api.updates.status).mockReturnValueOnce(competingStatus.promise)
    vi.mocked(api.updates.queue).mockRejectedValueOnce(new ApiResponseError(409, "Update status changed"))
    fireEvent.click(screen.getByRole("button", { name: "Update to 1.1.0" }))
    await flush()
    expect(screen.getByRole("button", { name: "Queueing update..." })).toBeDisabled()
    await act(async () => {
      competingStatus.resolve({ ...initial, job: { ...queued, phase: "switching" } })
    })
    expect(screen.getByText("Restarting tailBale — 1.1.0")).toBeInTheDocument()
    expect(screen.queryByText("Update status changed")).not.toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Update to 1.1.0" })).toBeDisabled()
  })

  it("retries the same request after the host queue is briefly busy", async () => {
    render(<UpdatesTab />)
    await flush()
    await check()
    const queue = vi.mocked(api.updates.queue)
    queue.mockRejectedValueOnce(new ApiResponseError(503, "The host update queue is busy"))
    fireEvent.click(screen.getByRole("button", { name: "Update to 1.1.0" }))
    await flush()
    fireEvent.click(screen.getByRole("button", { name: "Retry same request" }))
    await flush()
    expect(queue).toHaveBeenCalledTimes(2)
    expect(queue.mock.calls[1]).toEqual(queue.mock.calls[0])
    expect(screen.getByText("Queued — 1.1.0")).toBeInTheDocument()
  })

  it("can request the new release after a same-ID retry is rejected as obsolete", async () => {
    render(<UpdatesTab />)
    await flush()
    await check()
    vi.mocked(api.updates.queue).mockRejectedValueOnce(new Error("Connection interrupted"))
    fireEvent.click(screen.getByRole("button", { name: "Update to 1.1.0" }))
    await flush()
    vi.mocked(api.updates.queue).mockRejectedValueOnce(new ApiResponseError(410, "Release changed"))
    vi.mocked(api.updates.release).mockResolvedValueOnce({
      ...offer, release: { version: "1.2.0", url: release.url.replace("1.1.0", "1.2.0") },
    })
    fireEvent.click(screen.getByRole("button", { name: "Retry same request" }))
    await flush()
    expect(screen.queryByRole("button", { name: "Retry same request" })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Update to 1.2.0" }))
    await flush()
    const [first, retry, newer] = vi.mocked(api.updates.queue).mock.calls
    expect(retry).toEqual(first)
    expect(newer[0]).toMatchObject({ version: "1.2.0", prior_job_id: null })
    expect(newer[0].id).not.toBe(first[0].id)
  })

  it("refreshes the installed version before showing a release check served by a newer app", async () => {
    const disabled = { ...initial, enabled: false }
    vi.mocked(api.updates.status).mockResolvedValueOnce(disabled)
      .mockResolvedValue({ ...disabled, current_version: "1.1.0" })
    vi.mocked(api.updates.release).mockResolvedValue({ current_version: "1.1.0", release: null })
    render(<UpdatesTab />)
    await flush()
    await check()
    expect(screen.queryByText("1.0.0")).not.toBeInTheDocument()
    expect(screen.getByText("1.1.0")).toBeInTheDocument()
    expect(screen.getByText(/No installable update was found/)).toBeInTheDocument()
  })

  it("offers sign-in instead of retrying an expired session", async () => {
    vi.mocked(api.updates.status).mockResolvedValueOnce({ ...initial, job: queued })
      .mockRejectedValue(new UnauthorizedError())
    render(<UpdatesTab />)
    await flush()
    await tick(2000)
    expect(screen.getByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/login")
    expect(screen.getByText("Queued — 1.1.0")).toBeInTheDocument()
    expect(screen.queryByText(/Retrying automatically/)).not.toBeInTheDocument()
    await tick(15000)
    expect(api.updates.status).toHaveBeenCalledTimes(2)
    vi.mocked(api.updates.status).mockResolvedValue({
      ...initial, job: { ...queued, phase: "switching" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Retry status" }))
    await flush()
    expect(screen.queryByRole("link", { name: "Sign in" })).not.toBeInTheDocument()
    expect(screen.getByText("Restarting tailBale — 1.1.0")).toBeInTheDocument()
  })

  it("hides a previous offer if the recheck fails", async () => {
    render(<UpdatesTab />)
    await flush()
    await check()
    expect(screen.getByRole("button", { name: "Update to 1.1.0" })).toBeEnabled()
    vi.mocked(api.updates.release).mockRejectedValueOnce(new Error("Release check failed"))
    await check()
    expect(screen.getByRole("alert")).toHaveTextContent("Release check failed")
    expect(screen.queryByRole("button", { name: "Update to 1.1.0" })).not.toBeInTheDocument()
  })

  it("prevents a new update when the previous one requires host recovery", async () => {
    vi.mocked(api.updates.status).mockResolvedValue({
      ...initial, job: { ...queued, phase: "failed", recovery_required: true },
    })
    render(<UpdatesTab />)
    await flush()
    await check()
    expect(screen.getByRole("button", { name: "Update to 1.1.0" })).toBeDisabled()
  })

  it("does not show an obsolete release check after the running version changes", async () => {
    render(<UpdatesTab />)
    await flush()
    const pending = Promise.withResolvers<typeof offer>()
    vi.mocked(api.updates.release).mockReturnValueOnce(pending.promise)
    fireEvent.click(screen.getByRole("button", { name: "Check for updates" }))
    vi.mocked(api.updates.status).mockResolvedValue({ ...initial, current_version: "1.1.0" })
    await tick(15000)
    await act(async () => { pending.resolve(offer) })
    expect(screen.getByText("1.1.0")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Update to 1.1.0" })).not.toBeInTheDocument()
    expect(screen.queryByText(/No installable update was found/)).not.toBeInTheDocument()
  })

  it("loads the persistent rollback result when returning to the tab", async () => {
    vi.mocked(api.updates.status).mockResolvedValue({
      ...initial,
      job: { ...queued, phase: "rolled_back", message: "Previous image restored after health check failure", updated_at: 200 },
    })
    const first = render(<UpdatesTab />)
    await flush()
    first.unmount()
    render(<UpdatesTab />)
    await flush()
    expect(screen.getByText("Update rolled back — 1.1.0")).toBeInTheDocument()
    expect(screen.getByText("Previous image restored after health check failure")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Check for updates" })).toBeEnabled()
  })
})
