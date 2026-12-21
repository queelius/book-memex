"""One failed MCP tool call must not poison the long-lived server session.

Audit 2026-12-17, book-A-B3: a flush failure (FK, NOT NULL, ``database is
locked``) left the shared scoped session in ``PendingRollbackError``, so
every later tool call failed until the server restarted. The tools now run
through FastMCP's real ``call_tool`` path here, not as bare ``*_impl`` calls.
"""
import asyncio
import json
import sqlite3

import pytest

pytest.importorskip("mcp")

from mcp.server.fastmcp.exceptions import ToolError

from book_memex.db.models import Book, PersonalMetadata
from book_memex.library_db import Library
from book_memex.mcp import tools as mcp_tools
from book_memex.mcp.server import create_mcp_server


@pytest.fixture
def lib(tmp_path):
    lib = Library.open(tmp_path / "lib")
    lib.session.add(Book(unique_id="u1", title="One"))
    lib.session.commit()
    yield lib
    lib.close()


def _call(server, name, args):
    return asyncio.run(server.call_tool(name, args))


def _payload(result):
    """The JSON payload of a FastMCP call_tool result."""
    if isinstance(result, tuple):  # (content blocks, structured output)
        structured = result[1]
        return structured.get("result", structured)
    return json.loads(result[0].text)


def test_failed_flush_does_not_poison_later_calls(lib, monkeypatch):
    def failing_list_marginalia(session, **kwargs):
        # A flush that violates the books FK, like the original repro's
        # set_reading_progress(book_id=9999).
        session.add(PersonalMetadata(book_id=9999))
        session.flush()

    monkeypatch.setattr(mcp_tools, "list_marginalia_impl", failing_list_marginalia)
    server = create_mcp_server(lib)

    with pytest.raises(ToolError):
        _call(server, "list_marginalia", {})

    record = _payload(_call(server, "get_record", {"uri": "book-memex://book/u1"}))
    assert record["title"] == "One"
    # A write tool works too, and nothing from the failed call persisted.
    _call(server, "set_reading_progress",
          {"book_uri": record["uri"], "anchor": {"page": 2}, "percentage": 10})
    assert lib.session.query(PersonalMetadata).filter_by(book_id=9999).count() == 0
    assert lib.session.query(PersonalMetadata).count() == 1


def test_set_reading_progress_unknown_book_is_not_found(lib):
    server = create_mcp_server(lib)
    res = _payload(_call(server, "set_reading_progress", {
        "book_uri": "book-memex://book/no-such-book", "anchor": {"page": 1},
    }))
    assert res == {"status": "not_found", "uri": "book-memex://book/no-such-book"}
    record = _payload(_call(server, "get_record", {"uri": "book-memex://book/u1"}))
    assert record["unique_id"] == "u1"
    assert lib.session.query(PersonalMetadata).count() == 0


def test_each_call_sees_fresh_rows(lib):
    """Rows written by another process between calls are visible."""
    server = create_mcp_server(lib)
    assert _payload(_call(server, "get_record", {"uri": "book-memex://book/u1"}))["title"] == "One"

    # Another process (the CLI, the web server) renames the book.
    con = sqlite3.connect(lib.db_path)
    con.execute("UPDATE books SET title = 'Renamed' WHERE unique_id = 'u1'")
    con.commit()
    con.close()

    assert _payload(_call(server, "get_record", {"uri": "book-memex://book/u1"}))["title"] == "Renamed"


def test_tool_signatures_survive_the_wrapper(lib):
    """The guard must not hide argument schemas from MCP clients."""
    server = create_mcp_server(lib)
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert len(tools) == 21
    props = tools["set_reading_progress"].inputSchema["properties"]
    assert {"book_uri", "anchor", "percentage", "force"} == set(props)
    assert set(tools["set_reading_progress"].inputSchema["required"]) == {"book_uri", "anchor"}
