---
name: init
description: Use when starting a piece of work from a source, whether a tracker item, a spec file or document, or the user's own description, to turn it into a tm spec ready for design. Not for preparing a project for tm; that is `tm init`.
---

# Starting a piece of work

This turns a source into a starting position: a spec that holds the source and what it leaves open, the repos involved, the branch the work merges into, and the next step. `tm init` prepares a project for tm; this starts one piece of work in a project that is ready.

In tm the spec is the work's home. Its `source` and `context` sections hold what was asked, its decisions hold what only a person can answer, its `merge_order` names the repos and its `merge_on` the branch the work merges into. tm cuts its own worktree per claim, so nothing here checks a branch out.

Record, do not design. Nothing in this skill picks an approach, a shape or a file to change; that is the next stage's.

## 1. Ready check

Run `tm root` and `tm doctor`. When `tm root` finds no estate, run `tm init` with the user; from an agent shell it asks nothing and writes defaults, with no merge gate. When `tm doctor` exits non-zero, fix each piece it names, by hand where `tm init` cannot, before going on. `tm root` prints the project root every repo below is relative to.

## 2. Source

Read `tm guide intake` first: it says how to read a source and how to split its open questions. Then take the source in the form the user gave it.

- **A reference to an item in a tracker.** Read it through a connector the session has for that tracker: the body, every comment, every resolved thread, and every item and page it links, followed. On a defect, the rule being broken usually lives in a linked page. Count what you read against what the item says it holds. With no connector, raise a `tm decision add` asking for the item and what it links pasted, and stop. Never scrape a page behind a login, and never guess at what you could not read.
- **A file or document.** Read the whole of it, and every document it links that governs the work.
- **The user's own description, given with the call.** Take it as written. Raise each question it leaves open as a decision, as step 3 describes, and record the owner's answers as part of the source once they arrive.

## 3. Record

Create the spec, then write its sections from files. The spec id is permanent: it prefixes every child node and the default commit subject, so take it from the source's own id or a short form of its title, in capitals, digits and `-`.

```
tm spec add --title-file <title-file> --slug <SPEC-ID>
tm section set <spec-id>:source --file <source-file> --header "## Source"
tm section set <spec-id>:context --file <context-file> --header "## Context"
```

- A title, a question or any other text from the source goes into a file and is passed with the command's file option (`--title-file`, `--question-file`, `--context-file`), never typed into the command line, where the shell would run a `$(...)` or a backtick the source carries.
- `source` holds the source verbatim: every word as read, never translated, tidied or summarised, with where it came from on the first line. When the source is a file, also keep the file itself with `tm attach <spec-id> <file> --source <uri> --caption "<what it is>"`.
- `context` follows `references/spec-template.md`: what, why, scope in and out with the source line each comes from, contracts and constraints only as the source states them, and the repos. Where the source is silent, write "not stated in the source". Never fill a gap with a guess.

Then split the open questions:

- **The code answers it.** Read the code, answer it in `context` under its question, and cite `file:line`.
- **Only a person can answer it.** Raise each one, all at once, one question per decision, holding the spec:
  `tm decision add --question-file <path> --context-file <path> --option "a|Do X|why" --option "b|Do Y|why" --recommend a --blocks <spec-id>`

  The decisions hold the questions and their state; `context` does not copy them.

## 4. Repos

Propose the repos the work touches, from what the source names and from a search of the repositories under `tm root`. When the `codegraph` CLI is on PATH and a repo has no index (`codegraph status <repo>` prints `Not initialized`), run `codegraph init -y <repo>` first, then ask the index (`codegraph explore -p <repo> --max-files 5 "<what the source asks for>"`) before reading files. Show the list with the reason for each, and take the user's list over yours.

Validate every repo before any node names it. A repo is a directory under the root that is its own git working tree:

```
git -C <root>/<repo> rev-parse --show-toplevel   # prints <root>/<repo>
tm config get repos.<repo>.remote                # the remote's name, `origin` unless set; null is no remote
git -C <root>/<repo> remote get-url <remote>     # skipped when the remote is null
```

`.` names the root itself when it is the repository. A repo with no remote (`null`) is valid: tm merges into its local branch. A repo with a remote still merges locally unless `repos.<repo>.push` is on; tm never pushes otherwise. A repo that fails a check it owes is reported to the user and left out. `merge_order` lists the repos merged first, in that order; a repo a task names that it omits still merges, after the listed ones, so list every repo the work touches. tm refuses a `merge_order` that names a directory that is not a git working tree. A repo with no `repos.<repo>.gates.main` (`tm config get repos.<repo>.gates.main`) stops every merge; set it with the user as `tm guide overview` describes. tm accepts a gate as set without running it. For a gate that names failures, tm claims nothing under the spec until `tm gate run <repo> --spec <spec-id>` has run it on the branch the spec merges into, so a gate that cannot pass there shows before any task is built: tell the user which command the gate runs and on which branch. Record the validated list as the spec's merge order and in `context`:

```
tm task update <spec-id> --merge-order <repo>,<repo>
```

## 5. Target branch

The branch is costly to change once tasks are claimed on it. Before proposing it, record the routes open (a new work branch, an existing branch, the default branch), what each commits and forecloses, which other work merges there, and the evidence for the one you recommend. Propose the spec's `merge_on`: a work branch named from the source's id or title, such as `feature/<id>-<short-title>` or `fix/<id>-<short-title>` from letters, digits, `.`, `_`, `/` and `-`; tm refuses any other character. Its base is each repo's default branch, freshly fetched:

```
tm config get repos.<repo>.default_branch
git -C <root>/<repo> fetch <remote> <default-branch>
git -C <root>/<repo> ls-remote --heads <remote> <branch>
git -C <root>/<repo> branch --list <branch>
```

`<remote>` is `repos.<repo>.remote`. A repo whose remote is null runs neither `fetch` nor `ls-remote` and is read from its local branches only.

When the branch exists already, locally or on its remote, in any repo, it holds someone's work: show the user, and either merge into it as it is or pick another name. Never move or delete an existing branch, and never check anything out over a dirty tree. Set it on the spec once the user agrees:

```
tm task update <spec-id> --set merge_on=<branch>
```

tm cuts a branch that does not exist yet at the spec's first claim, from the remote's copy of the target when it has one, else from the default branch; nothing here creates it.

## 6. Hand off

Report, in this order:

- the spec id;
- the validated repos;
- the target branch, and whether it exists already;
- every open question verbatim with its decision id, from `tm decision list --status open`, and the ones the code answered with their `file:line`;
- the next stage: `/taskmanager:design <spec-id>`, which stops while any of those decisions is open and resumes once the owner has answered them, then writes the design into the spec.

## Re-running

Re-running on an existing spec adds and never clobbers. Read what is there first with `tm section get <spec-id>`.

- **A missed repo.** Validate it as in step 4, then write the whole list back with `tm task update <spec-id> --merge-order <old>,<new>` and add it to `context`.
- **A changed source.** Re-read it as in step 2. Keep the earlier `source` and add the new reading below it, dated, saying which one governs; re-capture an attached file with `tm attach <spec-id> <file> --source <uri> --replace <asset>`. Update only the `context` lines the change touches, and raise a decision for each new open question. When a design is already approved, the approval was given against the earlier source: raise a decision blocking the spec that asks whether the design stands under the new reading or is revised, naming each `context` line that changed, and report it.
- **The target branch.** Change `merge_on` only when the user asks. Never move or delete an existing branch.
