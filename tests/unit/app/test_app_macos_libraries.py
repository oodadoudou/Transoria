import os

import pytest

import app


@pytest.mark.parametrize("mode", ["--dev", "--prod"])
def test_desktop_restarts_without_cursor_library_override(monkeypatch, tmp_path, mode):
    conflict = tmp_path / "homebrew"
    conflict.mkdir()
    (conflict / "libPng.dylib").touch()
    other = tmp_path / "vulkan"
    other.mkdir()
    monkeypatch.setattr(app.sys, "platform", "darwin")
    args = ["-X", "dev", "-m", "app", mode, "--bridge-port", "5020"]
    monkeypatch.setattr(app.sys, "orig_argv", ["python", *args])
    monkeypatch.setenv("DYLD_LIBRARY_PATH", os.pathsep.join(map(str, [other, conflict, ""])))
    monkeypatch.setenv("TRANSORIA_TEST_MARKER", "retained")
    launches = []
    monkeypatch.setattr(app.os, "execve", lambda *call: launches.append(call))
    monkeypatch.setattr(app, "_run_desktop", lambda **kwargs: None)

    app.main([mode, "--bridge-port", "5020"])
    executable, argv, env = launches.pop()
    assert executable == app.sys.executable
    assert argv == [executable, *args]
    assert env["DYLD_LIBRARY_PATH"] == str(other)
    assert env["TRANSORIA_TEST_MARKER"] == "retained"
    monkeypatch.setenv("DYLD_LIBRARY_PATH", env["DYLD_LIBRARY_PATH"])
    app.main([mode])
    assert not launches


@pytest.mark.parametrize("mode", ["--browser", "--bridge-only", "--dev"])
def test_only_native_desktop_removes_conflicting_search_path(monkeypatch, tmp_path, mode):
    (tmp_path / "libPng.dylib").touch()
    monkeypatch.setattr(app.sys, "platform", "darwin")
    monkeypatch.setenv("DYLD_LIBRARY_PATH", str(tmp_path))
    launches = []
    monkeypatch.setattr(app.os, "execve", lambda exe, args, env: launches.append(env))
    for runner in ("_run_desktop", "_run_browser", "_run_bridge_only"):
        monkeypatch.setattr(app, runner, lambda **kwargs: None)

    app.main([mode])
    if mode == "--dev":
        assert len(launches) == 1 and "DYLD_LIBRARY_PATH" not in launches[0]
    else:
        assert not launches
