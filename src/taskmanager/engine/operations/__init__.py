from taskmanager.engine.operations.attachments import AttachmentWrites
from taskmanager.engine.operations.conditions import ConditionWrites
from taskmanager.engine.operations.core import (
    GUIDE_NODE,
    OperationError,
    check_slug,
    child_defaults,
    is_owed_key,
    owed_refusal,
    parse_merge,
    validated_write,
)
from taskmanager.engine.operations.decisions import DecisionWrites
from taskmanager.engine.operations.nodes import NodeWrites
from taskmanager.engine.operations.sections import SectionWrites
from taskmanager.engine.operations.verifications import VerificationWrites


class Operations(
    NodeWrites,
    SectionWrites,
    VerificationWrites,
    ConditionWrites,
    DecisionWrites,
    AttachmentWrites,
):
    pass


__all__ = [
    "GUIDE_NODE",
    "OperationError",
    "Operations",
    "check_slug",
    "child_defaults",
    "is_owed_key",
    "owed_refusal",
    "parse_merge",
    "validated_write",
]
