import { useMemo, useSyncExternalStore } from 'react'

export function useMediaQuery(query: string) {
  const media = useMemo(
    () => (typeof window !== 'undefined' && typeof window.matchMedia === 'function' ? window.matchMedia(query) : null),
    [query],
  )
  return useSyncExternalStore(
    (notify) => {
      media?.addEventListener('change', notify)
      return () => {
        media?.removeEventListener('change', notify)
      }
    },
    () => media?.matches ?? false,
    () => false,
  )
}
