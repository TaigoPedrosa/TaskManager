"""`lifecycle_estate.make_estate` over the template estate copy: `init_all` costs half a second."""

import gc
import shutil
import warnings
from pathlib import Path

import pytest
import yaml
from lifecycle_estate import gated, make_repo
from support.closing import closed_with_test
from support.seeds import checkpoint

from taskmanager.db.connection import DatabaseManager
from taskmanager.engine.archive import archived_repo
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import ProjectConfig


def make_estate(
    estate: Path, repos: tuple[str, ...] = ("api",), config: ProjectConfig | None = None
) -> Claims:
    """Gives the `estate` fixture's copy a repository per name, `config` as the file the claims
    open from, and a ledger with no event: `tm init` wrote the first ones."""
    with (
        DatabaseManager(estate / ".taskmanager") as manager,
        manager.get_ledger_connection() as conn,
    ):
        conn.execute("DELETE FROM ledger_events")
        conn.execute("DELETE FROM sqlite_sequence WHERE name = 'ledger_events'")
        conn.commit()
    for name in repos:
        make_repo(estate, name)
    cfg = config or gated(*repos)
    (estate / ".taskmanager" / "config.yaml").write_text(
        yaml.safe_dump(cfg.model_dump(mode="json", exclude_defaults=True))
    )
    return closed_with_test(Claims.open(estate, cfg))


_ARCHIVED: dict[Path, Path] = {}


def archive_template(estate_template: Path, factory: pytest.TempPathFactory) -> Path:
    """The template estate with its `archive.db` made, since the first archive read builds it
    with a schema script that takes seconds. Built once per process, and never written to: a
    test copies it."""
    if estate_template not in _ARCHIVED:
        root = factory.mktemp("archived") / "estate"
        shutil.copytree(estate_template, root, symlinks=True)
        archived_repo(root)
        seal(root)
        _ARCHIVED[estate_template] = root
    return _ARCHIVED[estate_template]


def seal(root: Path) -> None:
    """Folds every write-ahead log into its database, so a copy of `root` is the whole of it."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ResourceWarning)
        gc.collect()
    checkpoint(root)
    for log in root.rglob("*.db-*"):
        log.unlink()


def copy_estate(template: Path, destination: Path) -> Path:
    root = destination / "estate"
    shutil.copytree(template, root, symlinks=True)
    return root
