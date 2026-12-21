import os
import time
import re
import sqlite3 as sql

import canvasapi

from .db import *
from .models import *

STEVENS_SECTION_PTRN = re.compile(
    r"(?P<year>\d{4})"
    r"(?P<session>S|F) "
    r"(?P<subject>\w+) "
    r"(?P<num>\d+)-(?P<sec>\w+)")

class CanvasManager:
    CANVAS_BASE = "https://sit.instructure.com"
    CANVAS_TOKEN = os.environ.get("CANVAS_TOKEN")

    def __init__(
        self,
        course_id: int,
        db_conn: sql.Connection,
    ):
        self.db_conn = db_conn
        self.canvasapi = canvasapi.Canvas(self.CANVAS_BASE, self.CANVAS_TOKEN)
        self.course = self.canvasapi.get_course(course_id)
        if not getattr(self.course, 'apply_assignment_group_weights', False):
            self.course.update(
                course={'apply_assignment_group_weights': True},
            )


    def fetch_student_groups(self) -> dict:
        """
        Loads groups from course and constructs current groupings

        :returns:   dictionary containing groups information
        """
        return {
            g.id: {
                'id': g.id,
                'name': g.name,
                'members': [ u['id'] for u in g.users ],
            } for g in self.course.get_groups(include=['users'])
        }


    def pull_students(self):
        """
        Sync "students" table in sqlite db with current canvas course roster.

        Performs the following:
        1. Students present in the local database, but not on canvas will have
           their status set to 'dropped'
        2. Students present in the local database and canvas will have all data
           updated according to canvas
        3. Students not present in the local database will be added

        Assumptions:
        - Students are only enrolled in 1 canvas section
        - Observer enrollments are auditors
        """
        students = self.course.get_users(
            enrollment_type=['student', 'observer'],
            include=['enrollments'],
        )
        # may contain students from bad sections
        students = { u.id: u for u in students }

        assert students, "canvas returned no students!"

        # prevent pulling students from invalid sections
        lec_sections = [
            Section(**dict(row)) for row in self.db_conn.execute(
                "SELECT * FROM sections").fetchall()
        ]
        lab_sections = [
            LabSection(**dict(row)) for row in self.db_conn.execute(
                "SELECT * FROM lab_sections").fetchall()
        ]
        db_sections = {}
        db_sections.update({ s.id: s for s in lec_sections })
        db_sections.update({ s.id: s for s in lab_sections })

        assert db_sections, "sections must be defined first"

        canvas_sections = {}
        for sec in self.course.get_sections(include=['students']):
            if sec.id not in db_sections:
                continue
            canvas_sections[sec.id] = sec

        student_data = {}
        missing_fields = []
        for u in students.values():
            if all([
                e['course_section_id'] not in db_sections \
                for e in u.enrollments
            ]):
                # skip students in invalid sections
                continue

            sid = getattr(u, 'sis_user_id', None)
            email = getattr(u, 'email', None)
            if not sid or not email:
                missing_fields.append(
                    f"{u.name} (canvas id {u.id}): "
                    f"sis_user_id={sid!r}, email={email!r}"
                )
                continue

            # auditors only have observer enrollments in this course
            status = "audit"
            if any(e['type'] == 'StudentEnrollment' for e in u.enrollments):
                status = "enrolled"

            student_data[u.id] = dict(
                canvas_id=str(u.id),
                sortable_name=str(u.sortable_name),
                name=str(u.name),
                sid=str(sid),
                email=str(email),
                status=status,
                section_id=None,
                lab_section_id=None,
            )

        if missing_fields:
            raise ValueError(
                "canvas users missing SIS id or email "
                "(check token permissions):\n" + "\n".join(missing_fields)
            )

        for sec in canvas_sections.values():
            assert (m := STEVENS_SECTION_PTRN.search(sec.name)), \
                "invalid section name: {}".format(sec.name)
            section_name = m.group('sec')
            key = "lab_section_id" if "L" in section_name else "section_id"

            for student in (getattr(sec, 'students', None) or []):
                if student['id'] in student_data:
                    student_data[student['id']][key] = sec.id

        # assert student_data.keys() == students.keys(), "values to insert != students"

        # drop students not found
        self.db_conn.execute(f"""
            UPDATE students
            SET status = 'dropped'
            WHERE canvas_id NOT IN ({', '.join('?' * len(students))})
        """, tuple(students.keys()))

        update_table('students', self.db_conn, list(student_data.values()), ['canvas_id'])


    GRADE_TOTAL_FIELDS = (
        'current_score',
        'current_grade',
        'final_score',
        'final_grade',
        'unposted_current_score',
        'unposted_final_score',
    )

    def fetch_grades(self) -> list[dict]:
        """
        Fetches the canvas gradebook, one dictionary per student

        Each row holds the student (sid, canvas_id, name, sortable_name,
        email, status), then one entry per canvas assignment in gradebook order
        (by assignment group, then position), keyed by assignment name, then
        the course totals in GRADE_TOTAL_FIELDS. An assignment entry is the
        score, 'EX' when excused, or None when ungraded. Duplicate assignment
        names get the canvas id appended, e.g. "Quiz (1234)".

        Canvas "current" totals ignore ungraded assignments, "final" totals
        count them as 0, and "unposted" totals include grades hidden from
        students. Totals are None when canvas has none.

        Only students in the local "students" table with an active canvas
        student enrollment are included.

        :returns:   gradebook rows, sorted by sortable name
        :rtype:     list[dict]
        """
        students = {
            int(row['canvas_id']): row for row in self.db_conn.execute(
                "SELECT canvas_id, sid, name, sortable_name, email, status "
                "FROM students"
            ).fetchall()
        }

        assignments = []
        groups = self.course.get_assignment_groups(include=['assignments'])
        for group in sorted(groups, key=lambda g: g.position):
            assignments.extend(sorted(
                getattr(group, 'assignments', None) or [],
                key=lambda a: a['position'],
            ))
        names = [a['name'] for a in assignments]
        columns = {
            a['id']: a['name'] if names.count(a['name']) == 1
            else f"{a['name']} ({a['id']})"
            for a in assignments
        }

        rows = {}
        for e in self.course.get_enrollments(
            type=['StudentEnrollment'],
            state=['active'],
            per_page=100,
        ):
            # cross-listed students have one enrollment per section, each
            # carrying the same course totals
            if e.user_id in rows or e.user_id not in students:
                continue
            student = students[e.user_id]
            totals = getattr(e, 'grades', None) or {}
            rows[e.user_id] = {
                'sid': student['sid'],
                'canvas_id': e.user_id,
                'name': student['name'],
                'sortable_name': student['sortable_name'],
                'email': student['email'],
                'status': student['status'],
                **{column: None for column in columns.values()},
                **{field: totals.get(field) for field in self.GRADE_TOTAL_FIELDS},
            }

        if rows and columns:
            for sub in self.course.get_multiple_submissions(
                student_ids=['all'],
                per_page=100,
            ):
                row = rows.get(sub.user_id)
                if row is None or sub.assignment_id not in columns:
                    continue
                if getattr(sub, 'excused', False):
                    value = 'EX'
                else:
                    value = getattr(sub, 'score', None)
                row[columns[sub.assignment_id]] = value

        return sorted(rows.values(), key=lambda r: r['sortable_name'])


    def upload_grades(
        self,
        assignment_id: str,
        include_comments: bool = True,
        timeout: float = 600,
    ) -> canvasapi.progress.Progress:
        """
        Uploads grades from database to canvas

        Only students with status 'enrolled' are uploaded: Canvas rejects the
        whole request if it names a student who is no longer in the course.
        Excused grades are uploaded as excused. Grades with no score (e.g.
        ungraded submissions) are skipped so existing Canvas grades are not
        cleared. The Canvas assignment must be published.

        :param      assignment_id:      the assignment id
        :type       assignment_id:      str
        :param      include_comments:   also post grade comments; Canvas adds
                                        a new comment on every upload
        :type       include_comments:   bool
        :param      timeout:            seconds to wait for Canvas to finish
        :type       timeout:            float
        :returns:   a progress object
        :rtype:     canvasapi.progress.Progress
        """

        grades_cmd = """
            SELECT s.canvas_id, g.score, g.comments, g.excused
            FROM students s
            JOIN grades g
            ON s.sid = g.sid
            WHERE g.assignment_id = ? AND s.status = 'enrolled'
        """
        grade_data = {}
        for r in self.db_conn.execute(grades_cmd, (assignment_id,)).fetchall():
            if r['excused']:
                data = { 'excuse': True }
            elif r['score'] is None:
                continue
            else:
                data = { 'posted_grade': r['score'] }
            if include_comments and r['comments']:
                data['text_comment'] = r['comments']
            grade_data[r['canvas_id']] = data

        canvas_cmd = "SELECT canvas_id FROM assignments WHERE id = ?"
        assert (res := self.db_conn.execute(canvas_cmd, (assignment_id,)).fetchone()), \
            "could not find {}".format(assignment_id)

        canvas_id = int(res['canvas_id'])
        assignment = self.course.get_assignment(canvas_id)
        if not assignment.published:
            # canvas answers an unpublished assignment with a generic
            # "user not authorized to perform that action"
            raise RuntimeError(
                f"canvas assignment for {assignment_id} ({canvas_id}) is not "
                "published; publish it before uploading grades"
            )

        progress = assignment.submissions_bulk_update(grade_data=grade_data)
        deadline = time.monotonic() + timeout
        while True:
            state = getattr(progress, 'workflow_state', None)
            if state == 'completed':
                break
            if state == 'failed':
                raise RuntimeError(
                    f"canvas grade upload failed for {assignment_id}: "
                    f"{getattr(progress, 'message', '')}"
                )
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"canvas grade upload for {assignment_id} did not finish "
                    f"within {timeout} seconds (last state: {state})"
                )
            print(str(progress))
            time.sleep(1)
            progress = progress.query()

        return progress

    def create_assignment_group(
        self,
        type: str,
        weight: float | None = None,
        **kwargs,
    ):
        """Create an assignment group in Canvas and record it locally.

        :param type: assignment type represented by the group
        :param weight: optional percentage of the final grade for this group
        :param kwargs: additional Canvas assignment-group fields
        :returns: the Canvas assignment-group resource
        """
        fields = { 'name': type.title() }
        if weight is not None:
            fields['group_weight'] = weight
        fields.update(kwargs)

        weight = fields.get('group_weight')

        for g in self.course.get_assignment_groups():
            if g.name != fields['name']:
                continue
            if weight is not None and g.group_weight != weight:
                raise ValueError(
                    f"Canvas assignment group {type} has weight "
                    f"{g.group_weight}, not {weight}"
                )
            return g

        assert not self.db_conn.execute(
            "SELECT 1 FROM assignment_groups WHERE type = ?",
            (type,),
        ).fetchone(), \
            "assignment group already exists: {}".format(type)

        group = self.course.create_assignment_group(**fields)
        weight = getattr(group, 'group_weight', weight)
        self.db_conn.execute("""
            INSERT INTO assignment_groups (type, canvas_id, weight)
            VALUES (?, ?, ?)
        """, (type, group.id, weight))

        return group

    def create_assignment(
        self,
        id: str,
        title: str,
        assignment_type: str,
        max_points: float|int,
        gradescope_id: int|None,
        **kwargs,
    ):
        """
        Create a new assignment in the database and add it to canvas

        :param      id:             local db assignment id
        :type       id:             str
        :param      title:          assignment title
        :type       title:          str
        :param      assignment_type: assignment type
        :type       assignment_type: str
        :param      max_points:     assignment point value
        :type       max_points:     float|int
        :param      gradescope_id:  optional assignment id on gradescope
        :type       gradescope_id:  int|None
        """
        fields = {
            'name': title,
            'points_possible': max_points,
        }
        fields.update(kwargs)
        assignment = self.course.create_assignment(assignment=fields)

        self.db_conn.execute("""
            INSERT INTO assignments
              (id, canvas_id, gradescope_id, title, type, max_points)
            VALUES
              (?, ?, ?, ?, ?, ?)
        """, (
            id,
            assignment.id,
            gradescope_id,
            title,
            assignment_type,
            max_points,
        ))

        return assignment

    def delete_assignment(self, id: str):
        """Delete an assignment from Canvas and the local database.

        The Canvas assignment is deleted before its local record so a remote
        failure leaves the local assignment and its related grading data intact.

        :param id: local database assignment ID
        """
        row = self.db_conn.execute(
            "SELECT canvas_id FROM assignments WHERE id = ?",
            (id,),
        ).fetchone()
        assert row, "could not find {}".format(id)

        assignment = self.course.get_assignment(int(row['canvas_id']))
        assignment.delete()
        self.db_conn.execute("DELETE FROM assignments WHERE id = ?", (id,))
