"""The settings document of a copy of the `full` seed after three config writes, for
`settings_view.test.mjs` to serve as `STATIC_DATA.config`.

    uv run python tests/web/config_body.py

The copy's `repos.core.codegraph` is unset so the repo block draws a key the file does not hold,
and no variable of `ENV_VARS` is set, so the body does not depend on the machine it was recorded on.
"""

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from seed_estate import Seed, building, scratch
from support.seeds import relocated_copy

from taskmanager.engine.config import ENV_VARS
from taskmanager.web.settings import settings_document

WRITES = (
    ("dispatch.slots", "12"),
    ("verify_jobs", "3"),
    ("repos.core.gates.main.budget", "200"),
)


def record(dest: Path) -> dict[str, Any]:
    root = relocated_copy("full", dest)
    for name in ENV_VARS.values():
        os.environ.pop(name, None)
    s = Seed(root)
    with building():
        for key, value in WRITES:
            s.tm("config", "set", key, value)
        s.tm("config", "unset", "repos.core.codegraph")
    return settings_document(root)


def main() -> None:
    dest = scratch() / "estate"
    try:
        json.dump(record(dest), sys.stdout)
    finally:
        shutil.rmtree(dest.parent, ignore_errors=True)


if __name__ == "__main__":
    main()
