"""隔离解释器入口。只引入计算依赖，不加载应用设置或数据库模块。"""

import sys
from pathlib import Path


def main() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from app.engine.analytics.isolation import restrict

    if sys.argv[1] == "python":
        from app.engine.analytics.python_sandbox import worker
    elif sys.argv[1] == "plan":
        from app.engine.analytics.isolated_plan import worker
    else:
        raise ValueError("未知计算类型")
    pipe = restrict()
    worker(pipe)
    pipe.send(b"done")


if __name__ == "__main__":
    main()
