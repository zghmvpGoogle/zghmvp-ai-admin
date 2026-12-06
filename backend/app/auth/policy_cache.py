"""租户有效授权进程内 LRU 缓存与配置读取器（线程安全、纪元防串写、valid_until 边界自动重算、断线旁路）。

缓存值固定为仅按活跃权限目录封顶、未经功能套餐封顶的逐域 EffectiveGrants（含委托分层与委托人账号映射）；
每次请求在缓存外部实时核验委托人可用性并套用当前套餐上限。

不注册为 AI 工具：本模块为后端鉴权底座内部缓存组件，严禁开放给 AI 智能体调用。
"""

import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from uuid import UUID

from app.auth.permission_engine import EffectiveGrants
from app.core.config_registry import (
    GRANTS_CACHE_MAX_ENTRIES_KEY,
    MAX_GRANTS_CACHE_MAX_ENTRIES,
    MAX_POLICY_CALIBRATION_INTERVAL_SECONDS,
    MIN_GRANTS_CACHE_MAX_ENTRIES,
    MIN_POLICY_CALIBRATION_INTERVAL_SECONDS,
    POLICY_CALIBRATION_INTERVAL_SECONDS_KEY,
)
from app.core.config_store import get_config_value

type _CacheKey = tuple[UUID, UUID, int]


@dataclass(frozen=True, slots=True)
class CachedGrantsEntry:
    """缓存中的单主体有效授权条目（包含委托人账号映射与 valid_until 时间边界）。"""

    raw: EffectiveGrants
    delegator_account_ids: Mapping[UUID, UUID | None] = MappingProxyType({})


def get_grants_cache_max_entries() -> int:
    """从配置声明读取有效授权进程内缓存条目上限（范围 100–100000）。"""
    raw = get_config_value(GRANTS_CACHE_MAX_ENTRIES_KEY)
    if (
        isinstance(raw, bool)
        or not isinstance(raw, int)
        or not (MIN_GRANTS_CACHE_MAX_ENTRIES <= raw <= MAX_GRANTS_CACHE_MAX_ENTRIES)
    ):
        raise ValueError(
            f"配置项 {GRANTS_CACHE_MAX_ENTRIES_KEY} 必须为 "
            f"{MIN_GRANTS_CACHE_MAX_ENTRIES}–{MAX_GRANTS_CACHE_MAX_ENTRIES} 之间的整数"
        )
    return raw


def get_policy_calibration_interval_seconds() -> int:
    """从配置声明读取授权策略版本周期校准间隔（秒，范围 5–300）。"""
    raw = get_config_value(POLICY_CALIBRATION_INTERVAL_SECONDS_KEY)
    if (
        isinstance(raw, bool)
        or not isinstance(raw, int)
        or not (MIN_POLICY_CALIBRATION_INTERVAL_SECONDS <= raw <= MAX_POLICY_CALIBRATION_INTERVAL_SECONDS)
    ):
        raise ValueError(
            f"配置项 {POLICY_CALIBRATION_INTERVAL_SECONDS_KEY} 必须为 "
            f"{MIN_POLICY_CALIBRATION_INTERVAL_SECONDS}–{MAX_POLICY_CALIBRATION_INTERVAL_SECONDS} 之间的整数"
        )
    return raw


@dataclass(frozen=True, slots=True)
class GrantsCacheStats:
    """进程内有效授权缓存累计观测指标快照。"""

    hits: int
    misses: int
    stores: int
    evictions: int
    bypasses: int


class GrantsCache:
    """按 (tenant_id, employee_id, policy_version) 组织的线程安全、纪元安全、valid_until 感知 LRU 缓存。"""

    def __init__(
        self,
        *,
        max_entries: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_entries is not None:
            if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
                raise ValueError("缓存条目上限 max_entries 必须为正整数")
            self._explicit_max_entries: int | None = max_entries
        else:
            # 构造时立即触发一次合法性校验，运行期支持按配置声明动态读取
            _ = get_grants_cache_max_entries()
            self._explicit_max_entries = None

        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[_CacheKey, CachedGrantsEntry] = OrderedDict()
        self._tenant_keys: dict[UUID, set[_CacheKey]] = {}
        self._known: dict[UUID, int] = {}
        self._verified_at: dict[UUID, float] = {}
        self._failed_tenants: set[UUID] = set()
        self._connected: bool = False
        self._calibrating: bool = False
        self._epoch: int = 0

        self._hits: int = 0
        self._misses: int = 0
        self._stores: int = 0
        self._evictions: int = 0
        self._bypasses: int = 0

    @property
    def max_entries(self) -> int:
        if self._explicit_max_entries is not None:
            return self._explicit_max_entries
        return get_grants_cache_max_entries()

    @property
    def clock(self) -> Callable[[], float]:
        return self._clock

    @property
    def stats(self) -> GrantsCacheStats:
        with self._lock:
            return GrantsCacheStats(
                hits=self._hits,
                misses=self._misses,
                stores=self._stores,
                evictions=self._evictions,
                bypasses=self._bypasses,
            )

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    @property
    def is_calibrating(self) -> bool:
        with self._lock:
            return self._calibrating

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    @property
    def failed_tenants(self) -> frozenset[UUID]:
        with self._lock:
            return frozenset(self._failed_tenants)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def known(self, tenant_id: UUID) -> int | None:
        """返回缓存当前已知的该租户已提交策略版本号；未校准、断线或校准失败租户返回 None。"""
        with self._lock:
            return self._known.get(tenant_id)

    def lookup_entry(
        self,
        tenant_id: UUID,
        employee_id: UUID,
        *,
        now: datetime | None = None,
    ) -> tuple[int, CachedGrantsEntry | None, int]:
        """原子查询缓存条目：到期（now >= valid_until）即失效并触发重算。"""
        max_age = float(get_policy_calibration_interval_seconds())
        effective_now = now if now is not None else datetime.now(UTC)
        with self._lock:
            verified_ts = self._verified_at.get(tenant_id)
            if (
                not self._connected
                or self._calibrating
                or tenant_id in self._failed_tenants
                or tenant_id not in self._known
                or verified_ts is None
                or (self._clock() - verified_ts) > max_age
            ):
                self._bypasses += 1
                return (0, None, self._epoch)

            ep = self._epoch
            kv = self._known[tenant_id]
            key: _CacheKey = (tenant_id, employee_id, kv)
            entry = self._entries.get(key)
            if entry is not None:
                valid_until = entry.raw.valid_until
                if valid_until is not None and effective_now >= valid_until:
                    self._entries.pop(key, None)
                    t_keys = self._tenant_keys.get(tenant_id)
                    if t_keys is not None:
                        t_keys.discard(key)
                        if not t_keys:
                            self._tenant_keys.pop(tenant_id, None)
                    self._misses += 1
                    return (kv, None, ep)
                self._entries.move_to_end(key)
                self._hits += 1
                return (kv, entry, ep)

            self._misses += 1
            return (kv, None, ep)

    def lookup(
        self,
        tenant_id: UUID,
        employee_id: UUID,
        *,
        now: datetime | None = None,
    ) -> tuple[int, EffectiveGrants | None, int]:
        """兼容 S3A 签名的原子查询入口，返回 (known_version, raw | None, epoch)。"""
        kv, entry, ep = self.lookup_entry(tenant_id, employee_id, now=now)
        return (kv, entry.raw if entry is not None else None, ep)

    def store(
        self,
        tenant_id: UUID,
        employee_id: UUID,
        policy_version: int,
        raw: EffectiveGrants,
        *,
        epoch: int,
        delegator_account_ids: Mapping[UUID, UUID | None] = MappingProxyType({}),
        now: datetime | None = None,
    ) -> bool:
        """在纪元、连接态、非校准态、新鲜度、valid_until 与已知策略版本全部匹配时回填缓存，超限按 LRU 淘汰。"""
        max_cap = self.max_entries
        max_age = float(get_policy_calibration_interval_seconds())
        effective_now = now if now is not None else datetime.now(UTC)
        if raw.valid_until is not None and effective_now >= raw.valid_until:
            return False

        with self._lock:
            verified_ts = self._verified_at.get(tenant_id)
            if (
                not self._connected
                or self._calibrating
                or epoch != self._epoch
                or tenant_id in self._failed_tenants
                or self._known.get(tenant_id) != policy_version
                or verified_ts is None
                or (self._clock() - verified_ts) > max_age
            ):
                return False

            entry = CachedGrantsEntry(
                raw=raw,
                delegator_account_ids=MappingProxyType(dict(delegator_account_ids)),
            )
            key: _CacheKey = (tenant_id, employee_id, policy_version)
            if key in self._entries:
                self._entries[key] = entry
                self._entries.move_to_end(key)
            else:
                self._entries[key] = entry
                self._tenant_keys.setdefault(tenant_id, set()).add(key)
            self._stores += 1

            while len(self._entries) > max_cap:
                evicted_key, _ = self._entries.popitem(last=False)
                t_keys = self._tenant_keys.get(evicted_key[0])
                if t_keys is not None:
                    t_keys.discard(evicted_key)
                    if not t_keys:
                        self._tenant_keys.pop(evicted_key[0], None)
                self._evictions += 1
            return True

    def observe_committed_version(self, tenant_id: UUID, policy_version: int) -> None:
        """响应本进程外层根事务提交或合法 NOTIFY：推进已知版本上限并清除该租户旧版本缓存条目。"""
        if isinstance(policy_version, bool) or not isinstance(policy_version, int) or policy_version < 1:
            raise ValueError("已提交策略版本号必须为正整数")
        with self._lock:
            can_advance_known = tenant_id not in self._failed_tenants and (
                self._connected or (not self._calibrating and tenant_id in self._known)
            )
            if can_advance_known:
                prev_known = self._known.get(tenant_id)
                merged = max(prev_known, policy_version) if prev_known is not None else policy_version
                self._known[tenant_id] = merged
                # 仅在版本号严格推进（或新租户首次观测）时刷新校验时刻，杜绝迟到/重复旧通知延长已过期缓存 TTL
                if prev_known is None or policy_version > prev_known:
                    self._verified_at[tenant_id] = self._clock()
                self._evict_tenant_below_unlocked(tenant_id, merged)
            else:
                # 未连接（且不在首次校准排空窗口已校准集合内）或处于校准失败隔离集时，保持旁路并防御性清理旧项
                self._evict_tenant_below_unlocked(tenant_id, policy_version + 1)

    def begin_calibration(self) -> int:
        """开启首次/重连校准或周期校准：递增纪元并置 _calibrating=True，阻断跨校准窗口的陈旧回填。"""
        with self._lock:
            self._epoch += 1
            self._calibrating = True
            return self._epoch

    def finish_calibration(
        self,
        *,
        ready_versions: Mapping[UUID, int],
        failed_tenants: Collection[UUID] = (),
        verified_at: Mapping[UUID, float] | None = None,
    ) -> None:
        """完成一轮持久策略版本校准：成功租户按 max 单调合并版本与校验时刻，失败或非就绪租户移出并清空缓存。"""
        failed_set = set(failed_tenants)
        overlap = failed_set.intersection(ready_versions)
        if overlap:
            raise ValueError("校准成功租户与失败租户集合不得重叠")

        with self._lock:
            now_mono = self._clock()
            self._epoch += 1

            # 1. 移除不再处于已就绪集合或本次校准失败的租户
            stale_known = [tid for tid in self._known if tid not in ready_versions]
            for tid in stale_known:
                self._known.pop(tid, None)
                self._verified_at.pop(tid, None)
                self._evict_all_tenant_unlocked(tid)

            stale_cached = [tid for tid in self._tenant_keys if tid not in ready_versions]
            for tid in stale_cached:
                self._verified_at.pop(tid, None)
                self._evict_all_tenant_unlocked(tid)

            # 2. 更新失败租户隔离集：此前失败但本次也不再是活跃失败对象的已退场租户一并清理
            self._failed_tenants = set(failed_set)
            for tid in failed_set:
                self._known.pop(tid, None)
                self._verified_at.pop(tid, None)
                self._evict_all_tenant_unlocked(tid)

            # 3. 对本次持久校准成功的就绪租户按单调 max 合并（绝不回退并发 NOTIFY 已推进的更高版本）
            for tid, db_version in ready_versions.items():
                if isinstance(db_version, bool) or not isinstance(db_version, int) or db_version < 1:
                    raise ValueError(f"租户 {tid} 的持久策略版本号非法：{db_version!r}")
                self._failed_tenants.discard(tid)
                merged_version = max(self._known.get(tid, 0), db_version)
                self._known[tid] = merged_version
                read_ts = verified_at.get(tid, now_mono) if verified_at is not None else now_mono
                prev_ts = self._verified_at.get(tid)
                self._verified_at[tid] = max(prev_ts, read_ts) if prev_ts is not None else read_ts
                self._evict_tenant_below_unlocked(tid, merged_version)

            self._calibrating = False

    def set_connected(self, connected: bool) -> None:
        """在首次/重连校准及队列通知排空全部完成后开启缓存连接态。"""
        with self._lock:
            if not connected:
                self._disconnect_unlocked()
                return
            self._calibrating = False
            self._connected = True

    def disconnect(self) -> None:
        """监听断线、收到非法载荷或停机时立即停用缓存：递增纪元并清空全部已知版本与缓存项。"""
        with self._lock:
            self._disconnect_unlocked()

    def _disconnect_unlocked(self) -> None:
        self._connected = False
        self._calibrating = False
        self._epoch += 1
        self._known.clear()
        self._verified_at.clear()
        self._failed_tenants.clear()
        self._entries.clear()
        self._tenant_keys.clear()

    def _evict_tenant_below_unlocked(self, tenant_id: UUID, min_valid_version: int) -> None:
        t_keys = self._tenant_keys.get(tenant_id)
        if not t_keys:
            return
        to_remove = [key for key in t_keys if key[2] < min_valid_version]
        for key in to_remove:
            t_keys.discard(key)
            self._entries.pop(key, None)
        if not t_keys:
            self._tenant_keys.pop(tenant_id, None)

    def _evict_all_tenant_unlocked(self, tenant_id: UUID) -> None:
        t_keys = self._tenant_keys.pop(tenant_id, None)
        if not t_keys:
            return
        for key in t_keys:
            self._entries.pop(key, None)


__all__ = [
    "CachedGrantsEntry",
    "GrantsCache",
    "GrantsCacheStats",
    "get_grants_cache_max_entries",
    "get_policy_calibration_interval_seconds",
]
