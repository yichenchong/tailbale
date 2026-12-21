import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { act, fireEvent, render, screen } from "@testing-library/react"
import { api, type UpdateJob, type UpdateStatus } from "@/lib/api"
import { UpdatesTab } from "@/pages/settings/UpdatesTab"

const initial: UpdateStatus = {
  enabled: true,
  helper_online: true,
  current_version: "1.0.0",
  job: null,
}
const release = { version: "1.1.0", url: "https://github.com/yichenchong/tailbale/releases/tag/v1.1.0" }
const queued: UpdateJob = { version: "1.1.0", phase: "queued", message: "Waiting for host helper", updated_at: 100 }
const flush = async () => { await act(async () => { await Promise.resolve() }) }
const tick = async (ms: number) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms) }) }
const check = async () => {
  fireEvent.click(screen.getByRole("button", { name: "Check for updates" }))
  await flush()
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.spyOn(api.updates, "status").mockResolvedValue(initial)
  vi.spyOn(api.updates, "release").mockResolvedValue(release)
  vi.spyOn(api.updates, "queue").mockResolvedValue(queued)
  vi.spyOn(window, "confirm").mockReturnValue(true)
})

afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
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

  it("checks manually and explains when no newer release exists", async () => {
    vi.mocked(api.updates.release).mockResolvedValue(null)
    render(<UpdatesTab />)
    await flush()
    expect(api.updates.release).not.toHaveBeenCalled()
    await check()
    expect(screen.getByText(/You’re up to date/)).toBeInTheDocument()
    expect(screen.queryByRole("link", { name: "Release notes" })).not.toBeInTheDocument()
    expect(api.updates.queue).not.toHaveBeenCalled()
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
    expect(api.updates.queue).toHaveBeenCalledWith("1.1.0")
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
    expect(screen.getByText("Restarting tailBale — 1.1.0")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Update to 1.1.0" })).toBeDisabled()
    expect(api.updates.queue).toHaveBeenCalledTimes(1)
  })

  it("does not show an obsolete release check after the running version changes", async () => {
    render(<UpdatesTab />)
    await flush()
    const pending = Promise.withResolvers<typeof release>()
    vi.mocked(api.updates.release).mockReturnValueOnce(pending.promise)
    fireEvent.click(screen.getByRole("button", { name: "Check for updates" }))
    vi.mocked(api.updates.status).mockResolvedValue({ ...initial, current_version: "1.1.0" })
    await tick(15000)
    await act(async () => { pending.resolve(release) })
    expect(screen.getByText("1.1.0")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Update to 1.1.0" })).not.toBeInTheDocument()
    expect(screen.queryByText(/You’re up to date/)).not.toBeInTheDocument()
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
