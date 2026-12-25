"""
Import format
=============

    cm.import_scores(assignment_id, records, questions)

``records`` is a list with one record per student, and ``questions`` is an
optional description of the questions. Both are plain data. These functions
build it, and raise an error right away if a value is not valid:

>>> from courseutils.scores import question_info, question_score, score_record

Records
-------

>>> score_record(
...     "ada@example.edu",
...     86.5,
...     status="Graded",
...     lateness="26:00:00",
...     submitted="2026-10-07 21:14",
...     questions={
...         "setup": 42,
...         "essay": question_score(44.5, comments="missing units"),
...     },
... )  # doctest: +NORMALIZE_WHITESPACE
{'student': 'ada@example.edu',
 'score': 86.5,
 'status': 'Graded',
 'lateness': '26:00:00',
 'submitted': '2026-10-07 21:14',
 'questions': {'setup': {'score': 42.0, 'comments': None},
               'essay': {'score': 44.5, 'comments': 'missing units'}}}

student
    Email or sid. Students who are not in the roster are skipped, with a
    warning.
score
    The score of the whole assignment, or None if it is not graded yet. It is
    stored as given: it is never calculated from the questions.
status
    Graded, Ungraded, or Missing (nothing was submitted). A missing
    submission without a score gets a grade of 0. By default Graded if there
    is a score, otherwise Ungraded.
lateness
    How late it was submitted, as H:M:S (hours can be more than 24) or a
    timedelta. By default blank, which counts as on time.
submitted
    When it was submitted: a datetime, or any text. Only for your information.
questions
    Scores by question, to explain the score in the grade comments. A question
    is anything you want to list, and can have any name. Give its score, or
    use question_score() to add comments for the student.

Only the student and the score are required:

>>> score_record("12345678", None)  # doctest: +NORMALIZE_WHITESPACE
{'student': '12345678', 'score': None, 'status': 'Ungraded', 'lateness': '',
 'submitted': '', 'questions': {}}

Other types are converted. None, "" and NaN (from pandas) all mean blank, and
blank questions are left out:

>>> from datetime import datetime, timedelta
>>> score_record(
...     12345678,
...     "9.504",
...     lateness=timedelta(days=1, hours=2),
...     submitted=datetime(2026, 10, 7, 21, 14),
...     questions={1: True, 2: float("nan")},
... )  # doctest: +NORMALIZE_WHITESPACE
{'student': '12345678', 'score': 9.5, 'status': 'Graded',
 'lateness': '26:00:00', 'submitted': '2026-10-07T21:14:00',
 'questions': {'1': {'score': 1.0, 'comments': None}}}

>>> score_record("ada@example.edu", 5, status="Late")
Traceback (most recent call last):
courseutils.errors.CourseDataError: ada@example.edu: status must be one of Graded, Ungraded, Missing: 'Late'

Questions
---------

Optional. Max points and titles are shown in the grade comments, in the order
given here:

>>> questions = {
...     "setup": 50,
...     "essay": question_info(title="Short essay", max_points=50),
... }
>>> questions["essay"]
{'title': 'Short essay', 'max_points': 50.0}

A number is short for ``question_info(max_points=...)``. If given, all
questions must be listed, and questions stored earlier that are not are
deleted. If omitted, new questions are added in the order they are found.

What an import changes
----------------------

- A record replaces everything stored for its student and assignment. Other
  students keep what they have.
- Importing the same data again changes nothing: ``last_updated`` is only set
  for students whose data is different.
- If anything is wrong, nothing is stored.
"""

import inspect
import math
import re
import sqlite3 as sql
import warnings
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Mapping

from .db import round_real, savepoint
from .errors import CourseDataError, ScriptError
from .userfile import errors_from, load_file
from .workbook import (
    StudentIndex, check_lateness, check_question_names, format_timedelta)

if TYPE_CHECKING:
    from . import CourseManager

STATUSES = ("Graded", "Ungraded", "Missing")
# in the course directory
SCRIPTS_DIR = "scripts"
SCRIPT_TEMPLATE_PATH = Path(__file__).parent / "scores_script.py.template"


def _is_blank(value: object) -> bool:
    # NaN and pandas' NaT are not equal to themselves
    return value is None or value == "" or value != value


def _number(what: str, value: object) -> float | None:
    if _is_blank(value):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise CourseDataError(f"{what} must be a number: {value!r}") from None
    if math.isnan(number):
        return None
    if math.isinf(number):
        raise CourseDataError(f"{what} must be finite")
    return round_real(number)


def _text(value: object) -> str | None:
    if _is_blank(value):
        return None
    # line endings as they are read back from a workbook
    return str(value).replace("\r\n", "\n").replace("\r", "\n")


def _apply(what: str, helper: Callable[..., dict], data: object) -> dict:
    """Check a plain mapping by passing it to the function that builds it."""
    if not isinstance(data, Mapping):
        raise CourseDataError(f"{what} must be a mapping: {data!r}")
    parameters = inspect.signature(helper).parameters
    if unknown := [key for key in data if key not in parameters]:
        raise CourseDataError(
            f"{what} has unknown keys {unknown}; expected {list(parameters)}")
    for name, parameter in parameters.items():
        if parameter.default is parameter.empty and name not in data:
            raise CourseDataError(f"{what} has no {name}: {dict(data)}")
    try:
        return helper(**data)
    except CourseDataError as error:
        raise CourseDataError(f"{what}: {error}") from None


def question_score(
    score: float | None = None, comments: str | None = None,
) -> dict[str, object]:
    """Return a student's score on a question, with comments for them."""
    return {"score": _number("score", score), "comments": _text(comments)}


def question_info(
    title: str | None = None, max_points: float | None = None,
) -> dict[str, object]:
    """Return the description of a question."""
    return {
        "title": _text(title), "max_points": _number("max_points", max_points)}


def score_record(
    student: str,
    score: float | None,
    *,
    status: str | None = None,
    lateness: str | timedelta | None = None,
    submitted: str | date | None = None,
    questions: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """
    Return the record of one student for ``import_scores``.

    See ``help(courseutils.scores)`` for what each value means.

    :raises CourseDataError: if a value is not valid
    """
    student = str(student).strip()
    score = _number(f"{student}: score", score)
    if _is_blank(status):
        status = "Ungraded" if score is None else "Graded"
    if status not in STATUSES:
        raise CourseDataError(
            f"{student}: status must be one of {', '.join(STATUSES)}: {status!r}")
    if _is_blank(lateness):
        lateness = ""
    elif isinstance(lateness, timedelta):
        lateness = format_timedelta(lateness)
    try:
        check_lateness(lateness)
    except (ValueError, AttributeError, TypeError):
        raise CourseDataError(
            f"{student}: lateness must look like 26:00:00 (H:M:S), or be a "
            f"timedelta: {lateness!r}") from None
    if _is_blank(submitted):
        submitted = ""
    elif isinstance(submitted, date):
        submitted = submitted.isoformat()
    if questions is None:
        questions = {}
    if not isinstance(questions, Mapping):
        raise CourseDataError(
            f"{student}: questions must be a mapping: {questions!r}")
    scores = {}
    for name, value in questions.items():
        if not isinstance(value, Mapping):
            value = {"score": value}
        value = _apply(f"{student}: question {name}", question_score, value)
        if any(item is not None for item in value.values()):
            scores[str(name)] = value
    return {
        "student": student,
        "score": score,
        "status": status,
        "lateness": lateness,
        "submitted": str(submitted),
        "questions": scores,
    }


def _store_questions(
    db_conn: sql.Connection,
    assignment_id: str,
    questions: Mapping[str, object] | None,
    used: Iterable[str],
):
    """Update the ``questions`` of an assignment."""
    existing = [
        name for name, in db_conn.execute(
            "SELECT name FROM questions WHERE assignment_id = ?"
            " ORDER BY position, rowid", (assignment_id,))
    ]
    if questions is None:
        new = [name for name in used if name not in existing]
        check_question_names(assignment_id, [*existing, *new])
        last = db_conn.execute(
            "SELECT coalesce(max(position), 0) FROM questions"
            " WHERE assignment_id = ?", (assignment_id,)).fetchone()[0]
        db_conn.executemany(
            "INSERT INTO questions (assignment_id, name, position)"
            " VALUES (?, ?, ?)",
            [(assignment_id, name, position)
             for position, name in enumerate(new, start=last + 1)])
        return

    if not isinstance(questions, Mapping):
        raise CourseDataError(
            f"{assignment_id}: questions must be a mapping: {questions!r}")
    rows = []
    for position, (name, value) in enumerate(questions.items(), start=1):
        if not isinstance(value, Mapping):
            value = {"max_points": value}
        info = _apply(f"{assignment_id}: question {name}", question_info, value)
        rows.append((
            assignment_id, str(name), position,
            info["title"], info["max_points"]))
    names = [row[1] for row in rows]
    check_question_names(assignment_id, names)
    if unknown := [name for name in used if name not in names]:
        raise CourseDataError(
            f"{assignment_id}: records have scores for questions that are not "
            f"in the given questions: {', '.join(unknown)}")
    db_conn.executemany(
        "DELETE FROM questions WHERE assignment_id = ? AND name = ?",
        [(assignment_id, name) for name in existing if name not in names])
    db_conn.executemany("""
        INSERT INTO questions (assignment_id, name, position, title, max_points)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (assignment_id, name) DO UPDATE SET
          position = excluded.position,
          title = excluded.title,
          max_points = excluded.max_points
    """, rows)


def import_scores(
    db_conn: sql.Connection,
    assignment_id: str,
    records: Iterable[Mapping[str, object]],
    questions: Mapping[str, object] | None = None,
) -> list[str]:
    """
    See :meth:`courseutils.CourseManager.import_scores`.

    >>> from courseutils.db import create_db
    >>> db_conn = create_db()
    >>> _ = db_conn.executescript('''
    ...     INSERT INTO students VALUES
    ...       ('s1', 1, 'Lovelace, Ada', 'Ada Lovelace', 'ada@example.edu',
    ...        NULL, NULL, 'enrolled');
    ...     INSERT INTO assignments (id, type) VALUES ('hw1', 'homework');
    ... ''')
    >>> import_scores(db_conn, "hw1", [
    ...     score_record("ada@example.edu", 9, questions={
    ...         "a": 4, "b": question_score(5, "well done")}),
    ... ], {"a": 5, "b": question_info("Proof", 5)})
    []
    >>> tuple(db_conn.execute(
    ...     "SELECT sid, total_score, status FROM submissions").fetchone())
    ('s1', 9.0, 'Graded')
    >>> [tuple(row) for row in db_conn.execute(
    ...     "SELECT question, score, comments FROM question_scores")]
    [('a', 4.0, None), ('b', 5.0, 'well done')]
    """
    if not db_conn.execute(
            "SELECT 1 FROM assignments WHERE id = ?", (assignment_id,)).fetchone():
        raise CourseDataError(
            f"assignment {assignment_id!r} is not in the assignments sheet; add "
            "it to the workbook before importing its scores")

    students = StudentIndex(db_conn)
    data: dict[str, tuple[dict, dict]] = {}  # submission, question scores
    skipped = []
    for number, record in enumerate(records, start=1):
        what = f"{assignment_id} record {number}"
        record = _apply(what, score_record, record)
        student = record["student"]
        sid = students.find(student)
        if sid is None:
            skipped.append(student)
        elif sid in data:
            raise CourseDataError(f"{what}: {student} has two records")
        else:
            data[sid] = (
                {
                    "total_score": record["score"],
                    "status": record["status"],
                    "submission_time": record["submitted"],
                    "lateness": record["lateness"],
                },
                {
                    name: (value["score"], value["comments"])
                    for name, value in record["questions"].items()
                },
            )

    now = datetime.now().isoformat(timespec="seconds")
    with savepoint(db_conn, "import_scores"):
        _store_questions(
            db_conn, assignment_id, questions,
            dict.fromkeys(name for _, scores in data.values() for name in scores))
        for sid, (submission, scores) in data.items():
            key = (sid, assignment_id)
            old = db_conn.execute(f"""
                SELECT {', '.join(submission)} FROM submissions
                WHERE sid = ? AND assignment_id = ?
            """, key).fetchone()
            old_scores = {
                row["question"]: (row["score"], row["comments"])
                for row in db_conn.execute(
                    "SELECT question, score, comments FROM question_scores"
                    " WHERE sid = ? AND assignment_id = ?", key)
            }
            if old is not None and tuple(old) == tuple(submission.values()) \
                    and old_scores == scores:
                continue
            db_conn.execute(f"""
                INSERT INTO submissions
                  (sid, assignment_id, {', '.join(submission)}, last_updated)
                VALUES (?, ?, {', '.join('?' for _ in submission)}, ?)
                ON CONFLICT (sid, assignment_id) DO UPDATE SET
                  {', '.join(f'{c} = excluded.{c}' for c in submission)},
                  last_updated = excluded.last_updated
            """, (*key, *submission.values(), now))
            db_conn.execute(
                "DELETE FROM question_scores"
                " WHERE sid = ? AND assignment_id = ?", key)
            db_conn.executemany(
                "INSERT INTO question_scores"
                " (sid, assignment_id, question, score, comments)"
                " VALUES (?, ?, ?, ?, ?)",
                [(*key, name, *value) for name, value in scores.items()])

    if skipped:
        warnings.warn(
            f"{assignment_id}: skipped {len(skipped)} students not in the "
            f"roster: {', '.join(skipped)}",
            stacklevel=3,
        )
    return skipped


def script_path(root: Path, assignment_id: str) -> Path:
    """Return where the script with an assignment's scores belongs."""
    return Path(root).resolve() / SCRIPTS_DIR / f"scores_{assignment_id}.py"


def run_script(cm: "CourseManager", assignment_id: str) -> list[str]:
    """
    Store the scores returned by an assignment's script.

    Calls its ``build_records``, and uses its ``QUESTIONS`` if it has any.
    What the script does when run directly is not run.

    :returns: students who are not in the roster, see :func:`import_scores`
    :raises ScriptError: if the script fails
    """
    path = script_path(cm.root, assignment_id)
    module = load_file(path, f"scores_{assignment_id}", ScriptError)
    build_records = getattr(module, "build_records", None)
    if not callable(build_records):
        raise ScriptError(
            f"{path} has no build_records function; run it directly instead")
    with errors_from(path, ScriptError):
        # it may be a generator, which runs while it is read
        records = list(build_records(cm))
    return import_scores(
        cm.db_conn, assignment_id, records, getattr(module, "QUESTIONS", None))


def create_script(root: Path, assignment_id: str) -> Path:
    """
    Write a script to fill in, which stores an assignment's scores.

    It contains the documentation of the import format from this module.

    :param root:  course directory
    :returns: the script, ``scripts/scores_<assignment_id>.py``
    :raises CourseDataError: if it already exists
    """
    if not re.fullmatch(r"[\w .-]+", assignment_id):
        raise CourseDataError(
            f"assignment id {assignment_id!r} cannot be used in a file name")
    path = script_path(root, assignment_id)
    text = SCRIPT_TEMPLATE_PATH.read_text(encoding="utf-8")
    text = text.replace("__IMPORT_FORMAT__", inspect.cleandoc(__doc__))
    text = text.replace("__ASSIGNMENT_ID__", assignment_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8") as file:
            file.write(text)
    except FileExistsError:
        raise CourseDataError(
            f"{path} already exists; delete or rename it to start over") from None
    return path
