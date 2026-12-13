import { useCallback, useEffect, useState } from 'react'
import { api, ApiError, type ConnectedDevice } from './api'

// Shared "what's plugged in right now" poll -- lifted out of Sync.tsx so
// the sidebar's status footer and the Sync screen read the same single
// identify-device call instead of each running their own. `detect` lets
// a caller force a fresh, mounting check on demand -- e.g. a manual
// "Detect connected device" button, needed when udev auto-mount is
// disabled and nothing else ever calls identify-device with mount=true.
export function useConnectedDevices() {
  const [devices, setDevices] = useState<ConnectedDevice[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [detecting, setDetecting] = useState(false)

  const detect = useCallback(async (mount = false) => {
    setDetecting(true)
    setError(null)
    try {
      const r = await api.identifyDevice(mount)
      setDevices(r.devices)
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e))
    } finally {
      setDetecting(false)
    }
  }, [])

  useEffect(() => {
    void detect()
  }, [detect])

  return { devices, error, detecting, detect }
}
