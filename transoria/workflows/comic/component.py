"""The picture component: local models and the program that runs them, downloaded on first use."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import platform
import shutil
import sys
import tarfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
from PIL import Image

from transoria.app_paths import resource_root
from transoria.workflows.comic.local_filler import LocalFiller
from transoria.workflows.comic.local_models import Component, LocalDetector, LocalEnglishReader


logger = logging.getLogger(__name__)

MANIFEST = Path("transoria") / "resources" / "comic_component.json"
RELEASES = "https://github.com/oodadoudou/Transoria/releases/download"
PROGRAM = "comic-component.exe" if sys.platform == "win32" else "comic-component"
MODELS = "models"
FILES = "files.json"
# Where GitHub cannot be reached, or only just, somebody else passes the same file on. The checksum tells
# whether it is the same.
ROUTES = (
    "",
    "https://gh-proxy.com/",
    "https://edgeone.gh-proxy.org/",
    "https://hk.gh-proxy.org/",
    "https://ghproxy.net/",
)
TIMEOUT = httpx.Timeout(30, connect=10)
# A slower route is given up while others are left to try.
SLOW_BYTES_PER_SECOND = 300_000
SPEED_CHECK_SECONDS = 10
RENAME_TRIES = 10


@dataclass(frozen=True)
class Package:
    version: int
    url: str
    size: int
    unpacked_size: int
    sha256: str


class InstallError(Exception):
    """Its text is one of the codes the interface explains."""


class _Cancelled(Exception):
    pass


class _TooSlow(Exception):
    def __init__(self, speed: float) -> None:
        super().__init__(speed)
        self.speed = speed


def platform_key() -> str:
    return f"{sys.platform}-{platform.machine().lower()}"


def tag(version: int) -> str:
    return f"comic-component-{version}"


def file_name(version: int, key: str) -> str:
    return f"{tag(version)}-{key}.tar.xz"


def component_in(folder: Path) -> Component:
    return Component((str(folder / PROGRAM),), folder / MODELS)


def read_package(manifest: Path, key: str) -> tuple[int, Package | None]:
    data = json.loads(manifest.read_text(encoding="utf-8"))
    version, entry = int(data["version"]), data["files"].get(key)
    if entry is None or _is_older(platform.mac_ver()[0], entry.get("min_macos", "")):
        return version, None
    url = f"{RELEASES}/{tag(version)}/{file_name(version, key)}"
    return version, Package(version, url, entry["size"], entry["unpacked_size"], entry["sha256"])


def _is_older(system: str, least: str) -> bool:
    if not system or not least:
        return False
    return [int(part) for part in system.split(".")] < [int(part) for part in least.split(".")]


class ComponentInstaller:
    """Each version has a folder of its own, which appears only once everything in it works."""

    def __init__(
        self,
        root: Path,
        manifest: Path | None = None,
        proxy: Callable[[], str | None] = lambda: None,
    ) -> None:
        self._root = root
        self._proxy = proxy
        self.version, self._package = read_package(manifest or resource_root() / MANIFEST, platform_key())
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._cancelled = threading.Event()
        self._step = ""
        self._done = 0
        self._error = ""

    @property
    def _folder(self) -> Path:
        return self._root / str(self.version)

    def component(self) -> Component | None:
        try:
            expected = json.loads((self._folder / FILES).read_text(encoding="utf-8"))
            is_whole = all((self._folder / name).stat().st_size == size for name, size in expected.items())
        except (OSError, ValueError):
            return None
        return component_in(self._folder) if is_whole else None

    def forget(self) -> None:
        """An installed component that does not start is offered for download again."""
        (self._folder / FILES).unlink(missing_ok=True)

    def state(self) -> dict[str, object]:
        with self._lock:
            is_busy, step, done, error = self._is_busy(), self._step, self._done, self._error
        if is_busy:
            state = "stopping" if self._cancelled.is_set() else step
        elif self.component():
            state = "ready"
        else:
            state = "missing" if self._package else "unavailable"
        return {
            "state": state,
            "size": self._package.size if self._package else 0,
            "done": done,
            "error": error,
            "links": [route + self._package.url for route in ROUTES] if self._package else [],
        }

    def install(self, given: Path | None = None) -> dict[str, object]:
        """`given` is the archive a person downloaded in another way."""
        with self._lock:
            if self._package and not self._is_busy() and not self.component():
                self._cancelled.clear()
                self._step, self._done, self._error = "installing" if given else "downloading", 0, ""
                self._thread = threading.Thread(
                    target=self._run, args=(self._package, given), name="comic-component", daemon=True
                )
                self._thread.start()
        return self.state()

    def cancel(self) -> dict[str, object]:
        self._cancelled.set()
        return self.state()

    def _is_busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run(self, package: Package, given: Path | None) -> None:
        error = ""
        try:
            self._root.mkdir(parents=True, exist_ok=True)
            with _only_one(self._root / ".lock"):
                if not self.component():
                    self._install(package, given)
        except _Cancelled:
            pass
        except InstallError as exc:
            error = str(exc)
        except Exception as exc:
            logger.exception("The picture component could not be installed")
            is_full = isinstance(exc, OSError) and exc.errno == errno.ENOSPC
            error = "disk_full" if is_full else "cannot_install"
        with self._lock:
            self._error = "" if self._cancelled.is_set() else error

    def _install(self, package: Package, given: Path | None) -> None:
        part = self._root / f"{package.sha256[:16]}.part"
        archive = given or part
        fresh = self._root / f"{package.version}.new"
        shutil.rmtree(fresh, ignore_errors=True)
        try:
            self._need_space(package, archive)
            if given:
                if not _is_whole(package, given):
                    raise InstallError("wrong_file")
            else:
                self._download(package, part)
            self._step = "installing"
            self._unpack(archive, fresh)
            try_out(component_in(fresh))
            self._stop_if_cancelled()
            _list_files(fresh)
            shutil.rmtree(self._folder, ignore_errors=True)
            _rename(fresh, self._folder)
            self._remove_leftovers()
        finally:
            shutil.rmtree(fresh, ignore_errors=True)
            if self._cancelled.is_set():
                part.unlink(missing_ok=True)

    def _need_space(self, package: Package, archive: Path) -> None:
        here = min(package.size, archive.stat().st_size) if archive.exists() else 0
        if shutil.disk_usage(self._root).free < package.size - here + package.unpacked_size:
            raise InstallError("disk_full")

    def _download(self, package: Package, archive: Path) -> None:
        """Every route goes on where the last one stopped, for it is the same file everywhere."""
        slow: dict[str, float] = {}
        error = "download_failed"
        routes, is_patient = list(ROUTES), False
        while routes:
            route = routes.pop(0)
            try:
                self._download_from(route + package.url, package, archive, is_patient)
                if _is_whole(package, archive):
                    return
                archive.unlink()
                error = "damaged"
            except _TooSlow as exc:
                slow[route] = exc.speed
            except httpx.HTTPError as exc:
                logger.warning("The picture component did not arrive from %s: %r", route or "GitHub", exc)
            if not routes and not is_patient:
                routes, is_patient = sorted(slow, key=slow.__getitem__, reverse=True), True
        raise InstallError(error)

    def _download_from(self, url: str, package: Package, archive: Path, is_patient: bool) -> None:
        before = -1
        while True:
            self._done = archive.stat().st_size if archive.exists() else 0
            if self._done >= package.size:
                return
            try:
                self._fetch(url, package, archive, is_patient)
            except httpx.TransportError:
                # A line that drops now and then still gets there, as long as each try brings something.
                if self._done <= before:
                    raise
            before = max(before, self._done)

    def _fetch(self, url: str, package: Package, archive: Path, is_patient: bool) -> None:
        headers = {"Accept-Encoding": "identity"} | ({"Range": f"bytes={self._done}-"} if self._done else {})
        with (
            self._client() as client,
            client.stream("GET", url, headers=headers) as answer,
        ):
            answer.raise_for_status()
            is_rest = answer.status_code == httpx.codes.PARTIAL_CONTENT
            self._done = self._done if is_rest else 0
            if int(answer.headers.get("Content-Length", 0)) != package.size - self._done:
                # Such as a page that says why there is no file.
                raise httpx.DecodingError("This is not the file")
            since, start = time.monotonic(), self._done
            with archive.open("ab" if is_rest else "wb") as file:
                for chunk in answer.iter_bytes():
                    self._stop_if_cancelled()
                    file.write(chunk)
                    self._done += len(chunk)
                    passed = time.monotonic() - since
                    if is_patient or passed < SPEED_CHECK_SECONDS:
                        continue
                    if (speed := (self._done - start) / passed) < SLOW_BYTES_PER_SECOND:
                        raise _TooSlow(speed)
                    since, start = time.monotonic(), self._done
        if self._done < package.size:
            raise httpx.ReadError("The download ended early")

    def _client(self) -> httpx.Client:
        proxy = (self._proxy() or "").strip() or None
        try:
            return httpx.Client(timeout=TIMEOUT, follow_redirects=True, proxy=proxy)
        except (ValueError, ImportError, httpx.InvalidURL) as exc:
            raise InstallError("bad_proxy") from exc

    def _unpack(self, archive: Path, folder: Path) -> None:
        with tarfile.open(archive, "r:xz") as packed:
            for member in packed:
                self._stop_if_cancelled()
                packed.extract(member, folder, filter="data")

    def _stop_if_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise _Cancelled

    def _remove_leftovers(self) -> None:
        for path in self._root.iterdir():
            if path.suffix == ".part":
                path.unlink(missing_ok=True)
            elif path.name.isdigit() and path != self._folder:
                shutil.rmtree(path, ignore_errors=True)


@contextmanager
def _only_one(lock: Path) -> Iterator[None]:
    """Two running apps share this folder. The system lifts the lock when an app ends, however it ends."""
    with lock.open("a+b") as file:
        try:
            if sys.platform == "win32":
                import msvcrt

                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise InstallError("other_app") from exc
        yield


def _list_files(folder: Path) -> None:
    sizes = {path.relative_to(folder).as_posix(): path.stat().st_size for path in folder.rglob("*") if path.is_file()}
    (folder / FILES).write_text(json.dumps(sizes), encoding="utf-8")


def _is_whole(package: Package, archive: Path) -> bool:
    if not archive.is_file() or archive.stat().st_size != package.size:
        return False
    with archive.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest() == package.sha256


def try_out(component: Component) -> None:
    for model in (LocalDetector(component), LocalEnglishReader(component)):
        try:
            model.ask(Image.new("RGB", (64, 64), "white"))
        finally:
            model.release()
    filler = LocalFiller(component)
    try:
        filler.try_out()
    finally:
        filler.release()


def _rename(source: Path, target: Path) -> None:
    for left in reversed(range(RENAME_TRIES)):
        try:
            source.rename(target)
            return
        except PermissionError:
            # Windows holds new programs for a moment while it scans them.
            if not left:
                raise
            time.sleep(1)
