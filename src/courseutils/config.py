"""The Python config file in a course's root directory.

``courseutils setup`` writes it from :data:`TEMPLATE`. It is run every time
the course is opened, so its values may be computed.
"""

import importlib.util
import sys
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import CourseManager
from .errors import ConfigError

CONFIG_NAME = "courseutils_config.py"

TEMPLATE = '''\
"""Course configuration, run by courseutils every time it opens the course.

This is ordinary Python: values may be computed, and other modules in this
directory may be imported. Relative paths are relative to this file.
"""

from datetime import timedelta

from courseutils.policy import (
    ClobberPolicy,
    DropPolicy,
    LatePenaltyPolicy,
    SlipDaysPolicy,
)

# The number in the course's Canvas URL: .../courses/<COURSE_ID>
COURSE_ID = {course_id}

# Course data: sections, assignments, students, grades, ...
WORKBOOK = "data.xlsx"

# Gradescope exports: scores-<id>.csv and evaluations-<id>/
EXPORTS = "exports"


def configure_policies(cm):
    """Register the policies used to build grades.

    Lower priorities run first, and each must be unique. Adapt or remove
    the examples below.
    """
    cm.register_policies([
        # handles drops granted to individual students with
        # cm.add_operation(sid, assignment_id, "drop", 5, {{"reason": "..."}})
        DropPolicy(cm, id="drops", priority=5),

        # SlipDaysPolicy(
        #     cm, id="homework-slip-days", priority=10,
        #     allowance=timedelta(days=3),
        #     assignment_types=("homework",),
        # ),
        # LatePenaltyPolicy(
        #     cm, id="homework-late-penalty", priority=20,
        #     # 20% per day, at most 50%
        #     penalty=lambda score, lateness: score * (
        #         1 - min(0.2 * (lateness / timedelta(days=1)), 0.5)),
        #     assignment_types=("homework",),
        # ),
        # ClobberPolicy(
        #     cm, id="quiz-clobbers", priority=50,
        #     # exam -> quizzes it covers
        #     clobbers={{"midterm": ["quiz1", "quiz2"]}},
        # ),
    ])
'''


@dataclass(frozen=True)
class CourseConfig:
    """Values read from a config file."""

    path: Path
    course_id: int | None
    workbook: Path
    exports: Path
    configure_policies: Callable[[CourseManager], None] | None

    @property
    def root(self) -> Path:
        """The course directory."""
        return self.path.parent

    def open(self) -> CourseManager:
        """
        Load the course workbook and register the course's policies.

        :raises ConfigError: if the config has no course id, or the workbook
            does not exist
        """
        if self.course_id is None:
            raise ConfigError(f"set COURSE_ID in {self.path}")
        if not self.workbook.is_file():
            raise ConfigError(
                f"workbook not found: {self.workbook}; run `courseutils setup` "
                f"to create it, or change WORKBOOK in {self.path}"
            )
        cm = CourseManager(
            self.course_id, self.workbook,
            root=self.root, grading_path=self.exports)
        try:
            if self.configure_policies is not None:
                self.configure_policies(cm)
        except BaseException:
            cm.close()
            raise
        return cm


def find_config(directory: Path | None = None) -> Path:
    """
    Find the config file of the course a directory belongs to.

    :param directory:  where to start; defaults to the current directory.
        Its parents are searched too.
    :raises ConfigError: if there is none
    """
    directory = (directory or Path.cwd()).resolve()
    for candidate in (directory, *directory.parents):
        path = candidate / CONFIG_NAME
        if path.is_file():
            return path
    raise ConfigError(
        f"no {CONFIG_NAME} in {directory} or its parents; run "
        "`courseutils setup` in the course directory to create one"
    )


def load_config(path: Path) -> CourseConfig:
    """
    Run a config file and read its values.

    :raises ConfigError: if it fails or has invalid values
    """
    path = Path(path).resolve()
    if not path.is_file():
        raise ConfigError(f"config file not found: {path}")
    # let the config import modules next to it, without letting them hide
    # installed ones
    if str(path.parent) not in sys.path:
        sys.path.append(str(path.parent))
    spec = importlib.util.spec_from_file_location("courseutils_config", path)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except SyntaxError as error:
        raise ConfigError(
            f"{error.filename}:{error.lineno}: {error.msg}") from error
    except Exception as error:
        lines = [
            frame.lineno for frame in traceback.extract_tb(error.__traceback__)
            if frame.filename == str(path)
        ]
        where = f"{path}:{lines[-1]}" if lines else str(path)
        raise ConfigError(f"{where}: {type(error).__name__}: {error}") from error

    course_id = getattr(module, "COURSE_ID", None)
    if course_id is not None and type(course_id) is not int:
        raise ConfigError(f"{path}: COURSE_ID must be a number: {course_id!r}")
    paths = {}
    for name, default in (("WORKBOOK", "data.xlsx"), ("EXPORTS", "exports")):
        value = getattr(module, name, default)
        if not isinstance(value, (str, Path)):
            raise ConfigError(f"{path}: {name} must be a path: {value!r}")
        paths[name] = path.parent / Path(value).expanduser()
    configure_policies = getattr(module, "configure_policies", None)
    if configure_policies is not None and not callable(configure_policies):
        raise ConfigError(f"{path}: configure_policies must be a function")
    return CourseConfig(
        path=path,
        course_id=course_id,
        workbook=paths["WORKBOOK"],
        exports=paths["EXPORTS"],
        configure_policies=configure_policies,
    )


def setup_course(
    directory: Path, course_id: int | None = None,
) -> tuple[CourseConfig, list[Path]]:
    """
    Create the config file, workbook and exports directory of a course.

    Whatever exists already is kept as it is, so this is safe to repeat.

    :param directory:  course directory, created if needed
    :param course_id:  Canvas course id to put in a new config file
    :returns: the config, and the paths that were created
    """
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    created = []
    path = directory / CONFIG_NAME
    if not path.exists():
        path.write_text(TEMPLATE.format(course_id=course_id), encoding="utf-8")
        created.append(path)
    config = load_config(path)
    if not config.workbook.exists():
        # the course id is only used to contact Canvas
        with CourseManager(config.course_id or 0, config.workbook):
            pass
        created.append(config.workbook)
    if not config.exports.exists():
        config.exports.mkdir(parents=True)
        created.append(config.exports)
    return config, created
