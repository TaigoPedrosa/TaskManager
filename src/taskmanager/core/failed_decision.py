from typing import Final

FAILED_OPTION: Final[dict[str, object]] = {
    "key": "investigate",
    "label": "Investigate it",
    "description": (
        "An investigate step changes what made it fail, then it goes back to the work with "
        "its review, landing and failed-step counts cleared; this answer becomes its note."
    ),
    "effect": "investigate",
    "ruling": None,
    "recommended": True,
}


def failed_question(node_id: str) -> str:
    return f"{node_id} failed: investigate, or reopen with your own answer?"
