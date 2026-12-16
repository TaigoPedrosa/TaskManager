from typing import ClassVar

import pytest

from taskmanager.core.lockscope import lock_domain
from taskmanager.core.status import Action, DecisionStatus, Merge, Status

PARENT = Merge.PARENT


class Tree:
    """S1 and S2 are specs; P1 and P2 are plans under S1 and P3 is one under S2; T1 and T2 sit
    under P1, T3 under P2, T4 under P3; L is a task landing straight on its target."""

    rows: ClassVar[dict[str, tuple[str | None, Merge]]] = {
        "S1": (None, Merge.SPEC),
        "S2": (None, Merge.SPEC),
        "P1": ("S1", PARENT),
        "P2": ("S1", PARENT),
        "P3": ("S2", PARENT),
        "T1": ("P1", PARENT),
        "T2": ("P1", PARENT),
        "T3": ("P2", PARENT),
        "T4": ("P3", PARENT),
        "L1": ("P1", Merge.SPEC),
        "L2": ("P2", Merge.SPEC),
    }
    tops: ClassVar[dict[str, str]] = {"S1": "main", "S2": "dev"}

    def parent(self, node_id: str) -> str | None:
        return self.rows[node_id][0]

    def merge(self, node_id: str) -> Merge:
        return self.rows[node_id][1]

    def status(self, node_id: str) -> Status | DecisionStatus:
        return Status.READY

    def top(self, node_id: str) -> str:
        while (parent := self.rows[node_id][0]) is not None:
            node_id = parent
        return self.tops[node_id]

    def on_target(self, node_id: str) -> bool:
        return False

    def children(self, node_id: str) -> list[str]:
        return [n for n, (parent, _) in self.rows.items() if parent == node_id]


def domain(node: str, action: Action = Action.IMPLEMENT) -> str:
    return lock_domain(Tree(), node, action)


def test_two_tasks_under_one_plan_share_the_plan_as_their_domain() -> None:
    assert domain("T1") == domain("T2") == "P1"


def test_tasks_in_two_plans_or_two_specs_have_their_own_plans_as_domains() -> None:
    assert domain("T1") != domain("T3")
    assert domain("T3") == "P2"
    assert domain("T4") == "P3"


def test_two_tasks_landing_straight_on_one_target_share_its_top_domain() -> None:
    assert domain("L1") == domain("L2") == "TOP:main"


def test_a_fix_of_a_task_has_the_domain_of_its_implement() -> None:
    assert domain("T1", Action.FIX) == domain("T1")


def test_a_fix_of_a_container_has_the_container_as_its_domain() -> None:
    assert domain("P1", Action.FIX) == "P1"
    assert domain("P1", Action.FIX) == domain("T1")
    assert domain("S1", Action.FIX) == "S1"


@pytest.mark.parametrize("action", [Action.REVIEW, Action.MERGE, Action.SYNC, Action.BLOCKED])
def test_a_step_that_edits_nothing_has_no_domain(action: Action) -> None:
    with pytest.raises(ValueError, match="holds no lock domain"):
        domain("T1", action)
