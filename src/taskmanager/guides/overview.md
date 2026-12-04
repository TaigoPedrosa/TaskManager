# How TaskManager works

The task database is the only record of what is planned, claimed, built, landed and finished; read it with `tm`, change it with `tm`, and never open the sqlite files.

Run `tm guide` for the topics and `tm guide <topic>` for the one that matches your role. Each prints the built-in guidance, then this project's own addendum when it has one.

`tm init` creates the estate and, at a terminal, asks for each setting not yet set: the project's `name`, which `tm web` shows in its header and browser tab, the folder's name unless you change it, the repositories in landing order (`repo_order`), each one's default branch as its remote's `HEAD` names it, the worktree directory (`worktree_dir`), each repository's `main` gate, after listing the commands its CI files run, and whether `.taskmanager/` is ignored in `.gitignore` or tracked for sharing. Enter keeps the value shown. A setting already set is not asked again, so re-running `tm init` asks only for what is still missing and changes only what you change; `tm config set <key> <value>` changes a setting already set. It ends with what `tm doctor` reports.

`tm init --yes` asks nothing and keeps every value shown, which leaves a gate unset; with no terminal, nothing is asked. Flags apply either way: `--repo <repo>`, repeatable, sets the whole landing order; `--gate <repo>=<command>`, repeatable, sets a repository's `main` gate; `--worktree-dir <dir>` sets `worktree_dir`; `--name <name>` sets `name`; `--track-estate` or `--ignore-estate` sets the estate choice. `tm init --yes --gate .="<command>"` sets up a project whose tm root is its one repository.

Every repository a task names in `target_repo` needs a `main` gate, the command tm runs on the merged tip before it moves the target; outside `tm init`, `tm config set repos.<repo>.gates.main.command "<command>"` sets one. It gates every landing on a spec's target branch, whatever that branch is named; without one, every such landing stops with `no gate`. A repository is a directory under the tm root with a remote holding its default branch (`repos.<repo>.default_branch`, `main` unless set). When the tm root is the repository itself, its name is `.`. The command runs in tm's merge worktree and may use `{worktree}`, `{node}`, `{repo}` and `{target}`, each replaced shell-quoted; every other brace reaches the shell as written.

A gate is `{command, timeout, budget, test_budget, rerun, failing_pattern, junit, tests_ran}`; only `command` is required, and `timeout` is in seconds, 600 unless set and at most 600. `failing_pattern` is a regular expression matched line by line over the command's full output, whose one group captures a failing test's id, in whatever form the runner prints it. `junit` is a glob of the XML test reports the command writes, each failing `testcase` read as an id: `<file>::<Class>::<name>` when it names its file (the class parts are the `classname` past the file's module path), else `<classname>::<name>`. A gate declaring neither names no failure, so it counts as no gate: discovery holds its repository's nodes, `tm task start` refuses them and a landing reaching it stops with `no gate`, each saying `repos.<repo>.gates.<gate> declares neither junit nor failing_pattern`. When the merged tip is red, the ids decide the landing against the untouched target: a failure the target lacks is the node's own defect, the same failures park the landing until the target goes green, and fewer let it push. `rerun` is a command holding `{failing}`, the path of a file listing ids one per line: with it set and 1 to 100 ids failing, tm reruns them on the tip, drops each that passes there as flaky (the ledger's `gate flaky`), pushes when none is left, and reruns the rest on the target in place of the full run there; without it, the full gate runs on the target. A tip that runs past its `timeout` runs nothing on the target and stops as `unattributed`. `budget` is the seconds a green run may take (180 unless set, at most `timeout`): a green run past it opens one decision for the owner while none of that gate is open, and the landing still pushes. `test_budget` is the seconds one test may take by its report's time (5 unless set, at most `budget`): a test over it in a file the landing changes reruns alone, and one still over it there is the node's own defect. Each run's seconds and test count reach the `:merge` note as `gate tip: <s> s, <n> tests`, and `tm doctor` prints each gate's latest green run against its `budget`, lists a gate that names no failure, and warns when no `.github/workflows/*.yml` `run:` line names the script the main gate runs. `tests_ran` is a regular expression whose one group captures how many tests ran; a green run that ran none, by it or by the reports, stops as `no tests` (`tm guide merge`).

`repos.<repo>.remote` names the remote tm fetches from, `origin` unless set, and the guides write it `<remote>`. Its name is letters, digits, `.`, `_`, `/` and `-`, the characters tm-wave quotes into a git command; tm refuses any other. A remote set there that the repository does not have is refused at the first command that reads it, naming the key; `git -C <repo> remote -v` lists the ones it has. `repos.<repo>.push` (default `false`) decides whether tm pushes. With it off, a landing is local: the spec's target is a local branch, `land_on` or the repository's `default_branch`, a target that exists is used as it is and never fast-forwarded or reset, and one that does not exist yet is cut at the first claim from `<remote>/<target>` when the remote has it, else from `<remote>/<default_branch>` (from the local default branch when `remote` is `null`). A top landing moves that local branch with a push into the repository itself: a target checked out in a clean worktree moves with its files, and one with uncommitted changes stops the landing at `push_failed` until they are committed or stashed. Everything that reads the top reads the local branch: claims, a verification's default ref, a review's `<base-ref>`, the `remotes` a claim prints (null for a repository that does not push). With `push` on, a landing pushes the top to `<remote>` and reads `<remote>/<target>` as before. A repository with `remote` set to `null` (`tm config set repos.<repo>.remote null`) never fetches either: a claim cuts its branch from the local target branch. `after_land` hooks run after a top landing whether it pushed or not. `repos.<repo>.codegraph` (default `true`) set to `false` makes a claim of that repository's worktrees run no codegraph call and print no `codegraph:` line.

`repos.<repo>.sparse` (unset by default) makes the worktrees tm cuts for that repository sparse: a list of cone directories, relative to the repository root, such as `tm config set repos.dados.sparse '["cobertura/{alvo}"]'`; the repository `.` is written `repos...sparse`. Each entry is segments joined by `/`, made of letters, digits, `.`, `_` and `-`, and `{key}` placeholders; an entry with any other character, an empty or `.` or `..` segment is refused, and so is an empty list (`tm config unset repos.<repo>.sparse` returns to a full checkout). A `{key}` is filled from the `key` in the frontmatter of the node being claimed, else of its plan, else of its spec; a list value gives one directory per item, and an entry whose key no node in that chain holds is dropped, the rest still applying. A cone checks out the directories whole, the files at the repository's root, and the files directly inside each parent of a cone directory; with every entry dropped, only the root files. A repository without the key checks out in full. It needs git 2.37 or later. The claim's `sparse` map names each cone (below).

"The owner" in these guides is whoever runs the project: the person who answers its decisions, configures its gates and keeps its guide addendum. The addendum is a section per topic on a spec with the id `guide`, created once with `tm spec add 'Project guide' --slug guide`, then written with `tm section set guide:<topic> --file <path>`; `tm guide <topic>` prints it after the built-in text.

## From a source to dispatch

A piece of work goes through four steps, the last three as skills of the TaskManager plugin:

1. `tm init` prepares the project: the estate, the repositories and their gates.
2. `/taskmanager:init` starts a piece of work, turning its source into a spec: what was asked, the repos, the landing branch, and the open questions as decisions.
3. `/taskmanager:design` settles those decisions and writes the design into the spec's `design` section, ending on an approval decision.
4. `/taskmanager:plan` turns the approved design into plans and tasks with `tm import`, as `tm guide plan` describes, each proved by a verification that fails before the work.

Then dispatch, as `tm guide dispatch` describes.

## The cycle

Every task, plan and spec stores one status: its position in this cycle. Everything else a reader sees (blocked, waiting, stale) is worked out from the graph, the leases and the jobs, and is never stored.

```
READY ──claim──▶ IMPLEMENTING ──complete──▶ IMPLEMENTED
IMPLEMENTED ──claim, a task with review on──▶ REVIEWING ──review──▶ REVIEWED
IMPLEMENTED ──claim, review off──▶ MERGING
IMPLEMENTED ──claim, a plan or spec with review on──▶ MERGING ──landed and verified──▶ LANDED ──claim──▶ REVIEWING
REVIEWING ──approved, claimed from LANDED──▶ COMPLETED, or REVIEWED with minor findings open and fix on
REVIEWED ──claim: approved, or rejected with fix off──▶ MERGING
REVIEWED ──claim: rejected with fix on, a failed landing, or minor findings open on landed code──▶ FIXING ──complete──▶ FIXED
FIXED ──claim, not sensitive, or a fix of minor findings──▶ MERGING
FIXED ──claim, sensitive──▶ REVIEWING
MERGING ──landed and verified──▶ COMPLETED, or REVIEWED with minor findings open and fix on
MERGING ──own defect, attempts left, fix on──▶ REVIEWED, outcome merge_failed
a cap reached, a rejected re-review, or a rejection at LANDED with fix off ──▶ FAILED ──tm investigates the first failure; a later one is the owner's decision──▶ resumed or reopened
set by a verb, from any stable status but COMPLETED: DEFERRED, ABANDONED, SUPERSEDED
```

`tm task start <id> --agent <name> --session <id> --worktree-dir <dir> --yaml` is the only claim. It reads the stored status and the node's flags, decides the next step, takes the lease under `<name>` and prints the step; `--worktree-dir` is where an implement or fix worktree is cut, in place of the estate's `worktree_dir`:

| `action` | Claimed from | Locks the declared files | Closed with |
|:--|:--|:--|:--|
| `implement` | `READY` | yes | `tm task complete <id> --agent <name> --token <token>`, over the lines `tm note add` left |
| `review` | `IMPLEMENTED` for a task, `LANDED` for a plan or spec, `FIXED` for a sensitive node | no | `tm task review <id> --agent <name> --token <token> --approve`, or `--reject`, over the findings `tm finding add` recorded, or `--clean` |
| `fix` | `REVIEWED` | yes | `tm task complete <id> --agent <name> --token <token>`, refused while a finding is open |
| `merge` | `IMPLEMENTED`, `REVIEWED`, `FIXED` | no | nothing: tm lands it as a job, and hands the job to an agent only when it stops |
| `sync` | a container branch behind its base | no | nothing: tm merges it as a job, and hands the job to an agent only when it stops |
| `blocked` | nothing is claimed; exit 3 | | the printed `reason` says what it waits on |

`tm check add` and `tm check list` keep an optional record of a deletion an implement or fix ran; no close reads it.

The printout also names the `model` the step runs on and the `route` it came from, a tier read from the node's `acceptable_models` and `review_models` or from `models.default` and `models.merge` (`tm guide dispatch`, §3), resolved by the harness profile (`--harness <name>`, else the `harness` config key; `tm harness list` shows each profile, `tm harness models <name>` the models its CLI offers, and `harnesses.<name>.models.<tier>` maps a tier); a tier the profile leaves unmapped prints `model: null` with a `model_note`, and the step runs on the harness's default model, the `repos` it touches, the `branch` (for a review claimed from `LANDED`, the target its code landed on), its `base` (the branch its spec lands on, or the container branch it lands on), with `bases` naming it per repository, since a container's repositories can land on different default branches, and `remotes` naming each repository's `repos.<repo>.remote`, null for one that does not push, and `squashes` naming, for a review claimed from `LANDED`, the commit each repository's latest `squash:` line in the node's `:merge` note names (a repository with none is left out), and for `implement` and `fix` the `worktree`, with `worktrees` naming one per repository when a plan or spec spans several. `sparse` maps each repository whose worktree is sparse to the directories of its cone (a repository checked out in full is absent, an empty list means only the files at its root): for `implement`, `fix` and a handed-over job it is read from the tree itself, and for `review` it is the cone the reviewer cuts; it is `{}` when none is sparse. It also prints the claim's `token`. `--agent <name>` on a closing verb is refused unless the live lease is that agent's, and `--token <token>` unless it is that claim's, so a step closes only for whoever holds it, even when a later claim reuses the agent name. A step that cannot go on ends with `tm task release <id> --agent <name> --token <token> --blocked` naming what it now waits on; `tm task release <id> --agent <name> --token <token>` alone ends it as a failed step. `tm task heartbeat <id>` renews the lease, which lasts `lease_ttl.<action>` seconds.

Three flags on every node decide the path through the cycle: `review` (a review follows implement, or for a plan or spec, its landing), `fix` (this node fixes its own rejections; it needs `review`) and `merge` (`spec` to land where its spec lands, or `parent` to land on the branch of the plan or spec above it). Every child takes `merge: parent` by default and lands on the branch of the plan or spec above it; only a parentless node, a spec or a lone imported node, lands on its target. A node with no reviewed ancestor reviews and fixes itself if it is a task or a spec, and a plan does neither unless its document opts in with `review: true`. A child under a reviewed ancestor, the nearest one at any depth, takes `review: false` and `fix: false`, because that ancestor's one review covers what lands on its branch; a sensitive child keeps `review` and `fix` on, and an explicit flag still wins. So a spec reviews once, of its squashed landing, and the tasks and plans under it are not reviewed unless sensitive. A fix lands without a re-review unless the node is sensitive: its `sensitive:` key names an area, or it writes a migration (`tm guide plan`, §2).

## Plans and specs

A plan or spec is a container: it is never implemented itself, and its status follows its children in the same write that moves any of them. Once every counted child (not `DEFERRED`, `ABANDONED` or `SUPERSEDED`) is `COMPLETED`, the container is `IMPLEMENTED`, and from there it lands before any review. With `review` off, the landing completes it. With `review` on it reads `LANDED`: its code is on its target, and its one review, of the landed commit, runs there and reads code only (`tm guide review`). An approval completes it; a rejection's fix continues its own branch with its target merged in, and lands as one more squashed commit, without a second review unless the container is sensitive. A container whose branches hold nothing its base lacks has its code on its target already: it completes at once, or with `review` on reads `LANDED` and still takes its one review.

Every spec lands on a target branch, and so in the end does everything under it. The spec's `land_on` names it: the feature, release or fix branch its work belongs to. tm lands there and stops; taking that branch on to environments and to `main` is the developer's. A spec with no `land_on` lands on `repos.<repo>.default_branch`, `main` unless set. `tm guide plan`, §4, shows how to set each.

Children with `merge: parent` land on the container's branch, `tm/<container-id>`, a local branch in each repository they touch that is never pushed. Their code reaches the spec's target only when the container lands.

A container lands as one squashed commit per repository: tm merges its branch into the target's tip in a worktree and gates that merge as always, then commits the merge's tree on the target's old head, so the target gains one commit and a resolved conflict needs nothing extra. The subject is the spec's `commit` frontmatter (a string, or a map from repository to string), else `<spec-id>: <title>`; a plan's is `<plan-id>: <plan title>`; none carries a body or trailer. The container's `tm/<container-id>` branch keeps every implement, fix and landing merge, and tm never deletes it. A container with a child landed on it shows the branch holding its first landing's history as `backup` in `tm task get --json` and the `:merge` note: `tm/<container-id>`, or the first `tm/<container-id>@<n>` once `tm task reopen --new-branch` has set it aside. The landing writes `squash: <repo> <sha>` to the `:merge` note, and a review, a reset to `LANDED` or `COMPLETED` and a restore read it back. A task landing on its container stays a `--no-ff` merge. A container that touched several repositories lands them one at a time, in its `land_order`.

A spec's fix landing folds into that commit. When `push` is off and the range above the first landing's base holds only this spec's own commits, is on no `<remote>/<target>` and is contained by no branch but the spec's own and its backups, tm sets the target's head aside as `backup/<spec-id>` (`-r<n>` when the name is taken), commits the fix into the one commit and moves the target by compare-and-swap. Otherwise tm skips the fold, deletes the backup branch it set aside if it still points at the head it was cut at, and writes `<repo>: fold skipped, <reason>` to the `:merge` note, naming the branch when it stays; it never rewrites history that is pushed or another branch's. A spec stored with its tasks landing on the target keeps landing that way, with no squash.

## What a node waits on

- **An edge.** `depends_on` points at another node or at a decision. An edge to a node is satisfied once that node's code has landed on a branch this node builds on, a container at `LANDED` included: the dependency itself when both land on the same container, the container above it when it lands there, and so on up to the spec's target. An edge on a container holds every node under it. When a dependency has landed further up than this node's base, the claim first syncs it down into each container branch in between.
- **A decision.** Every question for the owner, from any agent (an implementer, reviewer or fixer included), raised with `tm decision add --raised-by <agent>` (or the step's `release --blocked --decision` when it holds the step) or opened by tm itself; a closing report carries no question. The node waits until it is answered or withdrawn, and an answer may carry an effect on every node it blocks: abandon, defer, reopen, or drop the edge.
- **A condition.** A state outside the corpus plus a shell command that exits 0 once it holds (`tm task condition add`). A `claim` condition holds every claim; a `landing` condition holds only the landing. tm runs it before the claim and caches the result for `condition_ttl` seconds.

`tm task get <id> --yaml` prints the stored `status`, the `next_action` a claim would take now (null while the node is mid-step, or has no next step), and the `state` a reader sees, first match wins:

| Display | When |
|:--|:--|
| the status itself | an exit, `COMPLETED` or `FAILED`, or an `-ING` status with a live lease |
| `WAITING_MERGE_AGENT` | `MERGING` with a landing job stopped for an agent |
| `STALE` | an `-ING` status whose lease expired or is gone; `tm run sweep` returns it |
| `AWAITING_DECISION` | an edge to an open decision |
| `BLOCKED_BY_TASK` | an unsatisfied edge, or work that must land first: its migration chain's holder, or a started node declaring one of its files |
| `BLOCKED_BY_CONDITION` | an unmet condition for its next step |
| `BLOCKED_BY_SYNC` | a sync its claim needs is running or waiting |
| `BLOCKED_BY_LEASE` | its next step's files are locked by another lease |
| `IMPLEMENTING` | a container at `READY` with a child already past `READY` |
| `LANDED` | `LANDED`: its code on its target, its one review owed |
| `WAITING_REVIEW` | a task at `IMPLEMENTED` with `review` on, or a sensitive node at `FIXED` |
| `WAITING_FIX` | `REVIEWED` after a rejection it fixes, after a failed landing, or landed with minor findings open |
| `WAITING_MERGE` | a task at `IMPLEMENTED` with `review` off, a plan or spec at `IMPLEMENTED`, `FIXED` on a node that is not sensitive, or `REVIEWED` to be landed |
| `READY` | `READY` |

## Counters and FAILED

Nothing loops. Three counters end every repeated failure at `FAILED`, and a fourth caps the investigations after it:

- **Fix rounds**, `max_fix_rounds` (2 for a task, 3 for a container). A rejection buys one fix, which lands without a re-review unless the node is sensitive. A sensitive fix whose re-review rejects fails the node, never a second fix, and so does a rejection at `LANDED` with `fix` off, since that code is already on its target. The cap bounds only the sensitive path: a fix past round 1 follows only a `tm task reset` that kept an earlier count.
- **Own-defect landing failures**, `max_merge_attempts` (3): a red on the node's own verifications, failures the merged tip adds, a red verification after landing, or a defect an agent recorded. A conflict, a race or a red target never counts here.
- **Failed steps**, `max_step_failures` (3): a plain release, an expired lease, a landing job an agent left unresolved.
- **Investigations**, `max_investigations` (1): investigate steps a node gets in its life; 0 turns investigation off.

tm investigates a node's first failure: the node owes an `investigate` step (`tm guide investigate`), and on completing it resumes where its cap stopped it. A node that fails again, or whose investigation ends without closing, opens a decision on the node, "abandon, or investigate?", carrying the reason and the open findings or the `:merge` excerpt. The failed decision is the owner's, never a dispatcher's to answer; `investigate` reopens the node with the answer as its note. When a node that others depend on is deferred, abandoned or failed, one decision asks what to do with those dependents: drop the edge, defer them, or abandon them.

## Repairs

- `tm task reopen <id> --note "<why>"`: `FAILED`, `DEFERRED` or `ABANDONED` back into the cycle, counters cleared, the note kept in `:reopen`. A `FAILED` node owing a fix (a rejection or a failed landing, not yet on its target) keeps its outcome and resumes at its fix on its own branch; any other reopen clears the outcome and goes to an implementer, with the branch kept. `--new-branch` starts clean instead, at an implementer, for either. A `COMPLETED` spec or plan reopens too, to take new children: it goes back to `READY` on its own branch with its target merged in, its landed children stay `COMPLETED`, and it lands again, as one more commit, once the new ones have; `--new-branch` sets the old one aside as `tm/<container-id>@<n>` instead. A repository whose branch holds commits its target lacks has that branch set aside the same way, named in `:merge`. An archived spec is unarchived first. Refused while an open decision blocks the node.
- `tm plan move <plan-id> --spec <spec-id>`: the plan and its tasks under another spec, refused when that spec lands on another branch or is `COMPLETED`. `tm task move <task-id> --plan <plan-id>` moves one task. An import never moves a node: one naming a stored node under another parent is refused, naming the move.
- `tm task reset <id> --to IMPLEMENTED --note "<why>"`: a ledgered repair to `READY`, `IMPLEMENTED`, `REVIEWED`, `FIXED`, `LANDED` or `COMPLETED` (with `--outcome` for `REVIEWED` and `FIXED`). A reset to `LANDED` or `COMPLETED` is refused unless the branch is already on its target and the node's verifications pass there.
- `tm task defer <id> --note "<why>"` and `tm task abandon <id> --note "<why>"`: from any stable status but `COMPLETED`; the note goes to `:deferral` or `:abandonment`.
- `tm task supersede <old-id> <new-id> --transfer-blocks all`: the old node is `SUPERSEDED` and every dependent points at the new one.

None of these touches a node mid-step: wait for the step to end, or stop it.

## Reading

- `tm wave discover --session <id>`: every claimable node with its next action and model, a JSON line then a `__CHECK` line. The width is the `dispatch.slots` and `dispatch.max_strong` config keys, set with `tm config set`; no flag sets it. `--hold-merge <node-id>`, repeatable, passes over that node's merge step and lists it under `held`, so a held landing takes no slot. `tm wave discover --session <id> --lines` prints quote-free `N`, `H` and `W` lines instead of JSON. `--reserve <run>` holds each chosen id for the session until its claim or 600 s, so no other discovery chooses it, and replaces what an earlier attempt of `<run>` reserved; `tm wave unreserve --session <id> <node-id>…` frees ids the session will not claim.
- `tm task list --yaml` and `tm task get <id> --yaml` are the compact reads (`--json` is the same data); `tm task get` accepts a plan or spec id too.
- `tm render <id> --view subagent` is a node's full brief; `--recursive` (`-r`) adds every child. `tm section get <id>:<key>` reads one section. A reviewer reads neither: it reads code only.
- `tm spec archive <id>` moves a finished spec (`COMPLETED`, `ABANDONED` or `SUPERSEDED`) with its subtree and history into `.taskmanager/archive.db`; `tm spec unarchive <id>` moves it back. tm refuses, naming the blocker, a spec with a node still open, a live lease or running job, or a hot node pointing into it other than by an edge onto a completed node. `archive.automatically_after_hours` (72 unless set, `0` never) archives a spec on its own that long after it finished; the check runs at `tm next`, `tm run sweep` and the web's snapshot loop, and a spec it cannot move prints one warning and never stops them. An id held in the archive stays taken: `tm spec add` skips it, and refuses it as a slug, naming `tm spec unarchive <id>`. An archived spec is absent from `next`, `wave`, `search`, the lists, counts and the web unless asked for: `tm spec list --archived` and `tm render <id> --archived` read it. An edge from a hot node onto an archived one reads as satisfied. `tm export` copies `archive.db` into the export and `tm restore` merges its specs into the destination's archive, review rounds included, and refuses an id that names a different spec there.
- `tm run list --yaml` is every lease, locked file and job in flight; `tm job status <job>` is one job, and `tm job status <job> --wait 540` blocks until it leaves `running` or the seconds pass.
- `tm verify run <id> --ref <ref>` runs the node's checks and exits 1 if one fails.
- `tm audit list --target <id>` is the event log of everything done to a node.
- `tm search <words>` finds nodes by text, or by meaning once `tm index` has run.
- `tm config list` shows every setting with its effective value and source; `tm config set <key> <value>` changes one.
- `tm decision list --status open` is the owner's queue; `tm decision get <id> --yaml` is one decision with its options.

## Search

`tm search <words>` matches titles and section text, and prints each hit with its matched words in `**bold**`. Searching by meaning, `--mode semantic` or `--mode hybrid` for both, needs an embedding provider: `tm config set embeddings.provider local` embeds on this machine, and `openai` calls the OpenAI API with the key in the variable `embeddings.api_key_env` names (`TASKMANAGER_OPENAI_API_KEY` unless set). The config file travels with the estate, so the key leaves the machine only on these terms: the variable's name starts with `TASKMANAGER_`; the server is `https`, or on `localhost`; and the server is `api.openai.com`, on `localhost`, or the URL your own environment gives in `TASKMANAGER_OPENAI_BASE_URL` (an `embeddings.base_url` that only the config file names gets no key, and a `tm index` or `tm search` that would send one refuses saying so). The title and section text of every node go to the server `embeddings.base_url` names, whatever the key. Then `tm index` embeds every node, and a later run embeds only what changed. The default `--mode auto` is `hybrid` once an index exists, and `fts` before.

## Verification

`tm verify run` reads `file_exists` and `file_absent` from a ref of the node's `target_repo`, never a working tree, and runs every `test_command` from the project root with that ref exported as `TM_VERIFY_REF`. A `test_command` still running after `verify_timeout` seconds (60 unless set, at most 600) is killed, with everything it started, and fails. Rows run `verify_jobs` at a time (2 unless set, at most 8) and a node's whole set within `verify_budget` seconds (300 unless set, from `verify_timeout` to 600): a row running when the budget is spent is killed and a row not yet started is not run, both counting as timed out. A row that passed on a commit is not run again on it, and each result line carries its seconds, or `cached` and the seconds of the run it reuses. With no `--ref`, it reads each task at its own branch `tm/<id>` until the node lands there, then at the branch its spec lands on (`<remote>/<branch>`, fetched first, where the repository pushes), or at the repository's default branch while that branch does not exist yet (a spec's `land_on` before its first landing creates it), and a row that fails where neither resolves names both; `--ref tm/<id>` reads the node's own branch, with no fetch. A landing runs the node's verifications with `--ref` set to its target, so a `test_command` reads `"${TM_VERIFY_REF:-origin/main}"` rather than naming a branch; tm refuses a `test_command` that names `origin/main` itself on a node read anywhere else: one landing on its parent, or under a spec whose target is not `main`.

`No verifications to run` exits 2: nothing was checked, and that is not a pass. A landing with nothing to verify lands and says so in `:merge`.

## Writing

Add new work with `tm import` (an import that names an unknown id, breaks a flag rule or closes a cycle writes nothing and exits 1, printing the cycle as a path). Change a node with `tm task update`, `tm section set`, `tm verify add`, `tm task depends` and `tm task condition add`. `tm export <dir>` writes the whole database as sorted text for version control.

A question nobody in the loop can answer is not a reason to stop and ask: release the step with `tm task release <id> --agent <name> --token <token> --blocked --decision "<question>" --option "a|Do X|why" --option "b|Do Y|why" --recommend a`, or, outside a step, `tm decision add "<question>" --option "a|Label" --recommend a --blocks <id>`. `tm decision answer <id> --option a` or `tm decision withdraw <id>` lets the node move again.

## Messages you will meet

| Message | Exit | What to do |
|:--|:--|:--|
| `Invalid value: no .taskmanager at <dir>: pass -C, set TM_ROOT, or run tm init there` | 2 | you are outside the project; pass `-C <project root>` |
| `this directory holds a pre-lifecycle estate: run tm init --archive ...` | 1 | the estate predates this version and the move below has not run; stop and report, never run `tm init` yourself |
| `state.db is schema <n>; run tm db migrate, which copies it to <backup> and then migrates it to schema <N> keeping every lease, then run this command again` | 1 | run `tm db migrate` yourself, then run the refused command again; your lease and token are kept |
| `state.db was not migrated: job <id> (<kind> of <node>, pid <pid>) is still running, and a job whose estate changes schema mid-step stops without recording where it got to. Run tm db migrate again once it ends` | 1 | a land or sync job is still running; run `tm db migrate` again once it ends |
| `state.db moved to schema <n> after this tm process opened it at schema <N>: restart it with the installed tm` | 1 | this process started before a migration; start it again with the installed tm |
| `action: blocked` with a `reason` | 3 | nothing was claimed; the reason names the edge, decision, condition, sync or lease |
| `import refused, nothing written: <file>: unknown ids [...]` | 1 | the document depends on ids that do not exist yet |
| a refusal naming a field and a fix | 1 | a flag rule or the cycle check refused the write; nothing was written |
| `Section '<key>' not found on node '<id>'` | 1 | list the node's sections with `tm section get <id>` |

## Moving an estate to this version

An estate written by 0.2 or earlier is not migrated. It is archived, and only the work still in flight is re-imported. Each step runs on the owner's go-ahead:

1. Stop every dispatcher, and wait until `tm run list --yaml` shows no lease.
2. With the old version still installed, `tm export <export dir>` and commit the export: that snapshot is the archive of record.
3. Author the re-import: `tm import` documents holding only the specs, plans, tasks and open decisions still in flight, each with its sections, verifications, edges, flags, conditions and `requires` in this version's shape. Completed work is not re-imported, and edges to it are dropped, because it has landed on its target. A task whose branch `tm/<id>` already exists resumes on it at its next implement.
4. Install this version of the plugin and of `tm` with `install.sh` (`curl -fsSL https://raw.githubusercontent.com/TaigoPedrosa/TaskManager/main/install.sh | bash`), and replace any copy of the old `tm-wave` script a session keeps.
5. `tm init --archive` moves the old files to `.taskmanager/archive-<timestamp>/` and creates the new estate. Configure each repository's landing gate, `tm config set repos.<repo>.gates.main '{command: <template>, failing_pattern: <regex>, timeout: <seconds>}'`, and the landing order with `tm config set repo_order '[<repo>, ...]'`.
6. `tm import --format yaml -f <document>` for each document; `tm wave discover --session <id>` shows what is claimable, for the owner to check.
7. Write the project's own conventions back into its guide addendum: `tm spec add 'Project guide' --slug guide` once, then `tm section set guide:<topic> --file <path>` for each topic the old estate carried one for.
8. `tm export <export dir>` and commit.
9. Resume dispatching with the new `tm-wave`.
