from __future__ import annotations

import hashlib
import json
import random
import sys
import tarfile
import threading
import time
from collections import namedtuple
from collections.abc import Callable, Iterator
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from transoria.app_paths import resource_root
from transoria.workflows.comic import component
from transoria.workflows.comic.component import MANIFEST, MODELS, PROGRAM, ComponentInstaller


WORKER = f"""#!{sys.executable}
import json, sys
source, reply = sys.stdin.buffer, sys.stdout.buffer
def send(message, pixels=b""):
    data = json.dumps(message).encode()
    reply.write(len(data).to_bytes(4, "big") + data + pixels); reply.flush()
send({{"ready": True}})
while len(head := source.read(4)) == 4:
    size = json.loads(source.read(int.from_bytes(head, "big")))
    count = size["width"] * size["height"]
    pixels = source.read(count * 3)
    marks = source.read(count) if size["mask"] else b""
    if sys.argv[1] in ("strokes", "fill"):
        made = {{"width": size["width"], "height": size["height"], "mode": "L" if sys.argv[1] == "strokes" else "RGB"}}
        send({{"picture": made, "memory_mb": 1}}, marks if sys.argv[1] == "strokes" else pixels)
    else:
        send({{"result": [], "memory_mb": 1}})
"""


class Server:
    """Serves one archive; can drop the line, refuse to resume, wait, or answer with an error."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.starts: list[int] = []
        self.paths: list[str] = []
        self.pages: dict[str, bytes] = {}
        self.slow: tuple[str, ...] = ()
        self.drop_after: list[int] = []
        self.can_resume = True
        self.status = 0
        self.hold = threading.Event()
        self.hold.set()

    def answer(self, request: BaseHTTPRequestHandler) -> None:
        asked = request.headers.get("Range", "")
        start = int(asked.removeprefix("bytes=").rstrip("-")) if asked and self.can_resume else 0
        self.starts.append(start)
        route = request.path.split("/")[1]
        self.paths.append(route)
        rest = self.pages.get(route, self.data)[start:]
        request.send_response(self.status or (206 if start else 200))
        request.send_header("Content-Length", str(len(rest)))
        request.end_headers()
        if self.drop_after:
            request.wfile.write(rest[: self.drop_after.pop(0)])
            request.wfile.flush()
            request.connection.close()
            return
        if route in self.slow:
            for at in range(0, len(rest), 2000):
                request.wfile.write(rest[at : at + 2000])
                request.wfile.flush()
                time.sleep(0.05)
            return
        half = len(rest) // 2
        request.wfile.write(rest[:half])
        request.wfile.flush()
        self.hold.wait(10)
        request.wfile.write(rest[half:])


def _archive(folder: Path, worker: str = WORKER) -> bytes:
    (folder / MODELS).mkdir(parents=True)
    (folder / MODELS / "weights").write_bytes(random.Random(1).randbytes(20_000))
    program = folder / PROGRAM
    if sys.platform == "win32":
        # This launcher runs the script that lies next to it.
        launcher = Path(pytest.importorskip("setuptools").__file__).with_name("cli-64.exe")
        program.write_bytes(launcher.read_bytes())
        program = program.with_name(f"{program.stem}-script.py")
    program.write_text(worker)
    program.chmod(0o755)
    archive = folder.with_suffix(".tar.xz")
    with tarfile.open(archive, "w:xz") as packed:
        for path in sorted(folder.iterdir()):
            packed.add(path, path.name)
    return archive.read_bytes()


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    served = Server(_archive(tmp_path / "packed"))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            served.answer(self)

        def log_message(self, *_: object) -> None:
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, args=(0.01,), daemon=True).start()
    monkeypatch.setattr(component, "RELEASES", f"http://127.0.0.1:{http.server_port}")
    monkeypatch.setattr(component, "ROUTES", ("",))
    monkeypatch.setenv("NO_PROXY", "*")
    yield served
    served.hold.set()
    http.shutdown()
    http.server_close()


@pytest.fixture
def installer(tmp_path: Path, server: Server) -> Callable[..., ComponentInstaller]:
    def build(version: int = 1, **changes: object) -> ComponentInstaller:
        entry = {
            "size": len(server.data),
            "unpacked_size": 10_000,
            "sha256": hashlib.sha256(server.data).hexdigest(),
            **changes,
        }
        manifest = tmp_path / "manifest.json"
        manifest.write_text(json.dumps({"version": version, "files": {component.platform_key(): entry}}))
        return ComponentInstaller(tmp_path / "root", manifest)

    return build


def _settled(installer: ComponentInstaller) -> dict[str, object]:
    deadline = time.monotonic() + 20
    while (state := installer.state())["state"] in ("downloading", "installing", "stopping"):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return state


def _names(root: Path) -> set[str]:
    return {path.name for path in root.iterdir()} - {".lock"}


def test_it_is_downloaded_tried_out_and_kept(installer: Callable[..., ComponentInstaller], server: Server) -> None:
    first = installer()
    assert (first.state()["state"], first.component()) == ("missing", None)
    assert first.install()["state"] in ("downloading", "installing", "ready")
    size, (link,) = len(server.data), first.state()["links"]
    assert _settled(first) == {"state": "ready", "size": size, "done": size, "error": "", "links": [link]}

    again = installer()
    assert again.install()["state"] == "ready"
    assert again.component() is not None
    assert server.starts == [0]


def test_a_dropped_line_continues_where_it_stopped(
    installer: Callable[..., ComponentInstaller], server: Server, tmp_path: Path
) -> None:
    server.drop_after = [1000, 1500]
    first = installer()
    first.install()
    assert _settled(first)["state"] == "ready"
    assert server.starts == [0, 1000, 2500]
    assert _names(tmp_path / "root") == {"1"}


def test_a_failed_download_is_kept_for_the_next_try(installer: Callable[..., ComponentInstaller], server: Server) -> None:
    server.drop_after = [1000, 0]
    first = installer()
    first.install()
    state = _settled(first)
    assert (state["state"], state["error"]) == ("missing", "download_failed")

    after_restart = installer()
    after_restart.install()
    assert _settled(after_restart)["state"] == "ready"
    assert server.starts == [0, 1000, 1000]


def test_a_server_that_cannot_resume_starts_over(installer: Callable[..., ComponentInstaller], server: Server) -> None:
    server.can_resume = False
    server.drop_after = [1000]
    first = installer()
    first.install()
    assert _settled(first)["state"] == "ready"
    assert server.starts == [0, 0]


@pytest.mark.parametrize("status", [404, 503])
def test_an_error_page_is_not_kept(
    installer: Callable[..., ComponentInstaller], server: Server, tmp_path: Path, status: int
) -> None:
    server.status = status
    first = installer()
    first.install()
    assert _settled(first)["error"] == "download_failed"
    assert _names(tmp_path / "root") == set()


@pytest.mark.parametrize(("extra", "reason"), [(0, "damaged"), (7, "download_failed")])
def test_another_file_than_promised_is_thrown_away(
    installer: Callable[..., ComponentInstaller], server: Server, tmp_path: Path, extra: int, reason: str
) -> None:
    first = installer(sha256="0" * 64, size=len(server.data) - extra)
    first.install()
    assert _settled(first)["error"] == reason
    assert _names(tmp_path / "root") == set()


def test_cancelling_leaves_nothing_behind(
    installer: Callable[..., ComponentInstaller], server: Server, tmp_path: Path
) -> None:
    server.hold.clear()
    first = installer()
    first.install()
    while not first.state()["done"]:
        time.sleep(0.01)
    started = time.monotonic()
    assert first.cancel()["state"] == "stopping"
    assert time.monotonic() - started < 0.5
    server.hold.set()
    state = _settled(first)
    assert (state["state"], state["error"]) == ("missing", "")
    assert _names(tmp_path / "root") == set()

    first.install()
    assert _settled(first)["state"] == "ready"


def test_pressing_twice_downloads_once(installer: Callable[..., ComponentInstaller], server: Server) -> None:
    server.hold.clear()
    first = installer()
    first.install()
    first.install()
    server.hold.set()
    assert _settled(first)["state"] == "ready"
    assert server.starts == [0]


@pytest.mark.parametrize(
    "worker",
    [
        "#!/bin/sh\nexit 1\n",
        *(
            WORKER.replace("import json, sys\n", f"import json, sys\nif sys.argv[1] == '{task}': sys.exit(1)\n")
            for task in ("detect", "recognize", "strokes", "fill")
        ),
    ],
)
def test_a_program_that_does_not_run_is_not_installed(
    installer: Callable[..., ComponentInstaller], server: Server, tmp_path: Path, worker: str
) -> None:
    server.data = _archive(tmp_path / "broken", worker)
    first = installer()
    first.install()
    state = _settled(first)
    assert (state["state"], state["error"]) == ("missing", "cannot_install")
    assert first.component() is None


def test_a_full_disk_is_noticed_before_the_download(
    installer: Callable[..., ComponentInstaller], server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(component.shutil, "disk_usage", partial(lambda free, _: usage(1, 1, free), 5000))
    first = installer()
    first.install()
    assert _settled(first)["error"] == "disk_full"
    assert server.starts == []


def test_a_new_version_replaces_the_old_one_only_once_it_works(
    installer: Callable[..., ComponentInstaller], server: Server, tmp_path: Path
) -> None:
    old = installer()
    old.install()
    _settled(old)
    (tmp_path / "root" / "notes").mkdir()

    new = installer(version=2)
    assert new.state()["state"] == "missing"
    server.status = 503
    new.install()
    _settled(new)
    assert _names(tmp_path / "root") == {"1", "notes"}

    server.status = 0
    new.install()
    assert _settled(new)["state"] == "ready"
    assert _names(tmp_path / "root") == {"2", "notes"}


@pytest.mark.parametrize("lost", [PROGRAM, f"{MODELS}/weights"])
def test_a_damaged_component_can_be_installed_again(
    installer: Callable[..., ComponentInstaller], server: Server, tmp_path: Path, lost: str
) -> None:
    first = installer()
    first.install()
    _settled(first)
    (tmp_path / "root" / "1" / lost).write_bytes(b"cut short")
    assert (first.state()["state"], first.component()) == ("missing", None)
    first.install()
    assert _settled(first)["state"] == "ready"


def test_a_component_that_stopped_working_is_offered_again(installer: Callable[..., ComponentInstaller]) -> None:
    first = installer()
    first.install()
    _settled(first)
    first.forget()
    first.forget()
    assert first.state()["state"] == "missing"
    first.install()
    assert _settled(first)["state"] == "ready"


def test_two_running_apps_do_not_disturb_each_other(
    installer: Callable[..., ComponentInstaller], server: Server
) -> None:
    server.hold.clear()
    first, second = installer(), installer()
    first.install()
    while not first.state()["done"]:
        time.sleep(0.01)
    second.install()
    assert _settled(second)["error"] == "other_app"
    server.hold.set()
    assert _settled(first)["state"] == "ready"
    assert second.state()["state"] == "ready"
    assert server.starts == [0]


@pytest.mark.parametrize("proxy", ["127.0.0.1:7890", "nonsense://x"])
def test_a_wrong_proxy_address_is_named_as_the_reason(
    installer: Callable[..., ComponentInstaller], tmp_path: Path, proxy: str
) -> None:
    installer()
    first = ComponentInstaller(tmp_path / "root", tmp_path / "manifest.json", lambda: proxy)
    first.install()
    assert _settled(first)["error"] == "bad_proxy"


def test_what_a_closed_app_left_behind_does_not_count_as_used_space(
    installer: Callable[..., ComponentInstaller], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    left = tmp_path / "root" / "1.new"
    left.mkdir(parents=True)
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(component.shutil, "disk_usage", lambda _: usage(1, 1, 0 if left.exists() else 10**9))
    first = installer()
    first.install()
    assert _settled(first)["state"] == "ready"


@pytest.mark.parametrize(
    ("system", "least", "state"),
    [("13.6.1", "14.0", "unavailable"), ("14.0", "14.0", "missing"), ("26.6.2", "14.0", "missing"), ("", "14.0", "missing")],
)
def test_older_systems_are_told_before_the_download(
    installer: Callable[..., ComponentInstaller], monkeypatch: pytest.MonkeyPatch, system: str, least: str, state: str
) -> None:
    monkeypatch.setattr(component.platform, "mac_ver", lambda: (system, ("", "", ""), ""))
    first = installer(min_macos=least)
    assert first.state()["state"] == state
    if state == "unavailable":
        assert first.install()["state"] == "unavailable"


def test_the_shipped_list_is_complete() -> None:
    data = json.loads((resource_root() / MANIFEST).read_text(encoding="utf-8"))
    assert data["version"] >= 1
    for key, entry in data["files"].items():
        assert key.split("-")[0] in ("darwin", "win32")
        assert entry["size"] > 0 and entry["unpacked_size"] > entry["size"] and len(entry["sha256"]) == 64


@pytest.fixture
def routes(server: Server, monkeypatch: pytest.MonkeyPatch) -> Server:
    """The links are <base>/<route>/<tag>/<file>; the first route is the usual one."""
    base = component.RELEASES
    monkeypatch.setattr(component, "RELEASES", "")
    monkeypatch.setattr(component, "ROUTES", tuple(f"{base}/{name}" for name in ("one", "two", "three")))
    return server


def test_another_route_goes_on_where_the_first_one_broke_off(
    installer: Callable[..., ComponentInstaller], routes: Server
) -> None:
    routes.drop_after = [1000, 0]
    first = installer()
    first.install()
    assert _settled(first)["state"] == "ready"
    assert list(zip(routes.paths, routes.starts, strict=True)) == [("one", 0), ("one", 1000), ("two", 1000)]


@pytest.mark.parametrize("page", [b"<html>blocked</html>", None])
def test_a_route_that_gives_something_else_is_passed_over(
    installer: Callable[..., ComponentInstaller], routes: Server, page: bytes | None
) -> None:
    routes.pages = {"one": page or bytes(len(routes.data))}
    first = installer()
    first.install()
    assert _settled(first)["state"] == "ready"
    assert list(zip(routes.paths, routes.starts, strict=True)) == [("one", 0), ("two", 0)]


@pytest.mark.parametrize("slow", [("one",), ("one", "two", "three")])
def test_a_slow_route_is_used_only_when_there_is_no_faster_one(
    installer: Callable[..., ComponentInstaller],
    routes: Server,
    monkeypatch: pytest.MonkeyPatch,
    slow: tuple[str, ...],
) -> None:
    monkeypatch.setattr(component, "SPEED_CHECK_SECONDS", 0.1)
    routes.slow = slow
    first = installer()
    first.install()
    assert _settled(first)["state"] == "ready"
    assert routes.paths[: len(slow)] == list(slow)
    assert len(routes.paths) == len(slow) + 1
    assert routes.starts == sorted(routes.starts) and routes.starts[-1] > 0


def test_a_file_downloaded_elsewhere_is_installed_without_the_network(
    installer: Callable[..., ComponentInstaller], server: Server, tmp_path: Path
) -> None:
    server.status = 503
    first = installer()
    given, wrong = tmp_path / "given (1).tar.xz", tmp_path / "wrong.zip"
    given.write_bytes(server.data)
    wrong.write_bytes(server.data[:-1])
    for path in (wrong, tmp_path / "gone"):
        first.install(path)
        assert _settled(first)["error"] == "wrong_file"
    first.install(given)
    assert (_settled(first)["state"], first.state()["error"]) == ("ready", "")
    assert (given.read_bytes(), wrong.exists(), server.starts) == (server.data, True, [])
