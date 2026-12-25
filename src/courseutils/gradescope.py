"""
Read Gradescope exports, through ``cm.gradescope``.

``cm.import_assignment("hw1")`` is all that is needed if an assignment is exactly
one Gradescope assignment. Otherwise, a script (``course script hw1``) can read
exports with :meth:`GradescopeManager.process_scores` and calculate its own
scores.

Exports go in the data directory, ``cm.grading_path``, named by the local assignment id:

- ``scores-hw1.csv``: "Download Grades" as CSV
- ``evaluations-hw1/``: "Export Evaluations", unzipped. Optional: it adds the
  graders' comments.
"""

import re
import sqlite3 as sql
import csv
import warnings
from pathlib import Path

from .errors import GradescopeError
from .scores import import_scores

QUESTION_NAME_PTRN = re.compile(
    r"(?P<q>\d+(?:\.\d+)?)(?::(?P<name>.+))?\s*"
    r"\((?P<points>\d+(?:\.\d+)?) pts\)")

EVAL_FILENAME_PTRN = re.compile(
    r"(?P<q>\d+(?:\.\d+)?)(?:_(?P<title>.+))?\.csv")

def _map_colname(field: str):
    if (m := QUESTION_NAME_PTRN.search(field)):
        return f"q{m.group('q')}"
    elif "(H:M:S)" in field:
        return field.replace("(H:M:S)", '').strip().replace(' ', '_').lower()
    else:
        return field.lower().replace(' ', '_')

_caststr = lambda s: str(s) if s else ''
_castint = lambda s: int(s, 0) if s else 0
_castflt = lambda s: float(s) if s else 0.0

GRADES_COMMON_COLS = [
    ("Name", _caststr),
    # older exports split the name
    ("First Name", _caststr),
    ("Last Name", _caststr),
    ("SID", _caststr),
    ("Email", _caststr),
    ("Sections", _caststr),
    # blank for ungraded submissions; stored as NULL
    ("Total Score", lambda s: float(s) if s else None),
    ("Max Points", _castflt),
    ("Status", _caststr),
    # Gradescope ID, or "external" for data that did not come from Gradescope
    # (None when a row is shorter than the header)
    ("Submission ID", lambda s: (s or '').strip() or None),
    ("Submission Time", _caststr),
    ("Lateness (H:M:S)", _caststr),
    ("View Count", _castint),
    ("Submission Count", _castint),
]

GRADES_COLNAME_MAPPING = {
    _map_colname(c): cast_fn for c, cast_fn in GRADES_COMMON_COLS
}

RUBRIC_COMMON_COLS = [
    ("Assignment Submission ID", _caststr),
    ("Question Submission ID", _caststr),
    ("First Name", _caststr),
    ("Last Name", _caststr),
    ("SID", _caststr),
    ("Email", _caststr),
    ("Sections", _caststr),
    # includes the adjustment
    ("Score", lambda s: float(s) if s else None),
    ("Submission Time", _caststr),
    ("Adjustment", _castflt),
    ("Comments", _caststr),
    ("Grader", _caststr),
    ("Tags", _caststr),
]

RUBRIC_COLNAME_MAPPING = {
    _map_colname(c): cast_fn for c, cast_fn in RUBRIC_COMMON_COLS
}



class GradescopeManager:

    def __init__(
        self,
        grading_path: Path,
        db_conn: sql.Connection,
    ):
        if not grading_path.is_dir():
            raise GradescopeError(
                f"data directory not found: {grading_path}")

        self.grading_path = grading_path
        self.db_conn = db_conn

    def _roster(self) -> set[str]:
        return {
            row['sid'] for row in self.db_conn.execute("SELECT sid FROM students")
        }

    @staticmethod
    def _skipped_row(path: Path, row: dict) -> dict[str, str]:
        name = row.get('name') or ' '.join(
            part for part in (row.get('first_name'), row.get('last_name')) if part
        )
        return {
            'file': str(path),
            'sid': str(row.get('sid') or ''),
            'name': str(name or ''),
            'email': str(row.get('email') or ''),
        }


    @staticmethod
    def process_scores(
        path: Path,
        assignment_id: str,
        roster: set[str] | None = None,
    ) -> dict[str,list[dict]]:
        """
        Process a gradescope-formatted csv scores file

        Submissions have every recognized column (e.g. ``name`` and
        ``email``), and the score on question N as ``qN``. Scores are None if
        blank.

        This does not store anything. For example, to only count question 2:

        >>> from courseutils.example import example_course
        >>> from courseutils.scores import score_record
        >>> cm = example_course()
        >>> data = cm.gradescope.process_scores(
        ...     cm.grading_path / "scores-hw1.csv", "hw1")
        >>> [question["name"] for question in data["questions"]]
        ['1', '2']
        >>> records = [
        ...     score_record(row["sid"], row["q2"], lateness=row["lateness"])
        ...     for row in data["submissions"]]
        >>> [record["score"] for record in records]
        [50.0, 50.0, None]
        >>> cm.import_scores("hw1", records)
        []

        :param      path:               scores csv file
        :type       path:               Path
        :param      assignment_id:      assignment id the scores belong to
        :type       assignment_id:      str
        :param      roster:             student IDs to keep; rows for other
                                        students are skipped. None keeps all.
        :returns:   extracted questions, submissions, and skipped rows
        :rtype:     dict[str,list[dict]]
        """
        if not path.is_file():
            raise GradescopeError(f"scores file not found: {path}")

        question_cols = set()

        def coltype(k, v):
            if k in GRADES_COLNAME_MAPPING:
                return GRADES_COLNAME_MAPPING[k](v)
            elif k in question_cols:
                return float(v) if v else None
            else:
                # unrecognized columns are not stored; keep them as text
                return v

        questions = []
        submissions = []
        skipped = []

        with open(path, 'r', newline='', encoding='utf-8-sig') as f:
            fieldnames = csv.DictReader(f).fieldnames
            if fieldnames is None:
                raise GradescopeError(f"no header row in {path}")

            for fieldname in fieldnames:
                if not (m := QUESTION_NAME_PTRN.search(fieldname)):
                    continue
                question_cols.add(_map_colname(fieldname))
                questions.append(dict(
                    name=m.group('q'),
                    title=(m.group('name') or '').strip() or None,
                    max_points=float(m.group('points')),
                ))

            fieldnames = [ _map_colname(field) for field in fieldnames ]
            reader = csv.DictReader(f, fieldnames=fieldnames)

            for row in reader:
                submission = { k: coltype(k, v) for k, v in row.items() }
                if roster is not None and submission.get('sid') not in roster:
                    skipped.append(GradescopeManager._skipped_row(path, submission))
                    continue
                submission['assignment_id'] = assignment_id
                submissions.append(submission)

        return {
            'questions': questions,
            'submissions': submissions,
            'skipped': skipped,
        }


    @staticmethod
    def process_evaluation(
        path: Path,
        assignment_id: str,
        roster: set[str] | None = None,
    ) -> dict[str,list[dict]]:
        """
        Process one gradescope-exported question evaluation csv file

        :param      path:               evaluation csv file, named like
                                        ``N_Title.csv``
        :type       path:               Path
        :param      assignment_id:      assignment id the question belongs to
        :type       assignment_id:      str
        :param      roster:             student IDs to keep; rows for other
                                        students are skipped. None keeps all.
        :returns:   extracted question scores, and skipped rows
        :rtype:     dict[str,list[dict]]
        """
        if not path.is_file():
            raise GradescopeError(f"evaluation file not found: {path}")
        if not (m := EVAL_FILENAME_PTRN.search(path.name)):
            raise GradescopeError(
                f"evaluation file must be named like 'N_Title.csv': {path}")

        question = m.group('q')

        def coltype(k, v):
            if k in RUBRIC_COLNAME_MAPPING:
                return RUBRIC_COLNAME_MAPPING[k](v)
            else:
                return str(v) if v else ''

        entries = []
        skipped = []
        with open(path, 'r', newline='', encoding='utf-8-sig') as f:
            fieldnames = []
            _fieldnames = csv.DictReader(f).fieldnames
            if _fieldnames is None:
                raise GradescopeError(f"no header row in {path}")

            for field in _fieldnames:
                colname = _map_colname(field)
                if colname in RUBRIC_COLNAME_MAPPING:
                    fieldnames.append(colname)
                else:
                    fieldnames.append(field)

            reader = csv.DictReader(f, fieldnames=fieldnames)
            for row in reader:
                if row[fieldnames[0]] == "Point Values":
                    break
                entry = { k: coltype(k, v) for k, v in row.items() }
                if roster is not None and entry.get('sid') not in roster:
                    skipped.append(GradescopeManager._skipped_row(path, entry))
                    continue
                entries.append(entry)

        return {
            'question_scores': [
                {
                    'sid': entry['sid'],
                    'email': entry['email'],
                    'assignment_id': assignment_id,
                    'question': question,
                    'score': entry['score'],
                    'comments': entry['comments'],
                } for entry in entries
            ],
            'skipped': skipped,
        }

    @staticmethod
    def process_evaluations(
        directory: Path,
        assignment_id: str,
        roster: set[str] | None = None,
    ) -> dict[str,list[dict]]:
        """
        Process a directory of gradescope-exported evaluations for an assignment

        >>> from courseutils.example import example_course
        >>> cm = example_course()
        >>> data = cm.gradescope.process_evaluations(
        ...     cm.grading_path / "evaluations-hw1", "hw1")
        >>> [(row["sid"], row["question"], row["score"], row["comments"])
        ...  for row in data["question_scores"] if row["comments"]]
        [('1002', '2', 50.0, 'missing units')]

        :param      directory:          directory of evaluation csv files
        :type       directory:          Path
        :param      assignment_id:      assignment identifier
        :type       assignment_id:      str
        :param      roster:             student IDs to keep; rows for other
                                        students are skipped. None keeps all.
        :returns:   extracted question scores, and skipped rows
        :rtype:     dict[str,list[dict]]
        """
        if not directory.is_dir():
            raise GradescopeError(
                f"evaluations directory not found: {directory}")

        question_scores = []
        skipped = []
        for path in sorted(directory.glob("*.csv")):
            extracted = GradescopeManager.process_evaluation(
                path, assignment_id, roster)
            question_scores.extend(extracted['question_scores'])
            skipped.extend(extracted['skipped'])

        return {
            'question_scores': question_scores,
            'skipped': skipped,
        }

    def _check_questions(self, assignment_id: str, questions: set[str]):
        """Raise a descriptive error for evaluations of unknown questions."""
        missing = {}
        directory = self.grading_path / f"evaluations-{assignment_id}"
        for path in sorted(directory.glob("*.csv")):
            m = EVAL_FILENAME_PTRN.search(path.name)
            if m.group('q') not in questions:
                missing[path.name] = m.group('q')
        if missing:
            scores_path = self.grading_path / f"scores-{assignment_id}.csv"
            raise GradescopeError(
                f"evaluation files in {directory} refer to questions that are "
                f"not question columns of {scores_path}:\n" + "\n".join(
                    f"  {name} -> {question}"
                    for name, question in missing.items()
                ) + f"\nquestions found: {sorted(questions) or 'none'}\n"
                "question columns must look like 'N: Title (P pts)' and "
                "evaluation files like 'N_Title.csv'"
            )

    def load_assignment_data(self, assignment_id: str) -> list[dict[str, str]]:
        """
        Import the exported Gradescope scores and evaluations of an assignment

        Reads ``scores-<id>.csv`` and, if it exists, ``evaluations-<id>/``.
        Without evaluations, there are question scores but no comments. The
        assignment's questions are replaced by the exported ones.

        Rows for students not in the ``students`` table are skipped and
        reported with a warning.

        :param      assignment_id:      the assignment to process
        :type       assignment_id:      str
        :returns:   skipped rows (file, sid, name, email)
        :rtype:     list[dict[str, str]]
        """
        roster = self._roster()
        scores = self.process_scores(
            self.grading_path / f"scores-{assignment_id}.csv",
            assignment_id, roster)
        skipped = scores['skipped']
        questions = {
            question['name']: {
                'title': question['title'],
                'max_points': question['max_points'],
            } for question in scores['questions']
        }

        evaluated: dict[str, dict[str, dict]] = {}
        directory = self.grading_path / f"evaluations-{assignment_id}"
        if directory.exists():
            evaluations = self.process_evaluations(
                directory, assignment_id, roster)
            self._check_questions(assignment_id, set(questions))
            skipped = skipped + evaluations['skipped']
            for row in evaluations['question_scores']:
                evaluated.setdefault(row['sid'], {})[row['question']] = {
                    'score': row['score'], 'comments': row['comments']}

        records = []
        for submission in scores['submissions']:
            question_scores = {}
            if submission['status'] != 'Missing':
                question_scores = {
                    name: submission[f"q{name}"] for name in questions}
            records.append({
                'student': submission['sid'],
                'score': submission['total_score'],
                'status': submission['status'],
                'lateness': submission['lateness'],
                'submitted': submission['submission_time'],
                'questions': {
                    **question_scores, **evaluated.get(submission['sid'], {})},
            })
        import_scores(self.db_conn, assignment_id, records, questions)

        if skipped:
            students = sorted({
                (row['sid'], row['name'], row['email']) for row in skipped
            })
            warnings.warn(
                f"{assignment_id}: skipped {len(skipped)} rows for "
                f"{len(students)} students not in the roster:\n" + "\n".join(
                    f"  sid={sid!r} name={name!r} email={email!r}"
                    for sid, name, email in students
                ),
                stacklevel=2,
            )
        return skipped
