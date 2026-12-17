"""隔离解释器入口。只引入计算依赖，不加载应用设置或数据库模块。"""

import os
import sys
from pathlib import Path


def main() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    import polars as pl

    from app.engine.analytics.isolation import Exit, IsolationError, LimitExceeded, restrict

    ooc_error_type: type[Exception] | None = None
    if sys.argv[1] == "python":
        from app.engine.analytics.python_sandbox import worker
    elif sys.argv[1] == "excel":
        from app.engine.analytics.excel import worker
    elif sys.argv[1] == "plan":
        from app.engine.analytics.isolated_plan import worker
    elif sys.argv[1] == "plan_ooc":
        from app.engine.analytics.isolated_plan import worker_ooc as worker
        from app.engine.analytics.out_of_core import OutOfCoreError as ooc_error_type
    elif sys.argv[1] == "node_diff":
        from app.engine.analytics.isolated_plan import worker_node_diff as worker
    else:
        raise ValueError("未知计算类型")
    pipe = restrict()
    try:
        worker(pipe)
        pipe.send(b"done")
    except TimeoutError:
        os._exit(Exit.TIMEOUT)
    except MemoryError, LimitExceeded, pl.exceptions.PanicException:
        os._exit(Exit.LIMIT)
    except PermissionError, IsolationError:
        os._exit(Exit.ISOLATION)
    except ValueError as exc:
        if ooc_error_type is not None and isinstance(exc, ooc_error_type):
            os._exit(Exit.ISOLATION if getattr(exc, "code", None) == "sandbox_violation" else Exit.INVALID)
        os._exit(Exit.INVALID)
    except TypeError, KeyError, OverflowError, pl.exceptions.PolarsError:
        os._exit(Exit.INVALID)
    except Exception:
        os._exit(Exit.FAILED)
    except BaseException as exc:
        if type(exc).__name__ == "PanicException":
            os._exit(Exit.LIMIT)
        os._exit(Exit.FAILED)


if __name__ == "__main__":
    main()
