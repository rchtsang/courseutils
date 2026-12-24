import re
import sqlite3 as sql
import csv
import warnings
from datetime import datetime
from pathlib import Path

from .db import get_tablenames, update_table
from .errors import CourseDataError, GradescopeError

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
    ("Score", _castflt),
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
                f"Gradescope export directory not found: {grading_path}")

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

        Submissions keep every recognized column (e.g. ``name`` and
        ``email``), not only the columns of the ``submissions`` table.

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
                return float(v) if v else 0.0
            else:
                # unrecognized columns are not stored; keep them as text
                return v

        questions = []
        submissions = []
        skipped = []

        last_updated = datetime.now().isoformat()

        with open(path, 'r', newline='', encoding='utf-8-sig') as f:
            fieldnames = csv.DictReader(f).fieldnames
            if fieldnames is None:
                raise GradescopeError(f"no header row in {path}")

            for fieldname in fieldnames:
                if not (m := QUESTION_NAME_PTRN.search(fieldname)):
                    continue
                question_cols.add(_map_colname(fieldname))
                questions.append(dict(
                    id=f"{assignment_id}_q{m.group('q')}",
                    assignment_id=assignment_id,
                    title=m.group('name'),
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
                submission['last_updated'] = last_updated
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
        :returns:   extracted rubric items, question scores, applied rubric
                    items, and skipped rows
        :rtype:     dict[str,list[dict]]
        """
        if not path.is_file():
            raise GradescopeError(f"evaluation file not found: {path}")
        if not (m := EVAL_FILENAME_PTRN.search(path.name)):
            raise GradescopeError(
                f"evaluation file must be named like 'N_Title.csv': {path}")

        question_id = f"{assignment_id}_q{m.group('q')}"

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

        rubric_keys = {
            k: i for i, k in enumerate([
                k for k in fieldnames if k not in RUBRIC_COLNAME_MAPPING
            ])
        }
        rubric_items = {}
        for key, i in rubric_keys.items():
            rubric_id = f"{question_id}_r{i}"
            rubric_items[rubric_id] = {
                'id': rubric_id,
                'assignment_id': assignment_id,
                'question_id': question_id,
                'rubric_idx': i,
                'description': key,
            }

        question_scores_keys = [
            'sid', 'score', 'adjustment', 'comments', 'grader', 'tags'
        ]
        question_scores = []
        rubric_items_applied = []

        for entry in entries:
            question_scores.append(dict([
                (k, entry[k]) for k in question_scores_keys
            ] + [
                ('question_id', question_id),
            ]))

            for rubric_id, rubric_info in rubric_items.items():
                if entry[rubric_info['description']] != "true":
                    continue
                rubric_items_applied.append(dict(
                    sid=entry['sid'],
                    assignment_id=assignment_id,
                    rubric_id=rubric_id,
                ))

        return {
            'rubric_items': list(rubric_items.values()),
            'question_scores': question_scores,
            'rubric_items_applied': rubric_items_applied,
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

        :param      directory:          directory of evaluation csv files
        :type       directory:          Path
        :param      assignment_id:      assignment identifier
        :type       assignment_id:      str
        :param      roster:             student IDs to keep; rows for other
                                        students are skipped. None keeps all.
        :returns:   extracted rubric items, question scores, applied rubric
                    items, and skipped rows
        :rtype:     dict[str,list[dict]]
        """
        if not directory.is_dir():
            raise GradescopeError(
                f"evaluations directory not found: {directory}")

        evaluations = list(directory.glob("*.csv"))

        question_scores = []
        rubric_items = []
        rubric_items_applied = []
        skipped = []

        for path in evaluations:
            extracted = GradescopeManager.process_evaluation(
                path, assignment_id, roster)
            question_scores.extend(extracted['question_scores'])
            rubric_items.extend(extracted['rubric_items'])
            rubric_items_applied.extend(extracted['rubric_items_applied'])
            skipped.extend(extracted['skipped'])

        return {
            'question_scores': question_scores,
            'rubric_items': rubric_items,
            'rubric_items_applied': rubric_items_applied,
            'skipped': skipped,
        }

    def _check_references(self, assignment_id: str, data: dict[str, list[dict]]):
        """Raise a descriptive error for data that would violate a foreign key."""
        if not self.db_conn.execute(
            "SELECT 1 FROM assignments WHERE id = ?", (assignment_id,)
        ).fetchone():
            raise CourseDataError(
                f"assignment {assignment_id!r} is not in the assignments table; "
                "add it to the workbook before importing its exports"
            )

        known = {question['id'] for question in data['questions']} | {
            row['id'] for row in self.db_conn.execute(
                "SELECT id FROM questions WHERE assignment_id = ?",
                (assignment_id,),
            )
        }
        missing = {}
        directory = self.grading_path / f"evaluations-{assignment_id}"
        for path in sorted(directory.glob("*.csv")):
            m = EVAL_FILENAME_PTRN.search(path.name)
            question_id = f"{assignment_id}_q{m.group('q')}"
            if question_id not in known:
                missing[path.name] = question_id
        if missing:
            scores_path = self.grading_path / f"scores-{assignment_id}.csv"
            raise GradescopeError(
                f"evaluation files in {directory} refer to questions that are "
                f"not question columns of {scores_path}:\n" + "\n".join(
                    f"  {name} -> {question_id}"
                    for name, question_id in missing.items()
                ) + f"\nquestions found: {sorted(known) or 'none'}\n"
                "question columns must look like 'N: Title (P pts)' and "
                "evaluation files like 'N_Title.csv'"
            )

    def load_assignment_data(self, assignment_id: str) -> list[dict[str, str]]:
        """
        Process assignment data from exported gradescope evaluations and scores
        and update local database tables

        Rows for students not in the ``students`` table are skipped and
        reported with a warning.

        :param      assignment_id:      the assignment to process
        :type       assignment_id:      str
        :returns:   skipped rows (file, sid, name, email)
        :rtype:     list[dict[str, str]]
        """
        roster = self._roster()
        self.db_conn.execute("SAVEPOINT load_assignment_data")
        try:
            scores = self.process_scores(
                self.grading_path / f"scores-{assignment_id}.csv",
                assignment_id, roster)
            evaluations = self.process_evaluations(
                self.grading_path / f"evaluations-{assignment_id}",
                assignment_id, roster)
            submission_cols = get_tablenames(self.db_conn)['submissions']
            scores['submissions'] = [
                {k: v for k, v in submission.items() if k in submission_cols}
                for submission in scores['submissions']
            ]
            skipped = scores.pop('skipped') + evaluations.pop('skipped')
            data = {}
            data.update(scores)
            data.update(evaluations)
            self._check_references(assignment_id, data)

            for table, keys in (
                ('questions', ['id']),
                ('submissions', ['sid', 'assignment_id']),
                ('question_scores', ['sid', 'question_id']),
                ('rubric_items', ['id']),
            ):
                if data[table]:
                    update_table(table, self.db_conn, data[table], keys)

            # rubric_items_applied is different, since it is purely
            # relational.
            # all data for the current assignment needs to be
            # overwritten entirely.
            self.db_conn.execute("""
                DELETE FROM rubric_items_applied
                WHERE assignment_id = ?
            """, (assignment_id,))
            self.db_conn.executemany("""
                INSERT INTO rubric_items_applied
                  (sid, assignment_id, rubric_id)
                VALUES
                  (:sid, :assignment_id, :rubric_id)
            """, data['rubric_items_applied'])
        except Exception:
            self.db_conn.execute(
                "ROLLBACK TO SAVEPOINT load_assignment_data")
            raise
        finally:
            self.db_conn.execute(
                "RELEASE SAVEPOINT load_assignment_data")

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

