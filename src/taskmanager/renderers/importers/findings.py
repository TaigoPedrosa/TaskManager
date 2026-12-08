from typing import Any

from pydantic import ValidationError

from taskmanager.core.models import Finding, Note
from taskmanager.renderers.importers.nodes import REFUSED


class FindingParsing:
    @staticmethod
    def _parse_finding(node_id: str, raw: dict[str, Any]) -> Finding:
        # The fix and its commits answer a finding by its number, so a restore never renumbers.
        if not isinstance(raw.get("number"), int) or raw["number"] < 1:
            raise ValueError(f"{REFUSED}finding on {node_id!r} needs its number, 1 or more")
        try:
            return Finding.model_validate({**raw, "node_id": node_id})
        except ValidationError as exc:
            raise ValueError(f"{REFUSED}finding on {node_id!r}: {exc}") from None

    @staticmethod
    def _parse_note(node_id: str, raw: dict[str, Any]) -> Note:
        # Numbered as stored, so a restore keeps the order the step wrote them in.
        if not isinstance(raw.get("number"), int) or raw["number"] < 1:
            raise ValueError(f"{REFUSED}note on {node_id!r} needs its number, 1 or more")
        try:
            return Note.model_validate({**raw, "node_id": node_id})
        except ValidationError as exc:
            raise ValueError(f"{REFUSED}note on {node_id!r}: {exc}") from None
