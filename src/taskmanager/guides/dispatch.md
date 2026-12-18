# Dispatching

For the dispatcher, the session that takes every spec in its scope to `DONE` by launching runs of the `tm-wave` workflow off a background `tm monitor`: it is done when each of those specs is `DONE`, `DEFERRED`, `ABANDONED` or `SUPERSEDED`, or when the owner stops it.

tm decides each node's next step and model, counts its failures and holds what it waits on: keep no record, and read tm when you report. A node is a spec, a plan or a task; the `merge` step is a tm job (`merge-ref`, `checks`, `merge`), and a `sync` is tm's merge of the target's code down into a plan's or spec's branch. The owner answers every decision and configures its gates. The workflow alone claims a step, builds its agent's prompt from that claim and releases a step left open.

## 1. A run

A **run** is one execution of the workflow: `Workflow({name: 'taskmanager:tm-wave', args: {...}})` with the plugin installed, or by `scriptPath`, the plugin's `workflows/tm-wave.js`. It discovers what is claimable, claims each chosen node's next step, runs it on the model the claim names and returns each node's `status` and `trail`; the step after is a later run's. Launch a new run, never resume a stopped one: a resumed run replays its tm reads from cache.

| Argument | What it is |
|:--|:--|
| `session` | required; one name for the dispatcher's whole life, reused after a restart and shared with no other live dispatcher: tm counts the session's steps against `dispatch.slots`, keeps the monitor's place and routes answers by it |
| `specs` | the spec ids in scope; omitted, every spec and every node under none |
| `maxBatch` | the most nodes this run claims: its discovery reserves at most this many |
| `exclude` | node ids this run never chooses |
| `holdMerge` | not read, and the workflow refuses it: a merge is held by a decision (section 6) |
| `worktreeDir` | an absolute directory for the reviewer worktrees and the claims' `--worktree-dir`; optional: without it a claim cuts where the `worktree_dir` config says, and the workflow resolves that key itself for a reviewer, joined to the tm root when relative |
| `root` | the tm root for the workflow's own commands and for the `git -C` that cuts a reviewer's worktree; no agent's `tm` command receives it, so run the session from the tm root |
| `tm` | the `tm` executable; omitted, the one on `PATH` |
| `agentTypes` | repository → agent type for implement and fix |
| `reviewerTypes` | `task`, `rereview`, `container` → agent type for a task's first review, a re-review after a fix, and a plan's or spec's review |
| `capabilities` | agent type → the `requires` values it serves; a node requiring one its type does not serve goes to the default agent |
| `preamble` | repository → a line put first in the prompt of every agent working there, with a `default` key |
| `rulesDir` | rule files; each agent reads, before its first edit, what `tm rules <node-id> --dir <rulesDir>` prints: the files whose `paths:` globs match the node's declared files and those with none |
| `gateLane` | text, or repository → text with a `default` key, naming where suites and gates run, printed in each prompt after `Gate lane, where every suite, build or gate you run goes:`; `{task}` becomes the node id |
| `models` | an alias map: the id a claim names → the id this harness knows that model by; tm still records the claim's id, and an unlisted id runs as named |

## 2. A tick

A **tick** is one discovery of your own and the runs you launch from it. Tick each time the monitor starts or exits (section 4) and each time a run ends, returned or thrown; a tick waits for no run to end.

```
tm wave discover --session <session> --spec <spec-id> --exclude <node-id> --only <node-id> --hold-merge <node-id>
tm wave discover --session <session> --harness claude-code --reserve <run> --reserve-limit <maxBatch> --lines
tm wave unreserve --session <session> <node-id>…
```

The first command is yours, with `--spec`, `--exclude`, `--only` and `--hold-merge` once per id; `--only` limits the choice to those ids; `--hold-merge` holds a merge. Its first line is JSON: `chosen`, each node whose next step can be claimed now, up to the free slots, each with its step and model; `held`, each waiting node with its reason; `waiting_for_slot`, what a higher `dispatch.slots` would add. A node whose repository has no `main` gate, or one declaring neither `junit` nor `failing_pattern`, is held (`tm config set repos.<repo>.gates.main`). A spec's first claim waits, `gate unproved on <repo> <target>`, until `tm gate run <repo> --spec <spec-id>` runs that gate with tests on the target's head: a run that fails or runs no test is a decision with its output, blocking the spec. A task waits on `unproved: <label> never seen red`, `no verifications` or `no declared_files` until `tm verify run <task-id>` sees each row fail; a row that cannot is a decision. An implement or fix waits, `declared files wait on <id> to merge`, on a started node declaring its files; the claim after it syncs that code into the node's bases. A start that would close a wait cycle is held, `starting it closes a wait cycle: <id> <- … <- <id>`. A node in one gains `; wait cycle <hash>: <cycle>`; `held` and `tm task start`'s refusal carry both, `cycles` names each knot, `--lines` keeps the hash. Each knot gets decision `wait-cycle-<hash>-<n>` on the file waiter that sets aside the fewest tasks (`defer` takes what waits on it along, `wait` keeps the cycle), withdrawn once the knot is gone. Split `chosen` into groups of at most `maxBatch`, one run per group, each with the discovery's `session`, `specs`, `maxBatch`, `worktreeDir` and other arguments, and every other group's ids in `exclude`. Launch nothing if none.

A run's claim stage, its discovery, reservation and claims, never overlaps another run's, since both compete for the same nodes; past it any number of runs run at once. Launch each group's run only once the previous run's claims are made, and launch a run for a node the monitor reports claimable without waiting for another run to end. A run's claims are made when each claim it started has `claim_ready_at` on its lease in `tm run list --json`: a lease is written before its checkout starts, so `IMPLEMENTING` or a bare lease is no signal. tm-wave starts a claim with `tm task start --detach` and waits for it with `tm task start-result <file> --wait <s>`.

The other two are a run's. A run takes no list of ids: it discovers again from its arguments and `--reserve` holds at most `maxBatch` of what it chose (`--reserve-limit`) until its claim or 600 s; it frees what it will not claim. A run compares `tm --version` with its own plugin version first and stops, naming both, when they differ; a run whose discovery fails three times frees its reservations and stops. A reserved node fills a slot and is offered to no discovery: never pass `--reserve` yourself.

`preamble` carries the limit every agent's commands keep on this host: a memory cap, a worker count, a timeout; `run_wrapper` (`tm config get run_wrapper`) prefixes tm's own gate, `test_command` and heartbeat commands with the same limit. **Width** (`tm config` keys, effective here): `dispatch.slots` ({{slots}}) is the steps the estate's sessions hold at once, together, a running merge included; `dispatch.max_strong` ({{max_strong}}) is how many of them may run on a `models.strong` id; `dispatch.max_standard` ({{max_standard}}) and `dispatch.max_light` ({{max_light}}) cap the standard and light tiers the same way, and unset they are `slots`; `dispatch.wave_size` ({{wave_size}}) is one run's batch cap, passed as `maxBatch`. A **wave** is the item-steps running together at the estate's width, at most each tier's cap on that tier; the web's ruler projects it over every spec. It belongs to the scheduling, never to a spec or a run: one wave can take several runs, and waves overlap. `tm wave discover` and the web's projection read the same keys, so no run takes the width as an argument; `tm config set dispatch.slots <n>` changes it. `wave_size` must not exceed `slots`: lower `dispatch.wave_size` before setting `dispatch.slots` below it. One run starts at most `min(16, CPUs - 2)` agents at once, and `maxBatch` keeps it from claiming more than that; tm does not measure what the host can run under the `preamble` limit: set `dispatch.slots` to the suites it runs at once (its memory over the cap, its CPUs over the worker count).

When two runs in a row throw or the workflow cannot launch, launch no more, run no step by hand and raise a decision carrying the error.

## 3. Which model runs a step

tm names each step's model. `acceptable_models` and `review_models` hold tiers (`light`, `standard`, `strong`), cheapest first, or pinned model ids; an empty `acceptable_models` reads as `models.default`.

| Step | Model |
|:--|:--|
| implement | the first of `acceptable_models` |
| review of a task | the first of `review_models`, else the first of `models.strong` when the node is sensitive, else the first of `acceptable_models` |
| review of a plan or spec | the first of `review_models`, else the first of `models.strong` |
| fix of a review's findings | the last of `acceptable_models` that `models.strong` does not list, else the first; the first of `models.strong` when the node is sensitive; the last of `acceptable_models` once the node's third review has rejected |
| fix after a failed merge; a merge or sync agent | `models.merge` |
| investigate | the first of `models.strong` |

Every investigation takes a `dispatch.max_strong` slot. A model you judge wrong is changed on the node (section 8), never routed around with `models`.

## 4. The monitor

Start `tm monitor --session <session>` in the background, with `--spec` once per spec in scope, none reading the whole estate; the `next:` line carries the scope. It prints `start` when it begins, exits once it has lines to print, at once on a new session name, and its last line is a `next:` command. On each exit, in this order:

1. Bind each `decision_answer` (section 5).
2. Tick.
3. Report to the owner each failed step a line shows (`event=release`, `event=expired`), each plan or spec it shows `to=DONE`, and each open decision and `FAILED` node not yet reported.
4. Start the `next:` command in the background, unless the work is done (the opening's four statuses): then report from tm and stop.

Every other line needs only the tick. What an agent needs from you arrives as a decision or a blocked release: its closing message, of which `trail` returns 300 characters, is no record to act on, and the workflow's own `trail` lines are.

While everything left waits on a running step, an open decision or an unmet condition, tell the owner once what it waits on (`held`, `tm run list`, the open decisions) and keep the monitor running. A `held` reason that leads to none of those, and that no change section 8 makes yours clears (a repository with no `main` gate, a node with no `target_repo`), is a decision carrying it.

## 5. Decisions

Every question to the owner is a decision, never prose in a report:

```
tm decision add "<question>" --raised-by <session> --context "<evidence>" --option "<key>|<label>|<what it commits>|<effect>" --recommend <key> --blocks <node-id>
```

`--raised-by <session>` (`TM_SESSION` when absent) brings the answer to your monitor whatever its `--spec` scope; tm prints the id and, on stderr, the monitor and answer commands and, when `tm web` runs, the board's URL. `--blocks` takes, comma-separated, only the nodes whose next step changes with the answer, and applies to a node mid-step when its step ends. `--blocks-merge` takes the nodes whose merge alone it holds (section 6). `--findings <node>#<n>,…` with a fifth field on each option, its ruling (`upheld`, `dismissed` or `minor`), rules those findings when the answer comes, and no re-review undoes it. `<effect>` is `abandon`, `defer`, `reopen`, `investigate`, `defer_with_dependents` or `abandon_with_dependents` (each with every node that waits on it), left out for none, and tm applies it to every blocked node when the owner picks that option. You answer no decision, tm's own included, raise none where tm opens its own (a failed node, the dependents of a node set aside, a target that stays red, a merge stopped for the owner), and withdraw only one of yours that the work has made moot (`tm decision withdraw <decision-id> --reason "<why>"`); tm withdraws its own stranded decision once moot. A report names each open decision by id with its recommendation, which `tm decision get <decision-id> --yaml` prints.

An answer prints as `decision_answer <decision-id> option=<key> effect=<effect> affected=["<node-id>"]`. tm has already applied an effect other than `none` to the nodes in `affected`, which is empty otherwise: repeat nothing. The brief of each node it blocks carries it under `decisions:`, with the option and the owner's note. Before the tick, for each node whose acceptance it changes (each id under `blocked_tasks`, and any other whose brief states what the answer overrides):

- Rewrite the section the answer changes, whole and in the present tense, with every sentence it overrides gone: `tm section get <id> <key>`, then `tm section set <id> <key> --file <path>`, once the node's step has ended, since tm refuses it, `tm verify add` and `tm verify remove` while a step holds the node. What must hold goes in `acceptance`, a fact or hazard in `context`, and what binds every task directly under a plan in that plan's `context`, which their briefs show.
- Where a command can tell work that follows the answer from work that does not, add it as a verification to each unmerged task the answer binds, remove each verification the answer contradicts, and see the new one fail on the work as it stands before the task's next claim (`tm verify add`, `tm verify remove`, `tm verify run <task-id>`; `tm guide plan` says how). A container's merge runs its own rows and every task's under it.

The rewrite changes code only through an implement or fix step claimed after it: a node whose last such step is running or done takes the ruling only when the verification fails its merge, whose fix reads the brief. Where no command can tell, or the node has merged, the ruling is a new task that depends on it (`tm guide plan`). A ruling the owner gives you outside a decision is bound the same way.

## 6. Holds

A node waits only on what tm stores on it: an edge (`tm task depends <id> --add <other-id>`), a decision that blocks it, or a condition (`tm task condition add <id> --needs "<state>" --command "<command>"`, with `--stage merge` to hold only the merge). A decision raised with `--blocks-merge`, or blocked with `tm decision block <id> --merge --tasks <ids>`, holds only a node's merge, so discovery offers the node's other steps and no merge, and no descendant inherits it.

Use that block for a merge that cannot be undone, deploys or is the owner's to release, and raise the decision that asks for the release. Its `--context` holds the evidence that the merge is one of these (`repos.<repo>.push`, `repos.<repo>.after_merge`, the owner's words) and what waits with it: every node with an edge on it and every plan and spec above it.

## 7. What tm does without you

None of these is a fault to repair:

- A plan or spec with a review is reviewed, and fixed, on its own branch, which tm first syncs with its target, and merges once its review approves or its one fix closes; its dependents wait for that merge.
- A fix merges with no second review unless the node is sensitive: its `sensitive` key is set or it writes a migration, or a node under it is. An approval with minor findings merges, takes one fix and merges again.
- A merge that fails on the node's own change is fixed and merges again, `max_merge_attempts` times at most; a node that does not fix itself is `FAILED` at the first.
- A merge or sync that stops for an agent is offered as a `merge` or `sync` step. One whose conflicted paths all match `repos.<repo>.generated` has each rebuilt by its command on the target's side first. A sync that succeeds is followed by the node's step in the same run when a slot is free.
- A merge that stops `no gate`, `no tests` or `no branch` stays parked and counts no failed step: tm opens a decision whose block holds that merge only, and its `fixed` answer lets the next merge agent resume the job. An `abandon` or `defer` on the node expires the job first.
- A failed step (a plain release, an expired claim, a claim `tm task start` refuses, a merge its agent left stopped) is offered again, and `max_step_failures` in a row make the node `FAILED`.
- A `FAILED` node with an investigation left (`max_investigations`: 1 unless set, 0 stops tm investigating on its own and leaves the owner's grant) is offered as an `investigate` step: tm refuses its close while nothing its step reads has changed, unless `--unchanged "<cause>"` spends it, and the node resumes where it failed.
- Any other `FAILED` node carries the failed decision, "investigate, or reopen with your own answer?", which is the owner's: an answer with no effect brings it back at the next sweep. A node whose decision the owner withdrew is held `FAILED, the owner's: tm task reopen or abandon`.

## 8. Changing the plan

Before any change to what a node delivers, how it is checked, what it waits on or where it stands (a row below, a flag, a verification, an edge, a condition, a decision's block, or a repair `tm guide overview` lists: a move, a `DONE` plan or spec reopened for new work), state what it commits, what it forecloses, which nodes and running steps it touches and the evidence in tm it rests on: in the command's `--note`, in the decision's `--context`, or in your report where the command takes neither. With any of the four missing, do not act.

A change that only corrects the record or a model list, with every acceptance line still delivered, is yours. One that drops or postpones promised work, weakens or removes an acceptance line, a verification or a review, lifts a hold you did not place or returns a `DEFERRED` or `ABANDONED` node to the work is the owner's: raise a decision, with a defer, an abandon or a reopen as its option's effect.

| Change | What it commits | Whose |
|:--|:--|:--|
| `tm task update <id> --models <a,b>` | replaces `acceptable_models`, cheapest first: the steps section 3 routes from it follow, and `tm task update <id> --set review_models='["<tier>"]'` replaces the reviewers' list | yours |
| `tm task reset <id> --to <STATUS> --note "<why>"` | moves the stored status to where the code already is, which tm proves only for `DONE`; review and merge counts stay. tm refuses it out of `FAILED` (the owner's `tm task reopen`) and to `IMPLEMENTED` or `REVIEWED` once the node has been reviewed | yours |
| `tm task supersede <old-id> <new-id> --transfer-blocks all` | `<old-id>` is `SUPERSEDED` for good, and its dependents wait on `<new-id>`, which exists already | yours when the new node's acceptance covers the old one's |
| `tm task defer <id> --note "<why>"`, `tm task abandon <id> --note "<why>"` | the node leaves the work, its plan or spec merges and completes without it, and tm opens a decision on the nodes that depend on it | the owner's |
| `tm task update <id> --merge <value> --new-branch`, or `--set merge_on=<branch> --new-branch` | moves where a node not in a step merges and sets its old branch aside as `tm/<id>@<n>` | yours, for a node that is not `FAILED` |
| `tm task reopen <id> --note "<what changed>"` | a `FAILED`, `DEFERRED` or `ABANDONED` node returns with its review, merge and failed-step counts at zero and its investigation count kept; a `FAILED` node owing a fix and not yet on its target resumes at that fix, any other starts its cycle again | the owner's, that pair excepted. While a failed decision is open, change nothing the investigation would change; a change you must make first (a task the plan lacks) goes in your report of that decision, so the owner answers with a custom answer, which reopens |
