from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from taskmanager.core.enums import (
    EmbeddingProviderType,
    ImportFormat,
    LedgerCommand,
    LockType,
    NodeKind,
    RecommendationStrategy,
    RelationType,
    RenderView,
    SearchTargetType,
    TransferMode,
    VerificationType,
)
from taskmanager.core.models import (
    FileLock,
    Lease,
    LedgerEvent,
    Node,
    NodeRelation,
    NodeSection,
    NodeVerification,
)
from taskmanager.core.status import Action, DecisionStatus, Outcome, Status


def test_enums_values() -> None:
    assert NodeKind.SPEC.value == "spec"
    assert NodeKind.PLAN.value == "plan"
    assert NodeKind.TASK.value == "task"

    assert [s.value for s in Status][:3] == ["READY", "IMPLEMENTING", "IMPLEMENTED"]
    assert [s.value for s in DecisionStatus] == ["OPEN", "ANSWERED", "WITHDRAWN"]

    assert RelationType.CONTAINS.value == "contains"
    assert RelationType.DEPENDS_ON.value == "depends_on"
    assert RelationType.BLOCKS.value == "blocks"
    assert RelationType.SUPERSEDES.value == "supersedes"

    assert VerificationType.FILE_EXISTS.value == "file_exists"
    assert VerificationType.FILE_ABSENT.value == "file_absent"
    assert VerificationType.SYMBOL_SIGNATURE.value == "symbol_signature"
    assert VerificationType.AST_EXPORT.value == "ast_export"
    assert VerificationType.TEST_COMMAND.value == "test_command"
    assert VerificationType.CODEGRAPH_QUERY.value == "codegraph_query"

    assert [m.value for m in LockType] == ["exclusive", "shared"]

    assert TransferMode.ALL.value == "all"
    assert TransferMode.NONE.value == "none"
    assert TransferMode.CUSTOM.value == "custom"

    assert RecommendationStrategy.BALANCED.value == "balanced"
    assert RecommendationStrategy.UNBLOCK_FIRST.value == "unblock-first"
    assert RecommendationStrategy.FINISH_PLANS.value == "finish-plans"
    assert RecommendationStrategy.PRIORITY_STRICT.value == "priority-strict"

    assert RenderView.SUMMARY.value == "summary"
    assert RenderView.SUBAGENT.value == "subagent"
    assert RenderView.FULL.value == "full"

    assert ImportFormat.JSON.value == "json"
    assert ImportFormat.YAML.value == "yaml"
    assert ImportFormat.MARKDOWN.value == "markdown"

    assert LedgerCommand.INIT.value == "init"
    assert LedgerCommand.SPEC_ADD.value == "spec_add"
    assert LedgerCommand.TASK_START.value == "task_start"

    assert SearchTargetType.TITLE.value == "title"
    assert SearchTargetType.SECTION.value == "section"
    assert SearchTargetType.OVERVIEW.value == "overview"

    assert EmbeddingProviderType.MOCK.value == "mock"
    assert EmbeddingProviderType.OPENAI.value == "openai"


def test_node_instantiation_defaults() -> None:
    node = Node(id="AUTH-T01", kind=NodeKind.TASK, title="Test Node")
    assert node.id == "AUTH-T01"
    assert node.kind == NodeKind.TASK
    assert node.title == "Test Node"
    assert node.status == Status.READY
    assert node.priority == 50
    assert node.target_repo is None
    assert node.acceptable_models == []
    assert node.frontmatter == {}
    assert node.investigations == 0
    assert node.resume_at is None
    assert isinstance(node.created_at, datetime)
    assert isinstance(node.updated_at, datetime)


def test_node_instantiation_explicit() -> None:
    now = datetime.now(tz=UTC)
    node = Node(
        id="AUTH-T01",
        kind=NodeKind.TASK,
        title="Implement JWT token verification",
        status=Status.IMPLEMENTING,
        claimed_from=Status.READY,
        priority=80,
        target_repo="auth-service",
        acceptable_models=["claude-3-7-sonnet", "gemini-3.8-flash"],
        frontmatter={"risk": "high"},
        created_at=now,
        updated_at=now,
    )
    assert node.id == "AUTH-T01"
    assert node.kind == NodeKind.TASK
    assert node.priority == 80
    assert node.status == Status.IMPLEMENTING
    assert node.target_repo == "auth-service"
    assert len(node.acceptable_models) == 2
    assert node.frontmatter == {"risk": "high"}
    assert node.created_at == now
    assert node.updated_at == now


def test_node_priority_bounds() -> None:
    Node(id="AUTH-T01", kind=NodeKind.TASK, title="Valid min", priority=1)
    Node(id="AUTH-T02", kind=NodeKind.TASK, title="Valid max", priority=100)

    with pytest.raises(ValidationError):
        Node(id="AUTH-T03", kind=NodeKind.TASK, title="Too low", priority=0)

    with pytest.raises(ValidationError):
        Node(id="AUTH-T04", kind=NodeKind.TASK, title="Too high", priority=101)


def test_node_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        Node(id="AUTH-T01", kind=NodeKind.TASK, title="Extra", unknown_field="invalid")  # type: ignore[call-arg]


def test_node_section() -> None:
    section = NodeSection(
        node_id="AUTH-T01",
        section_key="steps",
        ordinal=1,
        header="### Implementation Steps",
        content="- [ ] Step 1",
    )
    assert section.node_id == "AUTH-T01"
    assert section.section_key == "steps"
    assert section.ordinal == 1
    assert section.header == "### Implementation Steps"
    assert section.content == "- [ ] Step 1"


def test_node_relation() -> None:
    rel = NodeRelation(
        source_id="AUTH-P01",
        target_id="AUTH-T01",
        relation_type=RelationType.CONTAINS,
        metadata={"strict": True},
    )
    assert rel.source_id == "AUTH-P01"
    assert rel.target_id == "AUTH-T01"
    assert rel.relation_type == RelationType.CONTAINS
    assert rel.metadata == {"strict": True}


def test_node_relation_defaults() -> None:
    rel = NodeRelation(
        source_id="AUTH-P01",
        target_id="AUTH-T01",
        relation_type=RelationType.DEPENDS_ON,
    )
    assert rel.metadata == {}


def test_node_verification() -> None:
    verification = NodeVerification(
        node_id="AUTH-T01",
        verification_type=VerificationType.FILE_EXISTS,
        target_path="src/auth/jwt.py",
        expected_pattern="def verify_jwt",
        codegraph_query_json='{"symbol": "verify_jwt"}',
    )
    assert verification.id is None
    assert verification.node_id == "AUTH-T01"
    assert verification.verification_type == VerificationType.FILE_EXISTS
    assert verification.target_path == "src/auth/jwt.py"
    assert verification.expected_pattern == "def verify_jwt"
    assert verification.codegraph_query_json == '{"symbol": "verify_jwt"}'


def test_lease() -> None:
    now = datetime.now(tz=UTC)
    lease = Lease(
        task_id="AUTH-T01",
        agent_id="agent-123",
        session_id="session-456",
        account_id="acc-1",
        worktree_path="/path/to/worktree",
        branch_name="tm/AUTH-T01",
        acquired_at=now,
        last_heartbeat=now,
        ttl_seconds=300,
    )
    assert lease.task_id == "AUTH-T01"
    assert lease.agent_id == "agent-123"
    assert lease.session_id == "session-456"
    assert lease.account_id == "acc-1"
    assert lease.worktree_path == "/path/to/worktree"
    assert lease.branch_name == "tm/AUTH-T01"
    assert lease.acquired_at == now
    assert lease.last_heartbeat == now
    assert lease.ttl_seconds == 300


def test_a_lease_holds_an_investigation_and_never_a_blocked_claim() -> None:
    lease = Lease(task_id="T", agent_id="a", session_id="s", branch_name="b", action="investigate")
    assert lease.action == Action.INVESTIGATE
    with pytest.raises(ValidationError, match="action"):
        Lease(task_id="T", agent_id="a", session_id="s", branch_name="b", action="blocked")


def test_a_file_lock_is_the_whole_file_exclusive_unless_it_names_a_scope_and_mode() -> None:
    lock = FileLock(domain="AUTH", file_path="api:src/auth/jwt.py", task_id="AUTH-T01")
    assert (lock.domain, lock.scope, lock.lock_type) == ("AUTH", "", LockType.EXCLUSIVE)
    assert lock.key == "api:src/auth/jwt.py"

    shared = FileLock(
        domain="AUTH",
        file_path="api:src/auth/jwt.py",
        scope="::Token",
        task_id="AUTH-T01",
        lock_type=LockType.SHARED,
    )
    assert shared.key == "api:src/auth/jwt.py::Token"
    assert shared.lock_type.value == "shared"


def test_ledger_event() -> None:
    event = LedgerEvent(
        actor_id="agent-123",
        command=LedgerCommand.TASK_ADD,
        target_id="AUTH-T01",
        payload={"title": "Test"},
        diff={"status": ["NOT_STARTED", "IMPLEMENTING"]},
    )
    assert event.id is None
    assert event.actor_id == "agent-123"
    assert event.command == LedgerCommand.TASK_ADD
    assert str(event.command) == "task_add"
    assert event.target_id == "AUTH-T01"
    assert event.payload == {"title": "Test"}
    assert event.diff == {"status": ["NOT_STARTED", "IMPLEMENTING"]}
    assert isinstance(event.timestamp, datetime)


UNREADABLE_CYCLES = [
    pytest.param({"status": Status.IMPLEMENTING}, "claimed_from", id="step-without-claimed-from"),
    pytest.param(
        {"status": Status.READY, "claimed_from": Status.READY},
        "claimed_from",
        id="claimed-from-outside-a-step",
    ),
    pytest.param({"status": Status.REVIEWED}, "outcome", id="reviewed-without-outcome"),
    pytest.param(
        {"status": Status.FIXED, "outcome": Outcome.REJECT}, "fix_for", id="fixed-without-fix-for"
    ),
    pytest.param(
        {"status": Status.FAILED, "resume_at": Status.MERGING},
        "resume_at MERGING",
        id="resume-at-a-step",
    ),
    pytest.param(
        {"status": Status.FAILED, "resume_at": Status.COMPLETED},
        "resume_at COMPLETED",
        id="resume-at-completed",
    ),
    pytest.param(
        {"status": Status.INVESTIGATING, "claimed_from": Status.READY},
        "INVESTIGATING is claimed from READY",
        id="investigation-claimed-from-outside-a-failure",
    ),
    pytest.param(
        {"status": Status.IMPLEMENTING, "claimed_from": Status.FAILED},
        "IMPLEMENTING is claimed from FAILED",
        id="failure-claimed-into-a-step-but-investigation",
    ),
]


@pytest.mark.parametrize(("fields", "named"), UNREADABLE_CYCLES)
def test_a_node_refuses_a_cycle_the_lifecycle_cannot_read(
    fields: dict[str, object], named: str
) -> None:
    with pytest.raises(ValidationError, match=named):
        Node(id="T", kind=NodeKind.TASK, title="T", **fields)  # type: ignore[arg-type]


def test_every_readable_cycle_shape_is_accepted() -> None:
    Node(
        id="T",
        kind=NodeKind.TASK,
        title="T",
        status=Status.FIXED,
        outcome=Outcome.APPROVE,
        fix_for=Outcome.APPROVE,
    )
    Node(id="T", kind=NodeKind.TASK, title="T", status=Status.REVIEWING, claimed_from=Status.FIXED)
    Node(id="T", kind=NodeKind.TASK, title="T", status=Status.REVIEWED, outcome=Outcome.REJECT)
    Node(
        id="T",
        kind=NodeKind.TASK,
        title="T",
        status=Status.FIXED,
        outcome=Outcome.MERGE_FAILED,
        fix_for=Outcome.MERGE_FAILED,
    )
    for resume in (Status.READY, Status.IMPLEMENTED, Status.REVIEWED, Status.FIXED, Status.LANDED):
        Node(id="T", kind=NodeKind.TASK, title="T", status=Status.FAILED, resume_at=resume)
    Node(
        id="T",
        kind=NodeKind.TASK,
        title="T",
        status=Status.INVESTIGATING,
        claimed_from=Status.FAILED,
        investigations=2,
        resume_at=Status.REVIEWED,
    )


def test_a_node_refuses_a_negative_investigation_count() -> None:
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        Node(id="T", kind=NodeKind.TASK, title="T", investigations=-1)


@pytest.mark.parametrize(
    "fields",
    [
        {"status": Status.REVIEWED, "outcome": Outcome.REJECT},
        {"status": Status.SUPERSEDED},
        {"status": Status.READY},
    ],
    ids=["reviewed", "superseded", "ready"],
)
def test_a_node_off_failed_drops_where_it_would_resume(fields: dict[str, object]) -> None:
    built = Node(id="T", kind=NodeKind.TASK, title="T", resume_at=Status.REVIEWED, **fields)  # type: ignore[arg-type]
    failed = Node(
        id="T", kind=NodeKind.TASK, title="T", status=Status.FAILED, resume_at=Status.REVIEWED
    )
    copied = failed.model_copy(update=fields).checked()

    assert (built.resume_at, copied.resume_at) == (None, None)


def test_a_spec_reviews_and_fixes_by_default_and_a_plan_does_not() -> None:
    spec = Node(id="S", kind=NodeKind.SPEC, title="t")
    plan = Node(id="P", kind=NodeKind.PLAN, title="t")

    assert (spec.review, spec.fix) == (True, True)
    assert (plan.review, plan.fix) == (False, False)
