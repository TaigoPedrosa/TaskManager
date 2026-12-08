"""A claim's worktree in a repository with `repos.<repo>.sparse` is a cone filled from the node."""

import subprocess
from pathlib import Path

import pytest
from lifecycle_estate import (  # noqa: F401
    add,
    git,
    make_estate,
    on_branch,
    stored,
    unsynced,
    worked,
)
from support.owned import proved, tok
from support.repos import Repo

from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, Merge, Outcome, Severity, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.cuts import CutOwner
from taskmanager.engine.git import GitManager, cone_of, cut_worktree, worktree_entries
from taskmanager.engine.operations import OperationError

pytestmark = pytest.mark.usefixtures("unsynced")

GATE = Gate(failing_pattern=r"^(FAIL \S+)$", command="true")
FILES = {
    "top": "t\n",
    "cobertura/direct.yaml": "d\n",
    "cobertura/A/a.yaml": "a\n",
    "cobertura/B/b.yaml": "b\n",
    "relacoes/r.yaml": "r\n",
}
KEY = ["cobertura/{alvo}"]


def push_files(repo: Path, files: dict[str, str]) -> None:
    """One commit on `origin/main` holding `files`."""
    git(repo, "fetch", "-q", "origin")
    scratch = repo.parent / "scratch-files"
    git(repo, "worktree", "add", "-q", "--detach", str(scratch), "origin/main")
    for name, text in files.items():
        (scratch / name).parent.mkdir(parents=True, exist_ok=True)
        (scratch / name).write_text(text)
    git(scratch, "add", "-A")
    git(scratch, "commit", "-q", "-m", "files")
    git(scratch, "push", "-q", "origin", "HEAD:main")
    git(repo, "worktree", "remove", "--force", str(scratch))
    git(repo, "fetch", "-q", "origin")


def holds(path: Path) -> set[str]:
    return {
        str(p.relative_to(path))
        for p in path.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(path).parts[:1]
    }


def with_frontmatter(claims: Claims, node_id: str, **values: object) -> None:
    node = stored(claims, node_id)
    claims.nodes.save_node(node.model_copy(update={"frontmatter": {**node.frontmatter, **values}}))


def sparse_estate(tmp_path: Path, sparse: list[str] | None = None) -> Claims:
    """A task `T1` under the spec `S` (`alvo: A`), in the repository `api` holding `FILES`."""
    repos = {"api": RepoConfig(push=True, sparse=sparse, gates={"main": GATE}, codegraph=False)}
    claims = make_estate(tmp_path, config=ProjectConfig(repos=repos))
    push_files(claims.root / "api", FILES)
    add(claims, "S", NodeKind.SPEC, review=True, fix=True)
    with_frontmatter(claims, "S", alvo="A")
    add(claims, "T1", parent="S", files=["cobertura/A/a.yaml"])
    return claims


def test_a_claim_in_a_sparse_repository_cuts_only_the_filled_cone(tmp_path: Path) -> None:
    claims = sparse_estate(tmp_path, KEY)

    claimed = claims.start("T1", "a1", "s1", worktree_dir=tmp_path / "wt")

    tree = Path(claimed.worktrees["api"])
    assert holds(tree) == {"README.md", "top", "cobertura/direct.yaml", "cobertura/A/a.yaml"}
    assert cone_of(tree) == ("cobertura/A",)
    assert cone_of(claims.root / "api") is None
    full = cut_worktree(
        claims.root / "api",
        tmp_path / "full",
        owner=CutOwner("lease", "x"),
        branch=None,
        base="origin/main",
        new_branch=False,
        detach=True,
        sparse=None,
    )
    assert holds(full) == {"README.md", *FILES}
    (tree / "cobertura/A/a.yaml").write_text("changed\n")
    git(tree, "commit", "-q", "-a", "-m", "work")
    assert set(git(tree, "ls-tree", "-r", "--name-only", "HEAD").splitlines()) == {
        "README.md",
        *FILES,
    }


def test_a_repository_without_the_key_cuts_a_full_checkout_and_cone_of_is_none(
    tmp_path: Path,
) -> None:
    claims = sparse_estate(tmp_path)

    claimed = claims.start("T1", "a1", "s1", worktree_dir=tmp_path / "wt")

    tree = Path(claimed.worktrees["api"])
    assert holds(tree) == {"README.md", *FILES}
    assert cone_of(tree) is None
    assert cone_of(tmp_path / "missing") is None


def test_a_sparse_cut_runs_the_post_checkout_hook_once_with_a_plain_adds_arguments(
    origin_repo: Repo,
) -> None:
    repo = origin_repo.clone
    push_files(repo, FILES)
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text('#!/bin/sh\necho "$1 $2 $3" >> "$(git rev-parse --absolute-git-dir)/ran"\n')
    hook.chmod(0o755)
    path = repo.parent / "trees" / "T"

    cut_worktree(
        repo,
        path,
        owner=CutOwner("lease", "T"),
        branch="tm/T",
        base="origin/main",
        new_branch=True,
        detach=False,
        sparse=("cobertura/A",),
    )

    ran = Path(git(path, "rev-parse", "--absolute-git-dir")) / "ran"
    assert [line.split() for line in ran.read_text().splitlines()] == [
        ["0" * 40, git(path, "rev-parse", "HEAD"), "1"]
    ]
    assert not (path / "relacoes").exists()


def test_an_empty_cone_checks_out_the_root_files_alone(origin_repo: Repo) -> None:
    repo = origin_repo.clone
    push_files(repo, FILES)

    path = GitManager(repo).create_worktree(
        "tm/T", repo.parent / "T", "origin/main", owner=CutOwner("lease", "T"), sparse=()
    )

    assert holds(path) == {"README.md", "top"}
    assert cone_of(path) == ()


def test_a_fix_round_keeps_the_cone_its_worktree_has(tmp_path: Path) -> None:
    claims = sparse_estate(tmp_path, KEY)
    first = claims.start("T1", "implementer", "s1", worktree_dir=tmp_path / "wt")
    tree = Path(first.worktrees["api"])
    git(tree, "sparse-checkout", "add", "relacoes")
    (tree / "cobertura/A/a.yaml").write_text("changed\n")
    git(tree, "commit", "-q", "-a", "-m", "work")
    proved(claims, "T1")
    claims.complete("T1", token=tok(claims, "T1"))
    claims.start("T1", "reviewer", "s1")
    claims.add_finding("T1", Severity.BLOCKING, "top", "top is wrong", token=tok(claims, "T1"))
    claims.review("T1", approve=False, token=tok(claims, "T1"))

    fix = claims.start("T1", "fixer", "s1", worktree_dir=tmp_path / "wt")

    assert fix.action == Action.FIX
    assert fix.worktrees["api"] == str(tree)
    assert cone_of(tree) == ("cobertura/A", "relacoes")


def refs(repo: Path) -> str:
    return git(repo, "for-each-ref", "--format=%(refname) %(objectname)")


def test_an_invalid_value_undoes_the_claim_before_any_branch_moves_or_tree_is_cut(
    tmp_path: Path,
) -> None:
    claims = sparse_estate(tmp_path, KEY)
    api, wt = claims.root / "api", tmp_path / "wt"
    claims.start("T1", "implementer", "s1", worktree_dir=wt)
    worked(claims, "T1")
    proved(claims, "T1")
    claims.complete("T1", token=tok(claims, "T1"))
    claims.start("T1", "reviewer", "s1")
    claims.add_finding("T1", Severity.BLOCKING, "top", "top is wrong", token=tok(claims, "T1"))
    claims.review("T1", approve=False, token=tok(claims, "T1"))
    with_frontmatter(claims, "T1", alvo="a/b")
    heads, trees = refs(api), worktree_entries(api)

    with pytest.raises(OperationError) as refused:
        claims.start("T1", "fixer", "s1", worktree_dir=wt)

    assert (
        str(refused.value)
        == "claim of T1 undone: sparse: T1's alvo = 'a/b' is not one directory name"
    )
    assert (refs(api), worktree_entries(api)) == (heads, trees)
    assert claims.runtime.get_lease("T1") is None


def test_an_invalid_value_in_a_containers_second_repository_leaves_the_first_uncut(
    tmp_path: Path,
) -> None:
    repos = {
        "api": RepoConfig(push=True, gates={"main": GATE}, codegraph=False),
        "web": RepoConfig(push=True, sparse=["x/{bad}"], gates={"main": GATE}, codegraph=False),
    }
    claims = make_estate(
        tmp_path,
        repos=("api", "web"),
        config=ProjectConfig(repo_order=["api", "web"], repos=repos),
    )
    add(
        claims,
        "P",
        NodeKind.PLAN,
        review=True,
        fix=True,
        status=Status.REVIEWED,
        outcome=Outcome.REJECT,
        review_cycles=1,
    )
    with_frontmatter(claims, "P", bad="..")
    add(claims, "A", parent="P", repo="api", merge=Merge.PARENT, status=Status.COMPLETED)
    add(claims, "B", parent="P", repo="web", merge=Merge.PARENT, status=Status.COMPLETED)
    on_branch(claims.root / "api", "tm/P", "a.py", "a\n")
    on_branch(claims.root / "web", "tm/P", "b.py", "b\n")
    before = {r: (refs(claims.root / r), worktree_entries(claims.root / r)) for r in ("api", "web")}

    with pytest.raises(OperationError) as refused:
        claims.start("P", "fixer", "s1", worktree_dir=tmp_path / "wt")

    assert (
        str(refused.value) == "claim of P undone: sparse: P's bad = '..' is not one directory name"
    )
    after = {r: (refs(claims.root / r), worktree_entries(claims.root / r)) for r in ("api", "web")}
    assert after == before


def test_a_cut_whose_filled_directory_names_a_file_leaves_nothing_registered(
    tmp_path: Path,
) -> None:
    claims = sparse_estate(tmp_path, ["top"])
    api = claims.root / "api"
    before = worktree_entries(api)

    with pytest.raises(OperationError, match="claim of T1 undone"):
        claims.start("T1", "a1", "s1", worktree_dir=tmp_path / "wt")

    assert worktree_entries(api) == before
    assert not (tmp_path / "wt" / "api-T1").exists()


def test_a_git_failure_in_a_sparse_cut_is_a_called_process_error(tmp_path: Path) -> None:
    claims = sparse_estate(tmp_path)
    api = claims.root / "api"

    with pytest.raises(subprocess.CalledProcessError):
        cut_worktree(
            api,
            tmp_path / "bad",
            owner=CutOwner("lease", "x"),
            branch=None,
            base="origin/main",
            new_branch=False,
            detach=True,
            sparse=("top",),
        )

    assert worktree_entries(api) == [e for e in worktree_entries(api) if e.path == api.resolve()]
