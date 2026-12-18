# How TaskManager works

The task database is the only record of what is planned, claimed, built, merged and finished; read it with `tm`, change it with `tm`, and never open the sqlite files.

Run `tm guide` for the topics and `tm guide <topic>` for the one that matches your role. Each prints the built-in guidance, then this project's own addendum when it has one.

`tm init` creates the estate and asks for each setting it lacks; `tm init --help` lists its flags, and `tm config set <key> <value>` changes a setting already set.

Every repository a task names in `target_repo` needs a `main` gate, the command tm runs on the merged tip before it moves the target; outside `tm init`, `tm config set repos.<repo>.gates.main.command "<command>"` sets one. Without one, tm claims nothing in that repository: a claim of any node that touches it prints `action: blocked` naming the key, and a merge that reaches its gate stops at `no gate`. A spec's first claim also waits, `gate unproved on <repo> <target>`, until a run of the gate that ran tests is kept for a commit its target holds: `tm gate run <repo> --spec <spec-id>` makes it (`--ref` for another ref), and a merge that moves the target keeps its own. `run_wrapper` (empty unless set) prefixes every gate, `test_command` and heartbeat command, so this host's run limits hold in tm's too. `repos.<repo>.gates.parent` is the gate a merge onto a container branch runs after the node's verifications, and the only thing a sync runs but a container's own-target sync before its review or merge; unset, those run no gate. A repository is a directory under the tm root with a remote holding its default branch (`repos.<repo>.default_branch`, `main` unless set); when the tm root is the repository itself, its name is `.`. The command runs in tm's merge worktree and may use `{worktree}`, `{node}`, `{repo}` and `{target}`, each replaced shell-quoted; every other brace reaches the shell as written.

A gate is `{command, timeout, budget, test_budget, rerun, failing_pattern, junit, tests_ran}`; only `command` is required, and `timeout` is in seconds, 600 unless set and at most 600. `failing_pattern` is a regular expression matched line by line over the command's full output, whose one group captures a failing test's id as the runner prints it. `junit` is a glob of the XML test reports the command writes, each failing `testcase` read as an id: `<file>::<Class>::<name>` when it names its file (the class parts are the `classname` past the file's module path), else `<classname>::<name>`; a case skipped is not run. A gate declaring neither names no failure, so it counts as no gate: discovery holds its repository's nodes, `tm task start` refuses them and a merge reaching it stops with `no gate`, each saying `repos.<repo>.gates.<gate> declares neither junit nor failing_pattern`. `rerun` is a command holding `{failing}`, the path of a file listing ids one per line: with it set and 1 to 100 ids failing, tm reruns them on the tip, drops each that passes there as flaky (the ledger's `gate flaky`), pushes when none is left, and reruns the rest on the target in place of the full run; without it, the full gate runs on the target. `budget` is the seconds a green run may take (180 unless set, at most `timeout`): a green run past it opens one decision for the owner while none of that gate is open, and the merge still pushes. `test_budget` is the seconds one test may take by its report's time (5 unless set, at most `budget`): a test over it in a file the merge changes reruns alone, and one still over it there is the node's own defect. Each run's seconds and test count reach `:merge` as `gate tip: <s> s, <n> tests`, and `tm doctor` prints each gate's latest green run against its `budget`, lists a gate that names no failure, and warns when no `.github/workflows` `run:` line names the main gate's script. `tests_ran` is a regular expression whose one group captures how many tests ran.

A run that executed no test, or did not finish, is no verdict, and a red is attributed before anyone acts on it. tm does it by those ids. A finished run that ran no test, by the reports or by `tests_ran`, red or green, stops as `no tests` when it is the target's (`tm guide merge`), and is the node's own defect when only the tip's ran none. A red tip is compared with its untouched target: a failure the target lacks is the node's own defect, the same failures park the merge until the target goes green, and fewer let it push, even when its run stopped early. A run that reaches its `timeout` is killed and stops as `gate timeout`, never the node's defect; its resume runs the gate again. A comparison reading no failing test stops as `unattributed` for an agent.

`repos.<repo>.remote` names the remote tm fetches from, `origin` unless set, and the guides write it `<remote>`. Its name is letters, digits, `.`, `_`, `/` and `-`, the characters tm-wave quotes into a git command; tm refuses any other, and a remote the repository does not have, at the first command that reads it, naming the key. `repos.<repo>.push` (default `false`) decides whether tm pushes. With it off, a merge is local: the spec's target is a local branch, `merge_on` or the repository's `default_branch`; one that exists is used as it is, never fast-forwarded or reset, and one that does not is cut at the first claim from `<remote>/<target>` when the remote has it, else from `<remote>/<default_branch>` (the local default branch when `remote` is `null`). A top merge moves that branch with a push into the repository itself: a target checked out in a clean worktree moves with its files, and one with uncommitted changes stops the merge at `push_failed` until they are committed or stashed. Everything that reads the top reads that local branch, and a claim's `remotes` is null for the repository. With `push` on, a merge pushes the top to `<remote>` and reads `<remote>/<target>`. tm runs `repos.<repo>.after_merge` in the merge worktree after a plan's or spec's move of the spec's target, push or no push, never after a task's merge, with `{target}`, `{branch}`, `{node}` and `{repo}` filled in; its output goes to the node's `:merge`, and the move stands whatever it exits. tm calls no git provider, so a pull or merge request is a hook: `tm config set repos.<repo>.after_merge "gh pr create --base main --head {target} --fill"`. `repos.<repo>.codegraph` (default `true`) set to `false` makes a claim run no codegraph call and print no `codegraph:` line there. `repos.<repo>.generated` maps a glob to the command that rebuilds those files: a merge or sync conflict whose paths all match takes the target's side of each, runs each matching command in the worktree under the gate's `timeout`, stages the result and goes on; any other conflict stops for an agent.

`repos.<repo>.sparse` (unset by default) makes the worktrees tm cuts for that repository sparse: a list of cone directories relative to the repository root, such as `tm config set repos.dados.sparse '["cobertura/{alvo}"]'`; the repository `.` is written `repos...sparse`. Each entry is segments joined by `/` of letters, digits, `.`, `_` and `-`, and `{key}` placeholders; any other character, an empty, `.` or `..` segment, or an empty list is refused (`tm config unset` returns to a full checkout). A `{key}` is filled from the `key` in the frontmatter of the node being claimed, else of its plan, else of its spec; a list value gives one directory per item, and an entry whose key no node in that chain holds is dropped. A cone checks out its directories whole, the files at the repository's root, and the files directly inside each parent of a cone directory; with every entry dropped, only the root files. It needs git 2.37 or later. The claim's `sparse` map names each cone (below).

"The owner" in these guides is whoever runs the project: the person who answers its decisions, configures its gates and keeps its guide addendum. The addendum is a file per topic, written by `tm guide add|edit|remove <topic> --why <text>` (`--file <path>` for the first two), each write an event. Each fact has one home, the text of the role that acts on it, and prose holds only what tm cannot hold, run or refuse. So an addendum line is a fact about this project that an agent cannot read from its repository, stated as the principle its reader needs rather than as one incident, and it names the narrower lines it replaces.

## From a source to dispatch

A piece of work goes through four steps, the last three as skills of the TaskManager plugin:

1. `tm init` prepares the project: the estate, the repositories and their gates.
2. `/taskmanager:init` starts a piece of work, turning its source into a spec: what was asked, the repos, the merge branch, and the open questions as decisions.
3. `/taskmanager:design` settles those decisions and writes the design into the spec's `design` section, ending on an approval decision.
4. `/taskmanager:plan` turns the approved design into plans and tasks with `tm import`, as `tm guide plan` describes, each proved by a verification that fails before the work.

Then dispatch, as `tm guide dispatch` describes.

## The cycle

Every task, plan and spec stores one status: its position in this cycle. Everything else a reader sees (blocked, waiting, stale) is worked out from the graph, the leases and the jobs, and is never stored.

```
READY ──claim──▶ IMPLEMENTING ──complete──▶ IMPLEMENTED
IMPLEMENTED ──claim, review on──▶ REVIEWING ──review──▶ REVIEWED
IMPLEMENTED ──claim, review off──▶ MERGING
REVIEWED ──claim: approved, or rejected with fix off──▶ MERGING
REVIEWED ──claim: rejected with fix on, a failed merge, or minor findings open (a plan's or spec's before its merge, a task's after it)──▶ FIXING ──complete──▶ FIXED
FIXED ──claim, not sensitive, or a fix of minor findings──▶ MERGING
FIXED ──claim, sensitive, a fix that disputed a blocking finding, or a plan or spec never reviewed──▶ REVIEWING
MERGING ──merged and verified──▶ DONE, or for a task, REVIEWED with minor findings open and fix on
MERGING ──own defect, attempts left, fix on──▶ REVIEWED, outcome merge_failed
a cap reached, a rejected re-review, or a rejection with fix off on a node merging onto its spec's target ──▶ FAILED
FAILED ──claim, an investigation owed──▶ INVESTIGATING ──complete──▶ the status its cap stopped it at, or where a reopen puts a granted one
FAILED, no investigation owed ──the owner's decision──▶ investigated, or reopened with the owner's answer
set by a verb, from any stable status but DONE: DEFERRED, ABANDONED, SUPERSEDED
```

`tm task start <id> --agent <name> --session <id> --worktree-dir <dir> --yaml` is the only claim: it reads the stored status and the node's flags, decides the next step, takes the lease under `<name>` and prints the step; `--worktree-dir` replaces the estate's `worktree_dir` for an implement or fix worktree:

| `action` | Claimed from | Locks its keys in its domain | Closed with |
|:--|:--|:--|:--|
| `implement` | `READY` | yes | `tm task complete <id> --agent <name> --token <token>`, over the lines `tm note add` left |
| `review` | `IMPLEMENTED`, `FIXED` for a sensitive node or one whose fix disputed a blocking finding | no | `tm task review <id> --agent <name> --token <token> --approve`, or `--reject`, over the findings `tm finding add` recorded, or `--clean` |
| `fix` | `REVIEWED` | yes | `tm task complete <id> --agent <name> --token <token>`, refused while a finding is open |
| `investigate` | `FAILED`, with an investigation owed | no | `tm task complete <id> --agent <name> --token <token>`; any release spends the investigation and leaves the node `FAILED` |
| `merge` | `IMPLEMENTED`, `REVIEWED`, `FIXED` | no | nothing: tm merges it as a job, and hands the job to an agent only when it stops |
| `sync` | a container branch behind its base | no | nothing: tm merges it as a job, and hands the job to an agent only when it stops |
| `blocked` | nothing is claimed; exit 3 | | the printed `reason` says what it waits on |

The printout also names, beside `action`, `sparse` among them:

| Field | What it holds |
|:--|:--|
| `reason` | for `blocked`, the edge, decision, condition, sync or lease it waits on |
| `model`, `route` | the model the step runs on and the tier it came from: the node's `acceptable_models` or `review_models`, else `models.default` or `models.merge` (`tm guide dispatch`, §3), resolved by the harness profile (`--harness <name>`, else the `harness` key; `harnesses.<name>.models.<tier>` maps a tier). An unmapped tier prints `model: null` with a `model_note`: the harness's default model runs the step |
| `job` | the merge or sync job a `merge` or `sync` step takes over, or the sync a `blocked` claim started |
| `repos` | the repositories the step touches |
| `branch` | the branch it works on: the node's own, `tm/<container-id>` for a plan or spec |
| `base`, `bases` | the branch its spec merges onto, or the container branch it merges onto, per repository in `bases` |
| `remotes` | each repository's `repos.<repo>.remote`, null for one that does not push |
| `worktree`, `worktrees` | for `implement` and `fix`, where to work, one per repository when a plan or spec spans several |
| `sparse` | each sparse repository's cone directories; a repository checked out in full is absent, an empty list means only the root files. For `implement`, `fix` and a handed-over job it is read from the tree itself, for `review` it is the cone the reviewer cuts; `{}` when none is sparse |
| `token` | the claim's own name |

`--agent <name>` on a closing verb is refused unless the live lease is that agent's, and `--token <token>` unless it is that claim's, so a step closes only for its holder. `tm task complete`, `release`, `heartbeat`, `review`, `declare`, `tm finding add|close|dispute`, `tm note add`, `tm section append`, `tm verify replace` and `tm job resume` refuse a call without `--token`; `tm section append` is owned on a node whose implement, fix, merge or sync lease is live. Each owned command that passes renews the lease, which lasts the `<action>` entry of `lease_ttl`, in seconds; `tm task heartbeat <id> --agent <name> --token <token> --detach -- <command>` runs a command as a job that renews it every 30 s and stops with it.

Three flags on every node decide the path through the cycle: `review` (a review follows implement, or for a plan or spec, its children's merges onto its branch), `fix` (this node fixes its own rejections; it needs `review`) and `merge` (`spec` to merge where its spec merges, or `parent` to merge onto the branch of the plan or spec above it). Every child takes `merge: parent` by default; only a parentless node, a spec or a lone imported node, merges onto its target. A node with no reviewed ancestor reviews and fixes itself if it is a task or a spec, and a plan does neither unless its document opts in with `review: true`. A child under a reviewed ancestor is covered by that ancestor's one review, and `tm guide plan`, §3, says which flags it takes. `tm guide fix`, §3, says which fixes get a re-review.

## What a step hands on

A step hands on only through a record its reader reads. No step reads another's closing message, and a note reaches only the node's own later steps:

| Record | Written by | Read by |
|:--|:--|:--|
| finding | a reviewer, `tm finding add`; tm, as a `merge`-source finding, from a merge's own defect or a merge agent's `--own-defect` | the fixer, `tm finding list <id> --open`, who answers each with `tm finding close` or `tm finding dispute`; a re-review, which reopens one with `tm finding reopen`; a reopened implementer; the investigator; a container's fixer, for a child that completed with findings open |
| note | an implement, fix or investigate step, `tm note add`, one line per fact, a deletion the step ran and the test that failed with it included | the node's later steps, in the brief and in `tm note list <id>`; never a reviewer |
| decision and its answer | anyone with a question for the owner (below), and tm for a failed node, a node set aside with dependents, or a target that stays red; the owner answers | the raiser, by `tm monitor --session <session>` or `tm decision get <id> --yaml`; tm, which applies the answer's effect and frees the nodes it blocks; the next doer of each, in the brief's `decisions:` |
| `:merge` entry | tm, at every merge and sync: what merged, the verifications' report, `squash:`, `backup:`, a fold, a branch set aside, the `after_merge` hook's output; a merge agent or sync agent appends what it did | a merge agent or sync agent, `tm section get <id> merge`; a container's fixer, for the commit its branch continues from; tm, for a reset and a restore |
| verification result | `tm verify run` and a merge, which keep each row's latest result with the commit it read (`tm verify list`'s `last`); a merge also writes its report to `:merge` and files a red as a finding | the agent that ran it; the fixer, by the finding |

## Plans and specs

A plan or spec is a container: it is never implemented itself, and its status follows its children in the same write that moves any of them. Once every counted child (not `DEFERRED`, `ABANDONED` or `SUPERSEDED`) is `DONE`, the container is `IMPLEMENTED`. With `review` off, its claim merges it and the merge makes it `DONE`. With `review` on, its branch `tm/<container-id>` is its merge branch: a claim first syncs its target into the branch where the target moved on, and its one review reads the branch against its target, code only (`tm guide review`). A rejection's fix and an approve's minor findings are fixed on the branch, a fix re-reviewed only if the container is sensitive, and only then does it merge, once, to `DONE`. A container whose branches hold nothing its base lacks has its code on its target already: with `review` off it is `DONE` at once, and with `review` on its review reads its children's merges there before a merge that moves nothing.

Every spec merges onto a target branch, and so in the end does everything under it. The spec's `merge_on` names it: the feature, release or fix branch its work belongs to. tm merges there and stops. A spec with no `merge_on` merges onto `repos.<repo>.default_branch`, `main` unless set. `tm guide plan`, §3, shows how to set each.

Children with `merge: parent` merge onto the container's branch, `tm/<container-id>`, a local branch in each repository they touch that is never pushed; their code reaches the spec's target only when the container merges.

A container is reviewed and fixed on `tm/<container-id>` before it merges, after tm merged a moved target into it, before the review and again before the merge; the one merge job then runs `merge-ref`, `checks` and `merge`. A container merges as one squashed commit per repository: tm merges its branch into the target's tip in a worktree and gates that merge, then commits the merge's tree on the target's old head, so the target gains one commit. The subject is the spec's `commit` frontmatter (a string, or a map from repository to string), else `<spec-id>: <title>`; a plan's is `<plan-id>: <plan title>`; none carries a body or trailer. The container's `tm/<container-id>` branch keeps every implement, fix and child merge, and tm never deletes it. The branch holding its first merge's history is its `backup` in `tm task get --json` and `:merge`: `tm/<container-id>`, or the first `tm/<container-id>@<n>` once `tm task reopen --new-branch` has set it aside. The merge writes `squash: <repo> <sha>` to the `:merge` note, and a reset to `DONE` and a restore read it back. A task merging onto its container stays a `--no-ff` merge. A container that touched several repositories merges them one at a time, in its `merge_order`.

A spec's fix merge folds into that commit when `push` is off and the range above the first merge's base holds only this spec's own commits, is on no `<remote>/<target>` and is in no branch but the spec's own and its backups: tm sets the target's head aside as `backup/<spec-id>` (`-r<n>` when the name is taken), commits the fix into the one commit and moves the target by compare-and-swap. Otherwise it skips the fold, deletes that backup if it still points at its cut head, and writes `<repo>: fold skipped, <reason>` to `:merge`, naming the branch when it stays; it never rewrites pushed history or another branch's. A spec stored with its tasks merging onto the target keeps merging that way, with no squash.

## What a node waits on

- **An edge.** `depends_on` points at another node or at a decision. An edge to a node is satisfied once that node's code has merged onto a branch this node builds on: the dependency itself when both merge onto the same container, the container above it when it merges there, and so on up to the spec's target. An edge on a container holds every node under it. A dependency merged further up than this node's base is first synced down into each container branch in between.
- **A key.** An implement or fix waits for a started node in its lock domain that declares a conflicting key to merge onto that branch. The next claim first syncs that merge into each of the node's bases. A start that would close a wait cycle is held; one that forms is named on each hold and gets a decision to defer the file waiter that sets aside the fewest tasks, and its `defer` takes what waits on it along.
- **A decision.** Every question for the owner, from any role, is a decision that blocks only the nodes whose next step changes with its answer; a closing report or a chat carries none. Inside a step, raise it by releasing the step with `--blocked --decision`, as each doer's guide shows; outside one, with `tm decision add "<question>" --option "a|Label" --recommend a --blocks <id> --raised-by <name>`, where an agent passes its own name and a dispatcher or planning session its session name, the name its `tm monitor --session` reads answers under (`TM_SESSION` when `--raised-by` is absent). `--blocks-merge <ids>` holds only those nodes' merges; a block on a node mid-step applies when its step ends. `--findings <node>#<n>,…` with an option's fifth field (`upheld`, `dismissed` or `minor`) rules those findings on its answer. tm opens its own as well. The node waits until `tm decision answer <id> --option a` or `tm decision withdraw <id>`; an answer may carry an effect on every node it blocks: abandon, defer, reopen, investigate, `defer_with_dependents`, `abandon_with_dependents` or drop the edge.
- **A condition.** A state outside the corpus plus a shell command that exits 0 once it holds (`tm task condition add`). A `claim` condition holds every claim; a `merge` condition holds only the merge. tm runs it before the claim and caches the result for `condition_ttl` seconds.

A wait goes to whoever can end it, as tm state. What the holder of a step can finish, it finishes under its lease, with `tm task heartbeat <id> --agent <name> --token <token> -- <command>` for anything long. What only the owner, another node or the world can clear is a release with `--blocked` that names it, with `--decision`, `--depends` or `--needs` and `--command`, and costs the node no failed step.

`tm task get <id> --yaml` prints the stored `status`, the `next_action` a claim would take now (null while the node is mid-step, or has no next step), and the `state` a reader sees, first match wins:

| Display | When |
|:--|:--|
| `WAITING_INVESTIGATE` | `FAILED` with an investigation owed |
| the status itself | an exit, `DONE` or `FAILED`, or an `-ING` status with a live lease |
| `WAITING_MERGE_AGENT` | `MERGING` with a merge job stopped for an agent |
| `STALE` | an `-ING` status whose lease expired or is gone; `tm run sweep` returns it |
| `AWAITING_DECISION` | an edge to an open decision |
| `BLOCKED_BY_TASK` | an unsatisfied edge, or work that must merge first: its migration chain's holder, or a started node declaring one of its files |
| `BLOCKED_BY_CONDITION` | an unmet condition for its next step |
| `BLOCKED_BY_SYNC` | a sync its claim needs is running or waiting |
| `BLOCKED_BY_LEASE` | its next step's files are locked by another lease |
| `IMPLEMENTING` | a container at `READY` with a child already past `READY` |
| `WAITING_REVIEW` | `IMPLEMENTED` with `review` on, or at `FIXED` a sensitive node, one whose fix disputed a blocking finding, or a plan or spec never reviewed |
| `WAITING_FIX` | `REVIEWED` after a rejection it fixes, after a failed merge, or approved with minor findings open (a task once merged) |
| `WAITING_MERGE` | `IMPLEMENTED` with `review` off, `FIXED` on a node that is neither sensitive nor disputing, or `REVIEWED` to be merged |
| `READY` | `READY` |

## Counters and FAILED

Nothing loops. Three counters end every repeated failure at `FAILED`, and a fourth caps the investigations after it:

- **Fix rounds**, `max_fix_rounds.task` ({{max_fix_rounds.task}}) and `max_fix_rounds.container` ({{max_fix_rounds.container}}). A rejection buys one fix, which merges without a re-review unless the node is sensitive or the fix disputed a blocking finding, which any node re-reviews. A sensitive fix whose re-review rejects fails the node: its one investigation is followed by one more fix and re-review, and a second rejection is the owner's. A rejection with `fix` off on a node that merges onto its spec's target fails the node for the owner at once, since no review above it would see that code. The cap is read only when a sensitive node rejects a review claimed from `IMPLEMENTED`.
- **Own-defect merge failures**, `max_merge_attempts` ({{max_merge_attempts}}): a red on the node's own verifications, failures the merged tip adds, or a defect an agent recorded. A conflict, a race or a red target never counts here. A node with `fix` off, a child under a reviewed ancestor included, has no fix to send it to and fails at its first.
- **Failed steps**, `max_step_failures` ({{max_step_failures}}) in a row: a plain release, an expired lease, a merge job an agent left unresolved.
- **Investigations**, `max_investigations` ({{max_investigations}}): investigate steps a node gets in its life; 0 stops tm investigating on its own and leaves the owner's grant.

A node failing with an investigation left and a step to resume at owes an `investigate` step (`tm guide investigate`); completing it puts the node back where its cap stopped it, with its merge and failed-step counts at zero and its fix-round count kept. Any other failure, an investigation that ends without completing included, opens a decision on the node, "investigate, or reopen with your own answer?", carrying the reason and the open findings or `:merge` excerpt, unless the investigation released with a question of its own. That decision is the owner's: its `investigate` option grants one more investigate step, and a custom answer reopens the node (below) with the answer as its note. An investigate step closes only once it changed what its step reads (sections, verifications, models, edges, conditions, siblings), or with `--unchanged "<cause>"`, which spends the investigation and opens that decision with the cause. When a node that others depend on is deferred or abandoned, the topmost set-aside node holds one decision on the dependents of its subtree: drop the edge, defer them or abandon them, the last two taking every node that waits on them. tm withdraws it once the node is back, and the sweep raises it again while a node waits on a set-aside one with none open.

## Repairs

- `tm task reopen <id> --note "<why>"`: `FAILED`, `DEFERRED` or `ABANDONED` back into the cycle, with its fix-round, merge and failed-step counts at zero and its investigation count kept, the note kept in `:reopen`. A `FAILED` node owing a fix (a rejection or a failed merge, not yet on its target) keeps its outcome and resumes at its fix on its own branch; any other reopen clears the outcome and goes to an implementer, branch kept. `--new-branch` starts clean, at an implementer, for either. A `DONE` spec or plan reopens too, to take new children: it goes back to `READY` on its own branch with its target merged in, its merged children stay `DONE`, and it merges again, as one more commit; `--new-branch` sets the old branch aside as `tm/<container-id>@<n>` instead, as it does a repository's branch that holds commits its target lacks, named in `:merge`. An archived spec is unarchived first. Refused while an open decision blocks the node.
- `tm plan move <plan-id> --spec <spec-id>`: the plan and its tasks under another spec, refused when that spec merges onto another branch or is `DONE`. `tm task move <task-id> --plan <plan-id>` moves one task. `tm import --move` moves each unclaimed node the document lists under another parent; without it such an import is refused, naming the move.
- `tm task reset <id> --to IMPLEMENTED --note "<why>"`: a ledgered repair to `READY`, `IMPLEMENTED`, `REVIEWED`, `FIXED` or `DONE` (with `--outcome` for `REVIEWED` and `FIXED`). It is refused on a `FAILED` node (`tm task reopen` is the owner's) and, to `IMPLEMENTED` or `REVIEWED`, on a node already reviewed. A reset to `DONE` is refused unless the branch is already on its target and the node's verifications pass there.
- `tm task defer <id> --note "<why>"` and `tm task abandon <id> --note "<why>"`: from any stable status but `DONE`; the note goes to `:deferral` or `:abandonment`.
- `tm task supersede <old-id> <new-id> --transfer-blocks all`: the old node is `SUPERSEDED` and every dependent points at the new one.

None of these touches a node mid-step. Its step ends when its holder closes or releases it, or when its lease expires and `tm run sweep` returns it; no verb ends another's step.

## Reading

- `tm wave discover --session <id>`: every claimable node with its next step and model; the width is the `dispatch.slots` and `dispatch.max_strong` config keys, which no flag sets; `tm guide dispatch`, §2, has its flags and the other `tm wave` verbs.
- `tm task list --yaml` and `tm task get <id> --yaml` are the compact reads (`--json` is the same data), and `tm task get` takes a plan or spec id too.
- `tm render <id> --view subagent` is a node's full brief (`-r` adds every child) and `tm section get <id> <key>` one section; a reviewer reads neither, only code.
- `tm spec archive <id>` moves a finished spec (`DONE`, `ABANDONED` or `SUPERSEDED`) with its subtree and history into `.taskmanager/archive.db`; `tm spec unarchive <id>` moves it back. tm refuses, naming the blocker, a spec with a node still open, a live lease or running job, or a hot node pointing into it other than by an edge onto a completed one. `archive.automatically_after_hours` (72 unless set, `0` never) archives a spec on its own that long after it finished, at `tm next`, `tm run sweep` and the web's snapshot loop; a spec it cannot move prints one warning and never stops them. An archived id stays taken: `tm spec add` skips it and refuses it as a slug. An archived spec is absent from `next`, `wave`, `search`, the lists, counts and the web unless asked for (`tm spec list --archived`, `tm render <id> --archived`); an edge from a hot node onto it reads as satisfied. `tm export` copies `archive.db` and `tm restore` merges its specs into the destination's, review rounds included, refusing an id that names a different spec there.
- `tm run list --yaml` is every lease, locked file and job in flight; `tm job status <job>` is one job, and `tm job status <job> --wait 540` blocks until it leaves `running` or the seconds pass.
- `tm verify run <id> --ref <ref>` runs the node's checks and exits 1 if one fails.
- `tm audit list --target <id> --yaml` is the newest 50 ledger rows filed under that id, payloads included (`--limit` for more). A section write is filed under `<id>:<key>`, and a decision's answer under the decision's id.
- `tm search <words>` finds nodes by text, or by meaning once `tm index` has run; that sends every node's title and section text to the server `embeddings.base_url` names.
- `tm config list` shows every setting with its effective value and source; `tm config set <key> <value>` changes one.
- `tm decision list --status open` is the owner's queue; `tm decision get <id> --yaml` is one decision with its options.

## Verification

A step proves its own deliverable on its own branch, with its own verifications and the tests its change can break. What breaks only where work meets is tm's to prove on the merged tree, so no step runs another node's verifications or a suite a later stage runs there:

| Stage | The tree it tests | What runs |
|:--|:--|:--|
| implement | the task's branch `tm/<id>` at its last commit | the agent: the task's verifications (`tm verify run <id> --ref tm/<id>`) and the tests its change can break |
| fix | the node's branch at its last commit | the agent: the same, and what each finding names as red |
| a merge onto a container branch | the node's branch merged into `tm/<container-id>` | tm: the node's verifications, then `gates.parent` when set, before the branch moves |
| a merge onto the spec's target | the node's branch merged into the target's tip | tm: the node's verifications, then `gates.main`, and on a red the same gate on the untouched target, before the target moves |
| a sync | a container branch with the branch it merges onto merged in | tm: `gates.parent` alone, when set and not an own-target sync |

A plan's or spec's verifications are those of every task under it; no merge runs one stored on the container itself.

`tm verify run` reads `file_exists` and `file_absent` from a ref of the node's `target_repo`, never a working tree, and runs every `test_command` from the project root, or with `tree: true` (`tm verify add --tree`) in a detached worktree of `target_repo` at the ref, the ref exported as `TM_VERIFY_REF`. A `test_command` running past `verify_timeout` ({{verify_timeout}}) seconds is killed with all it started and fails; inside a merge a timeout stops the job for an agent, not failing the row. Rows run `verify_jobs` ({{verify_jobs}}) at a time, and a node's whole set within `verify_budget` ({{verify_budget}}) seconds, a container's own rows and the tasks whose code it carries being one set: a row running when the budget is spent is killed and one not yet started is not run, both timed out and, in a merge, stopping the job as `verify timeout`. Neither exceeds 600 seconds; `verify_timeout` stays within `verify_budget`. A row that passed on a tree is not rerun at a commit with that tree, and identical rows in one run run once, the others reporting `shared with #<id>`; a result line carries its seconds, or `cached` and the reused run's. With no `--ref`, it reads each task at its own branch `tm/<id>` until the node merges there, then at the branch its spec merges onto (`<remote>/<branch>`, where it pushes), or at the default branch while that one does not exist yet, and a row failing where neither resolves names both; `--ref tm/<id>` reads the node's own branch. A merge runs the node's verifications once on the merge tree, with `--ref` set to that commit, so a `test_command` reads `"${TM_VERIFY_REF:-origin/main}"`, never a branch; tm refuses a `test_command` naming `origin/main` on a node that merges elsewhere.

`No verifications to run` exits 2: nothing was checked, and that is not a pass. A merge with nothing to verify merges and says so in `:merge`.

## Writing

Add new work with `tm import` (an import that names an unknown id, breaks a flag rule or closes a cycle writes nothing and exits 1). Change a node with `tm task update`, `tm section set`, `tm verify add`, `tm task depends` and `tm task condition add`. `tm export <dir>` writes the whole database as sorted text for version control.

## Messages you will meet

| Message | Exit | What to do |
|:--|:--|:--|
| `Invalid value: no .taskmanager at <dir>: pass -C or set TM_ROOT; the owner runs tm init there` | 2 | you are outside the project; pass `-C <project root>` or set `TM_ROOT`, and report an estate that does not exist |
| `this directory holds a pre-lifecycle estate: the owner moves it with tm init --archive ...; stop and report` | 1 | the estate predates this version, and moving it is the owner's; stop and report |
| `state.db lacks the state steps <steps>; run tm db migrate, which copies it to <backup> ... then run this command again`, or `state.db is schema <n>; ...` | 1 | run `tm db migrate` yourself, then run the refused command again; your lease and token are kept |
| `state.db was not migrated: job <id> (<kind> of <node>, pid <pid>) is still running ... Run tm db migrate again once it ends` | 1 | a job is still running; run `tm db migrate` again once it ends |
| `state.db took the state steps <steps> after this tm process opened it: restart it with the installed tm` | 1 | this process started before a migration; start it again with the installed tm |
| `state.db is locked by another writer past db.busy_timeout; nothing was written, retry` | 75 | another command held the write lock for `db.busy_timeout` ({{db.busy_timeout}} s); nothing was written: run it again, and report it when it repeats |
| `action: blocked` with a `reason` | 3 | nothing was claimed; the reason names the edge, decision, condition, sync or lease |
| `import refused, nothing written: <file>: unknown ids [...]` | 1 | the document depends on ids that do not exist yet |
| a refusal naming a field and a fix | 1 | a flag rule or the cycle check refused the write; nothing was written |
