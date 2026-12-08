import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from taskmanager.core.enums import (
    LedgerCommand,
)
from taskmanager.engine.assets import (
    ASSET_NAME_RE,
    AssetError,
    AttachmentSource,
    is_project_relative,
    store_asset,
)
from taskmanager.engine.operations.core import (
    OperationError,
    OperationsCore,
)


class AttachmentWrites(OperationsCore):
    def _assets_dir(self) -> Path:
        return self.node_repo.db.taskmanager_dir / "assets"

    def attach(
        self,
        node_id: str,
        file_path: Path,
        caption: str = "",
        source: str | None = None,
        replace: str | None = None,
    ) -> dict[str, Any]:
        # One transaction from the read of the node's attachments to the save, the stored file
        # included: a concurrent attach keeps its entry, and a detach cannot delete this file
        # between its storing and its entry.
        with self.node_repo.transaction():
            node = self.node_repo.get_node(node_id)
            if node is None:
                raise OperationError(f"node '{node_id}' not found", 404)
            if not file_path.is_file():
                raise OperationError(f"'{file_path}' does not exist", 400)

            attachments = list(node.frontmatter.get("attachments") or [])
            replace_idx: int | None = None
            if replace is not None:
                replace_idx = next(
                    (i for i, a in enumerate(attachments) if a.get("asset") == replace), None
                )
                if replace_idx is None:
                    raise OperationError(f"no attachment '{replace}' on '{node_id}'", 404)

            try:
                asset_name, mime = store_asset(self._assets_dir(), file_path)
            except AssetError as exc:
                raise OperationError(str(exc), 400) from exc

            prior = attachments[replace_idx] if replace_idx is not None else {}
            effective_caption = caption or prior.get("caption", "")
            effective_source = source or (prior.get("source") or {}).get("uri")
            if effective_source is None:
                try:
                    effective_source = str(file_path.resolve().relative_to(self._project_root()))
                except ValueError:
                    effective_source = None

            source_sha: str | None = None
            source_state = "unverifiable"
            if effective_source is not None and is_project_relative(effective_source):
                src_path = self._project_root() / effective_source
                if src_path.is_file():
                    source_sha = hashlib.sha256(src_path.read_bytes()).hexdigest()
                    source_state = "fresh"
                else:
                    source_state = "missing"

            entry = {
                "asset": asset_name,
                "name": file_path.name,
                "caption": effective_caption,
                "mime": mime,
                "source": AttachmentSource(
                    uri=effective_source,
                    sha256=source_sha,
                    captured_at=datetime.now(tz=UTC),
                    state=source_state,  # type: ignore[arg-type]
                ).model_dump(mode="json"),
            }
            if replace_idx is not None:
                attachments[replace_idx] = entry
            else:
                attachments.append(entry)
            node.frontmatter["attachments"] = attachments
            node.updated_at = datetime.now(tz=UTC)
            self.node_repo.save_node(node, keep_cycle=True)
        self._ledger(LedgerCommand.ATTACH, target_id=node_id, payload={"asset": asset_name})
        return entry

    def _asset_referenced(self, asset: str) -> bool:
        return any(
            a.get("asset") == asset
            for n in self.node_repo.list_nodes()
            for a in n.frontmatter.get("attachments") or []
        )

    def detach(self, node_id: str, asset: str) -> None:
        with self.node_repo.transaction():
            node = self.node_repo.get_node(node_id)
            if node is None:
                raise OperationError(f"node '{node_id}' not found", 404)
            attachments = list(node.frontmatter.get("attachments") or [])
            idx = next((i for i, a in enumerate(attachments) if a.get("asset") == asset), None)
            if idx is None:
                raise OperationError(f"no attachment '{asset}' on '{node_id}'", 404)
            del attachments[idx]
            node.frontmatter["attachments"] = attachments
            node.updated_at = datetime.now(tz=UTC)
            self.node_repo.save_node(node, keep_cycle=True)
            # `save_node` above already persisted `node_id`'s attachments with the entry removed,
            # so the check covers every node, this one included: a second entry on `node_id`
            # pointing at the same content-addressed asset still keeps the file.
            # An entry planted under another name (import, restored bundle) is dropped without
            # touching the file system.
            if ASSET_NAME_RE.fullmatch(asset) and not self._asset_referenced(asset):
                (self._assets_dir() / asset).unlink(missing_ok=True)
        self._ledger(LedgerCommand.DETACH, target_id=node_id, payload={"asset": asset})

    def list_attachments(self, node_id: str, check: bool = False) -> list[dict[str, Any]]:
        if not check:
            node = self.node_repo.get_node(node_id)
            if node is None:
                raise OperationError(f"node '{node_id}' not found", 404)
            return list(node.frontmatter.get("attachments") or [])
        with self.node_repo.transaction():
            return self._check_attachments(node_id)

    def _check_attachments(self, node_id: str) -> list[dict[str, Any]]:
        node = self.node_repo.get_node(node_id)
        if node is None:
            raise OperationError(f"node '{node_id}' not found", 404)
        attachments = list(node.frontmatter.get("attachments") or [])
        changed = False
        for entry in attachments:
            source = dict(entry.get("source") or {})
            uri = source.get("uri")
            if not uri or not is_project_relative(uri):
                continue
            path = self._project_root() / uri
            if not path.is_file():
                state = "missing"
            else:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                state = "fresh" if digest == source.get("sha256") else "stale"
            source["state"] = state
            source["checked_at"] = datetime.now(tz=UTC).isoformat()
            entry["source"] = source
            changed = True

        if changed:
            node.frontmatter["attachments"] = attachments
            node.updated_at = datetime.now(tz=UTC)
            self.node_repo.save_node(node, keep_cycle=True)
            self._ledger(LedgerCommand.ATTACHMENT_CHECK, target_id=node_id)
        return attachments
