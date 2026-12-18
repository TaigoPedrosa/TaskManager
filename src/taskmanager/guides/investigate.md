# Investigating a failed node

For the agent that finds out why a node reached `FAILED` and changes what made it fail, after `tm task start` claimed its `investigate` step.

## 1. The claim

A dispatcher's workflow claims the step for you and says so in the prompt: never run `tm task start` yourself. The step runs in the estate root with no worktree, and its lease lasts {{lease_ttl.investigate}} seconds; `tm task heartbeat <node-id> --agent <name> --token <token>` renews it. A long command runs as `tm task heartbeat <node-id> --agent <name> --token <token> --detach -- <command>`, a job read with `tm job status <job> --wait <seconds>`.

## 2. Read

```
tm task get <node-id> --yaml
tm finding list <node-id>
tm note list <node-id>
tm audit list --target <node-id>
tm render <node-id> --view subagent
```

`tm task get` names the status, outcome and caps spent; `tm finding list` and `tm note list` carry what earlier steps recorded; `tm audit list --target <node-id>` is the ledger, which says why it failed; `tm render` is the brief the failed steps worked from. Read the failed code from the node's branch with `git -C <repo> show tm/<node-id>:<path>` and its diff with `git -C <repo> diff <base>...tm/<node-id>`, and read what a verification runs from `tm verify list <node-id>`. Run no check that writes to the estate. A node is `DONE` only once its merge job (`merge-ref`, `checks`, `merge`) moved the target.

## 3. Change what made it fail

The node resumes where its cap stopped it, and an owner-granted investigation runs as the first did and resumes where a reopen puts the node. A close that does not split the node is refused until its sections, verifications, models, edges, conditions or siblings changed since the claim. Only these four changes are yours:

- Correct the brief or the acceptance: `tm section set <node-id> <key> --file <path>`, after `tm section get` of the same key. An acceptance line that changes takes the verification that checks it with it, as `tm guide plan` §7 describes.
- Add a task under the node's parent, as `tm guide plan` §7 describes.
- Widen the models: `tm task update <node-id> --models <tiers>`. The first tier implements and the last that `models.strong` does not list fixes, so put the tier the resumed step needs there.
- Split the node: `tm task complete <node-id> --agent <name> --token <token> --superseded-by <ids>` closes the step and supersedes the node in one write. The ids must exist before it, and every dependent moves to the first id only, so add an edge from each dependent to the others with `tm task depends`.

On a spec or a plan, add and split no children: hand it back (§5).

## 4. Record and close

One note per fact names the cause and each change you made:

```
tm note add <node-id> --agent <name> --token <token> "<cause; each change>"
```

Then close the step; the node resumes the step its cap stopped:

```
tm task complete <node-id> --agent <name> --token <token>
```

## 5. Hand it back

A cause none of the four changes reaches belongs to the owner. With nothing to change, close naming the cause, which the owner's failed decision quotes:

```
tm task complete <node-id> --agent <name> --token <token> --unchanged "<cause>"
```

With a question of your own, release the step with it, each option carrying the effect its pick has on the node. `investigate` grants another investigation and `reopen` puts the node back:

```
tm task release <node-id> --agent <name> --token <token> --blocked --decision "<question>" --option "a|Investigate it again|why|investigate" --option "b|Put it back with the answer as its note|why|reopen" --recommend b
```

A question with quotes or newlines goes in a file: `tm task release <node-id> --agent <name> --token <token> --blocked --decision-file <path> --option "a|Investigate it again|why|investigate" --option "b|Put it back with the answer as its note|why|reopen" --recommend b`.

Releasing an investigation with an edge does not hold the node for it: with no resume point the node ends `FAILED` and the owner's decision opens. Use these only when the edge is the whole answer, and say so in a note:

```
tm task release <node-id> --agent <name> --token <token> --blocked --depends <other-id>
tm task release <node-id> --agent <name> --token <token> --blocked --needs "<what must hold>" --command "<a command that exits 0 once it holds>"
```

`tm task release <node-id> --agent <name> --token <token>` alone is a failed step counted towards `FAILED`: use it only when you cannot go on, and say why in a note.

## Never

- Never edit code, in any checkout.
- Never drop or weaken an acceptance line or a ruling, and never abandon or defer the node: those are the owner's.
- Never end your turn with the step open: close it, or release it naming why.
