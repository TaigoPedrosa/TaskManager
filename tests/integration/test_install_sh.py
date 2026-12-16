"""install.sh runs only against a scratch HOME, tool dir and Claude profile, with a stub `claude`
that keeps its marketplaces and plugins as files under the profile."""

import hashlib
import os
import shutil
import signal
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "install.sh"
VERSION = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
PLUGIN = "taskmanager@taskmanager"

STUB_CLAUDE = """#!{python}
import json, os, shutil, sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(" ".join(args) + "\\n")
root = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "stub"
markets, plugins = root / "marketplaces", root / "plugins"
json_out = "--json" in args
args = [a for a in args if a != "--json"]

def version(source):
    pinned = os.environ.get("STUB_PLUGIN_VERSION")
    if pinned:
        return pinned
    checkout = source if Path(source).is_dir() else os.environ["STUB_GIT_CHECKOUT"]
    manifest = Path(checkout) / "plugin" / ".claude-plugin" / "plugin.json"
    return json.loads(manifest.read_text())["version"]

# A source written as `<owner>/<name>[#ref]` lists in the github `repo` form.
def listed(name, source):
    if Path(source).is_dir():
        entry = {{"source": "directory", "path": source}}
    else:
        where, _, ref = source.partition("#")
        kind = {{"source": "git", "url": where}} if "://" in where else {{"source": "github", "repo": where}}
        entry = {{**kind, **({{"ref": ref}} if ref else {{}})}}
    if os.environ.get("STUB_NESTED_SOURCE"):
        return {{"name": name, "source": entry}}
    return {{"name": name, **entry}}

match args:
    case ["plugin", "marketplace", "add", source]:
        market = markets / "taskmanager"
        # Claude Code repoints an added marketplace to a directory, but refuses a git source
        # over any other source.
        if market.exists() and market.read_text() != source and not Path(source).is_dir():
            print("Cannot add marketplace: its source doesn't match its extraKnownMarketplaces entry")
            sys.exit(1)
        market.write_text(source)
    case ["plugin", "marketplace", "list"]:
        print(json.dumps([listed(p.name, p.read_text()) for p in markets.iterdir()], indent=2))
    case ["plugin", "marketplace", "update", name]:
        sys.exit(0 if (markets / name).exists() else 1)
    case ["plugin", "marketplace", "remove", name]:
        if not (markets / name).exists():
            sys.exit(1)
        (markets / name).unlink()
        for plugin in plugins.glob(f"*@{{name}}"):
            plugin.unlink()
    case ["plugin", "install", plugin]:
        market = markets / plugin.split("@")[1]
        if not market.exists():
            sys.exit(1)
        (plugins / plugin).write_text(version(market.read_text()))
        copy = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "plugins" / "marketplaces" / "taskmanager" / "plugin"
        if copy.is_dir():
            cache = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "plugins" / "cache" / "taskmanager" / "taskmanager" / (plugins / plugin).read_text()
            shutil.rmtree(cache, ignore_errors=True)
            shutil.copytree(copy, cache)
    case ["plugin", "update", plugin]:
        sys.exit(0 if (plugins / plugin).exists() else 1)
    case ["plugin", "list"]:
        rows = [{{"id": p.name, "version": p.read_text()}} for p in plugins.iterdir()]
        print(json.dumps(rows, indent=2))
    case ["plugin", "uninstall", plugin]:
        if not (plugins / plugin).exists():
            sys.exit(1)
        (plugins / plugin).unlink()
    case _:
        sys.exit(2)
"""


# Installs nothing: `tool install` leaves a `tm` that prints the checkout's version, so no test
# builds or fetches a package. The real install is the CI install job's.
STUB_UV = """#!/bin/sh
printf '%s\\n' "$*" >> "$UV_LOG"
case "$*" in
    "tool dir --bin") printf '%s\\n' "$UV_TOOL_BIN_DIR" ;;
    "tool list")
        if [ -x "$UV_TOOL_BIN_DIR/tm" ]; then printf 'taskmanager v%s\\n- tm\\n' "$STUB_TM_VERSION"; fi
        ;;
    "export "*)
        out=
        dir=
        while [ $# -gt 0 ]; do
            case "$1" in
                -o) out=$2; shift ;;
                --directory) dir=$2; shift ;;
            esac
            shift
        done
        [ -z "${STUB_UV_EXPORT_EXIT:-}" ] || exit "$STUB_UV_EXPORT_EXIT"
        printf 'directory=%s lock-sha256=%s\\n' "$dir" "$(sha256sum "$dir/uv.lock" | cut -d' ' -f1)" >"$out"
        ;;
    "tool install "*)
        while [ $# -gt 0 ]; do
            [ "$1" != -c ] || cat "$2" >> "$UV_LOG.constraints"
            shift
        done
        mkdir -p "$UV_TOOL_BIN_DIR"
        printf '#!/bin/sh\\necho "tm %s"\\n' "$STUB_TM_VERSION" >"$UV_TOOL_BIN_DIR/tm"
        chmod +x "$UV_TOOL_BIN_DIR/tm"
        ;;
    "tool uninstall taskmanager") rm -f "$UV_TOOL_BIN_DIR/tm" ;;
esac
"""


GITHUB = "https://github.com/TaigoPedrosa/TaskManager.git"
TAG = "v1.0.0"
LOCKS = {"main": "lock of main\n", "other": "lock of other\n", "tagged": "lock of the tag\n"}


def git_in(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def commit_lock(repo: Path, lock: str, message: str) -> None:
    (repo / "pyproject.toml").write_text('[project]\nname = "taskmanager"\n')
    (repo / "uv.lock").write_text(lock)
    git_in(repo, "add", ".")
    git_in(repo, "commit", "-q", "-m", message)


@pytest.fixture(scope="module", autouse=True)
def github_stand_in(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    repo = tmp_path_factory.mktemp("github") / "TaskManager"
    repo.mkdir()
    git_in(repo, "init", "-q", "-b", "main")
    commit_lock(repo, LOCKS["tagged"], "tagged")
    git_in(repo, "tag", "-a", TAG, "-m", TAG)
    commit_lock(repo, LOCKS["main"], "main")
    git_in(repo, "checkout", "-q", "-b", "other")
    commit_lock(repo, LOCKS["other"], "other")
    git_in(repo, "checkout", "-q", "main")
    global GITHUB_STAND_IN
    GITHUB_STAND_IN = repo
    yield repo


GITHUB_STAND_IN: Path


def lock_sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Scratch:
    home: Path
    profile: Path
    tool_bin: Path
    log: Path
    env: dict[str, str]

    @property
    def gemini_link(self) -> Path:
        return self.home / ".gemini" / "extensions" / "taskmanager"

    def plugins(self) -> dict[str, str]:
        return {p.name: p.read_text() for p in (self.profile / "stub" / "plugins").iterdir()}

    def marketplaces(self) -> dict[str, str]:
        return {p.name: p.read_text() for p in (self.profile / "stub" / "marketplaces").iterdir()}

    def tools(self) -> str:
        return run_checked(["uv", "tool", "list"], self.env).stdout


def run(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    proc = subprocess.Popen(
        argv,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=600)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def run_checked(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    res = run(argv, env)
    assert res.returncode == 0, res.stdout + res.stderr
    return res


def install_sh(scratch: Scratch, *args: str) -> subprocess.CompletedProcess[str]:
    return run(["bash", str(SCRIPT), *args], scratch.env)


def scratch_env(tmp_path: Path, *, claude: bool = True, uv: bool = True) -> Scratch:
    home = tmp_path / "home"
    profile = home / "claude-profile"
    for d in (profile / "stub" / "marketplaces", profile / "stub" / "plugins"):
        d.mkdir(parents=True)
    tool_bin = tmp_path / "tool-bin"
    sysbin = tmp_path / "sysbin"
    sysbin.mkdir()
    real_git = shutil.which("git")
    assert real_git is not None
    (sysbin / "git").symlink_to(real_git)
    if uv:
        wrapper = sysbin / "uv"
        wrapper.write_text(STUB_UV)
        wrapper.chmod(0o755)
    path = [str(sysbin), str(tool_bin), "/usr/bin", "/bin"]
    if claude:
        stub_bin = tmp_path / "stub-bin"
        stub_bin.mkdir()
        stub = stub_bin / "claude"
        stub.write_text(STUB_CLAUDE.format(python=sys.executable))
        stub.chmod(0o755)
        path.insert(0, str(stub_bin))
    xdg = tmp_path / "xdg"
    env = {
        "HOME": str(home),
        "PATH": os.pathsep.join(path),
        "CLAUDE_CONFIG_DIR": str(profile),
        "UV_TOOL_DIR": str(tmp_path / "tools"),
        "UV_TOOL_BIN_DIR": str(tool_bin),
        "STUB_TM_VERSION": VERSION,
        "XDG_CONFIG_HOME": str(xdg / "config"),
        "XDG_DATA_HOME": str(xdg / "data"),
        "XDG_CACHE_HOME": str(xdg / "cache"),
        "XDG_STATE_HOME": str(xdg / "state"),
        "XDG_BIN_HOME": str(xdg / "bin"),
        "STUB_LOG": str(tmp_path / "claude-calls.log"),
        "STUB_GIT_CHECKOUT": str(REPO),
        "UV_LOG": str(tmp_path / "uv-calls.log"),
        "TM_ROOT": os.environ["TM_ROOT"],
        "NO_COLOR": "1",
        "TMPDIR": str(tmp_path / "tmp"),
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.file://{GITHUB_STAND_IN}.insteadOf",
        "GIT_CONFIG_VALUE_0": GITHUB,
    }
    (tmp_path / "tmp").mkdir()
    return Scratch(home, profile, tool_bin, tmp_path / "claude-calls.log", env)


def snapshot(root: Path) -> dict[str, str]:
    seen: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_symlink():
            seen[str(p.relative_to(root))] = f"-> {os.readlink(p)}"
        elif p.is_file():
            seen[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
        else:
            seen[str(p.relative_to(root))] = "dir"
    return seen


def test_install_from_a_checkout_installs_tm_and_the_plugin_at_one_version(tmp_path: Path) -> None:
    scratch = scratch_env(tmp_path)

    res = install_sh(scratch, "install", "--from", str(REPO))

    assert res.returncode == 0, res.stdout + res.stderr
    assert f"tm {VERSION} installed at {scratch.tool_bin}/tm, plugin {VERSION}" in res.stdout
    calls = scratch.log.read_text().splitlines()
    assert f"plugin marketplace add {REPO}" in calls
    assert f"plugin install {PLUGIN}" in calls
    assert scratch.plugins() == {PLUGIN: VERSION}
    assert "gemini: skipped, ~/.gemini does not exist" in res.stdout
    status = install_sh(scratch, "status")
    assert status.returncode == 0, status.stdout + status.stderr
    assert f"{PLUGIN} {VERSION}" in status.stdout


def test_install_run_twice_leaves_the_same_state_and_exits_zero(tmp_path: Path) -> None:
    scratch = scratch_env(tmp_path)
    first = install_sh(scratch, "--from", str(REPO))
    assert first.returncode == 0, first.stdout + first.stderr
    state = (scratch.plugins(), scratch.marketplaces(), scratch.tools())

    again = install_sh(scratch, "--from", str(REPO))

    assert again.returncode == 0, again.stdout + again.stderr
    assert (scratch.plugins(), scratch.marketplaces(), scratch.tools()) == state
    assert scratch.marketplaces() == {"taskmanager": str(REPO)}
    assert "plugin marketplace remove taskmanager" not in scratch.log.read_text()


def test_install_at_another_source_moves_tm_and_the_plugin_to_it(tmp_path: Path) -> None:
    scratch = scratch_env(tmp_path)
    git = "https://github.com/TaigoPedrosa/TaskManager.git"

    for args in (["--from", str(REPO)], ["--ref", "main"], ["--ref", "other"], ["--ref", "other"]):
        res = install_sh(scratch, *args)
        assert res.returncode == 0, res.stdout + res.stderr

    assert scratch.marketplaces() == {"taskmanager": f"{git}#other"}
    assert scratch.log.read_text().splitlines().count("plugin marketplace remove taskmanager") == 2
    assert scratch.plugins() == {PLUGIN: VERSION}
    installs = [
        c for c in (tmp_path / "uv-calls.log").read_text().splitlines() if "tool install" in c
    ]
    assert installs[-1].endswith(
        f"git+{GITHUB[:-4]}@{git_in(GITHUB_STAND_IN, 'rev-parse', 'other')}"
    )
    assert install_sh(scratch, "status").returncode == 0


def uv_calls(scratch: Scratch, prefix: str) -> list[str]:
    log = Path(scratch.env["UV_LOG"])
    calls = log.read_text().splitlines() if log.exists() else []
    return [c for c in calls if c.startswith(prefix)]


def tool_installs(scratch: Scratch) -> list[str]:
    return uv_calls(scratch, "tool install")


def exports(scratch: Scratch) -> list[str]:
    return uv_calls(scratch, "export")


def constraints(scratch: Scratch) -> list[str]:
    return Path(scratch.env["UV_LOG"] + ".constraints").read_text().splitlines()


def export_dir(call: str) -> Path:
    argv = call.split()
    return Path(argv[argv.index("-o") + 1]).parent


def work_dirs_left(scratch: Scratch) -> list[str]:
    return [p.name for p in Path(scratch.env["TMPDIR"]).iterdir()]


def test_install_from_a_checkout_installs_with_the_versions_its_uv_lock_pins(
    tmp_path: Path,
) -> None:
    scratch = scratch_env(tmp_path)

    res = install_sh(scratch, "install", "--from", str(REPO))

    assert res.returncode == 0, res.stdout + res.stderr
    (call,) = exports(scratch)
    assert "--locked" in call and "--no-dev" in call and "--no-emit-project" in call
    assert f"--directory {REPO}" in call
    (install,) = tool_installs(scratch)
    assert install.startswith("tool install --force --reinstall -c ")
    assert install.endswith(f" {REPO}")
    lock = hashlib.sha256((REPO / "uv.lock").read_bytes()).hexdigest()
    assert constraints(scratch) == [f"directory={REPO} lock-sha256={lock}"]
    assert not export_dir(call).exists()
    assert work_dirs_left(scratch) == []


def test_install_at_an_annotated_tag_installs_the_commit_the_tag_names(tmp_path: Path) -> None:
    scratch = scratch_env(tmp_path)
    commit = git_in(GITHUB_STAND_IN, "rev-parse", f"{TAG}^{{commit}}")
    tag_object = git_in(GITHUB_STAND_IN, "rev-parse", TAG)
    assert commit != tag_object

    res = install_sh(scratch, "--ref", TAG)

    assert res.returncode == 0, res.stdout + res.stderr
    (install,) = tool_installs(scratch)
    assert install.endswith(f" git+{GITHUB[:-4]}@{commit}")
    assert tag_object not in install
    assert constraints(scratch)[0].endswith(f"lock-sha256={lock_sha(LOCKS['tagged'])}")
    assert work_dirs_left(scratch) == []


def test_install_at_another_ref_installs_its_commit_with_its_uv_lock_pins(tmp_path: Path) -> None:
    scratch = scratch_env(tmp_path)
    assert LOCKS["other"] != LOCKS["main"]

    res = install_sh(scratch, "--ref", "other")

    assert res.returncode == 0, res.stdout + res.stderr
    (install,) = tool_installs(scratch)
    assert install.endswith(f" git+{GITHUB[:-4]}@{git_in(GITHUB_STAND_IN, 'rev-parse', 'other')}")
    (pins,) = constraints(scratch)
    assert pins.endswith(f"lock-sha256={lock_sha(LOCKS['other'])}")
    assert not export_dir(exports(scratch)[0]).exists()
    assert work_dirs_left(scratch) == []


def test_install_stops_before_uv_tool_install_when_uv_lock_cannot_be_read(tmp_path: Path) -> None:
    scratch = scratch_env(tmp_path)
    scratch.env["STUB_UV_EXPORT_EXIT"] = "2"

    res = install_sh(scratch, "--ref", "other")

    assert res.returncode != 0
    assert "uv.lock" in res.stderr
    assert "uv lock" in res.stderr and "uv self update" in res.stderr
    assert len(exports(scratch)) == 1
    assert tool_installs(scratch) == []
    assert not export_dir(exports(scratch)[0]).exists()
    assert work_dirs_left(scratch) == []


def test_install_from_a_checkout_without_a_uv_lock_stops_naming_the_missing_file(
    tmp_path: Path,
) -> None:
    scratch = scratch_env(tmp_path)
    checkout = tmp_path / "no-lock-checkout"
    checkout.mkdir()
    (checkout / "pyproject.toml").write_text("[project]\nname = 'x'\n")

    res = install_sh(scratch, "install", "--from", str(checkout))

    assert res.returncode != 0
    assert "no uv.lock" in res.stderr and "uv self update" not in res.stderr
    assert exports(scratch) == []
    assert tool_installs(scratch) == []
    assert work_dirs_left(scratch) == []


def test_install_stops_before_uv_tool_install_when_the_ref_cannot_be_fetched(
    tmp_path: Path,
) -> None:
    scratch = scratch_env(tmp_path)

    res = install_sh(scratch, "--ref", "no-such-ref")

    assert res.returncode != 0
    assert "no-such-ref" in res.stderr
    assert exports(scratch) == []
    assert tool_installs(scratch) == []
    assert work_dirs_left(scratch) == []


def seed_marketplace(scratch: Scratch, source: str) -> None:
    (scratch.profile / "stub" / "marketplaces" / "taskmanager").write_text(source)
    (scratch.profile / "stub" / "plugins" / PLUGIN).write_text(VERSION)


def plugin_writes(scratch: Scratch) -> list[str]:
    reads = ("plugin list", "plugin marketplace list")
    return [c for c in scratch.log.read_text().splitlines() if not c.startswith(reads)]


@pytest.mark.parametrize(
    "source",
    [
        "TaigoPedrosa/TaskManager",
        "TaigoPedrosa/TaskManager#main",
        "https://github.com/TaigoPedrosa/TaskManager.git",
        "https://github.com/TaigoPedrosa/TaskManager.git#main",
    ],
)
@pytest.mark.parametrize("nested", [False, True], ids=["flat", "nested"])
def test_install_over_a_github_repo_marketplace_updates_it_in_place(
    tmp_path: Path, source: str, nested: bool
) -> None:
    scratch = scratch_env(tmp_path)
    if nested:
        scratch.env["STUB_NESTED_SOURCE"] = "1"
    seed_marketplace(scratch, source)

    res = install_sh(scratch)

    assert res.returncode == 0, res.stdout + res.stderr
    assert plugin_writes(scratch) == [
        "plugin marketplace update taskmanager",
        f"plugin update {PLUGIN}",
    ]
    assert scratch.marketplaces() == {"taskmanager": source}
    assert "resets" not in res.stdout
    status = install_sh(scratch, "status")
    git = "https://github.com/TaigoPedrosa/TaskManager.git"
    assert f"marketplace: taskmanager from {git}{source.partition('#')[1]}" in status.stdout


def seed_cached_plugin(scratch: Scratch, *, stale: bool) -> tuple[Path, Path]:
    seed_marketplace(scratch, "TaigoPedrosa/TaskManager")
    fresh = scratch.profile / "plugins" / "marketplaces" / "taskmanager" / "plugin"
    shutil.copytree(REPO / "plugin", fresh)
    cached = scratch.profile / "plugins" / "cache" / "taskmanager" / "taskmanager" / VERSION
    shutil.copytree(fresh, cached)
    (cached / ".in_use").mkdir()
    (cached / ".in_use" / "900283").write_text("")
    (cached / ".orphaned_at").write_text("1")
    if stale:
        (cached / "workflows" / "tm-wave.js").write_text("const PLUGIN_VERSION = 'old'\n")
    return fresh, cached


def test_install_replaces_a_cached_plugin_whose_files_differ_from_the_marketplace_copy(
    tmp_path: Path,
) -> None:
    scratch = scratch_env(tmp_path)
    fresh, cached = seed_cached_plugin(scratch, stale=True)

    res = install_sh(scratch)

    assert res.returncode == 0, res.stdout + res.stderr
    assert plugin_writes(scratch)[-3:] == [
        f"plugin update {PLUGIN}",
        f"plugin uninstall {PLUGIN}",
        f"plugin install {PLUGIN}",
    ]
    refreshed = [line for line in res.stdout.splitlines() if "refreshing" in line]
    assert len(refreshed) == 1 and VERSION in refreshed[0]
    assert snapshot(cached) == snapshot(fresh)


def test_install_from_a_checkout_replaces_a_cached_plugin_whose_files_differ_from_the_checkout(
    tmp_path: Path,
) -> None:
    scratch = scratch_env(tmp_path)
    seed_cached_plugin(scratch, stale=True)
    seed_marketplace(scratch, str(REPO))
    shutil.rmtree(scratch.profile / "plugins" / "marketplaces")

    res = install_sh(scratch, "--from", str(REPO))

    assert res.returncode == 0, res.stdout + res.stderr
    assert plugin_writes(scratch)[-2:] == [
        f"plugin uninstall {PLUGIN}",
        f"plugin install {PLUGIN}",
    ]


def test_install_leaves_a_cached_plugin_that_matches_the_marketplace_copy_alone(
    tmp_path: Path,
) -> None:
    scratch = scratch_env(tmp_path)
    _, cached = seed_cached_plugin(scratch, stale=False)
    before = snapshot(cached)

    res = install_sh(scratch)

    assert res.returncode == 0, res.stdout + res.stderr
    assert plugin_writes(scratch) == [
        "plugin marketplace update taskmanager",
        f"plugin update {PLUGIN}",
    ]
    assert "refreshing" not in res.stdout
    assert snapshot(cached) == before


def test_install_at_another_ref_over_a_github_repo_marketplace_re_adds_it_and_says_data_resets(
    tmp_path: Path,
) -> None:
    scratch = scratch_env(tmp_path)
    seed_marketplace(scratch, "TaigoPedrosa/TaskManager")

    res = install_sh(scratch, "--ref", "other")

    assert res.returncode == 0, res.stdout + res.stderr
    git = "https://github.com/TaigoPedrosa/TaskManager.git"
    assert plugin_writes(scratch) == [
        "plugin marketplace remove taskmanager",
        f"plugin marketplace add {git}#other",
        "plugin marketplace update taskmanager",
        f"plugin install {PLUGIN}",
        f"plugin update {PLUGIN}",
    ]
    resets = [line for line in res.stdout.splitlines() if "resets" in line]
    assert resets == [
        f"plugin: moving taskmanager off {git}, so Claude Code resets {PLUGIN}'s saved options and data"
    ]
    assert scratch.marketplaces() == {"taskmanager": f"{git}#other"}


def test_uninstall_removes_tm_the_plugin_and_the_gemini_link_and_nothing_else(
    tmp_path: Path,
) -> None:
    scratch = scratch_env(tmp_path)
    (scratch.home / ".gemini" / "extensions").mkdir(parents=True)
    before = snapshot(scratch.home)
    installed = install_sh(scratch, "--from", str(REPO))
    assert installed.returncode == 0, installed.stdout + installed.stderr
    assert scratch.gemini_link.resolve() == REPO
    assert (scratch.gemini_link / "gemini-extension.json").is_file()

    first = install_sh(scratch, "uninstall")
    second = install_sh(scratch, "uninstall")

    assert first.returncode == 0, first.stdout + first.stderr
    assert second.returncode == 0, second.stdout + second.stderr
    assert not (scratch.tool_bin / "tm").exists()
    assert "taskmanager" not in scratch.tools()
    assert scratch.plugins() == {}
    assert scratch.marketplaces() == {}
    assert not scratch.gemini_link.is_symlink()
    assert snapshot(scratch.home) == before
    status = install_sh(scratch, "status")
    assert status.returncode != 0


def test_install_creates_the_gemini_extensions_dir_and_uninstall_removes_only_what_it_made(
    tmp_path: Path,
) -> None:
    scratch = scratch_env(tmp_path)
    gemini = scratch.home / ".gemini"
    gemini.mkdir()

    for _ in range(2):
        res = install_sh(scratch, "--from", str(REPO))
        assert res.returncode == 0, res.stdout + res.stderr
        assert scratch.gemini_link.resolve() == REPO
        assert (gemini / "extensions" / ".taskmanager-created").is_file()
    assert "does not exist" not in res.stdout

    gone = install_sh(scratch, "uninstall")

    assert gone.returncode == 0, gone.stdout + gone.stderr
    assert gemini.is_dir()
    assert not (gemini / "extensions").exists()


def test_install_over_an_existing_gemini_extensions_dir_writes_no_marker_and_keeps_it(
    tmp_path: Path,
) -> None:
    scratch = scratch_env(tmp_path)
    extensions = scratch.home / ".gemini" / "extensions"
    extensions.mkdir(parents=True)

    for _ in range(2):
        res = install_sh(scratch, "--from", str(REPO))
        assert res.returncode == 0, res.stdout + res.stderr
        assert scratch.gemini_link.resolve() == REPO
        assert not (extensions / ".taskmanager-created").exists()

    gone = install_sh(scratch, "uninstall")

    assert gone.returncode == 0, gone.stdout + gone.stderr
    assert extensions.is_dir()
    assert not scratch.gemini_link.is_symlink()


def test_uninstall_keeps_a_created_gemini_extensions_dir_holding_another_file(
    tmp_path: Path,
) -> None:
    scratch = scratch_env(tmp_path)
    extensions = scratch.home / ".gemini" / "extensions"
    (scratch.home / ".gemini").mkdir()
    res = install_sh(scratch, "--from", str(REPO))
    assert res.returncode == 0, res.stdout + res.stderr
    (extensions / "other").write_text("x")

    gone = install_sh(scratch, "uninstall")

    assert gone.returncode == 0, gone.stdout + gone.stderr
    assert sorted(p.name for p in extensions.iterdir()) == ["other"]


def test_install_without_claude_installs_tm_and_prints_the_plugin_commands(tmp_path: Path) -> None:
    scratch = scratch_env(tmp_path, claude=False)

    res = install_sh(scratch, "--from", str(REPO))

    assert res.returncode == 0, res.stdout + res.stderr
    assert (scratch.tool_bin / "tm").exists()
    assert f"claude plugin marketplace add {REPO}" in res.stdout
    assert f"claude plugin install {PLUGIN}" in res.stdout
    assert not scratch.log.exists()


def test_install_without_uv_exits_naming_uv(tmp_path: Path) -> None:
    scratch = scratch_env(tmp_path, uv=False)
    assert run(["sh", "-c", "command -v uv"], scratch.env).returncode != 0

    res = install_sh(scratch, "--from", str(REPO))

    assert res.returncode != 0
    assert "uv is required" in res.stderr
    assert not scratch.log.exists()


def test_status_with_the_plugin_at_another_version_exits_naming_both(tmp_path: Path) -> None:
    scratch = scratch_env(tmp_path)
    scratch.env["STUB_PLUGIN_VERSION"] = "9.9.9"

    installed = install_sh(scratch, "--from", str(REPO))
    status = install_sh(scratch, "status")

    assert installed.returncode != 0
    assert f"tm {VERSION} differs from plugin 9.9.9" in installed.stderr
    assert status.returncode != 0
    assert f"tm {VERSION} differs from plugin 9.9.9" in status.stdout


def test_install_script_parses_and_passes_shellcheck() -> None:
    assert subprocess.run(["bash", "-n", str(SCRIPT)], check=False).returncode == 0
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("shellcheck is not on PATH")
    res = subprocess.run([shellcheck, str(SCRIPT)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout


def test_install_and_uninstall_leave_a_gemini_link_the_user_made(tmp_path: Path) -> None:
    scratch = scratch_env(tmp_path)
    mine = tmp_path / "my-checkout"
    mine.mkdir()
    scratch.gemini_link.parent.mkdir(parents=True)
    scratch.gemini_link.symlink_to(mine)

    res = install_sh(scratch, "--from", str(REPO))
    assert res.returncode == 0, res.stdout + res.stderr
    assert "is a link install did not make" in res.stdout
    assert scratch.gemini_link.resolve() == mine

    gone = install_sh(scratch, "uninstall")
    assert gone.returncode == 0, gone.stdout + gone.stderr
    assert scratch.gemini_link.resolve() == mine


def test_install_repoints_the_gemini_link_it_made_and_uninstall_removes_it(tmp_path: Path) -> None:
    scratch = scratch_env(tmp_path)
    other = tmp_path / "other-checkout"
    other.mkdir()
    for name in (
        "plugin",
        "src",
        "pyproject.toml",
        "uv.lock",
        "README.md",
        "gemini-extension.json",
    ):
        (other / name).symlink_to(REPO / name)
    (scratch.home / ".gemini" / "extensions").mkdir(parents=True)

    for source in (REPO, other):
        res = install_sh(scratch, "--from", str(source))
        assert res.returncode == 0, res.stdout + res.stderr
        assert scratch.gemini_link.resolve() == source

    gone = install_sh(scratch, "uninstall")
    assert gone.returncode == 0, gone.stdout + gone.stderr
    assert not scratch.gemini_link.is_symlink()
    assert not (scratch.home / ".gemini" / "extensions" / ".taskmanager-link").exists()


FAKE_UV = """#!/bin/sh
case "$*" in
    "tool list")
        printf 'taskmanager v1.0.0\\n'
        head -c 400000 /dev/zero | tr '\\0' 'x'
        ;;
    "tool uninstall taskmanager") printf 'uninstalled\\n' >> "$UV_LOG" ;;
    "tool dir --bin") printf '%s\\n' "$UV_TOOL_BIN_DIR" ;;
esac
"""


def test_uninstall_removes_tm_when_uv_lists_more_than_a_pipe_holds(tmp_path: Path) -> None:
    scratch = scratch_env(tmp_path, claude=False, uv=False)
    fake = scratch.tool_bin / "uv"
    scratch.tool_bin.mkdir()
    fake.write_text(FAKE_UV)
    fake.chmod(0o755)

    res = install_sh(scratch, "uninstall")

    assert res.returncode == 0, res.stdout + res.stderr
    log = Path(scratch.env["UV_LOG"])
    assert log.exists()
    assert "uninstalled" in log.read_text().splitlines()
