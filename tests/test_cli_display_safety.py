"""D15: terminal display sanitizer replaces control characters while keeping safe text."""

from __future__ import annotations

import io
import logging

import pytest
from rich.console import Console

from book_memex._display import (
    REPLACEMENT,
    TerminalSafeLogFilter,
    clean,
    clean_block,
    harden,
    safe,
)


class TestDisplaySanitizer:
    @pytest.mark.parametrize(
        "char",
        ["\x00", "\x07", "\x08", "\n", "\x0b", "\r", "\x1b", "\x7f", "\x80", "\x9b", "\u202e", "\u2066"],
    )
    def test_single_line_replaces_controls_and_bidi(self, char):
        assert clean(f"a{char}b") == f"a{REPLACEMENT}b"

    def test_multiline_and_block_preserve_tabs_and_newlines(self):
        assert clean("a\tb\r\nc\x1b[2J\u202e", multiline=True) == f"a\tb\nc{REPLACEMENT}[2J\u202e"
        assert clean_block("a\tb\r\nc\x1b[2J\u202e") == f"a\tb\nc{REPLACEMENT}[2J{REPLACEMENT}"

    def test_safe_escapes_rich_markup(self):
        assert safe("[bold]x[/bold]\x1b[31m") == f"\\[bold]x\\[/bold]{REPLACEMENT}[31m"

    def test_harden_neutralizes_raw_console_output(self):
        buf = io.StringIO()
        con = harden(Console(file=buf, force_terminal=False, color_system=None))
        con.print("hi\x1b[2J\x9bthere")
        out = buf.getvalue()
        assert "\x1b" not in out and "\x9b" not in out and REPLACEMENT in out

    def test_log_filter_cleans_message_and_args(self):
        rec = logging.LogRecord("t", logging.WARNING, "f", 1, "bad %s\x1b[2J", ("x\x9by",), None)
        assert TerminalSafeLogFilter().filter(rec) is True
        assert "\x1b" not in rec.msg and "\x9b" not in rec.args[0]
