# courseutils HOWTO

A term's workflow, step by step. Each stage lists the command, what it does,
and what the course workbook (`course.xlsx`) and course directory should
contain afterwards.

> **Saving.** `CourseManager` reads the workbook into an in-memory SQLite
> database (`cm.db_conn`). Nothing reaches the file until it is saved:
> either call `cm.save()`, or use `with CourseManager(...) as cm:`, which
> saves when the block ends without an error and discards the changes if
> it raises. The examples below call `cm.save()` after each step.

## 0. Setup

```sh
uv sync                        # install courseutils + pinned dependencies
export CANVAS_TOKEN=...        # read when cm.canvas is first used
```

Canvas is always `https://sit.instructure.com`. The token only has to be set
before the first `cm.canvas` access.

**State:** no workbook yet.

```
course/
└── (empty)
```

## 1. Open the course workbook

```python
from pathlib import Path
from courseutils import CourseManager

cm = CourseManager(COURSE_ID, Path("course.xlsx"), root=Path("."))
cm.save()
```

- A missing workbook starts empty. `cm.save()` creates it, with one sheet
  per table (see [Working in Excel](#working-in-excel)).
- Canvas and Gradescope aren't contacted yet. `cm.canvas` and
  `cm.gradescope` connect on first use.
- Gradescope exports are read from `root / "exports"` by default. Pass
  `grading_path=...` to change this.

**State:** every table sheet is empty apart from its header row.

```
course/
└── course.xlsx
```

### Converting a course.db from courseutils < 0.4

Older versions kept the data in a sqlite file. Convert it once:

```sh
uv run python examples/migrate_sqlite.py course.db course.xlsx --check-grades
```

- `course.db` is only read, never changed. Older databases are upgraded in
  the copy as they are converted.
- The script checks every table against the database. With
  `--check-grades`, it also rebuilds grades with `policies.py` and lists
  any that differ, without saving.
- The top of `migrate_sqlite.py` lists the changes your own scripts need.

## 2. Define sections

No helper exists yet, so type them into the `sections` and `lab_sections`
sheets in Excel, or insert them in Python. `id` must be the Canvas
section ID. `name` must match Canvas's section name, e.g.
`2026F CPE 487-A`. A section suffix containing `L` (e.g. `-LA`) goes in
`lab_sections`.

```python
cm.db_conn.executemany(
    "INSERT INTO sections (id, name, time, location) VALUES (?, ?, ?, ?)",
    [(41001, "2026F CPE 487-A", "MW 10:00", "Burchard 118")],
)
cm.db_conn.executemany(
    "INSERT INTO lab_sections (id, name, time, location) VALUES (?, ?, ?, ?)",
    [(41002, "2026F CPE 487-LA", "F 13:00", "Burchard 212")],
)
cm.save()
```

**State:** `sections` and `lab_sections` are filled in; everything else is
empty.

## 3. Pull the roster from Canvas

```python
cm.canvas.pull_students()
cm.save()
```

- The first `cm.canvas` access turns on weighted assignment groups for the
  Canvas course.
- `pull_students` inserts or updates one `students` row per Canvas
  student or observer in a known section:
  - `status` is `enrolled`, or `audit` for observer-only users;
  - `section_id` / `lab_section_id` are filled in from the section names.
- Local students who are no longer on Canvas are set to `dropped`.
- Users in other sections are ignored. If any user lacks an SIS id or
  email, it raises and nothing changes.

Re-run it whenever enrollment changes.

**State:** `students` is filled in.

## 4. Create assignment groups and assignments

Describe the term in TOML (see `assignments.toml`):

```toml
[assignments]
hw0 = { type = "homework", title = "Homework 0", max_points = 100.0, deadline = 2026-09-23 23:59:59, late = 2026-10-07 23:59:59 }

[grade-weights]   # fractions of the final grade
homework = 0.2
quiz = 0.1
```

```sh
uv run python examples/initialize_course.py COURSE_ID course.xlsx examples/assignments.toml
```

- For each `grade-weights` entry, the script creates a Canvas assignment
  group (weight × 100). It reuses a group if one with that name exists.
- For each new assignment, it creates the Canvas assignment
  (`deadline` → `due_at`, `late` → `lock_at`).
- For assignments that already exist, it only updates `gradescope_id`, so
  re-running is safe.
- It saves the workbook when done.

The keys in `[assignments]` (e.g. `hw0`) are **local assignment IDs**: the
same IDs used in export filenames and policies. `type` must be one of
`homework, quiz, exam, project, final, midterm, lab, participation, other`.

To do the same thing in Python:

```python
cm.canvas.create_assignment_group("quiz", 10)
cm.canvas.create_assignment("quiz1", "Quiz 1", "quiz", 10, gradescope_id=None,
                            assignment_group_id=GROUP_CANVAS_ID)
cm.canvas.delete_assignment("quiz1")   # Canvas first, then local + its data
```

**State:** `assignment_groups` and `assignments` are filled in.

## 5. Import Gradescope results

Download from Gradescope and name the files with the local assignment ID:

| Gradescope export        | Save as                                       |
|--------------------------|-----------------------------------------------|
| "Download Grades" CSV    | `exports/scores-<id>.csv`                     |
| "Export Evaluations" zip | unzip to `exports/evaluations-<id>/` (one `<q>_<title>.csv` per question) |

```
course/
├── course.xlsx
└── exports/
    ├── scores-hw0.csv
    └── evaluations-hw0/
        ├── 1_Problem_1.csv
        └── 2_Problem_2.csv
```

```python
skipped = cm.gradescope.load_assignment_data("hw0")
cm.save()
```

- **Tables filled in:**
  - `submissions`, one per student;
  - `questions` (`hw0_q1`, ...);
  - `question_scores`;
  - `rubric_items` (`hw0_q1_r0`, ...).
- `rubric_items_applied` is replaced for this assignment.
- **Score handling:**
  - Ungraded submissions get `total_score = NULL`.
  - Missing submissions are kept with their status; grading treats them as 0.
- **Students not on the roster:** their rows are skipped. A warning lists
  them, and `skipped` holds `{file, sid, name, email}` for each row.
  Usually the fix is to run `pull_students` (step 3) and import again.

Re-importing updates rows in place. It's safe to repeat after regrades.

### Data that didn't come from Gradescope

To import scores from somewhere else (paper quizzes, another tool), write a
scores CSV in the same format, with `Submission ID` set to `external`.
Every column below must be present, though most can be blank:

```csv
Name,SID,Email,1: Problem 1 (5.0 pts),2: Problem 2 (5.0 pts),Total Score,Max Points,Status,Submission ID,Submission Time,Lateness (H:M:S),View Count,Submission Count
Ada Lovelace,12345678,ada@example.edu,4,5,9,10,Graded,external,,,,
```

- `Status` must be `Graded`, `Ungraded` or `Missing`.
- `Total Score` is the score that gets graded. Leave it blank for ungraded
  work.
- The question columns (`N: Title (P pts)`) are optional. They only fill in
  `questions`.
- The `evaluations-<id>/` folder must exist, but it can be empty. Per-question
  scores, and with them the breakdown in grade comments, come only from
  `N_Title.csv` evaluation files in it (same columns as a Gradescope
  evaluation export).

`submissions.submission_id` is stored as text: a Gradescope ID, or
`external`. It doesn't have to be unique: group members share their group's
Gradescope ID, and any number of rows can be `external`.

## 6. Configure grading policies

Policies live in Python, not the database. **Register them in every session**
before building grades (see `policies.py`):

```python
from policies import configure_policies
configure_policies(cm)
```

Each policy has a unique `priority`, and lower priorities run first.
`policies.py` uses:

| Priority | Policy                    | Effect                                                |
|----------|---------------------------|-------------------------------------------------------|
| 5        | `DropPolicy`              | handles manual `drop` operations (marks the grade excused) |
| 10       | `SlipDaysPolicy`          | spends each student's 3 slip days on late homework    |
| 20       | `LatePenaltyPolicy`       | 20%/day for unwaived lateness, max 50%               |
| 50       | `ClobberPolicy`           | raises a quiz to the best covering exam % if higher   |

A clobber treats an ungraded (NULL) quiz as 0, so the quiz gets the best
covering exam %. Dropped quizzes are never clobbered. Exams that are
dropped or ungraded are never used.

Other built-ins: `ExtensionPolicy` (extra forgiven lateness for specific
students/assignments) and `AdjustmentPolicy` (`Adjustment(points=...)` or
`Adjustment(percent=...)`).

**State:** unchanged. Registering policies doesn't write anything.

## 7. Record one-off decisions (manual operations)

```python
# excuse a quiz (handled by the DropPolicy at priority 5)
cm.add_operation("12345678", "quiz2", "drop", 5, {"reason": "medical"})
cm.save()
```

- Adds a `grade_operations` row with `policy = NULL`.
- Manual operations are kept across every rebuild. Delete the row to undo
  one.
- Its `type` must be handled by a registered policy. A manual
  `score_adjustment` needs an `AdjustmentPolicy` registered.
- It can't share `(sid, assignment_id, priority)` with an operation a
  policy generates.

**State:** `grade_operations` has your manual rows.

## 8. Build grades

```python
cm.build_grades()
cm.save()
```

1. Deletes all policy-generated operations and regenerates them from the
   current data.
2. Starts every grade from the submission:
   - `total_score`;
   - 0 if Missing;
   - NULL if Ungraded.
3. Applies operations one priority level at a time, across all students. An
   operation sees the student's other grades as they stood at the start of
   its level. That's how a clobber at 50 sees exam scores after the
   adjustments at 30.
4. Rewrites `grades`:
   - `score`;
   - `comments`: the score on each question with grader comments, then one
     line per operation that changed the grade (see below);
   - `excused` (0/1).

If anything fails, nothing is changed. Rebuild whenever imports, the roster,
policies, or manual operations change.

**State:** `grades` has one row per submission, and `grade_operations` holds
the regenerated operations plus your manual ones.

Example `comments` for a homework with a late penalty:

```
Q1 (Setup): 25/30
  missing units
Q2: 18/20
Late penalty: 43 -> 34.4 points
```

Questions come from the scores CSV and grader comments from the evaluation
CSVs. A student with no question scores (e.g. Missing) gets only the
operation lines.

Inspect:

```python
from courseutils.models import Grade
for g in cm.get_rows(Grade):
    print(g.sid, g.assignment_id, g.score, g.excused, g.comments)
```

## 9. Upload to Canvas

```python
cm.canvas.upload_grades("hw0")                          # with comments
cm.canvas.upload_grades("quiz1", include_comments=False)
```

- **What gets posted:** each student's `score`, or `excuse` if excused.
  Students with NULL (ungraded) scores are left out, so their Canvas grades
  stay as they are.
- **Comments:** each upload adds a **new** Canvas comment. Use
  `include_comments=False` on repeat uploads.
- It waits for Canvas to finish, and raises if the upload fails or takes
  longer than `timeout` (600 s).

**State:** the workbook is unchanged; Canvas now matches `grades` for that
assignment.

## Typical weekly loop

Close the workbook in Excel first: saving refuses while Excel has it open.

```python
with CourseManager(COURSE_ID, Path("course.xlsx")) as cm:
    configure_policies(cm)
    cm.canvas.pull_students()
    for aid in ("hw3", "quiz3"):
        cm.gradescope.load_assignment_data(aid)
    cm.build_grades()
    for aid in ("hw3", "quiz3"):
        cm.canvas.upload_grades(aid, include_comments=False)
# saved here, unless something above raised
```

## Working in Excel

The workbook can be edited by hand between sessions. Each table is a sheet
holding an Excel table with the column names in the first row.

- **Checked on load.** xlsx cannot enforce column types, so the workbook
  only guides entry. Text columns are formatted as text, so SIDs like
  `00123` stay text. Numeric columns accept only numbers. Enum and
  foreign-key columns have dropdowns, and every header has a note giving
  its type and rules. Validation only checks typed values: pasted values
  are checked when courseutils next loads the workbook. Any problem stops
  the load, with a message naming the sheet and row.
- **Blank cells** are NULL. In a required text column they are an empty
  string.
- **Decimal numbers** (scores, points, weights) are rounded to hundredths
  when loaded, built and saved, so `101.49999999999999` is stored as
  `101.5`.
- **Columns** can be reordered. Columns you add (e.g. `notes` on
  `students`) are kept, and stay attached to their row by primary key. Row
  order is kept too; new rows are added at the bottom.
- **Generated data:**
  - `grades` is rebuilt by `build_grades`. It has a grey tab, is protected
    (unprotected only on purpose, no password) and must not be edited.
  - In `grade_operations`, rows with a `policy` (grey italics) are
    regenerated. Add or edit only rows without one.
- **Formulas** aren't allowed in table columns. In columns you add, they
  are kept as written.
- **Saving:**
  - `cm.save()` refuses if the file changed since it was loaded (e.g. you
    saved it in Excel meanwhile), or Excel has it open. `cm.save(force=True)`
    overrides.
  - The previous file is kept as `course.xlsx.bak`.
- Loading and saving take a few seconds for a full term.

### What a save keeps

A save rewrites the **whole workbook** with openpyxl, not just the table
sheets. Anything openpyxl can't read is dropped from every sheet,
including sheets you add.

| Kept | Lost or changed |
|------|-----------------|
| Every sheet, with its values and formulas | Shapes, text boxes, form controls, slicers, sparklines |
| Conditional formatting and data validation | Newer Excel features saved as extensions (openpyxl warns about these on load) |
| Named ranges, cell notes, Excel tables | Images, unless Pillow is installed (it isn't a dependency) |
| Charts, though Excel-made charts are rebuilt and some styling may change | Threaded comments become plain notes |

If something is lost, restore it from `course.xlsx.bak` (which holds only
the previous save). To be safe, keep charts, pictures and dashboards in a
separate workbook that refers to `course.xlsx`; courseutils never touches
that file.
