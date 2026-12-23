#!/usr/bin/env python3
"""Build the picture component for the computer this runs on.

Upload the result to the GitHub pre-release named after its version. It must stay a
pre-release: the app offers the newest full release as an update of itself.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import urllib.request
from importlib.metadata import distributions
from pathlib import Path

from transoria.workflows.comic.component import (
    MANIFEST,
    MODELS,
    PROGRAM,
    component_in,
    file_name,
    platform_key,
    tag,
    try_out,
)


ROOT = Path(__file__).resolve().parent
WORK_DIR = ROOT / "build" / "comic-component"
DIST_DIR = ROOT / "dist" / "comic-component"
WORKER = ROOT / "transoria" / "vision" / "worker.py"
REQUIREMENTS = ("onnxruntime==1.32.0", "numpy==2.5.5", "pillow==12.2.0", "pyinstaller==6.20.0")
MODEL_FILES = {
    "detector/detector_int8.onnx": (
        "https://huggingface.co/ogkalu/comic-text-and-bubble-detector/resolve/main/detector_int8.onnx",
        "b5022ad46416b6fe4f88b0cc082cfd2ff5b1cfc624088c2f19879485493f5913",
    ),
    "ocr_en/inference.onnx": (
        "https://huggingface.co/PaddlePaddle/en_PP-OCRv5_mobile_rec_onnx/resolve/main/inference.onnx",
        "b5f833dfc5d0eb71da397b4efa06ebeee9b431b690a47d6af40d77d8eabc557f",
    ),
    "ocr_en/inference.yml": (
        "https://huggingface.co/PaddlePaddle/en_PP-OCRv5_mobile_rec_onnx/resolve/main/inference.yml",
        "27e91d0582f40168aa218303c76e184bc78fa7a5d105aad0cfbad8458b441067",
    ),
    "strokes/model.onnx": (
        "https://huggingface.co/neavo/LGTextMask-ONNX/resolve/c70db9e3b6cb457b87e9fbe9e25aa95903ad0f90/model.onnx",
        "f95983616e081b9450a81de62423370ec40e6255bd481540cbd4ca2502e74cb4",
    ),
    "fill/model.onnx": (
        "https://huggingface.co/neavo/LGLaMa-ONNX/resolve/97975125bb845c568bddac5b1a6e4a390f6c0094/model.onnx",
        "9c1c6ef2c6f680ed3646d75d24b3b345e9717fe97dfc0e53459f64f087a9423c",
    ),
}
MIT_MODEL = "fill/model.onnx"
MIT_LICENSE = """Unchanged file, MIT License:
{source}
Made from AnimeMangaInpainting (https://huggingface.co/dreMaz/AnimeMangaInpainting).

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated \
documentation files (the "Software"), to deal in the Software without restriction, including without limitation the \
rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit \
persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the \
Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE \
WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR \
COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR \
OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
"""
SHIPPED_PACKAGES = ("onnxruntime", "numpy", "pillow", "pyinstaller")
UNUSED_MODULES = ("PIL._avif", "PIL._webp", "PIL.ImageTk", "tkinter", "unittest", "pydoc")


def main() -> None:
    models = WORK_DIR / MODELS
    for name, (url, sha256) in MODEL_FILES.items():
        _fetch(models / name, url, sha256)
    folder = _built_program()
    shutil.copytree(models, folder / MODELS)
    _collect_licenses(folder / "licenses")
    try_out(component_in(folder))
    print("[build] the picture component works")

    version = json.loads((ROOT / MANIFEST).read_text(encoding="utf-8"))["version"]
    archive = DIST_DIR / file_name(version, platform_key())
    _pack(folder, archive)
    entry = {
        "size": archive.stat().st_size,
        "unpacked_size": sum(path.lstat().st_size for path in folder.rglob("*") if not path.is_dir()),
        "sha256": _sha256(archive),
        **({"min_macos": _least_macos(folder)} if sys.platform == "darwin" else {}),
    }
    _record(ROOT / MANIFEST, platform_key(), entry)
    print(f"[build] {archive}")
    print(f"[build] upload it to the GitHub pre-release {tag(version)}, then build the app")


def require_component() -> None:
    files = json.loads((ROOT / MANIFEST).read_text(encoding="utf-8"))["files"]
    if platform_key() not in files:
        raise SystemExit(f"No picture component for {platform_key()} yet. Run build_comic_component.py first.")


def _fetch(path: Path, url: str, sha256: str) -> None:
    if not path.is_file():
        print(f"[build] downloading {url}")
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".part")
        with urllib.request.urlopen(url, timeout=60) as answer, partial.open("wb") as file:
            shutil.copyfileobj(answer, file)
        partial.replace(path)
    if _sha256(path) != sha256:
        raise SystemExit(f"{path} is not the expected file; delete it to download it again")


def _built_program() -> Path:
    python = _environment()
    dist = WORK_DIR / "program"
    command = [str(python), "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--console"]
    command += ["--name", Path(PROGRAM).stem, "--distpath", str(dist)]
    command += ["--workpath", str(WORK_DIR / "work"), "--specpath", str(WORK_DIR)]
    for module in UNUSED_MODULES:
        command += ["--exclude-module", module]
    _run([*command, str(WORKER)])
    return dist / Path(PROGRAM).stem


def _environment() -> Path:
    """Its own environment: the app itself must be built without NumPy."""
    folder = WORK_DIR / "venv"
    python = folder / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if not python.is_file():
        _run([sys.executable, "-m", "venv", str(folder)])
    if not set(REQUIREMENTS) <= _installed(folder):
        _run([str(python), "-m", "pip", "install", *REQUIREMENTS])
    return python


def _site_packages(environment: Path) -> list[str]:
    return [str(path) for path in environment.rglob("site-packages") if path.is_dir()]


def _installed(environment: Path) -> set[str]:
    return {
        f"{package.name.lower()}=={package.version}" for package in distributions(path=_site_packages(environment))
    }


def _collect_licenses(folder: Path) -> None:
    folder.mkdir()
    for package in distributions(path=_site_packages(WORK_DIR / "venv")):
        name = package.name.lower()
        if name not in SHIPPED_PACKAGES:
            continue
        texts = [file for file in package.files or () if _is_license(Path(str(file)))]
        if not texts:
            raise SystemExit(f"{name} comes without its license")
        for number, file in enumerate(texts):
            shutil.copyfile(str(file.locate()), folder / f"{name}-{number}-{Path(str(file)).name}")
    python_home = Path(sys.base_prefix if sys.platform == "win32" else sysconfig.get_path("stdlib"))
    python_license = python_home / "LICENSE.txt"
    if python_license.is_file():
        shutil.copyfile(python_license, folder / "python-LICENSE.txt")
    sources = "\n".join(f"{name}: {url}" for name, (url, _) in MODEL_FILES.items() if name != MIT_MODEL)
    apache = next(
        file.locate()
        for package in distributions(path=_site_packages(WORK_DIR / "venv"))
        for file in package.files or ()
        if Path(str(file)).name == "LICENSE.APACHE"
    )
    text = Path(str(apache)).read_text(encoding="utf-8")
    (folder / "models.txt").write_text(f"Unchanged files, Apache License 2.0:\n{sources}\n\n{text}", encoding="utf-8")
    mit = MIT_LICENSE.format(source=f"{MIT_MODEL}: {MODEL_FILES[MIT_MODEL][0]}")
    (folder / "models-mit.txt").write_text(mit, encoding="utf-8")


def _is_license(path: Path) -> bool:
    return path.suffix != ".py" and path.name.upper().startswith(("LICENSE", "COPYING", "THIRDPARTY"))


def _pack(folder: Path, archive: Path) -> None:
    archive.parent.mkdir(parents=True, exist_ok=True)
    print("[build] packing")

    def without_owner(member: tarfile.TarInfo) -> tarfile.TarInfo:
        member.uid = member.gid = 0
        member.uname = member.gname = ""
        return member

    with tarfile.open(archive, "w:xz") as packed:
        for path in sorted(folder.iterdir()):
            packed.add(path, path.name, filter=without_owner)


def _least_macos(folder: Path) -> str:
    versions = [(11, 0)]
    for path in folder.rglob("*"):
        if path.is_symlink() or path.suffix not in (".so", ".dylib"):
            continue
        said = subprocess.run(["otool", "-l", str(path)], capture_output=True, text=True, check=True).stdout
        versions += [
            tuple(int(part) for part in line.split()[1].split(".")[:2])
            for line in said.splitlines()
            if line.split()[:1] == ["minos"]
        ]
    return ".".join(map(str, max(versions)))


def _record(manifest: Path, key: str, entry: dict[str, object]) -> None:
    data = json.loads(manifest.read_text(encoding="utf-8"))
    updated = {**data, "files": {**data["files"], key: entry}}
    manifest.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _run(command: list[str]) -> None:
    print("[build]", " ".join(command))
    subprocess.run(command, cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
