# courseutils HOWTO

A term's workflow, step by step. Each stage lists the command, what it does,
and what the course workbook (`data.xlsx`) and course directory should
contain afterwards.

> **Saving.** `CourseManager` reads the workbook into an in-memory SQLite
> database (`cm.db_conn`). Nothing reaches the file until it is saved:
> either call `cm.save()`, or use `with CourseManager(...) as cm:`, which
> saves when the block ends without an error and discards the changes if
> it raises. The examples below call `cm.save()` after each step.

> **Commands.** Setting up a course is done with the `course` command (steps
> 0 to 2). The rest is Python for now.

## 0. Create the course directory

```sh
uv sync                        # install courseutils + pinned dependencies
export CANVAS_TOKEN=...        # Canvas access token, needed by every command
course setup cpe487 --canvas-id 12345678
```

```
cpe487/
├── course_config.py   # Canvas course ID, paths, policies
├── data.xlsx          # course data, one sheet per table
└── exports/           # Gradescope exports go here
```

Canvas (always `https://sit.instructure.com`) is only read, not changed:

- **Sections** named like `2026F CPE 487-A` are added to `sections`, or to
  `lab_sections` if the part after the dash contains an `L` (e.g. `-LA`).
  Sections with other names are skipped and listed. If no name looks like
  that, all of them go in `sections`.
- **Students** and observers in those sections are added to `students`:
  - `status` is `enrolled`, or `audit` for observer-only users;
  - if any user lacks an SIS id or email, setup stops and nothing is written.

**Repeat it to update the roster.** Local students who are no longer on Canvas
are set to `dropped`. The config file and everything else in the workbook are
kept. Sections aren't added again, so you can remove one from the sheet
(together with its students), or add one by hand: enter its exact Canvas name
and leave `id` blank.

**State:** `sections`, `lab_sections` and `students` are filled in.

## 1. Fill in the config file and the workbook

1. In `course_config.py`, adapt `configure_policies`. The comments there
   explain every setting (see also [step 4](#4-configure-grading-policies)).
   It is ordinary Python, run each time the course is opened.
2. In `data.xlsx`, fill in two of the **green sheets**, leaving `canvas_id`
   blank. The note on each column header explains it.
   - `assignment_groups`: one row per assignment `type`, with its `weight` in
     percent. **The weights must add up to 100.**
   - `assignments`:
     - `id` is the **local assignment ID** (e.g. `hw1`), used in export
       filenames and policies. **It is also the title on Canvas.**
     - `title` is a description for your own use. It isn't sent to Canvas.
     - `due_at` and `lock_at` (last day for late work) look like
       `2026-09-23 23:59`, in the course's time zone. Without a time, they
       mean the end of that day.

   Section times and locations are optional.
3. Close the workbook. Every command stops, without doing anything, while it
   is open in Excel or LibreOffice.

## 2. Initialize the course on Canvas

```sh
cd cpe487
course init          # shows the changes and asks first; --yes skips that
```

It turns on weighted assignment groups, creates a group for each type (named
e.g. "Homework") and the assignments, then saves their Canvas IDs in the
workbook. It stops before changing anything if the weights don't add up to
100.

- **New assignments aren't published.** Publish them on Canvas when they are
  ready; until then, `course` commands list them as a reminder. Grades can
  only be uploaded to published assignments.
- **Repeat it after changing the workbook.** Current Canvas data is fetched
  first, and only differences are sent. That also makes it safe to repeat
  after it failed partway.
- **The workbook wins:** a due date changed on Canvas is set back, so change
  it in the workbook. Blank cells leave the Canvas value as it is.
- A row without a `canvas_id` is linked to the Canvas assignment whose title
  is exactly its `id`, or created. Once linked, an assignment can be renamed
  on Canvas: titles are never changed. For an assignment that already exists
  under another title, enter its `canvas_id` in the workbook first.

To add or delete a single assignment in Python (see step 3):

```python
cm.canvas.create_assignment("quiz1", "Quiz 1", "quiz", 10, due_at="2026-10-01")
cm.canvas.delete_assignment("quiz1")   # Canvas first, then local + its data
```

**State:** `assignment_groups` and `assignments` have their Canvas IDs.

### Reminders

Every command ends with what still has to be dealt with. `course status` shows
only that. Reminders are worked out from the workbook and Canvas each time, so
they stay until the cause is resolved:

- grades that have to be built again, because their submissions or policies
  changed;
- grades that changed since they were last uploaded;
- weights that don't add up to 100;
- assignments that aren't on Canvas yet, differ from it, or aren't published;
- weighted Canvas groups that aren't in the workbook.

## 3. Open the course in Python

```python
from courseutils.config import find_config, load_config

cm = load_config(find_config()).open()
```

- `find_config` looks in the current directory and its parents.
- `open` loads the workbook and registers the policies. Canvas and Gradescope
  aren't contacted yet: `cm.canvas` and `cm.gradescope` connect on first use.
- Without a config file, use `CourseManager(canvas_id, Path("data.xlsx"))`
  and register the policies yourself.

The two commands above are `cm.canvas.pull_sections()`,
`cm.canvas.pull_students()`, `cm.canvas.enable_assignment_group_weights()` and
`cm.canvas.sync_assignments()`. The last one takes `dry_run=True` to only
return the changes.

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

## 4. Configure grading policies

Policies live in `configure_policies` in the config file, and are registered
each time the course is opened. `examples/policies.py` is a full example.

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

## 5. Import Gradescope results

Download from Gradescope and name the files with the local assignment ID:

| Gradescope export        | Save as                                       |
|--------------------------|-----------------------------------------------|
| "Download Grades" CSV    | `exports/scores-<id>.csv`                     |
| "Export Evaluations" zip | unzip to `exports/evaluations-<id>/` (one `<q>_<title>.csv` per question) |

```
course/
├── data.xlsx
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
  Usually the fix is to update the roster (step 0) and import again.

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

## 6. Record one-off decisions (manual operations)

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

## 7. Build grades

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

## 8. Upload to Canvas

```python
cm.canvas.diff_grades("hw0")                            # preview, changes nothing
cm.canvas.upload_grades("hw0")                          # with comments
cm.canvas.upload_grades("quiz1", include_comments=False)
cm.save()
```

- **Only differences are sent.** Current Canvas grades are fetched first, so
  repeating an upload is safe. Both functions return the list of changes.
- **What gets posted:** each student's `score`, or `excuse` if excused.
  Students with NULL (ungraded) scores are left out, so their Canvas grades
  stay as they are.
- **Comments** end with `(generated by courseutils)`. When one changes,
  earlier comments with that line are deleted and the new one is posted. All
  other comments are left alone, including those uploaded by courseutils
  <= 0.4.2, which don't have it. `include_comments=False` leaves every
  comment as it is.
- It waits for Canvas to finish, and raises if the upload fails or takes
  longer than `timeout` (600 s).

**State:** Canvas now matches `grades` for that assignment, and
`uploaded_grades` records what was uploaded, so later changes are noticed. Save
the workbook afterwards.

## Typical weekly loop

Close the workbook first: opening the course refuses while Excel has it open.

```python
with load_config(find_config()).open() as cm:
    cm.canvas.pull_students()
    for aid in ("hw3", "quiz3"):
        cm.gradescope.load_assignment_data(aid)
    cm.build_grades()
    for aid in ("hw3", "quiz3"):
        cm.canvas.upload_grades(aid)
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
  - `grades` is rebuilt by `build_grades`, and `uploaded_grades` by uploads.
    They have grey tabs, are protected (unprotected only on purpose, no
    password) and must not be edited.
  - In `grade_operations`, rows with a `policy` (grey italics) are
    regenerated. Add or edit only rows without one.
- **Formulas** aren't allowed in table columns. In columns you add, they
  are kept as written.
- **Saving:**
  - `cm.save()` refuses if the file's contents changed since it was loaded
    (e.g. you saved it in Excel meanwhile), or Excel has it open.
    `cm.save(force=True)` overrides.
  - If saving fails, for that or any other reason, your changes go to
    `data.xlsx.unsaved` instead, and the error says why. Rename it to end in
    `.xlsx` to open it.
  - The previous file is kept as `data.xlsx.bak`.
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

If something is lost, restore it from `data.xlsx.bak` (which holds only
the previous save). To be safe, keep charts, pictures and dashboards in a
separate workbook that refers to `data.xlsx`; courseutils never touches
that file.
