PRAGMA foreign_keys = ON;
-- user_version is set by courseutils.db (see db.SCHEMA_VERSION, db.MIGRATIONS)

-- canvas course sections
CREATE TABLE IF NOT EXISTS sections (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  time TEXT NOT NULL,
  location TEXT NOT NULL
);

-- lab sections
CREATE TABLE IF NOT EXISTS lab_sections (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  time TEXT NOT NULL,
  location TEXT NOT NULL
);

-- student information
CREATE TABLE IF NOT EXISTS students (
  sid TEXT PRIMARY KEY,
  canvas_id INTEGER NOT NULL UNIQUE,
  sortable_name TEXT NOT NULL,
  name TEXT NOT NULL,
  email TEXT NOT NULL UNIQUE,
  section_id INTEGER,
  lab_section_id INTEGER,
  status TEXT NOT NULL
    CHECK (status IN ('enrolled', 'audit', 'dropped')),

  FOREIGN KEY (section_id) REFERENCES sections (id)
    ON UPDATE CASCADE
    ON DELETE SET NULL,

  FOREIGN KEY (lab_section_id) REFERENCES lab_sections (id)
    ON UPDATE CASCADE
    ON DELETE SET NULL
);

-- define and link assignments to canvas/gradescope
CREATE TABLE IF NOT EXISTS assignments (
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
);

-- define and link assignment groups to canvas
CREATE TABLE IF NOT EXISTS assignment_groups (
  type TEXT PRIMARY KEY CHECK (type IN (
    'homework', 'quiz', 'exam', 'project', 'final', 'midterm', 'lab', 'participation', 'other'
  )),
  -- NULL until the group is synced to canvas
  canvas_id INTEGER UNIQUE,
  -- percent of the final grade
  weight REAL
);

-- one student's work on an assignment, wherever its scores come from
CREATE TABLE IF NOT EXISTS submissions (
  sid TEXT NOT NULL,
  assignment_id TEXT NOT NULL,
  total_score REAL,
  status TEXT NOT NULL CHECK (status IN ('Graded', 'Ungraded', 'Missing')),
  submission_time TEXT NOT NULL,
  lateness TEXT NOT NULL,
  -- when courseutils last stored a change to this submission
  last_updated TEXT NOT NULL,

  PRIMARY KEY (sid, assignment_id),

  FOREIGN KEY (sid) REFERENCES students (sid)
    ON UPDATE CASCADE
    ON DELETE CASCADE,

  FOREIGN KEY (assignment_id) REFERENCES assignments (id)
    ON UPDATE CASCADE
    ON DELETE CASCADE
);

-- final assignment grades after processing submissions
CREATE TABLE IF NOT EXISTS grades (
  sid TEXT NOT NULL,
  assignment_id TEXT NOT NULL,
  score REAL,
  comments TEXT,
  excused INTEGER NOT NULL DEFAULT 0 CHECK (excused IN (0, 1)),

  PRIMARY KEY (sid, assignment_id),

  FOREIGN KEY (sid) REFERENCES students (sid)
    ON UPDATE CASCADE
    ON DELETE CASCADE,

  FOREIGN KEY (assignment_id) REFERENCES assignments (id)
    ON UPDATE CASCADE
    ON DELETE CASCADE
);

-- grades as they were when last uploaded to canvas, to notice later changes
CREATE TABLE IF NOT EXISTS uploaded_grades (
  sid TEXT NOT NULL,
  assignment_id TEXT NOT NULL,
  score REAL,
  comments TEXT,
  excused INTEGER NOT NULL DEFAULT 0 CHECK (excused IN (0, 1)),

  PRIMARY KEY (sid, assignment_id),

  FOREIGN KEY (sid) REFERENCES students (sid)
    ON UPDATE CASCADE
    ON DELETE CASCADE,

  FOREIGN KEY (assignment_id) REFERENCES assignments (id)
    ON UPDATE CASCADE
    ON DELETE CASCADE
);

-- persistent transformations applied when building final grades. They may be
-- recorded before the student has a submission.
CREATE TABLE IF NOT EXISTS grade_operations (
  id INTEGER PRIMARY KEY,
  sid TEXT NOT NULL,
  assignment_id TEXT NOT NULL,
  type TEXT NOT NULL,
  priority INTEGER NOT NULL,
  parameters TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(parameters)),
  policy TEXT,

  UNIQUE (sid, assignment_id, priority),

  FOREIGN KEY (sid) REFERENCES students (sid)
    ON UPDATE CASCADE
    ON DELETE CASCADE,

  FOREIGN KEY (assignment_id) REFERENCES assignments (id)
    ON UPDATE CASCADE
    ON DELETE CASCADE
);

-- questions of an assignment, or any other breakdown of its score
CREATE TABLE IF NOT EXISTS questions (
  assignment_id TEXT NOT NULL,
  name TEXT NOT NULL,
  position INTEGER NOT NULL DEFAULT 0,
  title TEXT,
  max_points REAL,

  PRIMARY KEY (assignment_id, name),

  FOREIGN KEY (assignment_id) REFERENCES assignments (id)
    ON UPDATE CASCADE
    ON DELETE CASCADE
);

-- a student's score on each question, with grader comments
CREATE TABLE IF NOT EXISTS question_scores (
  sid TEXT NOT NULL,
  assignment_id TEXT NOT NULL,
  question TEXT NOT NULL,
  score REAL,
  comments TEXT,

  PRIMARY KEY (sid, assignment_id, question),

  FOREIGN KEY (sid, assignment_id) REFERENCES submissions (sid, assignment_id)
    ON UPDATE CASCADE
    ON DELETE CASCADE,

  FOREIGN KEY (assignment_id, question) REFERENCES questions (assignment_id, name)
    ON UPDATE CASCADE
    ON DELETE CASCADE
);
