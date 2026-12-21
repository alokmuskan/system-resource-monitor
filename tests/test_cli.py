"""CLI commands run through ``main`` with injected fakes (no real time, no real server)."""

from __future__ import annotations

import json

from conftest import FakeClock, ScriptedSource

from resmon.cli import _fmt_bytes, main
from resmon.storage import repository
from resmon.storage.db import connect


def invoke(tmp_path, *argv: str, **kwargs):
    config = tmp_path / "config.toml"
    config.write_text(
        f'[storage]\npath = "{(tmp_path / "resmon.db").as_posix()}"\n'
        f'[logging]\npath = "{(tmp_path / "resmon.log").as_posix()}"\n'
    )
    out: list[str] = []
    err: list[str] = []
    code = main(["--config", str(config), *argv], stdout=out.append, stderr=err.append,
                **kwargs)
    return code, "\n".join(out), "\n".join(err)


def test_fmt_bytes_uses_binary_units() -> None:
    assert _fmt_bytes(None) == "n/a"
    assert _fmt_bytes(512) == "512 B"
    assert _fmt_bytes(1536) == "1.5 KiB"
    assert _fmt_bytes(5 * 1024**3) == "5.0 GiB"


def test_probe_json_touches_no_database(tmp_path) -> None:
    code, out, _ = invoke(tmp_path, "probe", "--count", "2", "--json",
                          source=ScriptedSource([12.0]), clock=FakeClock())
    assert code == 0
    payload = json.loads(out)
    assert len(payload) == 2 and payload[0]["cpu_percent"] == 12.0
    assert not (tmp_path / "resmon.db").exists()


def test_collect_count_then_db_commands(tmp_path) -> None:
    code, _, err = invoke(tmp_path, "collect", "--count", "4", "--interval-ms", "1000",
                          source=ScriptedSource([10.0]), clock=FakeClock())
    assert code == 0, err
    assert "4 samples written" in err
    con = connect(tmp_path / "resmon.db")
    assert repository.table_counts(con)["samples"] == 4
    con.close()

    code, out, _ = invoke(tmp_path, "db", "check")
    assert code == 0 and out.startswith("ok:")
    code, out, _ = invoke(tmp_path, "db", "stats")
    assert code == 0 and "4 rows" in out and "baseline" in out
    code, out, _ = invoke(tmp_path, "db", "prune", "--dry-run")
    assert code == 0 and out.startswith("would delete: samples=0")


def test_db_commands_require_existing_database(tmp_path) -> None:
    code, _, err = invoke(tmp_path, "db", "stats")
    assert code == 1 and "not found" in err
    code, out, _ = invoke(tmp_path, "db", "init")
    assert code == 0 and "schema version 4" in out


def test_invalid_config_exits_2(tmp_path) -> None:
    code, _, err = invoke(tmp_path, "probe", "--interval-ms", "1")
    assert code == 2 and "interval_ms" in err
