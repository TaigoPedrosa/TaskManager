"""A spec that landed as one squashed commit, COMPLETED, its target moved on since: `tm task
reopen` continues `tm/S` with the target merged in, `--new-branch` still sets it aside, and a
refused reopen leaves every branch, worktree and `:merge` line as it found them."""

import json
from pathlib import Path

import pytest
from lifecycle_estate import (
    Templates,
    add,
    attach_landing,
    gated,
    git,
    make_estate,
    on_branch,
    push_main,
    section,
    stored,
    unsynced,  # noqa: F401
)
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, JobState, Merge, Status
from taskmanager.engine import git as gitops
from taskmanager.engine.claims import Claims
from taskmanager.engine.operations import OperationError

TARGET = "origin/main"

pytestmark = pytest.mark.usefixtures("unsynced")


def build_completed(root: Path, lands_in: tuple[str, ...], others: tuple[str, ...]) -> Claims:
    """S landed on main in each of `lands_in` as one squash recorded in its `:merge`, then main
    moved there; `others` are cloned repositories S does not land in."""
    repos = (*lands_in, *others)
    claims = make_estate(root, repos, gated(*repos))
    landing = attach_landing(claims)
    add(claims, "S", NodeKind.SPEC, review=False, fix=False, status=Status.IMPLEMENTED)
    for repo in lands_in:
        add(claims, f"T-{repo}", parent="S", repo=repo, merge=Merge.PARENT, status=Status.COMPLETED)
        on_branch(claims.root / repo, "tm/S", "f.py", f"{repo}\n")
    merge = claims.start("S", "merger", "s1")
    assert merge.action == Action.MERGE and merge.job is not None, merge
    assert landing.run(merge.job) == JobState.SUCCEEDED
    assert stored(claims, "S").status == Status.COMPLETED
    for repo in lands_in:
        assert claims.recorded_squashes("S")[repo] == git(claims.root / repo, "rev-parse", TARGET)
        push_main(claims.root / repo, "later.py", "later\n")
    return claims


@pytest.fixture(scope="module")
def templates(tmp_path_factory: pytest.TempPathFactory) -> Templates:
    return Templates(tmp_path_factory.mktemp("templates"))


def completed_spec(
    templates: Templates, tmp_path: Path, lands_in: tuple[str, ...], *others: str
) -> Claims:
    return templates.copy(
        (lands_in, others),
        lambda root: build_completed(root, lands_in, others),
        tmp_path / "copy",
    )


def deferred_child_on(claims: Claims, repo: str) -> str:
    """A child of S that landed on `tm/S` in `repo`, a repository S does not land in, and was
    deferred after: its commit stays on `tm/S` and never reached main."""
    add(claims, "D", parent="S", repo=repo, merge=Merge.PARENT, status=Status.DEFERRED)
    return on_branch(claims.root / repo, "tm/S", "d.py", "d\n")


def tm(claims: Claims, *args: str) -> tuple[int, str]:
    result = CliRunner().invoke(app, [*args, "-C", str(claims.root)])
    return result.exit_code, result.output


def merge_note(claims: Claims) -> str:
    return section(claims, "S", "merge")


def status_of(claims: Claims, node_id: str) -> str:
    return stored(claims, node_id).status.value


def tip(claims: Claims, repo: str, branch: str = "tm/S") -> str:
    return gitops.rev_parse(claims.root / repo, f"refs/heads/{branch}")


def set_aside(claims: Claims, repo: str) -> str:
    return git(claims.root / repo, "branch", "--list", "tm/S@*")


def leftover(claims: Claims, repo: str) -> Path:
    """The worktree of `tm/S` a container's fix leaves at the path its claims cut."""
    path = claims.root / claims.config.worktree_dir / "S" / repo
    path.parent.mkdir(parents=True, exist_ok=True)
    git(claims.root / repo, "worktree", "add", "-q", str(path), "tm/S")
    return path


def test_reopening_a_completed_spec_continues_its_branch_with_the_target_merged_in(
    templates: Templates,
    tmp_path: Path,
) -> None:
    claims = completed_spec(templates, tmp_path, ("api",), "web")
    api = claims.root / "api"
    old, head = tip(claims, "api"), git(api, "rev-parse", TARGET)

    code, output = tm(claims, "task", "reopen", "S", "--note", "ring 1 lands under the dossier")

    assert code == 0, output
    code, output = tm(claims, "task", "get", "S", "--json")
    assert code == 0 and json.loads(output)["status"] == "READY", output
    assert (status_of(claims, "S"), status_of(claims, "T-api")) == ("READY", "COMPLETED")
    assert set_aside(claims, "api") == ""
    new = tip(claims, "api")
    assert gitops.is_ancestor(api, old, new) and gitops.is_ancestor(api, head, new)
    note = merge_note(claims)
    assert f"api: tm/S continues from {old[:12]}, {TARGET} merged in at {new[:12]}" in note
    assert "web:" not in note
    assert (tip(claims, "web"), set_aside(claims, "web")) == ("", "")


def test_reopen_continues_a_branch_whose_target_edited_its_line_again(
    templates: Templates, tmp_path: Path
) -> None:
    claims = completed_spec(templates, tmp_path, ("api",), "web")
    api = claims.root / "api"
    push_main(api, "f.py", "edited again\n")
    old = tip(claims, "api")

    assert claims.reopen("S", "ring 1 lands under the dossier") == Status.READY

    assert set_aside(claims, "api") == ""
    assert gitops.is_ancestor(api, old, "tm/S") and gitops.is_ancestor(api, TARGET, "tm/S")
    assert git(api, "show", "tm/S:f.py") == "edited again"


def test_a_reopen_that_moves_no_branch_adds_nothing_to_merge(
    templates: Templates, tmp_path: Path
) -> None:
    claims = completed_spec(templates, tmp_path, ("api",), "web")
    git(claims.root / "api", "branch", "-q", "-D", "tm/S")
    note = merge_note(claims)

    assert claims.reopen("S", "ring 1 lands under the dossier") == Status.READY

    assert merge_note(claims) == note


def test_a_reopen_refused_in_a_later_repository_moves_the_earlier_ones_back(
    templates: Templates,
    tmp_path: Path,
) -> None:
    claims = completed_spec(templates, tmp_path, ("api", "lib", "doc"), "web")
    (leftover(claims, "lib") / "later.py").write_text("mine\n")
    old, note = tip(claims, "api"), merge_note(claims)

    with pytest.raises(OperationError, match="could not continue tm/S in lib: "):
        claims.reopen("S", "ring 1 lands under the dossier")

    assert tip(claims, "api") == old
    assert merge_note(claims) == note
    assert stored(claims, "S").status == Status.COMPLETED


def test_a_refused_reopen_whose_branches_cannot_be_put_back_warns_and_raises_the_refusal(
    templates: Templates,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    claims = completed_spec(templates, tmp_path, ("api", "lib", "doc"), "web")
    clean = leftover(claims, "lib")
    elsewhere = git(claims.root / "api", "rev-parse", TARGET)

    def refused(*args: object, **kwargs: object) -> Status:
        git(claims.root / "api", "update-ref", "refs/heads/tm/S", elsewhere)
        (clean / "later.py").write_text("mine\n")
        raise OperationError("refused", 409)

    monkeypatch.setattr(claims, "_rewrite", refused)

    with pytest.raises(OperationError, match="^refused$"):
        claims.reopen("S", "ring 1 lands under the dossier")

    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any(m.startswith("could not restore tm/S in api: ") for m in warned), warned
    assert any(m.startswith("could not restore tm/S in lib: ") for m in warned), warned


def test_reopen_on_a_new_branch_still_sets_a_completed_containers_branch_aside(
    templates: Templates,
    tmp_path: Path,
) -> None:
    claims = completed_spec(templates, tmp_path, ("api",), "web")
    old = tip(claims, "api")

    assert claims.reopen("S", "start over", new_branch=True) == Status.READY

    assert tip(claims, "api", "tm/S@1") == old
    assert tip(claims, "api") == ""
    assert "retired: tm/S@1" in merge_note(claims)


def test_reopen_sets_aside_only_the_repository_whose_branch_holds_commits_its_base_lacks(
    templates: Templates,
    tmp_path: Path,
) -> None:
    claims = completed_spec(templates, tmp_path, ("api",), "web")
    held = deferred_child_on(claims, "web")
    old = tip(claims, "api")

    claims.reopen("S", "ring 1 lands under the dossier")

    assert (tip(claims, "web"), tip(claims, "web", "tm/S@1")) == ("", held)
    assert set_aside(claims, "api") == ""
    new = tip(claims, "api")
    assert new != old and gitops.is_ancestor(claims.root / "api", old, new)
    note = merge_note(claims)
    assert "web: tm/S held commits origin/main lacks, set aside as tm/S@1" in note
    assert f"api: tm/S continues from {old[:12]}" in note
    assert "retired:" not in note


def test_a_refused_reopen_leaves_every_branch_at_its_old_tip_and_writes_no_merge_line(
    templates: Templates,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    claims = completed_spec(templates, tmp_path, ("api", "lib", "doc"), "web")
    deferred_child_on(claims, "web")
    clean, dirty, kept = leftover(claims, "lib"), leftover(claims, "doc"), leftover(claims, "web")
    (dirty / "f.py").write_text("half done\n")
    repos = ("api", "lib", "doc", "web")
    old = {repo: tip(claims, repo) for repo in repos}
    note = merge_note(claims)
    during: dict[str, str] = {}

    def refused(*args: object, **kwargs: object) -> Status:
        during.update({repo: tip(claims, repo) for repo in repos})
        raise OperationError("refused", 409)

    monkeypatch.setattr(claims, "_rewrite", refused)

    for new_branch in (False, True):
        during.clear()
        with pytest.raises(OperationError, match="refused"):
            claims.reopen("S", "ring 1 lands under the dossier", new_branch=new_branch)

        assert all(during[repo] != old[repo] for repo in repos), during
        assert {repo: tip(claims, repo) for repo in repos} == old
        assert [set_aside(claims, repo) for repo in repos] == ["", "", "", ""]
        for path in (clean, dirty, kept):
            assert git(path, "rev-parse", "--abbrev-ref", "HEAD") == "tm/S"
            assert not path.with_name(f"{path.name}@1").exists()
        assert git(clean, "rev-parse", "HEAD") == old["lib"]
        assert git(clean, "status", "--porcelain", "--untracked-files=no") == ""
        assert (dirty / "f.py").read_text() == "half done\n"
        assert merge_note(claims) == note
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == []


def test_a_reset_to_completed_right_after_a_reopen_is_proven_landed(
    templates: Templates, tmp_path: Path
) -> None:
    claims = completed_spec(templates, tmp_path, ("api",), "web")
    claims.reopen("S", "ring 1 lands under the dossier")

    assert claims.reset("S", Status.COMPLETED, "nothing new") == Status.COMPLETED


def test_a_reopened_container_refuses_a_retarget_naming_reopen_with_new_branch(
    templates: Templates,
    tmp_path: Path,
) -> None:
    claims = completed_spec(templates, tmp_path, ("api",), "web")
    api = claims.root / "api"
    git(api, "push", "-q", "origin", f"{TARGET}~2:refs/heads/release")
    git(api, "fetch", "-q", "origin")
    claims.reopen("S", "ring 1 lands under the dossier")

    with pytest.raises(OperationError) as refused:
        claims.ops.update_node("S", frontmatter_set={"land_on": "release"})

    said = " ".join(str(refused.value).split())
    assert "S: its branch exists and was not cut from release" in said
    assert "reopen it with --new-branch" in said
    assert stored(claims, "S").frontmatter.get("land_on") is None


def test_a_reopen_of_a_spec_that_never_completed_keeps_its_branch_where_it_stands(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path)
    add(claims, "S", NodeKind.SPEC, status=Status.DEFERRED)
    api = claims.root / "api"
    held = on_branch(api, "tm/S", "f.py", "f\n")
    push_main(api, "later.py", "later\n")

    assert claims.reopen("S", "ring 1 lands under the dossier") != Status.DEFERRED

    assert (tip(claims, "api"), set_aside(claims, "api")) == (held, "")
    assert section(claims, "S", "merge") == ""


def test_a_tasks_reopen_on_a_new_branch_writes_no_retired_line(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    add(claims, "T", status=Status.DEFERRED)
    held = on_branch(claims.root / "api", "tm/T", "t.py", "t\n")

    assert claims.reopen("T", "start over", new_branch=True) == Status.READY

    assert tip(claims, "api", "tm/T@1") == held
    assert stored(claims, "T").status == Status.READY
    assert section(claims, "T", "merge") == ""


def test_a_refused_reopen_of_a_spec_that_never_completed_raises_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = make_estate(tmp_path)
    add(claims, "S", NodeKind.SPEC, status=Status.DEFERRED)

    def refused(*args: object, **kwargs: object) -> Status:
        raise OperationError("refused", 409)

    monkeypatch.setattr(claims, "_rewrite", refused)

    with pytest.raises(OperationError, match="^refused$"):
        claims.reopen("S", "ring 1 lands under the dossier")
