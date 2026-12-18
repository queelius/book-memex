"""Wire-level tests for the contract-v2 MCP surface (memex docs/contract.md).

Every call goes through a real MCP client session (in-memory transport), so
these pin what an agent sees: tool names, annotations, argument names,
result envelopes and errors. Fixtures are synthetic.
"""
import asyncio
import json
import shutil
from contextlib import asynccontextmanager
from importlib.metadata import version as pkg_version

import anyio
import pytest

pytest.importorskip("mcp")

from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from book_memex.db.models import Book, BookContent, File
from book_memex.library_db import Library
from book_memex.mcp.server import create_mcp_server
from book_memex.mcp.sql_executor import SqlBounds

TXT_BODY = "Café menu: don't panic.\nSecond line with quantum words.\n"
LONG_PAGE = "Long page. " * 500  # 5500 characters


@asynccontextmanager
async def _connect(server):
    """A client session on *server*, plus the InitializeResult."""
    low = server._mcp_server
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        async with anyio.create_task_group() as tg:
            tg.start_soon(lambda: low.run(
                server_streams[0], server_streams[1],
                low.create_initialization_options(), raise_exceptions=False,
            ))
            async with ClientSession(*client_streams) as client:
                init = await client.initialize()
                yield client, init
            tg.cancel_scope.cancel()


class Wire:
    """Synchronous helpers over one server: each call opens a session."""

    def __init__(self, server):
        self.server = server

    def run(self, fn):
        async def main():
            async with _connect(self.server) as (client, init):
                return await fn(client, init)
        return asyncio.run(main())

    def call(self, name, **args):
        """``(is_error, payload)``: the parsed result, or the error text."""
        async def go(client, _init):
            return await client.call_tool(name, args)
        result = self.run(go)
        if result.isError:
            return True, " ".join(c.text for c in result.content)
        if result.structuredContent is not None:
            data = result.structuredContent
            if set(data) == {"result"}:  # a list-returning tool
                return False, data["result"]
            return False, data
        # A tool annotated ``-> list`` sends one text block per item.
        items = [json.loads(c.text) for c in result.content]
        return False, items if name in LIST_TOOLS else items[0]

    def ok(self, name, **args):
        is_error, payload = self.call(name, **args)
        assert not is_error, f"{name} failed: {payload}"
        return payload

    def err(self, name, **args):
        is_error, payload = self.call(name, **args)
        assert is_error, f"{name} should have failed, got {payload!r}"
        return payload


@pytest.fixture
def library(tmp_path, sample_epub):
    """Three books: an EPUB (chapters), a TXT (one text segment) and a
    synthetic PDF-shaped book with page segments (reportlab is optional)."""
    lib = Library.open(tmp_path / "lib")
    epub_src = tmp_path / "phase.epub"
    shutil.copy(sample_epub, epub_src)
    epub = lib.add_book(epub_src, metadata={
        "title": "Phase Sample", "creators": ["Test Author"],
        "subjects": ["Statistics"], "language": "en",
    }, extract_text=True)
    txt_src = tmp_path / "notes.txt"
    txt_src.write_bytes(TXT_BODY.encode("utf-8"))
    txt = lib.add_book(txt_src, metadata={
        "title": "Plain Text Notes", "creators": ["Ada Writer"], "language": "fr",
    }, extract_text=True)

    pdf = Book(unique_id="synthetic-pdf-0001", title="Paged Treatise")
    lib.session.add(pdf)
    lib.session.flush()
    pdf_file = File(book_id=pdf.id, path="paged.pdf", format="pdf",
                    file_hash="f" * 64, size_bytes=1)
    lib.session.add(pdf_file)
    lib.session.flush()
    pages = ["Page one opens.", "Page two holds Bayesian words.", LONG_PAGE]
    for n, body in enumerate(pages, start=1):
        lib.session.add(BookContent(
            file_id=pdf_file.id, content=body, start_page=n, end_page=n,
            segment_type="page", segment_index=n - 1, anchor={"page": n},
            extractor_version="test", extraction_status="ok",
        ))
    lib.session.commit()
    ids = {"epub": epub.uri, "txt": txt.uri, "pdf": pdf.uri}
    yield lib, ids
    lib.close()


@pytest.fixture
def wire(library):
    lib, _ = library
    return Wire(create_mcp_server(lib, allow_hard_delete=False))


@pytest.fixture
def uris(library):
    return library[1]


LIST_TOOLS = {"search_book_content", "search_library_content"}

CANONICAL = {
    "get_schema", "execute_sql", "get_record", "get_record_kinds", "list_changes",
    "archive_record", "restore_record", "search_books", "search_content",
    "get_segments", "recent_activity", "library_stats", "add_marginalia",
    "list_marginalia", "update_marginalia", "start_reading_session",
    "end_reading_session", "list_reading_sessions", "get_reading_progress",
    "set_reading_progress", "update_books",
}
ALIASES = {
    "get_marginalia": "get_record",
    "delete_marginalia": "archive_record",
    "restore_marginalia": "restore_record",
    "delete_reading_session": "archive_record",
    "restore_reading_session": "restore_record",
    "search_book_content": "search_content",
    "search_library_content": "search_content",
    "get_segment": "get_segments",
}
READ_ONLY = {
    "get_schema", "execute_sql", "get_record", "get_record_kinds", "list_changes",
    "search_books", "search_content", "get_segments", "recent_activity",
    "library_stats", "list_marginalia", "list_reading_sessions",
    "get_reading_progress", "get_marginalia", "search_book_content",
    "search_library_content", "get_segment",
}


# ---------------------------------------------------------------------------
# C19 hygiene
# ---------------------------------------------------------------------------


def test_server_info_version_and_instructions(wire):
    async def go(client, init):
        return init
    init = wire.run(go)
    assert init.serverInfo.name == "book-memex"
    assert init.serverInfo.version == pkg_version("book-memex")
    assert init.instructions and len(init.instructions) <= 1000
    assert "book-memex://book/" in init.instructions
    assert "untrusted" in init.instructions


def test_tool_list_annotations_and_descriptions(wire):
    async def go(client, _init):
        return (await client.list_tools()).tools
    tools = {t.name: t for t in wire.run(go)}
    assert set(tools) == CANONICAL | set(ALIASES)
    for name, t in tools.items():
        assert t.description and t.description.strip(), name
        assert t.annotations is not None, name
        assert t.annotations.readOnlyHint is (name in READ_ONLY), name
        if name not in READ_ONLY:
            assert t.annotations.destructiveHint is not None, name
    for old, new in ALIASES.items():
        assert tools[old].description.startswith("Deprecated alias of "), old
        assert new.split("(")[0] in tools[old].description, old
    # Schema prose lives in get_schema, not in tool descriptions (C14).
    assert len(tools["execute_sql"].description) < 600
    assert "CREATE TABLE" not in tools["execute_sql"].description


# ---------------------------------------------------------------------------
# C12 execute_sql
# ---------------------------------------------------------------------------


def test_execute_sql_envelope_and_cte(wire):
    out = wire.ok("execute_sql", sql=(
        "WITH t AS (SELECT title FROM books WHERE archived_at IS NULL) "
        "SELECT count(*) AS n FROM t"
    ))
    assert set(out) == {"columns", "rows", "row_count", "truncated", "reason"}
    assert out["columns"] == ["n"]
    assert out["rows"] == [{"n": 3}]
    assert out["truncated"] is False and out["reason"] is None


def test_execute_sql_limits_clamp_and_aliases(library):
    lib, _ = library
    w = Wire(create_mcp_server(lib, sql_bounds=SqlBounds(default_limit=5, max_limit=7)))
    ten = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 10) SELECT x FROM c"
    out = w.ok("execute_sql", sql=ten)
    assert out["row_count"] == 5 and out["truncated"] and out["reason"] == "row_limit"
    assert w.ok("execute_sql", sql=ten, limit=100)["row_count"] == 7
    assert w.ok("execute_sql", sql=ten, limit=2)["row_count"] == 2
    # Deprecated names: query= for sql=, max_rows= for limit=.
    assert w.ok("execute_sql", query=ten, max_rows=3)["row_count"] == 3
    assert "deprecated alias" in w.err("execute_sql", sql=ten, query="SELECT 1")
    assert "required" in w.err("execute_sql")


def test_execute_sql_params_blob_and_refusals(wire, tmp_path):
    out = wire.ok("execute_sql", sql="SELECT :b AS b, x'00ff' AS blob", params={"b": "x"})
    assert out["rows"] == [{"b": "x", "blob": {"$blob": 2}}]
    assert wire.ok("execute_sql", sql="SELECT ? AS a", params=[7])["rows"] == [{"a": 7}]
    wire.err("execute_sql", sql="DELETE FROM books")
    wire.err("execute_sql", sql="UPDATE books SET title = 'x'")
    wire.err("execute_sql", sql="ATTACH DATABASE ':memory:' AS other")
    wire.err("execute_sql", sql="SELECT 1; SELECT 2")
    # D3: database_list names host paths, so it is refused.
    refused = wire.err("execute_sql", sql="PRAGMA database_list")
    assert str(tmp_path) not in refused
    assert "database_list" in refused


def test_execute_sql_deadline(library):
    lib, _ = library
    w = Wire(create_mcp_server(lib, sql_bounds=SqlBounds(deadline_s=0.2)))
    slow = ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c "
            "WHERE x < 50000000) SELECT count(*) FROM c")
    assert "deadline" in w.err("execute_sql", sql=slow).lower()


# ---------------------------------------------------------------------------
# C14 get_schema
# ---------------------------------------------------------------------------


def test_get_schema_hides_shadow_and_legacy_tables(wire):
    schema = wire.ok("get_schema")
    tables = schema["tables"]
    assert {"books", "marginalia", "reading_sessions", "tombstones"} <= set(tables)
    assert tables["books_fts"]["type"] == "fts5"
    for hidden in ("books_fts_data", "books_fts_idx", "books_fts_config",
                   "text_chunks", "annotations", "sqlite_sequence"):
        assert hidden not in tables, hidden
    # Legacy tables that exist are named, not described.
    assert "enrichment_history" in schema["hidden_legacy_tables"]
    books = tables["books"]
    assert books["record_kind"] == "book"
    cols = {c["name"]: c for c in books["columns"]}
    assert cols["archived_at"]["soft_delete"] is True
    assert cols["created_at"]["tz"] == "utc-naive"
    # A new library has run every `lib migrate` step: changed_at is the cursor.
    assert cols["changed_at"].get("change_cursor") is True
    assert "change_cursor" not in cols["updated_at"]
    assert "CREATE TABLE books" in books["ddl"]
    assert schema["tips"]


def test_get_schema_tz_values_are_c14_values(wire):
    # C14 defines tz as utc, utc-naive, local-naive or source; "mixed" was
    # emitted for columns whose older rows are local time (review F5).
    tables = wire.ok("get_schema")["tables"]
    seen = {c["tz"] for t in tables.values() for c in t.get("columns", []) if "tz" in c}
    assert seen <= {"utc", "utc-naive", "local-naive", "source"}, seen
    pm = {c["name"]: c for c in tables["personal_metadata"]["columns"]}
    assert pm["date_started"]["tz"] == "local-naive"
    assert "UTC since 2026-12" in pm["date_started"]["note"]


# ---------------------------------------------------------------------------
# C13 / C15 get_record and fragments
# ---------------------------------------------------------------------------


def test_get_record_book_and_not_found(wire, uris):
    rec = wire.ok("get_record", uri=uris["epub"])
    assert rec["uri"] == uris["epub"] and rec["kind"] == "book"
    assert rec["formats"] == ["epub"]
    assert "fragment" not in rec
    assert rec["created_at"].endswith("Z")
    missing = "book-memex://book/no-such-book#page=3"
    assert wire.ok("get_record", uri=missing) == {"status": "not_found", "uri": missing}
    assert wire.ok("get_record", uri="book-memex://marginalia/nope") == {
        "status": "not_found", "uri": "book-memex://marginalia/nope"}
    # An unknown kind or a foreign scheme is an error, not "not found".
    wire.err("get_record", uri="book-memex://shelf/1")
    wire.err("get_record", uri="mail-memex://email/1")
    wire.err("get_record", uri="not a uri")


def test_get_record_page_fragment(wire, uris):
    rec = wire.ok("get_record", uri=uris["pdf"] + "#page=2")
    assert rec["uri"] == uris["pdf"]
    assert rec["fragment"] == "page=2"
    seg = rec["segment"]
    assert seg["type"] == "page" and seg["page"] == 2
    assert "Bayesian" in seg["text"] and seg["truncated"] is False
    long = wire.ok("get_record", uri=uris["pdf"] + "#page=3")["segment"]
    assert long["truncated"] is True and long["text"] == LONG_PAGE[:4000]
    nowhere = wire.ok("get_record", uri=uris["pdf"] + "#page=99")
    assert nowhere["segment"] is None and nowhere["segment_note"]


def test_get_record_epubcfi_fragment(wire, uris):
    hits = wire.ok("search_content", query="Bayesian", book_uri=uris["epub"])["hits"]
    assert hits, "the EPUB chapter should be indexed"
    cfi = hits[0]["fragment"]
    assert cfi.startswith("epubcfi(")
    rec = wire.ok("get_record", uri=hits[0]["uri"])
    assert rec["fragment"] == cfi
    assert rec["segment"]["precision"] == "exact"
    assert "Priors" in rec["segment"]["text"]
    # A CFI pointing inside the chapter resolves to the chapter start.
    inside = cfi[:-1] + "/2/1:0)"
    rec = wire.ok("get_record", uri=uris["epub"] + "#" + inside)
    assert rec["segment"]["precision"] == "chapter"
    assert "Priors" in rec["segment"]["text"]


def test_get_record_offset_fragment_counts_utf8_bytes(wire, uris):
    rec = wire.ok("get_record", uri=uris["txt"] + "#offset=0,length=5")
    assert rec["segment"]["text"] == "Café"
    rec = wire.ok("get_record", uri=uris["txt"] + "#offset=6,length=4")
    assert rec["segment"]["text"] == "menu"


def test_get_record_echoes_unresolved_fragment(wire, uris):
    rec = wire.ok("get_record", uri=uris["epub"] + "#text-match=priors")
    assert rec["fragment"] == "text-match=priors"
    assert rec["segment"] is None and rec["segment_note"]


def test_list_changes_over_the_wire(tmp_path):
    from book_memex.db.models import Book

    lib = Library.open(tmp_path / "changes")
    for i in range(3):
        lib.session.add(Book(unique_id=f"w{i}", title="W"))
        lib.session.commit()
    w = Wire(create_mcp_server(lib))
    out = w.ok("list_changes", limit=1_000_000)
    assert len(out["upserts"]) == 3 and out["has_more"] is False
    first = w.ok("list_changes", limit=1)
    assert first["has_more"] is True and first["next_cursor"]
    rest = w.ok("list_changes", cursor=first["next_cursor"])
    assert [u["uri"] for u in first["upserts"] + rest["upserts"]] == [
        f"book-memex://book/w{i}" for i in range(3)]
    w.err("list_changes", cursor="%%%")
    lib.close()


def test_get_record_kinds_updated_column(wire):
    kinds = {k["kind"]: k for k in wire.ok("get_record_kinds")["kinds"]}
    assert set(kinds) == {"book", "marginalia", "reading"}
    # A new library records every heavy step at creation, so the local-clock
    # change time is the cursor (db.change_cursor, review F2).
    assert kinds["book"] == {"kind": "book", "table": "books", "id_column": "unique_id",
                             "updated_column": "changed_at"}
    assert kinds["marginalia"]["updated_column"] == "changed_at"
    assert kinds["reading"]["updated_column"] == "changed_at"


# ---------------------------------------------------------------------------
# C18 lifecycle and the D2 hard-delete gate
# ---------------------------------------------------------------------------


def test_archive_and_restore_book(wire, uris):
    archived = wire.ok("archive_record", uri=uris["txt"])
    assert archived["uri"] == uris["txt"] and archived["archived_at"].endswith("Z")
    titles = [b["title"] for b in wire.ok("search_books")["books"]]
    assert "Plain Text Notes" not in titles
    # Archived records still resolve (C13), and archiving is idempotent.
    assert wire.ok("get_record", uri=uris["txt"])["archived_at"] == archived["archived_at"]
    assert wire.ok("archive_record", uri=uris["txt"])["archived_at"] == archived["archived_at"]
    assert wire.ok("search_content", query="panic")["hits"] == []
    restored = wire.ok("restore_record", uri=uris["txt"])
    assert restored == {"uri": uris["txt"], "archived_at": None}
    assert "Plain Text Notes" in [b["title"] for b in wire.ok("search_books")["books"]]
    assert wire.ok("search_content", query="panic")["hits"]


def test_archive_and_restore_note_and_session(wire, uris):
    note = wire.ok("add_marginalia", target_uris=[uris["epub"]], body="a thought")
    rs = wire.ok("start_reading_session", book_uri=uris["epub"])
    for uri in (note["uri"], rs["uri"]):
        out = wire.ok("archive_record", uri=uri)
        assert out["uri"] == uri and out["archived_at"]
        assert wire.ok("get_record", uri=uri)["archived_at"] == out["archived_at"]
        assert wire.ok("restore_record", uri=uri) == {"uri": uri, "archived_at": None}
    missing = "book-memex://reading/nope"
    assert wire.ok("archive_record", uri=missing) == {"status": "not_found", "uri": missing}
    assert wire.ok("restore_record", uri=missing) == {"status": "not_found", "uri": missing}


def test_hard_delete_is_refused_by_default(wire, uris):
    msg = wire.err("archive_record", uri=uris["txt"], hard=True)
    assert "book-memex book delete" in msg and "BOOK_MEMEX_MCP_HARD_DELETE=1" in msg
    assert wire.ok("get_record", uri=uris["txt"])["kind"] == "book"
    note = wire.ok("add_marginalia", target_uris=[uris["txt"]], body="keep me")
    assert "BOOK_MEMEX_MCP_HARD_DELETE" in wire.err("delete_marginalia", uuid=note["id"], hard=True)
    rs = wire.ok("start_reading_session", book_uri=uris["txt"])
    assert "BOOK_MEMEX_MCP_HARD_DELETE" in wire.err("delete_reading_session", uuid=rs["id"], hard=True)
    assert wire.ok("get_record", uri=note["uri"])["archived_at"] is None
    assert wire.ok("get_record", uri=rs["uri"])["archived_at"] is None


def test_hard_delete_with_env_writes_tombstones(library, monkeypatch):
    lib, uris = library
    monkeypatch.setenv("BOOK_MEMEX_MCP_HARD_DELETE", "1")
    w = Wire(create_mcp_server(lib))
    note = w.ok("add_marginalia", target_uris=[uris["txt"]], body="to go")
    rs = w.ok("start_reading_session", book_uri=uris["txt"])
    assert w.ok("archive_record", uri=note["uri"], hard=True) == {"uri": note["uri"], "deleted": True}
    assert w.ok("archive_record", uri=uris["txt"], hard=True) == {"uri": uris["txt"], "deleted": True}
    assert w.ok("get_record", uri=uris["txt"]) == {"status": "not_found", "uri": uris["txt"]}
    assert w.ok("get_record", uri=rs["uri"])["status"] == "not_found"
    rows = w.ok("execute_sql", sql="SELECT uri, kind, deleted_at FROM tombstones ORDER BY kind")["rows"]
    assert {(r["uri"], r["kind"]) for r in rows} == {
        (uris["txt"], "book"), (note["uri"], "marginalia"), (rs["uri"], "reading")}
    for r in rows:
        assert len(r["deleted_at"]) == 27 and r["deleted_at"].endswith("Z")
    assert w.ok("search_content", query="panic", include_archived=True)["hits"] == []


# ---------------------------------------------------------------------------
# C22 / C23 search and lists
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("query", [
    "don't", '"(*', "AND", "OR NOT", "foo:bar", "-x", "NEAR(", "a*b", "'", "^",
])
def test_search_tools_take_punctuation_literally(wire, query):
    assert isinstance(wire.ok("search_content", query=query)["hits"], list)
    assert isinstance(wire.ok("search_books", query=query)["books"], list)


def test_search_content_hits_and_paging(wire, uris):
    hits = wire.ok("search_content", query="don't panic")["hits"]
    assert [h["book_uri"] for h in hits] == [uris["txt"]]
    assert hits[0]["uri"].startswith(uris["txt"] + "#offset=")
    assert "<mark>" in hits[0]["snippet"]
    for empty in ("", "   ", "!!!"):
        assert wire.ok("search_content", query=empty) == {"hits": [], "has_more": False}
    both = wire.ok("search_content", query="Bayesian")
    assert len(both["hits"]) == 2 and both["has_more"] is False
    first = wire.ok("search_content", query="Bayesian", limit=1)
    assert len(first["hits"]) == 1 and first["has_more"] and first["next_offset"] == 1
    second = wire.ok("search_content", query="Bayesian", limit=1, offset=1)
    assert second["hits"][0]["uri"] != first["hits"][0]["uri"]
    assert second["has_more"] is False
    # Limits clamp instead of failing.
    assert wire.ok("search_content", query="Bayesian", limit=0)["hits"]
    assert wire.ok("search_content", query="Bayesian", limit=10**6)["hits"]


def test_search_content_scope_prefix_and_raw(wire, uris):
    scoped = wire.ok("search_content", query="Bayesian", book_uri=uris["pdf"])["hits"]
    assert [h["uri"] for h in scoped] == [uris["pdf"] + "#page=2"]
    assert wire.ok("search_content", query="x", book_uri="book-memex://book/nope") == {
        "status": "not_found", "uri": "book-memex://book/nope"}
    wire.err("search_content", query="x", book_uri="book-memex://marginalia/abc")
    assert wire.ok("search_content", query="Bayes")["hits"] == []
    assert len(wire.ok("search_content", query="Bayes", prefix=True)["hits"]) == 2
    assert wire.ok("search_content", query="NEAR(quick brown, 2)", raw_fts=True)["hits"]
    assert "invalid FTS5" in wire.err("search_content", query='"unbalanced', raw_fts=True)


def test_search_books_filters_and_paging(wire, uris):
    every = wire.ok("search_books")
    assert [b["title"] for b in every["books"]] == ["Paged Treatise", "Phase Sample", "Plain Text Notes"]
    assert wire.ok("search_books", query="phase")["books"][0]["uri"] == uris["epub"]
    assert [b["uri"] for b in wire.ok("search_books", author="ada")["books"]] == [uris["txt"]]
    assert [b["uri"] for b in wire.ok("search_books", format="pdf")["books"]] == [uris["pdf"]]
    assert [b["uri"] for b in wire.ok("search_books", language="fr")["books"]] == [uris["txt"]]
    assert [b["uri"] for b in wire.ok("search_books", subject="statistics")["books"]] == [uris["epub"]]
    page = wire.ok("search_books", limit=2)
    assert len(page["books"]) == 2 and page["has_more"] and page["next_offset"] == 2
    assert len(wire.ok("search_books", limit=2, offset=2)["books"]) == 1
    assert "reading_status" in wire.err("search_books", reading_status="finished")
    assert wire.ok("search_books", query="Phase", raw_fts=True)["books"]


def test_get_segments_bounds(wire, uris):
    out = wire.ok("get_segments", book_uri=uris["epub"])
    assert [s["segment_index"] for s in out["segments"]] == [0, 1, 2]
    assert out["has_more"] is False
    first = wire.ok("get_segments", book_uri=uris["epub"], limit=2)
    assert len(first["segments"]) == 2 and first["has_more"] and first["next_offset"] == 2
    # max_chars cuts a long segment and says where to continue.
    cut = wire.ok("get_segments", book_uri=uris["pdf"], offset=2, max_chars=1000)
    seg = cut["segments"][0]
    assert seg["truncated"] and len(seg["text"]) == 1000 and seg["text_length"] == 5500
    assert cut["next_offset"] == 2 and cut["next_text_offset"] == 1000
    rest = wire.ok("get_segments", book_uri=uris["pdf"], offset=2, text_offset=1000, max_chars=200000)
    assert rest["segments"][0]["text"] == LONG_PAGE[1000:]
    assert rest["has_more"] is False
    # A long segment after a short one waits for the next call.
    pages = wire.ok("get_segments", book_uri=uris["pdf"], max_chars=1000)
    assert [s["segment_index"] for s in pages["segments"]] == [0, 1]
    assert pages["next_offset"] == 2 and "next_text_offset" not in pages
    assert wire.ok("get_segments", book_uri="book-memex://book/nope")["status"] == "not_found"


def test_recent_activity_and_library_stats(wire, uris):
    wire.ok("add_marginalia", target_uris=[uris["epub"]], body="noted")
    wire.ok("start_reading_session", book_uri=uris["epub"])
    events = wire.ok("recent_activity")["events"]
    kinds = {(e["kind"], e["event"]) for e in events}
    assert {("book", "added"), ("marginalia", "created"), ("reading", "started")} <= kinds
    assert all(e["at"].endswith("Z") for e in events)
    only = wire.ok("recent_activity", kinds=["marginalia"])["events"]
    assert {e["kind"] for e in only} == {"marginalia"}
    assert wire.ok("recent_activity", since="2999-01-01T00:00:00Z")["events"] == []
    wire.err("recent_activity", since="last tuesday")
    paged = wire.ok("recent_activity", limit=1)
    assert len(paged["events"]) == 1 and paged["has_more"] and paged["next_offset"] == 1

    wire.ok("archive_record", uri=uris["pdf"])
    stats = wire.ok("library_stats")
    assert stats["books"]["live"] == 2 and stats["books"]["archived"] == 1
    assert stats["marginalia"]["live"] == 1
    assert stats["reading_sessions"]["open"] == 1
    assert stats["content_index"]["segments"] >= 4


# ---------------------------------------------------------------------------
# C18 marginalia and reading
# ---------------------------------------------------------------------------


def test_marginalia_contract_names_and_aliases(wire, uris):
    note = wire.ok("add_marginalia", target_uris=[uris["epub"]], body="first", page_number=4)
    assert note["uri"] == f"book-memex://marginalia/{note['id']}"
    assert note["body"] == "first" and note["target_uris"] == [uris["epub"]]
    legacy = wire.ok("add_marginalia", book_uris=[uris["txt"]], content="second")
    assert legacy["body"] == "second" and legacy["target_uris"] == [uris["txt"]]
    assert "deprecated alias" in wire.err("add_marginalia", body="a", content="b")
    missing = "book-memex://book/nope"
    assert wire.ok("add_marginalia", target_uris=[missing], body="x") == {
        "status": "not_found", "uri": missing}

    listed = wire.ok("list_marginalia", target_uri=uris["epub"])
    assert [m["id"] for m in listed["marginalia"]] == [note["id"]]
    every = wire.ok("list_marginalia", limit=1)
    assert len(every["marginalia"]) == 1 and every["has_more"] and every["next_offset"] == 1
    assert [m["id"] for m in wire.ok("list_marginalia", scope="highlight")["marginalia"]] == [note["id"]]
    assert wire.ok("list_marginalia", since="2999-01-01")["marginalia"] == []
    assert len(wire.ok("list_marginalia", since="2000-01-01")["marginalia"]) == 2

    edited = wire.ok("update_marginalia", id_or_uri=note["uri"], body="revised",
                     target_uris=[uris["epub"], uris["txt"]])
    assert edited["body"] == "revised"
    assert sorted(edited["target_uris"]) == sorted([uris["epub"], uris["txt"]])
    assert edited["updated_at"] >= note["updated_at"]
    assert wire.ok("update_marginalia", uuid=note["id"], content="again")["body"] == "again"
    gone = "book-memex://marginalia/nope"
    assert wire.ok("update_marginalia", id_or_uri=gone, body="x") == {"status": "not_found", "uri": gone}
    assert wire.ok("update_marginalia", id_or_uri="nope", body="x") == {"status": "not_found", "uri": gone}

    # Deprecated single-purpose tools keep their old shapes.
    assert wire.ok("get_marginalia", uuid=note["id"])["uuid"] == note["id"]
    assert wire.ok("delete_marginalia", uuid=note["id"]) == {"status": "ok", "uuid": note["id"], "hard": False}
    assert wire.ok("restore_marginalia", uuid=note["uri"])["archived_at"] is None


def test_reading_tools_take_book_uris(wire, uris):
    rs = wire.ok("start_reading_session", book_uri=uris["txt"])
    assert rs["kind"] == "reading" and rs["book_uri"] == uris["txt"]
    legacy = wire.ok("start_reading_session", book_id=wire.ok("get_record", uri=uris["txt"])["id"])
    listed = wire.ok("list_reading_sessions", book_uri=uris["txt"])
    assert {s["id"] for s in listed["reading_sessions"]} == {rs["id"], legacy["id"]}
    assert listed["has_more"] is False
    assert wire.ok("list_reading_sessions", limit=1)["has_more"] is True
    ended = wire.ok("end_reading_session", uuid=rs["uri"])
    assert ended["end_time"].endswith("Z")
    progress = wire.ok("set_reading_progress", book_uri=uris["txt"], anchor={"offset": 5}, percentage=40)
    assert progress["percentage"] == 40.0
    assert wire.ok("get_reading_progress", book_uri=uris["txt"])["anchor"] == {"offset": 5}
    assert "0 to 100" in wire.err("set_reading_progress", book_uri=uris["txt"], anchor={}, percentage=150)
    assert wire.ok("get_reading_progress", book_uri="book-memex://book/nope")["status"] == "not_found"
    # The deprecated integer form keeps its old answer for an unknown book
    # (review F6): nulls, not an error.
    assert wire.ok("get_reading_progress", book_id=987654) == {
        "book_id": 987654, "book_uri": None, "anchor": None, "percentage": None}
    assert wire.ok("delete_reading_session", uuid=rs["id"])["hard"] is False
    assert wire.ok("restore_reading_session", uuid=rs["id"])["archived_at"] is None


def test_update_books_accepts_uris_and_validates(wire, uris):
    out = wire.ok("update_books", updates={uris["txt"]: {"reading_status": "read", "rating": 4}})
    assert out == {"updated": [uris["txt"]], "errors": {}}
    bad = wire.ok("update_books", updates={
        uris["epub"]: {"reading_status": "finished"},
        uris["pdf"]: {"rating": 9},
        "book-memex://book/nope": {"title": "x"},
    })
    assert bad["updated"] == []
    assert "reading_status" in bad["errors"][uris["epub"]]
    assert "rating" in bad["errors"][uris["pdf"]]
    assert "not found" in bad["errors"]["book-memex://book/nope"]
    assert [b["uri"] for b in wire.ok("search_books", reading_status="read")["books"]] == [uris["txt"]]


def test_deprecated_content_tools_keep_shapes(wire, uris):
    pdf_id = wire.ok("get_record", uri=uris["pdf"])["id"]
    hits = wire.ok("search_book_content", book_id=pdf_id, query="Bayesian")
    assert isinstance(hits, list) and hits[0]["fragment"] == "page=2"
    assert isinstance(wire.ok("search_library_content", query="Bayesian"), list)
    seg = wire.ok("get_segment", book_id=pdf_id, segment_type="page", segment_index=1)
    assert "Bayesian" in seg["text"]
    via_id = wire.ok("get_segments", book_id=pdf_id, limit=1)
    assert via_id["segments"][0]["segment_index"] == 0


# ---------------------------------------------------------------------------
# Privacy: archived rows stay out of default search and activity results
# ---------------------------------------------------------------------------


def test_archived_rows_do_not_leak_into_default_results(library, tmp_path):
    from arkiv.kit.testing import Sentinels

    lib, uris = library
    w = Wire(create_mcp_server(lib))
    s = Sentinels()
    hidden, shown = s.private("archived note"), s.control("live note")
    secret = w.ok("add_marginalia", target_uris=[uris["epub"]], body=f"{hidden} quantum")
    w.ok("add_marginalia", target_uris=[uris["epub"]], body=f"{shown} quantum")
    w.ok("archive_record", uri=secret["uri"])
    w.ok("archive_record", uri=uris["txt"])  # its text holds "quantum"
    out = tmp_path / "outputs"
    out.mkdir()
    results = {
        "list_marginalia": w.ok("list_marginalia"),
        "recent_activity": w.ok("recent_activity"),
        "search_content": w.ok("search_content", query="quantum"),
        "search_books": w.ok("search_books", query="notes"),
    }
    (out / "results.json").write_text(json.dumps(results), encoding="utf-8")
    s.assert_clean(out)
    assert results["search_content"]["hits"] == []
    assert results["search_books"]["books"] == []


def test_live_children_of_an_archived_book_stay_out_of_default_results(library, tmp_path):
    """Review F4: a live reading session and a live note on an archived book
    surfaced the book's title and URI through recent_activity,
    list_reading_sessions and list_marginalia, and counted as live."""
    from arkiv.kit.testing import Sentinels

    lib, uris = library
    w = Wire(create_mcp_server(lib))
    s = Sentinels()
    src = tmp_path / "secret.txt"
    src.write_text("plain words")
    title = s.private("archived book title")
    secret_book = lib.add_book(src, metadata={"title": title, "creators": ["A"]},
                               extract_text=False, extract_cover=False)
    secret_uri = secret_book.uri
    before = w.ok("library_stats")
    w.ok("start_reading_session", book_uri=secret_uri)
    note_body = s.private("note on an archived book")
    w.ok("add_marginalia", target_uris=[secret_uri], body=note_body)
    # A note on a live and an archived book stays, pointing at the live one.
    shared = w.ok("add_marginalia", target_uris=[secret_uri, uris["epub"]],
                  body=s.control("cross-book note"))
    w.ok("archive_record", uri=secret_uri)

    out = tmp_path / "outputs"
    out.mkdir()
    results = {
        "recent_activity": w.ok("recent_activity"),
        "list_reading_sessions": w.ok("list_reading_sessions"),
        "list_marginalia": w.ok("list_marginalia", scope="cross_book_note"),
        "book_notes": w.ok("list_marginalia", scope="book_note"),
    }
    (out / "results.json").write_text(json.dumps(results), encoding="utf-8")
    s.assert_clean(out)
    assert secret_uri not in json.dumps(results["recent_activity"])
    assert results["list_reading_sessions"]["reading_sessions"] == []
    shared_events = [e for e in results["recent_activity"]["events"]
                     if e["uri"] == shared["uri"]]
    assert shared_events and all(e["book_uri"] == uris["epub"] for e in shared_events)

    stats = w.ok("library_stats")
    assert stats["reading_sessions"]["live"] == before["reading_sessions"]["live"]
    assert stats["reading_sessions"]["open"] == before["reading_sessions"]["open"]
    assert stats["marginalia"]["live"] == before["marginalia"]["live"] + 1   # the shared note

    # include_archived shows them, the archived book's title included.
    shown = w.ok("recent_activity", include_archived=True)
    assert any(e["label"] == title for e in shown["events"] if e["kind"] == "reading")
    assert len(w.ok("list_reading_sessions", include_archived=True)["reading_sessions"]) == 1
    # Naming the archived book explicitly still lists its session.
    assert len(w.ok("list_reading_sessions", book_uri=secret_uri)["reading_sessions"]) == 1


# ---------------------------------------------------------------------------
# Opening an older library adds the tombstones table (cheap, additive)
# ---------------------------------------------------------------------------


def test_old_schema_gains_tombstones_on_open(tmp_path):
    import sqlite3

    path = tmp_path / "old"
    Library.open(path).close()
    db = path / "library.db"
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE tombstones")
        conn.execute("INSERT INTO books (unique_id, title, created_at, updated_at) "
                     "VALUES ('old-1', 'Old Book', '2020-01-01 00:00:00', '2020-01-01 00:00:00')")
    lib = Library.open(path)
    try:
        w = Wire(create_mcp_server(lib, allow_hard_delete=True))
        assert "tombstones" in w.ok("get_schema")["tables"]
        rec = w.ok("get_record", uri="book-memex://book/old-1")
        assert rec["title"] == "Old Book" and rec["created_at"] == "2020-01-01T00:00:00.000000Z"
        assert w.ok("archive_record", uri="book-memex://book/old-1", hard=True)["deleted"] is True
        assert w.ok("execute_sql", sql="SELECT kind FROM tombstones")["rows"] == [{"kind": "book"}]
    finally:
        lib.close()
