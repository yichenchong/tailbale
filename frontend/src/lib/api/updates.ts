import { get, getSafe, post } from "./core"

export type UpdatePhase = "queued" | "pulling" | "backing_up" | "switching" | "rolling_back" | "succeeded" | "rolled_back" | "failed"

export interface UpdateJob {
  version: string
  phase: UpdatePhase
  message: string
  updated_at: number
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

export const updatesApi = {
  status: () => getSafe<UpdateStatus>("/updates"),
  release: () => get<UpdateRelease | null>("/updates/release"),
  queue: (version: string) => post<UpdateJob>("/updates", { version }),
}
