"""独立隔离无外网 Chromium 渲染客户端（BL-030 / ADR 0025）。

不注册为 AI 工具：本模块仅作为后端导出服务调用隔离 PNG/PDF 渲染能力的内部桥接层。
强制边界：
1. 生产环境（APP_ENV=production）一律调用独立无外网只读 Sidecar（RENDERER_SERVICE_URL），
   严禁在 web / worker 业务进程内直接拉起 Chromium，缺失配置立即 Fail-Fast 拒绝；
2. 仅开发/测试环境在未配置 RENDERER_SERVICE_URL 时，允许按同等四层安全隔离（CSP + CDP 禁脚本 +
   CDP Fetch 拦截一切外部 URL + 死代理阻断直连与回环 + 独立进程组 SIGKILL）拉起本机临时 Chrome 子进程；
3. 严控输入 HTML 上限（8 MiB）、输出字节上限（20 MiB）、渲染并发信号量与硬超时（最长 30s）。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import platform
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Final, Literal

import httpx2 as httpx

from app.core.errors import AppError, ErrorCode
from app.core.settings import AppEnv, Settings

MAX_RENDER_HTML_BYTES: Final[int] = 8 * 1024 * 1024
MAX_RENDER_OUTPUT_BYTES: Final[int] = 20 * 1024 * 1024
DEFAULT_RENDER_TIMEOUT_SECONDS: Final[float] = 25.0
MAX_RENDER_TIMEOUT_SECONDS: Final[float] = 30.0
_LOCAL_RENDER_SEMAPHORE = threading.BoundedSemaphore(2)


def validate_offline_render_html(html_doc: str) -> None:
    """强制校验待渲染 HTML 字节上限与严格离线 CSP，防止绕过调用。"""
    raw_len = len(html_doc.encode("utf-8"))
    if raw_len == 0 or raw_len > MAX_RENDER_HTML_BYTES:
        raise AppError(
            ErrorCode.ANALYSIS_LIMIT,
            f"导出渲染文档体积超过上限（上限 {MAX_RENDER_HTML_BYTES // (1024 * 1024)} MB）",
            detail={"reason": "render_html_too_large"},
        )
    lower = html_doc.lower()
    if "content-security-policy" not in lower or "default-src 'none'" not in lower or "script-src 'none'" not in lower:
        raise AppError(
            ErrorCode.ANALYSIS_ISOLATION,
            "导出渲染文档缺少强制离线安全策略，已拒绝渲染",
            detail={"reason": "render_csp_missing"},
        )


def _find_dev_chromium_binary() -> Path:
    env_bin = os.environ.get("RENDERER_CHROMIUM_PATH", "").strip()
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
        raise AppError(
            ErrorCode.ANALYSIS_ISOLATION,
            "指定的开发渲染浏览器路径不可执行",
            detail={"reason": "renderer_binary_invalid"},
        )

    for fixed in (Path("/usr/bin/chromium"), Path("/usr/bin/chromium-browser"), Path("/usr/bin/google-chrome")):
        if fixed.is_file() and os.access(fixed, os.X_OK):
            return fixed

    pw_mac = Path.home() / "Library" / "Caches" / "ms-playwright"
    if pw_mac.is_dir():
        found = sorted(
            pw_mac.glob(
                "chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
            ),
            reverse=True,
        )
        if found:
            return found[0]

    pw_linux = Path.home() / ".cache" / "ms-playwright"
    if pw_linux.is_dir():
        found_linux = sorted(pw_linux.glob("chromium-*/chrome-linux*/chrome"), reverse=True)
        if found_linux:
            return found_linux[0]

    raise AppError(
        ErrorCode.ANALYSIS_ISOLATION,
        "当前环境未配置独立渲染服务 RENDERER_SERVICE_URL，且未检测到本机无头 Chromium",
        detail={"reason": "renderer_unavailable"},
    )


class _LoopbackCdpClient:
    """纯标准库回环 CDP WebSocket 客户端（仅限本机 127.0.0.1 临时渲染子进程）。"""

    def __init__(self, ws_url: str, timeout: float) -> None:
        if not (ws_url.startswith("ws://127.0.0.1:") or ws_url.startswith("ws://localhost:")):
            raise AppError(ErrorCode.ANALYSIS_ISOLATION, "渲染调试通道仅允许本机回环连接")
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
                raise RuntimeError("CDP 连接提前断开")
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
            if opcode == 0x9:
                self._sock.sendall(bytes([0x8A, 0x80]) + b"\x00\x00\x00\x00")
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                raise RuntimeError("CDP 连接已关闭")
            if opcode != 0x0:
                first_opcode = opcode
            chunks.append(data)
            if fin:
                return first_opcode, b"".join(chunks)

    def _handle_fetch_pause(self, msg: dict[str, object]) -> bool:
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

    def call(self, method: str, params: dict[str, object] | None = None, *, deadline: float) -> dict[str, object]:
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
            if self._handle_fetch_pause(msg):
                continue
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP 执行失败：{method}")
                res = msg.get("result")
                return res if isinstance(res, dict) else {}

    def drain(self, duration: float, *, deadline: float) -> None:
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
            self._handle_fetch_pause(msg)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.close()


def _render_dev_local_chromium_sync(
    *,
    html_doc: str,
    mode: Literal["png", "pdf"],
    width: int,
    height: int,
    device_scale_factor: float,
    landscape: bool,
    timeout_seconds: float,
) -> bytes:
    """开发/测试环境本机临时无头 Chrome 渲染（与独立 renderer Sidecar 等效的四层防 SSRF 隔离）。"""
    binary = _find_dev_chromium_binary()
    acquired = _LOCAL_RENDER_SEMAPHORE.acquire(timeout=min(10.0, timeout_seconds))
    if not acquired:
        raise AppError(
            ErrorCode.ANALYSIS_TENANT_BUSY,
            "当前渲染任务繁忙，请稍后重试",
            detail={"reason": "renderer_busy"},
        )

    user_data_dir = Path(tempfile.mkdtemp(prefix="zghmvp-dev-render-"))
    proc: subprocess.Popen[bytes] | None = None
    deadline = time.monotonic() + timeout_seconds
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
                raise TimeoutError("渲染浏览器启动超时")
            if proc.poll() is not None:
                raise RuntimeError("渲染浏览器启动异常退出")
            time.sleep(0.04)

        cdp_port = int(port_file.read_text(encoding="utf-8").splitlines()[0].strip())
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{cdp_port}/json/list", timeout=max(1.0, deadline - time.monotonic())) as r:
            targets = json.loads(r.read().decode("utf-8"))
        page_ws = next(t["webSocketDebuggerUrl"] for t in targets if t.get("type") == "page")

        client = _LoopbackCdpClient(page_ws, timeout=max(1.0, deadline - time.monotonic()))
        try:
            client.call("Page.enable", deadline=deadline)
            client.call("Emulation.setScriptExecutionDisabled", {"value": True}, deadline=deadline)
            client.call(
                "Fetch.enable",
                {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]},
                deadline=deadline,
            )
            client.call(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": width,
                    "height": height,
                    "deviceScaleFactor": device_scale_factor,
                    "mobile": False,
                },
                deadline=deadline,
            )
            tree = client.call("Page.getFrameTree", deadline=deadline)
            frame_tree = tree.get("frameTree")
            frame_obj = frame_tree.get("frame") if isinstance(frame_tree, dict) else None
            frame_id = str(frame_obj["id"]) if isinstance(frame_obj, dict) else ""
            client.call("Page.setDocumentContent", {"frameId": frame_id, "html": html_doc}, deadline=deadline)
            client.drain(0.25, deadline=deadline)
            if mode == "png":
                res = client.call(
                    "Page.captureScreenshot",
                    {"format": "png", "clip": {"x": 0, "y": 0, "width": width, "height": height, "scale": 1}},
                    deadline=deadline,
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
                )
            return base64.b64decode(str(res.get("data", "")))
        finally:
            client.close()
    except TimeoutError as exc:
        raise AppError(
            ErrorCode.ANALYSIS_TIMEOUT,
            "导出渲染超时，请缩小内容规模或稍后重试",
            detail={"reason": "render_timeout"},
        ) from exc
    except AppError:
        raise
    except Exception as exc:
        raise AppError(
            ErrorCode.ANALYSIS_ISOLATION,
            "离线渲染执行失败，请联系管理员检查渲染环境",
            detail={"reason": "render_failed", "error_type": type(exc).__name__},
        ) from exc
    finally:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError, PermissionError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        shutil.rmtree(user_data_dir, ignore_errors=True)
        _LOCAL_RENDER_SEMAPHORE.release()


def _validate_rendered_bytes(raw: bytes, *, mode: Literal["png", "pdf"]) -> bytes:
    if len(raw) > MAX_RENDER_OUTPUT_BYTES:
        raise AppError(
            ErrorCode.ANALYSIS_LIMIT,
            "渲染导出文件超过最大体积限制",
            detail={"reason": "render_output_too_large"},
        )
    if mode == "png" and not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise AppError(
            ErrorCode.ANALYSIS_ISOLATION,
            "PNG 渲染产物格式校验失败",
            detail={"reason": "invalid_png_output"},
        )
    if mode == "pdf" and not raw.startswith(b"%PDF-"):
        raise AppError(
            ErrorCode.ANALYSIS_ISOLATION,
            "PDF 渲染产物格式校验失败",
            detail={"reason": "invalid_pdf_output"},
        )
    return raw


async def render_html_via_isolated_renderer(
    *,
    html_doc: str,
    mode: Literal["png", "pdf"],
    settings: Settings | None,
    width: int = 960,
    height: int = 540,
    device_scale_factor: float = 2.0,
    landscape: bool = False,
    timeout_seconds: float = DEFAULT_RENDER_TIMEOUT_SECONDS,
) -> bytes:
    """将严格离线 CSP HTML 交由独立隔离渲染服务渲染为 PNG 或 PDF。

    - 生产环境（AppEnv.PRODUCTION）强制要求配置 settings.renderer_service_url（独立只读 Sidecar），
      严禁在业务进程内启动浏览器；
    - 开发/测试环境优先调用 settings.renderer_service_url，未配置时使用本机临时隔离 Chrome 子进程。
    """
    validate_offline_render_html(html_doc)
    clamped_w = max(320, min(2400, int(width)))
    clamped_h = max(200, min(2400, int(height)))
    clamped_dpr = max(1.0, min(2.0, float(device_scale_factor)))
    clamped_timeout = max(3.0, min(MAX_RENDER_TIMEOUT_SECONDS, float(timeout_seconds)))

    renderer_url = settings.renderer_service_url if settings is not None else None
    app_env = settings.app_env if settings is not None else AppEnv.TEST

    if renderer_url:
        endpoint = f"{renderer_url.rstrip('/')}/render/{mode}"
        body = {
            "html": html_doc,
            "width": clamped_w,
            "height": clamped_h,
            "device_scale_factor": clamped_dpr,
            "landscape": bool(landscape),
            "timeout_seconds": clamped_timeout,
        }
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(clamped_timeout + 5.0, connect=5.0),
                trust_env=False,
                follow_redirects=False,
            ) as client:
                resp = await client.post(endpoint, json=body)
        except httpx.TimeoutException as exc:
            raise AppError(
                ErrorCode.ANALYSIS_TIMEOUT,
                "隔离渲染服务响应超时，请稍后重试",
                detail={"reason": "renderer_sidecar_timeout"},
            ) from exc
        except httpx.HTTPError as exc:
            raise AppError(
                ErrorCode.ANALYSIS_ISOLATION,
                "无法连接独立隔离渲染服务，请联系管理员检查 renderer 容器状态",
                detail={"reason": "renderer_sidecar_unreachable"},
            ) from exc

        if resp.status_code == 504:
            raise AppError(
                ErrorCode.ANALYSIS_TIMEOUT,
                "隔离渲染任务超时，请缩小导出规模后重试",
                detail={"reason": "renderer_sidecar_timeout"},
            )
        if resp.status_code == 503:
            raise AppError(
                ErrorCode.ANALYSIS_TENANT_BUSY,
                "隔离渲染服务并发已满，请稍后重试",
                detail={"reason": "renderer_sidecar_busy"},
            )
        if resp.status_code == 413:
            raise AppError(
                ErrorCode.ANALYSIS_LIMIT,
                "导出渲染内容体积超限",
                detail={"reason": "render_html_too_large"},
            )
        if resp.status_code != 200:
            raise AppError(
                ErrorCode.ANALYSIS_ISOLATION,
                "隔离渲染服务返回异常状态",
                detail={"reason": "renderer_sidecar_error", "status_code": resp.status_code},
            )
        return _validate_rendered_bytes(resp.content, mode=mode)

    if app_env is AppEnv.PRODUCTION:
        raise AppError(
            ErrorCode.ANALYSIS_ISOLATION,
            "生产环境必须配置独立只读渲染服务 RENDERER_SERVICE_URL，已拒绝在业务进程内启动浏览器渲染",
            detail={"reason": "production_renderer_service_required"},
        )

    raw = await asyncio.to_thread(
        _render_dev_local_chromium_sync,
        html_doc=html_doc,
        mode=mode,
        width=clamped_w,
        height=clamped_h,
        device_scale_factor=clamped_dpr,
        landscape=landscape,
        timeout_seconds=clamped_timeout,
    )
    return _validate_rendered_bytes(raw, mode=mode)


__all__ = [
    "DEFAULT_RENDER_TIMEOUT_SECONDS",
    "MAX_RENDER_HTML_BYTES",
    "MAX_RENDER_OUTPUT_BYTES",
    "render_html_via_isolated_renderer",
    "validate_offline_render_html",
]
