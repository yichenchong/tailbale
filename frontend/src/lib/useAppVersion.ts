import { useEffect } from "react"
import { api } from "@/lib/api"
import { useResource } from "@/lib/useResource"

const versionChanged = "tailbale:version"
const fetchVersion = () => api.meta.version()

export function reportAppVersion(version: string) {
  window.dispatchEvent(new CustomEvent<string>(versionChanged, { detail: version }))
}

export function useAppVersion(): string | null {
  const { data, setData } = useResource(fetchVersion)
  useEffect(() => {
    const onVersion = (event: Event) => setData({ version: (event as CustomEvent<string>).detail })
    window.addEventListener(versionChanged, onVersion)
    return () => window.removeEventListener(versionChanged, onVersion)
  }, [setData])
  return data?.version ?? null
}
