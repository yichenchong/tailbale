import { useCallback, useState, useEffect, useMemo, useRef, type FormEvent } from "react"
import { useNavigate, useSearchParams } from "react-router-dom"
import { api, type AllSettings, type ContainerPort, type AppProfile, type EdgeNetworkAttachment } from "@/lib/api"
import {
  slugify,
  hostnamePrefix as defaultHostnamePrefix,
  isUpstreamPort,
  isServiceName,
  areAdditionalNetworksValid,
  normalizeAdditionalNetworks,
  SERVICE_NAME_REQUIRED_MESSAGE,
  SERVICE_NAME_LENGTH_MESSAGE,
  UPSTREAM_PORT_MESSAGE,
} from "@/lib/validation"
import { errorMessage } from "@/lib/utils"
import { useResource } from "@/lib/useResource"
import { useLatestRequest } from "@/lib/useLatestRequest"

function parsePortsParam(portsJson: string): ContainerPort[] {
  try {
    const parsed = JSON.parse(portsJson)
    return Array.isArray(parsed) ? parsed : []
  } catch {
    return []
  }
}

/**
 * Data-fetch (settings + profile detect) + form-state + create-mutation logic
 * for the Expose Service wizard (AR10). Extracted from ExposeService.tsx so the
 * page is primarily presentational; behavior is unchanged, including the
 * synchronous double-submit ref guard, slug-preview parity, and every
 * client-side validation gate.
 */
export function useExposeForm() {
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const [saving, setSaving] = useState(false)
  // In-flight guard for the create POST. A ref (set synchronously) — not the
  // `saving` state — because two submit events can fire within a single React
  // batch (a synchronous double-Enter / programmatic double requestSubmit())
  // before the `saving=true` re-render commits; both would then close over the
  // stale `saving=false` and slip past a state check, POSTing twice. The ref
  // flips immediately, so the second handler sees it. `saving` still drives the
  // button/label UI.
  const submittingRef = useRef(false)
  const [error, setError] = useState<string | null>(null)
  const settingsFetcher = useCallback(() => api.settings.all(), [])
  const { data: settings, error: settingsError } = useResource<AllSettings>(settingsFetcher)

  // App profile state
  const [detectedProfile, setDetectedProfile] = useState<string | null>(null)
  const [profileData, setProfileData] = useState<AppProfile | null>(null)

  // Pre-filled from Discover page
  const containerId = searchParams.get("container_id") || ""
  const containerName = searchParams.get("container_name") || ""
  const containerImage = searchParams.get("image") || ""
  const portsJson = searchParams.get("ports") || "[]"
  const hostNetwork = searchParams.get("network_mode") === "host"
  const availablePorts = useMemo(() => {
    const ports = parsePortsParam(portsJson)
    return hostNetwork ? ports.filter((p) => p.protocol === "tcp") : ports
  }, [portsJson, hostNetwork])
  // Identifies "the container this form targets"; combines every value that
  // should reset the form/profile-detection state when it changes.
  const resetKey = `${containerId}\u0000${containerName}\u0000${containerImage}\u0000${portsJson}\u0000${hostNetwork}`

  // Form state
  const [name, setName] = useState(containerName)
  const [hostnamePrefix, setHostnamePrefix] = useState(
    defaultHostnamePrefix(containerName)
  )
  const initialPort = hostNetwork ? "" : availablePorts[0]?.container_port ?? "80"
  const [port, setPort] = useState(initialPort)
  const [scheme, setScheme] = useState("http")
  const [healthcheckPath, setHealthcheckPath] = useState("")
  const [preserveHost, setPreserveHost] = useState(true)
  const [customSnippet, setCustomSnippet] = useState("")
  const [enabled, setEnabled] = useState(true)
  const [appProfile, setAppProfile] = useState<string | null>(null)
  const [additionalNetworks, setAdditionalNetworks] = useState<EdgeNetworkAttachment[]>([])
  const profileRequest = useLatestRequest()

  // Reset every field to its default whenever the target container changes.
  // Derived during render (not an effect) so the reset is visible on the very
  // first paint of the new target, per React's "adjusting state when a prop
  // changes" pattern.
  const [syncedFormResetKey, setSyncedFormResetKey] = useState(resetKey)
  if (resetKey !== syncedFormResetKey) {
    setSyncedFormResetKey(resetKey)
    setName(containerName)
    setHostnamePrefix(defaultHostnamePrefix(containerName))
    setPort(initialPort)
    setScheme("http")
    setHealthcheckPath("")
    setPreserveHost(true)
    setCustomSnippet("")
    setEnabled(true)
    setAdditionalNetworks([])
  }

  // Clear the previously-detected profile the same way, so the old
  // container's profile never flashes before the fresh detect() below lands.
  const [syncedProfileResetKey, setSyncedProfileResetKey] = useState(resetKey)
  if (resetKey !== syncedProfileResetKey) {
    setSyncedProfileResetKey(resetKey)
    setDetectedProfile(null)
    setProfileData(null)
    setAppProfile(null)
  }

  useEffect(() => {
    const token = profileRequest.next()

    // Auto-detect app profile from image name
    if (containerImage) {
      api.profiles
        .detect(containerImage)
        .then((res) => {
          if (!profileRequest.isCurrent(token)) return
          if (res.detected_profile && res.profile) {
            setDetectedProfile(res.detected_profile)
            setProfileData(res.profile)
            setAppProfile(res.detected_profile)
            // A host port must be chosen by the operator: the hint could be
            // stale or belong to an unrelated listener on the shared host.
            if (!hostNetwork) {
              const recommended = String(res.profile.recommended_port)
              if (availablePorts.length === 0 ||
                  availablePorts.some((p) => p.container_port === recommended)) {
                setPort(recommended)
              }
            }
            if (res.profile.healthcheck_path) setHealthcheckPath(res.profile.healthcheck_path)
            setPreserveHost(res.profile.preserve_host_header)
          }
        })
        .catch(() => {})
    }
    return () => {
      profileRequest.invalidate()
    }
  }, [containerId, containerName, containerImage, availablePorts, hostNetwork, profileRequest])

  const baseDomain = settings?.general.base_domain || "example.com"
  const normalizedName = name.trim()
  const normalizedHostnamePrefix = hostnamePrefix.trim()
  const parsedPort = Number(port)
  const fullHostname = `${normalizedHostnamePrefix}.${baseDomain}`
  // Backend `unique_slug` caps the base slug at 50 chars before any `-{n}`
  // collision suffix (`_MAX_BASE_SLUG_LEN`); mirror it so the preview matches the
  // server for long names too (strip a trailing dash from the cut, fall back).
  const edgeSlug = slugify(normalizedName).slice(0, 50).replace(/-+$/, "") || "service"
  const hostnamePrefixValid = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(normalizedHostnamePrefix)
  // Port range (1..65535) and name length (<=128) mirror the backend
  // ServiceCreate constraints; both live in lib/validation so ServiceDetail's
  // edit form and this wizard share one copy (see the helpers' doc-comments).
  const portValid = isUpstreamPort(port)
  const nameValid = isServiceName(name)
  const hasSelectedContainer = Boolean(containerId && containerName)
  const additionalNetworksValid = areAdditionalNetworksValid(additionalNetworks)
  const canSubmit = Boolean(settings) && hasSelectedContainer && nameValid && hostnamePrefixValid && portValid && additionalNetworksValid && !saving

  const handleSubmit = async (e?: FormEvent<HTMLFormElement>) => {
    e?.preventDefault()
    // Re-entrancy guard, checked before any await. The disabled submit button
    // can't stop a second submit fired in the same React batch: it runs before
    // the `saving=true` re-render commits, so the button isn't disabled yet and a
    // `saving` check would still read false. The ref (set synchronously below) is
    // already true by then, so the duplicate bails before POSTing.
    if (submittingRef.current) return
    if (!settings) {
      setError(settingsError || "Settings are still loading")
      return
    }
    if (!hasSelectedContainer) {
      setError("Choose a discovered container before creating a service")
      return
    }
    if (!normalizedName) {
      setError(SERVICE_NAME_REQUIRED_MESSAGE)
      return
    }
    if (!nameValid) {
      setError(SERVICE_NAME_LENGTH_MESSAGE)
      return
    }
    if (!hostnamePrefixValid) {
      setError("Hostname prefix must start and end with a lowercase letter or number, and may contain hyphens")
      return
    }
    if (!portValid) {
      setError(UPSTREAM_PORT_MESSAGE)
      return
    }
    if (!additionalNetworksValid) {
      setError("Additional edge networks require a valid Docker network name and at least one valid hostname alias")
      return
    }
    // Mark in-flight before the first await so a same-batch re-submit is blocked.
    submittingRef.current = true
    setSaving(true)
    setError(null)
    try {
      // Empty means "no additional networks configured" -> null, so the
      // reconciler leaves the edge's network attachments untouched. A non-empty
      // list opts the service into managed edge-network convergence.
      const normalizedNetworks = normalizeAdditionalNetworks(additionalNetworks)
      const svc = await api.services.create({
        name: normalizedName,
        upstream_container_id: containerId,
        upstream_container_name: containerName,
        upstream_scheme: scheme,
        upstream_port: parsedPort,
        healthcheck_path: healthcheckPath.trim() || null,
        hostname: fullHostname,
        enabled,
        preserve_host_header: preserveHost,
        custom_caddy_snippet: customSnippet || null,
        app_profile: appProfile,
        additional_networks: normalizedNetworks.length > 0 ? normalizedNetworks : null,
      })
      // Redirect straight to the service detail page
      navigate(`/services/${encodeURIComponent(svc.id)}`)
    } catch (e) {
      setError(errorMessage(e))
      submittingRef.current = false
      setSaving(false)
    }
  }

  const goBack = () => navigate(-1)

  return {
    saving,
    error,
    settingsError,
    detectedProfile,
    profileData,
    containerName,
    availablePorts,
    hostNetwork,
    name,
    setName,
    hostnamePrefix,
    setHostnamePrefix,
    port,
    setPort,
    scheme,
    setScheme,
    healthcheckPath,
    setHealthcheckPath,
    preserveHost,
    setPreserveHost,
    customSnippet,
    setCustomSnippet,
    enabled,
    setEnabled,
    additionalNetworks,
    setAdditionalNetworks,
    additionalNetworksValid,
    normalizedHostnamePrefix,
    hostnamePrefixValid,
    fullHostname,
    edgeSlug,
    canSubmit,
    handleSubmit,
    goBack,
  }
}
