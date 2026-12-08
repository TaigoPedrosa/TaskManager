import sys

import typer

from taskmanager.cli.app import app

CHECK_REFUSAL = (
    "`tm check` is not a command tm keeps: record a red-check deletion as one `tm note add` "
    "line. Nothing was written.\n"
)


# Takes every word after it, `--help` included, so whatever a caller wrote reads the refusal and
# no store opens.
@app.command(
    "check",
    help="Retired: record a red-check deletion as one `tm note add` line.",
    hidden=True,
    add_help_option=False,
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def check_retired(_ctx: typer.Context) -> None:
    sys.stderr.write(CHECK_REFUSAL)
    raise typer.Exit(code=1)
