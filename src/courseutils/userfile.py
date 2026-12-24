"""Run the Python files a course directory holds: its config and scripts."""

import importlib.util
import sys
import traceback
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Iterator

from .errors import CourseUtilsError


@contextmanager
def errors_from(path: Path, error_type: type[CourseUtilsError]) -> Iterator[None]:
    """Turn any error into an ``error_type`` naming the line of a file."""
    try:
        yield
    except SyntaxError as error:
        raise error_type(
            f"{error.filename}:{error.lineno}: {error.msg}") from error
    except Exception as error:
        lines = [
            frame.lineno for frame in traceback.extract_tb(error.__traceback__)
            if frame.filename == str(path)
        ]
        where = f"{path}:{lines[-1]}" if lines else str(path)
        raise error_type(f"{where}: {type(error).__name__}: {error}") from error


def load_file(
    path: Path, name: str, error_type: type[CourseUtilsError],
) -> ModuleType:
    """
    Run a Python file and return it as a module.

    :param path:  absolute path of the file
    :param name:  module name, which is not ``__main__``
    :raises error_type: if it fails
    """
    # let the file import modules next to it, without letting them hide
    # installed ones
    if str(path.parent) not in sys.path:
        sys.path.append(str(path.parent))
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    with errors_from(path, error_type):
        spec.loader.exec_module(module)
    return module
