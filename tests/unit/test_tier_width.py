import json
from collections import Counter
from pathlib import Path

import pytest
from claims_estate import make_estate
from lifecycle_estate import add, gated

from taskmanager.engine.config import ConfigError, ConfigStore, DispatchConfig
from taskmanager.engine.discovery import discover
from taskmanager.engine.selection.select import tier_caps, tier_of
from taskmanager.engine.simulate import simulate


def test_each_tier_fills_at_most_its_cap_of_a_wave(estate: Path) -> None:
    config = gated("api").model_copy(update={"dispatch": DispatchConfig(slots=30, max_standard=10)})
    claims = make_estate(estate, config=config)
    for n in range(50):
        add(claims, f"T{n}", files=[f"f{n}.py"], models=["standard"])
    dispatch = claims.config.dispatch

    payload, _ = discover(
        claims, None, "s1", dispatch.slots, dispatch.max_strong, max_standard=dispatch.max_standard
    )
    data = json.loads(payload)
    waves = simulate(
        claims.snapshots.build(),
        3,
        dispatch.slots,
        dispatch.max_strong,
        None,
        max_standard=dispatch.max_standard,
    )

    assert len(data["chosen"]) == 10
    assert Counter(h.split(": ", 1)[1] for h in data["held"]) == {"no free standard-model slot": 40}
    standard = [Counter(e.model for e in wave.entries)["standard"] for wave in waves]
    assert standard[0] == 10
    assert max(standard) == 10


def test_a_cap_at_or_above_the_width_binds_nothing_and_an_unset_one_is_absent() -> None:
    assert tier_caps(10, 5) == {"strong": 5}
    assert tier_caps(10, 5, 10, 11) == {"strong": 5}
    assert tier_caps(10, 5, 4, 3) == {"strong": 5, "standard": 4, "light": 3}


def test_a_ref_counts_against_the_tier_it_runs_on() -> None:
    strong = ["opus"]
    assert [tier_of(r, strong) for r in ("opus", "light", "standard", "gpt-9", None)] == [
        "strong",
        "light",
        "standard",
        "standard",
        "standard",
    ]


def test_the_light_cap_holds_light_steps(estate: Path) -> None:
    claims = make_estate(estate, config=gated("api"))
    add(claims, "T1", files=["a.py"], models=["light"])
    add(claims, "T2", files=["b.py"], models=["light"])

    payload, _ = discover(claims, None, "s1", 10, 5, max_light=1)

    data = json.loads(payload)
    assert len(data["chosen"]) == 1
    assert data["held"][0].endswith("no free light-model slot")


@pytest.mark.parametrize("key", ["dispatch.max_standard", "dispatch.max_light"])
def test_a_tier_cap_is_a_positive_int_that_can_be_unset(estate: Path, key: str) -> None:
    claims = make_estate(estate, config=gated("api"))
    store = ConfigStore(claims.root)

    store.set(key, "3")
    assert store.resolve(key).value == 3
    with pytest.raises(ConfigError):
        store.set(key, "0")
    store.unset(key)
    assert store.resolve(key).value is None
