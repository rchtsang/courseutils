"""Exceptions raised by courseutils.

Everything raised on purpose for a problem the user can act on derives from
:class:`CourseUtilsError`, so a caller can catch that one class and show the
message. Each class also derives from the builtin exception it is closest
to. Errors from ``canvasapi`` itself are not wrapped, see
``canvasapi.exceptions.CanvasException``.
"""


class CourseUtilsError(Exception):
    """Base class of every courseutils error."""


class CourseDataError(CourseUtilsError, ValueError):
    """Course data or an argument describing it is missing or invalid."""


class ConfigError(CourseUtilsError, ValueError):
    """A course's config file is missing or invalid."""


class PolicyError(CourseUtilsError, ValueError):
    """A grade policy or operation is misconfigured."""


class GradescopeError(CourseUtilsError, ValueError):
    """A Gradescope export is missing or not in the expected format."""


class ScriptError(CourseUtilsError, RuntimeError):
    """A script that provides an assignment's scores failed."""


class CanvasError(CourseUtilsError, RuntimeError):
    """Canvas cannot be used, or is not in the state an operation needs."""


class EmptyRosterError(CanvasError):
    """Canvas has no students in the course's sections."""


class CanvasTimeoutError(CanvasError, TimeoutError):
    """Canvas did not finish a background job in time."""
