import { useQuery } from '@tanstack/react-query'
import api from '../api/client'

export interface AppInfo {
  version: string
  show_version: boolean
  // DEMO_MODE (issue #2372) — drives the "Demo data" corner badge. Older servers omit it.
  demo_mode?: boolean
  // The proxy provider the Settings proxy card links to (PROXY_SIGNUP_URL / PROXY_PROVIDER_NAME,
  // read per request server-side, so no rebuild). Older servers omit both.
  proxy_signup_url?: string
  proxy_provider_name?: string
}

// Public app metadata for the footer: the running release version and whether to
// display it. Toggled server-side via the SHOW_VERSION_FOOTER env var.
export function useAppInfo() {
  return useQuery({
    queryKey: ['app-info'],
    queryFn: () => api.get('/app-info').then((r) => r.data.detail as AppInfo),
    staleTime: 60 * 60 * 1000,
  })
}
