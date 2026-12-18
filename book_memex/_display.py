"""Terminal-safe display of archive and source values (closure D15).

Book metadata comes from third-party files (EPUB and OPF packages, PDF
info dictionaries, Calibre's ``metadata.opf``, OPDS feeds, ISBN lookups,
arkiv bundles), and file names come from whatever folder was imported.
Printed raw, a value holding ESC, another C0 control, DEL or a C1 control
(0x80-0x9f; 0x9b is a one-byte CSI) can clear or rewrite the screen,
retitle the window, plant an OSC 8 link or, in some terminals, write the
clipboard (OSC 52). A bidi override (U+202A-U+202E, U+2066-U+2069) can
reorder the rest of a line. rich's ``escape`` handles markup only, and
rich strips just BEL, BS, VT, FF and CR.

* :func:`clean` makes a value inert for a terminal. Each control becomes
  U+FFFD. A single-line field (the default) also loses newlines and bidi
  overrides; ``multiline=True`` keeps newlines and bidi for a body view
  (a description, a note, a review).
* :func:`safe` is :func:`clean` plus rich markup escaping: use it for
  every value placed in a string that rich parses (``console.print``,
  table cells and titles, progress descriptions, ``Confirm.ask``).
* :func:`clean_block` is for several lines that are not a body (a
  traceback, a log record, a machine format shown on a terminal): every
  control and bidi control is replaced, newlines and tabs are kept.
* :func:`harden` is a backstop for the CLI's consoles: whatever reaches
  them (a missed site, an exception message in a traceback, a log line)
  has its C0, DEL and C1 controls replaced. It cannot tell a single-line
  field from a body, so newlines and bidi are the call sites' job, except
  on a console hardened with ``bidi=True`` (the traceback console).

Display only: stored data and machine formats (JSON, CSV, YAML, BibTeX,
XML) never pass through these functions; they are written byte-exact.
"""

from __future__ import annotations

import copy
import logging
import numbers
from typing import List, Mapping

from rich.console import Console, ConsoleOptions, RenderHook, RenderResult
from rich.logging import RichHandler
from rich.markup import escape as _escape_markup
from rich.segment import Segment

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
    ``multiline``; a multi-line value has CRLF folded to LF first, so a
    body written on Windows does not end each line in U+FFFD.
    """
    text = value if isinstance(value, str) else str(value)
    if multiline:
        return text.replace("\r\n", "\n").translate(_MULTILINE)
    return text.translate(_SINGLE_LINE)


def clean_block(value: object) -> str:
    """``str(value)`` on several lines, with no control or bidi control.

    For multi-line text that is not a body view: a traceback, a log
    record, a machine format shown on a terminal. Newlines and tabs are
    kept (CRLF folded to LF); every other C0 control, DEL, C1 control and
    bidi control becomes U+FFFD.
    """
    text = value if isinstance(value, str) else str(value)
    return text.replace("\r\n", "\n").translate(_BLOCK)


def safe(value: object, *, multiline: bool = False) -> str:
    """:func:`clean`, then escaped so rich prints it as written, not as markup."""
    return _escape_markup(clean(value, multiline=multiline))


class _Inert:
    """A renderable whose text segments carry no C0, DEL or C1 control."""

    def __init__(self, renderable, table=_MULTILINE) -> None:
        self.renderable = renderable
        self.table = table

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        for segment in console.render(self.renderable, options):
            # A control segment is rich's own cursor movement (progress
            # bars, live displays); only text can come from the archive.
            if segment.control:
                yield segment
            else:
                text = segment.text.translate(self.table)
                yield segment if text == segment.text else Segment(text, segment.style)


class _InertHook(RenderHook):
    def __init__(self, table) -> None:
        self.table = table

    def process_renderables(self, renderables: List) -> List:
        return [_Inert(renderable, self.table) for renderable in renderables]


def harden(console: Console, *, bidi: bool = False) -> Console:
    """Make ``console`` replace C0, DEL and C1 controls in all it prints.

    With ``bidi`` it replaces bidi controls too: for a console that never
    shows a body view, such as the one that prints tracebacks.
    """
    console.push_render_hook(_InertHook(_BLOCK if bidi else _MULTILINE))
    return console


class TerminalSafeRichHandler(RichHandler):
    """A ``RichHandler`` whose messages are single-line :func:`clean` text.

    Log messages name files, titles and exception text from imports. The
    handler renders them without markup, so no escaping is needed; the
    traceback, rendered separately, is covered when the handler's console
    is :func:`harden`-ed.
    """

    def render_message(self, record: logging.LogRecord, message: str):
        return super().render_message(record, clean(message))


def _clean_arg(arg: object) -> object:
    """A log argument with no control in its text; numbers stay numbers
    (``%d`` and ``%.1f`` still format them)."""
    if arg is None or isinstance(arg, numbers.Number):
        return arg
    return clean(arg)


class TerminalSafeLogFilter(logging.Filter):
    """Cleans each record for a plain-text handler (uvicorn's, under ``serve``).

    uvicorn logs "Exception in ASGI application" with the traceback, and an
    exception message can carry a title, a file name or request text; its
    handlers printed all of it raw (closure D15). The filter runs before
    the formatter, so uvicorn's own colours survive: the message (an
    exception object too: uvicorn logs some bare) and its arguments become
    single-line :func:`clean` text (the access log's client address, method
    and path are arguments), and the traceback and stack a
    :func:`clean_block`. A message's trailing newlines, which uvicorn puts
    before a traceback, are kept.
    """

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
    """A copy of a ``logging.config.dictConfig`` mapping (uvicorn's
    ``LOGGING_CONFIG``) whose every handler runs :class:`TerminalSafeLogFilter`.

    The filter is named by import path, so the mapping also works in the
    child process that ``serve --reload`` starts.
    """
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
