import copy
import fcntl
import os
import re
import shlex
import shutil
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from taskmanager.core.enums import EmbeddingProviderType
from taskmanager.core.status import Action
from taskmanager.db.connection import DB_BUSY_TIMEOUT
from taskmanager.db.schema import claude_ids_as_tiers
from taskmanager.db.strip import (
    LIMIT_CAP,
    VERIFY_BUDGET,
    VERIFY_TIMEOUT,
    rewrite_stored,
    write_document,
)
from taskmanager.engine.git import valid_branch
from taskmanager.engine.sparse import check_directory

# Defined beside the migration that reads it; re-exported so the engine reads one default.
__all__ = ["VERIFY_TIMEOUT"]

DEFAULT_KEY_ENV: Final = "TASKMANAGER_OPENAI_API_KEY"
# Where a chain lands at the top when neither its spec's `merge_on` nor its repository's
# `default_branch` names a branch.
DEFAULT_BRANCH: Final = "main"
# The remote a repository fetches from and lands on when `repos.<repo>.remote` is not set.
DEFAULT_REMOTE: Final = "origin"
# Manifests and lockfiles nearly every task re-pins, matched by file name: locking them would
# serialize every task in a repository, so a conflict on one is resolved when the work lands, by
# keeping the newest pin and regenerating the lockfile.
UNLOCKED_FILES: Final = (
    "pyproject.toml",
    "uv.lock",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Cargo.toml",
    "Cargo.lock",
    "go.mod",
    "go.sum",
    "Gemfile",
    "Gemfile.lock",
    "build.gradle",
    "build.gradle.kts",
)
# Globs over repository-relative paths. Alembic, Django, Prisma and most others write under a
# `migrations` directory, EF Core under `Migrations`, Rails `db/migrate`, Flyway `db/migration`,
# Liquibase `db/changelog`. Too broad only serializes more writers, which is safe.
MIGRATIONS: Final = (
    "**/migrations/**",
    "**/Migrations/**",
    "**/alembic/versions/**",
    "**/db/migrate/**",
    "**/db/migration/**",
    "**/db/changelog/**",
)
# What a `sensitive:` key may name: a fix touching one of these gets one review scoped to its
# findings before it lands.
SENSITIVE_AREAS: Final = ("tenant", "rls", "crypto", "migration")
# Rows run at once, and the seconds one node's whole row set may take.
VERIFY_JOBS: Final = 2
GATE_BUDGET: Final = 180
GATE_TEST_BUDGET: Final = 5.0

# Cheapest first.
TIERS: Final = ("light", "standard", "strong")
DEFAULT_HARNESS: Final = "claude-code"
HARNESS_NAME: Final = re.compile(r"[a-z0-9][a-z0-9-]*")

ARCHIVE_HOURS_KEY: Final = "archive.automatically_after_hours"
_TICK_REMOVED: Final = (
    "dispatch.tick_min and dispatch.tick_max are removed: tm monitor wakes the dispatcher"
)
REPLACED_KEYS: Final = {
    "web.archive_after_days": (
        "web.archive_after_days is replaced by archive.automatically_after_hours (hours): "
        f"run tm config set {ARCHIVE_HOURS_KEY} <hours>, or tm config unset web.archive_after_days"
    ),
    "review.blind": "review.blind is removed: a reviewer reads code only, never the brief or notes",
    "dispatch.tick_min": _TICK_REMOVED,
    "dispatch.tick_max": _TICK_REMOVED,
    "dispatch.tick_budget": (
        "dispatch.tick_budget is replaced by dispatch.slots: a tick fills the estate's free slots; "
        "run tm config set dispatch.slots <n>"
    ),
}

# Keys a config.yaml may still hold that change nothing: a stored value is skipped on read.
INERT_KEYS: Final = frozenset(
    {"review.blind", "dispatch.tick_min", "dispatch.tick_max", "dispatch.tick_budget"}
)

KEYS: Final = (
    "embeddings.provider",
    "embeddings.model",
    "embeddings.base_url",
    "embeddings.api_key_env",
    "embeddings.dimensions",
    "worktree_dir",
    "lease_ttl",
    "max_fix_rounds.task",
    "max_fix_rounds.container",
    "max_merge_attempts",
    "max_step_failures",
    "max_investigations",
    "condition_ttl",
    "condition_timeout",
    "verify_timeout",
    "verify_jobs",
    "verify_budget",
    "run_wrapper",
    "red_target_decision_after",
    "name",
    "repo_order",
    "repos",
    "dispatch.slots",
    "dispatch.max_strong",
    "dispatch.max_standard",
    "dispatch.max_light",
    "dispatch.wave_size",
    "codegraph.cache_commits",
    "archive.automatically_after_hours",
    "db.busy_timeout",
    "sensitive_areas",
    "models.default",
    "models.merge",
    "models.strong",
    "harness",
    "harnesses",
)

# The estate's width. `tm guide dispatch` prints each value as a token and tells the dispatcher to
# pass wave_size as a run's maxBatch: slots is how many steps its sessions hold at once together,
# max_strong how many of those run on a models.strong id (max_standard and max_light cap the other
# tiers the same way, unset meaning no cap below slots), and wave_size one tm-wave run's batch,
# never above slots.
DISPATCH_DEFAULTS: Final = {
    "slots": 10,
    "max_strong": 5,
    "wave_size": 10,
}

# (low key, high key): the low value must never exceed the high one.
_BOUNDS: Final = (
    ("dispatch.wave_size", "dispatch.slots"),
    ("verify_timeout", "verify_budget"),
)

# Keys whose value is a whole mapping or list: stored and set as one value, never split into
# dotted keys, and parsed from YAML when set from the command line.
_WHOLE: Final = frozenset(
    {"lease_ttl", "repos", "repo_order", "sensitive_areas", "models.strong", "harnesses"}
)

_GATE_NAMES: Final = ("main", "parent")
GATE_KEYS: Final = (
    "command",
    "junit",
    "tests_ran",
    "failing_pattern",
    "timeout",
    "budget",
    "test_budget",
    "rerun",
)
# What a dotted key may name below `repos.<repo>`; a write through one merges into the stored
# `repos` mapping. The mapping-valued ones, the repository's whole entry included, take YAML.
_REPO_LEAVES: Final = (
    "default_branch",
    "after_merge",
    *(f"gates.{gate}.{field}" for gate in _GATE_NAMES for field in GATE_KEYS),
)
_REPO_MAPPINGS: Final = (
    "gates",
    *(f"gates.{gate}" for gate in _GATE_NAMES),
    "unlocked_files",
    "migrations",
    # YAML, so `null` reads as a repository with no remote.
    "remote",
    "push",
    "codegraph",
    "sparse",
    "generated",
)
_VALID: Final = ", ".join(
    (
        *KEYS,
        "harnesses.<name>.models.<light|standard|strong>",
        "repos.<repo>[.default_branch|.gates[.<main|parent>[."
        + "|.".join(GATE_KEYS)
        + "]]|.after_merge|.unlocked_files|.migrations|.remote|.push|.codegraph|.sparse|.generated]",
    )
)

LEASE_TTL_DEFAULTS: Final = {
    "implement": 10800,
    "review": 3600,
    "fix": 7200,
    "merge": 3600,
    "sync": 3600,
    "investigate": 3600,
}

ENV_VARS: Final = {
    "embeddings.model": "TASKMANAGER_OPENAI_MODEL",
    "embeddings.base_url": "TASKMANAGER_OPENAI_BASE_URL",
    "worktree_dir": "TM_WORKTREES",
    "lease_ttl": "TM_LEASE_TTL",
}


class ConfigError(ValueError):
    pass


class EmbeddingsConfig(BaseModel):
    provider: EmbeddingProviderType = EmbeddingProviderType.NONE
    model: str | None = Field(default=None, min_length=1)
    base_url: str | None = Field(default=None, min_length=1)
    api_key_env: str = DEFAULT_KEY_ENV
    dimensions: int = Field(default=384, gt=0)

    @field_validator("api_key_env")
    @classmethod
    def _is_a_variable_name(cls, value: str) -> str:
        # The file is committed and exported, so it must never be able to hold the key itself.
        if not value.isidentifier() or value != value.upper():
            raise ValueError("must be the NAME of an environment variable, never the key itself")
        return value


class FixRounds(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: int = Field(default=2, ge=0)
    container: int = Field(default=3, ge=0)


class Gate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: str = Field(min_length=1)
    junit: str | None = None
    tests_ran: str | None = None
    # Matched line by line over the full output; each match's one group is a failing test's id.
    failing_pattern: str | None = None
    timeout: int = Field(default=LIMIT_CAP, gt=0, le=LIMIT_CAP)
    # Seconds a green run may take, and one test may take by its junit time, before tm asks.
    budget: int = Field(default=GATE_BUDGET, gt=0, le=LIMIT_CAP)
    test_budget: float = Field(default=GATE_TEST_BUDGET, gt=0)
    # Reruns only the ids `{failing}` names, a file holding one per line.
    rerun: str | None = Field(default=None, min_length=1)

    @field_validator("command", "rerun")
    @classmethod
    def _unwrapped(cls, value: str | None) -> str | None:
        # tm prefixes `run_wrapper` itself; a wrapper inside the command would run twice.
        if value is not None and "systemd-run" in value:
            raise ValueError("a gate command carries no wrapper")
        return value

    @field_validator("rerun")
    @classmethod
    def _names_the_failing_ids(cls, value: str | None) -> str | None:
        if value is not None and "{failing}" not in value:
            raise ValueError(f"'{value}' must contain {{failing}}, the file of ids to rerun")
        return value

    @model_validator(mode="after")
    def _budgets_within_limits(self) -> Gate:
        # A budget left unset may exceed a lower timeout: a run killed at its timeout is never
        # green, so the unset budget simply never fires.
        if "budget" in self.model_fields_set and self.budget > self.timeout:
            raise ValueError(
                f"budget must not exceed timeout ({self.budget} > {self.timeout}); "
                "lower the budget first"
            )
        if "test_budget" in self.model_fields_set and self.test_budget > self.budget:
            raise ValueError(
                f"test_budget must not exceed budget ({self.test_budget} > {self.budget})"
            )
        return self

    def names_failures(self) -> bool:
        """A gate declaring neither a report nor a pattern names no failing test, so nothing
        attributes its red: it counts as no gate."""
        return self.junit is not None or self.failing_pattern is not None

    @field_validator("tests_ran", "failing_pattern")
    @classmethod
    def _captures_one_group(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return value
        try:
            groups = re.compile(value).groups
        except re.error as exc:
            raise ValueError(f"'{value}' is not a regular expression: {exc}") from exc
        if groups != 1:
            what = "the test count" if info.field_name == "tests_ran" else "a failing test's id"
            raise ValueError(f"'{value}' must capture {what} in one group, not {groups}")
        return value


_REMOTE_NAME = re.compile(r"[A-Za-z0-9._/-]+")


class RepoConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_branch: str = DEFAULT_BRANCH
    # None: the repository has no remote, so claims cut from and landings move its local
    # branches, and nothing fetches or pushes.
    remote: str | None = DEFAULT_REMOTE
    # False: landings move the local target and never push; `remote` is then only fetched from.
    push: bool = False
    # False: a claim of this repository's worktrees makes no codegraph call.
    codegraph: bool = True
    # A command run in the landing worktree after a container's push to its spec's target, with
    # {target}, {branch}, {node} and {repo} filled in; its exit never undoes the landing.
    # Left out of the stored file while unset, so no repository carries an empty hook.
    after_merge: str | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)
    gates: dict[Literal["main", "parent"], Gate] = Field(default_factory=dict)
    unlocked_files: list[str] = Field(default_factory=lambda: list(UNLOCKED_FILES))
    migrations: list[str] = Field(default_factory=lambda: list(MIGRATIONS))
    # Cone directories every claim and landing worktree of this repository checks out, `{key}`
    # filled from the node's frontmatter. Unset: a full checkout.
    sparse: list[str] | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)

    # Glob of the repository's generated files (`uv.lock`, `**/*.snap`) to the command that
    # rebuilds them. A conflict made only of matching paths takes the target's side of each, runs
    # the commands in the worktree and continues without an agent.
    generated: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)

    @field_validator("generated")
    @classmethod
    def _are_globs_and_commands(cls, value: dict[str, str]) -> dict[str, str]:
        for glob, command in value.items():
            if not glob.strip() or not command.strip():
                raise ValueError("a generated entry needs a glob and a command")
        return value

    @field_validator("sparse")
    @classmethod
    def _are_cone_directories(cls, value: list[str] | None) -> list[str] | None:
        for entry in value or ():
            check_directory(entry)
        return value

    @field_validator("default_branch")
    @classmethod
    def _is_a_branch_name(cls, value: str) -> str:
        if not valid_branch(value):
            raise ValueError(f"'{value}' is not a branch name git accepts")
        return value

    @field_validator("remote")
    @classmethod
    def _is_a_remote_name(cls, value: str | None) -> str | None:
        if value is not None and not valid_branch(value):
            raise ValueError(f"'{value}' is not a remote name git accepts")
        # tm-wave quotes `<remote>/<base>` into its git commands only from these characters.
        if value is not None and not _REMOTE_NAME.fullmatch(value):
            raise ValueError(
                f"'{value}' holds a character tm does not quote: a remote name is letters, "
                "digits, '.', '_', '/' and '-'"
            )
        return value


class DispatchConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slots: int = Field(default=DISPATCH_DEFAULTS["slots"], gt=0)
    max_strong: int = Field(default=DISPATCH_DEFAULTS["max_strong"], gt=0)
    max_standard: int | None = Field(default=None, gt=0)
    max_light: int | None = Field(default=None, gt=0)
    wave_size: int = Field(default=DISPATCH_DEFAULTS["wave_size"], gt=0)


class CodegraphConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Each commit a codegraph_query verified keeps an exported tree and its index on disk.
    cache_commits: int = Field(default=3, ge=1)


class ArchiveConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 0 never archives on its own; `tm spec archive` still moves a spec by hand.
    automatically_after_hours: int = Field(default=72, ge=0)


class DbConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Seconds a connection to state.db waits for the write lock; 0 fails at once.
    busy_timeout: int = Field(default=DB_BUSY_TIMEOUT, ge=0, le=LIMIT_CAP)


class ModelsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default: str = Field(default="standard", min_length=1)
    merge: str = Field(default="standard", min_length=1)
    strong: list[str] = Field(default_factory=lambda: ["strong"])


class HarnessConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # A tier left out runs on the harness's own default model.
    models: dict[str, str] = Field(default_factory=dict)

    @field_validator("models", mode="before")
    @classmethod
    def _tiers_only(cls, value: Any) -> Any:
        unknown = sorted(set(value) - set(TIERS)) if isinstance(value, dict) else []
        if unknown:
            raise ValueError(f"unknown tier {', '.join(unknown)} (tiers: {', '.join(TIERS)})")
        return value

    @field_validator("models")
    @classmethod
    def _models_not_empty(cls, value: dict[str, str]) -> dict[str, str]:
        if any(not m for m in value.values()):
            raise ValueError("a model must not be empty")
        return value


class ProjectConfig(BaseModel):
    name: str | None = Field(default=None, min_length=1)
    embeddings: EmbeddingsConfig = Field(default_factory=EmbeddingsConfig)
    worktree_dir: str = Field(default=".worktrees", min_length=1)
    lease_ttl: dict[str, int] | int = Field(default_factory=lambda: dict(LEASE_TTL_DEFAULTS))
    max_fix_rounds: FixRounds = Field(default_factory=FixRounds)
    max_merge_attempts: int = Field(default=3, ge=1)
    max_step_failures: int = Field(default=3, ge=1)
    # 0 stops tm investigating on its own; the owner's grant still runs one.
    max_investigations: int = Field(default=1, ge=0)
    condition_ttl: int = Field(default=300, ge=0)
    condition_timeout: int = Field(default=60, gt=0)
    verify_timeout: int = Field(default=VERIFY_TIMEOUT, gt=0, le=LIMIT_CAP)
    verify_jobs: int = Field(default=VERIFY_JOBS, ge=1, le=8)
    verify_budget: int = Field(default=VERIFY_BUDGET, gt=0, le=LIMIT_CAP)
    # Prefixed to every row, gate, hook and heartbeat command tm runs, split as a shell splits it.
    run_wrapper: str = ""
    red_target_decision_after: int = Field(default=3600, gt=0)
    repo_order: list[str] = Field(default_factory=list)
    repos: dict[str, RepoConfig] = Field(default_factory=dict)
    dispatch: DispatchConfig = Field(default_factory=DispatchConfig)
    codegraph: CodegraphConfig = Field(default_factory=CodegraphConfig)
    archive: ArchiveConfig = Field(default_factory=ArchiveConfig)
    db: DbConfig = Field(default_factory=DbConfig)
    sensitive_areas: list[str] = Field(default_factory=lambda: list(SENSITIVE_AREAS))
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    harness: str = Field(default=DEFAULT_HARNESS, pattern=f"^{HARNESS_NAME.pattern}$")
    harnesses: dict[str, HarnessConfig] = Field(default_factory=dict)

    @field_validator("run_wrapper")
    @classmethod
    def _splits(cls, value: str) -> str:
        try:
            shlex.split(value)
        except ValueError as exc:
            raise ValueError(f"'{value}' does not split into words: {exc}") from exc
        return value

    @field_validator("harnesses")
    @classmethod
    def _named_as_a_harness(cls, value: dict[str, HarnessConfig]) -> dict[str, HarnessConfig]:
        bad = sorted(n for n in value if not HARNESS_NAME.fullmatch(n))
        if bad:
            raise ValueError(f"harness name {', '.join(bad)} must match {HARNESS_NAME.pattern}")
        return value

    @field_validator("lease_ttl")
    @classmethod
    def _positive_per_known_action(cls, value: dict[str, int] | int) -> dict[str, int] | int:
        seconds = [value] if isinstance(value, int) else list(value.values())
        if any(s <= 0 for s in seconds):
            raise ValueError("every TTL must be greater than 0")
        unknown = sorted(set(value) - set(LEASE_TTL_DEFAULTS)) if isinstance(value, dict) else []
        if unknown:
            raise ValueError(
                f"unknown action {', '.join(unknown)} (actions: {', '.join(LEASE_TTL_DEFAULTS)})"
            )
        return value

    def wrapper(self) -> list[str]:
        return shlex.split(self.run_wrapper)

    def lease_ttl_for(self, action: Action) -> int:
        if isinstance(self.lease_ttl, int):
            # A single number is the implementer's lease; every other action keeps its default.
            return self.lease_ttl if action == Action.IMPLEMENT else LEASE_TTL_DEFAULTS[action]
        return self.lease_ttl.get(action, LEASE_TTL_DEFAULTS[action])

    def repo(self, repo: str | None) -> RepoConfig:
        """`repo`'s settings; a repository with no entry, or none named, has every default."""
        found = self.repos.get(repo) if repo is not None else None
        return found if found is not None else RepoConfig()

    def default_branch(self, repo: str | None) -> str:
        return self.repo(repo).default_branch

    def remote(self, repo: str | None) -> str | None:
        """Where landings push and tops are read; None unless `repo` pushes, which makes the
        remote-less path (local branches, a push into the repository itself) serve."""
        found = self.repo(repo)
        return found.remote if found.push else None

    def fetch_remote(self, repo: str | None) -> str | None:
        return self.repo(repo).remote


def moved_defaults(before: ProjectConfig, after: ProjectConfig) -> list[str]:
    """Each repository whose default branch differs from `before` to `after`, by name."""
    repos = {*before.repos, *after.repos}
    return sorted(r for r in repos if before.default_branch(r) != after.default_branch(r))


class Resolved(NamedTuple):
    value: Any
    source: str


class RepoKey(NamedTuple):
    repo: str
    path: tuple[str, ...]

    @property
    def is_mapping(self) -> bool:
        return ".".join(self.path) not in _REPO_LEAVES


def _repo_key(key: str) -> RepoKey | None:
    """`repos.<repo>[.<key below it>]` as its repository and path; None for any other key. Read
    from the right, so a repository named `.` or with a dot in its name reads as written."""
    if not key.startswith("repos."):
        return None
    rest = key.removeprefix("repos.")
    below = next((k for k in (*_REPO_LEAVES, *_REPO_MAPPINGS) if rest.endswith(f".{k}")), None)
    repo = rest.removesuffix(f".{below}") if below else rest
    if not repo or {
        "gates",
        "default_branch",
        "after_merge",
        "unlocked_files",
        "migrations",
        "remote",
        "push",
        "codegraph",
        "sparse",
        "generated",
    } & set(repo.split(".")):
        return None
    return RepoKey(repo, tuple(below.split(".")) if below else ())


_HARNESS_KEY: Final = re.compile(r"harnesses\.(?P<name>.+)\.models\.(?P<tier>[^.]+)")


def _harness_key(key: str) -> tuple[str, str] | None:
    """`harnesses.<name>.models.<tier>` as its name and tier; None for any other key."""
    found = _HARNESS_KEY.fullmatch(key)
    return (found["name"], found["tier"]) if found else None


def _with(repos: dict[str, Any], key: RepoKey, value: Any) -> dict[str, Any]:
    out = copy.deepcopy(repos)
    *parents, leaf = (key.repo, *key.path)
    node = out
    for part in parents:
        node = node.setdefault(part, {})
    node[leaf] = value
    return out


def _without(repos: dict[str, Any], key: RepoKey) -> dict[str, Any]:
    out = copy.deepcopy(repos)
    *parents, leaf = (key.repo, *key.path)
    node: Any = out
    for part in parents:
        node = node.get(part)
        if not isinstance(node, dict):
            return out
    node.pop(leaf, None)
    # A gate left with no field is not a gate: `command` is required, so it would fail the
    # validation that follows. Only a gate is dropped, the other mappings stay as written.
    if not node and len(key.path) == 3 and key.path[0] == "gates":
        gates = out[key.repo]["gates"]
        gates.pop(key.path[1])
    return out


def _nest(flat: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in flat.items():
        *parents, leaf = key.split(".")
        node = out
        for parent in parents:
            node = node.setdefault(parent, {})
        node[leaf] = value
    return out


def _flatten(nested: dict[str, Any], prefix: str = "") -> Iterator[tuple[str, Any]]:
    for key, value in nested.items():
        if isinstance(value, dict) and f"{prefix}{key}" not in _WHOLE:
            yield from _flatten(value, f"{prefix}{key}.")
        else:
            yield f"{prefix}{key}", value


def _lookup(dumped: dict[str, Any], key: str) -> Any:
    node: Any = dumped
    for part in key.split("."):
        node = node[part]
    return node


def _require_key(key: str) -> None:
    if key in REPLACED_KEYS:
        raise ConfigError(REPLACED_KEYS[key])
    if key not in KEYS:
        raise ConfigError(f"unknown key '{key}' (valid keys: {_VALID})")


def _yaml(key: str, raw: str) -> Any:
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{key}: not valid YAML (valid keys: {_VALID})") from exc


def _typed(key: str, raw: Any) -> Any:
    """`raw` validated as `key`'s type and dumped JSON-ready; every message names the valid keys."""
    _require_key(key)
    if key in _WHOLE and isinstance(raw, str):
        raw = _yaml(key, raw)
    try:
        model = ProjectConfig.model_validate(_nest({key: raw}))
    except ValidationError as exc:
        error = exc.errors()[0]
        msg = str(error["msg"]).removeprefix("Value error, ")
        # Inside `repos`, the message names the key that failed as a dotted write spells it.
        where = (
            ".".join(str(p) for p in error["loc"] if p != "[key]")
            if key in ("repos", "harnesses")
            else key
        )
        raise ConfigError(f"{where}: {msg} (valid keys: {_VALID})") from exc
    # Only what was set: a stored default would read as a choice someone made.
    return _lookup(model.model_dump(mode="json", exclude_unset=True), key)


def _refuse_dropping(stored: dict[str, Any], repos: dict[str, Any]) -> None:
    dropped = sorted(set(stored) - set(repos))
    if dropped:
        raise ConfigError(
            f"repos: this value would drop the settings stored for {', '.join(dropped)}: "
            "include every repository to keep, set one through `repos.<repo>.<key>`, or remove "
            "one first with `tm config unset repos.<repo>`"
        )


def _default(key: str) -> Any:
    return _lookup(ProjectConfig().model_dump(mode="json"), key)


def _check_bound_pair(
    low_key: str, high_key: str, flat: dict[str, Any], setting: str | None = None
) -> None:
    low, high = flat.get(low_key, _default(low_key)), flat.get(high_key, _default(high_key))
    if low <= high:
        return
    low_name, high_name = low_key.rsplit(".", 1)[-1], high_key.rsplit(".", 1)[-1]
    if setting == high_key:
        raise ConfigError(
            f"{high_key}: {high_name} must not be below {low_name} ({high} < {low}); "
            f"run tm config set {low_key} {high} first"
        )
    if setting == low_key:
        raise ConfigError(
            f"{low_key}: {low_name} must not exceed {high_name} ({low} > {high}); "
            f"run tm config set {high_key} {low} first"
        )
    raise ConfigError(f"{low_key}: {low_name} must not exceed {high_name} ({low} > {high})")


def _check_bounds(key: str, flat: dict[str, Any]) -> None:
    """`flat` is the file about to be written; a bound only applies once both sides are known."""
    for low_key, high_key in _BOUNDS:
        if key in (low_key, high_key):
            _check_bound_pair(low_key, high_key, flat, key)


def _check_all_bounds(flat: dict[str, Any]) -> None:
    """Every bound, for a write that replaces the whole document in one shot."""
    for low_key, high_key in _BOUNDS:
        _check_bound_pair(low_key, high_key, flat)


def _carry_wave_size_over(flat: dict[str, Any]) -> dict[str, Any]:
    """A wave_size stored above the default slots was valid while tick_budget (default 40)
    bounded it; with slots unset it reads as the slots that keep it valid, so an export of such an
    estate restores."""
    wave, slots = "dispatch.wave_size", "dispatch.slots"
    if slots not in flat and flat.get(wave, 0) > DISPATCH_DEFAULTS["slots"]:
        return {**flat, slots: flat[wave]}
    return flat


def hooks_in_merge_words(document: dict[str, Any]) -> dict[str, Any] | None:
    """`document` with each repository's `after_land` hook stored as `after_merge`; None when it
    holds no `after_land`."""
    repos = document.get("repos")
    if not isinstance(repos, dict) or not any(
        isinstance(entry, dict) and "after_land" in entry for entry in repos.values()
    ):
        return None
    renamed = copy.deepcopy(document)
    for entry in renamed["repos"].values():
        if isinstance(entry, dict) and "after_land" in entry:
            entry["after_merge"] = entry.pop("after_land")
    return renamed


READ_CACHE_PATHS: Final = 256
_READ_CACHE: dict[Path, tuple[bytes, dict[str, Any]]] = {}
# `tm web` reads from `asyncio.to_thread` workers.
_READ_LOCK = threading.Lock()


class ConfigStore:
    """`<root>/.taskmanager/config.yaml`, holding only the keys that were set."""

    def __init__(
        self, root: Path, guard: Callable[[ProjectConfig, ProjectConfig], None] | None = None
    ) -> None:
        self.path = root / ".taskmanager" / "config.yaml"
        # Shown the stored and the written `repos` before a write that moves a default branch;
        # raising refuses the write.
        self.guard = guard

    def _parse(self, raw: bytes) -> dict[str, Any]:
        try:
            loaded = yaml.safe_load(raw.decode("utf-8")) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"{self.path} is not valid YAML") from exc
        if not isinstance(loaded, dict):
            raise ConfigError(f"{self.path} is not a mapping")
        return loaded

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        return self._parse(self.path.read_bytes())

    def read(self) -> dict[str, Any]:
        """The checked flat keys of the stored file, parsed only when its bytes differ from the
        last ones read for this path. Keyed by content, not stat: a same-size rewrite within one
        timestamp tick must still be seen."""
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        with _READ_LOCK:
            hit = _READ_CACHE.get(self.path)
        if hit is not None and hit[0] == raw:
            return copy.deepcopy(hit[1])
        flat = self.check_stored(self._parse(raw))
        with _READ_LOCK:
            _READ_CACHE.pop(self.path, None)
            _READ_CACHE[self.path] = (raw, flat)
            while len(_READ_CACHE) > READ_CACHE_PATHS:
                del _READ_CACHE[next(iter(_READ_CACHE))]
        return copy.deepcopy(flat)

    def stored(self) -> dict[str, Any]:
        """The file as written, flat, without the keys that change nothing: no carried-over
        default and no value a read would resolve."""
        return {k: v for k, v in _flatten(self._load()) if k not in INERT_KEYS}

    def hooks_as_merge(self) -> bool:
        """Stores each repository's `after_land` hook as `after_merge`, after copying the file to
        `config.yaml.bak`, and says whether it changed anything. Read and written raw, under the
        lock, before any read through the model, which refuses the old key."""
        with self._locked():
            renamed = hooks_in_merge_words(self._load())
            if renamed is None:
                return False
            shutil.copy2(self.path, self.path.with_name(f"{self.path.name}.bak"))
            write_document(self.path, renamed)
            return True

    def read_in_merge_words(self) -> dict[str, Any]:
        """`read`, with a stored `after_land` hook typed as `after_merge`: the file as a reader
        inside `tm db migrate` sees it before `hooks_as_merge` writes the rename."""
        raw = self._load()
        return self.check_stored(hooks_in_merge_words(raw) or raw)

    def check_migrated(self) -> None:
        """Refuses, writing nothing, a stored file that would not read once state migration 12
        rewrote it."""
        loaded = self._load()
        loaded = hooks_in_merge_words(loaded) or loaded
        self.check_stored(rewrite_stored([], loaded).document or loaded)

    @staticmethod
    def check_stored(document: dict[str, Any]) -> dict[str, Any]:
        """The flat keys a stored `document` reads as, or a ConfigError naming the first one
        that does not."""
        flat = {
            key: _typed(key, value) for key, value in _flatten(document) if key not in INERT_KEYS
        }
        return _carry_wave_size_over(flat)

    def migrate_stored(
        self, wrappers: Sequence[str], timeouts: Sequence[tuple[str, int]] = ()
    ) -> list[str]:
        """Rewrites the stored file as state migration 12 does, `run_wrapper`, while unset, taking
        the first of `wrappers` and `verify_timeout` raised to the largest of the row `timeouts`
        taken out, and returns one line per key it changed and per row above the limit; with no
        key changed, the file is not written. Read and written raw, under the lock: the file may
        not read through the model until it is rewritten."""
        with self._locked():
            done = rewrite_stored([], self._load(), wrappers, timeouts)
            if done.document is not None:
                write_document(self.path, done.document)
            return done.lines

    def claude_ids_as_tiers(self) -> list[str]:
        """Rewrites each Claude id `models.*` holds into its tier and returns the keys that
        changed; with none, the file is not written. Read and written raw, so a stored
        `after_land` stays for `hooks_as_merge` to rename once the state migration commits."""
        with self._locked():
            raw = self._load()
            flat = self.check_stored(hooks_in_merge_words(raw) or raw)
            rewritten = {
                key: claude_ids_as_tiers(value)
                if isinstance(value, list)
                else claude_ids_as_tiers([value])[0]
                for key, value in flat.items()
                if key in ("models.default", "models.merge", "models.strong")
            }
            changed = sorted(key for key, value in rewritten.items() if value != flat[key])
            if changed:
                for key in changed:
                    raw["models"][key.removeprefix("models.")] = rewritten[key]
                write_document(self.path, raw)
            return changed

    def _drop_removed(self, keys: Iterable[str]) -> None:
        """Removes each of `keys` from the stored file without reading its values, so a key no
        read accepts can still be cleared."""
        if not self.path.exists():
            return
        loaded = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        flat = dict(_flatten(loaded)) if isinstance(loaded, dict) else {}
        kept = {key: value for key, value in flat.items() if key not in set(keys)}
        if len(kept) == len(flat):
            return
        if kept:
            write_document(self.path, _nest(kept))
        else:
            self.path.unlink()

    def _check_branches(self, flat: dict[str, Any]) -> None:
        if self.guard is None:
            return
        before, after = self.branches(), ProjectConfig(repos=flat.get("repos", {}))
        if moved_defaults(before, after):
            self.guard(before, after)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Holds an exclusive lock on the estate directory, so two read-modify-writes of the
        file run one after the other and neither loses the other's change."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path.parent, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _write(self, flat: dict[str, Any]) -> None:
        self._check_branches(flat)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Replaced whole, so a concurrent reader sees the old file or the new one and never an
        # empty one, which would read as every default.
        staged = self.path.with_name(f"{self.path.name}.tmp")
        staged.write_text(yaml.safe_dump(_nest(flat), sort_keys=True), encoding="utf-8")
        os.replace(staged, self.path)

    def set(self, key: str, raw: str) -> None:
        with self._locked():
            self._set(key, raw)

    def unset(self, key: str) -> None:
        with self._locked():
            self._unset(key)

    def _set(self, key: str, raw: str) -> None:
        if key == ARCHIVE_HOURS_KEY:
            self._drop_removed(REPLACED_KEYS)
        flat = self.read()
        stored = flat.get("repos", {})
        found = _repo_key(key)
        harness = _harness_key(key)
        if found is not None:
            value = _yaml(key, raw) if found.is_mapping else raw
            flat["repos"] = _typed("repos", _with(stored, found, value))
        elif harness is not None:
            name, tier = harness
            stored_harnesses = flat.get("harnesses", {})
            stored_harnesses.setdefault(name, {}).setdefault("models", {})[tier] = raw
            flat["harnesses"] = _typed("harnesses", stored_harnesses)
        else:
            flat[key] = _typed(key, raw)
            if key == "repos":
                _refuse_dropping(stored, flat[key])
        _check_bounds(key, flat)
        self._write(flat)

    def _unset(self, key: str) -> None:
        if key in REPLACED_KEYS:
            self._drop_removed([key])
            return
        found = _repo_key(key)
        harness = _harness_key(key)
        if harness is not None:
            flat = self.read()
            name, tier = harness
            harnesses = flat.pop("harnesses", {})
            harnesses.get(name, {}).get("models", {}).pop(tier, None)
            if not harnesses.get(name, {}).get("models", True):
                harnesses.pop(name)
            if harnesses:
                flat["harnesses"] = harnesses
        elif found is None:
            _require_key(key)
            flat = self.read()
            flat.pop(key, None)
        else:
            flat = self.read()
            if repos := _without(flat.pop("repos", {}), found):
                flat["repos"] = _typed("repos", repos)
        _check_bounds(key, flat)
        if flat:
            self._write(flat)
        else:
            self._check_branches(flat)
            self.path.unlink(missing_ok=True)

    def resolve(self, key: str, flag: Any = None, stored: dict[str, Any] | None = None) -> Resolved:
        """Flag, then the key's environment variable, then the file (`stored`, when the caller
        has read it), then the default."""
        found = _repo_key(key)
        if found is not None:
            return self._resolve_in_repos(found, stored)
        if (harness := _harness_key(key)) is not None:
            harnesses = self.resolve("harnesses", stored=stored)
            name, tier = harness
            value = harnesses.value.get(name, {}).get("models", {}).get(tier)
            return Resolved(value, "default" if value is None else harnesses.source)
        _require_key(key)
        if flag is not None:
            return Resolved(_typed(key, flag), "flag")
        env = ENV_VARS.get(key)
        if env and os.environ.get(env):
            try:
                return Resolved(_typed(key, os.environ[env]), "env")
            except ConfigError as exc:
                raise ConfigError(f"{env} (environment): {exc}") from exc
        file_values = self.read() if stored is None else stored
        if key in file_values:
            return Resolved(file_values[key], "config")
        return Resolved(_default(key), "default")

    def _resolve_in_repos(self, key: RepoKey, stored: dict[str, Any] | None = None) -> Resolved:
        """A repository with no entry reads as the defaults every repository has; a key under
        it that is not set, such as a gate never configured, reads as None."""
        repos = self.resolve("repos", stored=stored)
        entry = repos.value.get(key.repo)
        node: Any = RepoConfig.model_validate(entry or {}).model_dump(mode="json")
        for part in key.path:
            node = node.get(part) if isinstance(node, dict) else None
        return Resolved(node, "default" if entry is None else repos.source)

    def effective(self) -> dict[str, Resolved]:
        stored = self.read()
        return {key: self.resolve(key, stored=stored) for key in KEYS}

    def project(self) -> ProjectConfig:
        values = {key: r.value for key, r in self.effective().items()}
        return ProjectConfig.model_validate(_nest(values))

    def embeddings(self) -> EmbeddingsConfig:
        return self.project().embeddings

    def wrapper(self) -> list[str]:
        """`run_wrapper` as the argv every command tm runs is prefixed with; empty when unset."""
        return ProjectConfig(run_wrapper=self.resolve("run_wrapper").value).wrapper()

    def lease_ttl(self, action: Action, flag: int | None = None) -> int:
        """`flag` is this claim's own TTL and wins outright; otherwise the action's stored TTL."""
        if flag is not None:
            return int(_typed("lease_ttl", flag))
        return ProjectConfig(lease_ttl=self.resolve("lease_ttl").value).lease_ttl_for(action)

    def branches(self) -> ProjectConfig:
        """Only `repos` resolved: a reader of default branches needs no other key's read."""
        return ProjectConfig(repos=self.resolve("repos").value)

    def rules(self) -> ProjectConfig:
        """`repos` and `sensitive_areas` resolved: what a snapshot's rules read."""
        return ProjectConfig(
            repos=self.resolve("repos").value,
            sensitive_areas=self.resolve("sensitive_areas").value,
        )

    def document(self) -> dict[str, Any] | None:
        """The stored keys as a nested mapping, or None when nothing was ever set."""
        return _nest(self.read()) if self.path.exists() else None

    @staticmethod
    def check_replacement(document: dict[str, Any]) -> dict[str, Any]:
        """The flat file `replace` would write, or a ConfigError when a bound or a type refuses it."""
        flat = {
            key: _typed(key, value) for key, value in _flatten(document) if key not in INERT_KEYS
        }
        _check_all_bounds(flat)
        return flat

    def replace(self, document: dict[str, Any]) -> None:
        flat = self.check_replacement(document)
        with self._locked():
            self._write(flat)


def project_name(root: Path) -> str:
    """What the web view and its browser tab call this estate, so two open side by side differ."""
    return ConfigStore(root).project().name or root.resolve().name
