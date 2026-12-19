import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Annotated, Any

import typer
from pydantic import ValidationError
from rich import print
from rich.markup import escape

from taskmanager.cli.app import app
from taskmanager.cli.commands.setup import raise_owed
from taskmanager.cli.common import (
    EXPORT_FORMAT,
    MACHINE_LOCAL_KEYS,
    _get_container,
    _get_root,
    _refuse_import,
    _refusing,
    _RefusingImporter,
    _stderr,
    _user_errors,
)
from taskmanager.core.enums import LedgerCommand, VerificationType
from taskmanager.core.failed_decision import failed_question
from taskmanager.core.models import Job, LedgerEvent
from taskmanager.core.models.verification import VerificationRecord
from taskmanager.core.status import (
    ConditionStage,
    DecisionStatus,
    FindingSource,
    Merge,
    Status,
)
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.schema import (
    FINDING_AT_RENAMES,
    as_current_failed_decision,
    node_models_as_tiers,
    owed_step,
    rekey_failed_decision,
    retarget_tm_decision,
    with_owed_line,
)
from taskmanager.db.strip import rewrite_stored, strip_rows, test_command_row
from taskmanager.db.utils import parse_db_datetime
from taskmanager.engine import guides, stores
from taskmanager.engine.archive import refuse_clashing_archive
from taskmanager.engine.config import ConfigError, ConfigStore, hooks_in_merge_words
from taskmanager.engine.operations import OperationError
from taskmanager.engine.stores import COLD, folded_rules_line, merge_into
from taskmanager.engine.validation import RETIRED_KEYS, RETIRED_SECTIONS
from taskmanager.renderers.importers import BulkImporter
from taskmanager.renderers.importers.jobs import (
    LANDINGS_KEY,
    landings_with_merge_words,
    parse_landings,
    write_landings,
)

EXPORT_FORMATS_MERGE_MAIN = (
    {"format": "tm-lifecycle", "version": 1},
    {"format": "tm-lifecycle", "version": 2},
)


EXPORT_FORMATS_CLAUDE_IDS = (
    *EXPORT_FORMATS_MERGE_MAIN,
    {"format": "tm-lifecycle", "version": 3},
    {"format": "tm-lifecycle", "version": 4},
    {"format": "tm-lifecycle", "version": 5},
)


EXPORT_FORMATS_WITHOUT_GUIDE_FILES = (
    {"format": "tm-lifecycle", "version": 6},
    {"format": "tm-lifecycle", "version": 7},
    {"format": "tm-lifecycle", "version": 8},
    {"format": "tm-lifecycle", "version": 9},
)


READABLE_EXPORT_FORMATS = (
    *EXPORT_FORMATS_CLAUDE_IDS,
    *EXPORT_FORMATS_WITHOUT_GUIDE_FILES,
    EXPORT_FORMAT,
)


GUIDE_NODE = "guide"
CURRENT_WORDS = (EXPORT_FORMATS_WITHOUT_GUIDE_FILES[-1], EXPORT_FORMAT)


def _stages_in_merge_words(node: dict[str, Any]) -> None:
    """Renames in place the stage of an older export's conditions and dependencies and the source
    of its findings, with the `at` a merge job wrote on its own, as the state migration renames a
    stored one's."""
    held = [
        *node.get("conditions", []),
        *(d for d in node.get("depends_on", []) if isinstance(d, dict)),
    ]
    for entry in held:
        if entry.get("stage") == "landing":
            entry["stage"] = ConditionStage.MERGE.value
    for finding in node.get("findings", []):
        if finding.get("source") == "landing":
            finding["source"] = FindingSource.MERGE.value
            at = finding.get("at")
            finding["at"] = FINDING_AT_RENAMES.get(at, at)


def _keys_in_merge_words(node: dict[str, Any]) -> None:
    """Renames in place the repository order and the spec's branch of an older export's node, as
    the state migration renames a stored one's."""
    if "land_order" in node:
        node["merge_order"] = node.pop("land_order")
    frontmatter = node.get("frontmatter")
    if isinstance(frontmatter, dict) and "land_on" in frontmatter:
        node["frontmatter"] = {
            ("merge_on" if k == "land_on" else k): v for k, v in frontmatter.items()
        }


def _owed_in_merge_words(node: dict[str, Any]) -> None:
    """Moves in place an older export's node whose code is merged with a review or fix still owed
    to DONE, with what it owes written on its `:merge`, as the state migration moves a stored
    one."""
    status = str(node.get("status", node.get("state", "")))
    owed = owed_step(
        str(node.get("kind", "")),
        status,
        node.get("claimed_from"),
        node.get("resume_at"),
        bool(node.get("on_target")),
        node.get("outcome"),
    )
    if owed is None:
        return
    for key in ("status", "state"):
        if key in node:
            node[key] = Status.DONE.value
    for key in ("claimed_from", "resume_at"):
        node.pop(key, None)
    sections = node.setdefault("sections", [])
    merge = next((s for s in sections if str(s.get("key", "")).strip().lower() == "merge"), None)
    if merge is None:
        ordinal = max((int(s.get("ordinal", 0)) for s in sections), default=0) + 1
        sections.append(
            {
                "key": "merge",
                "ordinal": ordinal,
                "header": "## Merge",
                "content": with_owed_line("", owed, status),
            }
        )
    else:
        merge["content"] = with_owed_line(str(merge.get("content") or ""), owed, status)


def _guide_spec_files(docs: list[dict[str, Any]]) -> dict[str, str]:
    """An export taken while the project guide was the sections of node `guide` holds that node as
    a spec document. Takes it out of `docs`, leaving its children standing alone, and returns each
    section as the file of the role its key maps to, as the state migration writes them."""
    files: dict[str, str] = {}
    for doc in list(docs):
        spec = doc.get("spec")
        if not isinstance(spec, dict) or spec.get("id") != GUIDE_NODE:
            continue
        for child in [*(doc.get("plans") or []), *(doc.get("tasks") or [])]:
            # No parent is left to merge into, so each lands on its own target.
            if child.get("merge") == Merge.PARENT.value:
                child["merge"] = Merge.SPEC.value
        if doc.get("plans"):
            doc["spec"] = None
            continue
        sections = {s["key"]: s.get("content") or "" for s in spec.get("sections") or []}
        keys = sorted(sections, key=lambda key: (guides.role_for_key(key) != key, key))
        for key, role in guides.roles_for_keys(keys).items():
            files[role] = sections[key].lstrip("\n")
        del doc["spec"]
        if not doc.get("tasks"):
            docs.remove(doc)
    return files


def _guide_files_in(directory: Path) -> dict[str, str]:
    folder = directory / "guides"
    if not folder.is_dir():
        return {}
    return {p.stem: p.read_text(encoding="utf-8") for p in sorted(folder.glob("*.md"))}


def _refuse_guide_files(root: Path, incoming: dict[str, str]) -> None:
    """Refuses before any write a role that is no guide role, or whose file here differs from the
    incoming one."""
    for role, text in incoming.items():
        if not guides.ROLE_PATTERN.fullmatch(role) or role in guides.RESERVED_ROLES:
            raise OperationError(f"'{role}' is not a guide role: nothing was restored", 409)
        held = guides.read(root, role)
        if held is not None and held != text:
            raise OperationError(
                f"guide '{role}' differs from the file in the destination: nothing was restored",
                409,
            )


def _results_of(node_id: str, exported: list[dict[str, Any]]) -> list[VerificationRecord]:
    try:
        return [VerificationRecord.model_validate({**r, "node_id": node_id}) for r in exported]
    except ValidationError as exc:
        _stderr.print(f"[red]{escape(node_id)}'s verification results: {escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc


def _landings_of(node_id: str, exported: list[dict[str, Any]]) -> list[Job]:
    try:
        return parse_landings(node_id, exported)
    except ValueError as exc:
        _stderr.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc


def _drop_retired(nodes: list[dict[str, Any]]) -> list[str]:
    """Takes the sections, frontmatter keys and check rows tm no longer keeps out of an older
    export's nodes, one line per kind skipped, and makes each finding's rule the last line of its
    text, as state migration 18 does."""
    skipped: dict[str, int] = {}
    folded = 0
    rekeyed = 0
    retargeted = 0
    investigates = 0

    def skip(kind: str) -> None:
        skipped[kind] = skipped.get(kind, 0) + 1

    for node in nodes:
        kept = []
        for section in node.get("sections") or []:
            key = str(section.get("key", "")).strip().lower()
            if key in RETIRED_SECTIONS:
                skip(f"{key} section")
            else:
                kept.append(section)
        if "sections" in node:
            node["sections"] = kept
        frontmatter = node.get("frontmatter") or {}
        for key in RETIRED_KEYS:
            if key in frontmatter:
                del frontmatter[key]
                skip(f"{key} key")
        for _ in node.pop("checks", None) or []:
            skip("check row")
        if rekey_failed_decision(frontmatter):
            rekeyed += 1
        if node.get("status") == DecisionStatus.OPEN and as_current_failed_decision(frontmatter):
            node["title"] = failed_question(frontmatter["decision"]["subject"])
            investigates += 1
        if retarget_tm_decision(str(node.get("id", "")), frontmatter):
            retargeted += 1
        for finding in node.get("findings") or []:
            rule = finding.pop("rule", None)
            if rule is not None and str(rule).strip():
                finding["breaks"] = f"{finding.get('breaks', '')}\nrule: {rule}"
                folded += 1
    lines = [f"skipped {n} {kind} tm no longer keeps" for kind, n in sorted(skipped.items())]
    if folded:
        lines.append(folded_rules_line(folded))
    if rekeyed:
        lines.append(f"keyed the investigate option of {rekeyed} failed decision(s) reopen")
    if retargeted:
        lines.append(
            f"gave {retargeted} open stranded or wait cycle decision(s) the options that take "
            "what waits along"
        )
    if investigates:
        lines.append(f"gave {investigates} open failed decision(s) the investigate option")
    return lines


@app.command("restore")
def restore_cmd(
    directory: Path,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Rebuild a database from a `tm export` directory (into a root that may be new)."""
    import copy

    root = _get_root(path, must_exist=False)
    marker = directory / "_format.json"
    export_format = json.loads(marker.read_text(encoding="utf-8")) if marker.is_file() else None
    if export_format not in READABLE_EXPORT_FORMATS:
        _stderr.print(
            f"[red]{escape(str(directory))} is a pre-lifecycle export: tm v0.2.0 is the last "
            "release that restores it. Re-import the ongoing work into this version with "
            "`tm import`.[/red]"
        )
        raise typer.Exit(code=1)
    settings_file = directory / "_config.json"
    files = [
        f
        for f in sorted(directory.glob("*.json"))
        if f.name not in ("_config.json", "_decisions.json", "_format.json")
    ]
    decisions_file = directory / "_decisions.json"
    docs = []
    for f in [*files, *([decisions_file] if decisions_file.exists() else [])]:
        doc = json.loads(f.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            _refuse_import(str(f), "the document is not a mapping")
        docs.append(doc)
    decisions_doc = docs.pop() if decisions_file.exists() else None
    guide_files = _guide_spec_files(docs)
    for role, text in _guide_files_in(directory).items():
        if guide_files.setdefault(role, text) != text:
            _refuse_import(str(directory), f"guide '{role}' is held twice and differs")

    def nodes_of(doc: dict[str, Any]) -> list[dict[str, Any]]:
        plans = doc.get("plans", [])
        return [
            *([doc["spec"]] if doc.get("spec") else []),
            *(n for p in plans for n in [p, *p.get("tasks", [])]),
            *doc.get("tasks", []),
        ]

    exported_nodes = [
        *(n for d in docs for n in nodes_of(d)),
        *(decisions_doc["decisions"] if decisions_doc else []),
    ]
    retired_lines = _drop_retired(exported_nodes)
    # As state migration 12 rewrites a stored estate, before anything validates them; the
    # command is the column the runner reads.
    commands = [
        (
            test_command_row(node["id"], row["target_path"], row.get("expected_pattern")),
            row,
            "expected_pattern" if row.get("expected_pattern") else "target_path",
        )
        for node in exported_nodes
        for row in node.get("verifications", [])
        if row.get("type") == VerificationType.TEST_COMMAND.value
    ]
    exported = (
        json.loads(settings_file.read_text(encoding="utf-8")) if settings_file.exists() else None
    )
    stripped = rewrite_stored([named for named, _, _ in commands], exported)
    for (_, row, column), command in zip(commands, stripped.rows, strict=True):
        if command is not None:
            row[column] = command
    stripped.lines += retired_lines
    if stripped.document is not None:
        exported = stripped.document
    if export_format not in CURRENT_WORDS and exported is not None:
        exported = hooks_in_merge_words(exported) or exported
    if exported is not None:
        store = ConfigStore(root)
        try:
            local = {k: v for k, v in (store.document() or {}).items() if k in MACHINE_LOCAL_KEYS}
            store.check_replacement(
                {k: v for k, v in exported.items() if k not in MACHINE_LOCAL_KEYS} | local
            )
        except ConfigError as exc:
            sys.stderr.write(f"{exc}; change it in {settings_file}\n")
            raise typer.Exit(code=1) from exc
    container = _get_container(root)
    container.get(DatabaseManager).init_all()
    cold = [held for held in COLD if (directory / held.file).is_file()]
    with _refusing():
        for held in cold:
            refuse_clashing_archive(root, directory / held.file)
        _refuse_guide_files(root, guide_files)
    importer = _RefusingImporter(container.get(BulkImporter), str(directory))

    if not docs and decisions_doc is None and not cold and not guide_files:
        _stderr.print(f"[red]No export files in {directory}[/red]")
        raise typer.Exit(code=1)

    if export_format in EXPORT_FORMATS_MERGE_MAIN:
        for node in exported_nodes:
            if node.get("merge") == "main":
                node["merge"] = Merge.SPEC.value
    if export_format not in CURRENT_WORDS:
        for node in exported_nodes:
            for key in ("status", "state"):
                if node.get(key) == "COMPLETED":
                    node[key] = Status.DONE.value
            landings_with_merge_words(node.get(LANDINGS_KEY, []))
            _stages_in_merge_words(node)
            _keys_in_merge_words(node)
            _owed_in_merge_words(node)
    claude_ids = export_format in EXPORT_FORMATS_CLAUDE_IDS
    if claude_ids:
        for node in exported_nodes:
            node["acceptable_models"], node["frontmatter"] = node_models_as_tiers(
                node.get("acceptable_models", []), node.get("frontmatter", {})
            )
    # Import has no completion time to store, so it is taken off each node here and recorded in
    # the ledger once the nodes exist, where the web's archive reads it.
    completed_at = {n["id"]: n.pop("completed_at") for n in exported_nodes if "completed_at" in n}
    # Results are keyed by the rows' checks, which import renumbers, so they are stored once
    # every node exists.
    results = {
        n["id"]: _results_of(n["id"], n.pop("verification_results"))
        for n in exported_nodes
        if "verification_results" in n
    }
    landings = {
        n["id"]: _landings_of(n["id"], n.pop(LANDINGS_KEY))
        for n in exported_nodes
        if LANDINGS_KEY in n
    }
    # Documents depend on each other, so the first pass keeps only the edges a document can
    # satisfy by itself and the second adds the rest; decisions go in between so a task's
    # depends_on edge onto one resolves in the second pass, then specs go last so their full
    # data wins over the stub a plan's document carries.
    plan_docs = [d for d in docs if d.get("plans")]
    spec_docs = [d for d in docs if not d.get("plans")]

    # One transaction across every document: a refusal partway leaves the estate as it was, so
    # the restore can be run again once the export is fixed.
    firsts = []
    for doc in [*plan_docs, *spec_docs]:
        first = copy.deepcopy(doc)
        own = {n["id"] for n in nodes_of(first)}
        for n in nodes_of(first):
            for edges in ("depends_on", "supersedes"):
                # A landing dependency is `{id, stage}`, and waits on a decision.
                n[edges] = [d for d in n.get(edges, []) if isinstance(d, str) and d in own]
        firsts.append(first)
    with container.get(NodeRepository).transaction():
        importer.restore(
            [
                *firsts,
                *([decisions_doc] if decisions_doc is not None else []),
                *plan_docs,
                *spec_docs,
            ]
        )
        node_repo = container.get(NodeRepository)
        for node_id, records in results.items():
            node_repo.replace_verification_results(node_id, records)
        write_landings(container.get(JobRepository), landings)
    for role, text in guide_files.items():
        if guides.read(root, role) is None:
            guides.write(root, role, text, "tm", "restored", "add")
    assets_dir = directory / "assets"
    if assets_dir.is_dir():
        assets_dest = root / ".taskmanager" / "assets"
        assets_dest.mkdir(parents=True, exist_ok=True)
        for f in sorted(assets_dir.iterdir()):
            if f.is_file():
                (assets_dest / f.name).write_bytes(f.read_bytes())
    ledger = container.get(LedgerRepository)
    for node_id, at in sorted(completed_at.items()):
        ledger.append(
            LedgerEvent(
                actor_id="restore",
                command=LedgerCommand.RESTORE,
                target_id=node_id,
                payload={"to": Status.DONE.value},
                timestamp=parse_db_datetime(at),
            )
        )
    for held in cold:
        retired = merge_into(root, directory / held.file, held, claude_ids=claude_ids)
        stripped.lines += [f"{held.file} {line}" for line in retired]
        with closing(sqlite3.connect(stores.path(root, held))) as conn, conn:
            archived = strip_rows(conn)
        stripped.lines += [f"{held.file} {line}" for line in archived.lines]
        stripped.wrappers += archived.wrappers
    if exported is not None:
        with _user_errors():
            store = ConfigStore(root)
            local = {k: v for k, v in (store.document() or {}).items() if k in MACHINE_LOCAL_KEYS}
            store.replace(
                {k: v for k, v in exported.items() if k not in MACHINE_LOCAL_KEYS} | local
            )
            if claude_ids:
                store.claude_ids_as_tiers()
    # The export may hold no config, or one whose run_wrapper its rows' wrapper did not reach. One
    # it held has had its limit raised from the export's rows already, with a line per row above
    # it; an archived row never runs, so its timeout raises nothing.
    timeouts = stripped.timeouts if exported is None else []
    with _user_errors():
        stripped.lines += ConfigStore(root).migrate_stored(stripped.wrappers, timeouts)
    stripped.lines += [
        f"raised {d}: its node is merged with a review or fix still owed" for d in raise_owed(root)
    ]
    for line in stripped.lines:
        print(escape(line))
    specs = sum(1 for d in spec_docs if d.get("spec"))
    print(f"[green]Restored {len(plan_docs)} plans and {specs} specs into {root}[/green]")
