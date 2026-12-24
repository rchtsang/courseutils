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
from .scores import import_scores
from .workbook import CourseWorkbook

if TYPE_CHECKING:
    from .canvas import CanvasManager
    from .gradescope import GradescopeManager


RowT = TypeVar("RowT")


class CourseManager:
    """Coordinate local course data, remote services, and grade policies."""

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
        :param grading_path:  Gradescope export directory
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
            else self.root / "exports"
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

        :param force:  save even if the workbook changed on disk since it was
                       loaded or last saved, or appears to be open in Excel
        """
        self.workbook.save(force=force)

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

        A record describes one student::

            {
                "student": "ada@example.edu",  # or the sid
                "score": 86.5,                 # None if ungraded
                # optional:
                "status": "Graded",            # Ungraded, or Missing
                "lateness": "26:00:00",        # or a timedelta
                "submitted": "2026-10-07 21:14",  # or a datetime
                "questions": {
                    "1": 42,
                    "2": {"score": 44.5, "comments": "missing units"},
                },
            }

        The score is what counts; question scores only explain it in the
        grade comments. A record replaces everything stored for its student,
        and other students are not changed. ``last_updated`` is only set for
        students whose data is different. If anything is wrong with a record,
        nothing is stored.

        :param assignment_id:  local assignment ID
        :param records:        one mapping per student
        :param questions:      optional description of all questions, in
            order: their max points, or a mapping with ``title`` and
            ``max_points``. Questions that are not listed are deleted. If
            omitted, new questions in the records are added without either.
        :returns: students who are not in the roster. They are skipped, with a
            warning.
        :raises CourseDataError: if the assignment or a record is invalid
        """
        return import_scores(self.db_conn, assignment_id, records, questions)

    def register_policies(self, policies: Iterable[Policy]):
        """
        Register policies used by subsequent calls to :meth:`build_grades`.

        Policies are held in stable ascending priority order. Every policy
        instance must belong to this course manager and have a unique ID.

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
