from typer.testing import CliRunner

from taskmanager.cli.main import app


def _guide() -> str:
    result = CliRunner().invoke(app, ["guide", "dispatch"])
    assert result.exit_code == 0
    return " ".join(result.output.split())


def test_a_session_runs_one_tick_at_a_time() -> None:
    assert (
        "A session runs one tick at a time: the next tick starts only after the previous"
        " tick's claims are made."
    ) in _guide()


def test_test_commands_run_in_a_capped_systemd_scope() -> None:
    assert (
        "`systemd-run --user --scope --quiet -p MemoryMax=<cap> -p MemorySwapMax=0"
        " timeout <secs> <command>`"
    ) in _guide()


def test_the_line_goes_to_every_tick_as_the_preamble_and_tm_wraps_its_own_commands() -> None:
    text = _guide()
    assert "Pass that line to every tick as the `preamble` (`{default: '...'}`)" in text
    assert "runs its test step the same way" not in text
    assert (
        "tm runs each `test_command` row, gate command, `after_land` hook and"
        " `tm task heartbeat` command inside `run_wrapper`"
    ) in text


def test_tm_does_not_hold_claims_on_host_load() -> None:
    assert (
        "tm does not hold claims on host load, so size `maxBatch`, and `dispatch.slots` with"
        " `tm config set`, to the machine"
    ) in _guide()
