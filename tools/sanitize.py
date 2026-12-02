"""HTML sanitizing and URL rewriting for untrusted README/doc/release-note HTML."""
from __future__ import annotations

import re
from typing import Callable

import nh3

TAGS = set(nh3.ALLOWED_TAGS) | {
    "picture", "source", "details", "summary", "kbd", "sup", "sub", "del", "ins",
    "input", "figure", "figcaption", "mark", "samp", "var", "dl", "dt", "dd",
}
ATTRS = {
    "*": {"id", "class", "align", "dir", "title", "lang"},
    "a": {"href", "name"},
    "img": {"src", "alt", "width", "height", "loading"},
    "source": {"srcset", "media", "type"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan", "scope"},
    "ol": {"start", "type"},
    "input": {"type", "checked", "disabled"},
    "details": {"open"},
    "code": {"class"},
}

_URL_ATTR = re.compile(r'\b(href|src|srcset)="([^"]*)"')


def rewrite_urls(html: str, href: Callable[[str], str | None],
                 src: Callable[[str], str | None]) -> str:
    """Map every href/src/srcset through a resolver; None drops the attribute."""
    def sub(m: re.Match) -> str:
        attr, val = m.group(1), m.group(2)
        if attr == "srcset":
            parts = []
            for item in val.split(","):
                bits = item.strip().split(None, 1)
                if not bits:
                    continue
                new = src(bits[0])
                if new:
                    parts.append(" ".join([new] + bits[1:]))
            return f'srcset="{", ".join(parts)}"' if parts else ""
        new = (href if attr == "href" else src)(val)
        return f'{attr}="{new}"' if new else ""
    return _URL_ATTR.sub(sub, html)


def clean_html(html: str) -> str:
    if not html:
        return ""
    return nh3.clean(
        html, tags=TAGS, attributes=ATTRS,
        url_schemes={"http", "https", "mailto"},
        link_rel="noopener noreferrer nofollow",
        strip_comments=True,
    )
