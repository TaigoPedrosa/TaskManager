# TaskManager

[![CI](https://github.com/TaigoPedrosa/TaskManager/actions/workflows/ci.yml/badge.svg)](https://github.com/TaigoPedrosa/TaskManager/actions/workflows/ci.yml)

A local task tracker for agents: a SQLite graph of specs, plans and tasks that claims each step of a node, merges finished work into its parent's branch or on the branch its spec targets, and verifies it there.

![tm web, the Now view of a seeded estate](docs/tm-web.png)

## Requirements

macOS or Linux; Windows is not supported: tm runs gates, conditions and merges in POSIX process groups and checks them with `ps`. Python 3.14 (uv fetches it); git; every repository tm merges into holds its default branch (`repos.<repo>.default_branch`, `main` unless set) on the remote `repos.<repo>.remote` names, `origin` unless set, or sets that key to `null` to merge into its local branches with no remote; git 2.37 or later for a repository that sets `repos.<repo>.sparse`. The plugin runs in Claude Code.

Optional: [codegraph](https://www.npmjs.com/package/@colbymchenry/codegraph), a code index that implement, fix, review and plan agents query before reading files, and that `codegraph_query` verifications run against. tm uses codegraph as a CLI only: it indexes a repository on its first implement or fix claim, and it never wires codegraph's MCP server into an agent.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/TaigoPedrosa/TaskManager/main/install.sh | bash
```

or, from a clone, `./install.sh`. It installs `tm` with uv and the Claude Code plugin from the same git ref, `main` unless `--ref <ref>` names another, into the profile `CLAUDE_CONFIG_DIR` names (`~/.claude` when unset), and links the Gemini extension when `~/.gemini` exists, creating `~/.gemini/extensions` if it is missing and leaving a link of yours there alone. Pass arguments to the piped form after `bash -s --`:

```bash
./install.sh status        # tm, the plugin and their versions; non-zero when they differ
./install.sh uninstall     # removes what install created
./install.sh --from .      # installs tm and the plugin from this checkout
```

The plugin carries the skills, the `/taskmanager:init`, `:design`, `:plan`, `:tm`, `:task` and `:board` commands, the `tm-op` agent and the `tm-wave` workflow. `tm` and the plugin run at the same version; `install.sh` installs both, and `tm doctor` reports when they differ.

codegraph, the optional extra, installs on its own:

```bash
npm install -g @colbymchenry/codegraph
```

The first implement or fix claim on a repository without an index runs `codegraph init -y <repository>`; `tm guide codegraph` prints how agents use the CLI.

`tm doctor` lists what tm found: the required tools, and codegraph and each repository's index when present. It then lists the worktree leftovers tm left under `worktree_dir` with their sizes and a total, and deletes none.

## Quickstart

A piece of work goes through four steps, then dispatch:

1. `tm init` prepares the project: the estate, the repositories and their gates.
2. `/taskmanager:init <source>` turns a tracker item, a file or your own words into a spec, with
   its open questions as decisions.
3. `/taskmanager:design <spec-id>` settles those decisions and writes the design into the spec,
   ending on an approval decision.
4. `/taskmanager:plan <spec-id>` turns the approved design into plans and tasks with `tm import`.

Then ask Claude Code for a wave: the plugin's dispatcher skill reads `tm guide dispatch` and runs
the `tm-wave` workflow. Without the plugin, write the import document by hand:

```bash
cd my-repo                      # a clone with its default branch on its remote
tm init                         # asks for each setting, the gate included
tm guide plan                   # how to write plan.yaml
tm import --format yaml -f plan.yaml
tm wave discover --session me
tm web
```

- `tm init` asks, at a terminal, for each setting not yet set: the repositories, their default
  branches, the worktree directory, each repository's gate and whether `.taskmanager/` is
  tracked. Re-running it asks only for what is still missing. In a script,
  `tm init --yes --gate .="<your test command>"` asks nothing and sets the gate; `tm guide overview`
  lists every flag.
- `.` names the repository when the tm root is the repository itself, and every task in
  `plan.yaml` names it in `target_repo`; with several repositories under one tm root, each is
  named by its directory.
- `<your test command>` is the gate tm runs on the merged tip before a merge pushes. It may use
  `{worktree}`, `{node}`, `{repo}` and `{target}`, each replaced shell-quoted; every other brace
  reaches the shell as written.
- A spec merges into its own branch, the one its `merge_on` names, and on its repository's default branch (`main` unless set) without one.
- `tm wave discover` prints what is claimable without claiming it, and `tm web` opens the board.

## Features

- One stored status per node, moved only by `tm task start` and the verb that closes each step; blocked, waiting and stale are worked out, never stored
- `review`, `fix` and `merge` flags on every node in place of separate review and fix tasks, on plans and specs too
- Merges as detached jobs: merge, gate against a cached baseline of the target, push, verify
- Edges, decisions and conditions as the only things a node waits on, with a cycle check on every write
- `state.db`, `cache.db` and `audit.db` under `.taskmanager/`, SQLite in WAL mode, with `sqlite-vec` search
- The `tm-wave` workflow (`plugin/workflows/tm-wave.js`): one step per node per tick, on the model id tm names, with the dispatching session woken by `tm monitor` to carry a node the rest of the way

## Lifecycle

A node goes `READY`, `IMPLEMENTING`, `IMPLEMENTED`, then through review, fix and merge as its
`review`, `fix` and `merge` flags say. `tm guide overview` draws the whole cycle.

- Every spec merges into a target branch. Its `merge_on` frontmatter names the feature, release or
  fix branch its work belongs to, and every node under it merges there; taking that branch on to
  environments and to `main` is yours. A spec with no `merge_on` merges into
  `repos.<repo>.default_branch`, `main` unless set. `merge: spec` merges a node where its spec
  merges, and `merge: parent` on the branch of the plan or spec above it.
- Review comes before the merge. Once every child of a plan or spec has merged onto its
  branch, `tm/<container-id>`, that branch is its merge branch: tm syncs its target into it
  where the target moved on, the one review reads it against the target, and the container
  merges onto its target once, to `DONE`. With `review` off it merges as soon as its children
  have.
- One review, on the merge branch. It reads everything the container will merge, so its
  children take `review: false`, `fix: false` and `merge: parent` by default, and a sensitive
  child keeps `review` and `fix` on; an explicit flag on a child still wins, and a child with
  `review` off that would merge into the spec's target is refused.
- Fixes merge without a re-review. A rejection, and the minor findings an approval leaves
  open, are fixed on the merge branch, and the container merges as soon as that fix is done. A
  task is reviewed before it merges too, and fixes an approval's minor findings after it.
- A sensitive node is the exception: its fix gets one re-review, scoped to the open findings,
  before it merges. `sensitive:` names the area as one of those the `sensitive_areas` config key
  lists (`tenant`, `rls`, `crypto` and `migration` unless set), or a list of them
  (`sensitive: [tenant, rls]`); a node whose `declared_files` or commits hold a path matching one
  of its repository's `repos.<repo>.migrations` globs is sensitive without the key.

## Web

`tm web` serves the board on 127.0.0.1 by default: the page, its static assets, a live socket, the
estate document and the event ledger. The socket protocol and the HTTP reads are in
[docs/web-protocol.md](docs/web-protocol.md).

`tm web --bg` (`--background`) serves from a detached process and returns, printing the URL, the pid and
the log path (`.taskmanager/web.log`); a second `--bg` prints the running server instead of starting
another, and `tm web stop` ends it. `.taskmanager/web.json` records the serving pid and URL.

- The toolbar holds six views, in order: Now (`/now`), what is running and what is next;
  Decisions (`/decisions`), open, answered and withdrawn; Specs (`/specs`), each spec with its
  plans and tasks; Map (`/map`), the node graph; Stats (`/stats`), charts over a window of days;
  and Timeline (`/timeline`), the event ledger. `/` opens Now, for `tm web` and for a static
  export (`tm web export`) alike.
- Selecting a node or a decision opens the item panel beside the view, with Overview, Events and
  Raw tabs and the rest a kind carries. The URL is the page's state: `?item=<id>` selects the
  item and `?tab=<tab>` its tab, so `/map?item=API-AUTH&tab=events` is a link to share. On a
  live server an older `/<view>/<id>` link is redirected to `/<view>?item=<id>`, so the item opens
  selected, and a path whose view no longer exists (`/graph/X`, `/document`) answers 404.
- A static export, opened from a file, has no paths of its own, so it carries the same path and
  query after `#/`: `spec-dashboard.html#/map?item=API-AUTH`. It embeds the estate document and
  the latest 5000 events, so every view works from the file. There an older `#/<view>/<id>` opens
  that view with nothing selected, since only the first path segment is read.
- Decisions answers with a picked option or a custom answer, plus an optional rationale;
  withdrawing takes a reason, and either can be reopened.

## Upgrading from 0.2

0.3.0 does not open an estate written by 0.2: it refuses with the command to run. Export the old estate with the old version first; `tm init --archive` then moves the old files aside and starts fresh, and the work still in flight is re-imported. `tm guide overview` carries the whole runbook.

## Upgrading to 0.3.1

- `state.db` moves to schema 2 on first open (adds `nodes.rev` and its update triggers); a
  0.3.0 checkout still opens a 0.3.1 `state.db` unchanged, since 0.3.0 never reads that column.
- An `owed` section is refused on write. Register the owed work as its own spec, plan or task,
  depending on the node that owed it, instead of writing it into a section.
- The `tm-wave` workflow script and the `tm` binary upgrade together: the 0.3.1 script reads
  with `tm task get --fields`, which a 0.3.0 `tm` refuses as an unknown option, so a checkout
  pulled without reinstalling `tm` fails every read.

## Upgrading to 0.3.4

- `state.db` moves to schema 3, whose `nodes` table accepts the status a merged node held while its review was owed, and 0.3.4 never migrates
  it on open. After installing 0.3.4, run `tm db migrate` once in each existing project.
- `tm db migrate` first copies `.taskmanager/state.db` to
  `.taskmanager/state.db.schema<n>.bak`, `<n>` being the schema it was at (2 for an estate
  0.3.3 wrote), then migrates it to schema 3.
- Until then every other command that opens the estate refuses with exit 1, naming
  `tm db migrate` and the backup path.

## Upgrading to 0.3.23

- `state.db` and `archive.db` move to schema 9, which adds node reservations. Run `tm db migrate`
  once in each existing project, with no lease live; until then every command that opens the
  estate refuses, naming `tm db migrate` and the backup path.
- `tm monitor` replaces `/loop` in the dispatcher: `tm guide dispatch` says how to drive ticks off
  it. `dispatch.tick_min` and `dispatch.tick_max` are inert; `tm config unset` them.

## Upgrading to 0.3.24

- `state.db` and `archive.db` move to schema 10. Run `tm db migrate` once in each existing
  project, with no lease live. It rewrites the Claude ids stored in `acceptable_models` and
  `review_models` (nodes and `archive.db`) and in `models.default`, `models.merge` and
  `models.strong` of `config.yaml` into tiers: Haiku to `light`, Sonnet to `standard`, Opus and
  Fable to `strong`. Ids of other vendors stay as written. `tm restore` does the same to an export
  an earlier release wrote.
- Harness profiles map a tier to a model per agent CLI: `claude-code` is built in, `harness` picks
  the default one, `--harness <name>` picks one per call, and `harnesses.<name>.models.<tier>` maps
  a tier. A tier left unmapped runs on the harness's own default model. `tm harness list` and
  `tm harness models <name>` show what is available.

## Upgrading to 0.3.25

- `tm monitor` exits after its first batch, printing the `next:` command that re-arms it; start
  that command in the background after acting on the batch. `--keepalive` streams as plain
  `tm monitor` did before. `--once` is still accepted and means the same as no flag.
- A Done spec or plan reopens with `tm task reopen <id> --note "<why>"` to take new plans or
  tasks, and `tm plan move <plan> --spec <spec>` moves a plan with its tasks.

## Upgrading to 0.3.26

- `tm web` opens on Now, beside Decisions, Specs, Map, Stats and Timeline; the Document, Graph and
  Waves views are gone. A script reading `GET /api/nodes`, `/api/statuses`, `/api/meta` or
  `/api/waves` reads `GET /api/estate` instead, and a `/ws` client speaks protocol v2.

## Upgrading to 0.3.27

- `state.db` and `archive.db` move to schema 11, which counts each node's investigations. Run
  `tm db migrate` once in each existing project, with no lease live; until then every command that
  opens the estate refuses, naming `tm db migrate`.
- `tm task complete` refuses a step whose commits change a line outside its keys (`declared_files`
  exclusive, `shared_files` adding children only), a container's fix included: add the key with
  `tm task declare <task> --add <key> [--shared]`, or take the change off the branch.

## Upgrading to 0.3.28

- `tm db migrate` runs with leases live and keeps them. A step whose command was refused with the
  old schema reruns that command after the migration, with the same agent and token.
- `tm db migrate` refuses while a merge or sync job runs, with nothing written. Run it again once
  the job ends.
- A `tm web` started before a migration stops itself. `tm db migrate` names the web server it
  finds running and says to stop it and start `tm web --bg` again.
- "with no lease live" in the notes above no longer applies.
- The dispatch width lives in config: `tm config set dispatch.slots <n>` and
  `dispatch.max_strong <n>`. The older width flags and workflow args are refused. Point a tm-wave
  `scriptPath` at the current plugin, or run the workflow by name. A downgrade below 0.3.28 first
  removes `dispatch.slots` and `dispatch.max_strong` from `.taskmanager/config.yaml`.

## Upgrading to 0.3.29

- `state.db` and `archive.db` move to schema 12. Run `tm db migrate` once in each existing
  project. It takes `timeout` and `systemd-run` out of stored checks and gate commands, puts the
  wrapper they carried in `run_wrapper`, and clamps every stored limit to 600 s.
- Each gate declares `junit` or `failing_pattern`; until one is set, the repository's nodes are
  held.
- A verification row that names tests outside its task's `declared_files`, runs them in parallel, or
  substitutes anything but `$(mktemp -d)` is refused, and holds its task's next claim. Rewrite it
  with `tm verify add` and `tm verify remove`.

## Upgrading to 0.3.30

- `state.db` and `archive.db` move to schema 23. Run `tm db migrate` once in each existing
  project; it keeps every lease. It keys the `investigate` option of every stored failed decision
  `reopen`, records a proving result for every verification that exists, so
  no existing task is held as unproved, folds each finding's `rule` into its text as a last line
  `rule: <text>`, and drops the checks table, which `tm check` and `tm finding add --rule` no longer
  write. An `attestation` section and the `gate_lane` and `soft_depends_on` keys are refused;
  `tm restore` of an older export skips them.
- Every command run under a claim is refused without the claim's `--token`, or with an `--agent` or `--token` other than the live lease's, and renews
  the lease: `tm task complete`, `release`, `heartbeat`, `review`, `declare`, `tm finding
  add|close|dispute`, `tm note add`, `tm section append`, `tm verify replace` and `tm job resume`.
- A task is held until each verification has been seen red where its work is absent
  (`tm verify run <id>`), and a spec's first claim waits for `tm gate run <repo> --spec <spec-id>`.
  `tm task complete` refuses a branch whose verifications did not pass at its tip.
- The dispatch width has a cap per tier: `dispatch.max_standard <n>` and `dispatch.max_light <n>`
  beside `dispatch.max_strong`, each unset meaning no cap below `dispatch.slots`. The web's wave
  total is the schedule over every spec at that width. `db.busy_timeout <seconds>` sets how long a
  write waits for the lock (60 by default). A downgrade below 0.3.30 first removes
  `dispatch.max_standard`, `dispatch.max_light` and `db.busy_timeout` from
  `.taskmanager/config.yaml`. `repos.<repo>.generated` maps a glob to the command that rebuilds a
  generated file a merge conflict touches.
- A `tm-wave` workflow of this release refuses a `tm` of another version: reinstall both together.

## Upgrading to 0.3.32

- `state.db` and `archive.db` gain a state step. Run `tm db migrate` once in each existing project;
  it gives each open failed decision the `investigate` option and a custom answer that reopens.

## Development

Python 3.14 through [uv](https://docs.astral.sh/uv/) and Node 22 for the script tests.

```bash
uv sync
scripts/gate --workers 4
```

## License

TaskManager is released under the [MIT License](LICENSE).
