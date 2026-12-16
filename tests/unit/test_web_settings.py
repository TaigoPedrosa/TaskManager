import hashlib
from pathlib import Path

import pytest

from taskmanager.engine.config import ConfigError, ConfigStore
from taskmanager.web.settings import config_hash, settings_document


@pytest.fixture
def store(estate: Path) -> ConfigStore:
    found = ConfigStore(estate)
    found.path.unlink(missing_ok=True)
    return found


def test_the_hash_is_empty_while_there_is_no_file_and_the_files_sha256_after(
    estate: Path, store: ConfigStore
) -> None:
    assert config_hash(estate) == ""

    store.set("max_step_failures", "5")

    assert config_hash(estate) == hashlib.sha256(store.path.read_bytes()).hexdigest()


def test_the_document_holds_the_stored_file_the_overriding_variables_and_the_writable_keys(
    estate: Path, store: ConfigStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.set("max_step_failures", "5")
    monkeypatch.setenv("TM_LEASE_TTL", "60")

    document = settings_document(estate)

    assert document["stored"] == store.stored()
    assert "max_step_failures" in document["editable"]
    assert document["hash"] == config_hash(estate)
    assert document["repos"] == sorted(store.stored().get("repos") or {})
    assert document["harnesses"] == []
    assert document["env"] == {"lease_ttl": "TM_LEASE_TTL"}


def test_a_file_that_does_not_parse_raises_a_config_error(estate: Path, store: ConfigStore) -> None:
    store.path.write_text("dispatch: [unclosed\n", encoding="utf-8")

    with pytest.raises(ConfigError):
        settings_document(estate)
