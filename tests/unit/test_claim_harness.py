import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from lifecycle_estate import add, gated, stored
from test_claims_codegraph import make_estate
from typer.testing import CliRunner

from taskmanager.cli.main import app as cli_app
from taskmanager.core.models import Job, Lease
from taskmanager.core.status import Action, JobKind, JobState, Outcome, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import HarnessConfig, ProjectConfig
from taskmanager.engine.discovery import discover
from taskmanager.engine.harnesses import HARNESSES
from taskmanager.engine.operations import OperationError
from taskmanager.engine.routing import resolve

CODEX_NOTE = "harness default: harnesses.codex.models.standard is unset"


def with_config(**update: Any) -> ProjectConfig:
    return gated("api").model_copy(update=update)


def start_cli(claims: Claims, *flags: str) -> Any:
    return CliRunner().invoke(
        cli_app,
        [
            "task", "start", "T1", "--agent", "a1", "--session", "s1",
            "--worktree-dir", str(claims.root / "api" / ".wt"), "--json", *flags,
            "-C", str(claims.root),
        ],
    )  # fmt: skip


def ledger_start(claims: Claims) -> dict[str, Any]:
    events = [e for e in claims.ops.ledger_repo.list_events("T1") if e.command == "task start"]
    assert len(events) == 1
    return events[0].payload


def batch(claims: Claims, **args: Any) -> dict[str, Any]:
    options: dict[str, Any] = {"specs": None, "session": "s1", "slots": 10, "max_strong": 10}
    options.update(args)
    payload, count = discover(claims, **options)
    data: dict[str, Any] = json.loads(payload)
    assert count == len(data["chosen"])
    return data


def hand_over(claims: Claims) -> None:
    """T1 reviewed and approved, its merge held by another agent and its land job waiting."""
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE)
    node = stored(claims, "T1")
    lease = Lease(
        task_id="T1",
        agent_id="other",
        session_id="s1",
        branch_name="tm/T1",
        ttl_seconds=3600,
        action=Action.MERGE,
    )
    assert claims.runtime.claim(
        lease, [], node.model_copy(update={"status": Status.MERGING, "claimed_from": node.status})
    )
    claims.jobs.create(
        Job(
            kind=JobKind.MERGE,
            node_id="T1",
            repo="api",
            target="main",
            state=JobState.NEEDS_AGENT,
            step="gate",
            worktree="/tmp/waiting-T1",
            result={"reason": "conflict", "source": "origin/main"},
        )
    )
    claims.runtime.park("T1")


@pytest.mark.parametrize("name", [n for n in HARNESSES if n != "claude-code"])
def test_a_listed_harness_with_no_profile_leaves_every_tier_to_its_own_default(name: str) -> None:
    config = ProjectConfig()

    assert [resolve(tier, name, config) for tier in ("light", "standard", "strong")] == [None] * 3


def test_a_tier_resolves_through_the_builtin_profile_then_the_configured_one_and_a_pin_stays() -> (
    None
):
    config = with_config(harnesses={"codex": HarnessConfig(models={"standard": "gpt-5-mini"})})
    unlisted = with_config(harnesses={"my-cli": HarnessConfig(models={"light": "tiny"})})

    assert resolve("standard", "claude-code", config) == "sonnet"
    assert resolve("standard", "codex", config) == "gpt-5-mini"
    assert resolve("strong", "codex", config) is None
    assert resolve("light", "my-cli", unlisted) == "tiny"
    assert resolve("standard", "my-cli", unlisted) is None
    assert resolve("claude-haiku-4", "codex", config) == "claude-haiku-4"


def test_a_claude_code_claim_prints_the_resolved_model_and_stores_the_tier(estate: Path) -> None:
    claims = make_estate(estate, config=gated("api"))
    add(claims, "T1")

    res = start_cli(claims, "--harness", "claude-code")

    assert res.exit_code == 0, res.output
    out = json.loads(res.stdout)
    assert (out["model"], out["route"]) == ("sonnet", "standard")
    assert "model_note" not in out
    lease = claims.runtime.get_lease("T1")
    assert lease is not None
    assert lease.route == "standard"
    assert ledger_start(claims) == {
        "action": "implement",
        "agent": "a1",
        "from": "READY",
        "route": "standard",
        "model": "sonnet",
        "harness": "claude-code",
    }


def test_a_claim_on_a_harness_with_no_profile_prints_null_the_note_and_records_the_harness(
    estate: Path,
) -> None:
    claims = make_estate(estate, config=gated("api"))
    add(claims, "T1")

    res = start_cli(claims, "--harness", "codex")

    assert res.exit_code == 0, res.output
    out = json.loads(res.stdout)
    assert (out["model"], out["route"], out["model_note"]) == (None, "standard", CODEX_NOTE)
    assert ledger_start(claims)["model"] is None
    assert ledger_start(claims)["route"] == "standard"
    assert ledger_start(claims)["harness"] == "codex"


def test_tm_config_set_harness_switches_the_default_a_claim_resolves_for(estate: Path) -> None:
    claims = make_estate(estate, config=gated("api"))
    add(claims, "T1")
    for key, value in (("harnesses.codex.models.standard", "gpt-5-mini"), ("harness", "codex")):
        done = CliRunner().invoke(cli_app, ["config", "set", key, value, "-C", str(claims.root)])
        assert done.exit_code == 0, done.output
    config = yaml.safe_load((claims.root / ".taskmanager" / "config.yaml").read_text())
    assert config["harness"] == "codex"

    res = start_cli(claims)

    assert res.exit_code == 0, res.output
    out = json.loads(res.stdout)
    assert out["model"] == "gpt-5-mini"
    assert "model_note" not in out


def test_an_unknown_harness_exits_two_names_the_profiles_and_writes_no_lease(
    estate: Path,
) -> None:
    claims = make_estate(estate, config=gated("api"))
    add(claims, "T1")

    res = start_cli(claims, "--harness", "nope")

    assert res.exit_code == 2
    text = " ".join(re.sub(r"[│╭╰╮╯─]", " ", res.output).split())
    assert "known profiles: antigravity, claude-code, codex, copilot, cursor, gemini, kiro" in text
    assert "tm config set harnesses.nope.models.<light|standard|strong>" in text
    assert claims.runtime.get_lease("T1") is None
    discovery = CliRunner().invoke(
        cli_app,
        ["wave", "discover", "--session", "s1", "--harness", "nope", "-C", str(claims.root)],
    )
    assert discovery.exit_code == 2


def test_the_engine_refuses_an_unknown_harness_before_any_lease_and_takes_a_configured_name(
    estate: Path,
) -> None:
    claims = make_estate(
        estate, config=with_config(harnesses={"my-cli": HarnessConfig(models={"light": "tiny"})})
    )
    add(claims, "T1")

    with pytest.raises(OperationError, match="unknown harness 'nope'"):
        claims.start("T1", "a1", "s1", harness="nope")
    assert claims.runtime.get_lease("T1") is None

    assert claims.start("T1", "a1", "s1", harness="my-cli").model is None


def test_an_unknown_config_harness_exits_two_on_a_claim_without_the_flag(estate: Path) -> None:
    claims = make_estate(estate, config=with_config(harness="nope"))
    add(claims, "T1")

    res = start_cli(claims)

    assert res.exit_code == 2
    assert claims.runtime.get_lease("T1") is None


def test_discovery_resolves_each_chosen_entry_for_the_harness_and_a_pin_is_its_own_route(
    estate: Path,
) -> None:
    claims = make_estate(
        estate,
        config=with_config(
            harness="codex", harnesses={"codex": HarnessConfig(models={"strong": "gpt-5"})}
        ),
    )
    add(claims, "T1")
    add(claims, "T2", models=["claude-haiku-4"])

    def entries(**args: Any) -> dict[str, tuple[Any, Any]]:
        return {e["id"]: (e["model"], e["route"]) for e in batch(claims, **args)["chosen"]}

    assert entries() == {"T1": (None, "standard"), "T2": ("claude-haiku-4", "claude-haiku-4")}
    assert entries(harness="claude-code") == {
        "T1": ("sonnet", "standard"),
        "T2": ("claude-haiku-4", "claude-haiku-4"),
    }


def test_discovery_lines_print_the_resolved_model_and_a_dash_for_a_null_one(
    estate: Path,
) -> None:
    claims = make_estate(
        estate, config=with_config(harnesses={"codex": HarnessConfig(models={"strong": "gpt-5"})})
    )
    add(claims, "T1")

    def lines(harness: str) -> str:
        res = CliRunner().invoke(
            cli_app,
            [
                "wave", "discover", "--session", "s1", "--lines", "--harness", harness,
                "-C", str(claims.root),
            ],
        )  # fmt: skip
        assert res.exit_code == 0, res.output
        return str(res.stdout.splitlines()[0])

    assert lines("claude-code").startswith("N T1 implement sonnet task ")
    assert lines("codex").startswith("N T1 implement - task ")


def test_discovery_counts_strong_slots_by_route_not_by_resolved_model(estate: Path) -> None:
    claims = make_estate(estate, config=gated("api"))
    add(claims, "T1", models=["strong"])

    payload, count = discover(claims, None, "s1", 5, 0, harness="claude-code")

    assert count == 0
    assert json.loads(payload)["held"] == ["T1: no free strong-model slot"]


@pytest.mark.parametrize(
    ("models", "model", "note"),
    [({"standard": "gpt-5-mini"}, "gpt-5-mini", None), ({"strong": "gpt-5"}, None, CODEX_NOTE)],
)
def test_a_handed_over_job_prints_its_model_resolved_for_the_harness(
    estate: Path, models: dict[str, str], model: str | None, note: str | None
) -> None:
    claims = make_estate(
        estate, config=with_config(harnesses={"codex": HarnessConfig(models=models)})
    )
    hand_over(claims)

    handed = claims.start("T1", "a1", "s1", harness="codex")

    assert handed.action == Action.MERGE
    assert (handed.model, handed.route, handed.model_note) == (model, "standard", note)
    lease = claims.runtime.get_lease("T1")
    assert lease is not None
    assert lease.route == "standard"


def test_every_harness_a_claim_records_has_a_colour_and_a_stats_filter() -> None:
    static = Path(__file__).parents[2] / "src/taskmanager/web/static"
    kit = (static / "js/kit.js").read_text()
    listed = re.search(r"STATS_HARNESSES = \[(.*?)\]", (static / "js/stats.js").read_text())
    assert listed is not None
    filters = set(re.findall(r"'([^']+)'", listed.group(1)))

    for name in HARNESSES:
        assert f".h-{name}{{color:var(--h-{name}-fg)" in kit, name
        assert name in filters, name
