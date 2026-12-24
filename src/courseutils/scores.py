"""Store scores from any source, see :meth:`CourseManager.import_scores`."""

import math
import re
import sqlite3 as sql
import warnings
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Mapping

from .db import round_real, savepoint
from .errors import CourseDataError
from .workbook import (
    StudentIndex, check_lateness, check_question_names, format_timedelta)

STATUSES = ("Graded", "Ungraded", "Missing")
RECORD_KEYS = {
    "student", "score", "status", "lateness", "submitted", "questions"}
SCRIPT_TEMPLATE_PATH = Path(__file__).parent / "scores_script.py.template"


def _check_keys(what: str, data: object, allowed: set[str]):
    if not isinstance(data, Mapping):
        raise CourseDataError(f"{what} must be a mapping: {data!r}")
    if unknown := [key for key in data if key not in allowed]:
        raise CourseDataError(
            f"{what} has unknown keys {unknown}; expected {sorted(allowed)}")


def _number(what: str, value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise CourseDataError(f"{what} must be a number: {value!r}") from None
    if math.isnan(number):  # how pandas represents a missing value
        return None
    if math.isinf(number):
        raise CourseDataError(f"{what} must be finite")
    return round_real(number)


def _text(value: object) -> str | None:
    if value is None:
        return None
    # line endings as they are read back from a workbook
    return str(value).replace("\r\n", "\n").replace("\r", "\n") or None


def _submission(what: str, record: Mapping[str, object]) -> dict[str, object]:
    """Return the ``submissions`` columns of a record."""
    score = _number(f"{what}: score", record["score"])
    status = record.get("status") or ("Ungraded" if score is None else "Graded")
    if status not in STATUSES:
        raise CourseDataError(
            f"{what}: status must be one of {', '.join(STATUSES)}: {status!r}")
    lateness = record.get("lateness")
    if lateness is None:
        lateness = ""
    if isinstance(lateness, timedelta):
        lateness = format_timedelta(lateness)
    try:
        check_lateness(lateness)
    except (ValueError, AttributeError, TypeError) as error:
        raise CourseDataError(f"{what}: {error}") from None
    submitted = record.get("submitted") or ""
    if isinstance(submitted, date):
        submitted = submitted.isoformat()
    return {
        "total_score": score,
        "status": status,
        "submission_time": str(submitted),
        "lateness": lateness,
    }


def _question_scores(
    what: str, scores: object,
) -> dict[str, tuple[float | None, str | None]]:
    """Return ``(score, comments)`` by question, without blank ones."""
    if not isinstance(scores, Mapping):
        raise CourseDataError(f"{what}: questions must be a mapping: {scores!r}")
    result = {}
    for name, value in scores.items():
        where = f"{what}: question {name}"
        comments = None
        if isinstance(value, Mapping):
            _check_keys(where, value, {"score", "comments"})
            comments = _text(value.get("comments"))
            value = value.get("score")
        score = _number(where, value)
        if score is not None or comments is not None:
            result[str(name)] = (score, comments)
    return result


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
        what = f"{assignment_id}: question {name}"
        title = None
        if isinstance(value, Mapping):
            _check_keys(what, value, {"title", "max_points"})
            title = _text(value.get("title"))
            value = value.get("max_points")
        rows.append((
            assignment_id, str(name), position, title,
            _number(f"{what}: max_points", value)))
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
    """See :meth:`courseutils.CourseManager.import_scores`."""
    if not db_conn.execute(
            "SELECT 1 FROM assignments WHERE id = ?", (assignment_id,)).fetchone():
        raise CourseDataError(
            f"assignment {assignment_id!r} is not in the assignments sheet; add "
            "it to the workbook before importing its scores")

    students = StudentIndex(db_conn)
    data: dict[str, tuple[dict, dict]] = {}
    skipped = []
    for number, record in enumerate(records, start=1):
        what = f"{assignment_id} record {number}"
        _check_keys(what, record, RECORD_KEYS)
        if missing := {"student", "score"} - set(record):
            raise CourseDataError(f"{what} has no {', '.join(sorted(missing))}")
        what += f" ({record['student']})"
        parsed = (
            _submission(what, record),
            _question_scores(what, record.get("questions") or {}),
        )
        sid = students.find(record["student"])
        if sid is None:
            skipped.append(str(record["student"]))
        elif sid in data:
            raise CourseDataError(f"{what}: the student has two records")
        else:
            data[sid] = parsed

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


def create_script(root: Path, assignment_id: str) -> Path:
    """
    Write a script that puts an assignment's scores together, to be adapted.

    :param root:  course directory
    :returns: the script, ``scripts/scores_<assignment_id>.py``
    :raises CourseDataError: if it already exists
    """
    if not re.fullmatch(r"[\w .-]+", assignment_id):
        raise CourseDataError(
            f"assignment id {assignment_id!r} cannot be used in a file name")
    path = Path(root) / "scripts" / f"scores_{assignment_id}.py"
    text = SCRIPT_TEMPLATE_PATH.read_text(encoding="utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8") as file:
            file.write(text.replace("__ASSIGNMENT_ID__", assignment_id))
    except FileExistsError:
        raise CourseDataError(
            f"{path} already exists; delete or rename it to start over") from None
    return path
