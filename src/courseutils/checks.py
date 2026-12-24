"""Checks that course data is consistent, with itself and with Canvas."""

import sqlite3 as sql
from collections import Counter, defaultdict
from typing import TYPE_CHECKING

from .db import round_real
from .errors import CourseDataError, CourseUtilsError

if TYPE_CHECKING:
    from . import CourseManager


def check_weights(db_conn: sql.Connection):
    """
    Check that the assignment group weights are complete and add up to 100.

    :raises CourseDataError: if not, naming everything to correct
    """
    weights = {
        row["type"]: row["weight"] for row in db_conn.execute(
            "SELECT type, weight FROM assignment_groups ORDER BY rowid")
    }
    problems = [
        f"{type} has assignments but no row" for type, in db_conn.execute("""
            SELECT DISTINCT type FROM assignments
            WHERE type NOT IN (SELECT type FROM assignment_groups)
            ORDER BY type
        """)
    ]
    for type, weight in weights.items():
        if weight is None:
            problems.append(f"{type} has no weight")
        elif weight < 0:
            problems.append(f"{type} has a negative weight: {weight:g}")
    total = round_real(sum(weight or 0 for weight in weights.values()))
    if total != 100:
        problems.append(f"the weights add up to {total:g}")
    if problems:
        raise CourseDataError(
            "the weights in the assignment_groups sheet must add up to 100; "
            "correct them in the workbook:\n"
            + "\n".join(f"  {problem}" for problem in problems))


def pending_uploads(db_conn: sql.Connection) -> dict[str, int]:
    """
    Count the grades that changed since they were last uploaded to Canvas.

    Like an upload, this only considers enrolled students with a score or an
    excused grade.

    >>> from courseutils.example import example_course
    >>> cm = example_course()
    >>> cm.build_grades()
    >>> pending_uploads(cm.db_conn)
    {'quiz1': 2, 'midterm': 3}

    :returns: number of grades per assignment id, without those that have none
    """
    return dict(tuple(row) for row in db_conn.execute("""
        SELECT g.assignment_id, count(*)
        FROM grades g
        JOIN students s ON s.sid = g.sid AND s.status = 'enrolled'
        JOIN assignments a ON a.id = g.assignment_id
        LEFT JOIN uploaded_grades u
          ON u.sid = g.sid AND u.assignment_id = g.assignment_id
        WHERE (g.score IS NOT NULL OR g.excused)
          AND (u.sid IS NULL
               OR u.excused != g.excused
               OR u.comments IS NOT g.comments
               -- the score of an excused grade is not sent
               OR (NOT g.excused AND u.score IS NOT g.score))
        GROUP BY g.assignment_id
        ORDER BY a.rowid
    """))


def outdated_grades(cm: "CourseManager") -> list[str]:
    """
    Find assignments whose grades would change if they were built now.

    That is so after importing submissions, or changing a policy or a manual
    operation. The grades are built for comparison, then discarded.

    >>> from courseutils.example import example_course
    >>> cm = example_course()
    >>> cm.build_grades()
    >>> _ = cm.import_assignment("hw1")
    >>> outdated_grades(cm)
    ['hw1']

    :returns: ids of the assignments
    """
    before = grade_rows(cm.db_conn)
    cm.db_conn.execute("SAVEPOINT outdated_grades")
    try:
        cm.build_grades()
        after = grade_rows(cm.db_conn)
    finally:
        cm.db_conn.execute("ROLLBACK TO SAVEPOINT outdated_grades")
        cm.db_conn.execute("RELEASE SAVEPOINT outdated_grades")
    return list(count_changes(cm.db_conn, before, after))


def grade_rows(db_conn: sql.Connection) -> dict[tuple[str, str], tuple]:
    """Return the grades by assignment id and sid, for :func:`count_changes`."""
    return {
        (row["assignment_id"], row["sid"]): tuple(row)
        for row in db_conn.execute("SELECT * FROM grades")
    }


def score_rows(db_conn: sql.Connection) -> dict[tuple[str, str], tuple]:
    """Return submissions with their question scores, like :func:`grade_rows`."""
    questions = defaultdict(list)
    for row in db_conn.execute(
            "SELECT * FROM question_scores ORDER BY sid, assignment_id, question"):
        questions[row["assignment_id"], row["sid"]].append(tuple(row))
    return {
        (row["assignment_id"], row["sid"]):
            (tuple(row), questions[row["assignment_id"], row["sid"]])
        for row in db_conn.execute("""
            SELECT sid, assignment_id, total_score, status, submission_time,
                   lateness
            FROM submissions
        """)
    }


def count_changes(
    db_conn: sql.Connection,
    before: dict[tuple[str, str], tuple],
    after: dict[tuple[str, str], tuple],
) -> dict[str, int]:
    """
    Count the students whose data differs, for each assignment that has any.

    :param before:  data by assignment id and sid
    :returns: numbers by assignment id, in the order of the assignments sheet
    """
    changed = Counter(
        key[0] for key in before.keys() | after.keys()
        if before.get(key) != after.get(key))
    return {
        row["id"]: changed[row["id"]] for row in db_conn.execute(
            "SELECT id FROM assignments ORDER BY rowid")
        if row["id"] in changed
    }


def find_reminders(cm: "CourseManager") -> list[str]:
    """
    List what is inconsistent in a course and still has to be dealt with.

    Everything is worked out from the workbook and Canvas each time, so a
    reminder is repeated until its cause is resolved, then disappears by
    itself. Nothing is changed.
    """
    # imported here to not load canvasapi with the package
    from canvasapi.exceptions import CanvasException
    from requests.exceptions import RequestException

    reminders = []
    try:
        if outdated := outdated_grades(cm):
            reminders.append(
                "grades have to be built again, their submissions or policies "
                f"changed: {', '.join(outdated)}; run `course build`")
    except CourseUtilsError as error:
        reminders.append(f"grades cannot be built: {error}")

    if pending := pending_uploads(cm.db_conn):
        reminders.append("grades changed but not uploaded to Canvas: " + ", ".join(
            f"{id} ({count})" for id, count in pending.items())
            + "; run `course push`")

    try:
        check_weights(cm.db_conn)
    except CourseDataError as error:
        # until then, assignments cannot be compared with Canvas either
        return reminders + [str(error)]

    try:
        status = cm.canvas.check_assignments()
    except (CourseUtilsError, CanvasException, RequestException) as error:
        return reminders + [f"Canvas could not be checked: {error}"]
    if not status.weighted:
        reminders.append(
            "Canvas does not weight grades by assignment group; run `course init`")
    if missing := [c.id for c in status.changes if c.action != "update"]:
        reminders.append(
            f"not linked to Canvas yet: {', '.join(missing)}; run `course init`")
    if different := [
        f"{c.id} ({', '.join(c.fields)})"
        for c in status.changes if c.action == "update"
    ]:
        reminders.append(
            f"different on Canvas: {', '.join(different)}; correct the workbook, "
            "or run `course init` to change Canvas")
    if status.other_weights:
        reminders.append(
            "Canvas has weighted assignment groups that are not in the workbook: "
            + ", ".join(f"{name} ({weight:g}%)"
                        for name, weight in status.other_weights.items()))
    if status.unpublished:
        reminders.append(
            f"not published on Canvas: {', '.join(status.unpublished)}")
    return reminders
