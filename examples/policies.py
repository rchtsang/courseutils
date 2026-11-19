from datetime import timedelta

from courseutils import CourseManager
from courseutils.policy import (
    ClobberPolicy,
    DropPolicy,
    LatePenaltyPolicy,
    SlipDaysPolicy,
)


def homework_late_penalty(score: float, lateness: timedelta) -> float:
    """Deduct 20% of the score per late day, capped at 50%."""
    penalty = min(0.2 * (lateness / timedelta(days=1)), 0.5)
    return score * (1 - penalty)


# Each exam may clobber the quizzes it covers. If several exams cover a quiz,
# the student's best exam percentage is used.
QUIZ_CLOBBERS = {
    "midterm": ["quiz1", "quiz2", "quiz3"],
    "final": ["quiz1", "quiz2", "quiz3", "quiz4", "quiz5"],
}

# Priorities (lower runs first; each must be unique):
#   5   drops (manual, via cm.add_operation(sid, quiz, "drop", 5, {...}))
#   10  homework slip days
#   20  homework late penalty
#   30  manual score adjustments (register an AdjustmentPolicy to handle them)
#   50  quiz clobbers: see exam scores after everything above
DROP_PRIORITY = 5
CLOBBER_PRIORITY = 50


def configure_policies(cm: CourseManager) -> None:
    """Register the policies required whenever this course rebuilds grades."""
    cm.register_policies([
        # Handler for targeted drops granted with:
        #   cm.add_operation("12345678", "quiz2", "drop", DROP_PRIORITY,
        #                    {"reason": "medical"})
        DropPolicy(cm, id="quiz-drops", priority=DROP_PRIORITY),
        SlipDaysPolicy(
            cm,
            id="homework-slip-days",
            priority=10,
            allowance=timedelta(days=3),
            assignment_types=("homework",),
        ),
        LatePenaltyPolicy(
            cm,
            id="homework-late-penalty",
            priority=20,
            penalty=homework_late_penalty,
            assignment_types=("homework",),
        ),
        ClobberPolicy(
            cm,
            id="quiz-clobbers",
            priority=CLOBBER_PRIORITY,
            clobbers=QUIZ_CLOBBERS,
        ),
    ])
