---
description: Turn a spec's approved design into plans and tasks inside tm, each proved by a verification that fails before the work.
argument-hint: "[<spec-id>]"
---

Follow the `plan` skill with `$ARGUMENTS` as the spec id. With no arguments, take the spec
`/taskmanager:design` last handed off, and raise a `tm decision add` asking which spec when there is none.
