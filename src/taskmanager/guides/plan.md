# Writing a plan

For the session that turns an approved design into plans and tasks, or adds a task later: work cut so that an agent holding only what tm prints for its task can build it, tm can prove it, and as many tasks as possible run at once.

A spec holds the design and merges onto a branch, its **target**; a plan is a branch of work under it; a task is one implementer's change. All three are **nodes**, and a plan or a spec is a **container**. tm moves a node through steps (implement, review, fix, merge), each started by a **claim**. What you write has three readers:

- The task's implementer, and whoever fixes or investigates it later, reads its **brief**, which `tm render <task-id> --view subagent` prints: the task's frontmatter, sections and verifications, and its direct parent's `context` and `overview` sections. It shows no dependency; its `decisions:` give each answered **decision**, a question put to **the owner** (the human who answers them), on the node's or an ancestor's `depends_on`, with the option chosen and the owner's note.
- A reviewer reads the code and never the brief.
- A **merge**, tm merging a node's branch into the branch it merges onto, reads no section: it runs verifications and a **gate**, the repository's `repos.<repo>.gates.main` command at a merge onto the target, whatever that branch is called, and `repos.<repo>.gates.parent`, where set, at any other.

So what must hold is an `acceptance` line in a brief with a **verification**, an entry of the task's `verifications`, that fails without it, and what a task waits on is a record tm evaluates (§2). A sentence in the design, a report or a section the brief does not print reaches none of the three.

The plan is done when `tm import` has accepted it, every verification has failed for want of its deliverable, each repository's gate has passed on the target, every brief reads as a whole assignment and `tm wave discover` offers the first tasks, or, while a decision you raised is open, when everything it does not block is in that state: the session then stays on the monitor (§8) and is done once the answer is written into every node it binds (§7).

## 1. Cut the work into tasks

A task is the smallest change after which its branch is correct and complete on top of the tasks it depends on and nothing else, so that it **stands alone**: a stored value (a field, an enum member, a config key) merges with everything that writes, reads and tests it, however large that makes the task, because a value nothing reads is unproved. A function is correct with no caller, so code that only calls new code is a task that depends on it (§2), and so is a reader in another repository, since a task changes only one.

`declared_files` and `shared_files`, in the task's frontmatter, are together its whole write set: every path it creates, changes, deletes or moves (both names), tests included, each a key as narrow as the file allows: a path, `<path>::<Name>.<Name>` (a Python symbol, or `::<imports>`, `::<module>`), or `<path>#<Heading>#<Heading>` (a Markdown heading, or `#<preamble>`). `declared_files` lists exclusive keys, which may change existing lines; `shared_files` lists shared keys, which only add children (a function, field, import line or sub-heading). A new name takes its own exclusive key plus a shared key on its parent (`a.py::Config` shared, `a.py::Config.retries` exclusive). A claim locks every key; `tm task complete` refuses a change outside them, a migration file aside. Only conflicting keys wait (an exclusive key conflicts with any key in, over or equal to its scope; two shared keys never), only inside one domain, the branch both merge onto, until the holder merges there. Two kinds of path stand apart:

- A file whose name `tm config get repos.<repo>.unlocked_files` lists (manifests such as `pyproject.toml` and `package.json`, and their lockfiles, unless set) needs no entry and no wait; any other manifest is declared.
- A declared path matching `repos.<repo>.migrations` (`**/migrations/**` among them unless set) makes the task a migration writer, so the plan names each migration file. A repository's migration writers run one at a time, each waiting until the one before is on a branch it builds on, which across plans is that whole plan's merge, in the order their edges set: draw an edge wherever one migration's number or parent revision follows another's.

A plan is a branch, `tm/<plan-id>`: its tasks merge onto it and it merges onto the spec's branch, `tm/<spec-id>`, which merges onto the target. A task that depends on a task of another plan waits until that whole plan has merged onto the spec's branch. So tasks that build side by side share a plan, and a second plan is cut only for work that must merge or be reviewed apart.

Two things are not tasks: a question only the owner can settle is a decision (§8), and a fact you can find out is found now, by you, and written into the brief that uses it. Work a task leaves for later is a task of its own whose `depends_on` names the first.

A **contract** is a signature, format or id scheme one task writes and another reads. Its round trip through the real writer and the real reader, like each seam test (the real producer run into the real consumer), boot test (a composition root started) and end-to-end flow in the design's test plan, belongs to a task that depends on every task whose code it runs: the task that joins them, else a task of its own.

Before writing the document, lay out the cuts the work admits (where it admits only one, say why) and state for each what it commits (the tasks, and what each leaves on its branch), what it forecloses (the order work merges in, each contract fixed before any code exists), which tasks wait, and the code that shows each task stands alone. Of the cuts in which every task stands alone, take the one that finishes soonest with every ready task running at once: the one whose longest wait chain holds the least work, each wait on a conflicting same-domain key and a migration writer's turn counting as waits. A task needing another plan's change to the same symbol takes an edge: domains do not hold across plans. Write each plan's cut, the cuts you rejected for it and the reason into that plan's `body`, and the cut into plans into the first plan's `body` alone: `tm render <plan-id> --view full` prints a `body`, and no task's brief shows it.

## 2. Draw the waits

Draw a wait only where the task is wrong without it.

- **An edge**, `depends_on: [<id>]`: the task calls that node's code, or reads a schema or a generated file it produces. Tasks changing one schema or shared table each declare its DDL symbol, shared to add and exclusive to rebuild; for tm's own state, the registry key by step kind. tm holds the task until that code is on a branch it builds on. A container's own `depends_on` holds every node under it, and an edge to a container waits until the whole container has merged. Two tasks that meet only at a contract and run none of each other's code take no edge: each builds against the contract in their plan's `context` (§4), and no task merges a stand-in for another task's code.
- **A decision**: `--blocks` when it is raised (§8), or its id in `depends_on`.
- **A condition**, for a state outside tm that a command can test (an approval, a credential, a tag another repository cuts): `conditions: [{needs, command, stage}]`, where `command` exits 0 once the state holds and `stage` is `claim` (the default: the task does not start) or `merge` (only its merge waits). A state no command can test is a decision.

`priority` (1 to 100, default 50) orders the nodes waiting for the same kind of step when the dispatcher, the session that starts the steps, has fewer free slots than nodes to start: raise it on the task the longest chain waits on.

## 3. Choose where code merges and what reviews it

Place each review and merge by what a miss there costs.

The spec's target is the branch its frontmatter `merge_on` names, else each repository's `repos.<repo>.default_branch`. Three fields route every node to it: `merge` (`parent`, onto the branch of the plan or spec above it, or `spec`, onto the target), `review` (a review follows a task's implement step, or a container's children, before its own merge) and `fix` (the node fixes what that review rejects). Written nowhere, they give the first row:

| Written | Buys | Costs |
|:--|:--|:--|
| Nothing | Each task merges onto its plan's branch, each plan on the spec's branch; one review reads the spec's branch, its fix commits there, and the spec then merges onto its target as one commit per repository. | A defect is found after everything was built on it; until the spec merges, only each task's verifications guard it, and `gates.parent` where the project sets one. |
| `review: true` and `fix: true` on a task | Its own review, and the fix of what it rejects, before the task merges. | Both, before any dependent starts. |
| `sensitive: <area>` in a task's frontmatter, or a declared migration path | The row above, and one re-review of the fix. | The row above, the re-review, and a failed task when it rejects; the spec, and a reviewed plan above the task, get the same re-review of their own fix and fail when it rejects. |
| `review: true` and `fix: true` on a plan | A review of the plan's branch before it merges onto the spec's branch. | A second review of code the spec's review reads again. |
| `merge: spec`, `review: true` and `fix: true` on a task | The task merges onto the target alone, so a task of another plan that depends on it waits on it alone. | Its own review is the only one it gets, since the spec's reads only what merges onto the spec's branch; its merge runs `gates.main`; every task of the spec it depends on merges the same way. |

`<area>` is one of the project's `sensitive_areas` (`tenant`, `rls`, `crypto` and `migration` unless set), or a list of them. tm turns `review` and `fix` on for a node once `sensitive` is set on it or a step's close writes a migration path.

tm takes the third row itself for a declared migration path. Take any other row below the first only after writing into the plan's `body` what a defect in that node costs when only the spec's review finds it and which tasks' waits the row changes. Before the last row, weigh its alternatives: one plan for both tasks, or the whole-plan wait.

`acceptable_models` lists tiers (`light`, `standard`, `strong`), cheapest first: the first implements, the last that `models.strong` does not list fixes a rejected review, and an empty list is the project's `models.default`. Name the cheapest tier that can build the task from its brief; a `strong` entry after it runs a container's third round. The first of a node's frontmatter `review_models` names its review's model; with none, the review of a sensitive node, a plan and a spec runs on `strong`, and any other on the tier that implemented the task. `requires` names what the agent must reach, such as `figma`.

On a container whose tasks touch several repositories, `merge_order` (else the project's `repo_order`) is the order they merge in: a repository that has merged stays merged when a later one fails, so each merges before the ones that consume it. `commit`, in the spec's frontmatter, is the subject of the spec's commit (a string, or a map from repository to subject), else `<spec-id>: <spec title>`.

Settle `merge` and the spec's `merge_on` before the first claim of the node or of any node under it: tm refuses a change to where a node merges once its branch exists, unless that branch was cut from the new target. Add `--new-branch` to `tm task update <id> --merge <value>` or `--set merge_on=<branch>` and tm sets aside as `tm/<id>@<n>` each branch the change moves off its target, so the next claim cuts it from the new one; a node in a step is refused.

## 4. Write each brief

Each task has an `id` (permanent; prefixed with its parent's, as in the worked example), a `title`, a `target_repo` (its repository's directory under the tm root, `.` when the root is the repository; not inherited, and a task without one is held) and `sections`: `objective` (what is true when it is done), `acceptance`, `body` (how, where that is not obvious) and `context` (what the implementer would otherwise go and read). A field this guide does not place in `frontmatter` is a key of the node.

What several tasks share is written once, in their parent's `context`: the stack and how its tests run, each contract with its file, its writer and every reader, and each **ruling**, the owner's answer on what must hold, that binds more than one of them. Tasks that share a contract share a plan; where they cannot, each plan's `context` carries it in the same words. `overview` is a node's own summary, which `tm render <id> --view summary` prints, and holds no contract.

Every `acceptance` line is:

- **A fact about this task's deliverable that a verification can fail on.** Where the fact is behaviour, the task writes a test that fails when the code behind the line is deleted, and a verification runs it; where it is a presence or a removal, a verification reads the ref (§5). A line nothing can fail on is rewritten until something can, or raised as a decision (§8); a line only a test too slow for a verification can fail on stays, under the last rule of §5. A bug fix's first line replays the reported reproduction and expects the corrected result. A screen's line names, for each action, every one of these that applies: what it writes and shows, where focus goes, its keyboard route, what a live update does to a field mid-edit and what a reload keeps. A line that says only how it looks is not one.
- **Closed.** A line that says every, none, unchanged, matches or replaces names each member it covers (each path that writes a guarded value, each caller of a changed shape, each input a matched thing reads, everything a removal leaves without a reader, each state of a screen with the route or fixture that forces it, the whole of what an action must leave unchanged, by its bytes or their hash taken before the action and after it), and each member is proved the same way. A repository file the task must not touch is left out of `declared_files` and takes no line: `tm task complete` refuses a change to it unless `unlocked_files` names it.
- **Read, not assumed.** What a brief says of existing code, or of an artifact the task builds on, is what you read there at the spec's target. A value that can change is named by its source (a config key, a file still under review), never copied.

## 5. Write each verification

tm runs each verification against a git ref of the task's `target_repo`:

| `type` | `target_path` | `expected_pattern` | Passes when |
|:--|:--|:--|:--|
| `test_command` | a label | a shell command | the command exits 0 |
| `file_exists`, `file_absent` | a repo-relative path, which counts as declared | | the ref holds the path, or does not |
| `file_contains` | a repo-relative path, which counts as declared | a regex | some line of the file at the ref matches |
| `codegraph_query` | a search | a regex | the output of `codegraph query --json` for that search matches, on an index tm builds for each new commit |

A `test_command` runs from the tm root with the ref in `TM_VERIFY_REF`; with `tree: true` on its row (`tm verify add --tree`) it runs with its cwd at a detached worktree of `target_repo` at that ref, removed afterwards. Every row that runs code sets `tree: true`, and at a uv project's ref the row runs in the venv tm built for it without syncing, so a row never syncs. A row proving tests ran sets `count_pattern` (a regex; its one group reads the count) and `min_tests` (`tm verify add --count-pattern --min-tests`): it fails below that count, or when none is read.

- **It fails when the behaviour its acceptance lines name breaks, and only then**: it runs the code and asserts what comes out, the same whatever the wall clock and the machine's load; where a line names time or order, the task's `body` names what its test moves instead of waiting (the worked example's clock). Reading the source proves only that something is there, which is all a deliverable with no behaviour has (`file_exists`, `file_contains` for the line an existing file gains, or `codegraph_query`), or that it is gone: `file_absent` for a removed file, and for a removed name a `test_command` that fails when `git grep` finds it at the ref in the task's declared files.
- **It has failed before the work**, for want of what this task alone adds (§6): in a file a task it depends on creates, the command selects this task's tests by name, since that file's absence is the other task's.
- **Every task carries at least one**, and a plan's or spec's own rows run at its merge, in the first repository it merges in, with the tasks whose code it carries under it (`tm verify run <container-id>` runs it, each row labelled by its node); a check of joined behaviour is a row of the task that joins it (§1).
- **It runs at its task's merge and again at the merge of each container its code passes through and of any that merges onto the target**, within `verify_timeout` ({{verify_timeout}} seconds) each time; one that runs out stops that merge. So it names only test files in the task's `declared_files`, never a directory or a glob (a guide or skill test only in a task editing it), runs single-process (no `-n`, `--numprocesses` or `--dist`, no `node --test-concurrency` above 1), sets no `timeout` and no `systemd-run` since tm wraps and times every row, holds no command substitution but `$(mktemp -d)`, and asserts only what holds until the spec merges. The rule skips a quoted heredoc's body only where `cat`, or `python3` taking it as its program, reads it outside any compound command and prints to no file, no descriptor but 1 and 2 and no other command, in a row where no word, quoted text included, names a shell or starts with a path and no command is `source`, `.`, `eval`, `exec`, `command`, `builtin`, or holds a `/` or `$`. A test too slow for `verify_timeout` is left to a gate, its task's verification proving only that the test is there (`file_exists`); where no gate runs it, that is a decision (§8).

## 6. Import it, prove it, read it back

One YAML document, kept outside the repository, holds `spec` (`{id: <spec-id>}` and the keys this plan sets, for a spec already in tm) and `plans`, a list, each with its `tasks`; `{id: <plan-id>, tasks: [...]}` adds tasks to a plan already in tm. On a node that exists, an import changes what the document states (and its display order) and keeps the rest: frontmatter merges key by key and `null` removes a key, a stated section replaces that section, and a stated `verifications` or `conditions` list replaces the whole list. An edge, a section or a node the document no longer states stays: an edge or a section until it is removed in place (§7), a node until `tm task abandon <id> --note "<why>"`. `<session>` below is one name you choose for this session.

```
tm import --format yaml --file <document> --dry-run
tm import --format yaml --file <document>
tm verify run <task-id>
tm render <task-id> --view subagent
tm wave discover --session <session> --spec <spec-id> --lines
```

- `--dry-run` runs every check and writes nothing. `tm import` refuses `kind`, `status`, a step's own keys, and a write over a node not `READY` or changed in tm since its import; it prints `shape <spec-id>: depth <n>; ready per level: <counts>`, counting every wait discovery imposes, and a `crosses plans:` line for each edge into another plan: a depth or a cross-plan wait your cut did not intend is a wrong edge. An `overlap: <task> with <container> (<tasks>; <files>): their edits meet when <node> merges` line names each open task under another plan or spec on the same target sharing a file: they meet at that merge, where a textual conflict goes to the merge agent; a pair that must not meet unordered takes an edge or one owner of the file.
- `tm verify run <task-id>`, for every task: before the task's first claim it reads the spec's target as tm holds it (the local branch, or `<remote>/<target>` where `repos.<repo>.push` is on), or the repository's default branch while that does not exist. A target only the remote holds reads as the default branch, though the first claim cuts the work from the remote's: fetch it and pass `--ref <remote>/<target>`, here and for the gate's tree. tm holds the task's claim until every row has failed on a commit without its work (`unproved: <label> never seen red`; `no verifications` and `no declared_files` hold it too), a row added or replaced later included, proved at the default ref or the branch's base. Any failure counts, so read why: a row that passes, or fails for another reason than the missing deliverable (a mistyped path, a command that cannot run), is rewritten and run again. One that cannot fail there, because the target already does what its line says, proves no deliverable: the task writes the test that guards it and the verification runs that test, red until it exists, or the line goes. Red is half the proof: run one `test_command` of each repository once with a test file the ref already holds and see it pass, so the checkout and the dependencies work before a merge depends on them.
- `tm gate run <repo> --spec <spec-id>`, for each repository a task names, runs its `gates.main` on the spec's target (`--ref <ref>` for another) as a merge does, keeps the run as the merge's baseline, and prints the exit code, tests ran and failing ids. tm holds the spec's first claim (`gate unproved on <repo> <target>`) until a baseline that ran tests sits at a commit the target's head contains: a gate that fails or runs no test is raised now (§8).
- `tm render` prints the brief. Read each as its implementer will: what is only in the design, a sibling's brief or your head is missing.
- `tm wave discover` prints an `N` line for each task it would start, up to the free slots of `dispatch.slots` ({{slots}}), `W <n>` for those ready beyond them, and an `H` line with the reason for each node it holds. A hold your cut did not intend (a wrong edge or condition, a conflicting key, a missing `target_repo`) is fixed in the plan. A wait you drew stands, and so does one on the owner: an open decision and an unmet condition name themselves, and a repository with no `gates.main` gets a decision (§8).

## 7. Change the plan after the import

Until the first claim under the spec, correct the document and import it again; a node not `READY`, or changed in tm since its import, is changed in place.

```
tm task update <id> --set declared_files='["<path>::<Name>", "<path>#<Heading>"]' --set shared_files='["<path>::<Parent>"]' --unset <key>
tm task depends <id> --add <id>,<id> --remove <id>
tm task condition add <id> --needs "<state>" --command "<command>" --stage merge
tm section set <id> <key> --file <path>
tm verify add <id> --type test_command --target <label> --pattern "<command>"
```

`tm task condition remove`, `tm section remove` and `tm verify remove` take one away, by the index, key or id that `tm task get <id> --yaml` and `tm verify list <id>` print. `--set` and `tm section set` replace the whole value: read it first (`tm section get <id> <key>`) and write it back complete, with everything the change overrides gone.

A ruling, a decision's answer included, changes the contract or changes nothing. The answer reaches each node it blocks in its brief's `decisions:`; one that changes what a node must build is also written into that node's acceptance line, or its parent's `context` when it binds several nodes (§4), and the verification of the old line is replaced with one that fails without the new. A node that must not start before then takes a `claim` condition (§2) whose command is `false` until the rewrite is done. A node in a step is rewritten once it ends: tm refuses a write to its acceptance, verifications or review flags while its lease is live, unless the lease's token is passed. A merged task is never claimed again: a new task that depends on it declares the paths it rewrites and carries the new line with its verification, and the merged task's verification of the old line is removed, since it would fail the merge of every container above it.

A task added later, by anyone, is a document that names its plan by `id` and holds the task whole (§1 to §5), imported and proved (§6) before its first claim on the branch it is cut from: `tm verify run <task-id> --ref tm/<plan-id>` once a task of that plan has been claimed, since the spec's target lacks what the plan's tasks merged.

## 8. When the plan cannot be finished

The one exit is a decision, never a guess and never a sentence in a section or a report.

```
tm decision add "<question>" --context "<the evidence, and what each option commits and forecloses>" --recommend <key> --blocks <id>,<id> --raised-by <session> --option "<key>|<label>|<what it commits>"
```

Raise one for what only the owner can supply. A ruling: the design is silent, contradicts itself or contradicts the code you read on what a task must build, or gives a line nothing a verification can fail on. A gate: a repository has none, its gate fails on the target or runs no test (§6), or no gate runs a test too slow for a verification (§5). `--option` is given once for each choice. `--blocks` names only the nodes whose brief changes with the answer (for work no node holds yet, a task written with what is known), and the spec itself only when the answer moves work between tasks: plan, import and prove everything else. While a dispatcher runs, a node it names is offered once the answer is written, so one whose acceptance the answer changes takes the `claim` condition of §7. A gate decision takes no `--blocks`: no brief changes with its answer, and tm itself holds a repository with no `gates.main`. Then run `tm monitor --session <session>`, and the `next:` command each run prints, until a `decision_answer <id>` line names the option: `--raised-by` keeps the answer in this session's monitor whatever spec scope it holds. The answer is a ruling (§7).

## Worked example

Imports as written, with every flag at its default, the first row of §3: the spec merges onto its `merge_on`, `feature/notify`, as one commit in `backend`, reviewed there once and fixed on `standard`, and on `strong` from the third round. With `repos.backend.gates.main` set, `tm wave discover` offers `NOTIFY-EMAIL-SENDER` and `NOTIFY-EMAIL-TEMPLATES` first; `NOTIFY-EMAIL-API` starts once both have merged, and only its merge waits on the approval.

<!-- tm:example -->

```yaml
spec:
  id: NOTIFY
  title: Outbound notifications
  acceptable_models: [standard, strong]
  frontmatter:
    merge_on: feature/notify
    review_models: [strong]
    commit:
      backend: "feat(NOTIFY): send outbound email"

plans:
  - id: NOTIFY-EMAIL
    title: Email channel
    sections:
      context: >-
        `backend` is a Python service whose tests run with `pytest`. SMTP only. The provider
        client is injected, so no test opens a socket.

        Contracts, each read by NOTIFY-EMAIL-API: `send(message)` and
        `Message(to, subject, body)` in `src/notify/email/sender.py`, written by
        NOTIFY-EMAIL-SENDER; `render(template_id, payload)`, which returns `(subject, body)`,
        in `src/notify/email/templates.py`, written by NOTIFY-EMAIL-TEMPLATES.
      body: >-
        Cut: sender, templates and route, one task each, in one plan. Sender and templates share
        no file and meet only at the contracts in `context`, so both are ready at once and the
        route joins them. Rejected: the route in a plan of its own, which waits on this whole
        plan's merge though nothing merges or is reviewed apart.
    tasks:
      - id: NOTIFY-EMAIL-SENDER
        title: SMTP sender with retry
        target_repo: backend
        acceptable_models: [standard]
        frontmatter:
          declared_files: [src/notify/email/sender.py, tests/notify/test_sender.py]
        sections:
          objective: "`send(message)` delivers through the injected SMTP client."
          acceptance: |
            - A message the client accepts is handed to it once.
            - A transient failure is retried three times, then raises `SendFailed`.
            - A permanent failure raises `SendFailed` without a retry.
          body: Take the clock as an argument, so the retry test moves it and never sleeps.
        verifications:
          - type: test_command
            target_path: sender-suite
            tree: true
            expected_pattern: pytest tests/notify/test_sender.py -q

      - id: NOTIFY-EMAIL-TEMPLATES
        title: Template rendering
        target_repo: backend
        acceptable_models: [standard]
        frontmatter:
          declared_files: [src/notify/email/templates.py, tests/notify/test_templates.py]
        sections:
          objective: "`render(template_id, payload)` returns a subject and a body."
          acceptance: |
            - A known template id renders its subject and its body from the payload.
            - An unknown template id raises `UnknownTemplate`.
        verifications:
          - type: test_command
            target_path: templates-suite
            tree: true
            expected_pattern: pytest tests/notify/test_templates.py -q

      - id: NOTIFY-EMAIL-API
        title: POST /notifications/email
        target_repo: backend
        depends_on: [NOTIFY-EMAIL-SENDER, NOTIFY-EMAIL-TEMPLATES]
        acceptable_models: [standard]
        conditions:
          - needs: the provider account is approved for outbound SMTP
            command: test -f /etc/notify/smtp-approved
            stage: merge
        frontmatter:
          declared_files: [src/notify/api/routes.py, tests/notify/test_api.py]
        sections:
          objective: The route renders a template and hands the message to the sender.
          acceptance: |
            - A valid body hands `send` one `Message` holding what `render` returns for it.
            - A body missing `template_id` answers 422.
            - An unknown template id answers 404.
        verifications:
          - type: test_command
            target_path: api-suite
            tree: true
            expected_pattern: pytest tests/notify/test_api.py -q
```
