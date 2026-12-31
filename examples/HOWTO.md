# courseutils HOWTO

A term's workflow, step by step. Each stage lists the command, what it does,
and what the course workbook (`data/data.xlsx`) and course directory should
contain afterwards.

> **Saving.** `CourseManager` reads the workbook into an in-memory SQLite
> database (`cm.db_conn`). Nothing reaches the file until it is saved:
> either call `cm.save()`, or use `with CourseManager(...) as cm:`, which
> saves when the block ends without an error and discards the changes if
> it raises. The examples below call `cm.save()` after each step.

> **Commands.** The `course` command covers the whole workflow, and works
> anywhere inside the course directory. It saves the workbook itself. Each step
> also shows the Python equivalent. For anything else, `course repl` opens the
> course in IPython.

## 0. Create the course directory

```sh
uv sync                        # install courseutils + pinned dependencies
export CANVAS_TOKEN=...        # Canvas access token, needed by every command
course setup cpe487 --canvas-id 12345678
```

```
cpe487/
├── .gitignore         # generated files; does not list data/
├── README.md          # software the course requires, to adapt
├── course_config.py   # Canvas course ID, paths, policies
├── data/              # everything with students' personal data; keep it private
│   └── data.xlsx      # the workbook, with a sheet for each assignment
└── scripts/           # score scripts, see step 5
```

Canvas (always `https://sit.instructure.com`) is only read, not changed:

- **Sections** named like `2026F CPE 487-A` are added to `sections`, or to
  `lab_sections` if the part after the dash contains an `L` (e.g. `-LA`).
  Sections with other names are skipped and listed. If no name looks like
  that, all of them go in `sections`.
- **Students** and observers in those sections are added to `students`:
  - `status` is `enrolled`, or `audit` for observer-only users;
  - if any user lacks an SIS id or email, setup stops and nothing is written.

Running it again on an existing course adds missing files and updates the
roster; files that exist are kept. With `--overwrite`, `course_config.py`,
`README.md` and `.gitignore` are replaced with new ones, and the previous ones
kept as e.g. `README.md.bak`. The workbook is never replaced.

### Updating the roster

```sh
course pull
```

Run it whenever enrollment changes. It lists what changed:

- New students are added, and names, emails, statuses and sections updated.
- Local students who are no longer on Canvas are set to `dropped`. Their data
  is kept.
- Sections aren't added, so you can remove one from the sheet (together with
  its students). Canvas sections that aren't in the workbook are listed. To add
  one, enter its exact Canvas name and leave `id` blank.

**State:** `sections`, `lab_sections` and `students` are filled in.

## 1. Fill in the config file and the workbook

1. In `course_config.py`, adapt `configure_policies`. The comments there
   explain every setting (see also [step 4](#4-configure-grading-policies)).
   It is ordinary Python, run each time the course is opened.
2. In `data/data.xlsx`, fill in two of the **green sheets**, leaving
   `canvas_id` blank. The note on each column header explains it.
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

### Differences from Canvas

```sh
course diff                       # roster, assignments and all grades
course diff hw0                   # only hw0, listing every student
```

This changes nothing. It shows what `course pull`, `course init` and `course
push` would do, and what only Canvas has: other assignments, and grades of
students who have none in the workbook. Unlike `course status`, it also notices
grades that were changed on Canvas after a push. Grades are compared as they
were last built.

## 3. Open the course in Python

```python
from courseutils.config import find_config, load_config

cm = load_config(find_config()).open()
```

- `find_config` looks in the current directory and its parents.
- `open` loads the workbook and registers the policies. Canvas and Gradescope
  aren't contacted yet: `cm.canvas` and `cm.gradescope` connect on first use.
- Without a config file, use
  `CourseManager(canvas_id, Path("data/data.xlsx"))` and register the policies yourself.

The two commands above are `cm.canvas.pull_sections()`,
`cm.canvas.pull_students()`, `cm.canvas.enable_assignment_group_weights()` and
`cm.canvas.sync_assignments()`. The last one takes `dry_run=True` to only
return the changes.

### Converting data from an older courseutils

```sh
course migrate               # the current course's workbook
course migrate old.xlsx      # any workbook
course migrate course.db     # sqlite, courseutils < 0.4: creates course.xlsx
```

- Opening an older workbook stops with a message until it is converted.
- The new workbook only replaces the old one if all scores, grades, question
  scores, comments and manual operations in it are the same. The original is
  kept, e.g. as `data.v5.xlsx`.
- Not carried over: rubric items, and Gradescope's submission IDs, view counts,
  graders and tags. The command lists rubric data and columns you had added
  to sheets that no longer exist. Columns added to `submissions` move to the
  assignment sheets.
- Formulas and charts that refer to the old `submissions`, `grades` or
  `question_scores` sheets have to be redone.
- In your own code, `Question` and `QuestionScore` now have the assignment ID
  and question name instead of a question ID, and rubric items are gone from
  `GradeContext`.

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

## 5. Get the scores in

Scores can come from Gradescope, a script, or your keyboard. Each way ends up
in the assignment's sheet (see [Assignment sheets](#assignment-sheets)).

### From Gradescope

Download from Gradescope and name the files with the local assignment ID:

| Gradescope export        | Save as                                       |
|--------------------------|-----------------------------------------------|
| "Download Grades" CSV    | `data/scores-<id>.csv`                        |
| "Export Evaluations" zip | unzip to `data/evaluations-<id>/` (one `<q>_<title>.csv` per question). Optional: without it there are no grader comments. |

```
course/
└── data/
    ├── data.xlsx
    ├── scores-hw0.csv
    └── evaluations-hw0/
        ├── 1_Problem_1.csv
        └── 2_Problem_2.csv
```

```sh
course import hw0            # one or more assignments
```

```python
skipped = cm.gradescope.load_assignment_data("hw0")
cm.save()
```

- **What is stored:** each student's score, status, lateness and submission
  time, and the score and grader comments for each question. Question scores
  already include Gradescope's adjustments.
- **Score handling:**
  - Ungraded submissions get no score.
  - Missing submissions are kept with their status; grading treats them as 0.
- **Students not on the roster:** their rows are skipped. A warning lists
  them, and `skipped` holds `{file, sid, name, email}` for each row.
  Usually the fix is to update the roster (`course pull`) and import again.

Re-importing is safe to repeat after regrades. `last_updated` only changes for
students whose data did.

### From a script

For any other source, or an assignment that isn't exactly one Gradescope
assignment, write a script:

```sh
course script hw1     # writes scripts/scores_hw1.py
course import hw1     # after filling it in; repeat as needed
```

If an assignment has a script, `course import` always uses it instead of the
Gradescope export. Running the script with Python does the same as `course
import`, and shows more details if it fails.

You fill in one function, `build_records()`. Where the scores come from and how
they are calculated is up to you. The top of the script documents the whole
format, and so does `python -m pydoc courseutils.scores`.

The same works from a notebook:

```python
from courseutils.scores import question_score, score_record

cm.import_scores("hw1", [
    score_record("ada@example.edu", 86.5, lateness="26:00:00", questions={
        "setup": 42,
        "essay": question_score(44.5, comments="missing units"),
    }),
])
cm.save()
```

- **`score` is what counts.** `questions` is a breakdown shown in the grade
  comments. It isn't added up, so any rule can produce the score.
- `cm.gradescope.process_scores(path, "hw1")` reads a Gradescope export
  without storing it, for scripts that need one.
- If any record has a mistake, nothing is stored.

### By hand

Type them in the assignment's sheet. Every student already has a row, and only
`score` is needed. To add questions, list them in the `questions` sheet: their
columns appear at the next save, or add them yourself with the exact names.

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
- It may be recorded before the student has a submission, and then waits for
  one.
- It can't share `(sid, assignment_id, priority)` with an operation a
  policy generates.

**State:** `grade_operations` has your manual rows.

## 7. Build grades

```sh
course build
```

```python
cm.build_grades()
cm.save()
```

1. Deletes all policy-generated operations and regenerates them from the
   current data.
2. Starts every grade from the submission:
   - `score`;
   - 0 if Missing;
   - NULL if Ungraded.
3. Applies operations one priority level at a time, across all students. An
   operation sees the student's other grades as they stood at the start of
   its level. That's how a clobber at 50 sees exam scores after the
   adjustments at 30.
4. Rewrites the grey columns of the assignment sheets:
   - `grade`;
   - `grade_comments`: the score on each question with grader comments, then one
     line per operation that changed the grade (see below);
   - `excused` (0/1).

If anything fails, nothing is changed. Rebuild whenever imports, the roster,
policies, or manual operations change.

**State:** every submission has a grade, `gradebook` shows them all, and
`grade_operations` holds
the regenerated operations plus your manual ones.

Example `comments` for a homework with a late penalty:

```
Q1 (Setup): 25/30
  missing units
Q2: 18/20
Late penalty: 43 -> 34.4 points
```

A question with a name instead of a number is shown without the `Q`. A student with no question scores (e.g. Missing) gets only the
operation lines.

Inspect:

```python
from courseutils.models import Grade
for g in cm.get_rows(Grade):
    print(g.sid, g.assignment_id, g.score, g.excused, g.comments)
```

## 8. Push grades to Canvas

```sh
course push                       # every assignment with changed grades
course push hw0 quiz1             # only these
course push quiz1 --no-comments
```

It shows the differences and asks first (`--yes` skips that): grades that
replace another one are listed by student, new ones are counted. It refuses if
the grades have to be built again. Without assignment IDs, those that aren't
published yet are skipped.

```python
cm.canvas.diff_grades("hw0")                            # preview, changes nothing
cm.canvas.diff_grades("hw0", canvas_only=True)          # also what only Canvas has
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

Close the workbook first: commands refuse while Excel has it open.

```sh
course pull                 # update the roster
course import hw3 quiz3
course build
course push
```

Each command ends with a reminder of what comes next.

## Interactive session

```sh
course repl
```

Opens the course in IPython, with `cm` (the `CourseManager`, policies
registered), `db` (its data as a sqlite3 connection), and the row types of
`courseutils.models`. On leaving, it asks whether to save if anything changed.

```python
cm.add_operation("12345678", "quiz2", "drop", 5, {"reason": "medical"})
cm.build_grades()
cm.canvas.diff_grades("quiz2")
db.execute("SELECT * FROM grades WHERE sid = '12345678'").fetchall()
```

## Documentation

```sh
course man                              # the manual: commands, sheets, files
course push --help                      # one command
python -m pydoc courseutils             # the Python package: start here
python -m pydoc courseutils.policy      # policies, and writing your own
python -m pydoc courseutils.scores      # the format scores are imported in
```

- `man course` works too if courseutils is installed in an activated virtual
  environment.
- In `course repl` or a notebook, `cm.build_grades?` shows one function.
- The examples in the Python documentation use a made-up course that you can
  also experiment on, without Canvas:

  ```python
  from courseutils.example import example_course
  cm = example_course()
  ```

When changing courseutils itself: the examples run with the tests, and the man
page takes commands and options from their help texts. Run
`python -m courseutils.manpage` after changing those; a test fails otherwise.

## Working in Excel

The workbook can be edited by hand between sessions. Each sheet holds an Excel
table with the column names in the first row.

### Assignment sheets

Each assignment has a sheet named by its ID, with one row per student:

| Columns | |
|---|---|
| `email`, `name`, `sid` | the student |
| `grade`, `grade_comments`, `excused` | generated by `build_grades` (grey) |
| `score`, `status`, `lateness`, `submitted` | before policies |
| `last_updated` | when an import last changed the row |
| `<question>`, `<question> comments` | two columns for every question |

- **Email or SID:** either one is enough in a new row, also in
  `grade_operations`. If they belong to different students, loading stops.
  Emails and names are filled in from `students` at every save.
- **Blank rows:** a student without a score, status, lateness or question score
  has no submission.
- **`last_updated`** doesn't notice edits in Excel. Clear the cell to set it to
  the time of the next save.
- `gradebook` shows the final grades of all assignments (`EX`: excused). It is
  only written, so changes to it are lost.
- Rename an assignment in Python, which renames it everywhere. Columns you
  added to its sheet are not kept:
  `cm.db_conn.execute("UPDATE assignments SET id = 'hw03' WHERE id = 'hw3'")`

### Rules for all sheets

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
  - `gradebook` is rewritten by every save, and `uploaded_grades` by uploads.
    They have grey tabs, are protected (unprotected only on purpose, no
    password) and must not be edited. The same goes for grey columns.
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
