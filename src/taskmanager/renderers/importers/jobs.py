"""The landings an export carries, written back by `tm restore` alone."""

from typing import Any

from pydantic import ValidationError

from taskmanager.core.models import Job
from taskmanager.core.status import JobKind
from taskmanager.db.job_repo import JobRepository
from taskmanager.renderers.importers.nodes import REFUSED

LANDINGS_KEY = "landings"


def parse_landings(node_id: str, exported: list[dict[str, Any]]) -> list[Job]:
    try:
        return [
            Job.model_validate({**doc, "kind": JobKind.LAND, "node_id": node_id})
            for doc in exported
        ]
    except ValidationError as exc:
        raise ValueError(f"{REFUSED}{node_id}'s landings: {exc}") from None


def write_landings(jobs: JobRepository, landings: dict[str, list[Job]]) -> None:
    for records in landings.values():
        for job in records:
            jobs.restore(job)
