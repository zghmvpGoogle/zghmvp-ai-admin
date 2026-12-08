export type MessagesTab = 'notifications' | 'announcements'

export interface MessagesSearchParams {
  tab: MessagesTab
}

export function validateMessagesSearchParams(search: Record<string, unknown>): MessagesSearchParams {
  return {
    tab: search.tab === 'announcements' ? 'announcements' : 'notifications',
  }
}
