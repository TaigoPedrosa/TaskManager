from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from taskmanager.cli.common import _config_store
from taskmanager.engine import config as config_module
from taskmanager.engine.config import READ_CACHE_PATHS, ConfigError, ConfigStore


def _estate(tmp_path: Path, text: str | None = None) -> Path:
    (tmp_path / ".taskmanager").mkdir(parents=True)
    if text is not None:
        (tmp_path / ".taskmanager" / "config.yaml").write_text(text, encoding="utf-8")
    return tmp_path


def _counting_loads():
    return patch.object(config_module.yaml, "safe_load", wraps=yaml.safe_load)


def test_a_config_file_is_parsed_once_while_its_bytes_stand(tmp_path: Path) -> None:
    root = _estate(tmp_path, "name: n\n")
    first, second = ConfigStore(root), ConfigStore(root)
    with _counting_loads() as loads:
        for store in (first, second, first, second):
            assert store.read() == {"name": "n"}
    assert loads.call_count == 1


def test_a_rewrite_the_file_s_stat_does_not_show_is_read_at_once(tmp_path: Path) -> None:
    root = _estate(tmp_path, "name: aa\n")
    store = ConfigStore(root)
    assert store.read() == {"name": "aa"}
    seen = store.path.stat()
    store.path.write_text("name: bb\n", encoding="utf-8")
    original = Path.stat

    def frozen(self: Path, *args: object, **kwargs: object):
        return seen if self == store.path else original(self, *args, **kwargs)

    with patch.object(Path, "stat", frozen):
        assert store.read() == {"name": "bb"}


def test_a_write_through_another_store_is_read_at_once(tmp_path: Path) -> None:
    root = _estate(tmp_path, "name: n\n")
    reader = ConfigStore(root)
    assert reader.read() == {"name": "n"}
    ConfigStore(root).set("name", "other")
    assert reader.read() == {"name": "other"}


def test_a_value_changed_on_the_first_read_s_dict_does_not_reach_the_next_read(
    tmp_path: Path,
) -> None:
    store = ConfigStore(_estate(tmp_path, "name: n\n"))
    store.read()["name"] = "changed"
    store.read()["name"] = "changed again"
    assert store.read() == {"name": "n"}


def test_a_refused_set_leaves_the_next_read_as_the_file_reads(tmp_path: Path) -> None:
    store = ConfigStore(_estate(tmp_path, "name: n\n"))
    with pytest.raises(ConfigError):
        store.set("dispatch.slots", "0")
    assert store.read() == {"name": "n"}


def test_a_missing_file_reads_empty_and_stores_nothing(tmp_path: Path) -> None:
    store = ConfigStore(_estate(tmp_path))
    assert store.read() == {}
    assert store.path not in config_module._READ_CACHE


def test_a_file_that_fails_to_parse_is_read_again_once_fixed(tmp_path: Path) -> None:
    store = ConfigStore(_estate(tmp_path, "name: [\n"))
    with pytest.raises(ConfigError):
        store.read()
    assert store.path not in config_module._READ_CACHE
    store.path.write_text("name: n\n", encoding="utf-8")
    assert store.read() == {"name": "n"}


def test_the_map_drops_the_oldest_path_past_256(tmp_path: Path) -> None:
    config_module._READ_CACHE.clear()
    stores = [
        ConfigStore(_estate(tmp_path / f"e{index}", "name: n\n"))
        for index in range(READ_CACHE_PATHS + 1)
    ]
    for store in stores:
        store.read()
    assert len(config_module._READ_CACHE) == READ_CACHE_PATHS
    with _counting_loads() as loads:
        stores[0].read()
    assert loads.call_count == 1


def test_effective_reads_the_file_once(tmp_path: Path) -> None:
    store = ConfigStore(_estate(tmp_path, "name: n\n"))
    with patch.object(ConfigStore, "read", autospec=True, side_effect=ConfigStore.read) as read:
        store.project()
    assert read.call_count == 1


def test_setting_the_archive_hours_through_the_cli_store_drops_the_replaced_key_by_replacing_the_file(
    fresh_estate: Path,
) -> None:
    store = _config_store(fresh_estate)
    store.path.write_text(yaml.safe_dump({"web": {"archive_after_days": 3}}), encoding="utf-8")
    before = store.path.stat().st_ino
    store.set("archive.automatically_after_hours", "48")
    assert "archive_after_days" not in store.path.read_text(encoding="utf-8")
    assert store.read()["archive.automatically_after_hours"] == 48
    assert store.path.stat().st_ino != before


def test_unsetting_a_replaced_key_through_the_cli_store_replaces_the_file(
    fresh_estate: Path,
) -> None:
    store = _config_store(fresh_estate)
    store.path.write_text(
        yaml.safe_dump({"name": "n", "web": {"archive_after_days": 3}}), encoding="utf-8"
    )
    before = store.path.stat().st_ino
    store.unset("web.archive_after_days")
    assert "archive_after_days" not in store.path.read_text(encoding="utf-8")
    assert store.path.stat().st_ino != before
