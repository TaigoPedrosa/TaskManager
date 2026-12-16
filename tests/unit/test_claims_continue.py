"""A spec whose merge put one squashed commit on its target and then failed: the fix claim
continues `tm/S` with its target merged in, so every tip the branch had stays in its history."""

from pathlib import Path
from subprocess import CalledProcessError

import pytest
from lifecycle_estate import (
    Templates,
    add,
    attach_landing,
    commit,
    git,
    make_estate,
    on_branch,
    push_main,
    section,
    stored,
    unsynced,  # noqa: F401
)
from support.owned import tok

from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, JobState, Merge, Outcome, Status
from taskmanager.engine import git as gitops
from taskmanager.engine.claims import Claims
from taskmanager.engine.claims.result import ClaimResult
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.git import GitManager
from taskmanager.engine.operations import OperationError

TARGET = "origin/main"

pytestmark = pytest.mark.usefixtures("unsynced")


def build_landed(root: Path) -> Claims:
    """S, reviewed, merged onto main as one squash, recorded in its `:merge`."""
    repos = {
        "api": RepoConfig(
            push=True, gates={"main": Gate(failing_pattern=r"^(FAIL \S+)$", command="true")}
        )
    }
    claims = make_estate(root, config=ProjectConfig(repos=repos))
    landing = attach_landing(claims)
    add(
        claims,
        "S",
        NodeKind.SPEC,
        review=True,
        fix=True,
        status=Status.REVIEWED,
        outcome=Outcome.APPROVE,
        review_cycles=1,
    )
    add(claims, "T", parent="S", merge=Merge.PARENT, status=Status.DONE)
    api = claims.root / "api"
    on_branch(api, "tm/S", "f.py", "f\n")
    merge = claims.start("S", "merger", "s1")
    assert merge.action == Action.MERGE and merge.job is not None, merge
    assert landing.run(merge.job) == JobState.SUCCEEDED
    assert stored(claims, "S").status == Status.DONE
    assert claims.recorded_squashes("S")["api"] == git(api, "rev-parse", TARGET)
    return claims


@pytest.fixture(scope="module")
def templates(tmp_path_factory: pytest.TempPathFactory) -> Templates:
    return Templates(tmp_path_factory.mktemp("templates"))


@pytest.fixture
def landed(templates: Templates, tmp_path: Path) -> tuple[Claims, Path]:
    claims = templates.copy("landed", build_landed, tmp_path / "copy")
    return claims, claims.root / "api"


def merge_failed(claims: Claims) -> None:
    """S's merge failed in another repository after its squash reached main in api."""
    claims.nodes.save_node(
        stored(claims, "S").model_copy(
            update={"status": Status.REVIEWED, "outcome": Outcome.MERGE_FAILED}
        )
    )


def fix(claims: Claims) -> ClaimResult:
    result = claims.start("S", "fixer", "s1")
    assert result.action == Action.FIX, result
    return result


def merge_note(claims: Claims) -> str:
    return section(claims, "S", "merge")


def ancestor(repo: Path, a: str, b: str) -> bool:
    return gitops.is_ancestor(repo, a, b)


def leftover(claims: Claims, api: Path) -> Path:
    """The worktree of `tm/S` a container's implement leaves at the path its claims cut."""
    path = claims.root / claims.config.worktree_dir / "S" / "api"
    path.parent.mkdir(parents=True, exist_ok=True)
    git(api, "worktree", "add", "-q", str(path), "tm/S")
    return path


def test_a_merged_specs_fix_continues_its_branch_with_the_target_merged_in(
    landed: tuple[Claims, Path],
) -> None:
    claims, api = landed
    push_main(api, "later.py", "later\n")
    merge_failed(claims)
    old, head = git(api, "rev-parse", "tm/S"), git(api, "rev-parse", TARGET)

    result = fix(claims)

    new = git(api, "rev-parse", "tm/S")
    assert git(api, "branch", "--list", "tm/S@*") == ""
    assert ancestor(api, old, "tm/S") and ancestor(api, head, "tm/S")
    assert git(api, "rev-parse", "tm/S^{tree}") == git(api, "rev-parse", f"{TARGET}^{{tree}}")
    assert git(Path(result.worktrees["api"]), "rev-parse", "--abbrev-ref", "HEAD") == "tm/S"
    assert git(Path(result.worktrees["api"]), "rev-parse", "HEAD") == new
    note = merge_note(claims)
    assert f"api: tm/S continues from {old[:12]}, {TARGET} merged in at {new[:12]}" in note
    assert "retired:" not in note


def test_a_branch_the_target_already_holds_is_fast_forwarded(
    landed: tuple[Claims, Path], tmp_path: Path
) -> None:
    claims, api = landed
    old = git(api, "rev-parse", "tm/S")
    scratch = tmp_path / "taken"
    git(api, "worktree", "add", "-q", "--detach", str(scratch), TARGET)
    git(scratch, "merge", "-q", "--no-ff", "--no-edit", "tm/S")
    git(scratch, "push", "-q", "origin", "HEAD:main")
    git(api, "worktree", "remove", "--force", str(scratch))
    git(api, "fetch", "-q", "origin")
    head = git(api, "rev-parse", TARGET)
    merge_failed(claims)

    fix(claims)

    assert ancestor(api, old, head)
    assert git(api, "rev-parse", "tm/S") == head
    assert f"api: tm/S continues from {old[:12]}, fast-forwarded to {head[:12]}" in merge_note(
        claims
    )


def test_a_branch_already_holding_the_base_head_is_not_moved_notes_nothing_and_resets_to_completed(
    landed: tuple[Claims, Path],
) -> None:
    claims, api = landed
    push_main(api, "later.py", "later\n")
    merge_failed(claims)
    fix(claims)
    claims.release("S", token=tok(claims, "S"))
    continued, note = git(api, "rev-parse", "tm/S"), merge_note(claims)

    fix(claims)

    assert git(api, "rev-parse", "tm/S") == continued
    assert merge_note(claims) == note
    claims.release("S", token=tok(claims, "S"))
    assert claims.reset("S", Status.DONE, "the fix found nothing to change") == (Status.DONE)


def test_a_clean_leftover_worktree_moves_with_the_branch(landed: tuple[Claims, Path]) -> None:
    claims, api = landed
    push_main(api, "later.py", "later\n")
    path = leftover(claims, api)
    old = git(path, "rev-parse", "HEAD")
    merge_failed(claims)

    result = fix(claims)

    assert Path(result.worktrees["api"]) == path
    assert git(path, "rev-parse", "--abbrev-ref", "HEAD") == "tm/S"
    assert git(path, "rev-parse", "HEAD") == git(api, "rev-parse", "tm/S") != old
    assert git(path, "show", "HEAD:later.py") == "later"
    assert git(path, "status", "--porcelain", "--untracked-files=no") == ""


def test_a_dirty_leftover_worktree_is_set_aside_with_its_change_and_the_fix_gets_a_fresh_one(
    landed: tuple[Claims, Path],
) -> None:
    claims, api = landed
    push_main(api, "later.py", "later\n")
    path = leftover(claims, api)
    old = git(path, "rev-parse", "HEAD")
    (path / "f.py").write_text("half done\n")
    merge_failed(claims)

    result = fix(claims)

    aside = path.with_name("api@1")
    assert (aside / "f.py").read_text() == "half done\n"
    assert git(aside, "rev-parse", "HEAD") == old
    assert git(aside, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert Path(result.worktrees["api"]) == path
    assert git(path, "rev-parse", "--abbrev-ref", "HEAD") == "tm/S"
    assert git(path, "rev-parse", "HEAD") == git(api, "rev-parse", "tm/S") != old
    assert (path / "f.py").read_text() == "f\n"
    assert f"api: tm/S worktree with uncommitted changes kept at {aside}" in merge_note(claims)


def test_a_branch_moved_before_its_move_refuses_the_claim_naming_it(
    landed: tuple[Claims, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, api = landed
    push_main(api, "later.py", "later\n")
    merge_failed(claims)
    tip = git(api, "rev-parse", "tm/S")
    stale = git(api, "rev-parse", "tm/S~1")
    read = gitops.rev_parse

    def stale_tip(repo: Path, ref: str) -> str:
        return stale if ref == "refs/heads/tm/S" else read(repo, ref)

    monkeypatch.setattr(gitops, "rev_parse", stale_tip)

    with pytest.raises(OperationError, match="could not continue tm/S in api: ") as refused:
        claims.start("S", "fixer", "s1")

    assert refused.value.status_code == 409
    assert git(api, "rev-parse", "tm/S") == tip
    with pytest.raises(OperationError) as direct:
        claims._continue("S", "api", "tm/S", TARGET)
    assert str(direct.value) == str(direct.value).strip()


def test_a_target_that_edited_the_specs_line_again_still_continues_its_branch(
    landed: tuple[Claims, Path],
) -> None:
    claims, api = landed
    push_main(api, "f.py", "edited again\n")
    merge_failed(claims)
    old = git(api, "rev-parse", "tm/S")

    fix(claims)

    assert ancestor(api, old, "tm/S") and ancestor(api, TARGET, "tm/S")
    assert git(api, "show", "tm/S:f.py") == "edited again"


def test_an_absent_branch_is_not_continued(landed: tuple[Claims, Path]) -> None:
    claims, _ = landed

    assert claims._continue("S", "api", "tm/absent", TARGET) == []


def stale_read(monkeypatch: pytest.MonkeyPatch, branch: str, tip: str) -> None:
    """`_continue` reads `tip` for `branch`, as if the branch moved right after the read."""
    read = gitops.rev_parse

    def stale(repo: Path, ref: str) -> str:
        return tip if ref == f"refs/heads/{branch}" else read(repo, ref)

    monkeypatch.setattr(gitops, "rev_parse", stale)


def refused(claims: Claims) -> OperationError:
    with pytest.raises(OperationError, match="could not continue tm/S in api: ") as caught:
        claims.start("S", "fixer", "s1")
    assert caught.value.status_code == 409
    return caught.value


def test_a_worktree_whose_branch_moved_since_the_read_refuses_the_claim_and_stays_put(
    landed: tuple[Claims, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, api = landed
    push_main(api, "later.py", "later\n")
    path = leftover(claims, api)
    read = git(path, "rev-parse", "HEAD")
    git(path, "reset", "-q", "--hard", "HEAD~1")
    moved = git(api, "rev-parse", "tm/S")
    merge_failed(claims)
    stale_read(monkeypatch, "tm/S", read)

    refused(claims)

    assert git(api, "rev-parse", "tm/S") == moved
    assert git(path, "rev-parse", "--abbrev-ref", "HEAD") == "tm/S"
    assert not path.with_name("api@1").exists()


def test_a_worktree_whose_branch_gained_a_commit_since_the_read_refuses_the_claim(
    landed: tuple[Claims, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, api = landed
    push_main(api, "later.py", "later\n")
    path = leftover(claims, api)
    read = git(path, "rev-parse", "HEAD")
    gained = commit(path, "later.py", "later\n", "takes what main took")
    merge_failed(claims)
    stale_read(monkeypatch, "tm/S", read)
    stale = gitops.rev_parse

    def stale_head(repo: Path, ref: str) -> str:
        return read if (repo, ref) == (path, "HEAD") else stale(repo, ref)

    monkeypatch.setattr(gitops, "rev_parse", stale_head)

    refused(claims)

    assert git(api, "rev-parse", "tm/S") == gained


def test_a_worktree_that_cannot_be_moved_back_still_refuses_the_claim_naming_the_branch(
    landed: tuple[Claims, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, api = landed
    push_main(api, "later.py", "later\n")
    path = leftover(claims, api)
    read = git(path, "rev-parse", "HEAD")
    git(path, "reset", "-q", "--hard", "HEAD~1")
    merge_failed(claims)
    stale_read(monkeypatch, "tm/S", read)
    move = gitops.move_worktree
    moves: list[Path] = []

    def first_move_only(repo: Path, old: Path, new: Path) -> None:
        moves.append(new)
        if len(moves) > 1:
            raise CalledProcessError(128, ["git", "worktree", "move"], "", "locked")
        move(repo, old, new)

    monkeypatch.setattr(gitops, "move_worktree", first_move_only)

    refused(claims)

    assert moves == [path.with_name("api@1"), path]


def test_a_worktree_that_cannot_be_set_aside_refuses_the_claim_and_keeps_its_branch(
    landed: tuple[Claims, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, api = landed
    push_main(api, "later.py", "later\n")
    path = leftover(claims, api)
    tip = git(api, "rev-parse", "tm/S")
    (path / "f.py").write_text("half done\n")
    merge_failed(claims)

    def locked(repo: Path, old: Path, new: Path) -> None:
        raise CalledProcessError(128, ["git", "worktree", "move"], "", "locked")

    monkeypatch.setattr(gitops, "move_worktree", locked)

    assert str(refused(claims)).endswith("could not continue tm/S in api: locked")
    assert git(api, "rev-parse", "tm/S") == tip
    assert git(path, "rev-parse", "--abbrev-ref", "HEAD") == "tm/S"
    assert (path / "f.py").read_text() == "half done\n"


def test_a_clean_worktree_whose_untracked_file_the_move_would_overwrite_refuses_the_claim(
    landed: tuple[Claims, Path],
) -> None:
    claims, api = landed
    push_main(api, "later.py", "later\n")
    path = leftover(claims, api)
    tip = git(api, "rev-parse", "tm/S")
    (path / "later.py").write_text("mine\n")
    merge_failed(claims)

    refused(claims)

    assert git(api, "rev-parse", "tm/S") == tip
    assert (path / "later.py").read_text() == "mine\n"


def test_a_set_aside_worktree_takes_the_first_free_name(landed: tuple[Claims, Path]) -> None:
    claims, api = landed
    push_main(api, "later.py", "later\n")
    path = leftover(claims, api)
    path.with_name("api@1").mkdir()
    (path / "f.py").write_text("half done\n")
    merge_failed(claims)

    fix(claims)

    aside = path.with_name("api@2")
    assert (aside / "f.py").read_text() == "half done\n"
    assert f"api: tm/S worktree with uncommitted changes kept at {aside}" in merge_note(claims)


def test_a_tasks_branch_is_proven_landed_by_ancestry_alone(tmp_path: Path) -> None:
    repos = {
        "api": RepoConfig(
            push=True, gates={"main": Gate(failing_pattern=r"^(FAIL \S+)$", command="true")}
        )
    }
    claims = make_estate(tmp_path, config=ProjectConfig(repos=repos))
    add(claims, "T", status=Status.REVIEWED, outcome=Outcome.APPROVE)
    api = claims.root / "api"
    on_branch(api, "tm/T", "t.py", "t\n")
    squash = git(api, "commit-tree", "tm/T^{tree}", "-p", TARGET, "-m", "T")
    git(api, "push", "-q", "origin", f"{squash}:refs/heads/main")
    git(api, "fetch", "-q", "origin")
    assert gitops.holds_nothing_past(api, TARGET, "tm/T")

    with pytest.raises(OperationError, match="tm/T is not on main in api"):
        claims.reset("T", Status.DONE, "landed by hand")


def test_a_reset_is_refused_when_the_recorded_squash_left_the_target(
    landed: tuple[Claims, Path],
) -> None:
    claims, api = landed
    squash = claims.recorded_squashes("S")["api"]
    git(api, "push", "-q", "--force", "origin", f"{squash}~1:refs/heads/main")
    git(api, "fetch", "-q", "origin")

    with pytest.raises(OperationError, match=f"{squash[:12]} is not on main in api: land it"):
        claims.reset("S", Status.DONE, "landed")


def test_a_claim_refused_after_continuing_a_branch_still_names_the_worktree_it_set_aside(
    landed: tuple[Claims, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, api = landed
    push_main(api, "later.py", "later\n")
    path = leftover(claims, api)
    (path / "f.py").write_text("half done\n")
    merge_failed(claims)

    def refuse(*args: object, **kwargs: object) -> Path:
        raise OperationError("web refused", 409)

    with monkeypatch.context() as patched:
        patched.setattr(GitManager, "create_worktree", refuse)
        with pytest.raises(OperationError, match="web refused"):
            claims.start("S", "fixer", "s1")
    fix(claims)

    aside = path.with_name("api@1")
    assert (aside / "f.py").read_text() == "half done\n"
    assert f"api: tm/S worktree with uncommitted changes kept at {aside}" in merge_note(claims)


def test_a_fix_claim_retires_a_branch_whose_dead_cut_is_locked(
    landed: tuple[Claims, Path],
) -> None:
    claims, api = landed
    push_main(api, "later.py", "later\n")
    dead = claims.root / "elsewhere"
    git(api, "worktree", "add", "-q", "--lock", "--reason", "tm cut lease DEAD", str(dead), "tm/S")
    merge_failed(claims)

    assert fix(claims).action == Action.FIX

    assert dead.resolve() not in {e.path for e in gitops.worktree_entries(api)}
