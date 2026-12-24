"""Initialize a Canvas course from its workbook, in Python.

``course init`` does the same, but shows the changes and asks first. Create
the course directory with ``course setup`` and fill in the workbook before
running this from the course directory with:
    CANVAS_TOKEN=... uv run python path/to/initialize_course.py

It is safe to repeat: current Canvas data is fetched and only differences
are sent.
"""

from courseutils import CourseManager
from courseutils.checks import check_weights
from courseutils.config import find_config, load_config


def initialize(cm: CourseManager) -> None:
    check_weights(cm.db_conn)  # before anything is changed
    cm.canvas.enable_assignment_group_weights()
    for change in cm.canvas.sync_assignments():
        print(f"{change.action} {change.kind} {change.id}: "
              f"{', '.join(change.fields) or 'no changes'}")


if __name__ == "__main__":
    # saves the workbook when the block finishes without an error
    with load_config(find_config()).open() as cm:
        initialize(cm)
