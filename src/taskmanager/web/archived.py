"""The archived specs as the web reads them: the same view and bodies as the hot estate,
built over `archive.db`."""

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.archive import archived_repo
from taskmanager.engine.snapshot import DisplayView, SnapshotBuilder
from taskmanager.web.bodies import BodyRepos, build_bodies

type Stores = tuple[DisplayView, BodyRepos]


def archive_stores(
    root: Path, cache: CacheRepository, condition_ttl: int, assets_dir: Path
) -> Stores:
    nodes = archived_repo(root)
    jobs = JobRepository(nodes.db)
    view = DisplayView(
        SnapshotBuilder(nodes, RuntimeRepository(nodes.db), jobs), cache, condition_ttl
    )
    return view, BodyRepos(nodes, jobs, cache, condition_ttl, assets_dir, "a")


def bodies_with_archive(
    view: DisplayView, repos: BodyRepos, ids: Sequence[str], cold: Callable[[], Stores]
) -> dict[str, dict[str, Any]]:
    """The bodies of `ids` from the hot estate, and those it does not hold from the archive. The
    archive is opened only when an id is missing from the hot one."""
    bodies = build_bodies(view, ids, repos=repos)
    if missing := [i for i in dict.fromkeys(ids) if i not in bodies]:
        cold_view, cold_repos = cold()
        bodies |= build_bodies(cold_view, missing, repos=cold_repos)
    return bodies


def close_stores(stores: Stores) -> None:
    """Closes the manager `archive_stores` opened, which its view and bodies share."""
    stores[1].node_repo.db.close()


class ColdStores:
    """The archive's stores of one call: opened on the first read, closed by `close`."""

    def __init__(self, open_stores: Callable[[], Stores]) -> None:
        self._open = open_stores
        self._stores: Stores | None = None

    def __call__(self) -> Stores:
        if self._stores is None:
            self._stores = self._open()
        return self._stores

    def close(self) -> None:
        stores, self._stores = self._stores, None
        if stores is not None:
            close_stores(stores)
