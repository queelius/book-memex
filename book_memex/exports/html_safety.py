"""Escaping helpers shared by every HTML surface (exporters and the web server).

``json.dumps`` does not escape ``<``, ``>`` or ``&``, so a user-controlled
string containing ``</script>`` breaks out of an inline ``<script>`` block.
Book titles, descriptions and languages come from EPUB/PDF metadata, OPDS
feeds and URL imports, so every JSON blob embedded in a page goes through
:func:`json_for_script`, and every value interpolated into markup goes through
:func:`escape_html`.
"""

from __future__ import annotations

import html
import json
from typing import Any

__all__ = ["json_for_script", "escape_html"]


def json_for_script(obj: Any, **dumps_kwargs: Any) -> str:
    """JSON-encode ``obj`` for inline embedding inside an HTML ``<script>``.

    ``<``, ``>`` and ``&`` become ``\\u003c``-style escapes, which JSON and
    JavaScript decode back to the same characters but which the HTML parser
    never sees as markup. U+2028 and U+2029 terminate JavaScript string
    literals in older engines, so they are escaped too.
    """
    return (
        json.dumps(obj, **dumps_kwargs)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def escape_html(value: Any) -> str:
    """Escape ``value`` for an HTML text node or a quoted attribute value.

    ``None`` renders as the empty string.
    """
    if value is None:
        return ""
    return html.escape(str(value), quote=True)
