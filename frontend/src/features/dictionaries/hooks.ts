import { useMutation, useQuery } from '@tanstack/react-query'
import { useStore } from 'zustand'

import type { ListDictionaryTypesParams } from '@/api/generated/model'
import {
  getCreateDictionaryItemMutationKey,
  getCreateDictionaryItemUrl,
  getCreateDictionaryTypeMutationKey,
  getCreateDictionaryTypeUrl,
  getDeleteDictionaryItemMutationKey,
  getDeleteDictionaryItemUrl,
  getDeleteDictionaryTypeMutationKey,
  getDeleteDictionaryTypeUrl,
  getGetDictionaryTypeQueryKey,
  getGetDictionaryTypeUrl,
  getListDictionaryTypesQueryKey,
  getListDictionaryTypesUrl,
  getReorderDictionaryItemsMutationKey,
  getReorderDictionaryItemsUrl,
  getUpdateDictionaryItemMutationKey,
  getUpdateDictionaryItemUrl,
  getUpdateDictionaryTypeMutationKey,
  getUpdateDictionaryTypeStatusMutationKey,
  getUpdateDictionaryTypeStatusUrl,
  getUpdateDictionaryTypeUrl,
  type CreateDictionaryItemMutationVariables,
  type createDictionaryItemResponseSuccess,
  type CreateDictionaryTypeMutationVariables,
  type createDictionaryTypeResponseSuccess,
  type DeleteDictionaryItemMutationVariables,
  type deleteDictionaryItemResponseSuccess,
  type DeleteDictionaryTypeMutationVariables,
  type deleteDictionaryTypeResponseSuccess,
  type getDictionaryTypeResponseSuccess,
  type listDictionaryTypesResponseSuccess,
  type ReorderDictionaryItemsMutationVariables,
  type reorderDictionaryItemsResponseSuccess,
  type UpdateDictionaryItemMutationVariables,
  type updateDictionaryItemResponseSuccess,
  type UpdateDictionaryTypeMutationVariables,
  type updateDictionaryTypeResponseSuccess,
  type UpdateDictionaryTypeStatusMutationVariables,
  type updateDictionaryTypeStatusResponseSuccess,
} from '@/api/generated/react-query/dictionaries/dictionaries'
import { hasPermission } from '@/components/common/Can'
import { DICTIONARY_PERMISSIONS } from '@/features/dictionaries/constants'
import { sessionManager as defaultSessionManager, type SessionManager } from '@/lib/session-manager'

export { getGetDictionaryTypeQueryKey, getListDictionaryTypesQueryKey }

export function useDictionaryTypesQuery(
  params: ListDictionaryTypesParams,
  sessionManager: SessionManager = defaultSessionManager,
) {
  const session = useStore(sessionManager.store, (state) => state.session)
  const localVersion = useStore(sessionManager.store, (state) => state.sessionVersion)
  const canRead = hasPermission(session?.permissions, DICTIONARY_PERMISSIONS.typeRead)

  return useQuery({
    queryKey: [
      ...getListDictionaryTypesQueryKey(params),
      { tenantId: session?.tenant?.tenant_id ?? null, localVersion },
    ],
    enabled: session !== null && canRead,
    queryFn: ({ signal }) =>
      sessionManager.apiFetch<listDictionaryTypesResponseSuccess>(getListDictionaryTypesUrl(params), {
        method: 'GET',
        signal,
      }),
  })
}

export function useDictionaryTypeDetailQuery(
  typeId: string | null,
  sessionManager: SessionManager = defaultSessionManager,
) {
  const session = useStore(sessionManager.store, (state) => state.session)
  const localVersion = useStore(sessionManager.store, (state) => state.sessionVersion)
  const canRead = hasPermission(session?.permissions, DICTIONARY_PERMISSIONS.typeRead)

  return useQuery({
    queryKey: [
      ...(typeId ? getGetDictionaryTypeQueryKey(typeId) : (['/api/v1/tenant/dictionaries/types', 'none'] as const)),
      { tenantId: session?.tenant?.tenant_id ?? null, localVersion },
    ],
    enabled: session !== null && canRead && typeId !== null,
    queryFn: ({ signal }) => {
      if (typeId === null) {
        throw new Error('字典类型编号不能为空')
      }
      return sessionManager.apiFetch<getDictionaryTypeResponseSuccess>(getGetDictionaryTypeUrl(typeId), {
        method: 'GET',
        signal,
      })
    },
  })
}

export function useCreateDictionaryTypeMutation(sessionManager: SessionManager = defaultSessionManager) {
  return useMutation({
    mutationKey: getCreateDictionaryTypeMutationKey(),
    mutationFn: ({ data }: CreateDictionaryTypeMutationVariables) =>
      sessionManager.apiFetch<createDictionaryTypeResponseSuccess>(getCreateDictionaryTypeUrl(), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      }),
  })
}

export function useUpdateDictionaryTypeMutation(sessionManager: SessionManager = defaultSessionManager) {
  return useMutation({
    mutationKey: getUpdateDictionaryTypeMutationKey(),
    mutationFn: ({ typeId, data }: UpdateDictionaryTypeMutationVariables) =>
      sessionManager.apiFetch<updateDictionaryTypeResponseSuccess>(getUpdateDictionaryTypeUrl(typeId), {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      }),
  })
}

export function useUpdateDictionaryTypeStatusMutation(sessionManager: SessionManager = defaultSessionManager) {
  return useMutation({
    mutationKey: getUpdateDictionaryTypeStatusMutationKey(),
    mutationFn: ({ typeId, data }: UpdateDictionaryTypeStatusMutationVariables) =>
      sessionManager.apiFetch<updateDictionaryTypeStatusResponseSuccess>(getUpdateDictionaryTypeStatusUrl(typeId), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      }),
  })
}

export function useDeleteDictionaryTypeMutation(sessionManager: SessionManager = defaultSessionManager) {
  return useMutation({
    mutationKey: getDeleteDictionaryTypeMutationKey(),
    mutationFn: ({ typeId }: DeleteDictionaryTypeMutationVariables) =>
      sessionManager.apiFetch<deleteDictionaryTypeResponseSuccess>(getDeleteDictionaryTypeUrl(typeId), {
        method: 'DELETE',
      }),
  })
}

export function useCreateDictionaryItemMutation(sessionManager: SessionManager = defaultSessionManager) {
  return useMutation({
    mutationKey: getCreateDictionaryItemMutationKey(),
    mutationFn: ({ typeId, data }: CreateDictionaryItemMutationVariables) =>
      sessionManager.apiFetch<createDictionaryItemResponseSuccess>(getCreateDictionaryItemUrl(typeId), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      }),
  })
}

export function useUpdateDictionaryItemMutation(sessionManager: SessionManager = defaultSessionManager) {
  return useMutation({
    mutationKey: getUpdateDictionaryItemMutationKey(),
    mutationFn: ({ itemId, data }: UpdateDictionaryItemMutationVariables) =>
      sessionManager.apiFetch<updateDictionaryItemResponseSuccess>(getUpdateDictionaryItemUrl(itemId), {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      }),
  })
}

export function useDeleteDictionaryItemMutation(sessionManager: SessionManager = defaultSessionManager) {
  return useMutation({
    mutationKey: getDeleteDictionaryItemMutationKey(),
    mutationFn: ({ itemId }: DeleteDictionaryItemMutationVariables) =>
      sessionManager.apiFetch<deleteDictionaryItemResponseSuccess>(getDeleteDictionaryItemUrl(itemId), {
        method: 'DELETE',
      }),
  })
}

export function useReorderDictionaryItemsMutation(sessionManager: SessionManager = defaultSessionManager) {
  return useMutation({
    mutationKey: getReorderDictionaryItemsMutationKey(),
    mutationFn: ({ typeId, data }: ReorderDictionaryItemsMutationVariables) =>
      sessionManager.apiFetch<reorderDictionaryItemsResponseSuccess>(getReorderDictionaryItemsUrl(typeId), {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data),
      }),
  })
}
