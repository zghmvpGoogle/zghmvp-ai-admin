export interface AnnouncementStatsSearchParams {
  version_id?: string
}

export function validateAnnouncementStatsSearchParams(search: Record<string, unknown>): AnnouncementStatsSearchParams {
  return {
    version_id:
      typeof search.version_id === 'string' && search.version_id.trim() ? search.version_id.trim() : undefined,
  }
}
