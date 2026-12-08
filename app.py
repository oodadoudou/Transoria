"""Transoria desktop launcher — one-button frontend + backend startup.

Modes (pick one with a flag; default is ``--dev``):

- ``--dev`` (default): Start the Vite dev server (``frontend/``) and open a
  pywebview window pointing at it. Hot-reload edits land instantly.
- ``--prod``: Serve the prebuilt ``frontend/dist/`` from the pywebview shell.
  If ``dist/`` is missing, run ``npm run build`` first.
- ``--bridge-only``: Skip the desktop shell entirely and start the stdlib
  HTTP server (``transoria.bridge.http_server``) so you can test the bridge
  with curl/Postman from another tool.

Pre-flight checks:

- ``--dev`` / ``--prod`` need ``pywebview`` (install via ``uv sync --extra gui``
  or ``pip install -e ".[gui]"``).
- ``--dev`` needs ``npm`` on PATH and ``frontend/node_modules`` populated;
  the launcher tells you how to fix either if missing.

Shutdown is cooperative: SIGINT / window-close terminates the Vite child
cleanly so no dangling processes remain.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode
from pathlib import Path

from transoria.app_paths import APP_NAME, default_cache_root, resource_root
from transoria.bridge.handlers.dialogs import DialogProvider, NullDialogProvider
from transoria.bridge.handlers.updates import GithubReleaseChecker
from transoria.bridge.router import build_default_router


def _reconfigure_stdio_utf8() -> None:
    """Force stdout / stderr to UTF-8 with errors='replace'.

    Without this, ``print()`` of any non-ASCII character (Korean
    filenames, Vite's status emoji, HTTP access logs touching CJK
    paths) raises ``UnicodeEncodeError`` on Windows because the
    console codepage defaults to cp1252 / cp936 / cp949 depending on
    locale. ``errors='replace'`` keeps a single bad byte from killing
    the launcher; the user sees ``?`` instead of a crash. Best-effort:
    some bundled environments hand back a stream that doesn't expose
    ``reconfigure``; in that case we silently skip and rely on the
    process-wide default.
    """

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue


_reconfigure_stdio_utf8()


def _strip_motw_from_install_root() -> None:
    """Strip NTFS ``Zone.Identifier`` from bundled files.

    .NET CLR refuses to load Mark-of-the-Web-tagged assemblies, which
    breaks ``pythonnet`` → ``Python.Runtime.dll`` when users extract
    the ZIP and double-click ``Transoria.exe`` instead of going through
    ``Launch_Transoria.bat``.
    """

    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    install_root = Path(sys.executable).resolve().parent
    for path in install_root.rglob("*"):
        if not path.is_file():
            continue
        try:
            os.unlink(f"{path}:Zone.Identifier")
        except (FileNotFoundError, OSError):
            continue


_strip_motw_from_install_root()


ROOT = resource_root()
FRONTEND_DIR = ROOT / "frontend"
DIST_DIR = FRONTEND_DIR / "dist"
NODE_MODULES = FRONTEND_DIR / "node_modules"
DEFAULT_VITE_PORT = 5173
PACKAGED_BRIDGE_PORT = 5018
DEV_BRIDGE_PORT = 5019
DEFAULT_BRIDGE_PORT = (
    PACKAGED_BRIDGE_PORT if getattr(sys, "frozen", False) else DEV_BRIDGE_PORT
)
NPM_CMD = "npm.cmd" if sys.platform == "win32" else "npm"
DEFAULT_UPDATE_REPOSITORY = "oodadoudou/Transoria"


# ---------------------------------------------------------------------------
# Pre-flight checks
# ---------------------------------------------------------------------------


def _abort(message: str, *, hint: str | None = None) -> "te.Never":  # noqa: F821
    print(f"[transoria] error: {message}", file=sys.stderr)
    if hint:
        print(f"[transoria] hint:  {hint}", file=sys.stderr)
    sys.exit(1)


def _prepare_macos_desktop_libraries() -> None:
    if sys.platform != "darwin" or getattr(sys, "frozen", False):
        return
    search_path = os.environ.get("DYLD_LIBRARY_PATH")
    if not search_path:
        return
    directories = search_path.split(os.pathsep)
    remaining = [entry for entry in directories if not (Path(entry) / "libPng.dylib").is_file()]
    if remaining == directories:
        return

    # ImageIO uses Apple's private libPng when AppKit draws WebKit cursors.
    # dyld reads its overrides at process launch, before Python can unset them.
    env = os.environ.copy()
    safe_path = os.pathsep.join(filter(None, remaining))
    if safe_path:
        env["DYLD_LIBRARY_PATH"] = safe_path
    else:
        env.pop("DYLD_LIBRARY_PATH")
    os.execve(sys.executable, [sys.executable, *sys.orig_argv[1:]], env)


def _require_pywebview():
    try:
        import webview  # noqa: PLC0415

        return webview
    except ImportError:
        _abort(
            "pywebview is not installed.",
            hint=(
                "install GUI extras: `uv sync --extra gui` "
                "or `pip install -e \".[gui]\"`"
            ),
        )


def _require_npm() -> None:
    if shutil.which(NPM_CMD) is None:
        _abort(
            "npm not found on PATH.",
            hint="install Node.js from https://nodejs.org",
        )


def _require_node_modules() -> None:
    if not NODE_MODULES.exists():
        _abort(
            f"frontend dependencies missing: {NODE_MODULES}",
            hint=f"run `cd {FRONTEND_DIR.name} && npm install` first",
        )


def _ensure_dist() -> None:
    if DIST_DIR.exists() and (DIST_DIR / "index.html").exists():
        return
    print("[transoria] frontend/dist/ missing — running `npm run build`…", flush=True)
    _require_npm()
    _require_node_modules()
    result = subprocess.run(
        [NPM_CMD, "run", "build"], cwd=FRONTEND_DIR, check=False
    )
    if result.returncode != 0:
        _abort("`npm run build` failed; see output above.")


# ---------------------------------------------------------------------------
# Vite dev server lifecycle
# ---------------------------------------------------------------------------


def _wait_for_vite(port: int, *, timeout: int = 30) -> str:
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as _:
                return url
        except (urllib.error.URLError, ConnectionError, OSError):
            time.sleep(0.3)
    raise RuntimeError(
        f"Vite dev server did not become ready on {url} within {timeout}s"
    )


def _start_vite(port: int, *, bridge_port: int) -> subprocess.Popen:
    _require_npm()
    _require_node_modules()
    print(f"[transoria] starting Vite dev server on port {port}…", flush=True)
    env = os.environ.copy()
    env.setdefault("BROWSER", "none")  # don't auto-open Vite's default browser
    env["TRANSORIA_BRIDGE_PORT"] = str(bridge_port)
    # Force UTF-8 in the Vite child process and on the pipe we read
    # back. Without explicit ``encoding`` Python uses the platform
    # locale (cp1252 on en-US Windows, cp936 on zh-CN), which crashes
    # the vite-pump thread the first time Vite emits an emoji or path
    # char outside that codepage. ``errors='replace'`` keeps a single
    # rogue byte from killing the launcher.
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        [
            NPM_CMD,
            "run",
            "dev",
            "--",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--strictPort",
        ],
        cwd=FRONTEND_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    def _pump() -> None:
        if proc.stdout is None:
            return
        for line in proc.stdout:
            print(f"[vite] {line.rstrip()}", flush=True)

    threading.Thread(target=_pump, name="vite-pump", daemon=True).start()
    try:
        url = _wait_for_vite(port)
    except RuntimeError as exc:
        proc.terminate()
        _abort(str(exc))
    print(f"[transoria] Vite ready at {url}", flush=True)
    return proc


# ---------------------------------------------------------------------------
# pywebview adapters
# ---------------------------------------------------------------------------


class _DeferredDialogProvider:
    """Forwards to ``NullDialogProvider`` until the pywebview window opens.

    This lets ``build_default_router`` wire a real ``DialogProvider`` instance
    *before* the window exists — the moment the window is shown, ``activate``
    swaps the inner provider to the live pywebview adapter.
    """

    def __init__(self) -> None:
        self._inner: DialogProvider = NullDialogProvider()

    def activate(self, window) -> None:
        self._inner = _PywebviewDialogProvider(window)

    def choose_directory(self, *, initial_path: str | None = None) -> str | None:
        return self._inner.choose_directory(initial_path=initial_path)

    def choose_directories(self, *, initial_path: str | None = None) -> list[str]:
        fn = getattr(self._inner, "choose_directories", None)
        if callable(fn):
            return list(fn(initial_path=initial_path))
        single = self._inner.choose_directory(initial_path=initial_path)
        return [single] if single else []

    def choose_file(
        self, *, initial_path: str | None = None, extensions: tuple[str, ...] = ()
    ) -> str | None:
        return self._inner.choose_file(initial_path=initial_path, extensions=extensions)

    def choose_files(
        self, *, initial_path: str | None = None, extensions: tuple[str, ...] = ()
    ) -> list[str]:
        fn = getattr(self._inner, "choose_files", None)
        if callable(fn):
            return list(fn(initial_path=initial_path, extensions=extensions))
        single = self._inner.choose_file(initial_path=initial_path, extensions=extensions)
        return [single] if single else []

    def save_file(
        self,
        *,
        default_filename: str = "",
        extensions: tuple[str, ...] = (),
    ) -> str | None:
        return self._inner.save_file(
            default_filename=default_filename, extensions=extensions
        )

    def open_directory(self, path: str) -> None:
        self._inner.open_directory(path)

    def reveal_file(self, path: str) -> None:
        self._inner.reveal_file(path)


class _PywebviewDialogProvider:
    """Real dialog provider backed by pywebview + OS file managers."""

    def __init__(self, window) -> None:
        self._w = window

    def choose_directory(self, *, initial_path: str | None = None) -> str | None:
        import webview  # noqa: PLC0415

        result = self._w.create_file_dialog(
            webview.FOLDER_DIALOG,
            directory=initial_path or "",
        )
        return result[0] if result else None

    def choose_directories(self, *, initial_path: str | None = None) -> list[str]:
        import webview  # noqa: PLC0415

        dialog_type = getattr(getattr(webview, "FileDialog", None), "FOLDER", webview.FOLDER_DIALOG)
        result = self._w.create_file_dialog(
            dialog_type,
            directory=initial_path or "",
            allow_multiple=True,
        )
        if not result:
            return []
        return [result] if isinstance(result, str) else [str(item) for item in result if item]

    def choose_file(
        self, *, initial_path: str | None = None, extensions: tuple[str, ...] = ()
    ) -> str | None:
        import webview  # noqa: PLC0415

        if extensions:
            pattern = ";".join(f"*.{ext}" for ext in extensions)
            file_types = (f"Files ({pattern})", "All files (*.*)")
        else:
            file_types = ()
        result = self._w.create_file_dialog(
            webview.OPEN_DIALOG,
            directory=initial_path or "",
            file_types=file_types,
        )
        return result[0] if result else None

    def choose_files(
        self, *, initial_path: str | None = None, extensions: tuple[str, ...] = ()
    ) -> list[str]:
        import webview  # noqa: PLC0415

        if extensions:
            pattern = ";".join(f"*.{ext}" for ext in extensions)
            file_types = (f"Files ({pattern})", "All files (*.*)")
        else:
            file_types = ()
        dialog_type = getattr(getattr(webview, "FileDialog", None), "OPEN", webview.OPEN_DIALOG)
        result = self._w.create_file_dialog(
            dialog_type,
            directory=initial_path or "",
            allow_multiple=True,
            file_types=file_types,
        )
        if not result:
            return []
        return [result] if isinstance(result, str) else [str(item) for item in result if item]

    def save_file(
        self,
        *,
        default_filename: str = "",
        extensions: tuple[str, ...] = (),
    ) -> str | None:
        import webview  # noqa: PLC0415

        if extensions:
            pattern = ";".join(f"*.{ext}" for ext in extensions)
            file_types = (f"Files ({pattern})", "All files (*.*)")
        else:
            file_types = ()
        result = self._w.create_file_dialog(
            webview.SAVE_DIALOG,
            save_filename=default_filename,
            file_types=file_types,
        )
        if not result:
            return None
        return result if isinstance(result, str) else result[0]

    def open_directory(self, path: str) -> None:
        if sys.platform == "darwin":
            subprocess.Popen(["open", path])
        elif sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", path])

    def reveal_file(self, path: str) -> None:
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        elif sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", path])
        else:
            subprocess.Popen(["xdg-open", str(Path(path).parent)])


def _build_native_api(dialog_provider: DialogProvider, editor=None, *, editor_window=False) -> object:
    """Expose only native OS operations that fetch cannot perform."""

    class _NativeApi:
        def open_epub_editor(self, payload: dict | None = None) -> dict:
            if editor is None:
                raise RuntimeError("Desktop editor windows are unavailable.")
            path = (payload or {}).get("path", "")
            if not isinstance(path, str):
                raise ValueError("Editor path must be a string.")
            editor.open(path)
            return {"opened": True}

        def close_epub_editor(self) -> dict:
            if editor is None or not editor_window:
                raise RuntimeError("Not an editor window.")
            editor.close_after_acknowledgement()
            return {"closed": True}

        def toggle_editor_fullscreen(self) -> dict:
            if editor is None or not editor_window:
                raise RuntimeError("Not an editor window.")
            editor.toggle_fullscreen()
            return {"ok": True}

        def choose_directory(self, payload: dict | None = None) -> dict:
            body = payload or {}
            path = dialog_provider.choose_directory(
                initial_path=body.get("initial_path")
                if isinstance(body.get("initial_path"), str)
                else None
            )
            return {"path": path}

        def choose_directories(self, payload: dict | None = None) -> dict:
            body = payload or {}
            fn = getattr(dialog_provider, "choose_directories", None)
            initial = body.get("initial_path") if isinstance(body.get("initial_path"), str) else None
            if callable(fn):
                paths = list(fn(initial_path=initial))
            else:
                single = dialog_provider.choose_directory(initial_path=initial)
                paths = [single] if single else []
            return {"paths": paths}

        def choose_file(self, payload: dict | None = None) -> dict:
            body = payload or {}
            raw_extensions = body.get("extensions", ())
            extensions = (
                tuple(str(item) for item in raw_extensions)
                if isinstance(raw_extensions, (list, tuple))
                else ()
            )
            path = dialog_provider.choose_file(
                initial_path=body.get("initial_path")
                if isinstance(body.get("initial_path"), str)
                else None,
                extensions=extensions,
            )
            return {"path": path}

        def choose_files(self, payload: dict | None = None) -> dict:
            body = payload or {}
            raw_extensions = body.get("extensions", ())
            extensions = (
                tuple(str(item) for item in raw_extensions)
                if isinstance(raw_extensions, (list, tuple))
                else ()
            )
            initial = body.get("initial_path") if isinstance(body.get("initial_path"), str) else None
            fn = getattr(dialog_provider, "choose_files", None)
            if callable(fn):
                paths = list(fn(initial_path=initial, extensions=extensions))
            else:
                single = dialog_provider.choose_file(initial_path=initial, extensions=extensions)
                paths = [single] if single else []
            return {"paths": paths}

        def save_file(self, payload: dict | None = None) -> dict:
            body = payload or {}
            default_filename = (
                body.get("default_filename")
                if isinstance(body.get("default_filename"), str)
                else ""
            )
            raw_extensions = body.get("extensions", ())
            extensions = (
                tuple(str(item) for item in raw_extensions)
                if isinstance(raw_extensions, (list, tuple))
                else ()
            )
            path = dialog_provider.save_file(
                default_filename=default_filename or "",
                extensions=extensions,
            )
            return {"path": path}

        def open_directory(self, payload: dict | None = None) -> dict:
            body = payload or {}
            path = body.get("path")
            if isinstance(path, str):
                dialog_provider.open_directory(path)
            return {"ok": True}

        def reveal_file(self, payload: dict | None = None) -> dict:
            body = payload or {}
            path = body.get("path")
            if isinstance(path, str):
                dialog_provider.reveal_file(path)
            return {"ok": True}

    return _NativeApi()


class _EditorWindow:
    def __init__(self, webview, url: str) -> None:
        self.webview = webview
        self.url = url
        self.window = None
        self.allow_close = False
        self.minimized = False
        self.lock = threading.RLock()

    def open(self, path: str = "") -> None:
        with self.lock:
            if self.window is not None:
                if self.minimized:
                    self.window.restore()
                self.window.show()
                return
            provider = _DeferredDialogProvider()
            self.allow_close = False
            self.minimized = False
            window = self.webview.create_window(
                f"{APP_NAME} — EPUB",
                f"{self.url}?{urlencode({'desktop': '1', 'epub-editor': '1', 'path': path})}",
                js_api=_build_native_api(provider, self, editor_window=True),
                width=1440, height=900, min_size=(960, 600),
            )
            self.window = window
            provider.activate(window)

            def closing():
                if self.allow_close or not window.events.loaded.is_set():
                    return
                def request_close():
                    try:
                        handled = window.evaluate_js("!window.dispatchEvent(new Event('transoria-editor-close', {cancelable: true}))")
                        if not handled:
                            with self.lock:
                                if self.window is window:
                                    self.close()
                    except Exception:
                        # Never discard a live draft if its close handler is unreachable.
                        pass
                # Native closing events run on the GUI thread; JS evaluation must not.
                threading.Thread(target=request_close, daemon=True).start()
                return False

            def closed():
                with self.lock:
                    if self.window is window:
                        self.window = None

            window.events.closing += closing
            window.events.closed += closed
            window.events.minimized += lambda: setattr(self, "minimized", True)
            window.events.restored += lambda: setattr(self, "minimized", False)

    def close(self) -> None:
        with self.lock:
            if self.window is not None:
                self.allow_close = True
                self.window.destroy()

    def close_after_acknowledgement(self) -> None:
        window = self.window
        if window is None:
            return

        def acknowledged(value):
            if value is True:
                with self.lock:
                    if self.window is window:
                        self.close()

        def finish():
            try:
                # Destroying inside a JS API call strands pywebview's return thread.
                window.evaluate_js("""new Promise(resolve => {
                    const deadline = Date.now() + 5000;
                    const check = () => {
                        if (window.transoriaEditorCloseAcknowledged) resolve(true);
                        else if (Date.now() >= deadline) resolve(false);
                        else setTimeout(check, 10);
                    };
                    check();
                })""", callback=acknowledged)
            except Exception:
                pass

        threading.Thread(target=finish, daemon=True).start()

    def toggle_fullscreen(self) -> None:
        with self.lock:
            if self.window is not None:
                self.window.toggle_fullscreen()


def _update_checker() -> GithubReleaseChecker:
    repository = os.environ.get("TRANSORIA_UPDATE_REPOSITORY") or DEFAULT_UPDATE_REPOSITORY
    return GithubReleaseChecker(repository=repository)


# ---------------------------------------------------------------------------
# Mode runners
# ---------------------------------------------------------------------------


def _run_desktop(
    *, dev: bool, vite_port: int, bridge_host: str, bridge_port: int
) -> None:
    webview = _require_pywebview()

    vite_proc: subprocess.Popen | None = None
    dialog_provider = _DeferredDialogProvider()
    if not dev:
        _ensure_dist()
    http_server, actual_bridge_port = _start_bridge_http(
        bridge_host,
        bridge_port,
        static_root=DIST_DIR if not dev else None,
    )

    if dev:
        vite_proc = _start_vite(vite_port, bridge_port=actual_bridge_port)
        url = f"http://127.0.0.1:{vite_port}"
    else:
        url = f"http://127.0.0.1:{actual_bridge_port}"

    editor = _EditorWindow(webview, url)
    js_api = _build_native_api(dialog_provider, editor)
    window = webview.create_window(
        APP_NAME,
        f"{url}?desktop=1",
        js_api=js_api,
        width=1280,
        height=800,
        min_size=(960, 600),
    )

    def _on_shown() -> None:
        dialog_provider.activate(window)

    window.events.loaded += lambda: _bind_file_drop(window)

    def _terminate_vite() -> None:
        if vite_proc is None or vite_proc.poll() is not None:
            return
        print("[transoria] terminating Vite…", flush=True)
        vite_proc.terminate()
        try:
            vite_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            vite_proc.kill()

    # Clean up the Vite child on Ctrl+C even if pywebview swallows the signal.
    def _shutdown() -> None:
        _terminate_vite()
        for action, close in (
            ("shutdown", http_server.shutdown),
            ("server_close", http_server.server_close),
        ):
            try:
                close()
            except OSError as exc:
                print(
                    f"[transoria] warning: HTTP bridge {action} failed during exit: {exc}",
                    file=sys.stderr,
                    flush=True,
                )

    signal.signal(signal.SIGINT, lambda *_: (_shutdown(), sys.exit(0)))

    try:
        try:
            webview.start(
                _on_shown,
                debug=dev,
                private_mode=False,
                storage_path=str(default_cache_root() / "desktop-webview"),
            )
        except Exception as exc:  # noqa: BLE001
            _show_windows_startup_error(exc)
            raise
    finally:
        _shutdown()


def _bind_file_drop(window) -> None:
    """Forward dropped files' full paths to the page; only native handlers can read them."""

    from webview.dom import DOMEventHandler  # noqa: PLC0415

    def on_drop(event) -> None:
        files = (event.get("dataTransfer") or {}).get("files") or []
        paths = [item["pywebviewFullPath"] for item in files if item.get("pywebviewFullPath")]
        if not paths:
            return
        detail = json.dumps(paths, ensure_ascii=False)
        window.evaluate_js(
            f"window.dispatchEvent(new CustomEvent('transoria-files-dropped', {{detail: {detail}}}))"
        )

    document = window.dom.document
    document.events.dragover += DOMEventHandler(lambda _event: None, True, False, debounce=500)
    document.events.drop += DOMEventHandler(on_drop, True, False)


def _start_bridge_http(
    host: str,
    port: int,
    *,
    static_root: Path | None = None,
):
    """Start the HTTP bridge in a background thread; return ``(server, port)``."""

    from transoria.bridge.http_server import serve  # noqa: PLC0415

    def router_factory():
        return build_default_router(update_checker=_update_checker())

    attempts = (port, port + 1)
    last_error: OSError | None = None
    server = None
    actual_port = port
    for candidate in attempts:
        try:
            server = serve(
                host=host,
                port=candidate,
                static_root=static_root,
                router_factory=router_factory,
            )
            actual_port = candidate
            break
        except OSError as exc:
            last_error = exc
            continue
    if server is None:
        raise last_error or OSError(f"cannot bind {host}:{port}")

    thread = threading.Thread(
        target=server.serve_forever,
        name="bridge-http",
        daemon=True,
    )
    thread.start()
    print(
        f"[transoria] HTTP bridge listening on http://{host}:{actual_port}/api",
        flush=True,
    )
    return server, actual_port


def _run_bridge_only(*, port: int, host: str) -> None:
    """Skip the desktop shell; just run the HTTP bridge harness."""

    from transoria.bridge.http_server import serve  # noqa: PLC0415

    def router_factory():
        return build_default_router(update_checker=_update_checker())

    server = None
    actual_port = port
    for candidate in (port, port + 1):
        try:
            server = serve(
                host=host,
                port=candidate,
                static_root=None,
                router_factory=router_factory,
            )
            actual_port = candidate
            break
        except OSError:
            continue
    if server is None:
        raise OSError(f"cannot bind {host}:{port} or {host}:{port + 1}")
    print(f"[transoria] bridge-only mode on http://{host}:{actual_port}", flush=True)
    print("[transoria] GET /api/health      → liveness", flush=True)
    print("[transoria] GET /api/_methods    → list methods", flush=True)
    print("[transoria] POST /api/<method>    → call method", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[transoria] shutting down bridge server", flush=True)
    finally:
        server.server_close()


def _run_browser(*, vite_port: int, bridge_port: int, bridge_host: str) -> None:
    """Browser dev mode: Vite + HTTP bridge, opens default browser. No pywebview."""

    import webbrowser  # noqa: PLC0415

    bridge_server, actual_bridge_port = _start_bridge_http(
        bridge_host,
        bridge_port,
        static_root=None,
    )
    vite_proc: subprocess.Popen | None = None
    try:
        vite_proc = _start_vite(vite_port, bridge_port=actual_bridge_port)
        url = f"http://127.0.0.1:{vite_port}"
        print(f"[transoria] opening {url} in your default browser", flush=True)
        print(
            f"[transoria] frontend bridge transport will fetch "
            f"http://{bridge_host}:{actual_bridge_port}/api",
            flush=True,
        )
        try:
            webbrowser.open(url)
        except Exception as exc:  # noqa: BLE001
            print(f"[transoria] could not open browser automatically: {exc}", flush=True)

        def _shutdown(*_args) -> None:
            print("\n[transoria] shutting down…", flush=True)
            if vite_proc is not None and vite_proc.poll() is None:
                vite_proc.terminate()
            bridge_server.shutdown()
            sys.exit(0)

        signal.signal(signal.SIGINT, _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)

        # Block forever; SIGINT triggers _shutdown.
        threading.Event().wait()
    finally:
        if vite_proc is not None and vite_proc.poll() is None:
            vite_proc.terminate()
            try:
                vite_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                vite_proc.kill()
        bridge_server.server_close()


def _show_windows_startup_error(exc: BaseException) -> None:
    """Replace PyInstaller's bare-traceback dialog with actionable text."""

    if sys.platform != "win32":
        return
    message = (
        "Transoria failed to start.\n\n"
        f"Error: {exc!s}\n\n"
        "Most likely causes:\n"
        "  1. You double-clicked Transoria.exe directly. Please use\n"
        "     Launch_Transoria.bat instead - it unblocks files and\n"
        "     installs WebView2 Runtime if missing.\n"
        "  2. Microsoft .NET Framework 4.7.2 or higher is required.\n"
        "     https://dotnet.microsoft.com/download/dotnet-framework\n"
        "  3. Microsoft Edge WebView2 Runtime is required.\n"
        "     https://go.microsoft.com/fwlink/p/?LinkId=2124703"
    )
    try:
        import ctypes  # noqa: PLC0415

        # MB_ICONERROR | MB_TOPMOST
        ctypes.windll.user32.MessageBoxW(
            None, message, "Transoria startup error", 0x10 | 0x40000
        )
    except Exception:  # noqa: BLE001
        print(message, file=sys.stderr, flush=True)


def _check_gui_imports() -> int:
    """Import the GUI stack and exit. Used by build_windows.py to verify
    pythonnet / Python.Runtime.dll wiring at build time."""

    try:
        import webview  # noqa: F401, PLC0415

        if sys.platform == "win32":
            # ``import clr`` triggers ``pythonnet.load()`` which loads
            # ``Python.Runtime.dll`` into the .NET CLR — the runtime
            # path that fails when bundling is wrong.
            import webview.platforms.winforms  # noqa: F401, PLC0415
            import clr  # noqa: F401, PLC0415
        print("[transoria] gui-imports OK", flush=True)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[transoria] gui-imports FAILED: {exc!r}", file=sys.stderr, flush=True)
        return 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="transoria",
        description="Launch the Transoria desktop app (frontend + backend).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dev",
        dest="mode",
        action="store_const",
        const="dev",
        help="Default. Start Vite dev server + pywebview window.",
    )
    mode.add_argument(
        "--prod",
        dest="mode",
        action="store_const",
        const="prod",
        help="Serve frontend/dist/ in pywebview (builds it if missing).",
    )
    mode.add_argument(
        "--bridge-only",
        dest="mode",
        action="store_const",
        const="bridge",
        help="Run only the HTTP bridge harness (no UI). Useful for API testing.",
    )
    mode.add_argument(
        "--browser",
        dest="mode",
        action="store_const",
        const="browser",
        help=(
            "Browser dev mode: Vite + HTTP bridge, opens default browser. "
            "No pywebview required. Recommended for active frontend dev."
        ),
    )
    mode.add_argument(
        "--check-gui-imports",
        dest="mode",
        action="store_const",
        const="check-gui",
        help=(
            "Build-time smoke: import the GUI stack (pywebview + winforms "
            "+ clr) and exit. Used by build_windows.py to catch pythonnet "
            "/ Python.Runtime.dll wiring problems before release."
        ),
    )
    parser.add_argument(
        "--vite-port",
        type=int,
        default=DEFAULT_VITE_PORT,
        help=f"Vite dev server port (default: {DEFAULT_VITE_PORT}).",
    )
    parser.add_argument(
        "--bridge-port",
        "--port",
        dest="bridge_port",
        type=int,
        default=DEFAULT_BRIDGE_PORT,
        help=f"HTTP bridge port (default: {DEFAULT_BRIDGE_PORT}).",
    )
    parser.add_argument(
        "--bridge-host",
        default="127.0.0.1",
        help="Bridge HTTP host for --bridge-only (default: 127.0.0.1).",
    )
    args = parser.parse_args(argv)
    if args.mode is None:
        args.mode = "prod" if getattr(sys, "frozen", False) else "dev"
    return args


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    if args.mode in {"dev", "prod"}:
        _prepare_macos_desktop_libraries()
    print(f"[transoria] mode: {args.mode}", flush=True)
    if args.mode == "check-gui":
        sys.exit(_check_gui_imports())
    if args.mode == "bridge":
        _run_bridge_only(port=args.bridge_port, host=args.bridge_host)
    elif args.mode == "browser":
        _run_browser(
            vite_port=args.vite_port,
            bridge_port=args.bridge_port,
            bridge_host=args.bridge_host,
        )
    else:
        _run_desktop(
            dev=(args.mode == "dev"),
            vite_port=args.vite_port,
            bridge_port=args.bridge_port,
            bridge_host=args.bridge_host,
        )


if __name__ == "__main__":
    main()
