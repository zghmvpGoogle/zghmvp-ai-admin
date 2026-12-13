"""验证父进程看门狗。按正式协议就绪，实际占用 68 MiB，保持阻塞且不再主动发送数据。"""

import signal
import sys
from pathlib import Path


def main() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from app.engine.analytics.isolation import restrict

    pipe = restrict()
    pipe.receive()
    working = bytearray(68 * 1024**2)
    signal.pause()
    del working


if __name__ == "__main__":
    main()
