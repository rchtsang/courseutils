"""Create assignments from TOML and register course grading policies.

``deadline`` and ``late`` map to Canvas's ``due_at`` and ``lock_at`` fields.
``grade-weights`` values are fractions and are converted to Canvas percentages.
Run with:
    CANVAS_TOKEN=... uv run python examples/initialize_course.py \
        COURSE_ID course.xlsx examples/assignments.toml
"""

import argparse
import tomllib
from pathlib import Path

from courseutils import CourseManager
from policies import configure_policies


def create_assignments(cm: CourseManager, config: dict) -> None:
    group_ids = {
        assignment_type: cm.canvas.create_assignment_group(
            assignment_type,
            weight * 100,
        ).id
        for assignment_type, weight in config.get("grade-weights", {}).items()
    }
    existing_ids = {
        row["id"]
        for row in cm.db_conn.execute("SELECT id FROM assignments")
    }

    for assignment_id, assignment in config["assignments"].items():
        assignment_type = assignment["type"]
        if assignment_type not in group_ids:
            group_ids[assignment_type] = cm.canvas.create_assignment_group(
                assignment_type,
            ).id

        if assignment_id in existing_ids:
            if "gradescope_id" in assignment:
                cm.db_conn.execute(
                    "UPDATE assignments SET gradescope_id = ? WHERE id = ?",
                    (assignment["gradescope_id"], assignment_id),
                )
            continue

        cm.canvas.create_assignment(
            assignment_id,
            assignment["title"],
            assignment_type,
            assignment["max_points"],
            assignment.get("gradescope_id"),
            assignment_group_id=group_ids[assignment_type],
            due_at=assignment["deadline"].isoformat(),
            lock_at=assignment["late"].isoformat(),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("course_id", type=int)
    parser.add_argument("workbook_path", type=Path)
    parser.add_argument("assignments_toml", type=Path)
    args = parser.parse_args()

    with args.assignments_toml.open("rb") as file:
        config = tomllib.load(file)

    # saves the workbook when the block finishes without an error
    with CourseManager(args.course_id, args.workbook_path) as cm:
        create_assignments(cm, config)
        configure_policies(cm)
