# Fixing a node

For the agent holding a node's `fix` step, which is done when every open finding on the node is closed by a commit on its branch or disputed with evidence, the verifications its merge runs pass on that branch, and `tm task complete` has moved the node to `FIXED`.

## 1. The claim

Without a claim in your prompt, `tm task start <node-id> --agent <name> --session <id>` prints one; edit only in its worktree, and read a `base` outside `tm/` as `<remote>/<base>` where `remotes` names a remote. A plan or spec is fixed on the branch its review read, before its merge; where its earlier merge moved the target, that branch continues with the target merged in, and `:merge` names the commit continued from. A task's minor findings are fixed after its merge.

A fix waits on conflicting keys as an implement does.

The worktree may be sparse: `git sparse-checkout list` prints the cone `sparse` names. Before touching a path outside it, run `git sparse-checkout add <dir>`; never `set` or `disable`.

## 2. Read the assignment

```
tm render <node-id> --view subagent
tm finding list <node-id> --open --yaml
```

The first prints the brief: what the node must do now, with earlier steps' notes; the second, the findings you answer.

- The brief's `decisions:` lists each answered decision this node or an ancestor waited on; an answer rules as the brief does.
- A `merge`-source finding is a failed merge whose branch, merged into its base (`based on` in your prompt), failed a verification or the repository's gate on this node's account, in any file, or the agent resolving the merge blamed this node's change. The finding names the job log holding the full output; `tm job log <job> --run verify` prints it.
- A finding a re-review reopened looks new here, with the fix that failed it still on the branch: before disputing any finding as no longer reproducing, read `git log <base>..HEAD` and the brief's `investigation:` notes for what was tried.
- A plan or spec fixes, on its own branch, the children's open findings its brief lists and answers each with `tm finding close|dispute <child-id> <n>`.

A task's claim brings its branch up to its base first. A container's fix, when a merge failed or it needs what the base gained, merges the base into the branch, then runs what a merge finding names as red, never the gate, before any change.

## 3. Answer every finding

A fix merges unread, except a sensitive node's, and any node's that disputes a blocking finding, which is re-reviewed on your answers alone: its rejection fails the node, its one investigation is followed by one more fix and re-review, and a second rejection is the owner's. So the branch gains only what the findings, the verifications its merge runs and a test the branch itself turned red need: another defect you see is a note (§5).

- **Close** what holds: fix it, commit, then `tm finding close <node-id> <n> --agent <name> --token <token> --commit <sha>`. tm refuses the tip the finding was filed against or an ancestor of it.
- **Dispute** what the code or the brief refutes, or what no longer reproduces, and leave the code: `tm finding dispute <node-id> <n> --agent <name> --token <token> --evidence "<what was read or run>"`. One `--evidence` holds it all, for a reviewer with no brief: the brief's line or the decision's answer quoted, and for something claimed absent the search and its range.
- **Leave open** what neither the brief nor the code settles, and a break that is real although the code does what the brief orders: that is the owner's decision, unless the brief or a decision in its `decisions:` already rules on it, which you then follow. Answer the rest, then release on it (§6). A finding's `ruling` in `tm finding list` is the owner's: `upheld` stays open and blocking, so fix it; tm refuses to dispute a ruled one.

Every behaviour a fix changes is held by a test that runs the code (reading source text is no test) and that you saw fail for the finding's reason without the fix and pass with it: what a failed merge left red, else one written first. A fix that changes no behaviour (a name, a comment, dead code) needs none. A test or a verification itself changes only when a finding is about it, or it asserts the old state of what the brief or a finding you close changes, and is proved likewise, seen red with its behaviour broken. Replace a verification with `tm verify replace <node-id> <id> --finding <n> --type <type> --target <target> --pattern <pattern> --agent <name> --token <token>` (the id `tm verify list <node-id>` prints).

A fix changes only what its keys allow: declare another before editing with `tm task declare <node-id> --add <key> [--shared] --agent <name> --token <token>`, refused naming its holder (release on it, §6). tm checks a container's fix against its lock set at close.

The claim's `uncommitted:` lists paths an earlier step left changed: commit one only when a finding needs it. Never rewrite, push or merge the branch into another: answers name its commits, and tm merges it.

## 4. Prove it

```
tm verify run <node-id> --ref tm/<node-id>
tm task heartbeat <node-id> --agent <name> --token <token> -- <command>
```

The first runs the node's verifications on the branch's last commit and stores each result with it: `tm task complete` refuses unless every row its merge runs has a passing result at the branch's tip. A `tree: true` row runs in a detached worktree of the ref; any other `test_command` runs from the tm root with the ref only in `TM_VERIFY_REF`. Exit 2 says the node has none. A container's rows are its own and every descendant task's, which its merge and this command both run. Beyond verifications, run the tests the fix can break, never the suite; tm runs the gate before the work leaves the `tm/` branches. A verification, or a test red on the branch and green on its base, that you cannot turn green is a release (§6), never a note.

The claim is a lease that lasts {{lease_ttl.fix}} seconds (`lease_ttl.fix`). Every command here passes `--agent <name> --token <token>`, which tm requires and which renews the lease; the second form extends it while a wrapped build or test runs. `--detach` prints a job id: `tm job status <job> --wait <seconds>` and `tm job log <job>` read it. Never end your turn while a command you started still runs: nothing resumes you.

## 5. Record and close

No step reads your final message: a fact no answer, commit or verification carries is one line in a note, delivered only in this node's later briefs.

```
tm note add <node-id> --agent <name> --token <token> "<one line>"
tm task complete <node-id> --agent <name> --token <token>
```

## 6. When the step cannot close

Commit what is finished, note what the next claim must know, then release the step, naming what it waits on:

- Another node must merge first, or holds a path you need: `tm task release <node-id> --agent <name> --token <token> --blocked --depends <other-id>`.
- Only the owner can decide: `tm task release <node-id> --agent <name> --token <token> --blocked --decision "<question>" --option "a|<label>|<why>" --option "b|<label>|<why>" --recommend a`.
- A question with quotes or newlines goes in a file: `tm task release <node-id> --agent <name> --token <token> --blocked --decision-file <path> --option "a|<label>|<why>" --option "b|<label>|<why>" --recommend a`, the question read from that file.
- A state you do not control must hold: `tm task release <node-id> --agent <name> --token <token> --blocked --needs "<what must hold>" --command "<exits 0 once it holds>"`.

With nothing to name, note why and run `tm task release <node-id> --agent <name> --token <token>` without `--blocked`: that is a failed step, as is a lapsed lease or a step left open, and `max_step_failures` ({{max_step_failures}}) in a row fail the node. Once tm refuses a command or stops a wrapped one because the node is not `FIXING` or holds no live lease of yours, the claim is gone: edit, commit and record nothing more.
