"""独立只读无外网 Chromium 渲染 Sidecar 服务（BL-030 / ADR 0025）。

安全边界：
1. 仅使用 Python 标准库，零外部网络请求、零密钥、零业务库访问、零持久化卷；
2. 仅监听容器内部 backend 网络（internal: true），暴露 GET /health 与 POST /render/png、/render/pdf；
3. 强制三层独立防 SSRF：
   - 校验输入 HTML 必须携带严格 CSP（default-src 'none' 且 script-src 'none'）；
   - 通过 CDP Fetch.enable 拦截并拒绝一切非 about:blank / data: 请求；
   - Chromium 启动强制 --proxy-server=http://127.0.0.1:1 --proxy-bypass-list=<-loopback> 阻断直连与回环探测；
4. 每次任务使用独立临时 --user-data-dir 与独立进程组，受并发信号量与硬超时约束，
   结束或超时立即 SIGKILL 整个进程组并清理临时目录，确保零僵尸进程与零临时文件残留。
"""

from __future__ import annotations

import base64
import http.server
import json
import os
import platform
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

MAX_HTML_BYTES = 8 * 1024 * 1024
MAX_OUTPUT_BYTES = 20 * 1024 * 1024
MIN_TIMEOUT_SECONDS = 3.0
MAX_TIMEOUT_SECONDS = 30.0
DEFAULT_PORT = int(os.environ.get("RENDERER_PORT", "8090"))
DEFAULT_HOST = os.environ.get("RENDERER_HOST", "0.0.0.0")
MAX_CONCURRENCY = max(1, min(8, int(os.environ.get("RENDERER_MAX_CONCURRENCY", "2"))))

_RENDER_SEMAPHORE = threading.BoundedSemaphore(MAX_CONCURRENCY)


def find_chromium_binary() -> Path:
    """定位受管 Chromium 可执行文件（优先显式路径 -> Linux 容器 /usr/bin/chromium -> 本机 Chrome for Testing）。"""
    env_bin = os.environ.get("RENDERER_CHROMIUM_PATH", "").strip()
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
        raise RuntimeError(f"指定的 RENDERER_CHROMIUM_PATH 不可执行：{env_bin}")

    for fixed in (
        Path("/usr/bin/chromium"),
        Path("/usr/bin/chromium-browser"),
        Path("/usr/bin/google-chrome"),
    ):
        if fixed.is_file() and os.access(fixed, os.X_OK):
            return fixed

    # 兼容开发测试环境（macOS / Linux 本机已有 Playwright Chrome for Testing）
    pw_cache = Path.home() / "Library" / "Caches" / "ms-playwright"
    if pw_cache.is_dir():
        found = sorted(
            pw_cache.glob(
                "chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
            ),
            reverse=True,
        )
        if found:
            return found[0]

    linux_pw = Path.home() / ".cache" / "ms-playwright"
    if linux_pw.is_dir():
        found_linux = sorted(linux_pw.glob("chromium-*/chrome-linux*/chrome"), reverse=True)
        if found_linux:
            return found_linux[0]

    raise RuntimeError("未找到可用的无头 Chromium 渲染引擎")


class _StdlibCdpClient:
    """纯标准库回环 RFC 6455 WebSocket 客户端，仅用于连接本机 127.0.0.1 Chromium CDP。"""

    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        if not (ws_url.startswith("ws://127.0.0.1:") or ws_url.startswith("ws://localhost:")):
            raise RuntimeError("CDP 地址必须为本机回环地址")
        rest = ws_url[len("ws://") :]
        host_port, path = rest.split("/", 1)
        host, port_s = host_port.split(":", 1)
        self._sock = socket.create_connection((host, int(port_s)), timeout=timeout)
        self._sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {host_port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP 握手中断")
            buf += chunk
        header, self._buf = buf.split(b"\r\n\r\n", 1)
        if b"101 " not in header.splitlines()[0]:
            raise RuntimeError("CDP 握手失败")
        self._next_id = 0

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise RuntimeError("CDP 连接已关闭")
            self._buf += chunk
        out = self._buf[:n]
        self._buf = self._buf[n:]
        return out

    def _send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x81])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_message(self) -> tuple[int, bytes]:
        chunks: list[bytes] = []
        first_opcode = 0
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", self._recv_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._recv_exact(8))
            mask = self._recv_exact(4) if masked else b""
            data = self._recv_exact(length)
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == 0x9:  # ping -> pong
                self._sock.sendall(bytes([0x8A, 0x80]) + b"\x00\x00\x00\x00")
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                raise RuntimeError("CDP 会话已关闭")
            if opcode != 0x0:
                first_opcode = opcode
            chunks.append(data)
            if fin:
                return first_opcode, b"".join(chunks)

    def _handle_fetch_pause(self, msg: dict[str, object], blocked: list[str] | None) -> bool:
        if msg.get("method") != "Fetch.requestPaused":
            return False
        params = msg.get("params")
        if not isinstance(params, dict):
            return True
        req = params.get("request")
        req_id = params.get("requestId")
        url = str(req.get("url", "")) if isinstance(req, dict) else ""
        if url == "about:blank" or url.startswith("data:image/") or url.startswith("data:font/"):
            self._send_text(
                json.dumps(
                    {
                        "id": 990000,
                        "method": "Fetch.continueRequest",
                        "params": {"requestId": req_id},
                    }
                )
            )
        else:
            if blocked is not None:
                blocked.append(url)
            self._send_text(
                json.dumps(
                    {
                        "id": 990001,
                        "method": "Fetch.failRequest",
                        "params": {"requestId": req_id, "errorReason": "BlockedByClient"},
                    }
                )
            )
        return True

    def call(
        self,
        method: str,
        params: dict[str, object] | None = None,
        *,
        deadline: float,
        blocked: list[str] | None = None,
    ) -> dict[str, object]:
        self._next_id += 1
        req_id = self._next_id
        self._send_text(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"渲染命令超时：{method}")
            self._sock.settimeout(remaining)
            opcode, data = self._recv_message()
            if opcode != 0x1:
                continue
            msg = json.loads(data.decode("utf-8"))
            if self._handle_fetch_pause(msg, blocked):
                continue
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP 执行失败：{method}")
                res = msg.get("result")
                return res if isinstance(res, dict) else {}

    def drain_events(self, duration: float, *, deadline: float, blocked: list[str] | None = None) -> None:
        end = min(deadline, time.monotonic() + duration)
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            self._sock.settimeout(remaining)
            try:
                opcode, data = self._recv_message()
            except TimeoutError:
                break
            if opcode != 0x1:
                continue
            msg = json.loads(data.decode("utf-8"))
            self._handle_fetch_pause(msg, blocked)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def _validate_csp_present(html_doc: str) -> None:
    lower = html_doc.lower()
    if "content-security-policy" not in lower or "default-src 'none'" not in lower or "script-src 'none'" not in lower:
        raise ValueError("渲染文档缺少强制离线 CSP 声明（default-src 'none' 与 script-src 'none'）")


def render_isolated_chromium(
    *,
    html_doc: str,
    mode: str,
    width: int = 960,
    height: int = 540,
    device_scale_factor: float = 2.0,
    landscape: bool = False,
    timeout_seconds: float = 25.0,
    chromium_path: Path | None = None,
) -> bytes:
    """拉起独立无外网临时 Chromium 进程渲染 PNG 或 PDF，严格三层防 SSRF 与进程组强杀清理。"""
    if mode not in {"png", "pdf"}:
        raise ValueError(f"不支持的渲染模式：{mode}")
    raw_bytes_len = len(html_doc.encode("utf-8"))
    if raw_bytes_len == 0 or raw_bytes_len > MAX_HTML_BYTES:
        raise ValueError(f"渲染 HTML 体积超限（上限 {MAX_HTML_BYTES} 字节）")
    _validate_csp_present(html_doc)

    clamped_w = max(320, min(2400, int(width)))
    clamped_h = max(200, min(2400, int(height)))
    clamped_dpr = max(1.0, min(2.0, float(device_scale_factor)))
    clamped_timeout = max(MIN_TIMEOUT_SECONDS, min(MAX_TIMEOUT_SECONDS, float(timeout_seconds)))
    binary = chromium_path or find_chromium_binary()

    acquired = _RENDER_SEMAPHORE.acquire(timeout=min(10.0, clamped_timeout))
    if not acquired:
        raise TimeoutError("渲染服务并发槽位已满，请稍后重试")

    user_data_dir = Path(tempfile.mkdtemp(prefix="zghmvp-render-"))
    proc: subprocess.Popen[bytes] | None = None
    deadline = time.monotonic() + clamped_timeout
    blocked_urls: list[str] = []
    try:
        cmd = [
            str(binary),
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-component-update",
            "--disable-domain-reliability",
            "--metrics-recording-only",
            "--mute-audio",
            "--disable-dev-shm-usage",
            "--use-mock-keychain",
            "--password-store=basic",
            "--proxy-server=http://127.0.0.1:1",
            "--proxy-bypass-list=<-loopback>",
            "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=0",
            f"--user-data-dir={user_data_dir}",
            "about:blank",
        ]
        # Linux 无特权只读容器（cap_drop: ALL + no-new-privileges）禁用 userns，容器本身提供隔离边界
        if platform.system() == "Linux":
            cmd.insert(2, "--no-sandbox")

        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() not in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
        }
        clean_env["HOME"] = str(user_data_dir)
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=clean_env,
        )

        port_file = user_data_dir / "DevToolsActivePort"
        while not port_file.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("隔离渲染浏览器启动超时")
            if proc.poll() is not None:
                raise RuntimeError("隔离渲染浏览器异常退出")
            time.sleep(0.04)

        port_lines = port_file.read_text(encoding="utf-8").splitlines()
        cdp_port = int(port_lines[0].strip())

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        rem_open = max(1.0, deadline - time.monotonic())
        with opener.open(f"http://127.0.0.1:{cdp_port}/json/list", timeout=rem_open) as resp:
            targets = json.loads(resp.read().decode("utf-8"))
        page_ws = next(t["webSocketDebuggerUrl"] for t in targets if t.get("type") == "page")

        client = _StdlibCdpClient(page_ws, timeout=max(1.0, deadline - time.monotonic()))
        try:
            client.call("Page.enable", deadline=deadline, blocked=blocked_urls)
            client.call(
                "Emulation.setScriptExecutionDisabled",
                {"value": True},
                deadline=deadline,
                blocked=blocked_urls,
            )
            client.call(
                "Fetch.enable",
                {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]},
                deadline=deadline,
                blocked=blocked_urls,
            )
            client.call(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": clamped_w,
                    "height": clamped_h,
                    "deviceScaleFactor": clamped_dpr,
                    "mobile": False,
                },
                deadline=deadline,
                blocked=blocked_urls,
            )
            tree = client.call("Page.getFrameTree", deadline=deadline, blocked=blocked_urls)
            frame_tree = tree.get("frameTree")
            frame_obj = frame_tree.get("frame") if isinstance(frame_tree, dict) else None
            frame_id = str(frame_obj["id"]) if isinstance(frame_obj, dict) else ""
            client.call(
                "Page.setDocumentContent",
                {"frameId": frame_id, "html": html_doc},
                deadline=deadline,
                blocked=blocked_urls,
            )
            client.drain_events(0.25, deadline=deadline, blocked=blocked_urls)

            if mode == "png":
                res = client.call(
                    "Page.captureScreenshot",
                    {
                        "format": "png",
                        "clip": {"x": 0, "y": 0, "width": clamped_w, "height": clamped_h, "scale": 1},
                    },
                    deadline=deadline,
                    blocked=blocked_urls,
                )
            else:
                res = client.call(
                    "Page.printToPDF",
                    {
                        "printBackground": True,
                        "preferCSSPageSize": True,
                        "landscape": bool(landscape),
                        "marginTop": 0.4,
                        "marginBottom": 0.45,
                        "marginLeft": 0.35,
                        "marginRight": 0.35,
                    },
                    deadline=deadline,
                    blocked=blocked_urls,
                )
            raw_out = base64.b64decode(str(res.get("data", "")))
        finally:
            client.close()

        if len(raw_out) > MAX_OUTPUT_BYTES:
            raise ValueError("渲染产物超过最大字节限制")
        if mode == "png" and not raw_out.startswith(b"\x89PNG\r\n\x1a\n"):
            raise RuntimeError("PNG 渲染输出格式异常")
        if mode == "pdf" and not raw_out.startswith(b"%PDF-"):
            raise RuntimeError("PDF 渲染输出格式异常")
        return raw_out
    finally:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError, PermissionError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        shutil.rmtree(user_data_dir, ignore_errors=True)
        _RENDER_SEMAPHORE.release()


class RendererHTTPRequestHandler(http.server.BaseHTTPRequestHandler):
    """独立隔离渲染 Sidecar HTTP 处理器（仅允许 /health、/render/png、/render/pdf）。"""

    protocol_version = "HTTP/1.1"

    def _send_json(self, status: int, body: dict[str, object]) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path == "/health":
            try:
                find_chromium_binary()
            except RuntimeError as exc:
                self._send_json(503, {"status": "unavailable", "detail": str(exc)})
                return
            self._send_json(200, {"status": "ok"})
            return
        self._send_json(404, {"detail": "not_found"})

    def do_POST(self) -> None:
        if self.path not in {"/render/png", "/render/pdf"}:
            self._send_json(404, {"detail": "not_found"})
            return
        mode = "png" if self.path == "/render/png" else "pdf"
        content_len_raw = self.headers.get("Content-Length", "0")
        try:
            content_len = int(content_len_raw)
        except ValueError:
            self._send_json(400, {"detail": "invalid_content_length"})
            return
        if content_len <= 0 or content_len > MAX_HTML_BYTES + 65536:
            self._send_json(413, {"detail": "payload_too_large"})
            return
        raw_body = self.rfile.read(content_len)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except UnicodeDecodeError, json.JSONDecodeError:
            self._send_json(400, {"detail": "invalid_json"})
            return
        if not isinstance(payload, dict) or not isinstance(payload.get("html"), str):
            self._send_json(400, {"detail": "missing_html"})
            return

        try:
            rendered = render_isolated_chromium(
                html_doc=payload["html"],
                mode=mode,
                width=int(payload.get("width", 960)),
                height=int(payload.get("height", 540)),
                device_scale_factor=float(payload.get("device_scale_factor", 2.0)),
                landscape=bool(payload.get("landscape", False)),
                timeout_seconds=float(payload.get("timeout_seconds", 25.0)),
            )
        except ValueError as exc:
            self._send_json(400, {"detail": str(exc)})
            return
        except TimeoutError as exc:
            self._send_json(504, {"detail": str(exc)})
            return
        except RuntimeError as exc:
            self._send_json(502, {"detail": str(exc)})
            return

        mime = "image/png" if mode == "png" else "application/pdf"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(rendered)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(rendered)

    def log_message(self, format: str, *args: object) -> None:
        return


def create_renderer_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> http.server.ThreadingHTTPServer:
    return http.server.ThreadingHTTPServer((host, port), RendererHTTPRequestHandler)


def main() -> int:
    server = create_renderer_server()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
