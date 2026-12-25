"""
Manage a course's roster, assignments and grades from Python.

For the ``course`` command, see ``man course``. This is about scripts and
notebooks. Everything starts with a :class:`CourseManager`. In a course directory
made by ``course setup``::

    from courseutils.config import find_config, load_config

    with load_config(find_config()).open() as cm:
        cm.import_assignment("hw1")
        cm.build_grades()
    # the workbook is saved here, unless something failed

``course repl`` opens it interactively. To try things without a course, there is a
made-up one, which the examples in this documentation use:

>>> from courseutils.example import example_course
>>> cm = example_course()
>>> _ = cm.import_assignment("hw1")
>>> cm.build_grades()
>>> from courseutils.models import Grade
>>> [(g.sid, g.score) for g in cm.get_rows(Grade) if g.assignment_id == "hw1"]
[('1001', 90.0), ('1002', 80.0), ('1003', 0.0)]

Where to look
-------------

Read these with ``python -m pydoc <name>``, or ``help(<name>)`` in Python. In
IPython, ``cm.build_grades?`` shows a single function.

courseutils.CourseManager
    Load and save the workbook, read its data, import scores, record manual
    operations and build grades.
courseutils.scores
    The format of imported scores, and functions that build it.
courseutils.policy
    Grading policies: slip days, late penalties, drops, ..., and how to write
    your own.
courseutils.canvas
    ``cm.canvas``: roster, assignments and grades on Canvas.
courseutils.gradescope
    ``cm.gradescope``: read Gradescope exports.
courseutils.models
    The rows returned by ``cm.get_rows()``.
courseutils.checks
    What is inconsistent, such as grades that were not uploaded.
courseutils.config
    Find and open a course directory.
courseutils.example
    The example course.
"""

import json
from collections import defaultdict
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Iterable, Mapping, TypeVar

from . import db
from .errors import CourseDataError, PolicyError
from .models import (
    Assignment,
    Grade,
    GradeOperation,
    Question,
    QuestionScore,
    Student,
    Submission,
    TABLE_NAMES,
)
from .policy import GradeContext, GradeState, Policy, question_breakdown
from .scores import import_scores, run_script, script_path
from .workbook import CourseWorkbook

if TYPE_CHECKING:
    from .canvas import CanvasManager
    from .gradescope import GradescopeManager


RowT = TypeVar("RowT")


class CourseManager:
    """
    A course: its workbook, grading policies, Canvas and Gradescope.

    Usually opened with ``load_config(find_config()).open()``, which registers
    the policies of the config file.

    The data is in ``db_conn``, a sqlite3 connection to an in-memory copy of the
    workbook. Reading and changing it with SQL is fine; the tables are
    described in ``schema.sql``.

    >>> from courseutils.example import example_course
    >>> cm = example_course()
    >>> cm.db_conn.execute(
    ...     "SELECT max(total_score) FROM submissions"
    ...     " WHERE assignment_id = 'midterm'").fetchone()[0]
    48.0

    Nothing reaches the file until :meth:`save`, or the end of a ``with`` block
    that did not fail.
    """

    def __init__(
        self,
        course_id: int,
        path: Path,
        root: Path|None = None,
        grading_path: Path|None = None,
    ):
        """
        Load a course workbook without contacting remote services.

        The workbook is read into an in-memory SQLite database
        (``db_conn``). Changes are written back by :meth:`save`, or when a
        ``with CourseManager(...) as cm:`` block exits without an error.
        A missing workbook starts empty and is created on the first save.

        Canvas and Gradescope managers are initialized only when their
        corresponding properties are accessed.

        :param course_id:     Canvas course identifier
        :param path:          course workbook (``.xlsx``)
        :param root:          base path for course files
        :param grading_path:  directory for files with student data, such as
            Gradescope exports; defaults to ``data`` in ``root``
        """
        path = Path(path)
        if path.suffix.lower() != ".xlsx":
            hint = (
                "; convert an existing sqlite database once with "
                "courseutils.workbook.convert_sqlite(db_path, xlsx_path)"
                if path.suffix.lower() in {".db", ".sqlite", ".sqlite3"} else ""
            )
            raise CourseDataError(f"course data must be an .xlsx workbook: {path}{hint}")
        self.course_id = course_id
        self.path = path
        self.root = Path.cwd() if not root else root
        self.grading_path = grading_path if grading_path \
            else self.root / "data"
        self.workbook = CourseWorkbook.load(self.path)
        self.db_conn = self.workbook.conn
        self._canvas = None
        self._gradescope = None
        self._policies: list[Policy] = []

    def save(self, force: bool = False):
        """
        Write the course data back to the workbook.

        The previous file is kept as ``<name>.bak``. If the workbook cannot
        be saved, the data goes to ``<name>.unsaved`` and an error is raised.

        >>> from courseutils.example import example_course
        >>> cm = example_course()
        >>> _ = cm.import_assignment("hw1")
        >>> cm.modified
        True
        >>> cm.save()
        >>> cm.modified
        False

        :param force:  save even if the workbook changed on disk since it was
                       loaded or last saved, or appears to be open in Excel
        """
        self.workbook.save(force=force)

    @property
    def modified(self) -> bool:
        """
        Whether data may have changed since it was loaded or last saved.

        Changes that were undone again also count.
        """
        return self.workbook.modified

    def close(self):
        """Discard unsaved changes and close the in-memory database."""
        self.workbook.close()

    def __enter__(self) -> "CourseManager":
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            if exc_type is None:
                self.save()
        finally:
            self.close()

    @property
    def canvas(self) -> "CanvasManager":
        """Return the Canvas manager, initializing it on first access."""
        if self._canvas is None:
            from .canvas import CanvasManager
            self._canvas = CanvasManager(self.course_id, self.db_conn)
        return self._canvas

    @property
    def gradescope(self) -> "GradescopeManager":
        """Return the Gradescope manager, initializing it on first access."""
        if self._gradescope is None:
            from .gradescope import GradescopeManager
            self._gradescope = GradescopeManager(
                self.grading_path,
                self.db_conn,
            )
        return self._gradescope

    def get_rows(self, row_type: type[RowT]) -> list[RowT]:
        """
        Read all rows for a typed database model.

        >>> from courseutils.example import example_course
        >>> from courseutils.models import Student
        >>> cm = example_course()
        >>> cm.get_rows(Student)[0].email
        'ada@example.edu'

        :param row_type: a named-tuple model from ``courseutils.models``
        :returns: rows decoded into instances of ``row_type``
        """
        try:
            table = TABLE_NAMES[row_type]
        except KeyError as error:
            raise ValueError(f"unsupported row type: {row_type}") from error
        return [
            row_type(**dict(row))
            for row in self.db_conn.execute(f"SELECT * FROM {table}")
        ]

    def import_scores(
        self,
        assignment_id: str,
        records: Iterable[Mapping[str, object]],
        questions: Mapping[str, object] | None = None,
    ) -> list[str]:
        """
        Store scores of an assignment, wherever they come from.

        ``help(courseutils.scores)`` documents the format of the records and
        questions, and has functions that build them. In short::

            cm.import_scores("hw1", [
                score_record("ada@example.edu", 86.5, questions={"essay": 40}),
            ])

        Only the given students change:

        >>> from courseutils.example import example_course
        >>> from courseutils.models import Submission
        >>> from courseutils.scores import score_record
        >>> cm = example_course()
        >>> cm.import_scores("quiz1", [score_record("niklaus@example.edu", 7)])
        []
        >>> [(s.sid, s.total_score) for s in cm.get_rows(Submission)
        ...  if s.assignment_id == "quiz1"]
        [('1001', 9.0), ('1002', 6.0), ('1003', 7.0)]

        :param assignment_id:  local assignment ID
        :param records:        one record per student
        :param questions:      optional description of all questions, in order
        :returns: students who are not in the roster. They are skipped, with a
            warning.
        :raises CourseDataError: if the assignment or a record is invalid.
            Nothing is stored.
        """
        return import_scores(self.db_conn, assignment_id, records, questions)

    def import_assignment(self, assignment_id: str) -> tuple[Path, list[str]]:
        """
        Store the scores of an assignment from its script or Gradescope export.

        Its script (``scripts/scores_<id>.py``) is used if there is one, since
        it may itself read the export. Otherwise ``scores-<id>.csv`` in the
        data directory is.

        >>> from courseutils.example import example_course
        >>> cm = example_course()
        >>> source, skipped = cm.import_assignment("hw1")
        >>> source.name, skipped
        ('scores-hw1.csv', [])

        :returns: the file that was used, and the students in it who are not
            in the roster. They are skipped, with a warning.
        :raises CourseDataError: if the assignment is unknown, or has neither
        """
        if not self.db_conn.execute(
                "SELECT 1 FROM assignments WHERE id = ?",
                (assignment_id,)).fetchone():
            raise CourseDataError(
                f"assignment {assignment_id!r} is not in the assignments sheet "
                f"of {self.path}")
        script = script_path(self.root, assignment_id)
        if script.is_file():
            return script, run_script(self, assignment_id)
        export = self.grading_path / f"scores-{assignment_id}.csv"
        if export.is_file():
            rows = self.gradescope.load_assignment_data(assignment_id)
            return export, sorted({row["email"] or row["sid"] for row in rows})
        raise CourseDataError(
            f"no scores found for {assignment_id}: there is no Gradescope export "
            f"{export}, and no script {script} (`course script "
            f"{assignment_id}` creates one)")

    def register_policies(self, policies: Iterable[Policy]):
        """
        Register policies used by subsequent calls to :meth:`build_grades`.

        Policies are held in stable ascending priority order. Every policy
        instance must belong to this course manager and have a unique ID.

        This replaces the policies registered before. In a course directory,
        ``configure_policies`` in the config file calls it.

        >>> from datetime import timedelta
        >>> from courseutils.example import example_course
        >>> from courseutils.policy import DropPolicy, SlipDaysPolicy
        >>> cm = example_course()
        >>> cm.register_policies([
        ...     DropPolicy(cm, id="drops", priority=5),
        ...     SlipDaysPolicy(
        ...         cm, id="slip-days", priority=10,
        ...         allowance=timedelta(days=3), assignment_types=["homework"]),
        ... ])

        :param policies: instantiated policy objects
        """
        policies = list(policies)
        if any(policy.course is not self for policy in policies):
            raise PolicyError("policy belongs to a different course manager")
        if len({policy.id for policy in policies}) != len(policies):
            raise PolicyError("policy IDs must be unique")
        # grade_operations enforces UNIQUE (sid, assignment_id, priority)
        if len({policy.priority for policy in policies}) != len(policies):
            raise PolicyError("policy priorities must be unique")
        self._policies = sorted(policies, key=lambda policy: policy.priority)

    def add_operation(
        self,
        sid: str,
        assignment_id: str,
        type: str,
        priority: int,
        parameters: Mapping[str, object],
    ) -> int:
        """
        Persist a manually entered grade operation.

        Manual operations have no generating policy and survive policy
        regeneration. The operation type must be handled by a registered
        policy before :meth:`build_grades` can resolve it. If the student has
        no submission yet, it takes effect once there is one.

        For example, to excuse a student from a quiz:

        >>> from courseutils.example import example_course
        >>> from courseutils.models import Grade
        >>> from courseutils.policy import DropPolicy
        >>> cm = example_course()
        >>> cm.register_policies([DropPolicy(cm, id="drops", priority=5)])
        >>> operation = cm.add_operation(
        ...     "1003", "quiz1", "drop", 5, {"reason": "medical"})
        >>> cm.build_grades()
        >>> [(g.sid, g.comments) for g in cm.get_rows(Grade) if g.excused]
        [('1003', 'Dropped (medical)')]

        To undo it, delete the row from ``grade_operations``.

        :param sid:            student ID
        :param assignment_id:  local assignment ID
        :param type:           operation type to apply
        :param priority:       lower values apply first
        :param parameters:     JSON-serializable operation configuration
        :returns: inserted operation ID
        """
        cursor = self.db_conn.execute("""
            INSERT INTO grade_operations
              (sid, assignment_id, type, priority, parameters, policy)
            VALUES
              (?, ?, ?, ?, ?, NULL)
        """, (
            sid,
            assignment_id,
            type,
            priority,
            json.dumps(parameters, sort_keys=True),
        ))
        return cursor.lastrowid

    def build_grades(self):
        """
        Regenerate policy operations and final grades in a savepoint.

        Generated operations are replaced, manual operations are retained,
        and every final grade is rebuilt from imported source data. This
        method does not commit the surrounding database transaction.

        Operations are applied one priority tier at a time (lowest first)
        across all submissions. Within a tier, each operation sees the
        student's other grades as they were at the start of that tier via
        ``GradeContext.student_grades``.

        Grade comments start with a per-question breakdown and grader
        comments (see :func:`courseutils.policy.question_breakdown`),
        followed by a note from each operation that changed the grade.

        Initial scores come from ``submissions.total_score``. Missing
        submissions start at 0 and ungraded submissions start as ``None``.
        Final scores are rounded to hundredths (``db.REAL_DECIMALS``).

        >>> from courseutils.example import example_course
        >>> from courseutils.models import Grade
        >>> cm = example_course()
        >>> _ = cm.import_assignment("hw1")
        >>> cm.build_grades()
        >>> grade = next(
        ...     g for g in cm.get_rows(Grade)
        ...     if (g.sid, g.assignment_id) == ("1002", "hw1"))
        >>> grade.score
        80.0
        >>> print(grade.comments)
        Q1 (Setup): 30/40
        Q2 (Proof): 50/60
          missing units
        """
        policies_by_id = {policy.id: policy for policy in self._policies}
        policies_by_type: dict[str, Policy] = {}
        for policy in self._policies:
            existing = policies_by_type.get(policy.type)
            if existing is not None and type(existing) is not type(policy):
                raise PolicyError(
                    f"multiple policy classes handle operation type {policy.type}"
                )
            policies_by_type.setdefault(policy.type, policy)

        self.db_conn.execute("SAVEPOINT build_grades")
        try:
            self.db_conn.execute(
                "DELETE FROM grade_operations WHERE policy IS NOT NULL")
            manual_keys = {
                (operation.sid, operation.assignment_id, operation.priority):
                    operation.id
                for operation in self.get_rows(GradeOperation)
            }
            for policy in self._policies:
                rows = []
                for operation in policy.generate_operations():
                    key = (operation.sid, operation.assignment_id, policy.priority)
                    if key in manual_keys:
                        raise PolicyError(
                            f"policy {policy.id} generated an operation for "
                            f"{operation.sid}/{operation.assignment_id} at "
                            f"priority {policy.priority}, which conflicts with "
                            f"manual operation {manual_keys[key]}"
                        )
                    rows.append((
                        operation.sid,
                        operation.assignment_id,
                        policy.type,
                        policy.priority,
                        json.dumps(operation.parameters, sort_keys=True),
                        policy.id,
                    ))
                self.db_conn.executemany("""
                    INSERT INTO grade_operations
                      (sid, assignment_id, type, priority, parameters, policy)
                    VALUES
                      (?, ?, ?, ?, ?, ?)
                """, rows)

            students = {student.sid: student for student in self.get_rows(Student)}
            assignments = {
                assignment.id: assignment
                for assignment in self.get_rows(Assignment)
            }
            questions_by_assignment = defaultdict(list)
            for question in self.get_rows(Question):
                questions_by_assignment[question.assignment_id].append(question)
            question_scores = defaultdict(list)
            for question_score in self.get_rows(QuestionScore):
                question_scores[
                    question_score.sid, question_score.assignment_id
                ].append(question_score)

            submissions = {
                (submission.sid, submission.assignment_id): submission
                for submission in self.get_rows(Submission)
            }
            contexts: dict[tuple[str, str], GradeContext] = {}
            # grade states per student, keyed by assignment ID
            states: dict[str, dict[str, GradeState]] = defaultdict(dict)
            for (sid, assignment_id), submission in submissions.items():
                contexts[(sid, assignment_id)] = GradeContext(
                    student=students[sid],
                    assignment=assignments[assignment_id],
                    submission=submission,
                    questions=tuple(questions_by_assignment[assignment_id]),
                    question_scores=tuple(question_scores[sid, assignment_id]),
                )
                score = submission.total_score
                if score is None and submission.status == 'Missing':
                    score = 0.0
                states[sid][assignment_id] = GradeState(
                    score=score,
                    comments=question_breakdown(contexts[(sid, assignment_id)]),
                )

            # Apply operations one priority tier at a time across all
            # submissions, so operations can read other grades of the same
            # student (e.g. clobbers) as of the start of their tier.
            operations_by_priority = defaultdict(list)
            for operation in self.get_rows(GradeOperation):
                operations_by_priority[operation.priority].append(operation)
            for priority in sorted(operations_by_priority):
                snapshots = {
                    sid: MappingProxyType(dict(student_states))
                    for sid, student_states in states.items()
                }
                for operation in sorted(
                    operations_by_priority[priority],
                    key=lambda item: item.id,
                ):
                    if operation.policy is None:
                        policy = policies_by_type.get(operation.type)
                    else:
                        policy = policies_by_id.get(operation.policy)
                    if policy is None:
                        raise PolicyError(
                            f"no registered policy handles operation {operation.id}"
                        )
                    if policy.type != operation.type:
                        raise PolicyError(
                            f"policy {policy.id} cannot handle operation {operation.id}"
                        )
                    parameters = json.loads(operation.parameters)
                    if not isinstance(parameters, dict):
                        raise PolicyError(
                            f"operation {operation.id} parameters must be an object"
                        )
                    context = contexts.get(
                        (operation.sid, operation.assignment_id))
                    if context is None:
                        # recorded before the student has a submission
                        continue
                    context = context._replace(
                        student_grades=snapshots[operation.sid])
                    states[operation.sid][operation.assignment_id] = policy.apply(
                        context,
                        states[operation.sid][operation.assignment_id],
                        parameters,
                    )

            grades = []
            for sid, assignment_id in submissions:
                grade = states[sid][assignment_id]
                grades.append(Grade(
                    sid=sid,
                    assignment_id=assignment_id,
                    score=db.round_real(grade.score),
                    comments='\n'.join(grade.comments) or None,
                    excused=int(grade.excused),
                ))

            self.db_conn.execute("DELETE FROM grades")
            self.db_conn.executemany("""
                INSERT INTO grades (sid, assignment_id, score, comments, excused)
                VALUES (?, ?, ?, ?, ?)
            """, grades)
        except Exception:
            self.db_conn.execute("ROLLBACK TO SAVEPOINT build_grades")
            raise
        finally:
            self.db_conn.execute("RELEASE SAVEPOINT build_grades")
