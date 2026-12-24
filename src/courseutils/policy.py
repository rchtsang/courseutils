"""
Grading policies: rules that turn imported scores into grades.

A policy is registered with a priority, usually by ``configure_policies`` in the
course's config file. Each time grades are built, policies are applied from the
lowest priority to the highest, each seeing the scores as the ones before left
them. Priorities and ids must be unique.

>>> from math import ceil
>>> from datetime import timedelta
>>> from courseutils.example import example_course
>>> from courseutils.models import Grade
>>> cm = example_course()
>>> _ = cm.import_assignment("hw1")      # 1002 submitted 26 hours late
>>> cm.register_policies([
...     SlipDaysPolicy(
...         cm, id="slip-days", priority=10, allowance=timedelta(hours=12),
...         assignment_types=["homework"]),
...     LatePenaltyPolicy(
...         cm, id="late-penalty", priority=20,
...         # 10 points for every started day
...         penalty=lambda score, late: score - 10 * ceil(late / timedelta(days=1)),
...         assignment_types=["homework"]),
... ])
>>> cm.build_grades()
>>> grade = next(g for g in cm.get_rows(Grade)
...              if (g.sid, g.assignment_id) == ("1002", "hw1"))
>>> grade.score
70.0
>>> print(grade.comments)
Q1 (Setup): 30/40
Q2 (Proof): 50/60
  missing units
Slip days used: 12:00:00
Late penalty: 80 -> 70 points

Most policies can be limited with ``assignment_ids``, ``assignment_types`` and
``student_ids``. A grade has to satisfy all that are given.

=========================  ==================================================
:class:`DropPolicy`        excuse students from assignments
:class:`ExtensionPolicy`   forgive some lateness for given students
:class:`SlipDaysPolicy`    forgive lateness until an allowance is used up
:class:`LatePenaltyPolicy` reduce the score for lateness that is left
:class:`AdjustmentPolicy`  add points or a percentage, e.g. a curve
:class:`ClobberPolicy`     replace quiz scores by a better exam percentage
=========================  ==================================================

To write your own, see :class:`Policy`.
"""

from abc import ABC, abstractmethod
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Callable, Iterable, Mapping, NamedTuple

from .errors import PolicyError
from .models import (
    Assignment,
    Operation,
    Question,
    QuestionScore,
    Student,
    Submission,
)

if TYPE_CHECKING:
    from . import CourseManager


class GradeContext(NamedTuple):
    """Imported data available to a grade operation."""

    student: Student
    assignment: Assignment
    submission: Submission
    questions: tuple[Question, ...]
    question_scores: tuple[QuestionScore, ...]
    student_grades: Mapping[str, "GradeState"] = MappingProxyType({})
    """This student's grade states, keyed by assignment ID, as of the start
    of the priority tier currently being applied."""


class GradeState(NamedTuple):
    """The mutable-by-replacement state passed through grade operations."""

    score: float | None
    comments: tuple[str, ...] = ()
    waived_lateness: timedelta = timedelta()
    excused: bool = False


def _question_label(question: Question) -> str:
    """Return e.g. ``Q1.2 (Setup)``, or ``attendance`` for a named question."""
    numbered = question.name.replace('.', '').isdigit()
    label = f"Q{question.name}" if numbered else question.name
    if question.title:
        label += f" ({question.title.strip()})"
    return label


def question_breakdown(context: GradeContext) -> tuple[str, ...]:
    """Describe a student's score on each question, with grader comments.

    Returns one ``<question> (<title>): <score>/<max>`` line per question, in
    question order, each followed by that question's grader comments
    (indented). Questions without a score for this student show ``-``.
    Returns nothing if the student has no question scores.
    """
    scores = {score.question: score for score in context.question_scores}
    if not scores:
        return ()
    lines = []
    for question in sorted(context.questions, key=lambda item: item.position):
        score = scores.get(question.name)
        points = "-" if score is None or score.score is None \
            else f"{score.score:g}"
        if question.max_points is not None:
            points += f"/{question.max_points:g}"
        lines.append(f"{_question_label(question)}: {points}")
        if score is not None and score.comments and score.comments.strip():
            lines.extend(
                f"  {line}" for line in score.comments.strip().splitlines()
            )
    return tuple(lines)


def parse_timedelta(value: str) -> timedelta:
    """Parse Gradescope and Python ``timedelta`` string representations.

    An empty string (e.g. a missing submission) is zero lateness.

    >>> parse_timedelta("26:00:00")
    datetime.timedelta(days=1, seconds=7200)
    """
    if not value.strip():
        return timedelta()
    if ', ' in value:
        day_part, value = value.split(', ', maxsplit=1)
        days = int(day_part.removesuffix(' days').removesuffix(' day'))
    else:
        days = 0
    hours, minutes, seconds = value.split(':')
    return timedelta(
        days=days,
        hours=int(hours),
        minutes=int(minutes),
        seconds=float(seconds),
    )


@dataclass(frozen=True)
class Adjustment:
    """
    A fixed-point or current-score percent adjustment to a grade value.

    >>> 80 + Adjustment(points=5)
    85
    >>> 80 + Adjustment(percent=-10)
    72.0
    """

    points: float | None = None
    percent: float | None = None

    def __post_init__(self):
        """Require exactly one adjustment representation."""
        if (self.points is None) == (self.percent is None):
            raise PolicyError("specify exactly one of points or percent")

    def __add__(self, grade: float | int) -> float:
        """Apply this adjustment when it appears left of a numeric grade.

        A percent value is expressed in percentage points, so ``-10``
        subtracts ten percent of the current grade.
        """
        if not isinstance(grade, (float, int)):
            return NotImplemented
        if self.points is not None:
            return grade + self.points
        return grade * (1 + self.percent / 100)

    def __radd__(self, grade: float | int) -> float:
        """Apply this adjustment when it appears right of a numeric grade."""
        return self + grade

    def to_dict(self) -> dict[str, float]:
        """Return a JSON-serializable representation of this adjustment."""
        if self.points is not None:
            return {'points': self.points}
        return {'percent': self.percent}

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> "Adjustment":
        """Create an adjustment from its serialized operation parameters."""
        points = value.get('points')
        percent = value.get('percent')
        return cls(
            points=float(points) if points is not None else None,
            percent=float(percent) if percent is not None else None,
        )


class Policy(ABC):
    """
    Generate and resolve one ordered type of grade operation.

    To write your own policy, choose a ``type`` and implement two methods.
    ``generate_operations`` says which grades it applies to, and ``apply``
    returns the new state of one of them:

    >>> class MinimumPolicy(Policy):
    ...     type = "minimum"
    ...
    ...     def generate_operations(self):
    ...         for submission in self.submissions():   # those in its scope
    ...             yield Operation(
    ...                 submission.sid, submission.assignment_id, {"score": 50})
    ...
    ...     def apply(self, context, grade, parameters):
    ...         if grade.score is None or grade.score >= parameters["score"]:
    ...             return grade
    ...         return grade._replace(
    ...             score=parameters["score"],
    ...             comments=grade.comments + ("Raised to the minimum",))

    >>> from courseutils.example import example_course
    >>> from courseutils.models import Grade
    >>> cm = example_course()
    >>> _ = cm.import_assignment("hw1")
    >>> cm.register_policies([
    ...     MinimumPolicy(cm, id="minimum", priority=40, assignment_ids=["hw1"])])
    >>> cm.build_grades()
    >>> {g.sid: g.score for g in cm.get_rows(Grade) if g.assignment_id == "hw1"}
    {'1001': 90.0, '1002': 80.0, '1003': 50.0}

    The parameters are stored in the workbook as JSON. ``context`` is a
    :class:`GradeContext` and ``grade`` a :class:`GradeState`.
    """

    type: str

    def __init__(
        self,
        course: "CourseManager",
        id: str,
        priority: int,
        assignment_ids: Iterable[str] | None = None,
        assignment_types: Iterable[str] | None = None,
        student_ids: Iterable[str] | None = None,
    ):
        """
        Configure a policy instance and its optional target scope.

        :param course:            course manager that owns this policy
        :param id:                unique identifier for this policy instance
        :param priority:          operation priority; lower values run first
        :param assignment_ids:    optional assignment IDs to target
        :param assignment_types:  optional assignment types to target
        :param student_ids:       optional student IDs to target
        """
        self.course = course
        self.id = id
        self.priority = priority
        self.assignment_ids = frozenset(assignment_ids or ())
        self.assignment_types = frozenset(assignment_types or ())
        self.student_ids = frozenset(student_ids or ())

    def submissions(self) -> list[Submission]:
        """Return imported submissions within this policy's target scope."""
        assignments = {
            assignment.id: assignment
            for assignment in self.course.get_rows(Assignment)
        }
        return [
            submission
            for submission in self.course.get_rows(Submission)
            if (
                (not self.assignment_ids or submission.assignment_id in self.assignment_ids)
                and (
                    not self.assignment_types
                    or assignments[submission.assignment_id].type in self.assignment_types
                )
                and (not self.student_ids or submission.sid in self.student_ids)
            )
        ]

    @abstractmethod
    def generate_operations(self) -> Iterable[Operation]:
        """Generate operations from the current imported database state."""

    @abstractmethod
    def apply(
        self,
        context: GradeContext,
        grade: GradeState,
        parameters: Mapping[str, object],
    ) -> GradeState:
        """Apply this policy's operation to a grade state."""


class LatePenaltyPolicy(Policy):
    """
    Apply a point deduction for unwaived late submission time.

    ``penalty`` gets the score and the lateness not forgiven by policies before
    it, and returns the new score.

    >>> from math import ceil
    >>> from courseutils.example import example_course
    >>> from courseutils.models import Grade
    >>> cm = example_course()
    >>> _ = cm.import_assignment("hw1")      # 1002 submitted 26 hours late
    >>> def penalty(score, lateness):
    ...     return score - 10 * ceil(lateness / timedelta(days=1))
    >>> cm.register_policies([
    ...     LatePenaltyPolicy(cm, id="late", priority=20, penalty=penalty)])
    >>> cm.build_grades()
    >>> {g.sid: g.score for g in cm.get_rows(Grade) if g.assignment_id == "hw1"}
    {'1001': 90.0, '1002': 60.0, '1003': 0.0}
    """

    type = "late_penalty"

    def __init__(
        self,
        course: "CourseManager",
        id: str,
        priority: int,
        penalty: Callable[[float, timedelta], float],
        assignment_ids: Iterable[str] | None = None,
        assignment_types: Iterable[str] | None = None,
        student_ids: Iterable[str] | None = None,
    ):
        """
        Configure a late-penalty policy.

        :param penalty:           function returning a score for given lateness
        :param assignment_ids:    optional assignment IDs to target
        :param assignment_types:  optional assignment types to target
        :param student_ids:       optional student IDs to target
        """
        super().__init__(
            course,
            id,
            priority,
            assignment_ids,
            assignment_types,
            student_ids,
        )
        self.penalty = penalty

    def generate_operations(self) -> Iterable[Operation]:
        for submission in self.submissions():
            if parse_timedelta(submission.lateness) > timedelta():
                yield Operation(
                    submission.sid,
                    submission.assignment_id,
                    {},
                )

    def apply(self, context, grade, parameters):
        if grade.score is None:
            return grade
        unwaived_lateness = max(
            parse_timedelta(context.submission.lateness) - grade.waived_lateness,
            timedelta(),
        )
        score = self.penalty(grade.score, unwaived_lateness)
        if score == grade.score:
            return grade
        return grade._replace(
            score=score,
            comments=grade.comments + (
                f"Late penalty: {grade.score:g} -> {score:g} points",
            ),
        )


class SlipDaysPolicy(Policy):
    """
    Allocate a student's finite slip-day allowance across late submissions.

    The earliest submissions use it first. This only forgives lateness: it needs
    a :class:`LatePenaltyPolicy` with a higher priority to have an effect.

    >>> from courseutils.example import example_course
    >>> from courseutils.models import Grade
    >>> cm = example_course()
    >>> _ = cm.import_assignment("hw1")      # 1002 submitted 26 hours late
    >>> cm.register_policies([
    ...     SlipDaysPolicy(
    ...         cm, id="slip-days", priority=10, allowance=timedelta(days=3)),
    ...     LatePenaltyPolicy(
    ...         cm, id="late", priority=20,
    ...         penalty=lambda score, lateness: 0 if lateness else score),
    ... ])
    >>> cm.build_grades()
    >>> {g.sid: g.score for g in cm.get_rows(Grade) if g.assignment_id == "hw1"}
    {'1001': 90.0, '1002': 80.0, '1003': 0.0}
    """

    type = "slip_days"

    def __init__(
        self,
        course: "CourseManager",
        id: str,
        priority: int,
        allowance: timedelta,
        assignment_ids: Iterable[str] | None = None,
        assignment_types: Iterable[str] | None = None,
        student_ids: Iterable[str] | None = None,
    ):
        """
        Configure automatic slip-day allocation.

        :param allowance:         lateness available to each student
        :param assignment_ids:    optional assignment IDs to target
        :param assignment_types:  optional assignment types to target
        :param student_ids:       optional student IDs to target
        """
        super().__init__(
            course,
            id,
            priority,
            assignment_ids,
            assignment_types,
            student_ids,
        )
        self.allowance = allowance

    def generate_operations(self) -> Iterable[Operation]:
        submissions_by_student = defaultdict(list)
        for submission in self.submissions():
            submissions_by_student[submission.sid].append(submission)

        for submissions in submissions_by_student.values():
            remaining_lateness = self.allowance
            for submission in sorted(
                submissions,
                key=lambda item: (item.submission_time, item.assignment_id),
            ):
                used_lateness = min(
                    remaining_lateness,
                    parse_timedelta(submission.lateness),
                )
                if used_lateness <= timedelta():
                    continue
                remaining_lateness -= used_lateness
                yield Operation(
                    submission.sid,
                    submission.assignment_id,
                    {'duration': str(used_lateness)},
                )

    def apply(self, context, grade, parameters):
        duration = parse_timedelta(str(parameters['duration']))
        return grade._replace(
            waived_lateness=grade.waived_lateness + duration,
            comments=grade.comments + (f"Slip days used: {duration}",),
        )


class ExtensionPolicy(Policy):
    """
    Grant additional lateness forgiveness to a policy's target scope.

    Like slip days, it needs a :class:`LatePenaltyPolicy` with a higher priority.

    >>> from courseutils.example import example_course
    >>> from courseutils.models import Grade
    >>> cm = example_course()
    >>> _ = cm.import_assignment("hw1")      # 1002 submitted 26 hours late
    >>> cm.register_policies([
    ...     ExtensionPolicy(
    ...         cm, id="extensions", priority=8, extension=timedelta(days=2),
    ...         student_ids=["1002"], assignment_ids=["hw1"]),
    ...     LatePenaltyPolicy(
    ...         cm, id="late", priority=20,
    ...         penalty=lambda score, lateness: 0 if lateness else score),
    ... ])
    >>> cm.build_grades()
    >>> {g.sid: g.score for g in cm.get_rows(Grade) if g.assignment_id == "hw1"}
    {'1001': 90.0, '1002': 80.0, '1003': 0.0}
    """

    type = "extension"

    def __init__(
        self,
        course: "CourseManager",
        id: str,
        priority: int,
        extension: timedelta,
        student_ids: Iterable[str] | None = None,
        assignment_ids: Iterable[str] | None = None,
    ):
        """
        Configure an extension policy.

        :param extension:       lateness forgiven for each target
        :param student_ids:     optional student IDs to target
        :param assignment_ids:  optional assignment IDs to target
        """
        super().__init__(
            course,
            id,
            priority,
            assignment_ids=assignment_ids,
            student_ids=student_ids,
        )
        self.extension = extension

    def generate_operations(self) -> Iterable[Operation]:
        for submission in self.submissions():
            yield Operation(
                submission.sid,
                submission.assignment_id,
                {'duration': str(self.extension)},
            )

    def apply(self, context, grade, parameters):
        duration = parse_timedelta(str(parameters['duration']))
        return grade._replace(
            waived_lateness=grade.waived_lateness + duration,
            comments=grade.comments + (f"Extension: {duration}",),
        )


class AdjustmentPolicy(Policy):
    """
    Add a fixed point adjustment to a policy's target scope.

    >>> from courseutils.example import example_course
    >>> from courseutils.models import Grade
    >>> cm = example_course()
    >>> cm.register_policies([
    ...     AdjustmentPolicy(
    ...         cm, id="curve", priority=30, adjustment=Adjustment(points=2),
    ...         reason="curve", assignment_ids=["midterm"])])
    >>> cm.build_grades()
    >>> {g.sid: g.score for g in cm.get_rows(Grade) if g.assignment_id == "midterm"}
    {'1001': 47.0, '1002': 42.0, '1003': 50.0}
    """

    type = "score_adjustment"

    def __init__(
        self,
        course: "CourseManager",
        id: str,
        priority: int,
        adjustment: Adjustment,
        reason: str = "",
        assignment_ids: Iterable[str] | None = None,
        assignment_types: Iterable[str] | None = None,
        student_ids: Iterable[str] | None = None,
    ):
        """
        Configure a fixed score adjustment.

        :param adjustment:        adjustment applied to each target grade
        :param reason:            optional explanation for final grade comments
        :param assignment_ids:    optional assignment IDs to target
        :param assignment_types:  optional assignment types to target
        :param student_ids:       optional student IDs to target
        """
        super().__init__(
            course,
            id,
            priority,
            assignment_ids,
            assignment_types,
            student_ids,
        )
        self.adjustment = adjustment
        self.reason = reason

    def generate_operations(self) -> Iterable[Operation]:
        for submission in self.submissions():
            yield Operation(
                submission.sid,
                submission.assignment_id,
                {'adjustment': self.adjustment.to_dict(), 'reason': self.reason},
            )

    def apply(self, context, grade, parameters):
        if grade.score is None:
            return grade
        adjustment_data = parameters['adjustment']
        if not isinstance(adjustment_data, Mapping):
            raise PolicyError("score adjustment must be an object")
        adjustment = Adjustment.from_dict(adjustment_data)
        reason = str(parameters.get('reason', ''))
        score = grade.score + adjustment
        comment = f"Score adjustment: {grade.score:g} -> {score:g} points"
        if reason:
            comment += f" ({reason})"
        return grade._replace(
            score=score,
            comments=grade.comments + (comment,),
        )


class DropPolicy(Policy):
    """Excuse specific student submissions, e.g. a quiz dropped for cause.

    Drops are targeted: every student in ``student_ids`` is dropped from
    every assignment in ``assignment_ids``. With neither given, the policy
    generates nothing and only handles manual ``drop`` operations added with
    :meth:`CourseManager.add_operation`. Giving only one is rejected, so a
    drop can never apply to a whole class by accident.

    A dropped grade keeps its score for the record but is marked
    excused, which removes it from the Canvas grade calculation.
    :class:`ClobberPolicy` never clobbers an excused grade or uses an
    excused exam.

    >>> from courseutils.example import example_course
    >>> from courseutils.models import Grade
    >>> cm = example_course()
    >>> cm.register_policies([
    ...     DropPolicy(
    ...         cm, id="medical", priority=5, reason="medical",
    ...         student_ids=["1003"], assignment_ids=["quiz1"])])
    >>> cm.build_grades()
    >>> [(g.sid, g.assignment_id) for g in cm.get_rows(Grade) if g.excused]
    [('1003', 'quiz1')]
    """

    type = "drop"

    def __init__(
        self,
        course: "CourseManager",
        id: str,
        priority: int,
        student_ids: Iterable[str] = (),
        assignment_ids: Iterable[str] = (),
        reason: str = "",
    ):
        """
        Configure a targeted drop.

        :param student_ids:     students receiving the drop
        :param assignment_ids:  assignments dropped for those students
                                (give both, or neither for a handler-only
                                policy)
        :param reason:          optional explanation for final grade comments
        """
        super().__init__(
            course,
            id,
            priority,
            assignment_ids=assignment_ids,
            student_ids=student_ids,
        )
        if bool(self.student_ids) != bool(self.assignment_ids):
            raise PolicyError(
                "drop policies require both student_ids and assignment_ids "
                "(or neither, to only handle manual drops)"
            )
        self.reason = reason

    def generate_operations(self) -> Iterable[Operation]:
        if not self.student_ids:
            return
        for submission in self.submissions():
            yield Operation(
                submission.sid,
                submission.assignment_id,
                {'reason': self.reason},
            )

    def apply(self, context, grade, parameters):
        reason = str(parameters.get('reason', ''))
        comment = "Dropped" + (f" ({reason})" if reason else "")
        return grade._replace(
            excused=True,
            comments=grade.comments + (comment,),
        )


class ClobberPolicy(Policy):
    """Replace quiz scores with a covering exam's percentage when higher.

    Each exam lists the quizzes it covers. When a quiz operation is applied,
    the student's best covering exam percentage (as of this policy's
    priority, so operations with lower priority values are reflected) is
    scaled to the quiz's max points and replaces the quiz score if higher.
    An ungraded (NULL) quiz score counts as 0, so it is always replaced
    when a covering exam can be used. Excused (dropped) quizzes are never
    clobbered, and excused or ungraded exams are never used.

    >>> from courseutils.example import example_course
    >>> from courseutils.models import Grade
    >>> cm = example_course()
    >>> cm.register_policies([
    ...     ClobberPolicy(
    ...         cm, id="clobbers", priority=50, clobbers={"midterm": ["quiz1"]})])
    >>> cm.build_grades()
    >>> {g.sid: g.score for g in cm.get_rows(Grade) if g.assignment_id == "quiz1"}
    {'1001': 9.0, '1002': 8.0, '1003': 9.6}
    """

    type = "clobber"

    def __init__(
        self,
        course: "CourseManager",
        id: str,
        priority: int,
        clobbers: Mapping[str, Iterable[str]],
        student_ids: Iterable[str] | None = None,
    ):
        """
        Configure exam-to-quiz clobbering.

        :param clobbers:     map of exam assignment ID to the quiz assignment
                             IDs that exam may clobber
        :param student_ids:  optional student IDs to target
        """
        exams_by_quiz: dict[str, list[str]] = defaultdict(list)
        for exam_id, quiz_ids in clobbers.items():
            for quiz_id in quiz_ids:
                if quiz_id == exam_id:
                    raise PolicyError(f"{exam_id} cannot clobber itself")
                exams_by_quiz[quiz_id].append(exam_id)
        if not exams_by_quiz:
            raise PolicyError("clobbers must map at least one exam to a quiz")
        super().__init__(
            course,
            id,
            priority,
            assignment_ids=exams_by_quiz,
            student_ids=student_ids,
        )
        self.exams_by_quiz = {
            quiz_id: tuple(exam_ids) for quiz_id, exam_ids in exams_by_quiz.items()
        }
        self._max_points: dict[str, float] | None = None

    def generate_operations(self) -> Iterable[Operation]:
        self._max_points = None  # re-read assignment points on each build
        for submission in self.submissions():
            yield Operation(
                submission.sid,
                submission.assignment_id,
                {'exams': list(self.exams_by_quiz[submission.assignment_id])},
            )

    def max_points(self, assignment_id: str) -> float:
        """Return an assignment's max points, falling back to its questions."""
        if self._max_points is None:
            question_points: dict[str, float] = defaultdict(float)
            for question in self.course.get_rows(Question):
                question_points[question.assignment_id] += question.max_points or 0
            self._max_points = {
                assignment.id: (
                    assignment.max_points
                    if assignment.max_points
                    else question_points.get(assignment.id, 0.0)
                )
                for assignment in self.course.get_rows(Assignment)
            }
        points = self._max_points.get(assignment_id)
        if not points:
            raise PolicyError(f"cannot determine max points for {assignment_id}")
        return points

    def apply(self, context, grade, parameters):
        if grade.excused:
            return grade
        exam_ids = parameters.get('exams', ())
        if isinstance(exam_ids, str) or not isinstance(exam_ids, Iterable):
            raise PolicyError("clobber exams must be a list of assignment IDs")

        best: tuple[float, str] | None = None
        for exam_id in exam_ids:
            exam = context.student_grades.get(str(exam_id))
            if exam is None or exam.excused or exam.score is None:
                continue
            fraction = exam.score / self.max_points(str(exam_id))
            if best is None or fraction > best[0]:
                best = (fraction, str(exam_id))
        if best is None:
            return grade

        fraction, exam_id = best
        score = fraction * self.max_points(context.assignment.id)
        if grade.score is None:
            # an ungraded quiz counts as 0
            original = "0 (ungraded)"
        elif score > grade.score:
            original = f"{grade.score:g}"
        else:
            return grade
        return grade._replace(
            score=score,
            comments=grade.comments + (
                f"Clobbered by {exam_id} ({fraction:.1%}): "
                f"{original} -> {score:g} points",
            ),
        )
