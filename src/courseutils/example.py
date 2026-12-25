"""
A small made-up course to try things out on.

The examples in the documentation use it, and it never contacts Canvas:

>>> from courseutils.example import example_course
>>> from courseutils.models import Assignment, Student
>>> cm = example_course()
>>> for student in cm.get_rows(Student):
...     print(student.sid, student.name, student.email)
1001 Ada Lovelace ada@example.edu
1002 Alan Turing alan@example.edu
1003 Niklaus Wirth niklaus@example.edu
>>> for assignment in cm.get_rows(Assignment):
...     print(assignment.id, assignment.type, assignment.max_points)
hw1 homework 100.0
quiz1 quiz 10.0
midterm midterm 50.0

``quiz1`` and ``midterm`` have scores. For ``hw1`` there is a Gradescope export
in ``cm.grading_path`` that is not imported yet:

>>> source, skipped = cm.import_assignment("hw1")
>>> source.name
'scores-hw1.csv'

It is an ordinary course directory in a temporary place, which is deleted when
``cm`` is no longer used.
"""

import csv
import shutil
import sqlite3 as sql
import tempfile
import weakref
from pathlib import Path

from . import CourseManager
from .config import CONFIG_NAME, load_config
from .scores import score_record

_STUDENTS = (
    ("1001", "Ada", "Lovelace"),
    ("1002", "Alan", "Turing"),
    ("1003", "Niklaus", "Wirth"),
)


def example_course() -> CourseManager:
    """Create the example course and open it. See :mod:`courseutils.example`."""
    root = Path(tempfile.mkdtemp(prefix="courseutils-example-"))
    (root / CONFIG_NAME).write_text("CANVAS_ID = 1\n", encoding="utf-8")
    with CourseManager(1, root / "data" / "data.xlsx", root=root) as cm:
        cm.db_conn.executemany(
            "INSERT INTO students VALUES (?, ?, ?, ?, ?, NULL, NULL, 'enrolled')",
            [(sid, int(sid), f"{last}, {first}", f"{first} {last}",
              f"{first.lower()}@example.edu") for sid, first, last in _STUDENTS])
        cm.db_conn.executescript("""
            INSERT INTO assignment_groups (type, weight) VALUES
              ('homework', 40), ('quiz', 20), ('midterm', 40);
            INSERT INTO assignments (id, type, max_points) VALUES
              ('hw1', 'homework', 100), ('quiz1', 'quiz', 10),
              ('midterm', 'midterm', 50);
        """)
        for assignment_id, scores in (
            ("quiz1", (9, 6, None)), ("midterm", (45, 40, 48)),
        ):
            cm.import_scores(assignment_id, [
                score_record(sid, score)
                for (sid, *_), score in zip(_STUDENTS, scores)])
    _write_exports(root / "data")

    cm = load_config(root / CONFIG_NAME).open()
    weakref.finalize(cm, _remove, cm.db_conn, root)
    return cm


def _remove(db_conn: sql.Connection, root: Path):
    db_conn.close()
    shutil.rmtree(root, ignore_errors=True)


def _write_exports(directory: Path):
    """Write what Gradescope would export for hw1."""
    evaluations = directory / "evaluations-hw1"
    evaluations.mkdir(parents=True)
    # scores on both questions, lateness, comment on the second
    results = {
        "1001": (40, 50, "0:00:00", ""),
        "1002": (30, 50, "26:00:00", "missing units"),
        "1003": None,
    }
    with open(directory / "scores-hw1.csv", "w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow([
            "Name", "SID", "Email", "1: Setup (40.0 pts)", "2: Proof (60.0 pts)",
            "Total Score", "Max Points", "Status", "Submission ID",
            "Submission Time", "Lateness (H:M:S)"])
        for sid, first, last in _STUDENTS:
            person = [f"{first} {last}", sid, f"{first.lower()}@example.edu"]
            if results[sid] is None:
                writer.writerow([*person, "", "", "", 100, "Missing", "", "", ""])
                continue
            setup, proof, lateness, _ = results[sid]
            writer.writerow([
                *person, setup, proof, setup + proof, 100, "Graded", sid,
                "2026-09-23 21:14:00 -0400", lateness])
    for index, name in enumerate(("1_Setup.csv", "2_Proof.csv")):
        with open(evaluations / name, "w", newline="") as file:
            writer = csv.writer(file)
            writer.writerow([
                "Assignment Submission ID", "SID", "Email", "Score", "Comments"])
            for sid, first, _ in _STUDENTS:
                if results[sid] is not None:
                    writer.writerow([
                        sid, sid, f"{first.lower()}@example.edu",
                        results[sid][index], results[sid][3] if index else ""])
