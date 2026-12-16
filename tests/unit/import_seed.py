"""Seeds an estate with states a step writes, which `tm import` refuses to state."""

from pathlib import Path
from typing import Any

from taskmanager.di.container import create_container
from taskmanager.renderers.importers import BulkImporter, Imported


def seed_import(root: Path, document: dict[str, Any]) -> Imported:
    container = create_container(root)
    try:
        return container.get(BulkImporter).import_dict(document, strict=False)
    finally:
        container.close()
