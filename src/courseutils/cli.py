"""The ``course`` command."""

import shutil
import subprocess
import sys
import tempfile
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Iterator
from zoneinfo import ZoneInfo

import typer
from rich.console import Console
from rich.markup import escape
from rich.progress import (
    Progress, SpinnerColumn, TextColumn, TimeElapsedColumn)
from rich.table import Table

from . import CourseManager
from .checks import (
    check_weights, count_changes, find_reminders, grade_rows, outdated_grades,
    pending_uploads, score_rows)
from .config import find_config, load_config, setup_course
from .db import discarding
from .errors import CourseDataError, CourseUtilsError
from .scores import create_script
from .workbook import convert_sqlite, migrate_workbook

if TYPE_CHECKING:
    from .canvas import GradeChange, SyncChange

app = typer.Typer(
    no_args_is_help=True,
    help="Manage a course's roster, assignments and grades. `course man` shows "
    "the manual.",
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


def print_warning(message: object):
    error_console.print(f"[yellow]warning:[/] {escape(str(message))}")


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
    overwrite: Annotated[bool, typer.Option(
        "--overwrite",
        help="Replace an existing config file, README.md and .gitignore with "
        "new ones. The previous ones are kept, with .bak added to their "
        "names. The workbook is never replaced.")] = False,
):
    """
    Create a course directory: a config file, a README, a .gitignore, and a
    workbook with the roster.

    Sections and students are read from Canvas, which is not changed. Use
    `course pull` to update them later. In an existing course, files that are
    missing are added, the others are kept, and the roster is updated.
    """
    with error_console.status("Reading Canvas"):
        result = setup_course(directory, canvas_id, overwrite)
    config = result.config
    for path in (
        *result.text_files, config.workbook, config.data_dir,
        config.scripts_dir,
    ):
        if path in result.created:
            console.print(f"[green]created[/]  {escape(str(path))}")
        elif path in result.overwritten:
            console.print(
                f"[yellow]replaced[/] {escape(str(path))}, "
                f"previous one in {escape(path.name)}.bak")
        elif path == config.workbook:
            console.print(f"[green]updated[/]  {escape(str(path))}")
        else:
            console.print(f"[dim]kept[/]     {escape(str(path))}")
    counts = result.counts
    console.print(
        f"\nThe workbook has {counts['sections']} section(s), "
        f"{counts['lab_sections']} lab section(s) and "
        f"{counts['students']} student(s).")
    print_other_sections(result.skipped_sections)
    if result.roster_problem:
        error_console.print(
            "[yellow]warning:[/] no students were added: "
            f"{escape(result.roster_problem)}. Run `course pull` to add them later.")

    if config.path not in result.created:
        with open_course(config.root):
            return
    workbook = config.workbook
    if workbook.is_relative_to(config.root):
        workbook = workbook.relative_to(config.root)
    console.print(
        "\nNext:\n"
        f"1. Adapt the policies in {escape(config.path.name)}.\n"
        f"2. In {escape(str(workbook))}, fill in the green sheets "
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


def print_other_sections(names: list[str]):
    if names:
        console.print(
            f"Canvas sections that are not in the workbook: "
            f"{escape(', '.join(names))}")


@dataclass(frozen=True)
class RosterChanges:
    """What reading the roster from Canvas changed in the workbook's data."""

    # whether there were students before
    had_students: bool
    added: list[dict]
    # before and after
    changed: list[tuple[dict, dict]]
    sections_changed: bool
    # by id, of lecture and lab sections
    section_names: dict[int, str]
    # Canvas sections that are not in the workbook
    other_sections: list[str]

    def __bool__(self) -> bool:
        return bool(self.added or self.changed or self.sections_changed)


def pull_roster(cm: CourseManager) -> RosterChanges:
    """Update sections and students from Canvas, without saving."""
    def rows(table, key):
        return {row[key]: dict(row) for row in cm.db_conn.execute(
            f"SELECT * FROM {table}")}

    def sections():
        return rows("sections", "id"), rows("lab_sections", "id")

    before, sections_before = rows("students", "canvas_id"), sections()
    others = cm.canvas.pull_sections()
    cm.canvas.pull_students()
    after, sections_after = rows("students", "canvas_id"), sections()
    return RosterChanges(
        had_students=bool(before),
        added=[after[id] for id in after if id not in before],
        changed=[(before[id], after[id]) for id in after
                 if id in before and before[id] != after[id]],
        sections_changed=sections_before != sections_after,
        section_names={
            id: row["name"] for table in sections_after
            for id, row in table.items()},
        other_sections=others,
    )


def print_roster_changes(changes: RosterChanges, verbs=("added", "changed")):
    """
    List the students that changed.

    :param verbs:  how to call new and changed students
    """
    def show(field, value):
        if value is None:
            return "none"
        return str(changes.section_names.get(value, value)
                   if field.endswith("section_id") else value)

    if changes.added:
        console.print(f"[green]{len(changes.added)} student(s) {verbs[0]}[/]")
        if changes.had_students:  # not the whole class
            for student in changes.added:
                console.print(f"  {escape(student['name'])}")
    if changes.changed:
        console.print(f"[green]{len(changes.changed)} student(s) {verbs[1]}[/]")
    for old, new in changes.changed:
        details = ", ".join(
            f"{field.removesuffix('_id').replace('_', ' ')} "
            f"{show(field, old[field])} -> {show(field, new[field])}"
            for field in new if old[field] != new[field])
        console.print(f"  {escape(new['name'])}: {escape(details)}")


@app.command()
def pull():
    """
    Update the roster in the workbook from Canvas.

    Adds new students, marks those who left as dropped, and updates names,
    emails, statuses and sections. Canvas is not changed.
    """
    with open_course() as cm:
        with error_console.status("Reading Canvas"):
            changes = pull_roster(cm)
        if changes:
            cm.save()
        if not changes.added and not changes.changed:
            console.print("The roster is already up to date.")
        print_roster_changes(changes)
        print_other_sections(changes.other_sections)


Assignments = Annotated[list[str], typer.Argument(
    metavar="ASSIGNMENT...", help="Ids in the assignments sheet, e.g. hw1.")]


@app.command("import")
def import_(assignments: Assignments):
    """
    Store the scores of assignments in the workbook.

    They come from scripts/scores_<id>.py if there is one (see `course
    script`), otherwise from the Gradescope export scores-<id>.csv. Repeat it
    after regrades. If anything is wrong, nothing is stored.
    """
    with open_course() as cm:
        def questions():
            return [tuple(row) for row in cm.db_conn.execute(
                "SELECT * FROM questions ORDER BY assignment_id, position, name")]

        before, questions_before = score_rows(cm.db_conn), questions()
        sources = {
            id: cm.import_assignment(id)[0] for id in dict.fromkeys(assignments)}
        after = score_rows(cm.db_conn)
        changed = count_changes(cm.db_conn, before, after)
        if changed or questions() != questions_before:
            cm.save()
        for id, source in sources.items():
            total = sum(assignment_id == id for assignment_id, _ in after)
            console.print(
                f"[green]{escape(id)}[/]  {total} submission(s), "
                f"{changed.get(id, 0)} new or changed, from {escape(str(source))}")


@app.command()
def build():
    """
    Work out all grades from the scores, policies and manual operations.

    Nothing is sent to Canvas.
    """
    with open_course() as cm:
        def operations():
            return sorted(map(repr, map(tuple, cm.db_conn.execute("""
                SELECT sid, assignment_id, type, priority, parameters, policy
                FROM grade_operations
            """))))

        before, operations_before = grade_rows(cm.db_conn), operations()
        cm.build_grades()
        changed = count_changes(cm.db_conn, before, grade_rows(cm.db_conn))
        if changed or operations() != operations_before:
            cm.save()
        if not changed:
            console.print("The grades are already up to date.")
        for id, count in changed.items():
            console.print(
                f"[green]{escape(id)}[/]  {count} grade(s) new or changed")


@app.command()
def diff(
    assignments: Annotated[list[str] | None, typer.Argument(
        metavar="[ASSIGNMENT]...",
        help="Ids in the assignments sheet. Compares only these, and lists "
        "every student whose grade differs.")] = None,
    comments: Annotated[bool, typer.Option(
        "--comments/--no-comments",
        help="Also compare the grade comments.")] = True,
):
    """
    Show the differences between Canvas and the workbook. Changes nothing.

    Compares the roster, the assignments with their groups, and all grades as
    they were last built. Grades that differ are listed by student; those that
    only the workbook or only Canvas has are counted.

    `course status` is the shorter list of what still has to be done. It does
    not notice changes to the roster or to grades on Canvas.
    """
    cm = load_config(find_config()).open()
    try:
        known = {row["id"]: row["canvas_id"] for row in cm.db_conn.execute(
            "SELECT id, canvas_id FROM assignments ORDER BY rowid")}
        ids = list(dict.fromkeys(assignments or known))
        if unknown := [id for id in ids if id not in known]:
            raise CourseDataError(
                f"not in the assignments sheet of {cm.path}: {', '.join(unknown)}")
        if not assignments:
            diff_roster(cm)
            console.print()
        unpublished = diff_assignments(cm, ids if assignments else None)
        diff_all_grades(
            cm, [id for id in ids if known[id] is not None and id not in unpublished],
            comments, details=bool(assignments))
    finally:
        cm.close()


def diff_roster(cm: CourseManager):
    """Show what `course pull` would change."""
    console.print("[bold]Roster[/]  [dim]workbook -> Canvas[/]")
    try:
        with error_console.status("Comparing the roster"), \
                discarding(cm.db_conn, "diff_roster"):
            changes = pull_roster(cm)
    except CourseUtilsError as error:
        print_warning(f"the roster was not compared: {error}")
        return
    print_roster_changes(changes, ("only on Canvas", "different"))
    if changes:
        if not changes.added and not changes.changed:
            console.print("The sections differ.")
        console.print("`course pull` updates the workbook.")
    else:
        console.print("No differences.")
    print_other_sections(changes.other_sections)


def diff_assignments(cm: CourseManager, ids: list[str] | None) -> list[str]:
    """
    Show what `course init` would change, and what only Canvas has.

    :param ids:  assignments to show, or None for all and their groups
    :returns: ids of the assignments that are not published
    """
    console.print("[bold]Assignments[/]  [dim]Canvas -> workbook[/]")
    try:
        with error_console.status("Comparing assignments"):
            status = cm.canvas.check_assignments()
    except CourseUtilsError as error:
        print_warning(f"the assignments were not compared: {error}")
        return []
    changes, enable = status.changes, not status.weighted
    unpublished = status.unpublished
    if ids is not None:
        changes = [
            change for change in changes
            if change.kind == "assignment" and change.id in ids]
        enable = False
        unpublished = [id for id in unpublished if id in ids]
    if enable:
        console.print("Canvas does not weight grades by assignment group.")
    if changes:
        console.print(changes_table(
            changes, getattr(cm.canvas.course, "time_zone", None)))
    if changes or enable:
        console.print("`course init` changes Canvas to match the workbook.")
    else:
        console.print("No differences.")
    if unpublished:
        console.print(
            f"Not published, so without grades: {escape(', '.join(unpublished))}")
    if ids is None and status.other_assignments:
        console.print(
            "Canvas assignments that are not in the workbook: "
            f"{escape(', '.join(status.other_assignments))}")
    if ids is None and status.other_weights:
        console.print(
            "Weighted Canvas assignment groups that are not in the workbook: "
            + escape(", ".join(
                f"{name} ({weight:g}%)"
                for name, weight in status.other_weights.items())))
    return unpublished


def diff_all_grades(
    cm: CourseManager, ids: list[str], comments: bool, details: bool,
):
    """Show how grades differ, including those `course push` leaves alone."""
    console.print("\n[bold]Grades[/]  [dim]Canvas -> workbook[/]")
    try:
        if outdated := [id for id in outdated_grades(cm) if id in ids]:
            print_warning(
                f"the grades of {', '.join(outdated)} are out of date; run "
                "`course build` to compare the current ones")
    except CourseUtilsError as error:
        print_warning(f"grades cannot be built: {error}")

    pushable = []
    found = skipped = False
    for id in ids:
        try:
            with error_console.status(f"Comparing the grades of {escape(id)}"):
                changes = cm.canvas.diff_grades(id, comments, canvas_only=True)
        except CourseUtilsError as error:
            print_warning(f"the grades of {id} were not compared: {error}")
            skipped = True
            continue
        if changes:
            found = True
            if any(change.new is not None for change in changes):
                pushable.append(id)
            print_grade_changes(cm, id, changes, details)
    if pushable:
        # with ids: without, push skips grades that only changed on Canvas
        console.print(
            f"`course push {escape(' '.join(pushable))}` changes Canvas to match "
            "the workbook.")
    if found and not details:
        console.print("`course diff ASSIGNMENT` lists every student.")
    if not ids:
        console.print("No published assignments to compare.")
    elif not found and not skipped:
        console.print("No differences.")


@app.command()
def push(
    assignments: Annotated[list[str] | None, typer.Argument(
        metavar="[ASSIGNMENT]...",
        help="Ids in the assignments sheet. Defaults to every assignment with "
        "grades that changed since they were last pushed.")] = None,
    comments: Annotated[bool, typer.Option(
        "--comments/--no-comments",
        help="Also push the grade comments, which students can see.")] = True,
    yes: Yes = False,
):
    """
    Push grades to Canvas.

    Only differences are sent, after showing them. Students without a score,
    and those not enrolled, are left out.
    """
    with open_course() as cm:
        pending = pending_uploads(cm.db_conn)
        ids = list(dict.fromkeys(assignments or pending))
        outdated = outdated_grades(cm)
        if assignments:
            outdated = [id for id in outdated if id in ids]
        if outdated:
            raise CourseDataError(
                f"the grades of {', '.join(outdated)} are out of date; run "
                "`course build` first")
        if not ids:
            console.print("No grades changed since they were last pushed.")
            return

        changes: dict[str, list[GradeChange]] = {}
        for id in ids:
            try:
                with error_console.status(f"Comparing {escape(id)} with Canvas"):
                    changes[id] = cm.canvas.diff_grades(id, comments)
            except CourseUtilsError as error:
                if assignments:
                    raise
                # e.g. not published yet, which should not stop the others
                print_warning(f"skipped {id}: {error}")
        for id, differences in changes.items():
            print_grade_changes(cm, id, differences)
        if any(changes.values()) and not yes:
            typer.confirm("Make these changes on Canvas?", abort=True)
        if not changes:
            return

        with saving(cm):
            for id, differences in changes.items():
                with elapsed_time(f"Pushing {escape(id)}"):
                    # also if there are no differences: it records that
                    done = cm.canvas.upload_grades(id, comments)
                if done:
                    console.print(
                        f"[green]{escape(id)}[/]  pushed {len(done)} change(s)")


@contextmanager
def elapsed_time(message: str) -> Iterator[None]:
    """
    Show a spinner and the time since it started, which stays when it is done.

    For pushes: the completion Canvas reports for them stays at 0% until they
    are done.
    """
    with Progress(
        SpinnerColumn(finished_text="[green]✓[/]"),
        TextColumn("{task.description}"), TimeElapsedColumn(),
        console=error_console, disable=not error_console.is_terminal,
    ) as progress:
        task = progress.add_task(message, total=None)
        yield
        progress.update(task, total=1, completed=1)


def print_grade_changes(
    cm: CourseManager, assignment_id: str, changes: "list[GradeChange]",
    details: bool = False,
):
    """
    Describe what a push would do to an assignment.

    Grades that replace another one are listed, since those are the ones that
    can go wrong. New grades are only counted.

    :param details:  list every student instead
    """
    name = f"[bold]{escape(assignment_id)}[/]"
    if not changes:
        has_grades = cm.db_conn.execute(
            "SELECT 1 FROM grades WHERE assignment_id = ?", (assignment_id,)
        ).fetchone()
        console.print(f"{name}  " + (
            "Canvas already has these grades" if has_grades else
            "no grades; import its scores and build them first"))
        return
    new = sum(change.old is None for change in changes)
    replaced = [
        change for change in changes
        if change.grade_changed and None not in (change.old, change.new)]
    canvas_only = sum(change.new is None for change in changes)
    posted = sum(change.comment is not None for change in changes)
    deleted = sum(len(change.stale_comment_ids) for change in changes)
    parts = [
        f"{count} {label}" for count, label in (
            (new, "new grade(s)"), (len(replaced), "changed grade(s)"),
            (posted, "comment(s) to post"),
            (deleted, "outdated comment(s) to delete"),
            (canvas_only, "grade(s) only on Canvas"),
        ) if count]
    console.print(f"{name}  {', '.join(parts)}")

    def show(grade):
        if grade is None:
            return "none"
        return f"{grade:g}" if isinstance(grade, float) else str(grade)

    for change in changes if details else replaced:
        parts = []
        if change.grade_changed:
            parts.append(f"{show(change.old)} -> {show(change.new)}")
        if details and change.comment is not None:
            parts.append("comment to post")
        if details and change.stale_comment_ids:
            parts.append(
                f"{len(change.stale_comment_ids)} outdated comment(s) to delete")
        console.print(f"  {escape(change.name)}: {', '.join(parts)}")


@app.command()
def repl():
    """
    Open the course in an interactive Python session (IPython).

    `cm` is the CourseManager. On leaving, you are asked whether to save
    unless nothing changed.
    """
    cm = load_config(find_config()).open()
    try:
        start_repl(cm)
        if cm.modified:
            if not typer.confirm("Save the changes to the workbook?", default=True):
                console.print("Not saved.")
                return
            cm.save()
            console.print(f"[green]saved[/]  {escape(str(cm.path))}")
        print_reminders(cm)
    finally:
        cm.close()


def start_repl(cm: CourseManager):
    """Run IPython with the course and everything commonly used with it."""
    # imported here because this is slow
    import IPython
    from traitlets.config import Config

    from . import models, scores

    names = {
        "cm": cm,
        "db": cm.db_conn,
        **{model.__name__: model for model in models.TABLE_NAMES},
        **{function.__name__: function for function in (
            scores.score_record, scores.question_score, scores.question_info)},
    }
    config = Config()
    config.TerminalInteractiveShell.banner1 = (
        f"Course in {cm.root}\n\n"
        "  cm    the CourseManager, e.g. cm.get_rows(Student), cm.build_grades(),\n"
        "        cm.canvas.diff_grades('hw1'), cm.save()\n"
        "  db    its data as a sqlite3 connection, e.g.\n"
        "        db.execute('SELECT * FROM grades').fetchall()\n\n"
        f"Also defined: {', '.join(name for name in names if name not in ('cm', 'db'))}\n"
        "Documentation: cm.build_grades?, help('courseutils')\n"
        "Leave with exit or Ctrl-D; you can then save or discard changes.\n")
    config.TerminalInteractiveShell.confirm_exit = False
    IPython.start_ipython(argv=[], user_ns=names, config=config)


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
            f"Fill in build_records(), then run `course import "
            f"{escape(assignment)}` to store the scores in the workbook.")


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


@app.command()
def man():
    """
    Show the manual of all commands, files and sheets.

    `man course` shows the same if courseutils is installed in a directory man
    searches, such as an activated virtual environment.
    """
    from .manpage import render

    program = shutil.which("man")
    if program is None:
        raise CourseUtilsError(
            "the man program is not installed; use `course COMMAND --help`")
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "course.1"
        path.write_text(render(), encoding="utf-8")
        subprocess.run([program, str(path)])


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
        with warnings.catch_warnings():
            # show the library's warnings without Python's source line
            warnings.showwarning = lambda message, *_, **__: print_warning(message)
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
