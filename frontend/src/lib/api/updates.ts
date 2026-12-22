import { get, getSafe, post } from "./core"

export type UpdatePhase = "queued" | "pulling" | "backing_up" | "switching" | "rolling_back" | "succeeded" | "rolled_back" | "failed"

export interface UpdateJob {
  id: string
  version: string
  phase: UpdatePhase
  message: string
  updated_at: number
  recovery_required: boolean
}

export interface UpdateStatus {
  enabled: boolean
  helper_online: boolean
  current_version: string
  job: UpdateJob | null
}

export interface UpdateRelease {
  version: string
  url: string
}

interface UpdateReleaseCheck {
  current_version: string
  release: UpdateRelease | null
}

export interface UpdateSubmission {
  id: string
  version: string
  prior_job_id: string | null
}

async function withDeadline<T>(request: (signal: AbortSignal) => Promise<T>): Promise<T> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(new Error("Update request timed out")), 15000)
  try {
    return await request(controller.signal)
  } finally {
    clearTimeout(timer)
  }
}

export const updatesApi = {
  status: () => withDeadline((signal) => getSafe<UpdateStatus>("/updates", { signal })),
  release: () => withDeadline((signal) => get<UpdateReleaseCheck>("/updates/release", { signal })),
  queue: (submission: UpdateSubmission) => withDeadline((signal) => post<UpdateJob>("/updates", submission, { signal })),
}
