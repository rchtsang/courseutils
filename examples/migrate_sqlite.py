"""Convert a courseutils <= 0.3 sqlite database into a 0.4 course workbook.

Run with courseutils 0.4 installed, from the course directory:

    uv run python examples/migrate_sqlite.py course.db course.xlsx
    uv run python examples/migrate_sqlite.py course.db course.xlsx --check-grades

1. Converts the database. ``course.db`` is only read, never modified, and
   older schemas are upgraded in the copy.
2. Checks every table in the new workbook against the database. Two
   changes are expected and ignored: empty strings in optional text columns
   become NULL (a blank cell can't hold an empty string; nothing in
   courseutils treats the two differently), and REAL values such as scores
   are rounded to hundredths (e.g. 101.49999999999999 becomes 101.5).
3. With ``--check-grades``, rebuilds grades from the workbook with the
   policies in ``policies.py`` and lists grades that differ from the ones
   last built with the old version. Nothing is saved by this step.
   Differences are expected for ungraded quizzes covered by a
   ``ClobberPolicy``: since 0.3.0 they count as 0 and are clobbered.

Afterwards, update your scripts:

- ``CourseManager(COURSE_ID, Path("course.db"))`` becomes
  ``CourseManager(COURSE_ID, Path("course.xlsx"))``.
- ``cm.db_conn.commit()`` no longer saves anything: use ``cm.save()``, or
  ``with CourseManager(...) as cm:``, which saves when the block ends
  without an error.
- ``cm.gradescope._process_scores(aid, roster)`` (and the two evaluation
  helpers) are now ``GradescopeManager.process_scores(path, aid,
  roster=None)``: public static methods taking the file or directory path.

Keep ``course.db`` until a full weekly cycle has run on the workbook. To go
back, reinstall the old version and use ``course.db`` again; changes made
in the workbook are not copied back.
"""

import argparse
import sys
from pathlib import Path

from courseutils import CourseManager, db
from courseutils.workbook import TABLE_ORDER, convert_sqlite


def normalize(value):
    """Compare as the workbook stores values: '' is NULL, REALs are rounded."""
    if value == "":
        return None
    if isinstance(value, float):
        return db.round_real(value)
    return value


def rows(conn, table: str) -> list[tuple]:
    """All rows of a table, sorted and normalized."""
    return sorted(
        tuple(normalize(value) for value in row)
        for row in conn.execute(f"SELECT * FROM {table}")
    )


def check_tables(old, new) -> bool:
    ok = True
    for table in TABLE_ORDER:
        old_rows, new_rows = rows(old, table), rows(new, table)
        same = old_rows == new_rows
        ok &= same
        print(f"  {table:22} {len(new_rows):6} rows  "
              f"{'ok' if same else 'DIFFERENT'}")
        if not same:
            for row in sorted(set(old_rows) - set(new_rows))[:5]:
                print(f"    only in database: {row}")
            for row in sorted(set(new_rows) - set(old_rows))[:5]:
                print(f"    only in workbook: {row}")
    return ok


def check_grades(old, cm: CourseManager) -> bool:
    from policies import configure_policies

    configure_policies(cm)
    cm.build_grades()
    columns = "sid, assignment_id, score, excused"
    query = f"SELECT {columns} FROM grades"
    before = {
        (row["sid"], row["assignment_id"]):
            (db.round_real(row["score"]), row["excused"])
        for row in old.execute(query)
    }
    after = {
        (row["sid"], row["assignment_id"]): (row["score"], row["excused"])
        for row in cm.db_conn.execute(query)
    }
    changed = sorted(
        key for key in before.keys() | after.keys()
        if before.get(key) != after.get(key)
    )
    if not changed:
        print(f"  all {len(after)} grades match")
        return True
    print(f"  {len(changed)} of {len(after)} grades differ "
          "(sid, assignment: score/excused before -> after):")
    for sid, assignment_id in changed:
        print(f"    {sid}, {assignment_id}: "
              f"{before.get((sid, assignment_id))} -> "
              f"{after.get((sid, assignment_id))}")
    return False


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        epilog="See the top of this file for what to change afterwards.",
    )
    parser.add_argument("database_path", type=Path, help="existing course.db")
    parser.add_argument("workbook_path", type=Path,
                        help="workbook to create, e.g. course.xlsx")
    parser.add_argument(
        "--check-grades", action="store_true",
        help="rebuild grades with policies.py and compare (nothing is saved)")
    args = parser.parse_args()

    if not args.database_path.is_file():
        parser.error(f"{args.database_path} not found")
    if args.workbook_path.suffix.lower() != ".xlsx":
        parser.error("workbook_path must end in .xlsx")
    if args.workbook_path.exists():
        parser.error(f"{args.workbook_path} already exists; "
                     "delete or rename it to convert again")

    print(f"Converting {args.database_path} -> {args.workbook_path}")
    convert_sqlite(args.database_path, args.workbook_path)

    print("Checking tables")
    old = db.open_sqlite_copy(args.database_path)
    # course_id is only used to contact Canvas, which this script never does
    cm = CourseManager(0, args.workbook_path)
    try:
        tables_ok = check_tables(old, cm.db_conn)
        grades_ok = True
        if args.check_grades:
            print("Rebuilding grades with policies.py (not saved)")
            grades_ok = check_grades(old, cm)
    finally:
        cm.close()
        old.close()

    if not tables_ok:
        print(f"\nThe workbook does not match the database. Do not use "
              f"{args.workbook_path}; please report the differences above.")
        return 1
    print(f"\nDone: {args.workbook_path} is ready. {args.database_path} is "
          "unchanged; keep it until the workbook has been used for a while.")
    if not grades_ok:
        print("Review the grade differences above before uploading grades.")
    print("Remember to update your scripts (see the top of "
          "examples/migrate_sqlite.py).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
