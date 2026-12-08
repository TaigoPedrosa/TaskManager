import json
from pathlib import Path

from claims_estate import make_estate
from lifecycle_estate import add, gated, stored
from support.owned import tok

from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.models import Node
from taskmanager.core.status import Action, Event, Status
from taskmanager.engine import selection
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import ModelsConfig
from taskmanager.engine.discovery import discover
from taskmanager.engine.routing import model_for
from taskmanager.engine.selection.candidates import _STAGE
from taskmanager.engine.simulate import _ACTION_OF_STATUS, _EVENT_OF, simulate


def failed_estate(estate: Path, models: ModelsConfig, acceptable: list[str]) -> Claims:
    config = gated("api").model_copy(update={"models": models})
    claims = make_estate(estate, config=config)
    add(claims, "T1", models=acceptable)
    for _ in range(3):
        claims.start("T1", "agent-1", "s1")
        claims.release("T1", token=tok(claims, "T1"))
    for dep in claims.nodes.get_dependencies("T1"):
        claims.nodes.remove_relation("T1", dep, RelationType.DEPENDS_ON)
    n = stored(claims, "T1")
    assert n.status == Status.FAILED
    return claims


def test_an_investigation_runs_on_the_first_strong_model_whatever_the_node_accepts() -> None:
    models = ModelsConfig(default="cfg-default", merge="cfg-merge", strong=["big-1", "big-2"])
    node = Node(id="N1", kind=NodeKind.TASK, title="N1", acceptable_models=["small", "mid"])
    assert model_for(Action.INVESTIGATE, node, 0, models) == "big-1"


def test_discovery_offers_a_failed_node_its_investigation_and_counts_it_as_strong(
    estate: Path,
) -> None:
    claims = failed_estate(estate, ModelsConfig(strong=["big-1"]), ["small"])

    found, _ = selection.candidates(
        claims.snapshots.build(), None, models=claims.config.models, next_step=claims.next_step
    )
    assert [(c.node.id, c.action, c.model) for c in found] == [("T1", Action.INVESTIGATE, "big-1")]

    payload, _ = discover(claims, specs=None, session="s1", slots=10, max_strong=0)
    assert "T1: no free strong-model slot" in json.loads(payload)["held"]

    payload, _ = discover(claims, specs=None, session="s1", slots=10, max_strong=1)
    chosen = json.loads(payload)["chosen"]
    assert [(e["id"], e["action"], e["route"]) for e in chosen] == [("T1", "investigate", "big-1")]


def test_an_investigation_sorts_with_fix() -> None:
    assert _STAGE[Action.INVESTIGATE] == _STAGE[Action.FIX]


def test_simulation_plays_an_investigation_to_its_resume_point(estate: Path) -> None:
    claims = failed_estate(estate, ModelsConfig(), ["standard"])
    assert _EVENT_OF[Action.INVESTIGATE] == Event.COMPLETE
    assert _ACTION_OF_STATUS[Status.INVESTIGATING] == Action.INVESTIGATE

    waves = simulate(claims.snapshots.build(), 2, 10, 10, None, models=claims.config.models)

    first = waves[0].entries[0]
    assert (first.id, first.action, first.status_before) == (
        "T1",
        Action.INVESTIGATE,
        Status.FAILED,
    )
    assert waves[1].entries[0].action == Action.IMPLEMENT
