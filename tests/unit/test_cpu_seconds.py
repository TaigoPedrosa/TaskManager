import subprocess
import sys
import time

import pytest
from support.durations import check_budget, cpu_seconds

SPIN = "import time\nwhile time.process_time() < 0.3: pass"


def test_a_child_that_sleeps_costs_no_cpu() -> None:
    with cpu_seconds() as spent:
        subprocess.run([sys.executable, "-c", "import time; time.sleep(0.3)"], check=True)
    assert spent.seconds < 0.2


def test_a_child_that_spins_costs_the_time_it_spun() -> None:
    with cpu_seconds() as spent:
        subprocess.run([sys.executable, "-c", SPIN], check=True)
    assert 0.2 < spent.seconds < 0.5


def test_sleeping_in_the_calling_thread_costs_no_cpu() -> None:
    with cpu_seconds() as spent:
        time.sleep(0.3)
    assert spent.seconds < 0.1


def spin(seconds: float) -> None:
    end = time.process_time() + seconds
    while time.process_time() < end:
        pass


def test_a_build_that_spins_over_its_budget_fails_naming_the_unit() -> None:
    with cpu_seconds() as spent:
        spin(0.3)
    with pytest.raises(AssertionError, match=r"full took 0\.\d CPU seconds, over its 0\.15"):
        check_budget("full", spent.seconds, 0.15)


def test_a_build_that_sleeps_passes_the_same_budget() -> None:
    with cpu_seconds() as spent:
        time.sleep(0.3)
    check_budget("full", spent.seconds, 0.15)
