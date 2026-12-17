"""第一阶段容量基准与存量分析资产只读预检命令行入口（P1-03 / #310）。

用法示例（在 backend/ 目录下）：
  uv run python -m scripts.analysis_migration_preflight benchmark --scales 100000 1000000 10000000
  TENANT_DATABASE_URL="$TENANT_DB_URL" uv run python -m scripts.analysis_migration_preflight inventory
"""

import argparse
import asyncio
import json
import os
import sys

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.modules.analysis.migration_preflight import inspect_tenant_analysis_inventory
from tests.fixtures.market_baseline import (
    GOLDEN_SEED,
    benchmark_result_to_dict,
    run_cancellation_probe,
    run_market_scale_benchmark,
)


async def _run_inventory(tenant_database_url: str) -> dict[str, object]:
    engine = create_async_engine(tenant_database_url, pool_pre_ping=True)
    try:
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        async with session_factory() as session:
            inventory = await inspect_tenant_analysis_inventory(session)
            return inventory.to_safe_dict()
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="第一阶段市场容量基线与只读迁移盘点工具")
    sub = parser.add_subparsers(dest="command", required=True)

    bench = sub.add_parser("benchmark", help="运行固定种子规模基准与中途取消探针")
    bench.add_argument("--scales", nargs="+", type=int, default=[100_000, 1_000_000, 10_000_000])
    bench.add_argument("--seed", type=int, default=GOLDEN_SEED)
    bench.add_argument("--duplicate-rate", type=float, default=0.2)
    bench.add_argument("--cancel-rows", type=int, default=500_000)

    inv = sub.add_parser("inventory", help="只读盘点指定租户库的分析资产（不采集业务行，不打印连接串）")
    inv.add_argument(
        "--tenant-database-url",
        default=None,
        help="租户库异步连接串（推荐改用环境变量 TENANT_DATABASE_URL，避免命令行暴露口令）",
    )

    args = parser.parse_args(argv)
    if args.command == "benchmark":
        results = [
            benchmark_result_to_dict(
                run_market_scale_benchmark(scale, seed=args.seed, duplicate_rate=args.duplicate_rate)
            )
            for scale in args.scales
        ]
        cancel = benchmark_result_to_dict(run_cancellation_probe(rows_input=args.cancel_rows))
        payload = {"scales": results, "cancellation_probe": cancel}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        all_ok = all(item["truth_verified"] for item in results) and bool(cancel["terminated_cleanly"])
        return 0 if all_ok else 1

    tenant_db_url = (args.tenant_database_url or os.environ.get("TENANT_DATABASE_URL") or "").strip()
    if not tenant_db_url:
        print(
            "错误：缺少租户数据库连接串，请设置环境变量 TENANT_DATABASE_URL 或传入 --tenant-database-url",
            file=sys.stderr,
        )
        return 2

    payload = asyncio.run(_run_inventory(tenant_db_url))
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
