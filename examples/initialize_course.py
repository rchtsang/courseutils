"""Initialize a Canvas course from its workbook.

First create the course directory with ``courseutils setup``, then fill in
the config file and the green sheets of the workbook. Run this from the
course directory with:
    CANVAS_TOKEN=... uv run python path/to/initialize_course.py

It is safe to repeat: current Canvas data is fetched and only differences
are sent.
"""

from courseutils import CourseManager
from courseutils.config import find_config, load_config


def initialize(cm: CourseManager) -> None:
    cm.canvas.enable_assignment_group_weights()
    cm.canvas.sync_sections()
    cm.canvas.pull_students()
    for change in cm.canvas.sync_assignments():
        print(f"{change.action} {change.kind} {change.id}: "
              f"{', '.join(change.fields) or 'no changes'}")


if __name__ == "__main__":
    # saves the workbook when the block finishes without an error
    with load_config(find_config()).open() as cm:
        initialize(cm)
