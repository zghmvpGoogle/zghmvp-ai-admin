import { create } from 'zustand'

export const DEFAULT_SYSTEM_MAINTENANCE_MESSAGE = '系统维护中，请稍后再试'

export interface SystemMaintenanceState {
  active: boolean
  message: string
  enteredAt: number | null
  enter: (message?: string) => void
  reset: () => void
}

export const useSystemMaintenanceStore = create<SystemMaintenanceState>((set) => ({
  active: false,
  message: DEFAULT_SYSTEM_MAINTENANCE_MESSAGE,
  enteredAt: null,
  enter: (message?: string) => {
    const clean = message?.trim() || DEFAULT_SYSTEM_MAINTENANCE_MESSAGE
    set((state) => ({
      active: true,
      message: clean,
      enteredAt: state.enteredAt ?? Date.now(),
    }))
  },
  reset: () => {
    set({
      active: false,
      message: DEFAULT_SYSTEM_MAINTENANCE_MESSAGE,
      enteredAt: null,
    })
  },
}))

export function enterSystemMaintenance(message?: string): void {
  useSystemMaintenanceStore.getState().enter(message)
}

export function resetSystemMaintenance(): void {
  useSystemMaintenanceStore.getState().reset()
}
