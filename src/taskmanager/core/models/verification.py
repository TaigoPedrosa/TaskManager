import hashlib
import json
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from taskmanager.core.enums import VerificationType


def command_options(
    tree: bool = False, count_pattern: str | None = None, min_tests: int | None = None
) -> str | None:
    """The options of a `test_command` row as the JSON its `codegraph_query_json` column holds,
    or None when it has none."""
    options: dict[str, Any] = {}
    if tree:
        options["tree"] = True
    if count_pattern is not None:
        options["count_pattern"] = count_pattern
    if min_tests is not None:
        options["min_tests"] = min_tests
    return json.dumps(options) if options else None


class NodeVerification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int | None = None
    node_id: str
    verification_type: VerificationType
    target_path: str
    expected_pattern: str | None = None
    codegraph_query_json: str | None = None

    def _option(self, key: str) -> Any:
        if self.verification_type != VerificationType.TEST_COMMAND:
            return None
        try:
            return json.loads(self.codegraph_query_json or "{}").get(key)
        except ValueError, AttributeError:
            return None

    @property
    def tree(self) -> bool:
        """Whether the command runs in a worktree of its repository at the ref."""
        return self._option("tree") is True

    @property
    def count_pattern(self) -> str | None:
        """The regex whose one group reads how many tests the command ran."""
        value = self._option("count_pattern")
        return value if isinstance(value, str) else None

    @property
    def min_tests(self) -> int | None:
        """The fewest tests the command may have run."""
        value = self._option("min_tests")
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    @property
    def row_key(self) -> str:
        """What makes two rows the same check: its type, target, pattern and every option. A
        row renumbered by a re-import keeps it; a row whose check changed gets another."""
        parts = [
            self.verification_type.value,
            self.target_path,
            self.expected_pattern,
            self.codegraph_query_json,
        ]
        return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()


class VerificationRecord(BaseModel):
    """One row's result in one run: the commit it read, and whether that commit holds work of the
    node's own branch past its base."""

    model_config = ConfigDict(extra="forbid")

    node_id: str
    row_key: str
    commit_sha: str | None
    on_own_branch: bool
    passed: bool
    timed_out: bool
    ran_at: datetime
    ran_by: str
    started_at: datetime | None = None
    seconds: float | None = None

    def last(self) -> dict[str, Any]:
        """The fields every reader shows as a row's `last`."""
        return self.model_dump(mode="json", exclude={"node_id", "row_key"})
