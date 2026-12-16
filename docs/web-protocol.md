# Web protocol

`tm web` serves the visualizer over one FastAPI app (`src/taskmanager/web/app.py`): the page at
`/` and each view path, static assets, the `/ws` subscribe protocol, and a handful of paginated
HTTP reads. This is the contract a client of that server builds against.

## The estate document

`GET /api/estate` returns the whole estate as one document: `{meta, nodes, runs, decisions, merges}`.
`meta` holds `estate` (the project name), `now`, `wave` (the next wave), `total`, `slots` (the
dispatch width the projection assumed), `config` (the settings document's `hash`, a file hash and
never the clock, which moves with any write to `config.yaml` so a client re-reads `/api/config`),
`specs` (spec ids, open ones first) and `hash`. `nodes` is
keyed by id; `runs`, `decisions` and `merges` are lists. Every view of
the page is drawn from it (`src/taskmanager/web/estate.py`).

A decision carries `holds`, the nodes it holds, and `merge`, those of them whose merge alone it
holds.

`merges` holds one entry per merge job that started, from the hot and archive stores, sorted
by `started_at` then `id`: `id`, `node`, `repo`, `target`, `state`, `started_at`, `ended_at`,
`phases` (as a job's `phases` below) and `rows`, the verification runs the merge job made, each
`{node, row_key, label, started_at, seconds, passed, timed_out}`. `label` is the verification
type and target path of the node's current row with that `row_key`, or `""` when none matches. A
phase or part boundary changes an entry, so it changes the estate's `hash`; a heartbeat does not.

A container's `merge` is the wave its merge runs at, or null while a child has no wave. A task's
body ends its `base_chain` on its spec's target branch, which the strip's last cell, `merge-target`
(labelled Merge), shows.

Each node carries `state`, the string `tm task get <id> --json` prints as `state` (`READY`,
`BLOCKED_BY_TASK`, `AWAITING_DECISION`, `IMPLEMENTING`, ...), beside `status`, the stored one. It
also carries `blocked_by`, a list of `[id, kind]` in the order `tm task get --json` prints its
`blocked_by`. `kind` is `edge` (the node's own dependency; a dependency naming a node that is gone
too), `inherited` (an edge of a plan or spec above it), `chain` (its repository's migration chain
holder), `children` (outside work holding every unfinished child of a plan or spec),
`overlap` (a started node in the same lock domain holds a key conflicting with one of this node's), `closes` (a READY task that starting
the node would make wait, closing a wait cycle) or `released` (a started node whose hold on this node's key discovery let go to break a wait cycle; a third entry names the cycle, and the hold ends no wait). A step's wave is placed after the merge of each
blocker, unless that wait would close a cycle; a file waiter (`overlap` or `closes`) is placed after
the merge of the holder, since both merge onto one branch: a key held in another plan or spec holds
nothing.

A node carries `files`, one row per file its keys name (`declared_files`, `shared_files` and the
paths of its `file_exists`, `file_absent` and `file_contains` checks), as `[path, fresh, scopes]`.
`fresh` is true when the file is new on the node's target. `scopes` lists `[scope, mode]` for each
key on that file: `scope` is the `::<symbol>` or `#<heading>` text after the path, `""` for the
whole file, and `mode` is `exclusive` or `shared`.

A node carries `sched`, its step instances in order, each `[wave, step, state]`; `state` is `done`,
`running`, `planned` or `stuck`. A node in a wait cycle has no wave: each step it has not run reads
`stuck` and its `wave` is `null`, so no view places it. Every other node's planned steps have a
wave.

## Events

`GET /api/events` returns `{"events": [...], "total": n}`, newest first, at most 5000 events with
`total` the count before the cap. It reads the audit and archive ledgers merged, and takes
`from` and `to` (ISO 8601), `node` and `subtree`, `types` (comma-separated event types, below) and
`specs` (comma-separated spec ids).
`GET /api/events?id=<event id>` returns one event view, or 404. Event ids are `h<n>` for the
audit ledger and `a<n>` for the archive. The wording of an event comes from
`src/taskmanager/web/events.py`.

An event's `type` is one of:

- `steps`: a step claimed, heartbeaten, closed, released, stopped or swept, and a node reopened,
  reset, deferred, abandoned, rolled up or restored.
- `merges`: a merge that merged, parked, was handed over, stopped again or held, a branch
  synced, and a flaky gate.
- `decisions`: a decision raised, answered, reopened, withdrawn or linked.
- `findings`: a finding filed, closed, disputed, reopened or ruled.
- `checks`: a verification run and a condition met or unmet.
- `notes`: a note added.
- `edits`: any other ledger command, worded as its raw name.

A ledger command with no wording files under `edits`.

## The live socket

`/ws` carries protocol v2 (`src/taskmanager/web/live.py`). The client sends one frame type:

```json
{"type": "subscribe", "id": 1, "reset": true, "watch": ["API-AUTH"],
 "windows": {"timeline": {"from": null, "to": null, "node": null, "subtree": false,
                          "types": [], "specs": []}}}
```

- `id` is an integer the answer echoes as `re`. `reset: true` asks for a snapshot; without it
  the server answers with an update holding only what the session has not seen.
- `watch` lists up to 200 node and decision ids whose bodies the session wants.
- `windows` names event windows: `timeline` and `item`. A window takes the
  fields `/api/events` takes, with `types` and `specs` as lists. A window that did not change
  since the last subscribe is not sent again.

The server answers with one of:

- `{"type": "snapshot", "re", "hash", "bundle", "estate", "windows", "bodies"}`: the estate document, each
  requested window as `{events, total}`, and the watched bodies by id.
- `{"type": "update", "re", "hash", "bundle", "items": [...]}`: `re` is the subscribe's `id`, or `null`
  for a broadcast after the estate changed. Applying `items` in order to the last state gives
  the new one.
- `{"type": "error", "re", "bundle", "detail"}`: an invalid frame; `re` is `null` when the frame carried
  no usable id.

An update's items, each with an `op`:

| op | fields | meaning |
| --- | --- | --- |
| `node` | `node` | a node entry that is new or changed |
| `run` | `run` | a run that is new or changed |
| `decision` | `decision` | a decision that is new or changed |
| `merge` | `merge` | a merge entry that is new or changed |
| `drop` | `kind`, `id` | a `node`, `run`, `decision` or `merge` that is gone |
| `meta` | `meta` | `meta` changed beyond `now` and `hash` |
| `window` | `name`, `events`, `total` | a window re-read after its subscription changed |
| `event` | `names`, `event` | a new event that falls inside the open windows in `names` |
| `body` | `id`, `part`, `value` | a part of a watched body, or `null` when it is gone |
| `section` | `id`, `key`, `section` | a watched node's section, or `null` when it is gone |

```json
{"type": "update", "re": 1, "hash": "9f2c...", "items": [
  {"op": "window", "name": "timeline", "events": [], "total": 0}]}
```

The server rebuilds the document at most four times a second, when `PRAGMA data_version` moves or
a lease or condition deadline passes, and diffs it per session. `hash` is the document's hash.
A client whose update throws part-way subscribes again with `reset: true`, since only a snapshot
makes a part-applied estate whole. An op the page has no handler for throws the same way.
`bundle` is the hash of every file the page inlines (`bundle_hash()` in `web/ui.py`); the page
holds the one it was served with as `window.BUNDLE`, and `/` and each view path answer with
`Cache-Control: no-store`. A client whose `window.BUNDLE` differs from a frame's `bundle` reloads
the page once and applies nothing of the frame; `hash` is only the estate's data hash, which no
client compares. A subscribe the server cannot answer gets an `error` frame
and the socket stays open.

## HTTP reads

- `GET /api/nodes/{id}` returns one node's body, the parts below.
- `GET /api/decisions` (`status=open|answered|withdrawn`, cursor-paginated) pages decisions.
- `GET /api/config` returns the settings document
  `{stored, env, editable, repos, harnesses, hash}`. `stored` is `config.yaml` as written, flat
  (a repository's or harness's whole mapping under `repos` and `harnesses`), with no default and
  no inert key. `env` maps each key an environment variable overrides to the variable's name,
  never its value. `editable` lists the concrete keys the browser may write, `repos` and
  `harnesses` the names stored, and `hash` is the sha256 of the file's bytes, `""` for no file.
  It answers 400 with the error text while the file does not parse.

## Bodies

A body is the detail of one node, keyed by id in a snapshot's `bodies` and sent by the `body`
and `section` ops of an update. Each part is replaced whole when it changes, except `sections`,
which is sent one `section` op per key.

- `node`: the node's fields: `id`, `kind`, `title`, `status`, `display`, the step fields (`phase`,
  `review`, `fix`, `merge`, `outcome`, `verdict`, `branch`, `requires`, the merge and base
  chains), `priority`, `ordinal`, `target_repo`, `acceptable_models` and `frontmatter`, whose
  attachments carry `size_bytes`.
- `display`: the node's displayed status, as the row of the estate document shows it.
- `phase`: the step the node is in, or `null` for a decision.
- `dependency_details`: each node this one depends on, with `id`, `title`, `kind`, `status`,
  `finished` and `stage` (`claim` or `merge`), plus `inherited_from` for an edge of an ancestor
  and `migration_chain` for the holder of its repository's chain.
- `dependent_details`: each node that depends on this one, in the same fields.
- `sections`: each section as `key`, `header`, `content` and `ordinal`.
- `verifications`: each check with its type, target, expected pattern and `last` result, which
  holds `started_at` and `seconds`, the row's own start and wall seconds, null for a row that never
  ran.
- `conditions`: each condition with `idx`, `needs`, `command`, `stage` and `last_result`.
- `findings`: each finding with `number`, `source`, `severity`, `at`, `breaks`, `state` and
  `answer`; `tip`, the commit each repository's branch stood at when it was filed, which only a
  later commit closes it past; and `ruling` with `ruled_by`, the decision that ruled it.
- `notes`: the note texts, in order.
- `decisions`: each answered decision the node or an ancestor waited on, with `id`, `question`,
  `option`, `label`, `note` and `stage`, once under the nearest owner that waited on it.
- `steps`: each claimed step with `action`, `agent`, `route`, `model`, `harness`, `started`,
  `ended`, `outcome`, `to`, `round` and `items`, one item per record the step wrote.
- `jobs`: every job the node ever ran, a merge, a sync or a command a step detached, each with its
  `kind`. A merge carries `started_at`, `ended_at` (null until it ends for good) and `phases`: each
  run of a step (`merge-ref`, `checks` or `merge`) with its `step`, `started_at`, `ended_at`,
  `outcome` and `parts`, the timed pieces (`name`,
  `started_at`, `seconds`, `ok`, `timed_out`, and `served` or `lock` where the part has one). A
  job stored before the record, a sync and a command carry no times and `phases` of `[]`.
- `lease`: the holder's `agent_id` and `last_heartbeat`, or `null`.
- `wait_cycle`: the shortest cycle of declared-file waits through the node, as ids each followed by
  the node it waits on and the first repeated at the end, or `null` outside a wait cycle.

## Writes

The other routes under `/api` serve the board's own controls: creating specs, plans, tasks and
decisions, and changing a node's dependencies, sections, verifications, conditions, lease,
attachments or status, or a decision's answer, blocks or status. `src/taskmanager/web/app.py`
lists them. Answering a decision is `POST /api/decisions/{id}/answer`, with a picked option or a
custom answer plus an optional rationale; withdrawing is `POST /api/decisions/{id}/withdraw`,
with a reason; either is undone by `POST /api/decisions/{id}/reopen`.

`PUT /api/config/{key}` with `{"value": <string>}` and `DELETE /api/config/{key}` write and remove
one key of `config.yaml` through the operation `tm config set` and `tm config unset` call, and
append the same `config set` or `config unset` row, with the request's actor and no value. Both
answer `{"key": <key>}`. A key outside `editable` is refused with 403 before any write, and a
value the config refuses, or a file that does not parse, with 400 and its text.
A `repos.<repo>.default_branch` move the estate refuses answers 409 with its text: a branch cut
from the old default branch would land elsewhere, or a check names the old one. A failed write
answers 500.

## Host and origin

Every request and socket is refused when its `Host` is not one the server admits, or when it
carries an `Origin` other than that host: an HTTP request with 403, a socket by closing it with
1008 before it is accepted, so it never receives a frame.
