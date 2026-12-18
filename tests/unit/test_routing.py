import json
from pathlib import Path

import pytest
from claims_estate import make_estate
from lifecycle_estate import add, gated

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Node
from taskmanager.core.status import Action, Outcome, Status
from taskmanager.engine.config import ConfigStore, ModelsConfig
from taskmanager.engine.discovery import discover
from taskmanager.engine.routing import TIERS, model_for, resolve
from taskmanager.engine.simulate import simulate

MODELS = ModelsConfig(default="cfg-default", merge="cfg-merge", strong=["big-1", "big-2"])


def node(
    kind: NodeKind = NodeKind.TASK,
    models: list[str] | None = None,
    review_models: list[str] | None = None,
    fix_for: Outcome | None = None,
) -> Node:
    return Node(
        id="N1",
        kind=kind,
        title="N1",
        acceptable_models=models or [],
        frontmatter={"review_models": review_models} if review_models else {},
        fix_for=fix_for,
    )


def test_a_claim_names_the_listed_model_id_verbatim() -> None:
    assert model_for(Action.IMPLEMENT, node(models=["gemini-3-pro", "big-1"]), 0, MODELS) == (
        "gemini-3-pro"
    )


@pytest.mark.parametrize(
    ("action", "kind", "models", "review_models", "fix_for", "fix_round", "expected"),
    [
        (Action.IMPLEMENT, NodeKind.TASK, [], [], None, 0, "cfg-default"),
        (Action.REVIEW, NodeKind.TASK, ["small", "big-1"], ["rev-a", "rev-b"], None, 0, "rev-a"),
        (Action.REVIEW, NodeKind.TASK, ["small", "big-1"], [], None, 0, "small"),
        (Action.REVIEW, NodeKind.PLAN, ["small", "gpt-9"], [], None, 0, "big-1"),
        (Action.REVIEW, NodeKind.SPEC, [], [], None, 0, "big-1"),
        (Action.FIX, NodeKind.TASK, ["big-1"], [], Outcome.MERGE_FAILED, 0, "cfg-merge"),
        (Action.MERGE, NodeKind.TASK, ["big-1"], [], None, 0, "cfg-merge"),
        (Action.SYNC, NodeKind.PLAN, ["big-1"], [], None, 0, "cfg-merge"),
    ],
)
def test_each_step_is_routed_to_a_model_id_from_the_node_or_config(
    action: Action,
    kind: NodeKind,
    models: list[str],
    review_models: list[str],
    fix_for: Outcome | None,
    fix_round: int,
    expected: str,
) -> None:
    built = node(kind, models, review_models, fix_for)
    assert model_for(action, built, fix_round, MODELS) == expected


@pytest.mark.parametrize(
    ("kind", "models", "fix_round", "expected"),
    [
        (NodeKind.TASK, ["small", "big-1"], 1, "small"),
        (NodeKind.TASK, ["small", "big-1"], 0, "small"),
        (NodeKind.TASK, ["small", "mid"], 1, "mid"),
        (NodeKind.TASK, ["light-1"], 1, "light-1"),
        (NodeKind.TASK, ["big-1"], 1, "big-1"),
        (NodeKind.TASK, ["big-1", "big-2"], 1, "big-1"),
        (NodeKind.TASK, [], 1, "cfg-default"),
        (NodeKind.PLAN, ["small", "big-1"], 2, "small"),
        (NodeKind.PLAN, ["small", "big-1"], 3, "big-1"),
    ],
)
def test_a_fix_runs_on_the_strongest_accepted_tier_below_strong(
    kind: NodeKind, models: list[str], fix_round: int, expected: str
) -> None:
    built = node(kind, models, [], Outcome.REJECT)
    assert model_for(Action.FIX, built, fix_round, MODELS) == expected


def test_a_sensitive_nodes_fix_runs_on_strong() -> None:
    built = node(NodeKind.TASK, ["small"], [], Outcome.REJECT)
    assert model_for(Action.FIX, built, 1, MODELS, sensitive=True) == "big-1"


def test_a_standard_and_strong_task_fixes_on_standard_under_the_default_config(
    estate: Path,
) -> None:
    claims = make_estate(estate, config=gated("api"))
    add(
        claims,
        "T1",
        review=True,
        fix=True,
        status=Status.REVIEWED,
        outcome=Outcome.REJECT,
        review_cycles=1,
        models=["standard", "strong"],
    )

    result = claims.start("T1", "fixer", "s1")

    assert (result.action, result.route) == (Action.FIX, "standard")


def test_a_blocked_answer_has_no_model() -> None:
    with pytest.raises(ValueError, match="no model runs"):
        model_for(Action.BLOCKED, node(), 0, MODELS)


def test_the_model_keys_default_to_tiers() -> None:
    assert ModelsConfig().model_dump() == {
        "default": "standard",
        "merge": "standard",
        "strong": ["strong"],
    }


def test_the_model_keys_are_set_through_config(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)
    store.set("models.default", "gemini-3-flash")
    store.set("models.strong", "[gemini-3-pro, gpt-9]")
    project = store.project()
    assert (project.models.default, project.models.merge, project.models.strong) == (
        "gemini-3-flash",
        "standard",
        ["gemini-3-pro", "gpt-9"],
    )


def test_an_id_listed_in_models_strong_counts_against_max_strong_and_another_does_not(
    estate: Path,
) -> None:
    config = gated("api").model_copy(update={"models": ModelsConfig(strong=["gemini-3-pro"])})
    claims = make_estate(estate, config=config)
    add(claims, "T1", models=["gemini-3-pro"], priority=90)
    add(claims, "T2", models=["strong"], priority=80)

    payload, _ = discover(claims, specs=None, session="s1", slots=10, max_strong=0)
    data = json.loads(payload)

    assert [(e["id"], e["route"]) for e in data["chosen"]] == [("T2", "strong")]
    assert "T1: no free strong-model slot" in data["held"]


def test_a_claim_and_a_simulated_wave_name_the_configured_default(estate: Path) -> None:
    models = ModelsConfig(default="gemini-3-flash")
    claims = make_estate(estate, config=gated("api").model_copy(update={"models": models}))
    add(claims, "T1")
    add(claims, "T2")

    assert claims.start("T1", "agent-1", "s1").model == "gemini-3-flash"
    waves = simulate(claims.snapshots.build(), 1, 10, 10, None, models=models)

    assert {entry.id: entry.model for entry in waves[0].entries} == {
        "T1": "gemini-3-flash",
        "T2": "gemini-3-flash",
    }


def test_the_tiers_run_cheapest_first() -> None:
    assert TIERS == ("light", "standard", "strong")


@pytest.mark.parametrize(
    ("action", "kind", "models", "expected"),
    [
        (Action.IMPLEMENT, NodeKind.TASK, [], "standard"),
        (Action.REVIEW, NodeKind.PLAN, ["standard", "strong"], "strong"),
        (Action.IMPLEMENT, NodeKind.TASK, ["claude-sonnet-5-5"], "claude-sonnet-5-5"),
        (Action.IMPLEMENT, NodeKind.TASK, ["gpt-6.1-sol"], "gpt-6.1-sol"),
    ],
)
def test_default_config_routes_by_tier_and_hands_a_pinned_id_back(
    action: Action, kind: NodeKind, models: list[str], expected: str
) -> None:
    assert model_for(action, node(kind=kind, models=models), 0, ModelsConfig()) == expected


def test_claude_code_resolves_each_tier_to_its_alias_and_a_configured_tier_overrides_it(
    tmp_path: Path,
) -> None:
    store = ConfigStore(tmp_path)
    cfg = store.project()
    assert [resolve(t, "claude-code", cfg) for t in TIERS] == ["haiku", "sonnet", "opus"]
    store.set("harnesses.claude-code.models.strong", "fable")
    cfg = store.project()
    assert [resolve(t, "claude-code", cfg) for t in TIERS] == ["haiku", "sonnet", "fable"]


def test_a_harness_with_no_profile_resolves_a_tier_to_none_until_it_is_configured(
    tmp_path: Path,
) -> None:
    store = ConfigStore(tmp_path)
    assert [resolve(t, "codex", store.project()) for t in TIERS] == [None, None, None]
    store.set("harnesses.codex.models.light", "gpt-6.1-mini")
    cfg = store.project()
    assert [resolve(t, "codex", cfg) for t in TIERS] == ["gpt-6.1-mini", None, None]
    assert resolve("light", "claude-code", cfg) == "haiku"


@pytest.mark.parametrize("harness", ["claude-code", "codex", "other"])
def test_a_pinned_id_resolves_to_itself_on_every_harness(harness: str, tmp_path: Path) -> None:
    assert resolve("gpt-6.1-sol", harness, ConfigStore(tmp_path).project()) == "gpt-6.1-sol"
