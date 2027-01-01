from __future__ import annotations

import os
import subprocess
import sys

import pytest

from xconv2 import __version__, gui
from xconv2.gui import _launch_paths_from_argv, _open_paths_from_cli


class _DummyWindow:
    def __init__(self) -> None:
        self.base_window_title = "xconv2"
        self.calls: list[tuple[str, object]] = []
        self._loaded_file_paths: list[str] = []

    def _set_file_open_mode(self, mode: str) -> None:
        self.calls.append(("set_mode", mode))

    def _set_window_title_for_file(self, path: str) -> None:
        self.calls.append(("set_title_for_file", path))

    def _record_recent_file(self, path: str) -> None:
        self.calls.append(("record_recent", path))

    def setWindowTitle(self, title: str) -> None:
        self.calls.append(("set_window_title", title))

    def on_file_selected(self, path: str) -> None:
        self.calls.append(("open_one", path))

    def on_files_selected(self, paths: list[str]) -> None:
        self.calls.append(("open_many", paths))

    def _open_uri_entry(self, uri: str, *, from_uri_dialog: bool) -> None:
        self.calls.append(("open_uri", uri))

    def _open_remote_uri_sync(self, uri: str, *, timeout_ms: int | None = 15000) -> bool:
        self.calls.append(("open_remote", uri))
        self._loaded_file_paths.append(uri)
        return True

    def _load_local_source_sync(
        self, path: str, *, append: bool, timeout_ms: int | None = 15000,
    ) -> None:
        self.calls.append(("open_local", (path, append)))

    def _refresh_open_files_menu(self) -> None:
        pass


def test_launch_paths_from_argv_expands_user_home() -> None:
    paths = _launch_paths_from_argv(["~/demo.nc", "./a.nc"])

    assert paths[0].startswith("/")
    assert paths[0].endswith("demo.nc")
    assert paths[1] == "a.nc"


@pytest.mark.parametrize("uri", [
    "https://s3.echo.stfc.ac.uk/bucket/file.nc",
    "s3://bucket/file.nc",
    "ssh://example.org/path/file.nc",
])
def test_cli_preserves_and_opens_remote_uri(uri: str) -> None:
    window = _DummyWindow()
    paths = _launch_paths_from_argv([uri])
    assert paths == [uri]
    _open_paths_from_cli(window, paths)
    assert window.calls == [("open_uri", uri)]


def test_cli_opens_mixed_sources_in_order() -> None:
    window = _DummyWindow()
    inputs = ["./one.nc", "https://example.org/bucket/file.nc", "s3://bucket/two.nc", "./three.nc"]
    _open_paths_from_cli(window, _launch_paths_from_argv(inputs))
    assert window.calls == [
        ("set_mode", "multi"),
        ("open_local", ("one.nc", False)),
        ("record_recent", "one.nc"),
        ("set_window_title", "xconv2: 1 files"),
        ("open_remote", inputs[1]),
        ("open_remote", inputs[2]),
        ("open_local", ("three.nc", True)),
        ("record_recent", "three.nc"),
        ("set_window_title", "xconv2: 4 files"),
    ]


def test_cli_stops_remaining_sources_when_remote_selection_is_cancelled(monkeypatch) -> None:
    window = _DummyWindow()
    monkeypatch.setattr(window, "_open_remote_uri_sync", lambda *_args, **_kwargs: False)
    _open_paths_from_cli(window, ["https://example.org/file.nc", "local.nc"])
    assert window.calls == [("set_mode", "multi")]


@pytest.mark.parametrize(
    ("option", "expected"),
    [("-h", "usage: xconv2"), ("--help", "usage: xconv2"), ("--version", f"xconv2 {__version__}")],
)
def test_terminal_options_exit_before_gui_startup(monkeypatch, capsys, option, expected) -> None:
    monkeypatch.setattr(gui.sys, "argv", ["xconv2", option])

    def unexpected_startup():
        pytest.fail("Terminal-only options must not start the GUI")

    monkeypatch.setattr(gui, "configure_logging", unexpected_startup)
    with pytest.raises(SystemExit) as exc:
        gui.main()

    assert exc.value.code == 0
    assert expected in capsys.readouterr().out


def test_launch_paths_can_include_option_like_filename() -> None:
    assert _launch_paths_from_argv(["--", "--help"]) == ["--help"]
    assert _launch_paths_from_argv(["first.nc", "-other.nc", "second.nc"]) == [
        "first.nc", "-other.nc", "second.nc"
    ]


@pytest.mark.parametrize(
    ("option", "expected"),
    [("--help", "usage: xconv2"), ("--version", None)],
)
def test_terminal_options_from_command_line(option, expected) -> None:
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
    result = subprocess.run(
        [sys.executable, "-m", "xconv2.gui", option],
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    if expected is None:
        version = subprocess.run(
            [sys.executable, "-c", "from xconv2 import __version__; print(__version__)"],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=True,
        )
        assert result.stdout.strip() == f"xconv2 {version.stdout.strip()}"
    else:
        assert expected in result.stdout


def test_open_paths_from_cli_single_file() -> None:
    window = _DummyWindow()

    _open_paths_from_cli(window, ["/tmp/one.nc"])

    assert window.calls == [
        ("set_title_for_file", "/tmp/one.nc"),
        ("record_recent", "/tmp/one.nc"),
        ("open_one", "/tmp/one.nc"),
    ]


def test_open_paths_from_cli_multiple_files_enables_multi_mode() -> None:
    window = _DummyWindow()

    _open_paths_from_cli(window, ["/tmp/one.nc", "/tmp/two.nc"])

    assert window.calls == [
        ("set_mode", "multi"),
        ("record_recent", "/tmp/one.nc"),
        ("record_recent", "/tmp/two.nc"),
        ("set_window_title", "xconv2: 2 files"),
        ("open_many", ["/tmp/one.nc", "/tmp/two.nc"]),
    ]
