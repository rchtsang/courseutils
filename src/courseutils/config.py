"""The Python config file in a course's root directory.

``course setup`` writes it from ``course_config.py.template``. It is run every
time the course is opened, so its values may be computed.
"""

import importlib.util
import sys
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import CourseManager
from .errors import ConfigError, EmptyRosterError
from .workbook import check_not_open

CONFIG_NAME = "course_config.py"
TEMPLATE_PATH = Path(__file__).parent / "course_config.py.template"

DEFAULT_WORKBOOK = "data.xlsx"
DEFAULT_EXPORTS = "exports"


@dataclass(frozen=True)
class CourseConfig:
    """Values read from a config file."""

    path: Path
    canvas_id: int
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

        :raises ConfigError: if the workbook does not exist
        :raises WorkbookConflictError: if the workbook is open in a
            spreadsheet program, since saving would then fail
        """
        if not self.workbook.is_file():
            raise ConfigError(
                f"workbook not found: {self.workbook}; run `course setup` "
                f"again to create it, or change WORKBOOK in {self.path}"
            )
        check_not_open(self.workbook)
        cm = CourseManager(
            self.canvas_id, self.workbook,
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
        "`course setup` to create a course"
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
    spec = importlib.util.spec_from_file_location("course_config", path)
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

    canvas_id = getattr(module, "CANVAS_ID", None)
    if type(canvas_id) is not int:
        raise ConfigError(f"{path}: CANVAS_ID must be a number: {canvas_id!r}")
    paths = {}
    for name, default in (
        ("WORKBOOK", DEFAULT_WORKBOOK), ("EXPORTS", DEFAULT_EXPORTS),
    ):
        value = getattr(module, name, default)
        if not isinstance(value, (str, Path)):
            raise ConfigError(f"{path}: {name} must be a path: {value!r}")
        paths[name] = path.parent / Path(value).expanduser()
    configure_policies = getattr(module, "configure_policies", None)
    if configure_policies is not None and not callable(configure_policies):
        raise ConfigError(f"{path}: configure_policies must be a function")
    return CourseConfig(
        path=path,
        canvas_id=canvas_id,
        workbook=paths["WORKBOOK"],
        exports=paths["EXPORTS"],
        configure_policies=configure_policies,
    )


@dataclass(frozen=True)
class SetupResult:
    """What :func:`setup_course` did."""

    config: CourseConfig
    # files and directories that did not exist before
    created: list[Path]
    # rows now in each of the sections, lab_sections and students sheets
    counts: dict[str, int]
    # names of Canvas sections that were not added
    skipped_sections: list[str]
    # why no students were pulled, if so
    roster_problem: str | None


def setup_course(directory: Path, canvas_id: int) -> SetupResult:
    """
    Create a course directory from a Canvas course, which is only read.

    Writes the config file and a workbook with the course's sections and
    roster. Safe to repeat: an existing config file is kept, and in an
    existing workbook only students and missing section ids are updated (see
    :meth:`CanvasManager.pull_sections` and ``pull_students``). Nothing is
    written if Canvas cannot be read.

    :param directory:  course directory, created if needed
    :param canvas_id:  Canvas course id
    :raises ConfigError: if the directory is set up for another course
    """
    directory = Path(directory).resolve()
    path = directory / CONFIG_NAME
    created = []
    if path.exists():
        config = load_config(path)
        if config.canvas_id != canvas_id:
            raise ConfigError(
                f"{path} is for Canvas course {config.canvas_id}, not "
                f"{canvas_id}; use another directory"
            )
        workbook, exports = config.workbook, config.exports
    else:
        created.append(path)
        workbook = directory / DEFAULT_WORKBOOK
        exports = directory / DEFAULT_EXPORTS
    created += [item for item in (workbook, exports) if not item.exists()]

    check_not_open(workbook)
    cm = CourseManager(canvas_id, workbook, root=directory, grading_path=exports)
    try:
        skipped = cm.canvas.pull_sections()
        roster_problem = None
        try:
            cm.canvas.pull_students()
        except EmptyRosterError as error:
            roster_problem = str(error)

        exports.mkdir(parents=True, exist_ok=True)
        if path in created:
            path.write_text(
                _config_text(canvas_id, cm.canvas.course.name), encoding="utf-8")
        cm.save()
        counts = {
            table: cm.db_conn.execute(
                f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("sections", "lab_sections", "students")
        }
    finally:
        cm.close()
    return SetupResult(
        load_config(path), created, counts, skipped, roster_problem)


def _config_text(canvas_id: int, course_name: str) -> str:
    # the name goes into a docstring, which it must not be able to end
    name = " ".join(course_name.replace("\\", "/").replace('"', "'").split())
    return (
        TEMPLATE_PATH.read_text(encoding="utf-8")
        .replace("__CANVAS_ID__", str(canvas_id))
        .replace("__COURSE_NAME__", name)
    )
