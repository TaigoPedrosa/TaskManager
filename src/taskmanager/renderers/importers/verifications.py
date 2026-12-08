from typing import Any, cast

from taskmanager.core.enums import VerificationType
from taskmanager.core.models import (
    NodeVerification,
)
from taskmanager.core.models.verification import command_options
from taskmanager.engine.verification import codegraph_flags
from taskmanager.renderers.importers.nodes import REFUSED


class VerificationParsing:
    @staticmethod
    def _parse_verification(node_id: str, raw: dict[str, Any]) -> NodeVerification:
        v_type = cast("str", raw.get("verification_type") or raw.get("type"))
        options = raw.get("codegraph_query_json")
        tree = raw.get("tree", False)
        if tree is not True and tree is not False:
            raise ValueError(f"{REFUSED}{node_id}: tree {tree!r} is not true or false")
        count_pattern, min_tests = raw.get("count_pattern"), raw.get("min_tests")
        named = [
            key
            for key, given in (
                ("tree", tree),
                ("count_pattern", count_pattern is not None),
                ("min_tests", min_tests is not None),
            )
            if given
        ]
        if named:
            if v_type != VerificationType.TEST_COMMAND.value:
                raise ValueError(
                    f"{REFUSED}{node_id}: {', '.join(named)} set on a {v_type} row; only a "
                    "test_command takes them"
                )
            if options is not None:
                raise ValueError(
                    f"{REFUSED}{node_id}: a row with {', '.join(named)} takes no "
                    "codegraph_query_json"
                )
            options = command_options(tree, count_pattern, min_tests)
        ver = NodeVerification(
            node_id=node_id,
            verification_type=VerificationType(v_type),
            target_path=raw["target_path"],
            expected_pattern=raw.get("expected_pattern"),
            codegraph_query_json=options,
        )
        try:
            codegraph_flags(ver.codegraph_query_json)
        except ValueError as e:
            raise ValueError(
                f"{REFUSED}{node_id}: codegraph_query {ver.target_path!r} {e}"
            ) from None
        return ver
