"""Runs a command beside `2 * os.cpu_count()` busy-loop processes, which die with it:

python tests/support/under_load.py <command...>
"""

import os
import signal
import subprocess
import sys

SPIN = "while True: pass"


def main(command: list[str]) -> int:
    spinners = [
        subprocess.Popen([sys.executable, "-c", SPIN], start_new_session=True)
        for _ in range(2 * (os.cpu_count() or 1))
    ]
    try:
        return subprocess.run(command, check=False).returncode
    finally:
        for spinner in spinners:
            os.killpg(spinner.pid, signal.SIGKILL)
        for spinner in spinners:
            spinner.wait()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
