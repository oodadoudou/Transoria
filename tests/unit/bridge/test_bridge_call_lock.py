from __future__ import annotations

import json
import threading
import urllib.request

from transoria.bridge.call_lock import released
from transoria.bridge.http_server import serve
from transoria.bridge.router import BridgeRouter


def _post(port: int, method: str) -> dict:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/{method}",
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def test_other_calls_run_while_a_handler_waits_outside_the_lock() -> None:
    waiting = threading.Event()
    finish = threading.Event()

    def slow(_payload):
        with released():
            waiting.set()
            assert finish.wait(5)
        return {"slow": True}

    def fast(_payload):
        return {"fast": True}

    router = BridgeRouter()
    router.register("test.slow", slow)
    router.register("test.fast", fast)
    server = serve(port=0, router_factory=lambda: router)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        results: dict[str, dict] = {}
        slow_call = threading.Thread(target=lambda: results.update(slow=_post(port, "test.slow")))
        slow_call.start()
        assert waiting.wait(5)
        assert _post(port, "test.fast") == {"fast": True}
        finish.set()
        slow_call.join(5)
        assert results["slow"] == {"slow": True}
    finally:
        finish.set()
        server.shutdown()
        server.server_close()


def test_released_outside_a_bridge_call_is_a_no_op() -> None:
    with released():
        pass
