---
description: Open or export the interactive TaskManager visualizer DAG and dashboard.
argument-hint: "[open | export [output-file]]"
---

Show the board: Now, Decisions, Specs, Map, Stats and Timeline, with an item panel for the selected node or decision. Neither form changes anything in the database.

- `$ARGUMENTS` starts with `export`: write a standalone HTML file and report its path.
  `tm web export -o <output-file>` — the output path is an option, not a positional argument, and
  defaults to `spec-dashboard.html` in the current directory. Prefer this form: it needs no server.
- otherwise: `tm web --port 6701` serves the live dashboard and opens a browser (`--no-open`
  suppresses that, `-C <project root>` picks the project). It **blocks the shell until stopped** and
  auto-switches to the next free port when 6701 is taken, printing the URL it settled on. To keep
  the terminal, use `tm web --bg --no-open`: it serves from a detached process and prints the URL
  and pid. `tm web stop` ends that server even when another session started it, so run it only on
  a server this session started, when you are done with it.

For a state you want to read rather than look at, no server is needed:
`tm task list --yaml`, `tm run list --yaml`, `tm decision list --status open`.
