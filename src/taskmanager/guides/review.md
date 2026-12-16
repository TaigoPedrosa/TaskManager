# Reviewing a node

For the agent that reads a node's work after `tm task start` claimed its `review`, records its findings on the node, and approves or rejects it.

## 1. The claim

When the workflow's prompt says it claimed the step for you, skip to step 2. On your own:

```
tm task start <node-id> --agent <name> --session <id> --yaml
```

`action: review` sets the node to `REVIEWING` and names the `model` id, the `repos` it touched (several for a plan or spec), its `branch`, `base`, `bases` and `remotes`. It locks nothing and cuts no worktree. Every verb that holds or closes the step passes `--agent <name> --token <token>` back. `action: blocked` (exit 3) claimed nothing.

```
tm task get <node-id> --yaml --fields claimed_from,depends_on
```

`claimed_from` says what this review covers:

- `IMPLEMENTED`: a node's review, of its own branch before it merges: a task's, or for a plan or spec the branch its children merged onto, which tm has synced with its target.
- `FIXED`: the re-review of a fix (`tm guide plan`, §3), except a plan's or spec's first review, after a merge's fix no review preceded, which reads as `IMPLEMENTED` does. A re-review's claim carries `answered_since_verdict: [<n>, …]`, the findings the fix closed or disputed since the last verdict, none of them one the owner ruled since.
- A claim with `ranges` (from `REVIEWED`, or `FIXED` after an approve): a plan's or spec's review of the syncs an agent resolved on its branch after its approve. `ranges` maps each repository it names to those merge commits, each as `<sha>^!`.

The claim carries `decisions:`, each answered decision on this node or an ancestor with its question, the option chosen and the owner's note. Its answer rules what it asked, so a finding that contradicts it is not recorded. `tm decision get <decision-id>` prints one in full.

A claim with `ruled: [{number, ruling, ruled_by}]` lists findings the owner ruled on, by `dismissed`, `minor` or `upheld`. They are not yours to judge again: `tm finding add` at a ruled finding's location and `tm finding reopen` of it are refused naming the decision.

## 2. Check out what you review

You judge the code as it stands. You read neither the node's brief, its notes, the spec, the design nor the plan, so the only `tm` commands you run are those this guide names, and `tm db migrate` when one refuses an older `state.db`. Whether the change meets its acceptance is proven by its verifications, the merge gate and the spec's test plan, not by you.

In each repository the claim's `repos` names, `<base>` is its entry in `bases`, since a container's repositories can merge onto different branches. `<base-ref>` is where that branch is read: `<remote>/<base>` for the spec's target where the repository's entry in `remotes` names a remote, else the local `<base>`; a container branch is always local. A repository the claim does not name is not yours to check out.

Cut a detached worktree of each repository where the workflow's prompt says (on your own, under your session's scratch directory, never inside the project), and remove it before you close the step:

```
git -C <repo> worktree add --no-checkout --detach <scratch>/<repo>-<node-id>-review <state>
git -C <scratch>/<repo>-<node-id>-review sparse-checkout set --cone -- <dirs>
git -C <scratch>/<repo>-<node-id>-review reset --hard -q
git -C <repo> worktree remove <scratch>/<repo>-<node-id>-review
```

`<state>` is `<branch>`, or `<base-ref>` in a repository where `<branch>` does not exist, as for a plan or spec whose children there merged straight onto its target. Run the `sparse-checkout set` line only for a repository the claim's `sparse` names, with that repository's directories as `<dirs>`, and leave it out for every other repository. A path outside the cone is not on disk: read it with `git show <state>:<path>`. Read only: check nothing out in the project's own checkout, edit no file, run no formatter, merge and push nothing.

The range you read, in each worktree:

- **A review**: `git -C <worktree> diff <base-ref>...HEAD`, which is what the merge will put on `<base>`.
- **A plan's or spec's repository without `<branch>`**: name the nodes under this one (`tm task list --plan <node-id> --json` for a plan; `tm plan list --spec <node-id> --json` and `tm task list --spec <node-id> --json` for a spec), then read each merge of every node under it against its first parent: `git -C <worktree> log -p --diff-merges=first-parent -E --grep '^merge[(](<id under it>|...)[)]: (land [^ ]+ on|merge [^ ]+ into) <base>$' HEAD --`. Nothing printed means nothing merged there.
- **A resolved sync**: for each entry of the claim's `ranges`, `git -C <worktree> log -p --remerge-diff '<sha>^!'`, whose diff is what the resolution changed against the conflicted merge. The rest of the branch had its review.
- **A re-review**: the findings the claim's `answered_since_verdict` names, each in `tm finding list <node-id>` with the commit that closed it or the evidence that disputes it, and the fix's own commits within `git -C <worktree> diff <base-ref>...HEAD`. The rest of the range had its review.

A spec review across several repositories is split under its one claim. One reviewer per repository reads that repository's range, records its findings and leaves the step open. Then a seam reviewer reads every repository at its `<state>` with the findings already recorded (`tm finding list <node-id>`), looks for what is true only between repositories (a producer and a consumer that disagree, a field written on one side and read on none), records its own and closes the step. Your prompt says which you are; on your own you are each in turn, the seam last.

## 3. Review the range

Read every hunk line by line, a container's whole range included, then the function around it, and for every line ask what input, state, timing or ordering makes it wrong. Then for each change ask:

- **Behaviour**: what does it do on an empty, null, repeated, out-of-order or boundary input, and on the failure of each call it makes?
- **Trust**: does an id, key or text from outside get checked against the caller's tenant before it reads or writes? Can secrets or personal data reach a log or an error?
- **Seams**: who calls each changed signature, what consumes each changed output, what else writes the same state? A producer nobody calls, a column only ever written as null and two halves that do not join are each a defect.
- **Limits**: does every call that waits have a timeout, every pool a bound and every shutdown a drain?
- **Tests**: a test follows one fact: it runs the code it names, with inputs that tell a right result from a wrong one, and is red while that fact is false and green wherever it is true, whatever the hour, the load or the run order.
- **Removed**: what did each deleted or replaced line enforce, and where does the new code enforce it?
- **Pitfalls**: the known traps of this language, framework and datastore: a paged query sorted on a non-unique key, falsy zero, a mutable default, timezone drift, float equality.

What the diff left without a reader (a file, symbol, field, or a computation whose only consumer it removed) is a defect. So is one in unchanged code the diff makes reachable, marked as reached through the diff, and a UI test that reaches a control another file owns by its implementation rather than by what it shows the user. With the list made, read the range once more for what is not on it.

A claim that something is absent (no caller, no other reader, no test) follows the search that would have found it. Run code only to settle what reading cannot, in your worktree. A test that fails on the range is this node's defect only when it passes at `<base-ref>`; one red there too is not the node's, and the merge gate does not charge it to the node.

A UI node's behaviour is checked by driving it in the running app, reaching each state through the fixtures the code carries for it: the write and its feedback, the focus after it, the keyboard route, a live update mid-edit, a reload. A screenshot shows the look and proves none of them.

## 4. Record the findings

```
tm finding add <node-id> --agent <name> --token <token> --blocking --at "<file>:<symbol>" --breaks "<what breaks>"
tm finding add <node-id> --agent <name> --token <token> --minor --at "<file>:<symbol>" --breaks "<what breaks>"
```

Each prints the finding's number, which the fix answers it by. `--at` names a symbol rather than a line wherever it can; in a review of several repositories `<file>` starts with the repository's name, since the fixer holds one worktree per repository. `--breaks` says in one line what breaks, from what was read: a derived claim is no finding until it is read, and a claim of absence names the search, its path and pattern, and the range it covered.

With `fix` on, every recorded finding buys a fix and a merge, so record a defect only when leaving it costs more than that:

- `--blocking`: merging as it is breaks something: behaviour, a tenant, security or data-loss risk, a seam that does not join, a test this node turned red. A rule of the stack's skill or the profile `CLAUDE.md` is blocking when its break does one of these, with the line cited in `--breaks`.
- `--minor`: merging as it is breaks nothing: dead code, naming, a comment, test tidiness, whatever rule names them. It never holds the merge; with `fix` on, the node merges and then takes one fix for the minor findings left open.
- When in doubt whether merging breaks something, it is blocking.

`tm finding list <node-id>` shows earlier rounds' findings and their answers. One closed whose fix does not hold is opened again with `tm finding reopen <node-id> <n> --agent <name> --token <token>`, never recorded twice. One disputed whose evidence you cannot accept is a disagreement another round will not settle: raise it as a decision (§5) with the finding, the evidence and your reading.

A child with `fix` off merges rejected with its findings open, and the fix of a container answers its own findings and those of its completed children: `tm finding list <child-id> --open` for each node under it, and a child's defect that still holds in your range is recorded here only when that list lacks it.

A question the code cannot answer is a decision, not a finding.

## 5. Close the step

```
tm task review <node-id> --agent <name> --token <token>
tm task review <node-id> --agent <name> --token <token> --approve
tm task review <node-id> --agent <name> --token <token> --reject
tm task review <node-id> --agent <name> --token <token> --approve --clean
tm task review <node-id> --agent <name> --token <token> --clean
```

With no verdict flag the verdict is the one the open findings imply: rejected while a blocking finding is open, approved otherwise. `--reject` or `--approve` states it and is refused when the findings imply the other. `--clean` says you recorded and reopened nothing, as when a finding the owner upheld is the only one still open and the verdict is its rejection. A rejected re-review fails the node: tm investigates it once, the node takes one more fix and re-review, and a second rejection is the owner's. A verdict refused for `--agent` or `--token` means the step is no longer yours: stop and report.

Your lease lasts {{lease_ttl.review}} seconds (`lease_ttl.review`), and recording a finding does not extend it: run `tm task heartbeat <node-id> --agent <name> --token <token>` between parts of the read, a long command you wait on as `tm task heartbeat <node-id> --agent <name> --token <token> -- <command>`, and one that outlasts your turn as the same with `--detach` before `--`, which prints a job id for `tm job status <job> --wait <seconds>` and `tm job log <job>`. What you wait on and do not run is a blocked release, which costs the node no failed step:

- A question only the owner can answer: `tm task release <node-id> --agent <name> --token <token> --blocked --decision "<question>" --option "a|Do X|why" --option "b|Do Y|why" --recommend a`. A finding that turns on "the code doesn't say" or "which of these is correct" is raised this way, never rejected on.
- A question too long to quote safely goes in a file: `tm task release <node-id> --agent <name> --token <token> --blocked --decision-file <path> --option "a|Do X|why" --option "b|Do Y|why" --recommend a`, the question read from that file.
- Another node's merge: `tm task release <node-id> --agent <name> --token <token> --blocked --depends <node-it-waits-on>`.
- A state outside tm: `tm task release <node-id> --agent <name> --token <token> --blocked --needs "<condition>" --command "<check>"`.

`tm task release <node-id> --agent <name> --token <token>` alone is a failed step: it is for a read you cannot finish and nothing names why.

## 6. Report

The findings are the fixer's record and the verdict is tm's; a part of the range you could not read is a decision, never a line in a message. End your turn only once the step is closed or released, every command you started has exited, and every worktree you cut is removed.
