"""The ``course`` command."""

import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Iterator
from zoneinfo import ZoneInfo

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from . import CourseManager
from .checks import check_weights, find_reminders
from .config import find_config, load_config, setup_course
from .errors import CourseDataError, CourseUtilsError
from .scores import create_script
from .workbook import convert_sqlite, migrate_workbook

if TYPE_CHECKING:
    from .canvas import SyncChange

app = typer.Typer(
    no_args_is_help=True,
    help="Manage a course's roster, assignments and grades.",
)
console = Console(highlight=False, soft_wrap=True)
error_console = Console(stderr=True, highlight=False, soft_wrap=True)

# how Canvas fields are shown in a preview
FIELD_LABELS = {
    "points_possible": "points",
    "due_at": "due",
    "lock_at": "closes",
    "group_weight": "weight",
}
# implied by the rest of the preview
HIDDEN_FIELDS = {"name", "published"}

Yes = Annotated[bool, typer.Option(
    "--yes", "-y", help="Do not ask before changing Canvas.")]


@contextmanager
def open_course(directory: Path | None = None) -> Iterator[CourseManager]:
    """
    Open the course the current directory belongs to.

    Shows its reminders when the command is done. Nothing is saved, see
    :func:`saving`.
    """
    cm = load_config(find_config(directory)).open()
    try:
        yield cm
        print_reminders(cm)
    finally:
        cm.close()


@contextmanager
def saving(cm: CourseManager) -> Iterator[None]:
    """
    Save the workbook after the block, even if it fails or is interrupted.

    For changes to Canvas: what was done before a failure must be recorded.
    """
    try:
        yield
    except BaseException:
        try:
            cm.save()
        except CourseUtilsError as error:
            print_error(error)
        raise
    cm.save()


def print_error(error: object):
    error_console.print(f"[bold red]error:[/] {escape(str(error))}")


def print_reminders(cm: CourseManager) -> bool:
    """Show what still has to be dealt with; return whether there was any."""
    with error_console.status("Checking for reminders"):
        reminders = find_reminders(cm)
    if reminders:
        error_console.print("\n[bold yellow]Reminders[/]")
    for reminder in reminders:
        error_console.print(f"- {escape(reminder)}")
    return bool(reminders)


@app.command()
def setup(
    directory: Annotated[Path, typer.Argument(
        metavar="NAME", help="Course directory, created if needed.",
    )],
    canvas_id: Annotated[int, typer.Option(
        help="The number in the course's Canvas URL.",
    )],
):
    """
    Create a course directory: a config file, and a workbook with the roster.

    Sections and students are read from Canvas, which is not changed. Repeat
    it to update the roster; everything else in the workbook is kept.
    """
    with error_console.status("Reading Canvas"):
        result = setup_course(directory, canvas_id)
    config = result.config
    for path in (config.path, config.workbook, config.exports):
        if path in result.created:
            console.print(f"[green]created[/]  {escape(str(path))}")
        elif path == config.workbook:
            console.print(f"[green]updated[/]  {escape(str(path))}")
        else:
            console.print(f"[dim]kept[/]     {escape(str(path))}")
    counts = result.counts
    console.print(
        f"\nThe workbook has {counts['sections']} section(s), "
        f"{counts['lab_sections']} lab section(s) and "
        f"{counts['students']} student(s).")
    if result.skipped_sections:
        console.print(
            "Skipped Canvas sections with unusual names: "
            f"{escape(', '.join(result.skipped_sections))}")
    if result.roster_problem:
        error_console.print(
            "[yellow]warning:[/] no students were added: "
            f"{escape(result.roster_problem)}. Run this again to add them later.")

    if config.path not in result.created:
        with open_course(config.root):
            return
    console.print(
        "\nNext:\n"
        f"1. Adapt the policies in {escape(config.path.name)}.\n"
        f"2. In {escape(config.workbook.name)}, fill in the green sheets "
        "assignments and assignment_groups. The notes on the column headers "
        "explain them. Section times and locations are optional.\n"
        f"3. Close the workbook, then run `course init` in "
        f"{escape(str(config.root))}.")


@app.command()
def init(yes: Yes = False):
    """
    Create the workbook's assignments on Canvas, with weighted groups.

    New assignments are not published. Repeat it after changing the workbook,
    or after a failure: only differences are sent to Canvas.
    """
    with open_course() as cm:
        check_weights(cm.db_conn)
        if not cm.db_conn.execute("SELECT 1 FROM assignments").fetchone():
            raise CourseDataError(
                f"the assignments sheet of {cm.path} is empty; fill it in first")
        with error_console.status("Comparing with Canvas"):
            changes = cm.canvas.sync_assignments(dry_run=True)
            enable = not cm.canvas.weights_enabled
        if not changes and not enable:
            console.print("Canvas already matches the workbook.")
            return

        if enable:
            console.print("Canvas will weight grades by assignment group.")
        if changes:
            console.print(changes_table(
                changes, getattr(cm.canvas.course, "time_zone", None)))
        if not yes:
            typer.confirm("Make these changes on Canvas?", abort=True)

        with saving(cm), error_console.status("Changing Canvas"):
            cm.canvas.enable_assignment_group_weights()
            cm.canvas.sync_assignments()
        console.print(
            f"[green]Canvas now matches the workbook.[/] "
            f"The Canvas ids were saved to {escape(str(cm.path))}.")


@app.command()
def status():
    """Show what still has to be dealt with. Changes nothing."""
    cm = load_config(find_config()).open()
    try:
        if not print_reminders(cm):
            console.print("Nothing needs attention.")
    finally:
        cm.close()


@app.command()
def script(
    assignment: Annotated[str, typer.Argument(
        help="Id in the assignments sheet.")],
):
    """
    Write a Python script to fill in, which stores an assignment's scores.

    It has no calculation of its own: read any files and work out the scores
    as you like. The script documents the format they are stored in.
    """
    with open_course() as cm:
        if not cm.db_conn.execute(
                "SELECT 1 FROM assignments WHERE id = ?",
                (assignment,)).fetchone():
            raise CourseDataError(
                f"assignment {assignment!r} is not in the assignments sheet of "
                f"{cm.path}")
        path = create_script(cm.root, assignment)
        console.print(f"[green]created[/]  {escape(str(path))}")
        console.print(
            "Fill in build_records(), then run it with Python to store the "
            "scores in the workbook.")


@app.command()
def migrate(
    file: Annotated[Path | None, typer.Argument(
        help="Workbook, or sqlite database of courseutils < 0.4. Defaults to "
        "the workbook of the current course.")] = None,
):
    """
    Convert course data from an older courseutils.

    The result is compared with the original, which is kept. Canvas is not
    used.
    """
    if file is None:
        file = load_config(find_config()).workbook
    if file.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
        target = file.with_suffix(".xlsx")
        if not file.is_file():
            raise CourseDataError(f"database not found: {file}")
        if target.exists():
            raise CourseDataError(
                f"{target} already exists; delete or rename it first")
        with error_console.status("Converting"):
            convert_sqlite(file, target)
        console.print(f"[green]created[/]  {escape(str(target))}")
        console.print(f"[dim]kept[/]     {escape(str(file))}")
        return

    with error_console.status("Converting"):
        result = migrate_workbook(file)
    if result.backup is None:
        console.print(f"{escape(str(file))} is already up to date.")
        return
    console.print(f"[green]converted[/]  {escape(str(result.path))}")
    console.print(f"[dim]original[/]   {escape(str(result.backup))}")
    counts = result.counts
    console.print(
        f"\n{counts['submissions']} submission(s) and {counts['grades']} "
        f"grade(s) of {counts['assignments']} assignment(s) were compared with "
        "the original: they are the same.")
    if result.dropped:
        console.print("Only in the original:")
        for item in result.dropped:
            console.print(f"- {escape(item)}")


def changes_table(changes: "list[SyncChange]", time_zone: str | None) -> Table:
    """Describe changes to Canvas."""
    table = Table(box=None, pad_edge=False)
    for column in ("Action", "On Canvas", "Details"):
        table.add_column(column)

    def show(name, value):
        if value is None:
            return "none"
        if name in ("due_at", "lock_at"):
            value = datetime.fromisoformat(value)
            if time_zone:
                value = value.astimezone(ZoneInfo(time_zone))
            return f"{value:%Y-%m-%d %H:%M}"
        return f"{value:g}" if isinstance(value, float) else str(value)

    for change in changes:
        details = []
        for name, (old, new) in change.fields.items():
            if name in HIDDEN_FIELDS:
                continue
            if name == "assignment_group_id":
                # the ids mean little, and a new group has none yet
                if change.action != "create":
                    details.append("moved to its type's group")
                continue
            label = FIELD_LABELS.get(name, name)
            text = show(name, new)
            if change.action != "create":
                text = f"{show(name, old)} -> {text}"
            details.append(f"{label} {text}")
        table.add_row(
            change.action,
            escape(f"{change.kind} {change.id}"),
            escape(", ".join(details)),
        )
    return table


def main():
    """Run the command line interface."""
    try:
        app()
    except CourseUtilsError as error:
        print_error(error)
        sys.exit(1)
    except Exception as error:
        # imported here because this is slow, and rarely needed
        from canvasapi.exceptions import CanvasException
        from requests.exceptions import RequestException
        if not isinstance(error, (CanvasException, RequestException)):
            raise
        print_error(f"Canvas: {error}")
        sys.exit(1)


if __name__ == "__main__":
    main()
