# Resolving a stopped landing

For the agent handed a landing or a sync that tm stopped because it needs judgement: a conflict, a red it cannot attribute, a refused push, a missing gate, a gate that ran no tests, a locked or missing branch or an error.

## What tm already did

tm lands every node itself, as a job, one repository at a time in the node's landing order:

1. **Already landed?** A branch that is already on its target, or adds nothing to it, skips straight to the verification.
2. **Landing conditions.** An unmet `landing` condition ends the job; the node waits on it.
3. **Build.** A fresh merge worktree cut from the target (the local branch when it is the branch the node's spec lands on and the repository does not push, `<remote>/<target>` when it does, or the container branch), and `git merge --no-ff` of the node's branch with the subject `merge(<node-id>): land <branch> on <target>`. A spec's target that does not exist yet was seeded at the first claim from the remote's branch, else from the repository's `default_branch`.
4. **Gate.** On a container branch: the node's own verifications, then the repository's `parent` gate when one is configured. On the spec's target: the repository's `main` gate, whatever the target is named, and when it is red, the same gate on the untouched target, cached per target commit, to attribute the red. A gate with `rerun` set and 1 to 100 failing ids reruns only those: on the tip first, where each id that passes is flaky (ledgered `gate flaky`) and leaves the set, so an empty set pushes, then on the untouched target in place of its full run, never cached. A tip that ran past its `timeout` runs nothing on the target. A green tip past its `budget` opens a decision for the owner and still pushes; a test over `test_budget` in a file the landing changes reruns alone, and one still over it is the node's own defect. Each run's seconds and tests reach the `:merge` note as `gate tip: <s> s, <n> tests`.
5. **Squash.** A plan or spec lands as one commit: tm commits the gated merge's tree on the target's old head, with the spec's `commit` frontmatter as its subject (a string, or one per repository), else `<spec-id>: <title>`, and `<plan-id>: <plan title>` for a plan, and asserts the tree is the merge's before it moves the target. A conflict you resolved in the merge therefore needs nothing more. The container's own `tm/<node-id>` branch keeps the granular history: a landed container's fix continues its own branch with its target merged in, so the branch stays a descendant of every tip it had and the fix lands as one more squashed commit. A container with a child landed on it names that branch as `backup` in `tm task get --json` and a `backup:` line of the `:merge` note, or, once `tm task reopen --new-branch` sets it aside as `tm/<node-id>@<n>`, the first such name, which holds the first landing's history. The landing writes `squash: <repo> <sha>` to the `:merge` note once the target moved; a review, a reset and a restore read the latest such line per repository. A task's landing is not squashed.
6. **Move the target.** To the spec's target in a repository that pushes (`repos.<repo>.push`): re-read the remote, merge it in again and re-gate if it moved, push `HEAD:<target>`, never force; a target its remote does not have yet is created by this push. In a repository that does not push, the same step is a push into the repository itself, which moves the local target branch and, for one checked out in a clean worktree, its files. To a container branch: a compare-and-swap of the local ref.
7. **Verify.** The node's verifications at the target; a red here is the node's own defect. A `test_command` check runs for at most `verify_timeout` seconds, 60 unless set and at most 600, and one that runs out stops the job for an agent instead, here or at the gate. A node's rows run `verify_jobs` at a time within `verify_budget` seconds; a row that passed on the same commit is reported `cached`, not run.
8. **Complete.** The merge worktree is removed and the node is `COMPLETED`, or `LANDED` when it is a plan or spec with review on: its one review reads what landed.

A sync merges a target into a container branch the same way, under that branch's lock. Either job stops at `needs_agent` only for something a rule cannot settle, and that is the one moment an agent is dispatched:

| Stopped for | What it needs |
|:--|:--|
| `conflict` | resolve the merge in the job's worktree and commit it, then resume |
| `unattributed` | the tip and the untouched target are both red and neither a report nor the gate's `failing_pattern` names the failures, or the tip ran past its `timeout` (`the tip ran past <timeout> s; no base run`), or a rerun did (`the <tip|base> rerun ran past <timeout> s`): read both outputs (`result.tip` and `result.base` keep only the last 4000 characters; the whole output of every red gate run is in the job log `.taskmanager/jobs/<job id>.log`, under a header naming the run and its commit); if the tip adds a failure, record an own defect, and if it adds none, resume with `--push` |
| `push_failed` | three failed tries. A move of the spec's target records each in `result.push_errors` with its command, exit code and stderr: an `ls-remote` with no answer is the network or the remote, a refused `push` a permission, a protection rule or a hook. In a repository that does not push, a refused move is a target checked out with uncommitted changes: report it, and resume once the owner has committed or stashed them. A container branch, moved by a landing or a sync, records none: it moved under each of three compare-and-swaps, so other landings or syncs onto it kept moving it. Report it, resume only once the cause is gone, and never force |
| `no gate` | the repository has no `main` gate, which every landing on a spec's target needs, or the gate the landing reached declares neither `junit` nor `failing_pattern`, so it names no failing test (`result.detail` names the gate): report it; the owner sets it with `tm config set repos.<repo>.gates.main.command "<command>"`, or the gate's `failing_pattern` or `junit` |
| `no tests` | the test gate exited 0 but ran no tests: its test report is missing or holds 0 tests, or its `tests_ran` pattern never matched the output or captured 0. `result.detail` names the report or the pattern, and the count. Report it; the owner fixes the gate, then resume |
| `verify timeout` | a `test_command` check ran past `verify_timeout` seconds, or the node's rows ran past `verify_budget` seconds in all (`not run: verification budget of <n> s spent` names a row that never started). Its clock starts with the command, so a wait for a shared runner's slot inside it counts too, and nothing says the code is wrong. `result.report` names the check. Resume once the runner is free; the owner raises it with `tm config set verify_timeout <seconds>`, and a check that times out again is reported |
| `red` | the container's `parent` gate went red after the target was merged in (its whole output is in the job log `.taskmanager/jobs/<job id>.log`): fix it in the job's worktree, commit, resume |
| `branch_locked` | another landing or sync held the container branch's lock for 120 seconds. `tm job list` shows the holder; resume once it has ended |
| `no branch` | the node's branch does not exist in the repository, so there is nothing to land. Report it: a resume starts over and stops here again until the branch is back |
| `error` | a step raised or the job's process would not launch. `result.error` holds the cause and the job's log the traceback; a resume starts over, so fix the cause first |

A spec's fix landing folds into the spec's one commit when `push` is off and nothing else holds the range: every commit above the first landing's `base_sha` is this spec's own, none is on `<remote>/<target>`, and no branch but the spec's own, its `@<n>` set-asides and `backup/` branches contains one. Before it replaces the target tm keeps its head as `backup/<spec-id>` (`backup/<spec-id>-r<n>` when the name is taken), commits the fold on the first base, asserts the tree is unchanged and moves the target by compare-and-swap, so a target that moved fails the move. When any condition fails, tm skips the fold (deleting the backup branch it set aside if it still points at the head it was cut at, else naming it in the note), lands the fix as its own squash and writes `<repo>: fold skipped, <reason>` to the node's `:merge`; a skip is not a stop and needs no agent.

A gate says how many tests it ran in one of two ways. It writes a test report at the glob its report key names, which tm counts; or it declares `tests_ran`, a regular expression whose one group captures the count from the command's output:

```
tm config set repos.<repo>.gates.main.command "<your test command>"
tm config set repos.<repo>.gates.main.tests_ran "<a pattern whose one group captures the count>"
```

A gate that declares neither is judged by its exit code alone.

After a plan's or spec's move of the spec's target, push or no push, tm runs the repository's `after_land` command in the merge worktree, when one is set, with `{target}`, `{branch}`, `{node}` and `{repo}` filled in. Its exit and output go to the node's `:merge`; the move stands whatever it exits, and a task's landing never runs it. tm calls no git provider itself, so opening a pull or merge request is a hook such as:

```
tm config set repos.<repo>.after_land "gh pr create --base main --head {target} --fill"
tm config set repos.<repo>.after_land "glab mr create --target-branch main --source-branch {target} --fill --yes"
```

## 1. Take the job

A dispatcher's workflow usually hands you the job and says so in the prompt. On your own, claim the stopped node, which hands you the job and its lease:

```
tm task start <node-id> --agent <name> --session <id> --yaml
tm job status <job>
```

The claim prints the lease's `token`; pass it, with your name, to `tm job resume`, which refuses anyone the claim did not hand the job to. The job's `step`, `result`, `repo`, `target` and `worktree` say where it stopped, why, and where the merge in progress is. Run `tm task heartbeat <node-id>` if the work runs long.

## 2. Work in the job's worktree

It is tm's own merge worktree, holding the merge in progress. Resolve there, commit there with an explicit pathspec, and push nothing: tm moves the target when it resumes. Never rebase, never force, and never merge in the project's own checkout or on its local copy of the target.

- The worktree may be sparse (`git sparse-checkout list` prints its cone). A conflict outside the cone is on disk with its markers: resolve it and stage it with `git add --sparse <path>`, since a plain `git add` of it exits 1.
- A generated file (a built stylesheet, a lockfile, a schema dump) is regenerated, never edited or hand-merged: a branch that changes any of its inputs rebuilds it before closing, and a conflict on it is resolved by rebuilding it on the merged tree.

## 3. Resume

```
tm job resume <job> --agent <name> --token <token>
tm job resume <job> --agent <name> --token <token> --own-defect "<the finding, one line>"
tm job resume <job> --agent <name> --token <token> --push
```

- Plain `resume` continues from where the job stopped, gates the tip again and lands it.
- `--own-defect` records that the node's own change is at fault. The node goes back for a fix with your finding in `:merge`, or to `FAILED` when it has no landing attempt left or does not fix its own defects.
- `--push` is for `unattributed` only, after you proved the tip adds no failure the target lacks.

A resume runs on in the background. `tm job status <job> --wait 540` blocks until the job leaves `running` or nine minutes pass, and prints where it went. A job that stops again is handed back: tm parks it, counts the stop against the node, and refuses your next `resume`. On your own, claim the node again with `tm task start`, which hands it to you with a new token; under a workflow, report and stop, and the workflow claims it again.

Append what you found and did to the node's `:merge` section (`tm section get <node-id>:merge > <path>` first — content lands on stdout, header on stderr, so this never captures the header — then `tm section set <node-id>:merge --file <path>`).

## Waiting on something that takes time

| The wait is | Do |
|:--|:--|
| under 10 minutes | a single foreground call to completion: `timeout 540 bash -c 'until <cond>; do sleep 15; done'; echo $?` |
| 10–30 minutes | a Monitor with a filter matching every terminal state, not only success |
| over 30 minutes | leave the job stopped and report what is pending |

A job you leave unresolved counts as a failed step for the node, and its lease returns to the job for the next agent. Never end your turn to wait on a background run "until notified."

## 4. Report

The job, where it stopped, what you changed and in which commit, which resume you ran and what `tm job status <job>` printed after it.

## Never

- Never push, force-push, rebase or reset anything; tm moves the target.
- Never merge into, commit on, or push the project checkout's local copy of a spec's target branch.
- Never set a node `COMPLETED` or resume with `--push` on a red you have not attributed.
- Never review or fix the node's own code while resolving its landing: that is an own defect, recorded with `--own-defect`.
- Never open or edit anything under `.taskmanager/`.
