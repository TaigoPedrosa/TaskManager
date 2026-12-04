# Dispatching

For the session manager: run the `tm-wave` workflow, which asks tm what each node needs next and hands every step to the model tm names, and keep no record of what is in flight that tm does not already hold.

## 1. The mechanism is the `tm-wave` workflow

The plugin ships the dispatcher as a workflow script, run by name, `Workflow({name: 'taskmanager:tm-wave', args: {...}})` with the plugin installed, or by `scriptPath`, the plugin's `workflows/tm-wave.js`. One run is one tick:

1. `tm wave discover` chooses a batch: every claimable node, within the estate's free slots, file-disjoint within the batch.
2. Each chosen node's next step is claimed once, and no node waits for a sibling. `tm task get` reads where it stands and its `next_action`; `tm task start` claims that one step and names its action and model id; the workflow dispatches the agent that action needs on that id; the agent does the step and closes it with its guide's verb, passing the lease's agent name with `--agent` and the claim's token with `--token`. For a `merge` or a `sync`, the workflow waits on `tm job status <job> --wait 540` instead. When the job is already parked for an agent — a merge claim of a node already `MERGING`, or any sync claim — that claim is the hand-over: the workflow dispatches the agent the job needs, on the new token `tm job resume` asks for, and this run's one step is that hand-over. A container landing in several repositories runs one job per repository within that step, and the workflow follows each to the next.
3. The run reads the node once more and stops, returning whatever its status now is — mid-step, `COMPLETED`, `FAILED`, or blocked on something outside the step. It claims nothing further: a node still short of `COMPLETED` goes back through `tm wave discover` on a later tick.

A review claimed from `LANDED` on a plan or spec that touched several repositories is one claim run by several agents. The workflow cuts nothing itself: it starts one reviewer per repository in the claim's `repos`, in parallel, each told to cut a detached worktree of its repository at the target, review that repository's squashed commit and record findings under the claim's agent and token without closing the step; then one seam reviewer, given every one of those repositories and the findings recorded, reads what is true between them, records its own and closes the step with `tm task review`. A node touching one repository gets one reviewer, which closes. No review prompt names the brief, the notes, the spec, the design or the plan: a reviewer reads code only, and a repository the claim does not name is never checked out for it.

A step the agent leaves open, an agent that dies, or a handed-over job the agent never resumed is released by the workflow with `tm task release <id> --agent <its lease's agent> --token <its claim's token>` as a failed step, which tm counts; tm refuses that release once another claim holds the node. A job the agent resumed that stops again is left parked, since tm has counted it already, and the next claim hands it over. tm counts fix rounds and landing failures too, so the workflow keeps no counter and no hold of its own.

Because one run takes a node exactly one step, carrying it from `implement` through `review`, `fix` and `merge` takes several ticks, and the dispatching session drives them, not the workflow, off a background `tm monitor`. Start `tm monitor --session <session> [--spec <id>]…` in the background; it exits after the first batch with something to say. When it exits, act on each `decision_answer` it printed per this guide's rules for its kind before ticking, report each `decision_add`, each failed step and each spec or plan reaching `COMPLETED` to the owner, run one tick, then start the `next:` command it printed, in the background again. Read every line of a batch, never a tail or a filtered slice, and confirm a decision is still open with `tm decision get <id>` before reporting it open. Also run one tick after each `tm-wave` run completes. A tick is: read `tm run list`, then one `tm wave discover`, split into staggered waves of at most `wave_size` nodes; launch each wave as its own `tm-wave` run by `scriptPath`, with `maxBatch` set to `wave_size` and every other wave's chosen ids in `exclude`, so no two runs draw the same node. Record what each wave landed, failed or blocked. Ticks never overlap: a tick finishes before the next starts. A session runs one tick at a time: the next tick starts only after the previous tick's claims are made.

**Safe workload.** tm does not hold claims on host load, so size `maxBatch`, and `dispatch.slots` with `tm config set`, to the machine. On a host with systemd, every test command an agent runs goes inside `systemd-run --user --scope --quiet -p MemoryMax=<cap> -p MemorySwapMax=0 timeout <secs> <command>` with a bounded worker count. Pass that line to every tick as the `preamble` (`{default: '...'}`). tm runs each `test_command` row, gate command, `after_land` hook and `tm task heartbeat` command inside `run_wrapper` (`tm config set run_wrapper 'systemd-run --user --scope --quiet -p MemoryMax=<cap> -p MemorySwapMax=0'`) and kills it at its own timeout, so a row or gate command carries neither the wrapper nor a `timeout`.

The manager does not stop while work only waits (a running step, an open decision, an unmet condition): it reports once what the work waits on and keeps its monitor running. It stops when every in-scope spec is `COMPLETED` or `ABANDONED`, or when the owner says so.

Every question to the owner is a decision, whether or not it holds work: `tm decision add … --raised-by <session>`, with `--blocks` naming only the nodes whose next step changes with the answer. A status report names each open decision by id with its recommendation and asks nothing in prose.

**Width** (`tm config` keys, effective here): `dispatch.slots` ({{slots}}) is the steps the estate's sessions hold at once, together, a running landing included. `dispatch.max_strong` ({{max_strong}}) is how many of them may run on a `models.strong` id. `dispatch.wave_size` ({{wave_size}}) is one tm-wave run's batch, passed as `maxBatch`. `tm config set` changes them, and `tm wave discover` and the web's projection read the same keys. A dispatch message may set its own `maxBatch`, and a different width is `tm config set dispatch.slots <n>`. `wave_size` must not exceed `slots`, so lower `dispatch.wave_size` before setting `dispatch.slots` below it.

Arguments, of which `session` is required:

| Argument | What it is |
|:--|:--|
| `session` | this dispatching session's name; every lease carries it |
| `worktreeDir` | where implement and fix worktrees are cut, passed to every claim as `tm task start --worktree-dir`; omitted means the estate's `worktree_dir` config |
| `specs` | spec ids to discover under; omitted means every spec and every node with no spec |
| `maxBatch` | the most nodes one run takes on; the rest wait for the next run |
| `exclude` | node ids this tick never chooses |
| `holdMerge` | node ids whose landing this tick never starts: discovery passes over their merge step (`--hold-merge`), and a node reaching it mid-loop stops there; a task is implemented, reviewed and fixed, and waits at its merge step for the owner; a reviewed plan or spec lands before its review, so holding its landing holds that review too |
| `root` | the tm root every command runs from; defaults to the session's own directory |
| `tm` | the `tm` executable every command runs; defaults to the one on `PATH` |
| `agentTypes` | repository → agent type for implement and fix |
| `reviewerTypes` | `task`, `rereview` and `container` → agent type for a task's review, a sensitive fix's re-review, and a plan's or spec's review of its landed target, the per-repository and the seam reviewers both |
| `capabilities` | agent type → the `requires` values it can serve; a node needing one no preferred type serves goes to the default agent |
| `preamble` | repository → a line prepended to every brief for it, plus a `default` key |
| `rulesDir` | a directory every agent reads before its first edit |
| `gateLane` | where suites and gates run, as text or repository → text with a `default` key; `{task}` becomes the node id |
| `models` | model id → model id, an alias applied to the id a claim names before it reaches the brief's `Model:` line and the agent; an id it does not list runs as named |

A run holds at most `min(16, CPUs - 2)` agents at once, so a batch larger than that queues inside the run; `maxBatch` keeps it from sitting claimed but idle.

What still binds you when you run it:

- **Never hand-roll the loop.** Chaining single dispatches by hand appoints the session as the scheduler and rebuilds, a notification at a time, the barrier a per-node loop removes.
- **The workflow claims; agents close.** It runs every `tm task start` before it dispatches, so no agent explores before its claim and no second dispatcher sends a second agent. Each agent closes its own step with the verb its guide names.
- **A resumed run replays, then reads.** Resuming replays the longest unchanged prefix of the run's agent calls from cache, `tm task get` reads included, so the replayed part says what happened before the run stopped, not where the nodes stand now. Only the calls after it reach tm. A node that moved while the run was down is caught by its next live claim, which tm refuses or blocks; start a fresh tick rather than resume one that ran long ago.

## 2. What is claimable

```
tm wave discover --session <id> --harness <name>
tm wave discover --spec <spec-id> --session <id> --exclude <node-id>
tm wave discover --session <id> --hold-merge <node-id>
tm wave discover --session <id> --reserve <run>
tm wave unreserve --session <id> <node-id>…
```

Every node of every kind whose next step can be claimed now, with that step and its model, plus landings and syncs stopped for an agent; a JSON line, then `__CHECK n=<chosen> h=<djb2>`. A node is claimable when none of these holds, checked in this order: it is mid-step or its job is running; an edge (its own, or one on a container above it) points at an open decision; an edge is unsatisfied; a `claim` condition is unmet; a sync its claim needs is running or waiting; its next step would lock a file another lease holds; its status has no next step; a repository it lands in has no `main` gate, or one declaring neither `junit` nor `failing_pattern`. That last hold names the `tm config set repos.<repo>.gates.main` key to set, and `tm task start` refuses the node with the same reason, so a direct claim never reaches a landing that would stop with `no gate`. A node another discovery reserved is never offered until its claim or 600 s have passed; `--reserve <run>` holds what this discovery chose the same way, each reservation fills one of the estate's slots, and `tm wave unreserve` frees ids it will not claim. The `tm-wave` workflow passes `--reserve`, so it reserves what it chooses until its claim and frees what it does not claim on its own; a manager running discovery by hand reads reservations from other runs as held.

A reviewed plan or spec lands before its review, as one squashed commit per repository on its target (its `tm/<id>` branch keeps the granular history): once its code is on its target it reads `LANDED`, and its one review is claimable. Nodes that depend on it may start meanwhile, since an edge is satisfied once the code has landed. A `FIXED` node's next step is its landing, unless the node is sensitive (`tm guide plan`, §2): then it is one re-review, scoped to the open findings. A dispatcher never re-dispatches a review of a fix that is not sensitive: not by hand, not through a `tm task reset`, not as a `rereview` agent sent anyway.

Within a batch no two nodes declare the same file. A node is not cut while another node that declares one of its files has started and its code has not reached a branch the node builds on: discovery holds it with `declared files wait on <node> to land`, so its branch carries that change. Across a repository, a node writing a migration holds every other migration writer back until it has landed on its spec's target, except siblings building on its own container branch. Two nodes touching one schema, one generated file or one shared table are not disjoint whatever their file lists say: give them an edge.

## 3. Models are tm's

`tm task start` names the model, and the workflow runs the step on it. `acceptable_models` and `review_models` list tiers (`light`, `standard`, `strong`) cheapest first, or pinned ids of any vendor, and an empty `acceptable_models` reads as `models.default`. The claim and `tm wave discover` resolve each tier for `--harness <name>` (the `harness` config key when omitted, `claude-code` by default) and print the tier as `route`: Claude Code's profile is built in (`tm harness list` prints what each tier runs on), and `harnesses.<name>.models.<tier>` overrides or adds a mapping. A tier the profile leaves unmapped resolves to `null` (`-` under `--lines`), with a `model_note` on the claim, and the step runs on the harness's default model. `tm harness list` shows each profile and whether its CLI is installed; `tm harness models <name>` lists the models that CLI offers and the `tm config set harnesses.<name>.models.<tier> <model>` line that maps a tier.

| Step | Route |
|:--|:--|
| implement | the first of `acceptable_models` |
| review of a task | the first of `review_models` when set, else the first of `acceptable_models` |
| review of a plan or spec | the first of `review_models` when set, else the last of `acceptable_models` |
| fix after a rejection, rounds 1 and 2 | the implement route when `models.strong` lists it, else the last of `acceptable_models` |
| fix after a rejection, round 3 onward (containers only) | the last of `acceptable_models` |
| fix after a failed landing; a landing or sync agent | `models.merge` |

`models.default`, `models.merge` (both `standard` unless set) and `models.strong`, the list of routes `dispatch.max_strong` caps (`[strong]` unless set), are `tm config` keys; `tm config list` prints their values, and `tm config set models.strong '[<id>, ...]'` changes the list.

A list you disagree with is a plan defect: fix it with `tm task update <id> --models a,b` and say so, never dispatch around it.

A rejection buys one fix, which lands without a re-review unless the node is sensitive; a sensitive fix whose re-review rejects is `FAILED`, investigated once and then the owner's, never a second fix. So `max_fix_rounds.task` and `max_fix_rounds.container` bound only the sensitive path, and a fix past round 1 follows only a `tm task reset` that kept an earlier count. The lever on a node that keeps failing is widening `acceptable_models`, which the investigation tries first.

## 4. Holds are edges, decisions and conditions

A node waits only on something named: an edge (`tm task depends <id> --add <other-id>`), a decision (`tm decision add ... --blocks <id>`), or a condition (`tm task condition add <id> --needs "<what>" --command "<check>"`). `holdMerge` is the one hold the dispatcher keeps, and it is policy for this tick, not state on the node: a landing that is irreversible, deploys, or is the owner's call is listed there and reported, and the node's earlier steps still run.

## 5. What is in flight

```
tm run list --yaml
tm run sweep
tm job status <job>
tm job status <job> --wait 540
```

`tm run list` is every lease, locked file and job; nothing else needs writing down, and never a session's own agent list. A lease past its TTL reads `STALE` until `tm run sweep` returns the step to where it was claimed from and counts a failed step. A landing stopped for an agent reads `WAITING_MERGE_AGENT`, and discovery offers it.

## 6. When something fails

A node that spends its fix rounds, its landing attempts or its failed steps, or whose sensitive fix is rejected on its re-review, is `FAILED`: tm investigates its first failure (`max_investigations`, 1 by default, 0 turns it off), and a later failure opens a decision on it, the failed decision, which is the owner's and a dispatcher never answers; a target branch that stays red under parked landings for an hour opens one too; and a node deferred, abandoned or failed while others depend on it opens one on those dependents. `tm decision list --status open` is the owner's queue, not yours: do not answer a decision on the owner's behalf, and do not chase an agent to withdraw one.

Re-running a failed step unchanged is not a fix. Tm's investigation of a first failure changes what made it fail: correct the brief with `tm section set`, widen `acceptable_models`, or split the node. A rejection whose findings are rulings — "which of these is correct", a question the code cannot answer — is answered by a decision, not another fix round: the reviewer raises it instead of rejecting on it.

- A finding only about the record's wording or accuracy, on work whose ruling is already made, is minor: it never holds the landing, and the fix after the landing answers it.

## 7. When the plan changes

- **Defer**: `tm task defer <id> --note "<why>"`. The note is kept in `:deferral`.
- **Abandon**: `tm task abandon <id> --note "<why>"`.
- **Supersede**: `tm task supersede <old-id> <new-id> --transfer-blocks all` sets the old node `SUPERSEDED` and re-points every dependent at the new one, which must already exist.
- **Reopen**: `tm task reopen <id> --note "<why>"` puts a failed, deferred or abandoned node back into the cycle, and a `COMPLETED` spec or plan back to `READY` for new plans or tasks under it.
- **Move**: `tm plan move <plan-id> --spec <spec-id>` moves a plan and its tasks to a spec that lands on the same branch; `tm task move <task-id> --plan <plan-id>` moves one task.
- **Repair**: `tm task reset <id> --to READY --note "<why>"`, ledgered, for a stored status that is wrong.

A dependent of a deferred, abandoned or failed node is never stranded silently: the decision tm opens on it asks whether to drop the edge, defer it, or abandon it.

## 8. Write rulings down where the work is

A ruling, a constraint, a hazard or an answer the next agent will need goes on the node it applies to:

```
tm section set <task-id>:context --file <path> --header "## Context"
tm section set <plan-id>:context --file <path>
```

A plan's `context` reaches every task's brief. Anything a `tm` command can answer — what is claimed, what is ready, who holds a file — is not written down at all.

A ruling that changes what a section states rewrites it: `tm section get` it, edit it, and set the whole back in the present tense. The overridden sentence goes, and the decision keeps the history. Only `:merge` is appended to, because each entry records a round; findings, checks and notes are records, written with `tm finding`, `tm check` and `tm note`.

When findings under one rule reach review on two nodes, the rule is missing from the guide. Raise it, and on a yes add the line to the project's addendum:

```
tm decision add "Add to guide:<topic>: <line>?" --raised-by <session> --context "<the two findings, by node>" --option "yes|Add the line|every later agent reads it" --option "no|Leave it|the two findings are unrelated" --recommend yes
tm section get guide:<topic>
tm section set guide:<topic> --file <path>
```

## Never

- Never dispatch a step `tm task start` did not claim, and never two agents on one node.
- Never paste, summarise or extend the rendered brief; `tm render <id> --view subagent` is the brief an implementer or fixer reads, and a reviewer is never sent to it.
- Never keep a second record of what is in flight, a fix counter, or a hold outside `holdMerge`.
- Never answer a decision that is the owner's.
- Never re-run a failed node without changing what made it fail.
- Never re-dispatch a review of a fix that is not sensitive.
