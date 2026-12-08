---
name: design
description: Use when a tm spec holds a source and open questions and needs a design before any plan, to settle each question as a decision, write the design into the spec's sections and end on an approval decision. Not for writing the plan; that follows the approval.
---

# Designing a spec

This turns a spec that `/taskmanager:init` recorded into an approved design: every question it left open answered, one approach chosen, and the design written into the spec itself. There is no separate design file: the spec's `design` section is the design's home, and the decisions that shaped it stay on the estate.

Hard gate: no plan is written, imported or dispatched before the "approve the design" decision, the one the spec's `design_gate` names, is answered approve. This skill ends at that decision.

Every question for the owner is a decision blocking the spec, raised with `tm decision add` and read back from `tm decision list` and `tm decision get`. A question asked only in the conversation leaves no record and holds nothing: show the owner each decision's question and context, and take the answer from tm, never from the conversation.

YAGNI: every component, contract and check in the design traces to a line of the spec's `source`, to an answered decision, or to a `file:line` under **Code read** that forces it. Anything that traces to none is cut.

## 1. Start

Take the spec id from the call, or the spec `/taskmanager:init` just reported. Read what the design builds on:

```
tm section get <spec-id>:source
tm section get <spec-id>:context
tm section get <spec-id>:design      # present only on a re-run
tm task get <spec-id> --yaml         # awaiting_decisions: the open decisions holding the spec
tm decision list --status open
tm guide plan                        # §1, §4 and §5: what a plan will need from this design
```

When `awaiting_decisions` lists any decision, stop: list each one with its question (`tm decision get <id>`) and tell the owner the design resumes once they are answered. Never design around an open question.

On a re-run, each decision this skill raised earlier is named in the `design` section's **Decisions** list. Read each answer with `tm decision get <id>` and pick up at the first step whose work is not recorded yet.

## 2. Explore

Read the code the work touches before asking anything the code can answer, on the branch the work is cut from, not whatever the checkout holds: read files at the target with `git -C <repo> show <target>:<file>`. When the `codegraph` CLI is on PATH and a repo has no index (`codegraph status <repo>` prints `Not initialized`), run `codegraph init -y <repo>` first, then ask the index; an indexed repo gets `codegraph sync --quiet <repo>` first, since the index is of the checkout, which may sit at another commit than the target. Ask it with `codegraph explore -p <repo> "<what the source asks for>"` and read only the files it points to. Without the CLI, search and read the files directly.

Record every answer the code gives, with its `file:line`, under **Code read** in the `design` section. A question the code answers is never raised as a decision.

Also record:

- **Prior issues.** On brownfield work, the defects, debts and complications already in the code the change touches, each with its `file:line`. Anything security-relevant that is already on the base branch is raised as a decision (step 4): fix it here, or split it into its own spec.
- **Premises checked.** Any premise about production behaviour or data that a choice rests on is checked against real data before it is written down. Record what was queried and what it showed. A premise that cannot be checked is listed as an assumption.

## 3. Scale

Classify the work from what Explore found and say which and why in one line:

- **Bounded**: a change to a flow that already exists in the code.
- **Architectural**: a new subsystem, or a change to an interface others depend on.

When in doubt, take architectural. A flow the code shows to be missing or shared with other callers is architectural, whatever the source calls it. Record the scale as the first line of the `design` section (`Scale: bounded` or `Scale: architectural`, with its reason), written with `tm section set` as in step 6. The owner overrules it through the step 9 decision, whose summary names the scale, never in the conversation: a scale needs no decision of its own, since the owner sees it there with the design it shaped.

## 4. Ask

Raise what only the owner can answer, every independent question together, each a decision blocking the spec, with options and a recommendation. A question whose options depend on another's answer waits for it:

```
tm decision add "<question>" --context-file <path> --option "a|Do X|why" --option "b|Do Y|why" --recommend a --blocks <spec-id>
```

The context file says what the question turns on: the source line or the `file:line` that raised it, and what each option changes in the design. Add each decision id to the **Decisions** list in the `design` section, show the owner each question with its context, and stop.

Read the answers back once `tm decision list --status open` no longer lists them: `tm decision get <id>` prints each. An answer that changes or removes a dependent question is applied before it is raised; raise the questions that remain, until none is left.

## 5. Approaches

For architectural work, set out two or three approaches, each with what it builds, what it costs and what it rules out, and recommend one. Raise them as one decision blocking the spec, one option per approach, in the same way as step 4, and wait for its answer the same way. Bounded work skips this step: it extends the flow that exists.

## 6. Write the design

Write the whole `design` section from a file, following `references/design-sections.md`, which is the skeleton:

```
tm section set <spec-id>:design --file <design-file> --header "## Design"
```

Bounded work gets a few paragraphs under the approach and the test plan and a line under each other heading; architectural work fills every heading. Keep the scale line, **Prior issues**, **Premises checked**, **Code read** and **Decisions** from the earlier steps. Each run rewrites the section whole, in the present tense.

## 7. Self-review

Read the written section back with `tm section get <spec-id>:design` and fix it in place for:

- **Placeholders**: an unfilled `<...>`, "TBD", "to be decided", or a heading with nothing under it.
- **Contradictions**: two parts that disagree, or a part that disagrees with an answered decision or the source.
- **Ambiguity**: a contract a dependent could read two ways; name the shape, field or id scheme exactly.
- **Scope**: a component that traces to no source line and no answered decision is cut; a source line no part covers is either covered or listed under out of scope with the decision that put it there.

A gap only the owner can close goes back to step 4 as a decision, never a guess.

## 8. Independent check

Dispatch one fresh reviewer on Opus or Fable (name the model on the dispatch). Give it the written `design` section, the spec's `source` and `context`, and the code paths listed under **Code read**; give it neither your reasoning nor the conclusions you reached before writing the section. It looks for seam gaps, unchecked premises, contradictions with the code, and prior issues the design missed, and returns a list of defects, one line each. This is one round: write each finding into the design in place, or raise it as a decision (step 4). Then read the section back once more as in step 7.

## 9. Gate

Raise one decision to approve the design, blocking the spec, then write its id into the spec as `design_gate`:

```
tm decision add "Approve the design of <spec-id>?" --context-file <summary> --option "approve|Approve|the plan is written against this design" --option "change|Change it|name what to change; the design is revised and raised again" --recommend approve --blocks <spec-id>
tm import -f <gate-file>
```

`<gate-file>` is `spec: {id: <spec-id>, frontmatter: {design_gate: <decision-id>}}`, a scratch file outside the repo. `tm import` refuses a plan under the spec until that decision is answered `approve`, and a raise after a `change` answer replaces the key with the new decision's id.

The summary leads with the assumptions, the architecture breakdown and the prior issues, then names the scale, the chosen approach and each component in one line: the owner approves those, not only the approach. Report the decision id, and stop. No plan is written before this decision is answered approve; once it is, `/taskmanager:plan` writes the plan as `tm guide plan` describes. An answer of change goes back to step 6 with what it names, and the gate is raised again. Any other answer is not an approval: ask the owner again with the same options. A change of scale goes back to step 3 under the scale it names, so architectural work gets its approaches decision.
