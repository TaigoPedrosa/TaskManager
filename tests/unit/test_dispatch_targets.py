import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.engine.config import ConfigError, ConfigStore

runner = CliRunner()

REPO = Path(__file__).resolve().parents[2]
DISPATCHER_SKILL = REPO / "plugin/skills/dispatcher/SKILL.md"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    assert runner.invoke(app, ["init", "-C", str(tmp_path)]).exit_code == 0
    return tmp_path


def tm(root: Path, *args: str) -> tuple[int, str]:
    res = runner.invoke(app, [*args, "-C", str(root)])
    return res.exit_code, res.output


def test_config_list_shows_the_width_keys_and_no_tick_budget(root: Path) -> None:
    _, out = tm(root, "config", "list")
    assert "tick_min" not in out and "tick_max" not in out
    assert "tick_budget" not in out
    assert "dispatch.slots = 10  (default)" in out
    assert "dispatch.max_strong = 5  (default)" in out
    assert "dispatch.wave_size = 10  (default)" in out


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("dispatch.slots", "12"),
        ("dispatch.max_strong", "2"),
        ("dispatch.wave_size", "5"),
    ],
)
def test_each_dispatch_key_is_settable_and_sourced_like_any_other(
    root: Path, key: str, value: str
) -> None:
    assert tm(root, "config", "set", key, value)[0] == 0
    assert tm(root, "config", "get", key) == (0, f"{value}\n")
    assert ConfigStore(root).resolve(key).source == "config"


@pytest.mark.parametrize("key", ["dispatch.slots", "dispatch.max_strong", "dispatch.wave_size"])
def test_a_non_positive_dispatch_value_is_refused_and_writes_nothing(root: Path, key: str) -> None:
    code, out = tm(root, "config", "set", key, "0")
    assert code == 1
    assert "Traceback" not in out
    assert len(out.strip().splitlines()) == 1
    assert not ConfigStore(root).path.exists()


def test_wave_size_above_slots_is_refused_naming_the_slots_command(root: Path) -> None:
    code, out = tm(root, "config", "set", "dispatch.wave_size", "12")
    assert code == 1
    assert out.strip().splitlines() == [
        (
            "dispatch.wave_size: wave_size must not exceed slots (12 > 10); "
            "run tm config set dispatch.slots 12 first"
        )
    ]
    assert not ConfigStore(root).path.exists()


def test_slots_below_wave_size_is_refused_naming_the_wave_size_command(root: Path) -> None:
    code, out = tm(root, "config", "set", "dispatch.slots", "9")
    assert code == 1
    assert out.strip().splitlines() == [
        (
            "dispatch.slots: slots must not be below wave_size (9 < 10); "
            "run tm config set dispatch.wave_size 9 first"
        )
    ]
    assert not ConfigStore(root).path.exists()


def test_tick_budget_is_refused_naming_dispatch_slots(root: Path) -> None:
    code, out = tm(root, "config", "set", "dispatch.tick_budget", "40")
    assert code == 1
    assert out.strip().splitlines() == [
        (
            "dispatch.tick_budget is replaced by dispatch.slots: a tick fills the estate's free "
            "slots; run tm config set dispatch.slots <n>"
        )
    ]
    assert not ConfigStore(root).path.exists()
    assert _config_rows(root) == []


def _config_rows(root: Path) -> list[object]:
    with closing(sqlite3.connect(root / ".taskmanager" / "audit.db")) as conn:
        return conn.execute("SELECT 1 FROM ledger_events WHERE command LIKE 'config %'").fetchall()


def test_a_config_holding_tick_budget_reads_without_it(root: Path) -> None:
    ConfigStore(root).path.write_text(
        "dispatch:\n  tick_budget: 40\n  wave_size: 4\n", encoding="utf-8"
    )
    code, out = tm(root, "config", "list")
    assert code == 0
    assert "tick_budget" not in out
    assert tm(root, "config", "get", "dispatch.wave_size") == (0, "4\n")


def _export_of_a_spec(root: Path, out: Path) -> Path:
    assert tm(root, "spec", "add", "S", "--slug", "S1")[0] == 0
    assert runner.invoke(app, ["export", str(out), "-C", str(root)]).exit_code == 0
    return out / "_config.json"


def _fresh(tmp_path: Path) -> Path:
    target = tmp_path / "target"
    target.mkdir()
    return target


def test_a_restore_of_an_export_holding_tick_budget_drops_it(root: Path, tmp_path: Path) -> None:
    settings = _export_of_a_spec(root, tmp_path / "out")
    settings.write_text(
        json.dumps({"dispatch": {"tick_budget": 40, "wave_size": 4}}), encoding="utf-8"
    )
    target = _fresh(tmp_path)

    res = runner.invoke(app, ["restore", str(tmp_path / "out"), "-C", str(target)])

    assert res.exit_code == 0, res.output
    assert tm(target, "config", "get", "dispatch.wave_size") == (0, "4\n")
    assert "tick_budget" not in tm(target, "config", "list")[1]
    assert "tick_budget" not in (target / ".taskmanager" / "config.yaml").read_text()


def test_a_restore_whose_settings_put_wave_size_above_slots_writes_no_node(
    root: Path, tmp_path: Path
) -> None:
    settings = _export_of_a_spec(root, tmp_path / "out")
    settings.write_text(json.dumps({"dispatch": {"wave_size": 20}}), encoding="utf-8")
    target = _fresh(tmp_path)
    assert tm(target, "init")[0] == 0
    config = target / ".taskmanager" / "config.yaml"
    before = hashlib.sha256(config.read_bytes()).hexdigest() if config.exists() else None

    res = runner.invoke(app, ["restore", str(tmp_path / "out"), "-C", str(target)])

    assert res.exit_code == 1
    assert "dispatch.wave_size" in res.output and "_config.json" in res.output
    assert len(res.output.strip().splitlines()) == 1
    assert "S1" not in tm(target, "task", "list")[1]
    after = hashlib.sha256(config.read_bytes()).hexdigest() if config.exists() else None
    assert after == before


def test_guide_dispatch_prints_the_default_width(root: Path) -> None:
    _, out = tm(root, "guide", "dispatch")
    assert "{{" not in out
    assert "tick_min" not in out and "tick_max" not in out
    text = " ".join(out.split())
    assert "`dispatch.slots` (10)" in text
    assert "`dispatch.max_strong` (5)" in text
    assert "`dispatch.wave_size` (10)" in text


def test_the_dispatch_guide_prints_the_set_width_keys(root: Path) -> None:
    assert tm(root, "config", "set", "dispatch.wave_size", "3")[0] == 0
    assert tm(root, "config", "set", "dispatch.slots", "7")[0] == 0
    assert tm(root, "config", "set", "dispatch.max_strong", "2")[0] == 0
    _, out = tm(root, "guide", "dispatch")
    text = " ".join(out.split())
    assert "{{" not in out
    assert "`dispatch.slots` (7)" in text
    assert "`dispatch.max_strong` (2)" in text
    assert "`dispatch.wave_size` (3)" in text


def test_guide_describes_the_staggered_tick(root: Path) -> None:
    _, out = tm(root, "guide", "dispatch")
    assert "tick_budget" not in out
    for needle in ("dispatch.slots", "dispatch.max_strong", "wave_size", "maxBatch", "staggered"):
        assert needle in out, needle


def test_dispatcher_skill_describes_the_staggered_tick() -> None:
    text = DISPATCHER_SKILL.read_text(encoding="utf-8")
    assert "tick_budget" not in text
    for needle in ("dispatch.slots", "dispatch.max_strong", "wave_size", "maxBatch", "staggered"):
        assert needle in text, needle


def test_replace_that_would_break_the_wave_bound_is_refused_and_writes_nothing(root: Path) -> None:
    store = ConfigStore(root)
    with pytest.raises(ConfigError):
        store.replace({"dispatch": {"wave_size": 50, "slots": 20}})
    assert not store.path.exists()


def test_a_stored_wave_size_above_the_default_slots_reads_with_slots_that_hold_it(
    root: Path,
) -> None:
    ConfigStore(root).path.write_text("dispatch:\n  wave_size: 20\n", encoding="utf-8")
    assert tm(root, "config", "get", "dispatch.slots") == (0, "20\n")


def test_an_export_of_an_estate_storing_wave_size_above_the_default_slots_restores(
    root: Path, tmp_path: Path
) -> None:
    ConfigStore(root).path.write_text("dispatch:\n  wave_size: 20\n", encoding="utf-8")
    _export_of_a_spec(root, tmp_path / "out")
    target = _fresh(tmp_path)

    res = runner.invoke(app, ["restore", str(tmp_path / "out"), "-C", str(target)])

    assert res.exit_code == 0, res.output
    assert tm(target, "config", "get", "dispatch.wave_size") == (0, "20\n")
    assert tm(target, "config", "get", "dispatch.slots") == (0, "20\n")


def test_a_stored_slots_is_kept_when_wave_size_is_set(root: Path) -> None:
    ConfigStore(root).path.write_text("dispatch:\n  slots: 30\n  wave_size: 20\n", encoding="utf-8")
    assert tm(root, "config", "get", "dispatch.slots") == (0, "30\n")
