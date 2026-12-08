# TaskManager

## A step's record reaches every reader in the same change

A change to what a step records, or where, updates every reader of that record in the same
change: the web panel, `tm render`, `tm task get --json`, export and restore, and the guides
that read it back. The web is a reader, not a follow-up.

Moving a review's findings from the `:review` section to `tm finding add` once shipped without
this. The web kept a flat findings table and lost the rounds the section had carried: which
review raised a finding, what the fix answered, and what a re-review reopened.

- What is true now, and how it got there, are two readers. A record that keeps only its latest
  state (a finding's answer, a node's verdict) still owes the reader the rounds before it. The
  web's event views read them from the audit ledger (`web/steps.py`, worded in `web/events.py`) and
  the panel's Events tab draws them.
- A new table that holds a node's records gets a body part and a panel section. The table's test
  (`test_every_table_holding_a_nodes_records_has_a_body_part`) and the part's test
  (`every body part the server sends is drawn in the panel` in `tests/web/panel.test.mjs`) fail until both exist.
- A new ledger command written inside a step shows in the Events tab without any change to the web. Give
  it a wording in the event views' table in `web/events.py` when its raw payload does not read well.
- A web test of a new record is driven by the real CLI writing that record
  (`test_the_web_body_shows_each_step_who_ran_it_how_it_ended_and_what_it_recorded`), never only
  by a hand-written body.
- A rewrite that replaces a reader lists every field the old one drew (attachments, inline
  images, harness) and the test that proves the new one draws it. A value the store does not hold
  shows empty, never a default. A window or field the server sends with no reader is deleted in
  the same change.

## A live sync names its failures

A live server and client brief names, for each failure (a build error, a read error while
answering a frame, a client whose hash differs, an op that throws), what the client receives and
the test that forces it. A subscription key never holds the clock. A fix to one end of the flow
names what the other end does with the new answer.

## The live estate is not a test bed

From any checkout or worktree of this repo, `tm` and `uv run tm` find the primary checkout's
`.taskmanager`, which the installed tm runs the work on. Run code under test only through the
suite, or with `-C` on an estate made by `tm init` in a temp dir: a config key the installed tm
does not know stops every `tm` call until it is removed.

## Releasing

CI tags a release: once every job passes on a push to `main`, its `release` job tags
`v<version>` from `pyproject.toml` on that commit, unless the tag exists. Push `main` with the
version bump and `gh run watch` that run; never push a release tag by hand. A tag push starts no
CI run. The local gate passes things CI does not.

## A guide changes by principle, not by incident

A guide or addendum line states a principle its reader needs, never one incident, and names the
narrower lines it replaces.
A fact tm can hold, run or refuse goes into tm, and the guide line it replaces goes in the same
change.
Each fact has one home, the guide of the role that acts on it.
Tests check a guide's truth and shape, never its sentences.
