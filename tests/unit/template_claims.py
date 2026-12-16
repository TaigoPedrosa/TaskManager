"""`Claims` over a copy of the session's template estate, with clones copied from the template
origin; `lifecycle_estate.make_estate` runs `init_all` for each estate it makes."""

from pathlib import Path

import yaml
from lifecycle_estate import gated, make_repo
from support.closing import closed_with_test

from taskmanager.engine.claims import Claims
from taskmanager.engine.config import ProjectConfig


def claims_on(
    estate: Path, repos: tuple[str, ...] = ("api",), config: ProjectConfig | None = None
) -> Claims:
    """`estate` (the `estate` fixture) holding a clone of each of `repos`, configured as
    `config`, which by default gates each repository."""
    for name in repos:
        make_repo(estate, name)
    cfg = config or gated(*repos)
    path = estate / ".taskmanager" / "config.yaml"
    path.write_text(yaml.safe_dump(cfg.model_dump(mode="json", exclude_defaults=True)))
    return closed_with_test(Claims.open(estate, cfg))
