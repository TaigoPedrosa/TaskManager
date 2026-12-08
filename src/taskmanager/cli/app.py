import sys
from typing import Annotated

import typer

from taskmanager import __version__

app = typer.Typer(
    name="taskmanager",
    help="Local agentic task tracker system powered by SQLite and DAG heuristics",
    context_settings={"help_option_names": ["-h", "--help"]},
)
spec_app = typer.Typer(name="spec", help="Manage specifications")
plan_app = typer.Typer(name="plan", help="Manage plans")
task_app = typer.Typer(name="task", help="Manage tasks")
section_app = typer.Typer(name="section", help="Manage node sections")
run_app = typer.Typer(name="run", help="Execution coordination and leases")
wave_app = typer.Typer(name="wave", help="Batch-choosing for a dispatch wave")
verify_app = typer.Typer(name="verify", help="Machine checks of a task's deliverable")
audit_app = typer.Typer(name="audit", help="Audit ledger event logs")
web_app = typer.Typer(name="web", help="Interactive web visualizer and exporter")
config_app = typer.Typer(name="config", help="Project configuration (.taskmanager/config.yaml)")
finding_app = typer.Typer(name="finding", help="A review's findings and the answers to them")
note_app = typer.Typer(name="note", help="One-line notes an implement or fix leaves")
decision_app = typer.Typer(name="decision", help="Raise and answer decisions")
job_app = typer.Typer(name="job", help="Landing, sync and command jobs")
gate_app = typer.Typer(name="gate", help="A repository's main gate run outside a landing")
land_app = typer.Typer(name="land", help="Start a node's landing")
condition_app = typer.Typer(name="condition", help="States outside the corpus a node waits on")
db_app = typer.Typer(name="db", help="The estate's state.db schema")
harness_app = typer.Typer(name="harness", help="The agent CLIs tm routes steps to")


app.add_typer(spec_app)
app.add_typer(plan_app)
app.add_typer(task_app)
app.add_typer(section_app)
app.add_typer(run_app)
app.add_typer(wave_app)
app.add_typer(verify_app)
app.add_typer(audit_app)
app.add_typer(web_app)
app.add_typer(config_app)
app.add_typer(finding_app)
app.add_typer(note_app)
app.add_typer(decision_app)
app.add_typer(job_app)
app.add_typer(gate_app)
app.add_typer(land_app)
app.add_typer(db_app)
app.add_typer(harness_app)
task_app.add_typer(condition_app)


def _print_version(value: bool) -> None:
    if value:
        sys.stdout.write(f"tm {__version__}\n")
        raise typer.Exit


@app.callback()
def main_callback(
    _version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_print_version,
            is_eager=True,
            help="Print tm's version and exit",
        ),
    ] = False,
) -> None:
    pass
