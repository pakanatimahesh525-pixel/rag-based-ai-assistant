"""A small local fake OpenAI-compatible Chat Completions server for tests.

It listens on 127.0.0.1 with an ephemeral port, records each request, and
streams Server-Sent Events in the same shape as the OpenAI API. Tests can
queue per-request behaviours on ``server.plan``:

- ``{"kind": "ok", "chunks": ["Hel", "lo"]}`` streams content deltas and finishes.
- ``{"kind": "ok", "chunks": [...], "delay": 0.15}`` streams slowly (for stop tests).
- ``{"kind": "broken_stream", "chunks": [...]}`` sends some deltas, then drops
  the connection without finishing the chunked body.
- ``{"kind": "status", "status": 401, "body": {...}}`` returns a JSON error.

A plan entry may also be a callable that receives the parsed request payload
and returns one of the dicts above. When the plan is empty, a short default
reply is streamed.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_SPEC = {"kind": "ok", "chunks": ["Default fake reply."]}


class FakeLLMServer:
    def __init__(self, port: int = 0):
        self.requests: list[dict] = []
        self.plan: list = []
        self.chunk_delay = 0.0
        self.model = "test-model"
        self._lock = threading.Lock()
        self._httpd = ThreadingHTTPServer(("127.0.0.1", port), _make_handler(self))
        self._httpd.daemon_threads = True
        self.host, self.port = self._httpd.server_address[:2]
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="fake-llm-server",
            daemon=True,
        )
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/v1"

    def queue(self, *specs) -> None:
        with self._lock:
            self.plan.extend(specs)

    def next_spec(self, payload: dict) -> dict:
        with self._lock:
            spec = self.plan.pop(0) if self.plan else dict(DEFAULT_SPEC)
        if callable(spec):
            spec = spec(payload) or dict(DEFAULT_SPEC)
        return spec

    def close(self) -> None:
        try:
            self._httpd.shutdown()
        finally:
            self._httpd.server_close()
            self._thread.join(timeout=5)


def _make_handler(server: FakeLLMServer):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # Keep test output quiet.
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                payload = json.loads(raw or b"{}")
            except Exception:
                payload = {}
            with server._lock:
                server.requests.append(
                    {
                        "path": self.path,
                        "headers": {key.lower(): value for key, value in self.headers.items()},
                        "payload": payload,
                    }
                )
            spec = server.next_spec(payload)
            if not self.path.endswith("/chat/completions"):
                self._send_json(404, {"error": {"message": "Not found"}})
                return
            if spec.get("kind") == "status":
                body = spec.get("body") or {
                    "error": {
                        "message": spec.get("message", "Server error"),
                        "type": "invalid_request_error",
                    }
                }
                self._send_json(int(spec.get("status", 500)), body)
                return
            self._stream(spec, payload)

        def _send_json(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
            self.close_connection = True

        def _stream(self, spec: dict, payload: dict) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            model = payload.get("model") or server.model

            def write_chunk(text: str) -> None:
                data = text.encode("utf-8")
                self.wfile.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
                self.wfile.flush()

            def send_event(obj: dict) -> None:
                write_chunk("data: " + json.dumps(obj) + "\n\n")

            base = {
                "id": "chatcmpl-fake",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
            }
            try:
                delay = float(spec.get("delay", server.chunk_delay) or 0)
                send_event({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]})
                for piece in spec.get("chunks", []):
                    if delay:
                        time.sleep(delay)
                    send_event({**base, "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]})
                if spec.get("kind") == "broken_stream":
                    # Return without the final zero-length chunk. The client sees
                    # the connection end in the middle of the HTTP body.
                    return
                send_event({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                write_chunk("data: [DONE]\n\n")
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except OSError:
                # The client disconnected (for example when a user stops a reply).
                pass

    return Handler


if __name__ == "__main__":
    import os
    import time

    fixed_port = int(os.getenv("FAKE_LLM_PORT", "8765"))
    server = FakeLLMServer(port=fixed_port)
    host, port = server._httpd.server_address[:2]
    print(f"Fake LLM server listening on http://{host}:{port}/v1", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.close()
