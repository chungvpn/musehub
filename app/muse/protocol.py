"""Minimal muse.ai direct-protocol client (HTTPS bootstrap + Noise tunnel).

Protocol derived from the open-source work of nikships/muse-cli (MIT,
Copyright (c) 2026 Nik Ships) and TriTue2011/muse2api (MIT). The transport,
framing and route table follow theirs; this module is a trimmed, typed rewrite
with clearer errors and an injectable transport so it can be tested without a
live account.

Flow:
  1. HTTPS with the account cookies (Chrome TLS fingerprint):
        POST /api/auth/check   -> access_token
        GET  /api/session      -> vm_id (personal VM)
        POST /api/hatch/token  -> short-lived hatch token
  2. wss://hatch.metaaivm.com/v1/noise?vm_id=..&auth_token=..&app_id=hatch-web
     Noise_XX_25519_AESGCM_SHA256 (empty payloads both ways).
  3. Protobuf envelopes carrying HTTP-like requests to the VM.
"""

from __future__ import annotations

import json
import os
import re
import struct
import threading
import time
import urllib.parse
import uuid

from .errors import (
    MuseAuthError,
    MuseError,
    MuseGatewayError,
    MuseTimeoutError,
    MuseTransportError,
    MuseUnavailableError,
)
from .proto import (
    ApplicationRequest,
    NoiseTransportFrame,
    SERVICE_IDS,
    ServiceFrame,
    ServiceRequest,
    ServiceResponse,
)

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36")
GATEWAY_HOST = "hatch.metaaivm.com"
HATCH_APP_ID = "hatch-web"
RETRYABLE_UPGRADE = (502, 503, 504)
DEFAULT_TIMEOUT = 30.0

# Only the routes this project uses. Paths are what the web client calls; the
# session routes also accept the older "/api/session/..." prefix.
ROUTES: dict[str, dict] = {
    "chat.history": {"http": "GET", "path": "/chat/history"},
    "chat.stream": {"http": "POST", "path": "/chat/stream"},
    "chat.cancel": {"http": "POST", "path": "/chat/cancel"},
    "chat.mark_seen": {"http": "POST", "path": "/api/chat/{thread_id}/seen"},
    "session.start": {"http": "POST", "path": "/session/start"},
    "session.rename": {"http": "POST", "path": "/session/rename"},
    "session.list": {"http": "GET", "path": "/api/session/list"},
    "node.list": {"http": "POST", "path": "/api/nodes/list"},
    "vm.health": {"http": "GET", "path": "/health"},
    # Workspace files. /fs/write is verified against the web client by
    # minhquan130599/MuseAI-API (data_base64 + overwrite/append/create_parent).
    "fs.write": {"http": "POST", "path": "/fs/write"},
    "fs.stat": {"http": "POST", "path": "/fs/stat"},
    "fs.delete": {"http": "POST", "path": "/fs/delete"},
    "fs.rename": {"http": "POST", "path": "/fs/rename"},
}

# Agent output is served from raw paths on the VM. These are not in the route
# table; muse-cli's Gateway.download_file() sends the raw path the same way.
MEDIA_RAW_PATH = "/media/raw/"


def media_path(ref: str | dict) -> str:
    """Map a sandbox:// path, media URL or resource dict to /media/raw/..."""
    if isinstance(ref, dict):
        ref = ((ref.get("variants") or {}).get("original")
               or ref.get("path") or ref.get("url") or "")
    value = str(ref or "").strip()
    if value.startswith("sandbox://"):
        rel = value[len("sandbox://"):]
    elif value.startswith(("https://", "http://")):
        rel = urllib.parse.urlsplit(value).path
    else:
        rel = value
    rel = rel.lstrip("/")
    if rel.startswith("media/raw/"):
        rel = rel[len("media/raw/"):]
    rel = urllib.parse.unquote(rel)
    if not rel or ".." in rel.split("/"):
        raise MuseError(f"不正確的 VM 檔案路徑：{value[:80]}")
    return MEDIA_RAW_PATH + urllib.parse.quote(rel, safe="/")


def _headers(cookies: str, access_token: str | None = None) -> dict:
    h = {
        "User-Agent": UA,
        "Referer": "https://muse.ai/",
        "Origin": "https://muse.ai",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Cookie": cookies,
    }
    if access_token:
        h["Authorization"] = f"Bearer {access_token}"
    return h


def _http():
    try:
        from curl_cffi import requests as rq
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise MuseError("伺服器缺少 curl_cffi，無法連線 muse.ai。") from exc
    return rq


def fetch_session_info(cookies: str) -> dict:
    rq = _http()
    try:
        r = rq.get("https://muse.ai/api/session", headers=_headers(cookies),
                   impersonate="chrome", timeout=25)
    except Exception as exc:  # network layer
        raise MuseUnavailableError(f"連線 muse.ai 失敗：{exc}") from exc
    if r.status_code in (401, 403):
        raise MuseAuthError("Muse Cookie 已失效或被拒絕（/api/session 回應 "
                            f"{r.status_code}）。請重新登入 muse.ai 並貼上新的 Cookie。")
    if r.status_code != 200:
        raise MuseUnavailableError(f"muse.ai /api/session 回應 {r.status_code}，請稍後重試。")
    try:
        info = r.json()
    except ValueError as exc:
        raise MuseUnavailableError("muse.ai /api/session 回應不是 JSON，請稍後重試。") from exc
    if not isinstance(info, dict) or not info.get("vm_id"):
        raise MuseUnavailableError(
            "Muse 的個人 VM 目前不可用（可能正在重新啟動），請稍後再試。"
            f"（{json.dumps(info, ensure_ascii=False)[:160]}）")
    return info


def fetch_access_token(cookies: str) -> str:
    rq = _http()
    try:
        r = rq.post("https://muse.ai/api/auth/check", headers=_headers(cookies),
                    data=b"", impersonate="chrome", timeout=25)
    except Exception as exc:
        raise MuseUnavailableError(f"連線 muse.ai 失敗：{exc}") from exc
    if r.status_code in (401, 403):
        raise MuseAuthError("Muse Cookie 已失效（auth/check 回應 "
                            f"{r.status_code}）。請重新登入 muse.ai 並貼上新的 Cookie。")
    if r.status_code != 200:
        raise MuseUnavailableError(f"muse.ai auth/check 回應 {r.status_code}，請稍後重試。")
    try:
        token = r.json()["access_token"]
    except (ValueError, KeyError, TypeError) as exc:
        raise MuseAuthError("auth/check 沒有回傳 access_token，Cookie 可能不完整。") from exc
    if not isinstance(token, str) or not token:
        raise MuseAuthError("auth/check 回傳的 access_token 為空。")
    return token


def fetch_hatch_token(cookies: str, access_token: str, vm_id: str) -> str:
    rq = _http()
    try:
        r = rq.post("https://muse.ai/api/hatch/token",
                    headers=_headers(cookies, access_token),
                    json={"vmAddress": f"wss://{vm_id}.metaaivm.com/", "vmName": vm_id},
                    impersonate="chrome", timeout=25)
    except Exception as exc:
        raise MuseUnavailableError(f"取得 Muse 通道權杖失敗：{exc}") from exc
    if r.status_code in (401, 403):
        raise MuseAuthError("Muse Cookie 已過期（hatch/token 回應 "
                            f"{r.status_code}）。請重新貼上 Cookie。")
    if r.status_code != 200:
        raise MuseUnavailableError(f"muse.ai hatch/token 回應 {r.status_code}，請稍後重試。")
    try:
        token = r.json()["token"]
    except (ValueError, KeyError, TypeError) as exc:
        raise MuseAuthError("hatch/token 沒有回傳 token。") from exc
    if not isinstance(token, str) or not token:
        raise MuseAuthError("hatch/token 回傳的 token 為空。")
    return token


def wake_vm(cookies: str, access_token: str, vm_id: str) -> None:
    rq = _http()
    try:
        rq.post("https://muse.ai/api/hatch/vm/wake", headers=_headers(cookies, access_token),
                json={"vm_id": vm_id, "retry_count": 0}, impersonate="chrome", timeout=15)
    except Exception:  # best effort; the retry loop decides
        pass


class WebSocketTransport:
    """curl_cffi WebSocket with a Chrome TLS fingerprint."""

    def __init__(self, url: str, timeout: float = 25.0):
        from curl_cffi import CurlECode, CurlOpt
        from curl_cffi.requests import WebSocket
        from curl_cffi.requests.exceptions import CurlError

        status = {"code": None}

        def header_line(line: bytes) -> int:
            m = re.match(rb"HTTP/\S+ (\d{3})(?:\s|$)", line)
            if m:
                status["code"] = int(m.group(1))
            return len(line)

        self.ws = WebSocket()
        try:
            self.ws.connect(url, impersonate="chrome", timeout=timeout, verify=True,
                            curl_options={CurlOpt.HEADERFUNCTION: header_line})
        except CurlError as exc:
            code = status["code"]
            if code in RETRYABLE_UPGRADE:
                raise MuseUnavailableError(
                    f"Muse 的通道暫時無法連上（HTTP {code}），VM 可能正在喚醒，請稍後重試。") from None
            if isinstance(exc, Exception) and "timeout" in type(exc).__name__.lower():
                raise MuseTimeoutError("連線 Muse 通道逾時。") from None
            if code and code >= 300:
                raise MuseGatewayError(f"Muse 通道拒絕連線（HTTP {code}）。", status=code) from None
            # Never echo the curl error: the URL carries the hatch token.
            raise MuseUnavailableError("無法開啟 Muse 通道連線。") from None
        except Exception as exc:  # timeout etc.
            name = type(exc).__name__.lower()
            if "timeout" in name:
                raise MuseTimeoutError("連線 Muse 通道逾時。") from None
            raise MuseUnavailableError(f"無法開啟 Muse 通道連線（{type(exc).__name__}）。") from None

    def send_bytes(self, data: bytes, timeout: float | None = 20.0) -> None:
        try:
            self.ws.send_bytes(data, timeout=timeout)
        except Exception as exc:  # CurlError(43/55), WebSocketClosed, WebSocketError
            if "timeout" in type(exc).__name__.lower():
                raise MuseTimeoutError("傳送資料到 Muse 通道逾時。") from None
            # Never echo the curl message: the wss URL carries the hatch token.
            raise MuseTransportError(
                "與 Muse 的通道連線已中斷，正在重新連線。", stage="send") from None

    def recv(self, timeout: float | None = None) -> tuple[bytes, int]:
        try:
            data, flags = self.ws.recv(timeout=timeout)
        except Exception as exc:  # WebSocketClosed, CurlError(56), ...
            if "timeout" in type(exc).__name__.lower():
                raise  # _read_frame turns this into MuseTimeoutError
            raise MuseTransportError(
                "與 Muse 的通道連線已中斷，正在重新連線。", stage="recv") from None
        flags = int(flags or 0)
        if flags & 0x08:  # a WebSocket CLOSE frame from the VM
            raise MuseTransportError("Muse 已關閉通道連線，正在重新連線。", stage="recv")
        return bytes(data), flags

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


class Gateway:
    """One authenticated Noise tunnel to one account's personal VM.

    Blocking by design (run it in a worker thread). Only one consumer may read
    frames at a time; callers serialise per account.
    """

    def __init__(self, cookies: str, *, vm_id: str | None = None,
                 access_token: str | None = None, hatch_token: str | None = None,
                 transport_factory=None, handshake_timeout: float = 25.0):
        self.cookies = cookies
        self.vm_id = vm_id
        if transport_factory is None:
            if not self.vm_id:
                self.vm_id = fetch_session_info(cookies)["vm_id"]
            access_token = access_token or fetch_access_token(cookies)
            hatch_token = hatch_token or fetch_hatch_token(cookies, access_token, self.vm_id)
            transport_factory = self._connect_transport
            self._wake = lambda: wake_vm(cookies, access_token, self.vm_id)
        else:
            self._wake = None
        self.access_token = access_token

        url = (f"wss://{GATEWAY_HOST}/v1/noise?vm_id={self.vm_id}"
               f"&auth_token={urllib.parse.quote(hatch_token or '', safe='')}"
               f"&app_id={HATCH_APP_ID}")
        self.ws = self._open_transport(transport_factory, url, handshake_timeout)
        try:
            self._handshake(handshake_timeout)
        except BaseException:
            self.close()
            raise
        self.stream = 1
        self._send_lock = threading.Lock()
        self._recv_lock = threading.Lock()
        self._chunks: dict[int, dict[int, bytes]] = {}

    def _connect_transport(self, url: str, timeout: float):
        return WebSocketTransport(url, timeout=timeout)

    def _open_transport(self, factory, url: str, timeout: float):
        delays = (2, 3, None)
        last: MuseError | None = None
        deadline = time.monotonic() + max(timeout, 5)
        woke = False
        for delay in delays:
            try:
                return factory(url, max(3.0, deadline - time.monotonic()))
            except MuseUnavailableError as exc:
                last = exc
                if delay is None:
                    break
                if not woke and self._wake:
                    woke = True
                    self._wake()
                time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
        raise last or MuseUnavailableError("無法連上 Muse 通道。")

    def _handshake(self, timeout: float) -> None:
        try:
            from noise.connection import Keypair, NoiseConnection
        except ImportError as exc:  # pragma: no cover
            raise MuseError("伺服器缺少 noiseprotocol，無法建立加密通道。") from exc
        from curl_cffi.requests.websockets import WebSocketTimeout
        try:
            noise = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
            noise.set_as_initiator()
            noise.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
            noise.start_handshake()
            self.ws.send_bytes(bytes(noise.write_message(b"")), timeout=timeout)
            m2, _flags = self.ws.recv(timeout=timeout)
            noise.read_message(bytes(m2))
            self.ws.send_bytes(bytes(noise.write_message(b"")), timeout=timeout)
            if not noise.handshake_finished:
                raise MuseGatewayError("Noise 握手未完成。")
        except (WebSocketTimeout, TimeoutError) as exc:
            raise MuseTimeoutError("Muse 通道握手逾時。") from exc
        except MuseError:
            raise
        except Exception as exc:
            raise MuseGatewayError(f"Noise 握手失敗（{type(exc).__name__}）。") from exc
        self.noise = noise

    # -- framing -----------------------------------------------------------
    def _send_envelope(self, service_id: int, frame_bytes: bytes) -> None:
        outer = ServiceRequest(service=service_id, payload=frame_bytes)
        payload = outer.SerializeToString()
        # One Noise message is at most 65535 bytes; a chat.stream body carrying
        # an inline base64 image is far larger, so split it the same way the
        # web client does (NoiseTransportFrame total_chunks/index).
        chunk_size = 60_000
        total = max(1, (len(payload) + chunk_size - 1) // chunk_size)
        if total > 256:
            raise MuseError("附件太大，超過 Muse 通道可傳送的單次上限。")
        chunk_id = struct.unpack("<q", os.urandom(8))[0]
        with self._send_lock:
            for index in range(total):
                part = payload[index * chunk_size:(index + 1) * chunk_size]
                fr = NoiseTransportFrame(chunk_id=chunk_id, chunk_index=index,
                                         total_chunks=total, payload=part)
                try:
                    self.ws.send_bytes(bytes(self.noise.encrypt(fr.SerializeToString())))
                except MuseError:
                    raise
                except Exception as exc:
                    if "timeout" in type(exc).__name__.lower():
                        raise MuseTimeoutError("傳送資料到 Muse 通道逾時。") from None
                    # The VM already reset the socket (libcurl only reports it
                    # here). Chunks sent before this point are dropped with the
                    # tunnel, so the whole request can be sent again on a new
                    # connection.
                    raise MuseTransportError(
                        "與 Muse 的通道連線已中斷，正在重新連線。", stage="send") from None

    def _read_frame(self, deadline: float | None = None) -> ServiceFrame:
        with self._recv_lock:
            while True:
                remaining = None
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise MuseTimeoutError("等待 Muse 回應逾時。")
                try:
                    data, _flags = self.ws.recv(timeout=remaining)
                except MuseTransportError:
                    raise
                except Exception as exc:
                    if "timeout" in type(exc).__name__.lower():
                        raise MuseTimeoutError("等待 Muse 回應逾時。") from None
                    raise MuseTransportError(
                        "與 Muse 的通道連線已中斷，正在重新連線。", stage="recv") from None
                if int(_flags or 0) & 0x08:  # the VM sent a WebSocket CLOSE frame
                    raise MuseTransportError(
                        "Muse 已關閉通道連線，正在重新連線。", stage="recv")
                try:
                    plain = bytes(self.noise.decrypt(bytes(data)))
                    ntf = NoiseTransportFrame()
                    ntf.ParseFromString(plain)
                except Exception as exc:
                    raise MuseGatewayError(f"Muse 通道封包解密失敗（{type(exc).__name__}）。") from exc

                payload = bytes(ntf.payload)
                total = int(ntf.total_chunks or 1)
                if total <= 1:
                    break
                parts = self._chunks.setdefault(int(ntf.chunk_id), {})
                parts[int(ntf.chunk_index)] = payload
                if all(i in parts for i in range(total)):
                    del self._chunks[int(ntf.chunk_id)]
                    payload = b"".join(parts[i] for i in range(total))
                    break

        try:
            sr = ServiceResponse()
            sr.ParseFromString(payload)
            sf = ServiceFrame()
            sf.ParseFromString(sr.payload)
            return sf
        except Exception as exc:
            raise MuseGatewayError(f"Muse 通道封包格式錯誤（{type(exc).__name__}）。") from exc

    # -- requests ----------------------------------------------------------
    def _open(self, method: str, *, path_params: dict | None = None, body=None,
              query: dict | None = None, route: dict | None = None) -> int:
        route = route or ROUTES[method]
        path = route["path"]
        for key, value in (path_params or {}).items():
            path = path.replace("{" + key + "}", urllib.parse.quote(str(value), safe=""))
        if "{" in path:
            raise ValueError(f"missing path parameter for {method}: {path}")
        if query:
            qs = urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
            if qs:
                path = path + ("&" if "?" in path else "?") + qs
        if route.get("requestBody") == "empty":
            body = None
        raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        req = ApplicationRequest(verb=route["http"], path=path, body=raw, end_body=True)
        h = req.headers.add()
        h.key = "x-request-id"
        h.value = str(uuid.uuid4())
        if raw:
            h2 = req.headers.add()
            h2.key = "content-type"
            h2.value = "application/json"
        frame = ServiceFrame(stream_id=self.stream)
        frame.request.CopyFrom(req)
        sid = self.stream
        self.stream += 1
        self._send_envelope(SERVICE_IDS.get(route.get("service", "daemon"), 0),
                            frame.SerializeToString())
        return sid

    def request(self, method: str, *, path_params=None, body=None, query=None,
                timeout: float | None = DEFAULT_TIMEOUT, route: dict | None = None,
                on_text=None) -> bytes:
        """Send one request and return the response body.

        ``on_text`` (optional) receives decoded text chunks while a streaming
        response arrives (not needed for unary calls).
        """
        route = route or ROUTES[method]
        effective = timeout if timeout is not None else route.get("requestTimeoutMs", 30000) / 1000
        if route["http"] == "GET" and body is not None:
            merged = dict(body)
            merged.update(query or {})
            query, body = merged, None
        sid = self._open(method, path_params=path_params, body=body, query=query, route=route)
        deadline = time.monotonic() + effective
        status = None
        chunks: list[bytes] = []
        errors: list[bytes] = []
        done = False
        while time.monotonic() < deadline and not done:
            sf = self._read_frame(deadline)
            if sf.stream_id != sid:
                continue
            kind = sf.WhichOneof("kind")
            if kind == "response":
                status = sf.response.status
                data = bytes(sf.response.body)
                if data:
                    (chunks if 200 <= status < 300 else errors).append(data)
                    if on_text:
                        on_text(data.decode("utf-8", "replace"))
                done = bool(sf.response.end_body)
            elif kind == "body_chunk":
                data = bytes(sf.body_chunk.data)
                if data:
                    (chunks if (status or 200) < 300 else errors).append(data)
                    if on_text:
                        on_text(data.decode("utf-8", "replace"))
                done = bool(sf.body_chunk.end_body)
            elif kind == "reset":
                raise MuseGatewayError(
                    f"Muse 中斷了請求（{sf.reset.code}: {sf.reset.reason}）。")
        if status is None:
            raise MuseTimeoutError(f"{method} 沒有回應。")
        if not done:
            raise MuseTimeoutError(f"{method} 逾時（{effective:.0f} 秒）。")
        if status < 200 or status >= 300:
            payload = b"".join(errors)[:500].decode("utf-8", "replace")
            raise MuseGatewayError(_friendly_status(method, status, payload),
                                   status=status, payload=payload)
        return b"".join(chunks)

    def call_json(self, method: str, **kw):
        raw = self.request(method, **kw)
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise MuseGatewayError(f"{method} 回應不是 JSON：{raw[:120]!r}") from exc
        if isinstance(data, dict) and data.get("ok") is False:
            raise MuseGatewayError(f"{method} 回報錯誤：{data.get('error')}")
        if isinstance(data, dict) and "result" in data:
            return data["result"]
        return data

    def download_file(self, ref, *, timeout: float = 300.0) -> bytes:
        """Return the bytes of a file the agent wrote to its workspace.

        ``ref`` may be ``sandbox://workspace/...``, a media URL on the VM, a
        bare ``/media/raw/...`` path or a resource dict. The web app loads the
        same path with GET /media/raw/<p>; the request rides the Noise tunnel
        because plain TLS to the per-VM host is reset at the edge.
        """
        path = media_path(ref)
        route = {"http": "GET", "path": path}
        return self.request("media.raw", timeout=timeout, route=route)

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def _friendly_status(method: str, status: int, payload: str) -> str:
    if method == "media.raw" and status == 404:
        return "Muse VM 上找不到這個檔案（可能已被刪除）。"
    if status == 401:
        return "Muse 帳號驗證失效，請重新貼上 Cookie。"
    if status == 404:
        if "session" in payload or "session" in method:
            return "Muse 找不到這個對話（可能已被刪除）。"
        return "Muse 找不到請求的資源。"
    if status == 403:
        return "Muse 拒絕了這個操作（權限或方案限制）。"
    if status in (502, 503, 504):
        return "Muse 的 VM 暫時無法使用，請稍後再試。"
    return f"Muse 回應錯誤（HTTP {status}）：{payload[:160]}"
