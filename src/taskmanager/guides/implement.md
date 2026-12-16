# Implementing a task

For the agent holding a task's `implement` step, which is done when every acceptance line holds, every verification the task's merge runs passes at its branch's last commit, and `tm task complete` has moved the task to `IMPLEMENTED`.

## 1. The claim

A dispatcher's workflow usually claims the step for you and its prompt carries the claim: skip to §2, and never run `tm task start` yourself. On your own, claim it:

```
tm task start <task-id> --agent <name> --session <id> --worktree-dir <dir> --yaml
```

```yaml
action: implement
model: sonnet
branch: tm/<task-id>
base: main
remotes: {backend: null}
worktree: <dir>/backend-<task-id>
sparse: {}
token: <token>
```

All the work happens in `worktree`, on `branch`, which was cut from `base`, the branch the task merges onto. `<name>` and `token` name this claim: every verb that renews, records under or ends the step takes `--agent <name> --token <token>`, and tm refuses the token of an earlier claim of the same task. A verb that ends the step, records under it or renews its lease refuses a call without both flags, and every command that passes that check also renews the lease. Until the step ends, the claim locks every key in the task's `declared_files` (exclusive) and `shared_files` (shared, adding children only), in the task's domain: the branch its edits merge onto, so a hold lasts until the holder merges there. `uncommitted:` appears only when the worktree handed over holds changes a dead run left, naming their paths, those of a tree it moved aside to `<path>@<n>` (named in `:merge`) by absolute path; read them before you commit. `action: blocked` exits 3 and claims nothing: report its `reason` and start nothing. Any other `action` is another role's step, with its own guide.

## 2. Read the brief

```
tm render <task-id> --view subagent
```

The brief is the assignment: the task's frontmatter, sections and verifications, under its parent's `context` and `overview`. `tm task get <task-id> --yaml` adds the status, edges, `declared_files` and lease, and `tm section get <task-id> <key>` prints one section.

- No decision appears in the brief. Each one the task waited on is in its `depends_on`; read its answer with `tm decision get <decision-id> --yaml` and build to it as you would to the brief.
- A task reopened to implement carries a `:reopen` note, its open findings (`tm finding list <task-id> --open`) and, on its branch, the earlier work: keep what still holds. tm refuses the close while a finding is open, so answer each as `tm guide fix` §3 does.
- Where the brief contradicts the tree or a third-party artifact (a file it names is missing, an interface already differs, an API orders its output otherwise), check the thing itself. When the answer changes what you build, or the brief leaves two readings open, release on a decision (§7) at once: a note reaches nobody who can decide. A drift that changes nothing you build, such as a moved line, needs nothing.

## 3. Build it

Every read, edit, command and commit happens in the claim's worktree: the project's own checkout holds the same files, so check each path's prefix, not its basename. Leave `.taskmanager/` alone; the CLI is its only writer. Stage the paths you changed by name, so an edit listed in `uncommitted:` is never committed by accident; the codegraph index is excluded from git. You may rewrite the branch until its first review, never after.

Change only what your keys allow. Before you edit anything else, run `tm task declare <task-id> --add <key> --agent <name> --token <token>`, `--add` repeated for each key, exclusive unless the change only adds children, which takes `--shared`; it appends the keys to the lists and locks them, and refuses a key that conflicts with a same-domain holder, naming that holder and its key, and you release on it (§7). That list is the only part of the task you change: its sections, acceptance and verifications are the plan's.

Never push the branch or merge it into another: tm merges it. A claim of a task whose branch already exists merges the base into it first, so the work builds on what merged while it waited, and a conflict goes to a sync agent before your claim. Merge the base into it yourself only when the work needs what merged after your claim (`<remote>/<base>` where the claim's `remotes` names a remote).

A generated file (a built stylesheet, a lockfile, a schema dump) is rebuilt by its generator, never edited: change one of its inputs and rebuild it. A conflict made only of files that `repos.<repo>.generated` names, a glob to its rebuild command, tm rebuilds itself and never hands to you; after a merge you made, rebuild the rest on the merged tree.

The worktree may be sparse: `sparse` in the claim names each repository's cone, and `git sparse-checkout list` run in the worktree prints it. A path outside the cone is not on disk, and `git add` of it exits 1. Before reading or writing there, widen the tree with `git sparse-checkout add <dir>`; never run `git sparse-checkout set` or `git sparse-checkout disable`, which narrow or drop what the claim cut.

## 4. Prove it

Every behaviour the task adds or changes, each acceptance line first, is held by a test that runs the code (calls the function, drives the page, runs the command) and asserts what comes out; a search of the source for a call or a string tests nothing. Write one test per behaviour, never one per line, and see it red for the reason it names before you build on it. It stays red while that behaviour is absent and green once it holds, whatever the hour, the load or the run order. A test that compares an artifact with the generator that made it fails when the generator is missing, since a skip reads as a pass.

```
tm verify run <task-id> --ref tm/<task-id>
```

It runs the task's verifications at the branch's last commit and never reads your worktree, so commit first, and stores each result with the commit it read. Exit 1 names each failed row; exit 2 says the task has none, which no claim of it starts with: a row was removed since, so the step is a release (§7). `tm task complete` runs no row: it refuses unless every row the merge runs has a passing stored result at the branch's last commit, so a result at an older commit counts for nothing and any commit after the run needs a new one. One you cannot turn green is a release (§7), on a decision when the row itself is wrong.

Your branch is yours to prove: its verifications and the tests your change can break. The tree where work meets is tm's, which runs the gate and the verifications on the merged tip when it merges the task, so never run another node's verifications or the whole suite in its place.

## 5. Keep the lease

```
tm task heartbeat <task-id> --agent <name> --token <token>
tm task heartbeat <task-id> --agent <name> --token <token> -- <command>
tm task heartbeat <task-id> --agent <name> --token <token> --detach -- <command>
```

The lease lasts {{lease_ttl.implement}} seconds, the `implement` entry of the `lease_ttl` config key, and only a heartbeat renews it. Renew it between pieces of work. Anything you run that can take minutes, a build, a test run or a queued job, runs as the second form, which renews the lease until the command exits and exits with its code. The third starts the command as a job and prints its id: wait with `tm job status <job> --wait <seconds>` until it leaves `running`, read its output with `tm job log <job>`, and the job renews the lease every 30 seconds meanwhile and stops once the lease is gone. Anything you wait on but do not run is a blocked release (§7). Do not end your turn before a command you started has exited, since no notification resumes a turn that ended.

When tm refuses your token, or stops a wrapped command because the lease lapsed, the task was swept back to `READY` and is no longer yours: edit, commit and record nothing more.

## 6. Record and close

No step reads your final message. A fact the next step on this task needs and no commit or verification carries is one line of a note, which only this task's later briefs show; whatever someone else must act on is a release (§7).

```
tm note add <task-id> --agent <name> --token <token> "<one line>"
tm task complete <task-id> --agent <name> --token <token>
```

Close after the last commit, with every verification green at it. The close also refuses a branch with no commit its target lacks, naming the branch and its tip: the work is committed on `tm/<task-id>` inside the claim's worktree, never in the project's checkout. The task moves to `IMPLEMENTED` and tm chooses what follows, a review or the merge. Leave the worktree in place for a fix round.

## 7. When the step cannot close

Commit what is done and note what the next claim must know, then release, naming what the task waits on. It returns to `READY` with its branch and worktree, claimable once that clears, and no failed step is counted:

- Another node must merge first, or holds a path you need: `tm task release <task-id> --agent <name> --token <token> --blocked --depends <other-id>`.
- Only the owner can answer: `tm task release <task-id> --agent <name> --token <token> --blocked --decision "<question>" --option "a|<label>|<why>" --option "b|<label>|<why>" --recommend a`, with every route you weighed as an option.
- A long or quoted question is read from a file: `tm task release <task-id> --agent <name> --token <token> --blocked --decision-file <path> --option "a|<label>|<why>" --option "b|<label>|<why>" --recommend a`, the question read from that file.
- A state outside tm must hold: `tm task release <task-id> --agent <name> --token <token> --blocked --needs "<what must hold>" --command "<exits 0 once it holds>"`.

With nothing to name, note why and run `tm task release <task-id> --agent <name> --token <token>`: a failed step, as a lapsed lease or a step left open is, and `max_step_failures` ({{max_step_failures}}) failed steps in a row fail the task.
