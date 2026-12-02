# Investigating a failed node

For the agent that finds out why a node reached `FAILED` and changes what made it fail, after `tm task start` claimed its `investigate` step.

## 1. The claim

A dispatcher's workflow claims the step for you and says so in the prompt: never run `tm task start` yourself. The step runs in the estate root with no worktree, and its lease lasts `lease_ttl.investigate` seconds; `tm task heartbeat <node-id>` renews it.

## 2. Read

```
tm task get <node-id> --yaml
tm finding list <node-id>
tm note list <node-id>
tm audit list
tm render <node-id> --view subagent
```

`tm task get` names the status, outcome and the caps spent; `tm finding list` and `tm note list` carry what the earlier steps found and recorded; `tm audit list` is the ledger of what happened to the node and why it failed; `tm render` is the brief the failed steps worked from.

## 3. Change what made it fail

Only these four changes are yours:

- Correct the brief or the acceptance: `tm section set <node-id>:<key> --file <path>`, after `tm section get` of the same key.
- Add a task under the node's parent: `tm task add`.
- Widen the models: `tm task update <node-id> --models <tiers>`.
- Split the node: `tm task complete <node-id> --agent <name> --token <token> --superseded-by <ids>` closes the step and supersedes the node in one write.

On a spec or a plan, add and split no children: hand it back (§5).

## 4. Record and close

One note names the cause and every change you made:

```
tm note add <node-id> --agent <name> --token <token> "<cause; each change>"
```

Then close the step, and the node returns to where its cap stopped it:

```
tm task complete <node-id> --agent <name> --token <token>
```

## 5. Hand it back

A cause none of the four changes reaches belongs to the owner. Release the step with the question:

```
tm task release <node-id> --agent <name> --token <token> --blocked --decision "<question>" --option "a|Do X|why" --option "b|Do Y|why" --recommend a
```

## Never

- Never edit code, in any checkout.
- Never drop or weaken an acceptance line or a ruling, and never abandon or defer the node: those are the owner's.
- Never run the failed step again unchanged.
- Never end your turn with the step open: close it, or release it naming why.
