---
description: Claim, inspect, heartbeat, close or release the step you hold on a task.
argument-hint: "[start <task-id> | heartbeat <task-id> | verify <task-id> | complete <task-id> | review <task-id> | resume <job> | release <task-id>]"
---

Run `tm guide implement` (or `review`, `fix`, `merge` for your role) before the first command of a
task: it gives the form of each verb, with its `--agent` and `--token` flags, what each command
refuses and the verb that closes your step.

With no arguments, show every lease, locked file and job in flight: `tm run list --yaml`.

Keep a lease alive across a wait with `tm task heartbeat <task-id> --agent <name> --token <token> -- <command>`;
add `--detach` to run the command as a job, which prints its id for `tm job status <job> --wait <s>`.
Every heartbeat and close names your `--agent` and `--token`.
