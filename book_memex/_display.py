"""Terminal-safe display of archive and source values (closure D15).

Rich imports are deferred so CLI startup (``book-memex --help``) never pays
for ``rich`` unless a command actually renders output.
"""

from __future__ import annotations

import copy
import logging
import numbers
from typing import TYPE_CHECKING, List, Mapping

if TYPE_CHECKING:
    from rich.console import Console

#: What a neutralized character becomes: visible, one cell, never a control.
REPLACEMENT = "\ufffd"

# C0 except TAB and LF, then DEL, then C1.
_CONTROLS = (
    [chr(c) for c in range(0x20) if c not in (0x09, 0x0A)]
    + ["\x7f"]
    + [chr(c) for c in range(0x80, 0xA0)]
)
#: Explicit bidi embeddings, overrides and isolates.
BIDI_CONTROLS = (
    "\u202a\u202b\u202c\u202d\u202e"  # LRE RLE PDF LRO RLO
    "\u2066\u2067\u2068\u2069"  # LRI RLI FSI PDI
)

_MULTILINE = str.maketrans({ch: REPLACEMENT for ch in _CONTROLS})
_BLOCK = str.maketrans({ch: REPLACEMENT for ch in [*_CONTROLS, *BIDI_CONTROLS]})
_SINGLE_LINE = str.maketrans(
    {ch: REPLACEMENT for ch in [*_CONTROLS, "\n", *BIDI_CONTROLS]}
)


def clean(value: object, *, multiline: bool = False) -> str:
    """``str(value)`` with every terminal control replaced by U+FFFD.

    Tabs are kept. Newlines and bidi controls are replaced too unless
    ``multiline``; CRLF is folded to LF first in multiline mode.
    """
    text = value if isinstance(value, str) else str(value)
    if multiline:
        return text.replace("\r\n", "\n").translate(_MULTILINE)
    return text.translate(_SINGLE_LINE)


def clean_block(value: object) -> str:
    """``str(value)`` on several lines, with no control or bidi control."""
    text = value if isinstance(value, str) else str(value)
    return text.replace("\r\n", "\n").translate(_BLOCK)


def safe(value: object, *, multiline: bool = False) -> str:
    """:func:`clean`, then escaped so rich prints it as written, not as markup."""
    from rich.markup import escape as _escape_markup

    return _escape_markup(clean(value, multiline=multiline))


def harden(console: Console, *, bidi: bool = False) -> Console:
    """Make ``console`` replace C0, DEL and C1 controls in all it prints."""
    from rich.console import ConsoleOptions, RenderHook, RenderResult
    from rich.segment import Segment

    table = _BLOCK if bidi else _MULTILINE

    class _Inert:
        def __init__(self, renderable) -> None:
            self.renderable = renderable

        def __rich_console__(self, con, options: ConsoleOptions) -> RenderResult:
            for segment in con.render(self.renderable, options):
                if segment.control:
                    yield segment
                else:
                    text = segment.text.translate(table)
                    yield segment if text == segment.text else Segment(text, segment.style)

    class _InertHook(RenderHook):
        def process_renderables(self, renderables: List) -> List:
            return [_Inert(renderable) for renderable in renderables]

    console.push_render_hook(_InertHook())
    return console


def _make_rich_handler_class():
    from rich.logging import RichHandler

    class TerminalSafeRichHandler(RichHandler):
        """A ``RichHandler`` whose messages are single-line :func:`clean` text."""

        def render_message(self, record: logging.LogRecord, message: str):
            return super().render_message(record, clean(message))

    return TerminalSafeRichHandler


def __getattr__(name: str):
    if name == "TerminalSafeRichHandler":
        cls = _make_rich_handler_class()
        globals()[name] = cls
        return cls
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _clean_arg(arg: object) -> object:
    if arg is None or isinstance(arg, numbers.Number):
        return arg
    return clean(arg)


class TerminalSafeLogFilter(logging.Filter):
    """Cleans each record for a plain-text handler (uvicorn's, under ``serve``)."""

    def filter(self, record: logging.LogRecord) -> bool:
        text = record.msg if isinstance(record.msg, str) else str(record.msg)
        body = text.rstrip("\n")
        record.msg = clean(body) + text[len(body):]
        if isinstance(record.args, tuple):
            record.args = tuple(_clean_arg(a) for a in record.args)
        elif isinstance(record.args, Mapping):
            record.args = {k: _clean_arg(v) for k, v in record.args.items()}
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = clean_block(record.exc_text)
        if record.stack_info:
            record.stack_info = clean_block(record.stack_info)
        return True


def terminal_safe_log_config(base: Mapping) -> dict:
    """Copy a ``logging.config.dictConfig`` mapping with ``TerminalSafeLogFilter``."""
    config = copy.deepcopy(dict(base))
    filters = dict(config.get("filters") or {})
    filters["terminal_safe"] = {"()": f"{__name__}.TerminalSafeLogFilter"}
    config["filters"] = filters
    for handler in (config.get("handlers") or {}).values():
        handler["filters"] = [*handler.get("filters", []), "terminal_safe"]
    return config


__all__ = (
    "BIDI_CONTROLS", "REPLACEMENT", "TerminalSafeLogFilter",
    "TerminalSafeRichHandler", "clean", "clean_block", "harden", "safe",
    "terminal_safe_log_config",
)
