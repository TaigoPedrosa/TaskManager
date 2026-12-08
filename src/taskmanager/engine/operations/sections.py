from datetime import UTC, datetime

from taskmanager.core.enums import (
    LedgerCommand,
)
from taskmanager.core.models import (
    NodeSection,
)
from taskmanager.core.status import Action
from taskmanager.engine.operations.core import (
    GUIDE_NODE,
    OperationError,
    OperationsCore,
    is_owed_key,
    owed_refusal,
)
from taskmanager.engine.validation import retired_section_refusal


class SectionWrites(OperationsCore):
    def _write_section(
        self, node_id: str, section_key: str, content: str, header: str | None
    ) -> None:
        if is_owed_key(section_key):
            raise OperationError(owed_refusal(node_id), 400)
        if (retired := retired_section_refusal(section_key)) is not None:
            raise OperationError(retired, 400)
        existing_secs = self.node_repo.get_all_sections(node_id)
        existing = next((s for s in existing_secs if s.section_key == section_key), None)
        stored = existing.header if existing else None
        sec_header = header or f"## {section_key.capitalize()}"
        ordinal = existing.ordinal if existing else len(existing_secs) + 1
        # The header renders above the content, so content opening with the section's own header
        # line would show it twice.
        for leaked_header in {sec_header, stored}:
            if leaked_header and content.startswith(f"{leaked_header}\n"):
                content = content[len(leaked_header) + 1 :]
                break
        self.node_repo.save_section(
            NodeSection(
                node_id=node_id,
                section_key=section_key,
                ordinal=ordinal,
                header=sec_header,
                content=content,
            )
        )

    def append_section(self, node_id: str, section_key: str, text: str) -> None:
        """`text` added as a new paragraph at the end of the section, which is created if absent.
        Joins the caller's transaction and writes no ledger entry of its own."""
        existing = self.node_repo.get_section(node_id, section_key)
        content = f"{existing.content}\n\n{text}" if existing and existing.content else text
        self._write_section(node_id, section_key, content, existing.header if existing else None)

    def append_entry(self, node_id: str, section_key: str, text: str) -> None:
        """Adds `text` to the section as one timestamped entry. The read and the write share one
        write lock, so an entry another writer adds meanwhile is kept."""
        if self.node_repo.get_node(node_id) is None:
            raise OperationError(f"No node '{node_id}' to hold the section.", 404)
        entry = f"{datetime.now(tz=UTC):%Y-%m-%d %H:%M} {text}"
        with self.node_repo.transaction():
            self.append_section(node_id, section_key, entry)
            self._ledger(LedgerCommand.SECTION_APPEND, target_id=f"{node_id}:{section_key}")

    def append_leased_entry(
        self,
        node_id: str,
        section_key: str,
        text: str,
        token: str | None,
        agent: str | None = None,
    ) -> None:
        """`append_entry` for a caller outside the engine: a node whose implement, fix, merge or
        sync step is live takes the entry only with that claim's token, and its agent when given."""
        if self.node_repo.get_node(node_id) is not None:
            self.refuse_leased_brief(
                node_id,
                token,
                agent,
                (Action.IMPLEMENT, Action.FIX, Action.MERGE, Action.SYNC),
            )
        self.append_entry(node_id, section_key, text)

    def set_section(
        self,
        node_id: str,
        section_key: str,
        content: str,
        header: str | None = None,
        token: str | None = None,
    ) -> None:
        if self.node_repo.get_node(node_id) is not None:
            self.refuse_leased_brief(node_id, token)
        if self.node_repo.get_node(node_id) is None:
            hint = (
                " Create it once with `tm spec add 'Project guide' --slug guide`."
                if node_id == GUIDE_NODE
                else ""
            )
            raise OperationError(f"No node '{node_id}' to hold the section.{hint}", 404)
        self._write_section(node_id, section_key, content, header)
        self._ledger(LedgerCommand.SECTION_SET, target_id=f"{node_id}:{section_key}")

    def remove_section(self, node_id: str, section_key: str) -> None:
        if not self.node_repo.remove_section(node_id, section_key):
            raise OperationError(f"No section '{section_key}' on node '{node_id}'", 404)
        self._ledger(LedgerCommand.SECTION_REMOVE, target_id=f"{node_id}:{section_key}")
