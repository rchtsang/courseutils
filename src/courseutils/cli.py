"""The ``courseutils`` command."""

import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape

from .config import setup_course
from .errors import CourseUtilsError

app = typer.Typer(
    no_args_is_help=True,
    help="Manage a course's roster, assignments and grades.",
)
console = Console(highlight=False, soft_wrap=True)
error_console = Console(stderr=True, highlight=False, soft_wrap=True)


@app.callback()
def callback():
    # with a callback, typer keeps "setup" a subcommand even while it is
    # the only one
    pass


@app.command()
def setup(
    directory: Annotated[Path, typer.Argument(
        help="Course directory, created if needed.",
    )] = Path("."),
    course_id: Annotated[int | None, typer.Option(
        help="The number in the course's Canvas URL.",
    )] = None,
):
    """
    Create a course's config file and workbook, to be filled in by hand.

    Nothing is sent to Canvas, and existing files are never changed.
    """
    config, created = setup_course(directory, course_id)
    for path in (config.path, config.workbook, config.exports):
        if path in created:
            console.print(f"[green]created[/]  {escape(str(path))}")
        else:
            console.print(f"[dim]kept[/]     {escape(str(path))}")

    if course_id is not None and config.course_id != course_id:
        error_console.print(
            f"[yellow]warning:[/] {escape(str(config.path))} already existed; "
            f"its COURSE_ID is {config.course_id}, not {course_id}")

    console.print("\nBefore initializing the course:")
    if config.course_id is None:
        console.print(f"- set COURSE_ID in {escape(config.path.name)}")
    console.print(f"- adapt the policies in {escape(config.path.name)}")
    console.print(
        f"- fill in the green sheets of {escape(config.workbook.name)}: "
        "sections, lab_sections, assignments and assignment_groups "
        "(the notes on the column headers explain each one)")


def main():
    """Run the command line interface."""
    try:
        app()
    except CourseUtilsError as error:
        error_console.print(f"[bold red]error:[/] {escape(str(error))}")
        sys.exit(1)


if __name__ == "__main__":
    main()
