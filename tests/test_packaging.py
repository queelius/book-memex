"""pyproject.toml is the single packaging source (audit book-B packaging).

Each core dependency is something the CLI or library imports at run time;
the extras carry the server, MCP and similarity stacks. Parsed with tomllib
(or tomli on 3.10), never by text matching.
"""

import ast
import re
import sys
from pathlib import Path

import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    tomllib = pytest.importorskip("tomli")

REPO = Path(__file__).resolve().parents[1]


def _project():
    return tomllib.loads((REPO / "pyproject.toml").read_text())["project"]


def _names(reqs):
    return {re.split(r"[<>=!~;\[ ]", r, maxsplit=1)[0].lower() for r in reqs}


def test_single_packaging_file():
    for legacy in ("setup.py", "requirements-core.txt", "environment.yml"):
        assert not (REPO / legacy).exists(), legacy


def test_core_and_extra_dependencies():
    project = _project()
    core = _names(project["dependencies"])
    assert "httpx" in core  # import url / opds / isbn are core CLI commands
    assert any(r.replace(" ", "").startswith("arkiv>=0.4.2") for r in project["dependencies"])
    server = _names(project["optional-dependencies"]["server"])
    assert {"fastapi", "uvicorn", "jinja2", "python-multipart"} <= server
    assert project["license"] == "MIT"


def _imported_top_level_modules():
    mods = set()
    for path in (REPO / "book_memex").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods.add(node.module.split(".")[0])
    return mods


# distribution name -> import name, for core deps imported under another name
_IMPORT_NAME = {"pyyaml": "yaml", "pymupdf": "fitz", "pillow": "PIL",
                "beautifulsoup4": "bs4"}
# needed without a direct import: BeautifulSoup(..., "xml") uses lxml
_INDIRECT = {"lxml"}


def test_every_core_dependency_is_used():
    imported = _imported_top_level_modules()
    unused = [d for d in _names(_project()["dependencies"]) - _INDIRECT
              if _IMPORT_NAME.get(d, d) not in imported]
    assert unused == []
