"""Protocol-level tests that need no muse.ai account.

A fake gateway speaks real Noise_XX_25519_AESGCM_SHA256 over an in-memory
transport and real protobuf envelopes, so the client's handshake, framing,
request encoding, chunked-response reassembly and error mapping are all
exercised end to end.
"""

import json
import os
import queue
import struct
import threading
import time

import pytest

from app.muse import protocol
from app.muse.errors import MuseGatewayError, MuseTimeoutError
from app.muse.proto import (
    NoiseTransportFrame,
    ServiceFrame,
    ServiceRequest,
    ServiceResponse,
)
from app.providers.muse_provider import collect_replies, _is_genuine_reply


class TransportTimeout(TimeoutError):
    pass


class FakeTransport:
    def __init__(self, server):
        self.server = server

    def send_bytes(self, data, timeout=None):
        self.server.to_server.put(bytes(data))

    def recv(self, timeout=None):
        try:
            item = self.server.to_client.get(timeout=timeout if timeout is not None else 5)
        except queue.Empty:
            raise TransportTimeout("no frame")
        if isinstance(item, BaseException):
            raise item
        return item, 0

    def close(self):
        self.server.to_server.put(None)


class FakeGatewayServer(threading.Thread):
    """Minimal hatch gateway: Noise responder + one request/response per frame."""

    def __init__(self, *, chunks=1, status=200, body=None, interleave=False,
                 reply_delay=0.0, responder=None):
        super().__init__(daemon=True)
        self.to_server = queue.Queue()
        self.to_client = queue.Queue()
        self.chunks = chunks
        self.status = status
        self.body = body if body is not None else json.dumps(
            {"ok": True, "result": {"chat_events": []}}).encode()
        self.interleave = interleave
        self.reply_delay = reply_delay
        self.responder = responder
        self.requests: list[dict] = []
        self.error: BaseException | None = None
        self.frame_count = 0
        self._chunks: dict[int, dict[int, bytes]] = {}

    def run(self):
        try:
            from noise.connection import Keypair, NoiseConnection
            noise = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
            noise.set_as_responder()
            noise.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
            noise.start_handshake()
            m1 = self.to_server.get(timeout=5)
            noise.read_message(m1)
            self.to_client.put(bytes(noise.write_message(b"")))
            m3 = self.to_server.get(timeout=5)
            noise.read_message(m3)
            assert noise.handshake_finished
            while True:
                data = self.to_server.get(timeout=10)
                if data is None:
                    return
                self._handle(noise, bytes(data))
        except BaseException as exc:  # surface to the test
            self.error = exc

    def _handle(self, noise, data):
        self.frame_count += 1
        plain = bytes(noise.decrypt(data))
        ntf = NoiseTransportFrame()
        ntf.ParseFromString(plain)
        payload = bytes(ntf.payload)
        total = int(ntf.total_chunks or 1)
        if total > 1:
            parts = self._chunks.setdefault(int(ntf.chunk_id), {})
            parts[int(ntf.chunk_index)] = payload
            if not all(i in parts for i in range(total)):
                return
            self._chunks.pop(int(ntf.chunk_id), None)
            payload = b"".join(parts[i] for i in range(total))
        req = ServiceRequest()
        req.ParseFromString(payload)
        sf = ServiceFrame()
        sf.ParseFromString(bytes(req.payload))
        r = sf.request
        self.requests.append({"service": req.service, "verb": r.verb, "path": r.path,
                              "body": bytes(r.body).decode(), "stream_id": sf.stream_id})
        if self.reply_delay:
            time.sleep(self.reply_delay)
        status, body = self.status, self.body
        if self.responder is not None:
            status, body = self.responder(r.path, bytes(r.body))
            body = body if isinstance(body, bytes) else json.dumps(body).encode()
        frame = ServiceFrame(stream_id=sf.stream_id)
        frame.response.status = status
        frame.response.body = body
        frame.response.end_body = True
        sr = ServiceResponse(payload=frame.SerializeToString())
        payload = sr.SerializeToString()
        total = self.chunks
        chunk_id = 0x1122334455667788
        pieces = []
        for i in range(total):
            piece = payload[i * len(payload) // total:(i + 1) * len(payload) // total]
            pieces.append(NoiseTransportFrame(chunk_id=chunk_id, chunk_index=i,
                                              total_chunks=total, payload=piece))
        if self.interleave and total > 1:
            # A stale frame from another (subscription) stream must be skipped
            # without breaking chunk reassembly.
            stale = ServiceFrame(stream_id=99)
            stale.body_chunk.data = b"{\n\"ignored\": true\n}"
            stale.body_chunk.end_body = True
            pieces.insert(1, NoiseTransportFrame(
                chunk_id=999, chunk_index=0, total_chunks=1,
                payload=ServiceResponse(payload=stale.SerializeToString()).SerializeToString()))
        # Noise transport nonces follow send order, so encrypt in this order.
        for piece in pieces:
            self.to_client.put(bytes(noise.encrypt(piece.SerializeToString())))


def make_gateway(server, **kwargs):
    server.start()
    transport = FakeTransport(server)
    gw = protocol.Gateway("hatch_sess=x", vm_id="vm-test",
                          transport_factory=lambda url, timeout: transport, **kwargs)
    return gw, server


def test_descriptor_roundtrip():
    frame = ServiceFrame(stream_id=7)
    frame.request.verb = "POST"
    frame.request.path = "/chat/stream"
    frame.request.body = b'{"a":1}'
    frame.request.end_body = True
    h = frame.request.headers.add()
    h.key = "x-request-id"
    h.value = "abc"
    outer = ServiceRequest(service=0, payload=frame.SerializeToString())
    parsed = ServiceRequest()
    parsed.ParseFromString(outer.SerializeToString())
    inner = ServiceFrame()
    inner.ParseFromString(bytes(parsed.payload))
    assert inner.stream_id == 7
    assert inner.WhichOneof("kind") == "request"
    assert inner.request.verb == "POST"
    assert inner.request.path == "/chat/stream"
    assert inner.request.body == b'{"a":1}'
    assert inner.request.headers[0].key == "x-request-id"


def test_request_get_turns_body_into_query():
    server = FakeGatewayServer()
    gw, server = make_gateway(server)
    try:
        data = gw.call_json("chat.history", body={"limit": 5, "session_id": "s1"})
        assert data == {"chat_events": []}
        assert server.requests[0]["verb"] == "GET"
        assert server.requests[0]["path"].startswith("/chat/history?")
        assert "limit=5" in server.requests[0]["path"]
        assert "session_id=s1" in server.requests[0]["path"]
        assert server.requests[0]["body"] == ""
    finally:
        gw.close()
    assert server.error is None


def test_post_body_is_json():
    server = FakeGatewayServer()
    gw, server = make_gateway(server)
    try:
        gw.request("chat.stream", body={"items": [{"type": "text", "text": "hi"}]})
        assert server.requests[0]["verb"] == "POST"
        assert server.requests[0]["path"] == "/chat/stream"
        assert json.loads(server.requests[0]["body"])["items"][0]["text"] == "hi"
    finally:
        gw.close()


def test_large_request_is_split_into_noise_chunks():
    big = "x" * 200_000
    server = FakeGatewayServer()
    gw, server = make_gateway(server)
    try:
        gw.request("chat.stream", body={"items": [{"type": "text", "text": big}]})
        assert server.frame_count > 1
        sent = json.loads(server.requests[0]["body"])
        assert sent["items"][0]["text"] == big
    finally:
        gw.close()
    assert server.error is None


def test_stream_id_increments():
    server = FakeGatewayServer()
    gw, server = make_gateway(server)
    try:
        gw.request("chat.history", body={"limit": 1})
        gw.request("chat.history", body={"limit": 1})
        assert [r["stream_id"] for r in server.requests] == [1, 2]
    finally:
        gw.close()


# -- a peer that RSTs the Noise WebSocket (v1.3.2) -------------------------
class _ResetTransport(FakeTransport):
    """Handshake fine, then the VM's edge has reset the socket.

    libcurl reports it only on the next operation with
    ``Failed to WS_SEND, curl: (55) Send failure: Connection reset by peer``
    (or WS_RECV when reading).
    """

    def __init__(self, server, *, stage="send"):
        super().__init__(server)
        self.stage = stage
        self.sends = 0

    def send_bytes(self, data, timeout=None):
        self.sends += 1
        if self.sends > 2 and self.stage == "send":  # 2 sends = Noise handshake
            from curl_cffi.requests.exceptions import CurlError
            raise CurlError("Failed to WS_SEND, curl: (55) Send failure: "
                            "Connection reset by peer.")
        return super().send_bytes(data, timeout)

    def recv(self, timeout=None):
        if self.sends > 2 and self.stage == "recv":
            from curl_cffi.requests.exceptions import CurlError
            raise CurlError("Failed to WS_RECV, curl: (56) Recv failure: "
                            "Connection reset by peer.")
        return super().recv(timeout)


def _gateway_with(transport):
    return protocol.Gateway("hatch_sess=x", vm_id="vm-test",
                            transport_factory=lambda url, timeout: transport)


def test_ws_send_reset_becomes_a_chinese_transport_error():
    """A killed socket must not surface to the UI as a raw CurlError."""
    from app.muse.errors import MuseTransportError
    server = FakeGatewayServer()
    server.start()
    gw = _gateway_with(_ResetTransport(server, stage="send"))
    try:
        with pytest.raises(MuseTransportError) as exc:
            gw.call_json("chat.history", body={"limit": 1})
        assert exc.value.stage == "send"
        text = str(exc.value)
        assert "CurlError" not in text and "WS_SEND" not in text
        assert "連線" in text
    finally:
        gw.close()


def test_ws_recv_reset_is_marked_as_recv_stage():
    from app.muse.errors import MuseTransportError
    server = FakeGatewayServer()
    server.start()
    gw = _gateway_with(_ResetTransport(server, stage="recv"))
    try:
        with pytest.raises(MuseTransportError) as exc:
            gw.call_json("chat.history", body={"limit": 1})
        assert exc.value.stage == "recv"
    finally:
        gw.close()


def test_websocket_close_frame_is_a_transport_error():
    from app.muse.errors import MuseTransportError

    class _Closing(FakeTransport):
        def __init__(self, server):
            super().__init__(server)
            self.sends = 0

        def send_bytes(self, data, timeout=None):
            self.sends += 1
            return super().send_bytes(data, timeout)

        def recv(self, timeout=None):
            if self.sends > 2:
                return b"", 0x08  # CLOSE frame
            return super().recv(timeout)

    server = FakeGatewayServer()
    server.start()
    gw = _gateway_with(_Closing(server))
    try:
        with pytest.raises(MuseTransportError) as exc:
            gw.call_json("chat.history", body={"limit": 1})
        assert exc.value.stage == "recv"
    finally:
        gw.close()


def test_chunked_response_reassembly_out_of_order():
    big = json.dumps({"ok": True, "result": {"blob": "x" * 5000}}, ensure_ascii=False).encode()
    server = FakeGatewayServer(chunks=3, body=big, interleave=True)
    gw, server = make_gateway(server)
    try:
        data = gw.call_json("chat.history", body={"limit": 1})
        assert data["blob"] == "x" * 5000
    finally:
        gw.close()
    assert server.error is None


def test_error_status_maps_to_chinese_error():
    server = FakeGatewayServer(status=401, body=b'{"error":"expired"}')
    gw, server = make_gateway(server)
    try:
        with pytest.raises(MuseGatewayError) as exc:
            gw.call_json("chat.history", body={"limit": 1})
        assert "Cookie" in str(exc.value)
    finally:
        gw.close()


def test_missing_session_404_is_clear():
    server = FakeGatewayServer(status=404, body=b'{"error":"session not found"}')
    gw, server = make_gateway(server)
    try:
        with pytest.raises(MuseGatewayError) as exc:
            gw.call_json("chat.history", body={"limit": 1, "session_id": "gone"})
        assert "找不到" in str(exc.value)
    finally:
        gw.close()


def test_request_timeout():
    server = FakeGatewayServer(reply_delay=2.0)
    gw, server = make_gateway(server)
    try:
        with pytest.raises(MuseTimeoutError):
            gw.request("chat.history", body={"limit": 1}, timeout=0.4)
    finally:
        gw.close()


def test_session_start_body_matches_web_client():
    server = FakeGatewayServer()
    gw, server = make_gateway(server)
    try:
        gw.call_json("session.start",
                     body={"method": "/api/session/start",
                           "params": {"origin": "fresh", "lifecycle": "persistent"}})
        sent = json.loads(server.requests[0]["body"])
        assert sent["params"]["origin"] == "fresh"
        assert server.requests[0]["path"] == "/session/start"
    finally:
        gw.close()


# -- reply detection ------------------------------------------------------
def ev(seq, text, *, name="message.assistant", reply_to=None, status=True, mid=None):
    payload = {"display_text": text, "message_id": mid or f"m{seq}"}
    if status:
        payload["status"] = "complete"
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    return {"seq": seq, "event_name": name, "payload": payload,
            "reply_to_message_id": reply_to}


def test_genuine_reply_rules():
    assert _is_genuine_reply(ev(5, "hi"), 1)
    assert not _is_genuine_reply(ev(1, "old"), 1), "baseline 之前的舊訊息"
    assert not _is_genuine_reply(ev(5, "hi", reply_to="m5"), 1), "背景推播"
    assert not _is_genuine_reply(ev(5, ""), 1), "空訊息"
    assert not _is_genuine_reply(ev(5, "hi", name="message.user"), 1)


def test_collect_replies_dedupes_and_orders():
    events = [
        ev(6, "第一段"),
        ev(6, "第一段＋第二段"),        # 同一則訊息長大
        ev(9, "第二則"),
        ev(2, "舊訊息"),
    ]
    out = collect_replies(events, baseline=2)
    assert [text for _s, text, _f in out] == ["第一段＋第二段", "第二則"]
    assert [s for s, _t, _f in out] == [6, 9]


def test_protocol_path_encoding():
    gw = object.__new__(protocol.Gateway)
    gw.stream = 1
    sent = {}
    gw._send_envelope = lambda sid, payload: sent.update(service=sid, payload=payload)
    sid = gw._open("chat.mark_seen", path_params={"thread_id": "a b/c"})
    assert sid == 1
    frame = ServiceFrame()
    frame.ParseFromString(sent["payload"])
    assert frame.request.path == "/api/chat/a%20b%2Fc/seen"
