from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from taskmanager.core.status import FindingSource, FindingState, Ruling, Severity


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    number: int = 0
    source: FindingSource = FindingSource.REVIEW
    severity: Severity
    at: str = Field(pattern=r"\S")
    breaks: str = Field(pattern=r"\S")
    state: FindingState = FindingState.OPEN
    # The commit that closed it, or the evidence that disputes it.
    answer: str | None = None
    # The commit each repository's reviewed branch stood at when it was filed, by repository: a
    # commit it already held cannot have fixed it. None on a finding filed before tips were kept.
    tip: dict[str, str] | None = None
    # The owner's ruling and the decision that carried it; no review files or reopens it again.
    ruling: Ruling | None = None
    ruled_by: str | None = None

    @model_validator(mode="after")
    def _ruled_by_a_decision(self) -> Self:
        if (self.ruling is None) != (self.ruled_by is None):
            raise ValueError("a ruling names the decision that ruled it, and only a ruling does")
        return self


class Note(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    number: int = 0
    text: str = Field(pattern=r"\S")
