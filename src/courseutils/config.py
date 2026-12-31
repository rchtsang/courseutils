"""The Python config file in a course's root directory.

``course setup`` writes it from ``course_config.py.template``. It is run every
time the course is opened, so its values may be computed.
"""

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import CourseManager
from .errors import ConfigError, EmptyRosterError
from .scores import SCRIPTS_DIR
from .userfile import load_file
from .workbook import check_not_open

CONFIG_NAME = "course_config.py"
TEMPLATE_PATH = Path(__file__).parent / "course_config.py.template"
README_TEMPLATE_PATH = Path(__file__).parent / "README.md.template"
GITIGNORE_TEMPLATE_PATH = Path(__file__).parent / "gitignore.template"

DEFAULT_DATA_DIR = "data"
# in the data directory
DEFAULT_WORKBOOK_NAME = "data.xlsx"


@dataclass(frozen=True)
class CourseConfig:
    """Values read from a config file."""

    path: Path
    canvas_id: int
    workbook: Path
    data_dir: Path
    configure_policies: Callable[[CourseManager], None] | None

    @property
    def root(self) -> Path:
        """The course directory."""
        return self.path.parent

    @property
    def scripts_dir(self) -> Path:
        """Where ``course script`` writes scripts."""
        return self.root / SCRIPTS_DIR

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
            root=self.root, grading_path=self.data_dir)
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

    >>> from courseutils.example import example_course
    >>> cm = example_course()
    >>> find_config(cm.root / "data").name
    'course_config.py'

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

    >>> from courseutils.example import example_course
    >>> example = example_course()
    >>> config = load_config(find_config(example.root))
    >>> config.canvas_id, config.workbook.name
    (1, 'data.xlsx')
    >>> with config.open() as cm:
    ...     cm.build_grades()

    :raises ConfigError: if it fails or has invalid values
    """
    path = Path(path).resolve()
    if not path.is_file():
        raise ConfigError(f"config file not found: {path}")
    module = load_file(path, "course_config", ConfigError)

    if hasattr(module, "EXPORTS"):
        # ignoring it would only show up later, as missing scores
        raise ConfigError(
            f"{path}: EXPORTS is now called DATA_DIR, and \"data\" by default; "
            "rename it here, and the directory if you like")
    canvas_id = getattr(module, "CANVAS_ID", None)
    if type(canvas_id) is not int:
        raise ConfigError(f"{path}: CANVAS_ID must be a number: {canvas_id!r}")

    def read_path(name: str, default: str | Path) -> Path:
        value = getattr(module, name, default)
        if not isinstance(value, (str, Path)):
            raise ConfigError(f"{path}: {name} must be a path: {value!r}")
        return path.parent / Path(value).expanduser()

    data_dir = read_path("DATA_DIR", DEFAULT_DATA_DIR)
    workbook = read_path("WORKBOOK", data_dir / DEFAULT_WORKBOOK_NAME)
    configure_policies = getattr(module, "configure_policies", None)
    if configure_policies is not None and not callable(configure_policies):
        raise ConfigError(f"{path}: configure_policies must be a function")
    return CourseConfig(
        path=path,
        canvas_id=canvas_id,
        workbook=workbook,
        data_dir=data_dir,
        configure_policies=configure_policies,
    )


@dataclass(frozen=True)
class SetupResult:
    """What :func:`setup_course` did."""

    config: CourseConfig
    # files written from a template: the config file, README.md, .gitignore
    text_files: list[Path]
    # files and directories that did not exist before
    created: list[Path]
    # text files that were replaced; the previous ones end in .bak
    overwritten: list[Path]
    # rows now in each of the sections, lab_sections and students sheets
    counts: dict[str, int]
    # names of Canvas sections that are not in the workbook
    skipped_sections: list[str]
    # why no students were pulled, if so
    roster_problem: str | None


def setup_course(
    directory: Path, canvas_id: int, overwrite: bool = False,
) -> SetupResult:
    """
    Create a course directory from a Canvas course, which is only read.

    Writes the config file, README.md, .gitignore and a workbook with the
    course's sections and roster, and creates the data and scripts
    directories. Safe to repeat: existing text files are kept, and in an
    existing workbook only students and missing section ids are updated (see
    :meth:`CanvasManager.pull_sections` and ``pull_students``). Nothing is
    written if Canvas cannot be read.

    :param directory:  course directory, created if needed
    :param canvas_id:  Canvas course id
    :param overwrite:  replace existing text files with new ones, keeping the
        previous ones as ``<name>.bak``. The workbook is never replaced.
    :raises ConfigError: if the directory is set up for another course, or
        overwriting its config file would lose track of the workbook
    """
    directory = Path(directory).resolve()
    path = directory / CONFIG_NAME
    default_data_dir = directory / DEFAULT_DATA_DIR
    default_paths = default_data_dir / DEFAULT_WORKBOOK_NAME, default_data_dir
    if path.exists():
        config = load_config(path)
        if config.canvas_id != canvas_id:
            raise ConfigError(
                f"{path} is for Canvas course {config.canvas_id}, not "
                f"{canvas_id}; use another directory"
            )
        workbook, data_dir = config.workbook, config.data_dir
        if overwrite and (workbook, data_dir) != default_paths:
            raise ConfigError(
                f"{path} has its own DATA_DIR or WORKBOOK, which overwriting "
                "it would reset, so nothing was changed. To replace only "
                "README.md or .gitignore, delete them and run `course setup` "
                "without --overwrite")
    else:
        workbook, data_dir = default_paths
    scripts_dir = directory / SCRIPTS_DIR
    text_files = [path, directory / "README.md", directory / ".gitignore"]
    created = [
        item for item in (*text_files, workbook, data_dir, scripts_dir)
        if not item.exists()]
    overwritten = []

    check_not_open(workbook)
    cm = CourseManager(canvas_id, workbook, root=directory, grading_path=data_dir)
    try:
        skipped = cm.canvas.pull_sections()
        roster_problem = None
        try:
            cm.canvas.pull_students()
        except EmptyRosterError as error:
            roster_problem = str(error)

        data_dir.mkdir(parents=True, exist_ok=True)
        scripts_dir.mkdir(exist_ok=True)
        name = cm.canvas.course.name
        texts = (
            _config_text(canvas_id, name), _readme_text(name),
            GITIGNORE_TEMPLATE_PATH.read_text(encoding="utf-8"))
        for file, text in zip(text_files, texts, strict=True):
            data = text.encode("utf-8")
            if file not in created:
                # an unchanged file must not replace an earlier .bak
                if not overwrite or file.read_bytes() == data:
                    continue
                shutil.copy2(file, file.with_name(file.name + ".bak"))
                overwritten.append(file)
            file.write_bytes(data)
        cm.save()
        counts = {
            table: cm.db_conn.execute(
                f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("sections", "lab_sections", "students")
        }
    finally:
        cm.close()
    return SetupResult(
        load_config(path), text_files, created, overwritten, counts, skipped,
        roster_problem)


def _config_text(canvas_id: int, course_name: str) -> str:
    # the name goes into a docstring, which it must not be able to end
    name = " ".join(course_name.replace("\\", "/").replace('"', "'").split())
    return (
        TEMPLATE_PATH.read_text(encoding="utf-8")
        .replace("__CANVAS_ID__", str(canvas_id))
        .replace("__COURSE_NAME__", name)
    )


def _readme_text(course_name: str) -> str:
    return README_TEMPLATE_PATH.read_text(encoding="utf-8").replace(
        "__COURSE_NAME__", " ".join(course_name.split()))
