"""docs/integrations/mcp.md names exactly the registered MCP tools (it listed
the pre-contract surface until the closure pass of 2026-12-18)."""
from __future__ import annotations

from book_memex.library_db import Library


def test_mcp_docs_name_exactly_the_registered_tools(tmp_path):
    import asyncio
    import re
    from pathlib import Path

    from book_memex.mcp.server import create_mcp_server

    lib = Library.open(tmp_path / "lib")
    try:
        server = create_mcp_server(lib, allow_hard_delete=False)
        registered = {t.name for t in asyncio.run(server.list_tools())}
    finally:
        lib.close()
    doc = (Path(__file__).resolve().parents[1] / "docs" / "integrations" / "mcp.md").read_text()
    # Tool names are the first backticked cell of each table row, plus the
    # names in the grouping table.
    documented = {
        m.group(1) for m in (re.match(r"\| `([a-z_]+)`", line) for line in doc.splitlines()) if m
    }
    for line in doc.splitlines():
        if line.startswith("| ") and "`" in line and not line.startswith("| `"):
            documented |= set(re.findall(r"`([a-z_]+)`", line.split("|")[2]))
    documented.discard("update_books")  # has its own section
    assert registered - documented == {"update_books"}
    assert documented <= registered
    assert f"registers {len(registered) - 8} tools, plus 8 deprecated aliases" in doc
