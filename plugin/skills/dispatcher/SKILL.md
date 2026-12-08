---
name: dispatcher
description: Use when planning a wave, dispatching a subagent, routing a task to a model, ordering review, fixes or a merge across a plan's work, or writing new specs, plans and tasks into TaskManager. Run `tm guide dispatch` before the first dispatch of the session.
---

# Dispatching with TaskManager

`tm` holds the specs, plans and tasks, decides the next step of each, locks the files a claim covers, lands finished work and records every state change. It is the only record of what is planned, claimed, built and finished — there is no second tracker, and nothing it can answer is written down anywhere else.

Install `tm` and this plugin together through `install.sh`, as the `taskmanager` skill says. When `tm` is not on PATH, say so and stop; run nothing in its place.

`tm guide` prints the instructions on demand.

## Read the topic for what you are doing

```
tm guide            # the topics, each with one line
tm guide <topic>    # the built-in guidance, then this project's addendum
```

| Doing | Topic |
|:--|:--|
| running waves, routing models, holding landings, handling failures | `tm guide dispatch` |
| authoring new specs, plans and tasks, or amending landed ones | `tm guide plan` |
| turning a ticket, an outside request or a defect report against landed work into nodes | `tm guide intake` |
| first contact with `tm`, or a command you have not met | `tm guide overview` |

Run `tm guide dispatch` before the first dispatch of the session. It names the arguments, the tick, how an answer is bound and which changes are weighed; the project's conventions come with it.

The subagents you dispatch read `tm guide implement`, `review`, `fix` or `merge` themselves. Do not carry their guidance into the prompt.

A brief forwards the claim's `codegraph:` lines to its agent, which reads `tm guide codegraph`.

## Dispatch through the `tm-wave` workflow

Run the plugin's `tm-wave` workflow with the `Workflow` tool, by name, `Workflow({name: 'taskmanager:tm-wave', args: {session, ...}})`, or by `scriptPath`, the plugin's `workflows/tm-wave.js`. Chaining one-off `Agent` calls by hand makes the session the scheduler, the job the workflow exists to do.

A wave is the item-steps running together at the estate's width, a property of the scheduling and not of a spec or of one workflow run: one wave can take several runs, since a run holds at most min(16, CPUs - 2) agents, and waves overlap under continuous dispatch. `tm guide dispatch` has the width, the tier caps and a run's batch cap.

If the harness demands a permission for the workflow that the session cannot grant itself, raise the decision and run no step by hand.
