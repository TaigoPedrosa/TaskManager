"""What a claim hands the agent that holds it."""

from dataclasses import dataclass, field

from taskmanager.core.status import Action


@dataclass(frozen=True)
class ClaimResult:
    action: Action
    reason: str | None = None
    # What the harness runs, None when its profile leaves the tier to its own default.
    model: str | None = None
    # The model ref (a tier or a pinned id) `model` was resolved from.
    route: str | None = None
    model_note: str | None = None
    job: str | None = None
    repos: list[str] = field(default_factory=list)
    branch: str | None = None
    base: str | None = None
    # A task's worktree; for a container, the directory holding one worktree per repository.
    worktree: str | None = None
    # Repository name to the worktree the step works in there.
    worktrees: dict[str, str] = field(default_factory=dict)
    # The claim's own name, which closes its step; absent when nothing was claimed.
    token: str | None = None
    # Repository name to its `base`: the repositories of a container can land on different
    # default branches. `base` is the first repository's.
    bases: dict[str, str] = field(default_factory=dict)
    # Repository name to `repos.<repo>.remote`, None for a repository with no remote: a ref on
    # the spec's target is `<remote>/<base>` only where there is one.
    remotes: dict[str, str | None] = field(default_factory=dict)
    # `codegraph_lines` for each worktree the claim cut, or for a review the index of each commit
    # under review: advice only, the claim stands either way.
    codegraph: list[str] = field(default_factory=list)
    # Repository name to the commit the node's latest landing there squashed to: what a review
    # claimed from LANDED reads, since the target moves on under later landings. A repository
    # whose landing left no squash is absent.
    squashes: dict[str, str] = field(default_factory=dict)
    # Repository name to the cone its tree holds, or for a review the cone the reviewer cuts. A
    # full tree is absent and an empty list is the root files only.
    sparse: dict[str, list[str]] = field(default_factory=dict)
    # Repository name to the paths its worktree holds uncommitted when the claim hands it over, as
    # a reused worktree can after an earlier step; a clean worktree is absent.
    uncommitted: dict[str, list[str]] = field(default_factory=dict)
