import sqlite3 as sql
from contextlib import contextmanager
from typing import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path

from .errors import CourseDataError

DB_SCHEMA_PATH = Path(__file__).parent / "schema.sql"
# the last schema whose workbooks have a sheet per table
LEGACY_SCHEMA_PATH = Path(__file__).parent / "schema_v5.sql"
LEGACY_SCHEMA_VERSION = 5

# Current schema version. ``schema.sql`` always describes this version.
SCHEMA_VERSION = 6

# REAL values (scores, points, weights) are kept to this many decimals.
# Arithmetic leaves float noise (e.g. 101.49999999999999), and xlsx
# stores numbers with 16 significant digits, so unrounded values would not
# survive a save exactly.
REAL_DECIMALS = 2


def round_real(value: float | None) -> float | None:
    """Round a REAL value to :data:`REAL_DECIMALS` places (None stays None)."""
    return None if value is None else round(value, REAL_DECIMALS)

def _columns(db_conn: sql.Connection, table: str) -> set[str]:
    return {row[1] for row in db_conn.execute(f"PRAGMA table_info({table})")}


def _migrate_v2(db_conn: sql.Connection):
    """Add ``grades.excused``."""
    # Idempotent: older courseutils versions reset user_version to 1 when
    # they open a database, so a migrated database may be seen again.
    if 'excused' not in _columns(db_conn, 'grades'):
        db_conn.execute(
            "ALTER TABLE grades ADD COLUMN excused INTEGER NOT NULL DEFAULT 0"
            " CHECK (excused IN (0, 1))"
        )


def _migrate_v3(db_conn: sql.Connection):
    """Store ``submissions.submission_id`` as TEXT, allowing ``'external'``.

    SQLite cannot change a column type in place, so the table is rebuilt
    (https://sqlite.org/lang_altertable.html#otheralter). Foreign keys must
    be off (see :func:`migrate`) so rows in ``grades`` and
    ``grade_operations`` are not cascade-deleted when the old table is
    dropped.
    """
    column_types = {
        row[1]: row[2].upper()
        for row in db_conn.execute("PRAGMA table_info(submissions)")
    }
    if column_types['submission_id'] != 'TEXT':
        db_conn.execute("""
            CREATE TABLE submissions_v3 (
              sid TEXT NOT NULL,
              assignment_id TEXT NOT NULL,
              total_score REAL,
              status TEXT NOT NULL CHECK (status IN ('Graded', 'Ungraded', 'Missing')),
              submission_id TEXT,
              submission_time TEXT NOT NULL,
              lateness TEXT NOT NULL,
              view_count INTEGER,
              submission_count INTEGER,
              last_updated TEXT NOT NULL,

              PRIMARY KEY (sid, assignment_id),

              FOREIGN KEY (sid) REFERENCES students (sid)
                ON UPDATE CASCADE
                ON DELETE CASCADE,

              FOREIGN KEY (assignment_id) REFERENCES assignments (id)
                ON UPDATE CASCADE
                ON DELETE CASCADE
            )
        """)
        db_conn.execute("""
            INSERT INTO submissions_v3
            SELECT sid, assignment_id, total_score, status,
                   CAST(submission_id AS TEXT), submission_time, lateness,
                   view_count, submission_count, last_updated
            FROM submissions
        """)
        db_conn.execute("DROP TABLE submissions")
        db_conn.execute("ALTER TABLE submissions_v3 RENAME TO submissions")
    db_conn.execute("DROP INDEX IF EXISTS unique_submission_id")
    db_conn.execute("""
        CREATE UNIQUE INDEX unique_submission_id
          ON submissions (submission_id)
          WHERE submission_id IS NOT NULL AND submission_id != 'external'
    """)


def _migrate_v4(db_conn: sql.Connection):
    """Allow group submissions: members share one ``submission_id``."""
    db_conn.execute("DROP INDEX IF EXISTS unique_submission_id")


def _migrate_v5(db_conn: sql.Connection):
    """Allow assignments and groups that are not on Canvas yet; add dates."""
    if 'due_at' in _columns(db_conn, 'assignments'):
        return
    # NOT NULL cannot be dropped in place; see _migrate_v3
    db_conn.execute("""
        CREATE TABLE assignments_v5 (
            id TEXT PRIMARY KEY,
            -- NULL until the assignment is synced to canvas
            canvas_id INTEGER UNIQUE,
            gradescope_id INTEGER UNIQUE,
            title TEXT UNIQUE,
            type TEXT NOT NULL CHECK (type IN (
              'homework', 'quiz', 'exam', 'project', 'final', 'midterm', 'lab', 'participation', 'other'
            )),
            max_points REAL,
            -- ISO 8601, in the course's time zone unless a UTC offset is given
            due_at TEXT
              CONSTRAINT "due_at must look like 2026-09-23 23:59"
              CHECK (due_at IS NULL OR (due_at GLOB '[0-9][0-9][0-9][0-9]-*'
           AND datetime(due_at) IS NOT NULL)),
            lock_at TEXT
              CONSTRAINT "lock_at must look like 2026-09-23 23:59"
              CHECK (lock_at IS NULL OR (lock_at GLOB '[0-9][0-9][0-9][0-9]-*'
           AND datetime(lock_at) IS NOT NULL))
        )
    """)
    db_conn.execute("""
        INSERT INTO assignments_v5
          (id, canvas_id, gradescope_id, title, type, max_points)
        SELECT id, canvas_id, gradescope_id, title, type, max_points
        FROM assignments
    """)
    db_conn.execute("DROP TABLE assignments")
    db_conn.execute("ALTER TABLE assignments_v5 RENAME TO assignments")
    db_conn.execute("""
        CREATE TABLE assignment_groups_v5 (
            type TEXT PRIMARY KEY CHECK (type IN (
              'homework', 'quiz', 'exam', 'project', 'final', 'midterm', 'lab', 'participation', 'other'
            )),
            -- NULL until the group is synced to canvas
            canvas_id INTEGER UNIQUE,
            -- percent of the final grade
            weight REAL
        )
    """)
    db_conn.execute("""
        INSERT INTO assignment_groups_v5 (type, canvas_id, weight)
        SELECT type, canvas_id, weight FROM assignment_groups
    """)
    db_conn.execute("DROP TABLE assignment_groups")
    db_conn.execute(
        "ALTER TABLE assignment_groups_v5 RENAME TO assignment_groups")


def _question_order(name: str) -> tuple:
    """Sort key for Gradescope question numbers such as ``1.2``."""
    return tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in name.split('.')
    )


def _migrate_v6(db_conn: sql.Connection):
    """
    Allow scores that do not come from Gradescope.

    Questions are identified by assignment and name instead of an id, grades
    and operations no longer need a submission, and data that only
    Gradescope has (rubrics, submission ids, view counts) is dropped.
    """
    if 'name' in _columns(db_conn, 'questions'):
        return
    for column in ('submission_id', 'view_count', 'submission_count'):
        db_conn.execute(f"ALTER TABLE submissions DROP COLUMN {column}")

    references = """
        FOREIGN KEY (sid) REFERENCES students (sid)
          ON UPDATE CASCADE
          ON DELETE CASCADE,
        FOREIGN KEY (assignment_id) REFERENCES assignments (id)
          ON UPDATE CASCADE
          ON DELETE CASCADE
    """
    db_conn.execute(f"""
        CREATE TABLE grades_v6 (
          sid TEXT NOT NULL,
          assignment_id TEXT NOT NULL,
          score REAL,
          comments TEXT,
          excused INTEGER NOT NULL DEFAULT 0 CHECK (excused IN (0, 1)),
          PRIMARY KEY (sid, assignment_id),
          {references}
        )
    """)
    db_conn.execute("""
        INSERT INTO grades_v6 (sid, assignment_id, score, comments, excused)
        SELECT sid, assignment_id, score, comments, excused FROM grades
    """)
    db_conn.execute("DROP TABLE grades")
    db_conn.execute("ALTER TABLE grades_v6 RENAME TO grades")
    db_conn.execute(f"""
        CREATE TABLE grade_operations_v6 (
          id INTEGER PRIMARY KEY,
          sid TEXT NOT NULL,
          assignment_id TEXT NOT NULL,
          type TEXT NOT NULL,
          priority INTEGER NOT NULL,
          parameters TEXT NOT NULL DEFAULT '{{}}' CHECK (json_valid(parameters)),
          policy TEXT,
          UNIQUE (sid, assignment_id, priority),
          {references}
        )
    """)
    db_conn.execute("""
        INSERT INTO grade_operations_v6
          (id, sid, assignment_id, type, priority, parameters, policy)
        SELECT id, sid, assignment_id, type, priority, parameters, policy
        FROM grade_operations
    """)
    db_conn.execute("DROP TABLE grade_operations")
    db_conn.execute("ALTER TABLE grade_operations_v6 RENAME TO grade_operations")

    # ids were "<assignment_id>_q<number>"
    questions = {}
    for id, assignment_id, title, max_points in db_conn.execute(
            "SELECT id, assignment_id, title, max_points FROM questions"):
        name = id.removeprefix(f"{assignment_id}_q")
        questions[id] = (assignment_id, name, title, max_points)
    scores = [
        (sid, *questions[question_id][:2], score, comments)
        for sid, question_id, score, comments in db_conn.execute(
            "SELECT sid, question_id, score, comments FROM question_scores")
        # scores without a submission were never graded
        if db_conn.execute(
            "SELECT 1 FROM submissions WHERE sid = ? AND assignment_id = ?",
            (sid, questions[question_id][0])).fetchone()
    ]
    for table in (
        "rubric_items_applied", "rubric_items", "question_scores", "questions",
    ):
        db_conn.execute(f"DROP TABLE IF EXISTS {table}")
    db_conn.execute("""
        CREATE TABLE questions (
          assignment_id TEXT NOT NULL,
          name TEXT NOT NULL,
          position INTEGER NOT NULL DEFAULT 0,
          title TEXT,
          max_points REAL,
          PRIMARY KEY (assignment_id, name),
          FOREIGN KEY (assignment_id) REFERENCES assignments (id)
            ON UPDATE CASCADE
            ON DELETE CASCADE
        )
    """)
    db_conn.execute("""
        CREATE TABLE question_scores (
          sid TEXT NOT NULL,
          assignment_id TEXT NOT NULL,
          question TEXT NOT NULL,
          score REAL,
          comments TEXT,
          PRIMARY KEY (sid, assignment_id, question),
          FOREIGN KEY (sid, assignment_id)
            REFERENCES submissions (sid, assignment_id)
            ON UPDATE CASCADE
            ON DELETE CASCADE,
          FOREIGN KEY (assignment_id, question)
            REFERENCES questions (assignment_id, name)
            ON UPDATE CASCADE
            ON DELETE CASCADE
        )
    """)
    positions: dict[str, int] = {}
    for assignment_id, name, title, max_points in sorted(
            questions.values(), key=lambda q: (q[0], _question_order(q[1]))):
        positions[assignment_id] = positions.get(assignment_id, 0) + 1
        db_conn.execute(
            "INSERT INTO questions VALUES (?, ?, ?, ?, ?)",
            (assignment_id, name, positions[assignment_id], title, max_points))
    db_conn.executemany(
        "INSERT INTO question_scores VALUES (?, ?, ?, ?, ?)", scores)


# Idempotent functions upgrading an existing database *to* each version.
# Databases created before migrations existed are at version 1.
MIGRATIONS: dict[int, Callable[[sql.Connection], None]] = {
    2: _migrate_v2,
    3: _migrate_v3,
    4: _migrate_v4,
    5: _migrate_v5,
    6: _migrate_v6,
}


def migrate(db_conn: sql.Connection, target_version: int = SCHEMA_VERSION):
    """Apply pending migrations to an existing database in one transaction."""
    version = db_conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= target_version:
        return
    if version < 1:
        raise RuntimeError(
            f"database has unknown schema version {version}; cannot migrate")
    # foreign_keys cannot change inside a transaction; it is turned back on
    # by the schema script below
    db_conn.execute("PRAGMA foreign_keys = OFF")
    db_conn.execute("BEGIN")
    try:
        for target in range(version + 1, target_version + 1):
            MIGRATIONS[target](db_conn)
        violations = db_conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError(
                f"migration would leave {len(violations)} foreign key "
                f"violations, e.g. {tuple(violations[0])}"
            )
        db_conn.execute(f"PRAGMA user_version = {target_version}")
    except Exception:
        db_conn.execute("ROLLBACK")
        raise
    db_conn.execute("COMMIT")
    if target_version == SCHEMA_VERSION:
        # create tables that are new
        db_conn.executescript(_schema_script())


def _schema_script(path: Path = DB_SCHEMA_PATH) -> str:
    with open(path, 'r') as f:
        return f.read()


def create_db() -> sql.Connection:
    """
    Create an empty in-memory database with the current schema.

    Course data is stored in an xlsx workbook (see
    :mod:`courseutils.workbook`), which is loaded into a database created
    here.

    :returns:   sqlite3.Connection with ``row_factory = sqlite3.Row``
    """
    db_conn = sql.connect(":memory:")
    db_conn.row_factory = sql.Row
    db_conn.executescript(_schema_script())
    db_conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    return db_conn


def create_legacy_db() -> sql.Connection:
    """Create an empty in-memory database for data of older workbooks."""
    db_conn = sql.connect(":memory:")
    db_conn.row_factory = sql.Row
    db_conn.executescript(_schema_script(LEGACY_SCHEMA_PATH))
    db_conn.execute(f"PRAGMA user_version = {LEGACY_SCHEMA_VERSION}")
    return db_conn


def open_sqlite_copy(
    path: Path|str, version: int = SCHEMA_VERSION,
) -> sql.Connection:
    """
    Copy a legacy on-disk sqlite database into memory and migrate the copy.

    The file at ``path`` is only read, never modified. Used to convert
    databases from courseutils < 0.4 into workbooks.

    :param      path:       path to the sqlite database file
    :param      version:    schema version to migrate the copy to
    :returns:   in-memory sqlite3.Connection at that schema version
    """
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"database not found: {path}")
    source = sql.connect(f"file:{path}?mode=ro", uri=True)
    try:
        db_conn = sql.connect(":memory:")
        source.backup(db_conn)
    finally:
        source.close()
    db_conn.row_factory = sql.Row

    existing = db_conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'grades'"
    ).fetchone()
    if not existing:
        raise CourseDataError(f"not a courseutils database: {path}")
    migrate(db_conn, version)
    return db_conn


@contextmanager
def savepoint(db_conn: sql.Connection, name: str) -> Iterator[None]:
    """Undo every database change made in the block if it raises."""
    db_conn.execute(f"SAVEPOINT {name}")
    try:
        yield
    except BaseException:
        db_conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
        raise
    finally:
        db_conn.execute(f"RELEASE SAVEPOINT {name}")


@contextmanager
def discarding(db_conn: sql.Connection, name: str) -> Iterator[None]:
    """Undo everything the block changes, to see what it would do."""
    db_conn.execute(f"SAVEPOINT {name}")
    try:
        yield
    finally:
        db_conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
        db_conn.execute(f"RELEASE SAVEPOINT {name}")


def get_tablenames(db_conn: sql.Connection) -> dict[str,list[str]]:
    """
    Get table names and table column names

    :param      db_conn:    Database connection
    :type       db_conn:    sqlite3.Connection

    :returns:   dictionary mapping table names to column names
    :rtype:     dict[str,list[str]]
    """
    db = db_conn.cursor()

    tblnames = []
    for row in db.execute("SELECT * FROM sqlite_master").fetchall():
        if row['type'] != 'table': continue
        tblnames.append(row['tbl_name'])

    tables = {}
    for tbl_name in tblnames:
        colnames = []
        for row in db.execute(f"PRAGMA table_info('{tbl_name}')").fetchall():
            colnames.append(row['name'])
        tables[tbl_name] = colnames

    return tables


def update_table(
    tbl_name: str,
    db_conn: sql.Connection,
    data: Iterable[Mapping[str,str|int|float|None]],
    keys: Sequence[str],
):
    """
    Updates and/or inserts rows in `tbl_name` from `data`

    Performs (approximately):
    1. UPDATE rows based on matching `keys` columns
    2. INSERT new rows from `data`

    :param      tbl_name:   name of table
    :param      db_conn:    sqlite3.Connection (row_factory as sqlite3.Row)
    :param      data:       iterable of row dictionaries
    :param      keys:       columns that define match scope for updates
    """
    if not isinstance(db_conn, sql.Connection):
        raise TypeError(f"not a sqlite3.Connection: {db_conn!r}")
    if db_conn.row_factory is not sql.Row:
        raise TypeError("db_conn.row_factory must be sqlite3.Row")
    if not (data := list(data)):
        raise ValueError(f"no rows to store in {tbl_name}")
    if not keys:
        raise ValueError("no key columns given")

    tables = get_tablenames(db_conn)

    if tbl_name not in tables:
        raise ValueError(f"no such table: {tbl_name}")

    columns = set(tables[tbl_name])

    for row in data:
        if set(row) != columns:
            raise ValueError(
                f"row for {tbl_name} has the wrong columns\n"
                f"found: {sorted(row)}\nexpected: {sorted(columns)}"
            )

    m = [ k for k in keys if k not in columns ]
    if m:
        raise ValueError(f"key columns not in {tbl_name}: {', '.join(m)}")

    update_cols = [ col for col in columns if col not in keys ]
    if not update_cols:
        raise ValueError(f"no columns to update in {tbl_name}")

    columns_list = ', '.join(columns)
    placeholders = ', '.join('?' for _ in columns)

    match_condition = " AND ".join(
        f"target.{col} IS incoming.{col}" for col in keys)

    db = db_conn.cursor()

    db.execute("DROP TABLE IF EXISTS temp._staging")
    db.execute(f"""
        CREATE TEMP TABLE _staging
        AS
        SELECT {columns_list}
        FROM {tbl_name}
        WHERE 0
    """)
    db.executemany(f"""
        INSERT INTO _staging ({columns_list})
        VALUES ({placeholders})
    """, [
        tuple(row[col] for col in columns) for row in data
    ])
    db.execute("""
        UPDATE {tbl_name} AS target
        SET {set_clause}
        FROM _staging AS incoming
        WHERE {match_condition}
    """.format(
        tbl_name=tbl_name,
        set_clause=', '.join(f"{col} = incoming.{col}" for col in update_cols),
        match_condition=match_condition,
    ))
    db.execute("""
        INSERT INTO {tbl_name} ({columns_list})
        SELECT {selected_cols}
        FROM _staging AS incoming
        WHERE NOT EXISTS (
            SELECT 1 FROM {tbl_name} AS target
            WHERE {match_condition}
        )
    """.format(
        tbl_name=tbl_name,
        columns_list=columns_list,
        selected_cols=', '.join(f"incoming.{col}" for col in columns),
        match_condition=match_condition,
    ))
    db.execute("DROP TABLE _staging")



if __name__ == "__main__":
    # standalone testing
    db_conn = sql.connect(":memory:")
    db_conn.row_factory = sql.Row

    db_conn.execute("CREATE TABLE people (first, last, city, status)")
    db_conn.executemany("INSERT INTO people VALUES (?, ?, ?, ?)", [
        ("Ada", "Lovelace", "London", "inactive"),
        ("Grace", "Hopper", "New York", "active"),
        ("Charles", "Babbage", "London", "active"),
        ("George", "Boole", "Lincoln", "inactive"),
    ])
    data = [
        {'first': "Ada", 'last': "Lovelace", 'city': "Oxford", 'status': "active"},
        {'first': "Charles", 'last': "Babbage", 'city': "London", 'status': "inactive"},
        {'first': "Emile", 'last': "Baudot", 'city': "Paris", 'status': "active"},
        {'first': "Claude", 'last': "Shannon", 'city': "Ann Arbor", 'status': "active"},
    ]
    update_table('people', db_conn, data, ['first', 'last'])
    rows = [
        dict(row) for row in db_conn.execute(
            "SELECT * FROM people ORDER BY last, first").fetchall()
    ]
    for row in rows:
        print(row)

