"""The landings an export carries, written back by `tm restore` alone."""

from typing import Any

from pydantic import ValidationError

from taskmanager.core.models import Job
from taskmanager.core.status import JobKind
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.schema import JOB_STEP_RENAMES, PHASE_PART_RENAMES
from taskmanager.renderers.importers.nodes import REFUSED

LANDINGS_KEY = "landings"


def landings_with_merge_words(exported: list[dict[str, Any]]) -> None:
    """Renames in place the steps and parts an older export's landings recorded, as the state
    migration renames a stored job's."""
    for doc in exported:
        for phase in doc.get("phases", []):
            phase["step"] = JOB_STEP_RENAMES.get(phase["step"], phase["step"])
            for part in phase.get("parts", []):
                part["name"] = PHASE_PART_RENAMES.get(part["name"], part["name"])


def parse_landings(node_id: str, exported: list[dict[str, Any]]) -> list[Job]:
    try:
        return [
            Job.model_validate({**doc, "kind": JobKind.MERGE, "node_id": node_id})
            for doc in exported
        ]
    except ValidationError as exc:
        raise ValueError(f"{REFUSED}{node_id}'s landings: {exc}") from None


def write_landings(jobs: JobRepository, landings: dict[str, list[Job]]) -> None:
    for records in landings.values():
        for job in records:
            jobs.restore(job)
