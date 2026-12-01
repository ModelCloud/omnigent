"""Readiness handling for a codex app-server that is still backfilling."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from omnigent.harnesses.codex_native import app_server as app_server_module
from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerSilentStartTimeout,
    CodexNativeAppServer,
    _any_backfill_lease_running,
    _recover_orphaned_codex_backfill_lease,
)
from tests.harnesses.codex_native.app_server._support import (
    _fake_trust_policy_hooks,
    _FakeStartupClient,
    _set_codex_version,
    _test_app_server,
)


def _write_lease(codex_home: Path, *, status: str = "running", updated_at: int = 123) -> Path:
    """Create a state db whose single backfill row carries *status*."""
    codex_home.mkdir(parents=True, exist_ok=True)
    db_path = codex_home / "state_5.sqlite"
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "create table backfill_state ("
            "id integer primary key, status text, last_watermark text,"
            " last_success_at integer, updated_at integer)"
        )
        connection.execute(
            "insert into backfill_state values (1, ?, null, 0, ?)", (status, updated_at)
        )
        connection.commit()
    finally:
        connection.close()
    return db_path


def _read_updated_at(db_path: Path) -> int:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return connection.execute("select updated_at from backfill_state").fetchone()[0]
    finally:
        connection.close()


def test_any_backfill_lease_running_reads_the_private_home(tmp_path: Path) -> None:
    """A running lease is visible; a completed one and an empty home are not."""
    running = tmp_path / "running"
    _write_lease(running)
    completed = tmp_path / "completed"
    _write_lease(completed, status="complete")
    empty = tmp_path / "empty"
    empty.mkdir()

    assert _any_backfill_lease_running(running) is True
    assert _any_backfill_lease_running(completed) is False
    assert _any_backfill_lease_running(empty) is False


def test_recovery_expires_the_lease_after_a_respawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The respawn path knows it killed the owner, so it expires the lease."""
    codex_home = tmp_path / "codex-home"
    db_path = _write_lease(codex_home)
    # Even a still-visible process must not veto the expiry: the caller killed it.
    monkeypatch.setattr(
        app_server_module, "codex_native_process_alive_for_state_dir", lambda _state_dir: True
    )

    assert (
        _recover_orphaned_codex_backfill_lease(
            codex_home, tmp_path / "bridge", assume_owner_dead=True
        )
        is True
    )
    assert _read_updated_at(db_path) == 0


async def test_readiness_waits_for_a_running_backfill_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backfilling app-server extends the budget instead of being killed."""
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    server = _test_app_server(tmp_path, codex_home, bridge_dir, workspace)
    # A live process that never answers: exactly the backfilling shape.
    server.proc = Mock(returncode=None)
    server.listen_url = "ws://127.0.0.1:1"

    probes: list[Path] = []

    def _running(home: Path) -> bool:
        probes.append(home)
        return True

    monkeypatch.setattr(app_server_module, "_any_backfill_lease_running", _running)
    monkeypatch.setattr(app_server_module, "_APP_SERVER_READY_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(app_server_module, "_APP_SERVER_BACKFILL_EXTENSION_SECONDS", 0.0)
    monkeypatch.setattr(app_server_module, "_APP_SERVER_BACKFILL_EXTENSIONS", 3)

    with pytest.raises(CodexAppServerSilentStartTimeout):
        await server._wait_until_ready()

    # One probe per extension, and the budget is never probed once the
    # extensions are spent.
    assert len(probes) == 3


async def test_silent_start_respawn_expires_the_killed_backfill_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The respawn clears the lease its own kill orphaned, so it can backfill."""
    source_home = tmp_path / "source-codex-home"
    source_home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    _set_codex_version(monkeypatch, (0, 147, 0))
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", _fake_trust_policy_hooks)

    codex_home = tmp_path / "codex-home"
    db_path = _write_lease(codex_home, status="running", updated_at=123)
    # A just-killed app-server can still look alive to the process scan; the
    # respawn path must expire the lease anyway.
    monkeypatch.setattr(
        app_server_module, "codex_native_process_alive_for_state_dir", lambda _state_dir: True
    )

    leases_at_spawn: list[int] = []

    async def _spawn_spy(self: CodexNativeAppServer, resolved_listen: str) -> None:
        leases_at_spawn.append(_read_updated_at(db_path))
        proc = AsyncMock()
        proc.returncode = None
        proc.pid = 4242
        proc.wait = AsyncMock()
        self.proc = proc
        self.recent_stderr = []
        self.stderr_task = None

    monkeypatch.setattr(CodexNativeAppServer, "_spawn_app_server_process", _spawn_spy)
    monkeypatch.setattr(app_server_module, "_terminate_process_tree", lambda *_args: None)

    readiness_calls: list[int] = []

    async def _ready(self: CodexNativeAppServer) -> _FakeStartupClient:
        readiness_calls.append(1)
        if len(readiness_calls) == 1:
            raise CodexAppServerSilentStartTimeout(
                "silent",
                0,  # recent_stderr_bytes
                "ConnectionRefusedError",
            )
        return _FakeStartupClient()

    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", _ready)

    server = _test_app_server(tmp_path, codex_home, tmp_path / "bridge", workspace)
    server.reconcile_process_registry = False
    await server.start()
    try:
        # The first spawn inherits the lease; the respawn must see it expired.
        assert leases_at_spawn == [123, 0]
    finally:
        await server.close()
