"""Seeding a private CODEX_HOME from the source home's state db."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from omnigent.inner.codex_executor import (
    _codex_state_db_backfill_complete,
    _populate_codex_home_config,
    _seed_codex_state_db,
)


def _write_state_db(path: Path, status: str) -> None:
    """Create a minimal Codex state db carrying one backfill row."""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "create table backfill_state ("
            "id integer primary key, status text, last_watermark text,"
            " last_success_at integer, updated_at integer)"
        )
        connection.execute("insert into backfill_state values (1, ?, null, 0, 0)", (status,))
        connection.commit()
    finally:
        connection.close()


def _read_status(db_path: Path) -> str:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return connection.execute("select status from backfill_state").fetchone()[0]
    finally:
        connection.close()


def test_seeds_a_completed_state_db_into_an_empty_home(tmp_path: Path) -> None:
    """A finished source index is copied so codex skips the full re-backfill."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    target.mkdir()
    _write_state_db(source / "state_5.sqlite", "complete")

    assert _seed_codex_state_db(target, source) is True
    assert _read_status(target / "state_5.sqlite") == "complete"


def test_skips_a_source_db_that_is_still_backfilling(tmp_path: Path) -> None:
    """A running source lease cannot be claimed from another process, so it is not copied."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    target.mkdir()
    _write_state_db(source / "state_5.sqlite", "running")

    assert _seed_codex_state_db(target, source) is False
    assert not (target / "state_5.sqlite").exists()


def test_never_overwrites_a_resumed_home(tmp_path: Path) -> None:
    """A home that already owns a db keeps it, even when the source is completed."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    target.mkdir()
    _write_state_db(source / "state_5.sqlite", "complete")
    _write_state_db(target / "state_5.sqlite", "running")

    assert _seed_codex_state_db(target, source) is False
    assert _read_status(target / "state_5.sqlite") == "running"


def test_uses_the_highest_state_db_generation(tmp_path: Path) -> None:
    """Codex keeps several schema generations; the newest completed one wins."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    target.mkdir()
    _write_state_db(source / "state_4.sqlite", "complete")
    _write_state_db(source / "state_6.sqlite", "complete")
    _write_state_db(source / "state_5.sqlite", "running")

    assert _seed_codex_state_db(target, source) is True
    assert (target / "state_6.sqlite").is_file()
    assert not (target / "state_4.sqlite").exists()


def test_missing_source_home_is_not_an_error(tmp_path: Path) -> None:
    """A source home with no state db leaves the private home untouched."""
    target = tmp_path / "target"
    target.mkdir()

    assert _seed_codex_state_db(target, tmp_path / "absent") is False


def test_backfill_complete_requires_the_row_to_read_complete(tmp_path: Path) -> None:
    """Only an explicit ``complete`` row counts; running and unreadable dbs do not."""
    complete = tmp_path / "complete.sqlite"
    running = tmp_path / "running.sqlite"
    _write_state_db(complete, "complete")
    _write_state_db(running, "running")

    assert _codex_state_db_backfill_complete(complete) is True
    assert _codex_state_db_backfill_complete(running) is False
    assert _codex_state_db_backfill_complete(tmp_path / "absent.sqlite") is False
    assert _codex_state_db_backfill_complete(tmp_path / "not-a-db") is False


def test_home_preparation_seeds_the_state_db(tmp_path: Path) -> None:
    """Every private home built by the shared helper starts with the source index."""
    source = tmp_path / "source"
    target = tmp_path / "target"
    target.mkdir()
    _write_state_db(source / "state_5.sqlite", "complete")

    _populate_codex_home_config(target, source, minimal_config=True)

    assert _read_status(target / "state_5.sqlite") == "complete"
