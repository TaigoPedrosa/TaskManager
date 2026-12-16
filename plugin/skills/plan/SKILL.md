---
name: plan
description: Use when a spec's design is approved and its work must become plans and tasks in tm, sliced, imported with `tm import` and each proved by a verification that fails before the change. Not for designing; that is `/taskmanager:design`, and nothing here runs before its approval.
---

# Planning an approved design

This turns a spec's approved `design` section into plans and tasks inside tm: one import document, checked, imported, and proved, so `tm wave discover` can hand each task to an agent that needs to ask nobody anything.

`tm guide plan` is the authority on the document: its fields, sections, flags, verifications and cut. This skill says when to read which part of it and what to check before the import; where the two seem to differ, the guide wins.

Two hard gates: no plan before the design is approved, and no dispatch before the plan is imported and its verifications are proved to fail. The import document is a scratch file outside the repo and is never committed: the spec, its plans and their sections are the plan's home, and there is no plan file anywhere else.

## 1. Gate

Take the spec id from the call. The spec's `design_gate` names its approval decision, the "approve the design" decision `/taskmanager:design` raised blocking the spec; `tm task get` shows it under `frontmatter`, and `tm decision get` shows the decision's state.

```
tm task get <spec-id> --yaml
tm decision get <decision-id> --yaml
```

Go on only when that decision is `ANSWERED` and its `answer.option` is `approve`; `tm import` refuses the plan otherwise, naming the decision and its state. Otherwise stop and name it: the decision id, its question, and its state (open, answered with another option, or withdrawn). A spec with no `design_gate` has no approval decision: the next stage is `/taskmanager:design`. An answer that asks for changes sends the work back to design; nothing here edits the `design` section.

Also stop while any other decision blocking the spec is open: list each one with its id (`depends_on` in `tm task get`, each question in `tm decision list`).

## 2. Read

Read all of it before writing a line:

- `tm section get <spec-id>`: the `design` section first, then `source` and `context`;
- `tm render <spec-id> --view full`: the plans and tasks the spec already holds; a second run adds to them and changes them in place (`tm guide plan` §7), never slices from scratch;
- `tm decision list` and `tm decision get` for every decision the spec raised: an answer is a ruling the plan carries;
- `tm task get <spec-id> --yaml`: `merge_order` names the repos, `merges_on` the branch every node merges into;
- `tm guide plan`, in full.

Cite the guide's sections in what follows; never restate a rule from it into a section, where it would drift from the guide.

## 3. Slice

Slice the design into plans and tasks, and write them as one import document in a scratch path outside the repo:

```
doc="$(mktemp -d)/plan.yaml"
```

- Before the document is written, weigh the cuts the work admits and record the choice in each plan's `body` (`tm guide plan` §1).
- The document opens with `spec:` holding the spec's `id` and the keys this plan sets (`commit`, `acceptable_models`), and a key it omits keeps the spec's current value.
- A **plan** is a branch (`tm guide plan` §1). Set `merge`, `review`, `fix` and `sensitive` only as `tm guide plan` §3 weighs them; a task that needs none keeps the defaults.
- A **task** is cut by `tm guide plan` §1.
- Every task traces to a line of the `design` or an answered decision. One that traces to neither is out; work the design leaves for later is a task of its own (`tm guide plan` §1). A design silent, or contradicting itself or the code, on what a task must build is a decision (`tm guide plan` §8), never a dropped task or a filled-in guess.
- Waits follow `tm guide plan` §2.
- The design's **Test plan** becomes tasks (`tm guide plan` §1); each task's verification follows §5.
- Each contract the design lists under **Seams and contracts**, and each ruling several tasks share, is written once in the plan's `context` with its file, its writer and every reader (`tm guide plan` §4); where the contract is code both sides import, it is a task the others depend on.
- Acceptance follows `tm guide plan` §4, each line proved by a verification.
- Verifications follow `tm guide plan` §5, with `${TM_VERIFY_REF:-origin/main}` in every `test_command` rather than a branch name. A `test_command` names only test files in its task's `declared_files`, never a directory, a glob or a runner given no test file; it runs single-process (no `-n`, `--numprocesses` or `--dist`, no `node --test-concurrency` above 1), sets no `timeout` or `systemd-run` because tm wraps and times every row, and holds no command substitution but `$(mktemp -d)`; a guide or skill test joins a row only in a task that edits that guide or skill.

## 4. Check the document

Before importing, go through `references/plan-checklist.md` item by item against the document, and fix each miss in the document. Each item names the `tm guide plan` section it comes from; read that section when an item is unclear, never guess. The items that read what `tm import` prints are read in steps 6 and 7.

Then dispatch one fresh reviewer on Opus or Fable (name the model on the dispatch). Give it the document, the spec's `design` section, `source` and `context`, and the answered decisions; give it neither your reasoning nor the conclusions you reached before writing the document. It looks for tasks that trace to no line of the design, design lines no task builds, acceptance lines nothing can fail on, a `declared_files` list that misses a path the task writes, edges that are missing or not needed, and a contract two tasks read two ways, and returns a list of defects, one line each. This is one round: write each finding into the document, or raise it as a decision (`tm guide plan` §8), then read the document once more against the checklist.

## 5. Import

```
tm import --format yaml --file "$doc"
```

`tm import --dry-run` first runs every check and writes nothing. The import is all or nothing: on a refusal, nothing was written, so fix the document where the message points and import it again. Re-importing the same document before any work starts is safe (`tm guide plan` §7); once a task is claimed, amend it in place instead.

## 6. Prove

tm holds a task's claim until each of its verifications has failed on a commit without its work, and the spec's first claim until each repository's main gate has run tests on the target (`tm guide plan` §6); `tm wave discover` prints each hold as an `H` line (`unproved: <label> never seen red`, `no verifications`, `no declared_files`, `gate unproved on <repo> <target>`). Clear the holds instead of proving by hand: run each task's verifications against its merge target, and each repository's gate:

```
tm verify run <task-id>
tm gate run <repo> --spec <spec-id>
```

With no `--ref`, this reads the branch `tm task get <task-id> --yaml` prints as `merges_on`: the local branch, or `<remote>/<branch>` after a fetch where `repos.<repo>.push` is on. A `merges_on` branch tm has not created yet (it creates it on the first claim) reads as the repository's default branch, so a verification fails for its missing deliverable and not for a missing ref; `--ref <ref>` reads any other ref.

Each run must exit 1 with every verification `FAILED` for want of the deliverable, and none failing for another reason (a typo in a path, a command that cannot run). A verification that passes on the target proves nothing and stays held: rewrite it so it checks this task's own deliverable, put it back with `tm verify remove` and `tm verify add` (or fix the document and re-import while nothing is claimed), and run it again. `No verifications to run.` is a miss from step 4: add one.

## 7. Self-review

Read the imported tree as the agents will:

```
tm render <plan-id> --view full
tm render <task-id> --view subagent
```

Check it against the `design`, line by line: every component, contract, failure path and verification step the design names has a task that builds it and an acceptance line that checks it; no task builds what the design leaves out; no brief is missing a section you meant to write; each plan's `body` states the cut it took. Fix each gap in place (`tm guide plan` §7) and prove any changed verification again as in step 6.

## 8. Hand off

Show the spec is dispatchable:

```
tm wave discover --session <session-id> --spec <spec-id> --lines
```

It must offer the first task or tasks. When it offers nothing, read what it prints as held or waiting and fix only the holds the cut did not intend: a wait on the owner stands, and a repository with no main gate gets a decision (`tm guide plan` §6, §8).

Report, in this order:

- the spec id and its target branch;
- each plan with its merge shape, and its tasks with their `depends_on`;
- each task's verification and the `tm verify run` result that proved it fails;
- what the design leaves for later, each as its own node with the `depends_on` it waits on;
- the graph's depth and the tasks ready at each level, as `tm import` prints them, with the waits discovery imposes beyond `depends_on` (a conflicting key, a migration turn); a chain that no conflicting same-domain key or call explains is a defect, fixed before hand-off;
- the next stage: dispatch, with `tm wave discover` naming what starts first.

Never write the plan as a markdown file in the repo, and never export the estate into the repo to keep one: the spec and its nodes are the plan.
