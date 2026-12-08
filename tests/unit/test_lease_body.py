from pathlib import Path

from lifecycle_estate import add, make_estate

from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.engine.claims import Claims
from taskmanager.engine.snapshot import DisplayView
from taskmanager.web.bodies import BodyRepos, build_bodies
from taskmanager.web.live import _runtime_parts


def _view_and_repos(claims: Claims) -> tuple[DisplayView, BodyRepos]:
    cache = CacheRepository(claims.nodes.db)
    view = DisplayView(claims.snapshots, cache, 300)
    repos = BodyRepos(
        node_repo=claims.nodes,
        job_repo=claims.jobs,
        cache=cache,
        condition_ttl=300,
        assets_dir=claims.root / ".taskmanager" / "assets",
    )
    return view, repos


def test_the_body_and_the_live_lease_part_send_the_agent_its_last_heartbeat_and_when_its_claim_was_ready(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path)
    add(claims, "S1", NodeKind.SPEC, repo=None)
    add(claims, "S1-P1", NodeKind.PLAN, parent="S1", repo=None)
    add(claims, "S1-P1-held", parent="S1-P1")
    add(claims, "S1-P1-idle", parent="S1-P1")
    assert claims.start("S1-P1-held", "agent-a", "s1").action == Action.IMPLEMENT
    held = claims.runtime.get_lease("S1-P1-held")
    assert held is not None
    view, repos = _view_and_repos(claims)
    ids = ["S1-P1-held", "S1-P1-idle"]

    bodies = build_bodies(view, ids, repos=repos)
    parts = _runtime_parts(repos, view.snapshot.graph_data(), ids)

    assert held.claim_ready_at is not None
    expected = {
        "agent_id": "agent-a",
        "last_heartbeat": held.last_heartbeat.isoformat(),
        "claim_ready_at": held.claim_ready_at.isoformat(),
    }
    assert bodies["S1-P1-held"]["lease"] == expected
    assert parts["S1-P1-held"]["lease"] == expected
    assert bodies["S1-P1-idle"]["lease"] is None
    assert parts["S1-P1-idle"]["lease"] is None
