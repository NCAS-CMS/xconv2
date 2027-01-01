from __future__ import annotations

from io import BytesIO
import json
import logging
from pathlib import Path
import shutil

import cf
import pytest
from service_helpers import S3_ACCESS_KEY, S3_SECRET_KEY

import xconv2.worker as worker


def test_science_stack_control_task_returns_environment_without_plot_runtime(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(worker.cf, "environment", lambda display: ["cf: 3.21.0"])
    monkeypatch.setattr(worker, "science_environment_report", lambda env: "\n".join(env) + "\ncommit: abc")
    monkeypatch.setattr(worker, "send_to_gui", lambda *args: calls.append(args))
    monkeypatch.setattr(worker, "_ensure_worker_runtime_loaded", lambda: pytest.fail("Plot runtime loaded"))
    worker._handle_control_task("SCIENCE_STACK", {})
    assert calls == [("SCIENCE_STACK_RESULT", "cf: 3.21.0\ncommit: abc")]


class _FakeFilesystem:
    def __init__(self, payload: bytes = b"remote-bytes") -> None:
        self.payload = payload
        self.open_calls: list[tuple[str, str]] = []

    def open(self, path: str, mode: str):
        self.open_calls.append((path, mode))
        return BytesIO(self.payload)


class _FakeAxisConstruct:
    def __init__(self, name: str, size: int, **flags: bool) -> None:
        self.name = name
        self.size = size
        self.T = bool(flags.get("T", False))
        self.Z = bool(flags.get("Z", False))
        self.Y = bool(flags.get("Y", False))
        self.X = bool(flags.get("X", False))

    def identity(self, default: str | None = None) -> str:
        return self.name or str(default or "")


class _FakeAnimationField:
    def __init__(self) -> None:
        self._constructs = {
            "dim0": _FakeAxisConstruct("time", 8, T=True),
            "dim1": _FakeAxisConstruct("model_level_number", 55, Z=True),
            "dim2": _FakeAxisConstruct("latitude", 3840, Y=True),
            "dim3": _FakeAxisConstruct("longitude", 5120, X=True),
        }

    def dimension_coordinates(self) -> list[str]:
        return list(self._constructs)

    def construct(self, key: str) -> _FakeAxisConstruct:
        return self._constructs[key]


def test_extract_task_headers_parses_animation_flag() -> None:
    headers = worker._extract_task_headers(
        "#ANIMATION:1\n#EMIT_IMAGE:0\nprint('hello')\n"
    )

    assert headers.animation_enabled is True
    assert headers.emit_image is False
    assert headers.code == "print('hello')\n"


def test_resolve_animation_axis_identity_for_field_prefers_construct_identity(monkeypatch) -> None:
    monkeypatch.setattr(worker.cf, "Field", _FakeAnimationField)

    resolved = worker._resolve_animation_axis_identity_for_field(_FakeAnimationField(), "auto")

    assert resolved == "time"


def test_configure_animation_streaming_uses_plotted_field_as_animation_reference(monkeypatch) -> None:
    class _FakeCFP:
        def __init__(self) -> None:
            self.last_con_kwargs: dict[str, object] | None = None

        def gopen(self, *args, **kwargs):
            _ = (args, kwargs)
            return None

        def con(self, *args, **kwargs):
            _ = args
            self.last_con_kwargs = dict(kwargs)
            return None

    fake_cfp = _FakeCFP()
    plotted_field = object()
    unrelated_dataset = object()

    monkeypatch.setattr(worker, "_ensure_worker_runtime_loaded", lambda: None)
    monkeypatch.setattr(worker, "cfp", fake_cfp, raising=False)
    monkeypatch.setattr(worker, "send_to_gui", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker, "_resolve_animation_axis_identity_for_field", lambda _f, _a: "time")
    monkeypatch.setitem(worker.worker_globals, "f", unrelated_dataset)
    monkeypatch.setitem(worker.worker_globals, "fld", unrelated_dataset)

    finalize, _request_id = worker._configure_animation_streaming_for_exec()
    try:
        worker.cfp.con(plotted_field, animation_axis="auto")
    finally:
        finalize(None)

    assert fake_cfp.last_con_kwargs is not None
    assert fake_cfp.last_con_kwargs.get("animation_reference") is plotted_field


@pytest.mark.parametrize("finish_at", [None, 2])
def test_animation_finish_preserves_frames_and_restores_wrappers(monkeypatch, finish_at) -> None:
    class _FakeCFP:
        def gopen(self, **kwargs):
            self.on_meta = kwargs["animation_meta_callback"]
            self.on_frame = kwargs["animation_frame_callback"]

        def con(self, *_args, **_kwargs):
            self.on_meta({"total_frames": 4})
            for index in range(4):
                try:
                    self.on_frame({"frame_index": index})
                except Exception:
                    pytest.fail("cf-plot would swallow an ordinary callback exception")

    fake_cfp = _FakeCFP()
    original_gopen = fake_cfp.gopen
    original_con = fake_cfp.con
    messages = []
    frames = []
    stop_path = None

    def send_message(kind, payload):
        nonlocal stop_path
        messages.append((kind, payload))
        if kind == "ANIM_START":
            stop_path = Path(payload["stop_file"])

    def emit_frame(**kwargs):
        frames.append(kwargs["frame_index"])
        if len(frames) == finish_at:
            assert stop_path is not None
            with stop_path.open("r+b") as handle:
                handle.write(b"1")

    monkeypatch.setattr(worker, "_ensure_worker_runtime_loaded", lambda: None)
    monkeypatch.setattr(worker, "cfp", fake_cfp, raising=False)
    monkeypatch.setattr(worker, "send_to_gui", send_message)
    monkeypatch.setattr(worker, "_emit_animation_frame", emit_frame)
    monkeypatch.setattr(worker, "_resolve_animation_axis_identity_for_field", lambda _f, _a: "time")

    finalize, _request_id = worker._configure_animation_streaming_for_exec()
    try:
        fake_cfp.gopen()
        fake_cfp.con(object())
    finally:
        finalize(None)

    expected_count = finish_at or 4
    assert frames == list(range(expected_count))
    assert [kind for kind, _payload in messages] == ["ANIM_START", "ANIM_END"]
    assert messages[-1][1]["frames_emitted"] == expected_count
    assert messages[-1][1]["interrupted"] is (finish_at is not None)
    assert stop_path is not None and not stop_path.exists()
    assert fake_cfp.gopen == original_gopen
    assert fake_cfp.con == original_con


def test_animation_finish_with_real_cfplot(monkeypatch) -> None:
    worker._ensure_worker_runtime_loaded()
    messages = []
    stop_path = None
    finish_requested = True

    def send_message(kind, payload=None):
        nonlocal stop_path
        messages.append((kind, payload))
        if kind == "ANIM_START" and finish_requested:
            stop_path = Path(payload["stop_file"])
            with stop_path.open("r+b") as handle:
                handle.write(b"1")

    monkeypatch.setattr(worker, "send_to_gui", send_message)
    field = cf.example_field(2)[:3]
    finalize, _request_id = worker._configure_animation_streaming_for_exec()
    try:
        worker.cfp.gopen()
        worker.cfp.con(field, animation_axis="time", ptype=0)
    finally:
        finalize(None)
        worker.plt.close("all")

    frames = [payload for kind, payload in messages if kind == "ANIM_FRAME"]
    assert len(frames) == 1
    assert frames[0]["png_bytes"].startswith(b"\x89PNG")
    assert messages[-1][0] == "ANIM_END"
    assert messages[-1][1]["frames_emitted"] == 1
    assert messages[-1][1]["interrupted"] is True
    assert messages[0][1]["total_frames"] == 3
    assert stop_path is not None and not stop_path.exists()

    messages.clear()
    finish_requested = False
    finalize, _request_id = worker._configure_animation_streaming_for_exec()
    try:
        worker.cfp.gopen()
        worker.cfp.con(field, animation_axis="time", ptype=0)
    finally:
        finalize(None)
        worker.plt.close("all")
    assert len([payload for kind, payload in messages if kind == "ANIM_FRAME"]) == 3
    assert messages[-1][1]["frames_emitted"] == 3
    assert messages[-1][1]["interrupted"] is False


def test_emit_animation_frame_uses_tight_bbox_with_fixed_padding(monkeypatch) -> None:
    class _FakeFigure:
        def __init__(self) -> None:
            self.savefig_kwargs: dict[str, object] | None = None

        def get_dpi(self) -> float:
            return 100.0

        def savefig(self, buffer, **kwargs):
            self.savefig_kwargs = dict(kwargs)
            buffer.write(b"png")

    class _FakePlt:
        def __init__(self, fig: _FakeFigure) -> None:
            self._fig = fig

        def get_fignums(self):
            return [1]

        def figure(self, _num: int):
            return self._fig

    captured: list[tuple[str, object]] = []
    fake_fig = _FakeFigure()

    monkeypatch.setattr(worker, "_ensure_worker_runtime_loaded", lambda: None)
    monkeypatch.setattr(worker, "plt", _FakePlt(fake_fig), raising=False)
    monkeypatch.setattr(worker, "send_to_gui", lambda prefix, data=None: captured.append((prefix, data)))

    worker._emit_animation_frame(
        request_id="req",
        session_id="sess",
        frame_index=0,
        total_frames=1,
        frame_border_px=15,
    )

    assert fake_fig.savefig_kwargs is not None
    assert fake_fig.savefig_kwargs.get("bbox_inches") == "tight"
    assert fake_fig.savefig_kwargs.get("pad_inches") == 0.15
    assert captured and captured[0][0] == "ANIM_FRAME"


def test_emit_animation_frame_without_trim_uses_default_bbox(monkeypatch) -> None:
    class _FakeFigure:
        def __init__(self) -> None:
            self.savefig_kwargs: dict[str, object] | None = None

        def get_dpi(self) -> float:
            return 100.0

        def savefig(self, buffer, **kwargs):
            self.savefig_kwargs = dict(kwargs)
            buffer.write(b"png")

    class _FakePlt:
        def __init__(self, fig: _FakeFigure) -> None:
            self._fig = fig

        def get_fignums(self):
            return [1]

        def figure(self, _num: int):
            return self._fig

    captured: list[tuple[str, object]] = []
    fake_fig = _FakeFigure()

    monkeypatch.setattr(worker, "_ensure_worker_runtime_loaded", lambda: None)
    monkeypatch.setattr(worker, "plt", _FakePlt(fake_fig), raising=False)
    monkeypatch.setattr(worker, "send_to_gui", lambda prefix, data=None: captured.append((prefix, data)))

    worker._emit_animation_frame(
        request_id="req",
        session_id="sess",
        frame_index=0,
        total_frames=1,
        frame_border_px=15,
        trim_whitespace=False,
    )

    assert fake_fig.savefig_kwargs is not None
    assert "bbox_inches" not in fake_fig.savefig_kwargs
    assert "pad_inches" not in fake_fig.savefig_kwargs
    assert captured and captured[0][0] == "ANIM_FRAME"


def _build_example_netcdf_bytes(tmp_path: Path, *, tracking_id: str | None = None) -> bytes:
    """Create a tiny NetCDF payload from a cf example field for IO-oriented tests."""
    field = cf.example_field(0)
    if tracking_id:
        field.set_property("tracking_id", tracking_id)
    target = tmp_path / "example.nc"
    cf.write(field, str(target))
    return target.read_bytes()


def _field_identity_for_path(path: Path) -> str:
    """Return the worker metadata identity string for the first field in a file."""
    loaded = worker.cf.read(str(path))
    row = worker.cf_interface.field_info(list(loaded))[0]
    return str(row["identity"])


def _derived_identity_for_unary(field: object, operation: str = "grad") -> str:
    """Return metadata identity for a real unary-derived field."""
    fields = [field.copy()]
    rows = worker.cf_interface.append_unary_xy_field_operation(fields, 0, operation)
    return str(rows[0]["identity"])


def test_prepare_remote_session_reuses_cached_entry(monkeypatch) -> None:
    worker.remote_session_pool.clear()
    fake_fs = _FakeFilesystem()
    created: list[tuple[str, object]] = []

    monkeypatch.setattr(
        worker,
        "create_filesystem",
        lambda spec, log=None, cache=None: created.append((spec.protocol, cache)) or fake_fs,
    )
    monkeypatch.setattr(worker, "_send_remote_status", lambda *args, **kwargs: None)

    descriptor = {
        "protocol": "sftp",
        "storage_options": {"host": "alpha.example.org"},
        "root_path": ".",
        "display_name": "SSH",
        "uri_scheme": "ssh",
        "uri_authority": "alpha.example.org",
        "proxy_jump": None,
        "cache": {},
    }

    first = worker._prepare_remote_session(
        session_id="session-1",
        descriptor_hash="hash-1",
        descriptor=descriptor,
    )
    second = worker._prepare_remote_session(
        session_id="session-2",
        descriptor_hash="hash-1",
        descriptor=descriptor,
    )

    assert first is second
    assert second.session_id == "session-2"
    assert created == [("sftp", {})]


def test_read_remote_fields_uses_filesystem_keyword(tmp_path: Path) -> None:
    fake_fs = _FakeFilesystem(payload=_build_example_netcdf_bytes(tmp_path))
    entry = worker.RemoteSessionEntry(
        session_id="session-1",
        descriptor_hash="hash-1",
        descriptor={"protocol": "sftp"},
        filesystem=fake_fs,
    )

    fields = worker._read_remote_fields(
        entry=entry,
        descriptor={"protocol": "sftp"},
        datasets="/data/file.nc",
    )

    assert len(fields) == 1
    assert hasattr(fields[0], "identity")
    assert fake_fs.open_calls == [("/data/file.nc", "rb")]


def test_remote_append_keeps_previous_field_readable(tmp_path: Path, monkeypatch) -> None:
    import xconv2.cf_interface as cf_interface

    class _TrackingFilesystem(_FakeFilesystem):
        def __init__(self, payload: bytes) -> None:
            super().__init__(payload)
            self.handles = []

        def open(self, path: str, mode: str):
            handle = super().open(path, mode)
            self.handles.append(handle)
            return handle

    filesystem = _TrackingFilesystem(_build_example_netcdf_bytes(tmp_path))
    entry = worker.RemoteSessionEntry(
        session_id="session", descriptor_hash="hash",
        descriptor={"protocol": "sftp"}, filesystem=filesystem,
    )
    monkeypatch.setattr(worker, "_prepare_remote_session", lambda **_kwargs: entry)
    monkeypatch.setattr(worker, "_ensure_worker_runtime_loaded", lambda: None)
    monkeypatch.setattr(worker, "cf_interface", cf_interface, raising=False)
    monkeypatch.setattr(worker, "send_to_gui", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker, "worker_globals", {})
    payload = {
        "session_id": "session", "descriptor_hash": "hash",
        "descriptor": {"protocol": "sftp"},
    }
    try:
        worker._handle_control_task("REMOTE_OPEN", {**payload, "uri": "ssh://host/one.nc", "path": "one.nc"})
        worker._handle_control_task(
            "REMOTE_OPEN",
            {**payload, "uri": "ssh://host/two.nc", "path": "two.nc", "append": True},
        )
        assert len(worker.worker_globals["f"]) == 2
        assert not filesystem.handles[0].closed
        assert worker.worker_globals["f"][0].array.shape == cf.example_field(0).shape
    finally:
        entry.session.close()


def test_session_cleanup_retains_live_remote_fields(monkeypatch) -> None:
    import time
    import weakref

    field = cf.example_field(0)
    entry = worker.RemoteSessionEntry(
        session_id="session", descriptor_hash="hash",
        descriptor={"protocol": "sftp"}, filesystem=_FakeFilesystem(),
    )
    entry.field_refs.append(weakref.ref(field))
    entry.last_used = time.monotonic() - worker.REMOTE_SESSION_TTL_SECONDS - 1
    monkeypatch.setattr(worker, "remote_session_pool", {"hash": entry})
    worker._cleanup_remote_session_pool()
    assert worker.remote_session_pool["hash"] is entry
    del field
    worker._cleanup_remote_session_pool()
    assert "hash" not in worker.remote_session_pool


def test_remote_open_reports_cfa_fragment_access_warning(tmp_path: Path, monkeypatch) -> None:
    fragment = tmp_path / "fragment.nc"
    aggregate = tmp_path / "aggregate.nc"
    cf.write(cf.example_field(0), str(fragment))
    field = cf.read(str(fragment), cfa_write="field")[0]
    cf.write(field, str(aggregate), cfa={"constructs": "field", "uri": "absolute"})
    fake_fs = _FakeFilesystem(aggregate.read_bytes())
    descriptor = {"protocol": "s3"}
    entry = worker.RemoteSessionEntry(
        session_id="session-1",
        descriptor_hash="hash-1",
        descriptor=descriptor,
        filesystem=fake_fs,
    )
    messages = []
    monkeypatch.setattr(worker, "_prepare_remote_session", lambda **_kwargs: entry)
    monkeypatch.setattr(worker, "send_to_gui", lambda prefix, data=None: messages.append((prefix, data)))
    monkeypatch.setattr(worker, "worker_globals", {})
    try:
        worker._handle_control_task(
            "REMOTE_OPEN",
            {
                "session_id": "session-1",
                "descriptor_hash": "hash-1",
                "descriptor": descriptor,
                "uri": "s3://bucket/aggregate.nc",
                "path": "bucket/aggregate.nc",
            },
        )
        result = next(data for prefix, data in messages if prefix == "REMOTE_OPEN_RESULT")
        assert result["ok"] is True
        assert "CFA fragments" in result["warning"]
    finally:
        entry.session.close()


def test_read_remote_fields_supports_multiple_paths(tmp_path: Path) -> None:
    fake_fs = _FakeFilesystem(payload=_build_example_netcdf_bytes(tmp_path))
    entry = worker.RemoteSessionEntry(
        session_id="session-1",
        descriptor_hash="hash-1",
        descriptor={"protocol": "sftp"},
        filesystem=fake_fs,
    )

    fields = worker._read_remote_fields(
        entry=entry,
        descriptor={"protocol": "sftp"},
        datasets=["/data/file-a.nc", "/data/file-b.nc"],
    )

    assert len(fields) == 2
    assert all(hasattr(field, "identity") for field in fields)
    assert fake_fs.open_calls == [
        ("/data/file-a.nc", "rb"),
        ("/data/file-b.nc", "rb"),
    ]


@pytest.mark.skipif(
    shutil.which("weed") is None,
    reason="S3 integration requires the native SeaweedFS 'weed' binary on PATH; no Docker is used.",
)
@pytest.mark.integration
def test_read_remote_fields_from_s3_via_seaweedfs(s3_service, temp_bucket) -> None:
    """_read_remote_fields returns real cf fields when given a live SeaweedFS S3 filesystem."""
    sample_file = Path(__file__).resolve().parents[1] / "data" / "test1.nc"
    object_name = "test1.nc"
    s3_service.upload_file(temp_bucket, object_name, str(sample_file))

    descriptor = {
        "protocol": "s3",
        "storage_options": {
            "key": S3_ACCESS_KEY,
            "secret": S3_SECRET_KEY,
            "client_kwargs": {"endpoint_url": s3_service.endpoint_url},
        },
        "root_path": "",
        "display_name": "seaweedfs-test",
        "uri_scheme": "s3",
        "uri_authority": "",
        "proxy_jump": None,
    }

    worker.remote_session_pool.clear()
    original_send_to_gui = worker.send_to_gui
    try:
        worker.send_to_gui = lambda prefix, data=None: None
        entry = worker._prepare_remote_session(
            session_id="integration-tasks-session",
            descriptor_hash="integration-tasks-hash",
            descriptor=descriptor,
        )
        fields = worker._read_remote_fields(
            entry=entry,
            descriptor=descriptor,
            datasets=f"{temp_bucket}/{object_name}",
        )
    finally:
        worker.send_to_gui = original_send_to_gui
        worker.remote_session_pool.clear()

    assert fields


def test_normalize_remote_datasets_for_http_overlap_prefix() -> None:
    normalized = worker._normalize_remote_datasets_for_cf_read(
        descriptor={
            "protocol": "http",
            "root_path": "http://server/public/canari",
        },
        datasets="/public/canari/file.nc",
    )

    assert normalized == "http://server/public/canari/file.nc"


def test_normalize_remote_datasets_for_http_relative_path() -> None:
    normalized = worker._normalize_remote_datasets_for_cf_read(
        descriptor={
            "protocol": "http",
            "root_path": "http://server/public/canari",
        },
        datasets="file.nc",
    )

    assert normalized == "http://server/public/canari/file.nc"


def test_normalize_remote_datasets_for_http_list() -> None:
    normalized = worker._normalize_remote_datasets_for_cf_read(
        descriptor={
            "protocol": "http",
            "root_path": "http://server/public/canari",
        },
        datasets=["/public/canari/a.nc", "b.nc"],
    )

    assert normalized == [
        "http://server/public/canari/a.nc",
        "http://server/public/canari/b.nc",
    ]


def test_apply_worker_logging_configuration_updates_remote_runtime_state() -> None:
    original = worker.RemoteAccessSession.logging_configuration()
    pyfive_logger = logging.getLogger("pyfive")
    original_pyfive_level = pyfive_logger.level
    try:
        worker._apply_worker_logging_configuration(
            scope_levels={
                "all": "WARNING",
                "pyfive": "DEBUG",
                "xconv2": "INFO",
            },
        )

        updated = worker.RemoteAccessSession.logging_configuration()
        assert updated.scope_level("all") == logging.WARNING
        assert updated.scope_level("pyfive") == logging.DEBUG
        assert updated.scope_level("xconv2") == logging.INFO
        assert pyfive_logger.level == logging.DEBUG
    finally:
        worker._apply_worker_logging_configuration(
            scope_levels=original.scope_levels,
        )
        pyfive_logger.setLevel(original_pyfive_level)


def test_handle_control_task_logging_configure_forwards_runtime_settings(monkeypatch) -> None:
    calls: list[dict[str, object]] = []
    messages: list[tuple[str, object | None]] = []

    monkeypatch.setattr(
        worker,
        "_apply_worker_logging_configuration",
        lambda **kwargs: calls.append(kwargs),
    )
    monkeypatch.setattr(worker, "send_to_gui", lambda prefix, data=None: messages.append((prefix, data)))

    worker._handle_control_task(
        "LOGGING_CONFIGURE",
        {
            "scope_levels": {
                "all": "ERROR",
                "xconv2": "DEBUG",
            },
        },
    )

    assert calls == [
        {
            "scope_levels": {
                "all": "ERROR",
                "xconv2": "DEBUG",
            },
        }
    ]
    assert messages == [("STATUS:Logging configuration updated", None)]


def test_handle_save_provenance_task_writes_internal_slice(tmp_path: Path, monkeypatch) -> None:
    destination = tmp_path / "slice.json"
    source_path = tmp_path / "source.nc"
    source_field = cf.example_field(0)
    cf.write(source_field, str(source_path))
    source_identity = _field_identity_for_path(source_path)
    derived_identity = _derived_identity_for_unary(source_field, "grad")

    payload = {
        "schema_version": 1,
        "session_id": "session-1",
        "saved_at": "2026-06-09T00:00:00Z",
        "operations": [
            {
                "kind": "unary_xy",
                "field_index": 0,
                "field_ref": {
                    "identity": source_identity,
                    "source_file": str(source_path),
                    "generated": False,
                    "occurrence": 1,
                },
                "operation": "grad",
                "source_file": str(source_path),
            }
        ],
        "selected_field_refs": [
            {
                "identity": derived_identity,
                "source_file": "",
                "generated": True,
                "occurrence": 1,
            }
        ],
        "remote_open_requests": [],
        "destination": str(destination),
        "output_format": "xconv-json",
    }

    messages: list[tuple[str, object | None]] = []
    monkeypatch.setattr(worker, "send_to_gui", lambda prefix, data=None: messages.append((prefix, data)))

    worker._handle_save_provenance_task(payload)

    saved = json.loads(destination.read_text(encoding="utf-8"))
    assert saved["session_id"] == "session-1"
    assert len(saved["operations"]) == 1
    assert saved["operations"][0]["kind"] == "unary_xy"
    assert messages[-1][0].startswith("STATUS:Saved selected provenance")


def test_handle_save_provenance_task_writes_shareable_s3_uri_in_prov_json(
    tmp_path: Path,
    monkeypatch,
) -> None:
    destination = tmp_path / "slice.prov.json"
    source_field = cf.example_field(0)
    source_field.set_property("tracking_id", "track-xyz-789")

    # Build identity using the same metadata path the worker uses.
    source_identity = str(worker.cf_interface.field_info([source_field])[0]["identity"])
    derived_identity = _derived_identity_for_unary(source_field, "grad")

    monkeypatch.setattr(
        worker,
        "_prepare_remote_session",
        lambda **_kwargs: worker.RemoteSessionEntry(
            session_id="session-remote",
            descriptor_hash="hash-remote",
            descriptor={"protocol": "s3"},
            filesystem=_FakeFilesystem(),
        ),
    )
    monkeypatch.setattr(
        worker,
        "_read_remote_fields",
        lambda **_kwargs: [source_field],
    )

    payload = {
        "schema_version": 1,
        "session_id": "session-1",
        "saved_at": "2026-06-09T00:00:00Z",
        "operations": [
            {
                "kind": "unary_xy",
                "field_index": 0,
                "field_ref": {
                    "identity": source_identity,
                    "source_file": "s3://bnl/CMIP6-test.nc",
                    "generated": False,
                    "occurrence": 1,
                },
                "operation": "grad",
                "source_file": "s3://bnl/CMIP6-test.nc",
            }
        ],
        "selected_field_refs": [
            {
                "identity": derived_identity,
                "source_file": "",
                "generated": True,
                "occurrence": 1,
            }
        ],
        "remote_open_requests": [
            {
                "uri": "s3://bnl/CMIP6-test.nc",
                "session_id": "session-remote",
                "descriptor_hash": "hash-remote",
                "descriptor": {
                    "protocol": "s3",
                    "storage_options": {
                        "client_kwargs": {
                            "endpoint_url": "https://object.example.org",
                        },
                    },
                    "root_path": "",
                    "display_name": "S3",
                    "uri_scheme": "s3",
                    "uri_authority": "",
                    "proxy_jump": None,
                },
                "paths": ["bnl/CMIP6-test.nc"],
            }
        ],
        "destination": str(destination),
        "output_format": "prov-json",
    }

    messages: list[tuple[str, object | None]] = []
    monkeypatch.setattr(worker, "send_to_gui", lambda prefix, data=None: messages.append((prefix, data)))

    worker._handle_save_provenance_task(payload)

    saved = json.loads(destination.read_text(encoding="utf-8"))
    entities = saved["entity"]
    assert isinstance(entities, dict)
    source_entities = [
        attrs
        for entity_id, attrs in entities.items()
        if isinstance(entity_id, str)
        and entity_id.startswith("xconv:source_")
        and isinstance(attrs, dict)
    ]
    assert len(source_entities) == 1
    assert source_entities[0]["xconv:uri"] == "s3://object.example.org/bnl/CMIP6-test.nc"
    assert source_entities[0]["dcterms:identifier"] == "track-xyz-789"

    activities = saved["activity"]
    assert isinstance(activities, dict)
    workflow_blob = activities["xconv:session_session-1"]["xconv:workflow_json"]
    assert isinstance(workflow_blob, str)
    assert '"source_file": "s3://bnl/CMIP6-test.nc"' in workflow_blob
    assert '"runtime_versions"' in workflow_blob
    assert '"cf_python"' in workflow_blob
    assert '"xconv2"' in workflow_blob

    agents = saved["agent"]
    assert isinstance(agents, dict)
    software_agent = agents["xconv:xconv2"]
    assert isinstance(software_agent.get("xconv:xconv2_version"), str)
    assert software_agent.get("xconv:xconv2_version")
    assert isinstance(software_agent.get("xconv:cf_python_version"), str)
    assert software_agent.get("xconv:cf_python_version")
    assert messages[-1][0].startswith("STATUS:Saved selected provenance")