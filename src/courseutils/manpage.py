"""
The man page of the ``course`` command.

Commands and options come from their help texts in :mod:`courseutils.cli`, the
rest from ``course.1.template``. After changing either, update the copy that is
installed with the package::

    python -m courseutils.manpage

``course man`` always shows the current version.
"""

import re
from pathlib import Path

from typer.main import get_command

TEMPLATE_PATH = Path(__file__).parent / "course.1.template"
# only in a source checkout: installed as share/man/man1/course.1
PAGE_PATH = Path(__file__).parents[2] / "data" / "share" / "man" / "man1" / "course.1"


def _escape(text: str) -> str:
    """Escape text so that troff prints it as it is."""
    text = text.replace("\\", "\\e").replace("-", "\\-")
    # a line starting with these would be a request
    return re.sub(r"^(?=[.'])", r"\\&", text, flags=re.MULTILINE)


def _paragraphs(help: str) -> list[str]:
    """Convert a help text, with `code` in bold."""
    return [
        re.sub(r"`([^`]+)`", r"\\fB\1\\fR", _escape(" ".join(part.split())))
        for part in re.split(r"\n\s*\n", (help or "").strip())
    ]


def _argument(parameter) -> str:
    name = (parameter.metavar or parameter.name.upper()).strip("[]").replace("]", "")
    repeated = name.endswith("...")
    text = f"\\fI{_escape(name.removesuffix('...'))}\\fR"
    text += " ..." if repeated else ""
    return text if parameter.required else f"[{text}]"


def _option(parameter) -> str:
    text = ", ".join(
        f"\\fB{_escape(name)}\\fR" for name in sorted(
            [*parameter.opts, *parameter.secondary_opts], key=len))
    if not parameter.is_flag:
        text += f" \\fI{_escape((parameter.metavar or 'N').upper())}\\fR"
    return text


def _usage(name: str, command) -> str:
    parts = [f"\\fBcourse {_escape(name)}\\fR"]
    for parameter in command.params:
        if parameter.param_type_name == "argument":
            parts.append(_argument(parameter))
    for parameter in command.params:
        if parameter.param_type_name == "option":
            text = _option(parameter).split(", ")[-1]
            parts.append(text if parameter.required else f"[{text}]")
    return " ".join(parts)


def render() -> str:
    """Return the man page as troff source."""
    from .cli import app

    commands = get_command(app).commands
    synopsis = "\n.br\n".join(
        _usage(name, command) for name, command in commands.items())
    lines = []
    for name, command in commands.items():
        lines += [f".SS {_usage(name, command)}", "\n.PP\n".join(
            _paragraphs(command.help))]
        for parameter in command.params:
            is_option = parameter.param_type_name == "option"
            lines += [
                ".TP", _option(parameter) if is_option
                else _argument(parameter).strip("[]"),
                *_paragraphs(parameter.help)]
    return (
        TEMPLATE_PATH.read_text(encoding="utf-8")
        .replace("__SYNOPSIS__", synopsis)
        .replace("__COMMANDS__", "\n".join(lines))
    )


if __name__ == "__main__":
    PAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
    PAGE_PATH.write_text(render(), encoding="utf-8")
    print(PAGE_PATH)
