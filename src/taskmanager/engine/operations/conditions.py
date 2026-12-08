from taskmanager.core.enums import (
    LedgerCommand,
    NodeKind,
)
from taskmanager.core.models import (
    Condition,
)
from taskmanager.core.status import (
    ConditionStage,
)
from taskmanager.engine.conditions import is_executable
from taskmanager.engine.operations.core import (
    OperationError,
    OperationsCore,
)


class ConditionWrites(OperationsCore):
    def add_condition(
        self,
        node_id: str,
        needs: str,
        command: str,
        stage: ConditionStage = ConditionStage.CLAIM,
    ) -> Condition:
        node = self.node_repo.get_node(node_id)
        if node is None:
            raise OperationError(f"node '{node_id}' not found", 404)
        if node.kind == NodeKind.DECISION:
            raise OperationError(
                f"'{node_id}' is a decision; a condition holds a task, plan or spec", 400
            )
        if not needs.strip():
            raise OperationError("a condition names the state it waits for in --needs", 400)
        if not command.strip() or not is_executable(command):
            raise OperationError(
                f"'{command}' is not a command that exits 0 once '{needs}' holds; a wait nobody "
                f'can check is a decision: `tm decision add "..." --blocks {node_id}`',
                400,
            )
        stored = self.node_repo.add_condition(
            Condition(node_id=node_id, idx=0, needs=needs, command=command, stage=stage)
        )
        self._ledger(
            LedgerCommand.CONDITION_ADD,
            target_id=node_id,
            payload={"idx": stored.idx, "needs": needs, "stage": stage.value},
        )
        return stored

    def remove_condition(self, node_id: str, idx: int) -> None:
        if not self.node_repo.remove_condition(node_id, idx):
            raise OperationError(f"'{node_id}' has no condition {idx}", 404)
        self._ledger(LedgerCommand.CONDITION_REMOVE, target_id=node_id, payload={"idx": idx})
