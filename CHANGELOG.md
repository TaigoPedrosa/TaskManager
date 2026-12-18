# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.33] - 2026-12-18

### Added

- `tm wave discover --only <node-id>` chooses among the named nodes alone, once per id.
- A node whose sync succeeds takes its next step in the same run when a slot is free.
- A row that passed on a tree is not rerun at a commit with that tree; its result line reads
  `cached` with the reused run's seconds.
- Identical rows in one verify run run once, the others reporting `shared with #<id>`.

### Changed

- A fix runs on the last tier of `acceptable_models` that `models.strong` does not list, else the
  first; a sensitive node's fix runs on `strong`, and so does a fix after the third rejecting
  review.
- A container's rows are its own and those of the tasks whose code it carries, run as one set
  under one `verify_budget`. A plan's merge no longer runs the rows of `merge:` spec descendants on a
  branch that does not hold their code yet.
- `tm verify replace` keeps the row's `--tree`, `--count-pattern` and `--min-tests` unless given,
  takes them as `tm verify add` does, and refuses what `tm verify add` refuses.
- A verify run's printed and ledgered seconds are the wall time it took.

### Fixed

- `count_pattern` and a gate's `tests_ran` match per line, so a pattern anchored with `^` reads TAP
  and pytest output.
- A branch move never waits on the push lock.
- A re-claim discovery in tm-wave whose relay fails frees the reservation it made.
- The window picker's range test hovers through the real pointer, so it passes beside the other
  browser rows.

## [0.3.32] - 2026-12-16

### Added

- The web's Settings dialog shows `config.yaml` as stored, which keys an environment variable
  overrides, and writes or removes each editable key. `GET /api/config`, `PUT /api/config/{key}` and
  `DELETE /api/config/{key}` go through the operation `tm config set` and `tm config unset` call
  and record the same ledger row; a key outside `editable` answers 403, a refused value 400, and a
  `default_branch` move the estate refuses 409. The snapshot carries the settings document's hash.
- The Map, Stats and Timeline show a plan's and a spec's review and fix steps, one block per step.
- A window picker on Stats and the Timeline: presets, a two-month calendar with range selection,
  and a Range field that reads a range string. A live custom window has no end and ticks with the
  view that shows it.
- The web names each node's stored end state, Done, Abandoned, Superseded or Deferred, in every
  view, and an archived node keeps its stored status.

- The effects `defer_with_dependents` and `abandon_with_dependents` set a node aside together with
  every node that waits on it, and the container a rollup then moves. The wait-cycle decision's
  `defer` and the stranded decision's `defer` and `abandon` carry them; an
  option written by hand keeps `abandon` and `defer`. Each node an effect moves has its own
  `task defer`, `task abandon` or `task reopen` row in the ledger.
- The wait-cycle decision proposes the file waiter that sets aside the fewest tasks.
- The stranded decision covers the dependents of the set-aside node's subtree and is held by the
  topmost set-aside node. A write that sets nodes aside or brings one back settles its own
  decisions, tm withdraws the decision once its node is back, and the sweep raises it again while a
  node waits on a set-aside node with none open. A custom answer is recorded and the sweep raises a
  new decision quoting it.
- A state step rewrites the open wait-cycle and stranded decisions to the new options, and
  `tm restore` rewrites them in an export.

### Changed

- The failed decision asks `investigate, or reopen with your own answer?`: `investigate` grants
  one more investigate step and a custom answer reopens the node with the answer as its note;
  `abandon` is no longer offered. `max_investigations` 0 stops tm investigating on its own and
  leaves the owner's grant.
- `tm monitor --session` with no `--spec` reads the whole estate, and the `next:` line carries the
  scope a run was given. A stored scope in the session file is dropped.
- Stats is reworked: the tiles sit in one row, with no Waiting on you tile. Agent time, bucketed at
  30m, 1h, 6h or 1d, sits over its Aggregate, and Merged has the same bucket control. Wall time has
  a Spec, Plan and Task level with collapsible rows, and one chart gives harness by tier.
- The web takes the v4 prototype's visual changes that need no multi-harness or orchestration work.
- Config parses with less work, and a simulated wave keeps its lock sets while no node moves in or
  out of a set-aside state.

### Fixed

- A stopped gate closes its output pipe, so no worker inherits it.
- A stopped web server waits for a snapshot build a cancelled refresh left running, so the
  connections it opened close with it.

## [0.3.31] - 2026-12-16

### Added

- `tm import` and `tm import --dry-run` print an `overlap:` line for each open task under a touched
  spec and each other container whose open tasks declare one of its files on the same target,
  naming the tasks, the files and the node whose landing meets their edits. A planner sees a
  declared-file wait before the work starts. The lines only report.
- A task whose start would close a wait cycle is held (`starting it closes a wait cycle: <id> <-
  ... <- <id>`), and `tm task start` refuses it with the same text, so a dispatcher never starts the
  step that deadlocks two specs. A held node already in a cycle keeps its reason and gains `; wait
  cycle <hash>: <id> <- ... <- <id>`; `tm wave discover --lines` carries only `; wait cycle <hash>`
  and the JSON payload gains `cycles`.
- `tm task get --json` and `--yaml` print `wait_cycle`, the cycle the node sits in or null, and the
  text form a `wait cycle:` line. The web item panel lists the cycle's ids as links, the map draws
  an avoidance blocker as kind `closes`, a node in a cycle has no wave and is drawn stuck, and the
  timeline places a file waiter after the landing it waits on.
- Discovery raises one decision per wait cycle, `wait-cycle-<hash>-<n>`, proposing the lowest
  priority waiter in the cycle with the options `defer` (the task leaves its spec's count until the
  node it waits on lands) and `wait`. It withdraws the decision once the cycle is gone, and raises
  another only when the cycle forms again after a deferral.

### Changed

- tm says merge where it said land, and `DONE` is the one end state: `COMPLETED` and `LANDED`
  are gone. The keys are `merge_on`, `merge_order` and `repos.<repo>.after_merge`, the flags
  `--merge-on`, `--merge-order`, `tm decision add --blocks-merge` and `tm decision block
  --merge`, the command `tm merge start`, the job kind `merge` with the steps `merge-ref`, `checks`
  and `merge`, and the finding source and condition stage `merge`. `tm decision get --json` prints
  `merge_blocked`, and the web estate lists `merges` and a decision's `merge`. An old spelling
  given as input is refused like any unknown value.
- A container is reviewed and fixed on its own branch `tm/<container-id>` before it merges. tm
  syncs the target into that branch where the target moved on, the one review reads it, and the
  container then merges once onto its target.
- `tm db migrate` rewrites every stored status, key, job, finding source and condition stage to
  the new names. A node that was merged with a review still owed becomes `DONE` with an `owed:`
  line in its `:merge` section, and tm raises a `decision-owed-review-<node-id>` decision naming
  the owed review; a rerun raises only the decisions that are missing.
- tm's own state schema changes are named steps: `state.db` and `archive.db` record each step
  they applied, so schema changes from separate branches land in any order. `tm db migrate`
  brings an estate from 0.3.30 or earlier through its old migrations, records what its schema
  held, then applies every step it lacks, each in its own transaction, and prints a line per
  step. It still backs the database up first, keeps every lease and refuses while a job runs. An
  estate lacking a step is refused with `run tm db migrate`; one holding a step this tm does not
  know is refused as newer, naming the step. A pre-step tm refuses a migrated estate as newer.
- `declared_files` and the new `shared_files` list lock keys, not bare paths. A key names a whole
  file (`path`), a Python symbol (`path::Class.method`), a module's imports (`path::<imports>`),
  the module-level lines no symbol owns (`path::<module>`), or a Markdown heading
  (`path#Heading`, `path#<preamble>`). An exclusive key lets the step change the lines it names; a
  shared key, in `shared_files`, lets it only add children. A string `declared_files` and a
  `files` key are refused by the parser.
- Two steps conflict only over keys in one lock domain: the branch their edits land on. A hold
  lasts until its holder lands there, so a task waits on another spec's task only when both edit
  the same key on the same branch.
- Discovery releases a hold that would close a wait cycle and names the cycle, so the step that
  would close it stays claimable.
- A fix waits on the holders of its declared files as an implement does, and a claim freed from a
  file wait syncs the holder's landed code into each base it builds on, so it never builds on a
  tree that lacks the landing it waited for.
- `tm task declare <node> --add <key>` adds a key the implement or fix step holding the node now
  edits, and locks it; `--shared` adds it as a shared key. A key another started task holds in the
  same domain is refused, naming the holder.
- `tm task complete` of an implement or a fix refuses a change outside the node's exclusive keys,
  naming the lines and the `tm task declare` that adds the key. A container's fix is checked
  against its descendants' keys and the ones it declares.
- `tm db migrate` rewrites a stored string `declared_files` and a `files` key into lists of keys,
  and maps each lock row to an exclusive key over its whole file in its domain. A path is a whole-file
  key as the filesystem spells it, brackets, spaces and a `#` outside a `.md` path included, and the
  same migration writes `./a.py` as `a.py` in declared files and verification paths.

### Fixed

- `tm restore` rebuilds an export in which a spec holds a COMPLETED plan before its other plans:
  it stores every document as one write judged against the estate before the restore, and every
  node keeps its exported status. An export file whose JSON is not a mapping is refused.

## [0.3.30] - 2026-12-08

### Added

- A verification run builds one venv for each commit of a uv project that two or more of its
  `test_command` rows run at, and exports it to the rows as `UV_PROJECT_ENVIRONMENT` with
  `UV_NO_SYNC=1`, so a row's `uv run` no longer builds and compiles a venv of its own.
- Every verification run is stored, with the commit it ran at, in `verification_results`
  (state schema 15). `tm verify list` has a `Last` column, and `tm task get --json`, the web panel,
  export and restore carry each row's last result.
- A task is held until each of its verification rows has been seen red where its work is absent
  (`unproved: <row> never seen red (tm verify run <id>)`), and a task with no verification or no
  `declared_files` is held `no verifications` or `no declared_files`. The migration to schema 22
  records a proving result (`ran_by: migration`) for every verification that exists when it runs,
  so no existing task is held on upgrade.
- `tm task complete` of an implement or a fix refuses unless every verification its landing runs
  passed at the branch tip, naming each row and `tm verify run <id> --ref tm/<id>`. An implement
  that carries no commit of its own is refused too.
- A row may carry `tree: true` (`tm verify add --tree`, the import key): its command runs with its
  cwd at a detached worktree of the task's repository at the ref. `count_pattern` and `min_tests`
  fail a row whose output counts fewer tests than required, and the type `file_contains` checks a
  file's content at the ref.
- A container's landing and `tm verify run <container>` run one row set: its own rows and every
  descendant task's, labelled by node id.
- `tm verify replace <id> <verification-id> --finding <n>` replaces one row under a fix lease.
  `tm verify add`, `tm verify remove`, `tm section set` and `tm task update` of acceptance,
  verifications or review flags on a node under a live implement or fix lease are refused without
  that lease's token.
- `tm gate run <repo> --spec <spec-id> [--ref <ref>]` runs a repository's gate on a spec's target
  and stores the run as the baseline a landing compares against. A spec's first claim is held
  `gate unproved on <repo> <target>` until a baseline that ran tests exists, and a landing that
  moves a target stores its green run as the baseline of the commit it pushed.

- A landing runs the node's verifications once, on the merge tree, before the target moves, on
  every target. A landing that finds nothing of the branch to land still runs the rows no step of
  the job ran, on the target, and a red row fails it as the node's own defect.
- A task branch that carries no commit of its own is refused as the node's defect, never read as
  already landed.
- A gate run that times out is reason `gate timeout`, never an own defect. Every finished run's
  test count is read: none on the target's run is reason `no tests`, none on the node's alone is
  an own defect, and a junit report whose cases are all skipped counts as no test. The gate
  baseline cache gains `tests_ran`, so a cached run with no count is run again.
- `tm job resume <job> --push --tip-failing <ids|@file> --base-failing <ids|@file>` attributes the
  failing tests of both runs and ledgers every push on a red gate (`push on red`); `--push` without
  both sets is refused. `tm job resume` refuses a worktree with tracked changes, and a stop after
  a resume counts a failed step only when its reason and base are the ones resumed from.
- `tm job log <job> [--run tip|base]` prints a landing or sync job's log, or one gate run of it.
- `no gate`, `no tests` and `no branch` stops open a decision that holds the node's landing and
  count no failed step; answered `fixed`, the next merge claim resumes the job, and an abandon or
  defer of the node expires a parked job first. `branch_locked` parks on a condition that tm's own
  lock test clears, and `push_failed` retries once when every try lost to a moving branch.
- A landing's own verification red only on tests the target also fails parks for the target's red,
  and a sync's red parent gate is compared with both parents: a failure a parent already has is a
  decision, not a job for an agent. A job stopped for `parent red` resumes at its gate.
- `repos.<repo>.generated: {<glob>: <command>}` rebuilds the generated files of a conflict
  (a lockfile, say) with the repository's own command, and a conflict made only of them never
  reaches an agent.
- A claim that reuses a task's branch first merges its base into it, moving a worktree with
  uncommitted changes aside to `<path>@<n>` and naming its paths in `uncommitted:` and in `:merge`.
  A claim that seeds `.codegraph/` excludes it from git.
- A decision may hold a node's landing alone: `tm decision add --blocks-landing <ids>` and
  `tm decision block <id> --landing --tasks <ids>`. A block on a node mid-step takes effect when the
  step ends.
- A fix that disputes a blocking finding sends any node to its re-review.

- `tm decision add --findings <node>#<n>,…` with a ruling as an option's fifth field
  (`key|Label|description|effect|dismissed`) rules on the named findings when answered: `dismissed`
  closes, `minor` demotes, `upheld` keeps open and blocking. A re-review cannot reopen or refile a
  ruled finding. `tm finding list` has a `Ruling` column (schema 20).
- `tm finding close --commit` refuses a commit the finding's branch already held when it was filed
  (schema 16). A container's fix may close or dispute the completed children's findings its brief
  lists.
- A brief and a claim carry every answered decision the node or an ancestor waited on, with its
  note. `tm decision get` prints the note.
- A re-review claim carries `answered_since_verdict`, and `tm task review` takes its verdict from
  the open blocking findings when no verdict flag is given.
- `tm decision add` prints on stderr the `tm monitor --session` command that waits for the answer,
  the `tm decision answer` command and the board's URL; the raiser defaults to `TM_SESSION`. A
  decision raised with `--raised-by` shows under the spec of the node it blocks.
- `--question-file`, `--title-file` (on `tm spec add`, `tm plan add`, `tm task add`) and
  `--decision-file` (on `tm task release --blocked`) read text from a file; `tm section get <id>
  <key>` takes the key as its own argument; `tm section append <id>:<key> --file <path>` appends
  one entry atomically, and `tm note add` is accepted under a merge or sync lease.

- `dispatch.max_standard` and `dispatch.max_light` cap a wave's steps per tier beside
  `dispatch.max_strong`. A candidate whose tier is full is held `no free <tier>-model slot`, and the
  web's wave total is the schedule over every spec at that width.
- `tm task declare <id> --add <path>…` declares and locks one more path under a claim, and refuses
  one a started task holds.
- `tm task heartbeat <id> --detach -- <command>` runs a command as a job that keeps the lease alive
  and stops with it; `tm job status <job> --wait <s>` waits on it.
- `tm task update --merge <value> --new-branch` and `--set land_on=<branch> --new-branch` re-cut a
  node's branch onto its new landing in one write.
- `tm import --dry-run` prints the shape, with the waits discovery imposes, and writes nothing.
  The spec frontmatter key `design_gate` names the design's approval decision, and `tm import`
  refuses a plan under it until that decision is answered `approve`.
- `tm rules <node-id> --dir <rulesDir>` lists the rule files that match a node's declared files, and
  tm-wave gives each agent only those.
- `tm wave discover --reserve-limit <n>` reserves at most `n`; each tm-wave run passes its
  `maxBatch`, refuses a `tm` of another version and frees what a failed discovery reserved.
- The review of a sensitive node, a plan and a spec routes to `models.strong[0]`, and setting
  `sensitive` turns review and fix on.
- `tm monitor` prints each decision as it stands in its batch, the rows its own session's sweep
  wrote, and a `start` line when re-armed. The web files a decision under the spec of the node it
  blocks.
- `db.busy_timeout` (seconds, default 60) is how long every `state.db` connection waits for the
  write lock, where it was a fixed 5 s. A command that still cannot get the lock exits 75 with one
  stderr line and writes nothing.
- `tm task start --detach` runs a claim in a process of its own and prints the file its result
  lands in; `tm task start-result <file> --wait <s>` prints that result and exits with the claim's
  code, 4 while it runs and 5 when its process died. tm-wave claims this way, so a checkout past
  the runner's 600 s is waited for, never killed or released.
- A lease records `claim_ready_at`, the moment its claim finished, in `tm run list`, `tm task get
  --json` and the web panel. Schema 21 stamps every lease that exists with its `acquired_at`.

### Changed

- `state.db` and `archive.db` move to schema 23. `tm db migrate` keeps every lease. It keys the `investigate` option of every
  stored failed decision, and the answer that chose it, `reopen`. It folds each
  finding's `rule` into its text as a last line `rule: <text>` and drops the checks table, so no
  rule text is lost, and `tm restore` of an older export applies the same fold. Every guide,
  skill and prompt states what tm now does.
- Every owned command (`tm task complete`, `release`, `heartbeat`, `review`, `declare`, `tm finding
  add|close|dispute`, `tm note add`, `tm section append` under a claim, `tm verify replace` and
  `tm job resume`) renews the lease and is refused without the claim's `--token`, or with an `--agent` or `--token`
  other than the live lease's.
- A `tm task start` that is refused with an error counts a failed step, so a repeated refusal
  reaches `max_step_failures` and the investigation. A `FAILED` node left with no decision gets one
  again at the next sweep, and one whose decision the owner withdrew is listed as held.
- An investigation closes only after a change its step reads, or with `tm task complete --unchanged
  "<cause>"`. The failed decision's options are `abandon` and `reopen`; an earlier `investigate`
  answer still reopens.
- `tm task reset` refuses to leave `FAILED` and to re-enter review once a node has been reviewed.
- `tm import` refuses step-written keys (`kind`, `status`, `outcome`, `verdict`, `review_cycles`,
  `merge_attempts`, `step_failures`, `investigations`, `resume_at`, `fix_for`, `claimed_from`) and
  a document that would write over a node that is not `READY`; `tm restore` is exempt.
- An excluded node holds the files it declares only when it could run this wave, and a hold for a
  file overlap names the node. `--land-order` refuses a name that is no repository, and a `land_on`
  with a character outside `[A-Za-z0-9._/-]` is refused.
- A claim whose write fails after its lease is written is undone, and a cleanup write that fails
  never hides the claim's or the landing's own outcome.
- A refusal tm prints to an agent never names an owner-only command as its fix: it names one the
  agent can run, or says the owner clears it.

### Removed

- The `tm check` group and `tm finding add --rule` are refused, naming what replaces them: a check
  is a verification row, and a rule is part of the finding's text.
- An `attestation` section and the `gate_lane` and `soft_depends_on` frontmatter keys are refused by
  `tm import`, `tm section set` and `tm task update --set`, each naming what replaces it; `tm
  restore` of an older export skips them and prints one line per kind.
- The verification run after a target moves, and the `or attest the task` clause of `tm verify run`'s
  exit-2 message.

### Fixed

- `install.sh` installs tm with the versions `uv.lock` pins, read through `uv export --locked`,
  so a fresh install no longer resolves a newer FastAPI whose telemetry breaks `tm web`. CI's
  install job starts the installed `tm web` and requests a page from it.
- `tm web` probes a port the way uvicorn binds it, so a port held only by TIME-WAIT connections
  after `tm web stop` is taken again instead of skipped.
- Every `tm db migrate` lists each refused row of an open node, read as the runner runs it.
  Migration 12 and `tm restore` raise `verify_timeout` to the largest timeout they strip from a row.
- The row rule and the row strip read a quoted heredoc's body as text.
- `tm verify add` of a row already stored exits 1, or answers 409, and writes nothing.

## [0.3.29] - 2026-12-04

### Added

- `run_wrapper` in config wraps every command tm runs for a check, a gate, a gate rerun, an
  `after_land` hook and `tm task heartbeat … --`. A command carries no wrapper of its own.
- Test-time limits: `verify_jobs` (rows at once, default 2) and `verify_budget` (seconds for one
  node's rows, default 300). A gate gains `budget` (default 180 s), `test_budget` (default 5 s for
  one test) and `rerun`, a template holding `{failing}` that reruns only the failed tests.
- A green gate run over its `budget` opens a decision listing the 20 slowest tests. A check's
  ledger event says how many checks were cached and how long the run took.
- `repos.<repo>.sparse` makes a repository's step worktrees sparse checkouts of the listed cone
  directories. A `{key}` placeholder in an entry is filled from the node's frontmatter.
- `tm doctor` lists worktree folders that git no longer registers, with each one's size and a
  total, and deletes nothing.

### Changed

- `state.db` and `archive.db` move to schema 12. `tm db migrate` takes every `timeout` and
  `systemd-run` out of stored checks and gate commands, moves the wrapper they carried into
  `run_wrapper`, and clamps each stored limit to 600 s.
- `verify_timeout` defaults to 60 s and a gate's `timeout` to 600 s, and neither may exceed 600 s.
- A check is refused, naming the rule it breaks and the token, when it names a test path outside
  its task's `declared_files` or a directory or glob of tests, runs tests in parallel (`-n`,
  `--numprocesses`, `--dist`, `--test-concurrency` above 1), carries `timeout` or `systemd-run`, or
  substitutes anything but `$(mktemp -d)`.
- A gate that declares neither `junit` nor `failing_pattern` counts as no gate: its repository's
  nodes are held until one is set. `tm config set` refuses a gate command or rerun holding
  `systemd-run`.
- A worktree tm drops or replaces leaves no folder behind, and a cut killed mid-checkout is cut
  again by the next claim.

### Fixed

- The web copy buttons copy on a page served over plain http, and say Copied only when they did.
- `tm doctor` reports on a `state.db` with an older or foreign schema instead of ending in a
  traceback.
- `tm task reopen --new-branch` no longer collides with a folder set aside under the same `@<n>`
  name.

## [0.3.28] - 2026-12-03

### Added

- The web tab icon is the layers mark, with a dot while anything waits on you.

### Changed

- One dispatch width per estate: `dispatch.slots` (default 10) and `dispatch.max_strong` (default
  5) in config, read by `tm wave discover`, tm-wave and `tm web`'s timeline, and counted across
  every session of the estate. `dispatch.tick_budget` is replaced by `dispatch.slots`: a tick fills
  the estate's free slots; run `tm config set dispatch.slots <n>`. `dispatch.wave_size` must not
  exceed `dispatch.slots`.
- `tm wave discover --slots` and `--max-strong`, and tm-wave's `slots` and `maxStrong` args, are
  refused, each naming the `tm config set` line that replaces it. The top bar shows `slots N`.
- A downgrade below 0.3.28 first removes `dispatch.slots` and `dispatch.max_strong` from
  `.taskmanager/config.yaml`: an older tm stops on an unknown key.
- A session whose tm-wave `scriptPath` points at an older plugin cache fails "discovery failed
  three times" with no reason logged. Point `scriptPath` at the current plugin, or run the workflow
  by name.
- `tm db migrate` runs with leases live and keeps them, so a step in flight reruns its refused
  command after the migration. It refuses while a land or sync job runs, with nothing written.
- A `tm web` started before a migration stops itself, and `tm db migrate` names the web server it
  finds running.
- A landed spec's or plan's fix, and `tm task reopen` of a completed one, continue its own
  `tm/<id>` with its target merged in, instead of setting it aside as `tm/<id>@<n>`, and it lands
  as one more squashed commit, so a push of `tm/<id>` stays a fast-forward; `--new-branch` still
  sets it aside. The web body no longer sends `backup`; `tm task get --json` and the `:merge` note
  still name it.

### Fixed

- `tm db migrate` refused while a lease was live, and the lease holder's commands refused the old
  schema, so an estate with a step in flight could not migrate.
- A refused `tm task reopen` no longer leaves a `retired:` line in `:merge` naming a branch it
  moved back.

## [0.3.27] - 2026-12-02

### Added

- A node's first failure is investigated before its owner is asked: an `investigate` step on the
  strong tier reads why it failed, changes what made it fail and sends the node back to its fix or
  implement. `max_investigations` (default 1) caps them per node; the next failure opens the owner's
  decision as before. `tm task get --json`, export, restore and `tm web` show the count.
- `tm task complete` refuses a step whose commits touch a path `declared_files` does not list,
  counting the paths its verifications target as declared.
- `repos.<repo>.codegraph: false` turns codegraph off for a repository, and a claim survives a slow
  codegraph.
- `tm import` prints a spec's depth and width, and the plan guide cuts plans as branches so their
  work runs in parallel.
- `tm web` shows what blocks each node, its waves wait for those blockers, a plan's or spec's own
  review, fix and landing show on the board like a task's, and every decision write shows that it
  is under way until the live update arrives.

### Changed

- Every question to the owner, from any guide or skill, is a `tm decision add`; reports list the
  open decisions instead of asking in prose.
- A monitor batch leads with the session's own decisions and tells its reader to read all of it.
- The landing gate and CI run the suite across workers with pytest-xdist.

### Fixed

- A scoped `tm monitor` prints every decision tied to no node, whatever its `--spec` scope, so an
  estate-level question is never hidden.
- Landings into one checked-out target push one at a time.
- A landing after a squash merges only what the squash did not carry.
- The sweep expires a running job whose process is gone, and claims survive a slow checkout.
- An import merges frontmatter key by key, so `land_on` and the other keys its document omits
  survive.
- Reviewers run the full defect recipe on any harness, and an owner's reopen of a rejected node
  resumes at its fix.

## [0.3.26] - 2026-12-01

### Added

- `tm web` has six views: Now, Decisions, Specs, Map, Stats and Timeline, with an item panel
  beside them (Overview, Events and Raw tabs). `GET /api/estate` returns the estate document and
  `GET /api/events` the merged event ledger. A static export embeds both.
- `/ws` speaks protocol v2: a `subscribe` frame with `watch` and event `windows`, answered by a
  `snapshot` or an `update` whose items are `node`, `run`, `decision`, `drop`, `meta`, `window`,
  `event`, `body` and `section`. See `docs/web-protocol.md`.

### Removed

- The Document, Graph and Waves views, `GET /api/nodes` (the list), `GET /api/statuses`,
  `GET /api/meta` and `GET /api/waves`. `GET /api/nodes/{id}` stays.

### Fixed

- `tm spec unarchive` restarts the archive window, so the automatic archive no longer takes the
  spec straight back.
- `tm task get` and `tm spec get` print the archived hint, not a traceback, for
  a node archived while they ran.
- A review claim on a branch whose tree is empty no longer fails with `tarfile.ReadError`.
- The `tm task move` refusal for a task landing on the spec's branch without review names both
  ways out: `tm task update <task> --review` or `tm task update <spec> --no-review`.
- `tm decision add --raised-by` takes a session name as well as a node id, so a session's monitor
  prints the decisions it raised that are tied to no node.
- A landing that succeeds closes its node's open landing findings with the landed commit; a
  finding left open after a failed landing had no step left in which to close it.

## [0.3.25] - 2026-11-27

### Added

- `tm task reopen` takes a `COMPLETED` spec or plan back to `READY` to hold new work: its landed
  children stay `COMPLETED`, its branch is set aside as `tm/<id>@<n>`, and it lands again once the
  new children have. The web's Actions menu offers it. A command on an archived node names
  `tm spec unarchive`.
- `tm plan move <plan> --spec <spec>` moves a plan with its tasks, ledgered as `plan_move`, and
  refuses a spec that lands on another branch.

### Changed

- `tm monitor` prints one batch and exits, with a `re-arm:` line above the `next:` command that
  continues from it; `--keepalive` streams every batch instead. `--once` is still accepted, so a
  `next:` line printed by 0.3.24 keeps working. The dispatch guide no longer streams under the
  Monitor tool.

### Fixed

- An import naming a stored plan or task under a parent other than its own is refused, naming
  `tm plan move` or `tm task move`. It used to add the second parent and keep the first.

## [0.3.24] - 2026-11-21

### Added

- Routing by tier: `acceptable_models`, `review_models` and `models.*` hold `light`, `standard` or
  `strong` (or a pinned model id), and a harness profile resolves each to a model. `--harness` on
  `tm task start` and `tm wave discover`, the `harness` and `harnesses.<name>.models.<tier>`
  config keys, and `tm harness list` / `tm harness models <name>` select and show profiles. A tier
  a profile leaves unmapped prints `null` (`-` under `--lines`) with a `model_note`; the claim
  also prints `route`.
- `tm db migrate` moves state to schema 10, rewriting stored Claude ids in nodes, `archive.db` and
  `config.yaml` into tiers.

### Fixed

- A fix claim keeps a node's branch in every repository where it still holds commits its target
  lacks, so a spec whose re-landing failed in one repository no longer loses the fix commits
  waiting in the next. The claim reads each repository's git, not the node's `on_target`.
- A landing job that already parked is never parked again when a later write fails: the monitor
  prints one `job parked` line, with the reason the job stopped for, and the lease stays parked.
- A session's first `tm monitor --once` prints the `next:` command too, so the dispatcher always
  has one to start.
- The monitor's landing tests give their repository a git identity, so they pass on a runner with
  no global git config.

### Changed

- README: an "Upgrading to 0.3.23" section, and the `tm-wave` feature line names `tm monitor`.
- The guides, dispatcher skill, `task` command and README teach tiers and harness profiles, and
  README gains "Upgrading to 0.3.24".
- `state.db` moves to schema 10: run `tm db migrate` once per estate. It rewrites each stored
  Claude id into its tier (`claude-haiku-*` to `light`, `claude-sonnet-*` to `standard`,
  `claude-opus-*` and `claude-fable-*` to `strong`) in `acceptable_models` and `review_models`, in
  `state.db` and `archive.db`, and in `config.yaml`'s `models.default`, `models.merge` and
  `models.strong`, naming the config keys it rewrote. Any other model id stays as it is.
- `tm export` writes format 6. `tm restore` of an export in formats 1 to 5 rewrites the same Claude
  ids into tiers in its nodes, its `archive.db` and its config; a Claude id in a format-6 export is
  a pinned model and stays as it is.

### Removed

- The `DEFAULT_MODEL` and `STRONG_MODELS` defaults of Claude ids: `models.default` and
  `models.merge` default to `standard`, `models.strong` to `[strong]`.

## [0.3.23] - 2026-11-19

### Added

- `tm monitor` prints the ledger events a dispatching session acts on, one per line, ending each
  batch with `cursor <id>`. `--once` exits at the first batch and prints the `next:` command that
  resumes it; a session keeps its cursor in `.taskmanager/monitor/<session>.json`. Under the Monitor
  tool it streams. The dispatcher skill and `tm guide dispatch` run on it in place of `/loop`.
- Three ledger rows feed it: `job parked`, `condition met` / `condition unmet` (written when a
  condition's result flips) and `config set` / `config unset` (the key, never the value).
- `tm wave discover --reserve <run>` holds each chosen node for the session for 600 s or until its
  claim, so concurrent discoveries never choose the same node; `tm wave unreserve --session <id>
  <node-id>…` frees ids. `tm-wave` passes `--reserve`.
- `tm web --bg` (alias `--background`) starts the web in the background and `tm web stop` stops it.

### Changed

- An estate runs `tm db migrate` once: reservations are a new table in `state.db`.

### Removed

- The `dispatch.tick_min` and `dispatch.tick_max` config keys; `tm monitor` wakes the dispatcher.

## [0.3.22] - 2026-11-16

### Fixed

- A landing on a local plan or spec branch moves a checkout of that branch along with its files,
  and a checkout with uncommitted changes refuses the move. Before, the checkout stayed behind
  with the landing staged as its reverse, and a commit from it undid the landing.
- A landing rebuilt after an error squashes its own merge. Before, it squashed the merge of the
  attempt before it, so commits added since never reached the target and the rest showed as
  staged changes in the landing worktree.
- The repository's own `pre-push` hook does not run when a landing moves a local branch.
- Completing a node removes its worktree when the only thing in it is the codegraph index its
  claim seeded.

## [0.3.21] - 2026-11-06

### Changed

- Landings stay local. A repository pushes its landings to its remote only with
  `repos.<repo>.push: true`. Otherwise every landing moves local branches, and a checked-out
  target is updated in place. A missing local top is cut from the remote's copy of that branch,
  or from the remote's default branch. Existing projects that should keep pushing run
  `tm config set repos.<repo>.push true` once per repository.
- A plan or spec lands as one squashed commit on its target. Its `tm/<id>` branch keeps the
  granular history. A container with a child landed on it shows the branch holding its first
  landing's history (`tm/<id>`, or `tm/<id>@<n>` once a fix retired it) as `backup` in
  `tm task get --json`, in the web detail and in the `:merge` note, which also carries a
  `squash: <repo> <sha>` line per landing.
  - The commit subject is the spec's frontmatter `commit` (a string, or a map from repository
    to string), else `<spec-id>: <title>`. A plan's subject is `<plan-id>: <title>`.
  - A spec's fix landing folds into that one commit, keeping the previous head at
    `backup/<spec-id>[-r<n>]`, when push is off and nothing of the range is on the remote.
    Otherwise it lands as a second commit and the `:merge` note says why the fold was skipped.
  - Every child defaults to `merge: parent`.
  - Nodes stored before this release keep their stored flags and land as before.
- One review per spec by default.
  - A spec defaults to `review: true, fix: true`. A plan defaults to off and opts in with
    `review: true`.
  - A child's defaults read its nearest reviewed ancestor, so a task under one is reviewed only
    when it is sensitive.
  - A landed spec's review runs one reviewer per repository, then one seam reviewer across them
    that closes the step.
- A reviewer reads code only: the repositories the claim names, detached at the state under
  review, never the spec, design, plan, brief or notes.
  - Each reviewer runs the `code-review` skill at `high` effort.
  - A review claimed from `LANDED` prints `squashes`, each repository's latest `squash:` line of
    the `:merge` note, so a landing retried past its move and a restored node keep it.
  - A re-review reads the branch's whole diff and judges only the open findings and their
    answers.
  - A container landed without a squash is read through every landing merge under it.
  - A reviewer may run `tm guide review`. When a repository's reviewer dies, no seam reviewer
    runs and the step is claimed again; the seam reviewer's worktrees carry a `-seam` suffix.
  - `tm import` reads a task's review and fix defaults from its nearest reviewed ancestor, as
    `tm task add` does.
- The design skill records prior issues, premises checked, an architecture breakdown,
  assumptions, seams and contracts (against a fixed risk checklist) and a test plan. A fresh
  reviewer checks it before the approval gate. The plan skill writes the spec's `commit`
  subject and a `<SPEC>-TESTS` plan.
- No guide or brief states an exact test count. A counting row reads "at least N ran, none
  failed or skipped".

### Added

- `tm spec archive` and `tm spec unarchive` move a finished spec, with its history, between the
  hot `state.db` and `.taskmanager/archive.db`. A spec that has been finished for
  `archive.automatically_after_hours` (default 72, 0 = never) is archived by `tm next`,
  `tm run sweep` and the web; a spec that cannot be moved prints one warning and the rest carry
  on. An id held in `archive.db` stays taken: `tm spec add` skips it and refuses it as a slug.
  - `tm spec list` and `tm render` take `--archived`.
  - The web archive, search and waves read the archive store.
  - Export and restore carry `archive.db`.

### Removed

- The refusals in `tm task complete` for a guard with no check record and for a deletion whose
  latest check is green, and the red-check instructions in every guide, skill and brief.
  `tm check add` stays as an optional record.
- `review.blind`. `tm config set` refuses it and a stored value is ignored.
- `web.archive_after_days`. A config that stores it is refused until `tm config unset
  web.archive_after_days` or `tm config set archive.automatically_after_hours <hours>` removes it.

## [0.3.20] - 2026-10-20

### Changed

- `tm task complete` on an implement or fix step refuses while a guard its diff adds or changes
  outside test files (a condition and each `&&`/`||` operand, an early return, a `catch`, a field
  assignment, a list element, in Java, Kotlin, TypeScript, JavaScript and Python) has no
  `tm check add` record naming its `<file>:<line>`, and lists each such site. A line read as a
  guard that is none is recorded with `tm check add --deleted <file>:<line> --waive <why>`.
- `state.db` moves to schema 8, whose checks accept the `waived` result. Run `tm db migrate`
  once in each existing project.
- `tm db migrate` refuses while any lease is live, naming each node and agent holding one.
- `tm finding add` refuses a finding the node already holds at the same `--at` with the same
  `--breaks`, naming its number, and sends one already answered to `tm finding reopen`.
- `tm verify run` with no `--ref` reads a node at its own branch until that branch lands, then
  where its chain lands, and exports that ref as `TM_VERIFY_REF`. A row that fails where neither
  resolves names both refs.
- The review guide runs the parent plan's verification rows that name a file in the task's diff,
  runs a test class that waits on a broker, a socket or a container three times, and files as
  blocking only a gap against the brief, the stack's skill or the profile CLAUDE.md. The
  dispatcher skill checks a step's red-check records and settles rulings and brief
  contradictions before a review is claimed.

## [0.3.19] - 2026-10-19

### Fixed

- Review rounds were invisible in the web once findings left the `:review` section: a finding
  keeps only its latest state, and a reopen clears the fix's answer. A node's detail now has a
  Steps group, read from the audit ledger. It lists each claimed step: who ran it, when, how it
  ended, the review round it counts as, and what it recorded (findings raised or reopened, the
  fix's answers, checks, notes and verification runs).

## [0.3.18] - 2026-10-19

### Fixed

- A lease that lapsed while its agent's build queued for a slot was swept, and the finished step
  could not close. `tm task heartbeat <node> -- <command>` runs the command, renews the lease
  every minute until it exits and exits with its code; it stops the command when the claim it
  started under no longer holds the lease. The implement, review and fix guides and every
  tm-wave brief run a long build, gate or test that way.

## [0.3.17] - 2026-10-19

### Fixed

- A tm-wave agent that returned while a command it started in the background still ran left its
  step open, and the step was released as a failure with the run's result lost. A step left open
  now gets one more agent on the same claim, told what the first one said, to rerun what it was
  waiting on and close the step; the step is released only if that agent leaves it open too.
- The implement, review and fix guides, and every tm-wave brief, tell the agent never to end its
  turn while its background runs still go: wait in the foreground, or with Monitor past 10
  minutes, and release with `--needs` past 30.

## [0.3.16] - 2026-10-19

### Added

- `tm init` asks for the project's `name`, the folder's name unless changed, or takes `--name`;
  `tm web` and its export show it in the header and the browser tab, so open estates differ.

### Changed

- An implement or fix records its red-check runs with `tm check add <node> --deleted
  <file>:<symbol> --red <test>`, or `--green` when every test still passed, and `tm task complete`
  refuses while a deletion's latest check is green. What the code and checks do not carry is a
  one-line `tm note add <node> "…"`. Both replace writing the `report` section, which stays
  readable where it was written.
- A review's brief shows the checks; with `review.blind` on it leaves out the notes, as it did the
  report. `tm check list`, `tm note list`, `tm task get`, the web detail view, `tm export` and
  `tm restore` carry both.

### Fixed

- `tm init --ignore-estate` or `--track-estate` leaves a `.gitignore` that already says so as it
  is.
- A verification `test_command` runs for at most `verify_timeout` seconds, 600 unless set, and
  one that runs out stops its landing at `needs_agent` as `verify timeout` instead of failing the
  node's landing as its own defect.
- tm-wave names each agent its own scratch folder, `<node>-<step>-<token>/`, so agents running at
  once no longer overwrite each other's scripts.

### Upgrading

- The state schema is 7: run `tm db migrate` once per estate.

## [0.3.15] - 2026-10-19

### Changed

- A review records each finding as a record with `tm finding add`, numbered and marked
  `--blocking` or `--minor`, instead of writing the `review` section. `tm task review` takes
  `--approve`, `--reject` or `--clean` and writes the verdict line from the findings left open; it
  refuses a verdict with no finding recorded or reopened since the claim (unless `--clean`),
  `--approve` while a blocking finding is open, and `--reject` while none is. `--verdict` is gone.
- A fix answers each open finding with `tm finding close <n> --commit <sha>`, naming a commit its
  branch adds, or `tm finding dispute <n> --evidence`, and `tm task complete` refuses while one is
  open. A re-review opens one that still holds with `tm finding reopen`. A failed landing is
  recorded as a blocking finding.
- A review that approves with minor findings open lands the node first, then gives it one fix for
  them, which lands without a review. With `fix` off they stay open, and the parent's brief lists
  each completed child that left findings open.
- `tm finding list` shows a node's findings; the web detail view, `tm export` and `tm restore`
  carry them.

### Upgrading

- The state schema is 6: run `tm db migrate` once per estate.

## [0.3.14] - 2026-10-19

### Fixed

- An implement is not claimed while another started node that declares one of its files has code
  that has not reached a branch it builds on. A lease locks files only while its step runs, so a
  waiter claimed during the holder's review or landing was cut without the holder's change. Such
  a waiter reads as `BLOCKED_BY_TASK`, naming the holder, until that code lands.

## [0.3.13] - 2026-10-16

### Fixed

- tm-wave accepts a checked transcript whose runner added blank lines before `__CHECK` or
  `__EXIT`, instead of releasing a valid claim as unreadable and counting a step failure.

## [0.3.12] - 2026-10-16

### Changed

- The implement and fix guides have the agent delete each guard, bound, filter and escape in its diff
  one at a time before closing and confirm a test turns red, with null, empty and whitespace as
  separate inputs and a filter a mock stands in for tested through the real component.

## [0.3.11] - 2026-10-16

### Changed

- An implement or fix claim on a repository with no codegraph index runs `codegraph init -y` on it
  first (once, even when claims race), and a failure or timeout prints `unavailable (...)` without
  blocking the claim.
- A review claim prints `codegraph: ready <path>` for an index of the commit under review, from
  the cache `codegraph_query` verifications use, and `tm-wave` forwards it in the review brief.
- `tm guide implement|fix|review|plan` carries its codegraph block whenever the `codegraph` CLI is
  on PATH, indexed or not. The blocks and `tm guide codegraph` teach the CLI only: `explore`
  first, `callers` and `impact` before a change, `affected` for the tests to run first, and when
  to `sync`.
- `tm doctor` recommends `codegraph init -y <repo>` for a missing index, as do the init and design
  skills, and the dispatcher and taskmanager skills point agents to `tm guide codegraph`.
- The README says tm uses codegraph as a CLI only and never wires its MCP server.

## [0.3.10] - 2026-10-15

### Upgrading

- An embedding key is sent only from a variable whose name starts with `TASKMANAGER_`, over https
  or to localhost, and only to api.openai.com, localhost or the URL `TASKMANAGER_OPENAI_BASE_URL`
  names. A config whose `embeddings.api_key_env` or `embeddings.base_url` breaks this still loads,
  but a `tm index` or `tm search` that would send the key refuses with the reason: rename the
  variable, or set `TASKMANAGER_OPENAI_BASE_URL` in your own environment.
- `tm spec|plan|task|decision add` and `tm import` refuse a new slug or id that is not one plain
  path component (`[A-Za-z0-9][A-Za-z0-9._-]*`, no `..`). A stored id is still read and updated.

### Changed

- `tm decision withdraw` refuses a decision that is not open (409).
- `tm task add` and `tm plan add` refuse a parent of the wrong kind.
- `tm supersede --transfer-blocks` refuses a value that is not `all`, `none` or nodes waiting on
  the superseded one.
- Files added with `tm task update --set declared_files=...` on a claimed node are locked, or the
  update is refused when another live node holds them.
- `tm config unset repos.<repo>.gates.<gate>.command` removes a gate that has no other field.
- A `test_command` verification is killed with its child processes after 600 seconds and fails.
- `tm verify run` with no `--ref` reads the repository's default branch while the spec's
  `land_on` branch does not exist yet, for path checks, codegraph queries and test commands.
- `install.sh` repoints or removes only a `~/.gemini/extensions/taskmanager` link it made; an older
  install's link to a `--from` checkout is left for you to remove.

### Fixed

- Concurrent adds pick their id inside the write transaction, so one can no longer overwrite the
  other, and an auto-numbered task skips the id of a task moved out of its plan.
- Answering, reopening or withdrawing a decision, attaching and detaching files, `tm task update`,
  `supersede` and `move` read the node under the write lock, so concurrent changes are no longer
  lost.
- Adding a condition and sweeping expired leases hold the write lock from their read to their
  write, and a repository write that raises rolls back its open transaction, so a web worker
  thread no longer holds the SQLite write lock.
- `tm task complete` and `tm task review` re-check the lease under the write lock, so a lease that
  lapsed and was claimed again is never overwritten or deleted.
- `config.yaml` is replaced atomically, and `tm config set`/`unset` and the config `tm restore`
  writes serialize, so a concurrent reader never sees defaults and no writer loses another's
  change.
- `tm detach` never deletes a file outside the assets directory, and `tm attach` names a file with
  no usable extension `<hash>.bin`.
- Abandoning or deferring a decision's blocked nodes no longer opens a stranded-dependents
  decision on a node that same answer rules.
- A refused `tm task release --blocked` no longer expires or stops the node's landing job.
- A refused `tm task reopen --new-branch`, or one whose later repository fails, puts back the
  branches and worktrees it retired.
- A claim or a reset to landed is refused when `git fetch` fails and only a stale tracking ref
  remains; a `land_on` branch the remote deleted reads as the default branch again, and its stale
  tracking ref is dropped. A refused container claim across several repositories leaves no
  worktree.
- A note appended to a section keeps the section's custom header.
- Wave selection holds a node whose files overlap a container fix, using the claim's own lock set.
- A landing that conflicts while merging a moved target records the moved sha as its baseline, and
  a baseline gate run that timed out or failed outside the tests is no longer cached.
- A landing merge that fails without a conflict stops for an agent with git's error.
- A resume that loses the job swap no longer deletes the winner's worktree; a landing stopped from
  outside removes its worktrees and kills its gate's process group; a landing recovers from a
  worktree deleted by hand; one failed heartbeat no longer stops the later ones; gate reports are
  found under a worktree path holding `[`, `*` or `?`.
- `tm init` refuses a stored repo whose clone is gone, and migration globs match non-ASCII paths.
- `tm export` names plan and spec files by percent-encoded id, writes nothing until every document
  is built, and removes an earlier export's json files from its directory; `tm restore` is all or
  nothing and copies assets only after the import commits.
- `tm section set <id>:<key>` with no content refuses instead of writing an empty section, and
  `tm section get` prints an id holding `[...]` verbatim.
- `tm verify run --json` and `--yaml` keep stdout clean for a task with no verifications.
- A markdown `tm import` refuses a file with text below its frontmatter rather than dropping it.
- tm-wave briefs a single-repository container claim with that repository's worktree, reads the
  landings of nested plans when reviewing a container, never re-sends a claim a runner already ran,
  releases a step whose brief or agent throws, and names a review's scratch worktree after the
  claim.
- The web records the `X-TM-Actor` actor for reopen, reset, defer, abandon and lease release and
  sweep, keeps live updates going after a failed refresh, stops rebuilding on every tick once a
  condition or lease has expired, and delivers a broadcast and a concurrent subscribe reply in
  order.
- A served file's `Content-Disposition` carries non-ASCII and quoted filenames, and an attachment
  filename holding a NUL byte or over 255 bytes is refused with a 400.
- The static export escapes every `<` in its embedded data, and draws the Decisions badge on load.
- A cancelled or failed confirm dialog no longer runs its action against the next node opened with
  the same title, and a reopened edit dialog shows the node as it is now.
- The edit dialog sends only the frontmatter fields you changed, and Flags on a plan or spec read
  the full node first, so a save no longer clears `land_order` or `land_on`.
- Creating a node selects it through its location and never navigates later on its own.
- API validation failures show their messages instead of `[object Object]`, and a bar for a node
  with only set-aside tasks draws.
- A refused decision answer, withdrawal or effect confirm no longer leaves the decision marked as
  your own write, and a late "Load more" no longer overwrites another tab's list.
- A live status push no longer discards the wave size you are typing, and Enter and Space on a
  filter row's Include and Exclude buttons reach the button.
- An expanded row the server drops and sends back is watched again, and collapsing a node in the
  tree no longer freezes the drawer showing it.
- The init skill reads each repository's remote from `repos.<repo>.remote` and single-quotes
  tracker text in the commands it runs; `uninstall` removes tm however long `uv tool list`'s output
  is; the README, plan skill, merge guide and plan guide match the code.

## [0.3.9] - 2026-10-15

### Upgrading

- `repos.<repo>.remote` accepts only letters, digits, `.`, `_`, `/` and `-`, the characters
  tm-wave quotes into a git command. A config naming any other remote refuses to load: rename the
  remote with `git remote rename` and set the key to the new name.

### Added

- A claim prints `remotes`, naming each repository's `repos.<repo>.remote`, null for one with no
  remote.

### Changed

- `tm decision add --slug` and the web's New decision refuse a slug holding `/`.

### Fixed

- A tm-wave review or fix brief reads the spec's target on each repository's own remote, and the
  local branch where `repos.<repo>.remote` is null, instead of `origin/<target>`. The plan skill
  proves a task with `tm verify run <task-id>`, which reads the target the same way.
  ([#1](https://github.com/TaigoPedrosa/TaskManager/issues/1))
- A red-target decision's id replaces the `/` of its repository's path, and the web pane opens,
  answers, reopens, withdraws and links a decision whose stored id holds one. An open red-target
  decision stored that way keeps its parked landings rather than opening a second one.
  ([#1](https://github.com/TaigoPedrosa/TaskManager/issues/1))
- A claim of a child landing on its parent's existing branch never reads the remote from git, so
  a remote the clone lacks no longer refuses it after its worktree is cut.
- `install.sh` creates `~/.gemini/extensions` when it is missing and links into it, and
  `uninstall` removes that folder only when install created it.
- `install.sh` updates a marketplace already added from this repository at the default branch in
  place, and warns before a change of source resets the plugin's data.

## [0.3.8] - 2026-10-09

### Upgrading

- 0.3.8 adds state migrations 4 and 5: `state.db` moves from schema 3 to schema 5, and every
  command that opens an older estate refuses, naming `tm db migrate`. After installing 0.3.8, run
  `tm db migrate` once in each existing project; it backs `state.db` up first.
- Migration 4 rewrites a node's `merge: main` to `merge: spec`. Migration 5 adds
  `nodes.on_target` and puts on its target every plan or spec past its landing.
- `tm export` writes format 5, which an older tm does not restore. `tm restore` still reads the
  older formats, and a format 1 or 2 export's `merge: main` as `spec`.
- A verification of type `symbol_signature` or `ast_export` now fails: rewrite it as a
  `test_command`.

### Added

- `install.sh` installs, reports on and uninstalls `tm` and the Claude Code plugin at one version,
  from a git ref or a checkout; `install.sh status` exits non-zero when they differ. The README,
  the skills, `tm doctor` and the guides send every user to it and name no version tag.
- `tm init` walks repositories, default branches, the worktree directory, gates and estate
  tracking at a terminal, re-runnably, with `--yes` and flags for scripts, and ends with
  `tm doctor`.
- `tm doctor` reports what `tm` needs and recommends codegraph.
- `/taskmanager:init` turns a tracker item, a file or the user's words into a spec ready for
  design; `/taskmanager:design` settles its open questions as decisions and ends on an approval
  decision; `/taskmanager:plan` imports an approved design as plans and tasks whose verifications
  fail before the work.
- `tm guide intake` turns an outside request, or a defect against landed work, into specs, tasks
  and decisions.
- A spec's `land_on` names the branch its chain lands on, else `repos.<repo>.default_branch`.
  The CLI and the web set it, every Lands line names the branch, and a top landing merges, gates,
  pushes and verifies on that branch, creating it on the remote when absent.
- `repos.<repo>.remote` names the remote every fetch, push and tracking ref reads; `null` lands
  on the local branch.
- A claim names the model id it runs on, from the node's own lists or `models.default` and
  `models.merge`; `--max-strong` counts `models.strong`, and `tm-wave` runs the claimed id as
  given.
- A gate's `failing_pattern` names its failing tests, so attribution works with any runner, and
  a gate that exits 0 with no test report, zero tests or no `tests_ran` count stops the landing as
  no tests.
- `repos.<repo>.after_land` runs once a container's landing pushes to its spec's target, and
  `:merge` records it.
- `repos.<repo>.unlocked_files`, `repos.<repo>.migrations` and `sensitive_areas` come from config,
  with defaults across ecosystems.
- A claim seeds its worktree's codegraph index, prints its codegraph lines under a `codegraph`
  key, and names the declared symbols that reach another lease's files; implement and fix briefs
  carry them, and the implement, fix, review and plan guides say how to use codegraph when it is
  on PATH and the repository is indexed.
- A `codegraph_query` verification runs a real query over the ref's tree and fails when it cannot
  run. `tm verify add` takes `--query-json`, and the cache keeps `codegraph.cache_commits`
  commits.
- Web: specs completed longer ago than `web.archive_after_days` leave every count and the Waves
  view; the toolbar's Archive toggle shows only them, kept in the URL as `?archive=1`.
- A review brief leaves out the implementer's report unless `review.blind` is false.
- Every listing command and `get` take `--json` and `--yaml`, and `tm job list` and
  `tm --version` exist.
- A superseded node names its replacement in `tm task get`, `tm render` and the web, and counts as
  completed once that is.
- `tm task add` takes `--repo`.
- CI on GitHub Actions runs the lint, format, type and test gates on every push and on pull
  requests to `main`, and an install job runs `install.sh` install, status, re-install and
  uninstall in a scratch `HOME`.
- `CONTRIBUTING.md`, `SECURITY.md`, this changelog, issue templates and a pull request template.
- The Gemini CLI extension loads `GEMINI.md`, which tells an agent how to get `tm` and which
  `tm guide` topic to read.
- The README opens with Requirements, Install and Quickstart sections, a CI badge and a screenshot
  of `tm web`.
- The plugin's skills give the command that installs `tm`, and tell an agent to stop when `tm` is
  not on PATH.
- `tm config set`, `get` and `unset` take dotted keys under `repos`:
  `repos.<repo>.gates.<main|parent>[.command|.junit|.tests_ran|.failing_pattern|.timeout]`,
  `repos.<repo>.gates`, `repos.<repo>.default_branch`, `.after_land`, `.unlocked_files`,
  `.migrations`, `.remote` and `repos.<repo>`. Each merges into the stored mapping; the
  repository at the tm root is `.`, as in `repos...gates.main.command`.
- A lease records the worktree its claim cut, so `tm run list` shows it.

### Changed

- TaskManager is released under the MIT license, declared in the wheel metadata and in every
  plugin manifest, which also link the repository and name the license holder.
- `/taskmanager:tm` only runs a `tm` command: invoking it no longer opts the session into the
  Workflow tool, a self-paced loop or any other tool.
- The plugin lives under `plugin/`, so installing it copies its skills, commands, agent and
  workflow rather than the whole repository.
- The dispatch guide and the dispatcher skill run the workflow as `taskmanager:tm-wave`, or by
  `scriptPath` at the plugin's `workflows/tm-wave.js`.
- `tm-wave` runs its commands on the plugin's `taskmanager:tm-op` agent, then on `tm-op`, before
  the generic agent. Its `models` argument aliases the id a claim names, and the family names
  `haiku`, `sonnet`, `opus` and `fable` still resolve to `claude-haiku-4-5-20251001`,
  `claude-sonnet-5-5`, `claude-opus-5-5` and `claude-fable-5-1`.
- The shipped guides, the worked example, CLI help and the `tm-wave` briefs name no stack and
  carry no house style: a dispatcher reports and stops when nothing is claimable or in flight, a
  question that holds work is a decision, and comment, test-name and review-format rules belong in
  a project's own guide addendum (`tm section set guide:<topic>`).
- `merge` is `parent` or `spec`; every path refuses `main`.
- Every chain ends at its target branch and meets within it. A dependency or migration link across
  targets is refused where it is written, while both ends still land, and `tm config` refuses
  moving a repository's default branch while that would split a chain.
- A claim names each repository's base, the default branch until the remote has the target, and
  a run with no `--ref` reads the branch the task lands on.
- `tm import`, `tm task update --repo` and the web refuse a `target_repo` that is not a git
  working tree under the tm root, and name the repositories that are, `.` for the root itself.
  A node already stored with one, as `tm restore` brings back, is left as it is.
- `tm wave discover`, the web's waves and a claim hold a node whose repository has no main gate,
  naming the `tm config set repos.<repo>.gates.main.command` that clears it, instead of running
  its implement and review only to stop at its landing.
- Discovery and claims hold a node under a deferred, abandoned or superseded ancestor.
- Sections other than `:report`, `:review` and `:merge` are rewritten whole, and a finding seen on
  two nodes becomes a guide rule.
- Reviews prove behaviour by breaking it and name their searches, and a fix watches its test go red
  first. `tm guide plan` states the bug-fix reproduction rule with its revert half.
- CLI errors go to stderr naming their fix, and every command has help. A heartbeat checks its
  lease's agent and token.

### Removed

- The design notes and implementation plans under `docs/superpowers/`.
- The `/docs` and `/redoc` API pages on `tm web`.
- `tm install` and the empty `tm plugin` group: `install.sh` replaces them.
- The unused copy of the skills under `src/taskmanager/skills`.
- The `symbol_signature` and `ast_export` verification types: every write refuses them, naming the
  `test_command` grep idiom.

### Fixed

- A plan or spec reviewed after its landing keeps its dependents claimable, and its migration
  writers out of the chain, from its landing until a write moves it back before landing. A child
  moved or imported under a container takes every ancestor off its target. `tm export` and
  `tm restore` carry that fact.
- `tm export` and `tm restore` round-trip an estate exactly: in-step nodes at their
  `claimed_from`, supersedes edges, ordinals, a completed spec's completion time, and the config
  without machine-local values.
- A landing job's `SUCCEEDED` commits with its node's landed status or merge note, so no reader
  sees one without the other.
- A landing stopped for no tests resumes at the gate, and a handed-over landing resumes once its
  merge is committed, whatever untracked files its worktree holds.
- Every excluded node reserves its declared files, whatever spec the discover is scoped to, so a
  parallel run cannot claim over them.
- `tm import` refuses bad input without a traceback, and refuses plans it cannot place under a
  spec.
- `tm task add` and `update` refuse a `--set` key that names a node field, naming only options the
  running command accepts.
- The config store saves only the values someone set, so `tm init` sets an unset default branch.
- A gate's cached baseline reruns when its `failing_pattern` changes.
- `tm web --host` takes an IPv6 address: it found no free port for one, and printed its URL
  without brackets.
- A gate command may hold braces of its own (`${HOME}`, `awk '{print $1}'`, `find -exec {} +`):
  only `{worktree}`, `{node}`, `{repo}` and `{target}` are replaced.
- A landing job stopped by any error waits for an agent with the error named, instead of staying
  `running` with no process behind it.
- `tm config set repos` refuses a value that would drop a repository's stored settings, and names
  the repository.
- A claim in a repository with no `origin/<default branch>` is refused, naming it, instead of
  failing at landing. A landing with no main gate names the command that sets one.
- An implement or fix worktree is removed once its node is `COMPLETED` by any write, unless it
  holds uncommitted work. The `tm/<id>` branch stays.
- A task whose `target_repo` is `.` gets the worktree `<worktree_dir>/<id>`, not `.-<id>`.
- Web: a refused dialog write puts focus back on the field to correct, its refusal toast stays in
  the dialog's Tab cycle and cuts its text at three lines.
- The CI script-test gate runs the quoted test glob, which Node 22 reads as files.

### Security

- `tm web` refuses a foreign `Host` or `Origin` on every route and on `/ws`, so a page on another
  site can no longer read the estate through the socket or through a DNS-rebound hostname.
- The web page and `tm web export` load marked, vis-network and DOMPurify from pinned copies
  that ship with tm, not from unpinned CDN URLs, and the export opens offline.
- `tm web` refuses a `--host` other than loopback unless `--expose` is passed: it has no
  authentication, and any client that reaches the port can run commands through a verification.
  An exposed server answers a client that reaches it by any of the machine's addresses, or by the
  name `--host` gives.

## [0.3.7] - 2026-10-08

### Changed

- The plan, implement and review guides require a removal to also remove everything that loses
  its last reader: a payload field's producer, a computation, a file.

## [0.3.6] - 2026-10-08

### Added

- Web: an Expand all toggle in the toolbar and on every spec, plan and task opens or closes
  everything under it, and holds through live updates.

### Changed

- `tm guide` states the brief-writing rules the skills defer to it.
- The plan and implement guides carry the round trip for a format two tasks share, and have a
  third-party artifact read before a brief about its structure is followed.
- A ruling or fix that changes a landed node's approach updates its verifications in the same
  step.

### Fixed

- The contract a report adds to a plan overview is appended instead of replacing it.
- Web: a long fact value wraps inside the facts strip, and revealing a node opens each
  ancestor's children group.

## [0.3.5] - 2026-10-07

### Added

- `tm wave discover --lines` prints one line per offer.
- Web: the page opens on the Document view and keeps the view, its selection and the filters in
  the browser path. Siblings sort by progress, with a Priority toggle kept in `?sort`.
- Web: shared renderers draw status, ids, kind, priority, lease, disclosure and pane states the
  same way in every view, and one detail renderer serves the expanded Document card and the
  drawer, which is now a dialog.
- Web: a started plan's or spec's own step is the last row of its list and counts in its n/m.
- Web decisions: answering stays on Open and moves to the next decision, keeps typed text,
  confirms abandon and defer, and runs from the keyboard. Below `sm` a decision is a page with
  the list in a drawer. Every held node reaches its decision through one id link, and closed
  decisions say whether they were blocking.
- Node bodies carry display status, phase, lease heartbeat and job times. A page write without
  an actor header is recorded under the git `user.name`.

### Changed

- A claim never locks `pyproject.toml` or `uv.lock`.

### Fixed

- `tm section get` piped into `tm section set --file -` round-trips the header and content byte
  for byte.
- Web: a write spins its control, a re-render keeps focus and an open menu, and section rows are
  buttons.

## [0.3.4] - 2026-10-07

### Added

- The land-first lifecycle and its `LANDED` status: a reviewed container lands before its one
  review, a fix to it lands without a re-review, and the review reads the landed code on its
  target.
- `tm db migrate` copies `state.db` to `state.db.schema<n>.bak` and moves it to schema 3. Every
  other command refuses an older `state.db` until it has run.
- A landing pauses between push tries and records each failed try in `push_errors`.
- Web: `LANDED` chips, and `LANDED` wherever the page picks a status.

### Changed

- The web serves a committed, built Tailwind stylesheet instead of the CDN script.
- A reviewed container's children default to `merge: parent`, and a child that would reach
  `main` unreviewed is refused, through one set of child defaults for import, `task add`,
  `plan add` and the API.
- A container is sensitive when any node under it is, so its post-landing fix is re-reviewed
  once.
- The guides teach the land-first order, and a generated file is rebuilt, never hand-merged.

### Fixed

- An import whose nodes share an id is refused, and the cycle check is linear.
- A withdrawn decision records who withdrew it and when, and the static export embeds decision
  bodies.
- Sibling claims that race to create a container branch create it once.
- Turning review off on a node at `LANDED` or under review is refused on every write path.

## [0.3.3] - 2026-09-26

### Added

- Web: Decisions is the fourth segment of the view switcher, and the Document view is back as
  the third. Decisions read context first and live, recover on failure, and offer their options
  as a radio group with answer and withdraw on a sticky bar.

### Fixed

- Web: the Waves view stays out of the static export, refetches on a spec filter, and refuses an
  out-of-range or non-integer wave size.
- `/api/decisions` counts every status in one grouped query.
- The page carries an inline favicon, so `/` logs no 404.

## [0.3.2] - 2026-09-26

### Added

- Web: a Waves view simulates `tm wave discover` forward, served by `GET /api/waves`.
- Discovery's candidate and wave choice is pure over a snapshot, which lets it simulate waves.

### Changed

- File locks and disjointness checks are keyed on `(target_repo, path)`.
- The guides pin acceptance measurement, invariant scope, limits read from config, plan
  verification, and one test per branch of a fix.

### Removed

- Web: the Document (tree) view, restored in 0.3.3.

### Fixed

- Web: watched bodies build and refresh without a write and resync after a dropped watch.
- Web: a container's own review, fix and merge steps count in the statuses.

## [0.3.1] - 2026-09-26

### Added

- Web: a live-view protocol over `/ws` (subscribe, snapshot, update) and paginated HTTP reads for
  statuses, nodes and decisions. Every view draws from one client store, and the static export
  mirrors it.
- `tm task get --fields`, and `tm job status` bounded to the keys asked for.
- Configurable dispatch tick and wave targets, printed by `tm guide dispatch`.

### Changed

- `state.db` moves to schema 2, with node revisions kept by trigger. A `state.db` newer than the
  installed `tm` is refused once, at the console entry.
- A snapshot reads `state.db` once, and every task is scored from it.
- The `tm-wave` workflow claims and runs one step per node per tick.
- An `owed` section is refused, pointing at registering the work as its own node.

### Removed

- `/api/tree`, `/api/graph` and `/api/stats`.

## [0.3.0] - 2026-09-25

### Added

- The lifecycle: one stored status per node with a derived phase and display status, a state
  machine for claims, step closes, caps and repair verbs, and containers rolled up from their
  children.
- `tm task start` claims a node, its lease and its file locks in one transaction and names the
  next step and its model. Each claim carries a lease token, and only that token closes or
  releases the step.
- Landing: tm lands a node as a detached job that merges, gates against a cached baseline,
  pushes and verifies. Container branches sync at claim and land repository by repository.
- Discovery offers every claimable node with its next step. A decision can block any node and
  applies its answer's effect in one transaction. Node conditions run in a cached, timed-out
  shell.
- The `tm-wave` workflow runs each node through one loop of `tm task start` and the step it
  names, and the guides teach every role its claim, its closing verb and tm's landing.

### Changed

- 0.3.0 starts a fresh `state.db` and refuses an estate written by 0.2; the README's "Upgrading
  from 0.2" has the steps. The ledger lives in `audit.db`.
- A cyclic write is refused with the cycle printed, and every write is checked against the flag,
  target, placement and busy-node rules.
- Web: nodes show stored status, display and phase, and edits go through verbs and flags instead
  of a status setter.

### Removed

- The pre-lifecycle status vocabulary.

## [0.2.0] - 2026-09-23

### Added

- Decisions and attachments: `tm decision add`, `answer`, `reopen`, `withdraw`, `block` and
  `unblock`. Web: a Decisions view, an attachment gallery and image serving; the static export
  embeds small images.
- Web editing: create and edit nodes, their status, dependencies, sections and verifications,
  through a write API guarded by Content-Type and Origin.
- Web: tri-state filters for status, model, spec and repository, a legend, per-status progress
  and each task's dispatch score.
- A claim covers every lifecycle stage, reads print JSON or YAML, and `tm export` and
  `tm restore` move an estate.
- `tm guide` serves the role guides, and the plugin skills point at it.
- `tm search`, `tm index` and `tm config`, with full-text, semantic and hybrid lookup.
- `tm render --recursive`, several nodes per `tm render`, and `tm task list --render`.
- Dependency edges on an existing task can be added and removed, and a task's verifications
  listed and removed.
- `tm wave discover` chooses a batch, and the plugin ships the `tm-wave` workflow.
- `test_command` verifications receive the ref under test as `TM_VERIFY_REF`.

### Changed

- Every CLI mutation goes through one operations layer, and multi-write operations are atomic.
- A ready task whose declared file is leased reads `BLOCKED_BY_LEASE`.
- Plan and spec listings show the rolled-up state.

### Fixed

- A re-import keeps the node values it does not state, and a key nothing reads is refused
  instead of dropped.
- One connection and one transaction depth per thread, so web routes never share a cursor or
  leak file descriptors.

## [0.1.0] - 2026-09-19

### Added

- A local SQLite store for specs, plans, tasks and their sections, addressed by qualified slugs
  under a configurable naming scheme.
- Hybrid search with sqlite-vec.
- Verifications that check a symbol in the code, and an optional codegraph runner.
- A dependency graph with cycle detection and a recommendation score per task.
- Git worktree management for the tasks in flight.
- Markdown projections of any node and a bulk importer.
- The `tm` CLI.
- A web visualizer with a live socket, and a static exporter.
- The taskmanager and dispatcher skills, packaged as a Claude Code plugin.

[Unreleased]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.33...HEAD
[0.3.33]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.32...v0.3.33
[0.3.32]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.31...v0.3.32
[0.3.31]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.30...v0.3.31
[0.3.30]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.29...v0.3.30
[0.3.29]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.28...v0.3.29
[0.3.28]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.27...v0.3.28
[0.3.27]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.26...v0.3.27
[0.3.26]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.25...v0.3.26
[0.3.25]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.24...v0.3.25
[0.3.24]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.23...v0.3.24
[0.3.23]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.22...v0.3.23
[0.3.22]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.21...v0.3.22
[0.3.21]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.20...v0.3.21
[0.3.20]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.19...v0.3.20
[0.3.19]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.18...v0.3.19
[0.3.18]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.17...v0.3.18
[0.3.17]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.16...v0.3.17
[0.3.16]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.15...v0.3.16
[0.3.15]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.14...v0.3.15
[0.3.14]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.13...v0.3.14
[0.3.13]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.12...v0.3.13
[0.3.12]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.11...v0.3.12
[0.3.11]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.10...v0.3.11
[0.3.10]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.9...v0.3.10
[0.3.9]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.8...v0.3.9
[0.3.8]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.7...v0.3.8
[0.3.7]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.6...v0.3.7
[0.3.6]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.5...v0.3.6
[0.3.5]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.4...v0.3.5
[0.3.4]: https://github.com/TaigoPedrosa/TaskManager/compare/6b6dd21...v0.3.4
[0.3.3]: https://github.com/TaigoPedrosa/TaskManager/compare/7a5c2c6...6b6dd21
[0.3.2]: https://github.com/TaigoPedrosa/TaskManager/compare/8e2f7de...7a5c2c6
[0.3.1]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.3.0...8e2f7de
[0.3.0]: https://github.com/TaigoPedrosa/TaskManager/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/TaigoPedrosa/TaskManager/compare/86f4278...v0.2.0
[0.1.0]: https://github.com/TaigoPedrosa/TaskManager/tree/86f4278
