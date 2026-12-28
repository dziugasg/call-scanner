"""Readable call texts: turns a source's own HTML, or plain text, into clean and safe HTML for the call page.

Only a few tags without attributes come out (plus http/mailto links), so nothing a website sends can run here.
"""

import re
from html.parser import HTMLParser

from markupsafe import Markup, escape

INLINE = {"strong": "strong", "b": "strong", "em": "em", "i": "em", "sup": "sup", "sub": "sub", "a": "a", "br": "br"}
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
BLOCK = {"p", "div", "ul", "ol", "li", "table", "tr", "td", "th", "blockquote", "section"} | HEADINGS
SKIP = {"script", "style", "template", "iframe", "object", "svg", "noscript", "title"}
VOID = {"br", "img", "hr", "input", "col", "meta", "link", "wbr"}
BULLET = re.compile(r"^\s*(?:[•·▪●◦‣]|[-–—](?=\s))\s*")
FOOTNOTE = re.compile(r"\[\[(.+?)\]\]", re.S)
NOTE = re.compile(r"(?:<[^>]+>)*\[\d{1,2}\]")  # a footnote written out at the end: "[1] AI Act: https://…"
LINK = re.compile(r"(https?://[^\s<>\"]+[^\s<>\".,;:!?)\]])|([\w.+-]+@[\w-]+\.[\w.-]*\w)")
DOCS_INTRO = re.compile(r"^From the official call documents(?:\s*\((.*)\))?:?$")
LABEL = re.compile(r"^([A-ZĄČĘĖĮŠŲŪŽ][^.:;•]{1,45}):\s+(?=\S)")
SECTIONS = re.compile(r"^(Expected (Outcomes?|Impacts?|Results?)|Objectives?|Scope|Specific Challenge|Background|Activities|"
                      r"Technology Readiness Level\b.*|(General |Specific )?conditions)\s*:?$", re.I)
# A sentence ends here, unless the word before the full stop is short ("proc.", "m.", "e.g.") or a number.
SENTENCE = re.compile(r"(?<=[^\W\d_]{5}[.;])\s+(?=[A-ZĄČĘĖĮŠŲŪŽ0-9])|(?<=[)%€][.;])\s+(?=[A-ZĄČĘĖĮŠŲŪŽ])"
                      r"|(?<=\d Eur\.)\s+(?=[A-ZĄČĘĖĮŠŲŪŽ])|(?<=\d proc\.)\s+(?=[A-ZĄČĘĖĮŠŲŪŽ])")


class Node:
    __slots__ = ("tag", "attrs", "kids")

    def __init__(self, tag: str, attrs: dict | None = None):
        self.tag, self.attrs, self.kids = tag, attrs or {}, []

    def text(self) -> str:
        return "".join(k if isinstance(k, str) else " " if k.tag == "br" else k.text() for k in self.kids)


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("root")
        self.stack, self.skip = [self.root], 0

    def handle_starttag(self, tag, attrs):
        if tag in SKIP:
            self.skip += 1
        if self.skip or (tag in VOID and tag != "br"):
            return
        if tag not in INLINE and tag not in BLOCK:
            return  # span, u, tbody ...: keep what is inside
        if tag in BLOCK:  # tags that are often left open
            closes = {"li": ("li", ("ul", "ol")), "td": ("td", ("tr",)), "th": ("th", ("tr",)), "tr": ("tr", ("table",))}
            name, until = closes.get(tag, ("p", ("li", "td", "th", "div")))
            for i in range(len(self.stack) - 1, 0, -1):
                if self.stack[i].tag in until:
                    break
                if self.stack[i].tag == name:
                    del self.stack[i:]
                    break
        node = Node(INLINE.get(tag, tag), dict(attrs))
        self.stack[-1].kids.append(node)
        if tag != "br":
            self.stack.append(node)

    def handle_endtag(self, tag):
        if tag in SKIP:
            self.skip = max(0, self.skip - 1)
            return
        tag = INLINE.get(tag, tag)
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if not self.skip:
            self.stack[-1].kids.append(re.sub(r"\s+", " ", data))


class _Writer:
    def __init__(self):
        self.notes: list[str] = []

    # ---- text inside a paragraph

    def words(self, text: str) -> str:
        out, pos = [], 0
        for m in FOOTNOTE.finditer(text):
            self.notes.append(m[1].strip())
            out += [linkify(text[pos:m.start()].rstrip()), f"<sup>[{len(self.notes)}]</sup>"]
            pos = m.end()
        return "".join([*out, linkify(text[pos:])])

    def inline(self, nodes: list) -> str:
        out = []
        for n in nodes:
            if isinstance(n, str):
                out.append(self.words(n))
            elif n.tag == "br":
                out.append("<br>")
            elif n.tag == "a":
                href, label = (n.attrs.get("href") or "").strip(), "".join(
                    str(escape(k)) if isinstance(k, str) else self.inline([k]) for k in n.kids)
                if re.match(r"(https?://|mailto:)", href, re.I) and label.strip():
                    out.append(f'<a href="{escape(href)}" target="_blank" rel="noopener noreferrer">{label}</a>')
                else:
                    out.append(label)
            elif n.tag in INLINE.values():
                body = self.inline(n.kids)
                out.append(f"<{n.tag}>{body}</{n.tag}>" if body.strip() else body)
            else:
                out.append(self.inline(n.kids))
        return "".join(out)

    # ---- paragraphs, lists, tables

    def lines(self, run: list) -> list[tuple[str, str]]:
        """A run of text -> [("p" or "li", html)], split at line breaks; a typed "•" or "- " makes a list item."""
        lines, cur = [], []
        for n in run:
            if not isinstance(n, str) and n.tag == "br":
                lines.append(cur)
                cur = []
            else:
                cur.append(n)
        lines.append(cur)
        out: list[tuple[str, str]] = []
        gap = True
        for line in lines:
            text = Node("root")
            text.kids = line
            plain = text.text()
            if not plain.strip():
                gap = True
                continue
            kind = "li" if BULLET.match(plain) else "p"
            if kind == "li":
                _strip_bullet(line)
            html = self.inline(line).strip()
            if kind == "p" and not gap and out and out[-1][0] == "p":
                out[-1] = ("p", out[-1][1] + "<br>" + html)
            else:
                out.append((kind, html))
            gap = False
        return out

    def blocks(self, nodes: list, *, tight: bool = False) -> str:
        """`tight`: inside a list item or table cell, where a single paragraph needs no <p>."""
        parts: list[tuple[str, str]] = []
        run: list = []

        def flush():
            parts.extend(self.lines(run))
            run.clear()

        def walk(kids):
            for n in kids:
                if isinstance(n, str) or n.tag in INLINE.values() and not _has_block(n):
                    run.append(n)
                    continue
                flush()
                text = " ".join(n.text().split())
                if n.tag in ("ul", "ol"):
                    if text:
                        parts.append(("html", self.list(n)))
                elif n.tag == "table":
                    if text:
                        parts.append(("html", self.table(n)))
                elif not text or "DELETE ME" in text and not _has_block(n):
                    pass  # empty, or a template instruction the EU editors forgot to remove
                elif SECTIONS.match(text):
                    parts.append(("html", _section(text)))
                elif n.tag in HEADINGS or n.tag == "p" and not tight and _all_bold(n) and len(text) < 140 and text[-1] not in ".;,":
                    parts.append(("html", f"<h4>{escape(text)}</h4>"))
                else:
                    walk(n.kids)
                    flush()
            flush()

        walk(nodes)
        if tight and parts and parts[0][0] == "p" and sum(kind == "p" for kind, _ in parts) == 1:
            parts[0] = ("html", parts[0][1])
        return _join(parts)

    def list(self, node: Node) -> str:
        items: list[str] = []
        for n in node.kids:
            if isinstance(n, str):
                if n.strip():
                    items.append(self.words(n.strip()))
            elif n.tag in ("ul", "ol"):  # a nested list placed next to its item instead of inside it
                if n.text().strip():
                    nested = self.list(n)
                    items[-1:] = [items[-1] + nested] if items else [nested]
            else:
                body = self.blocks(n.kids if n.tag == "li" else [n], tight=True)
                if body:
                    items.append(body)
        return f"<{node.tag}>" + "".join(f"<li>{x}</li>" for x in items) + f"</{node.tag}>"

    def table(self, node: Node) -> str:
        rows = []
        for tr in _find(node, "tr"):
            cells = [(c.tag, self.blocks(c.kids, tight=True)) for c in tr.kids if not isinstance(c, str) and c.tag in ("td", "th")]
            if any(body for _, body in cells):
                rows.append("<tr>" + "".join(f"<{t}>{body}</{t}>" for t, body in cells) + "</tr>")
        return f'<div class="table-wrap"><table>{"".join(rows)}</table></div>'

    def footnotes(self) -> str:
        if not self.notes:
            return ""
        return '<ol class="notes">' + "".join(f"<li>{linkify(n)}</li>" for n in self.notes) + "</ol>"


def _find(node: Node, tag: str):
    for k in node.kids:
        if isinstance(k, str):
            continue
        if k.tag == tag:
            yield k
        elif k.tag != "table":
            yield from _find(k, tag)


def _has_block(node: Node) -> bool:
    return any(not isinstance(k, str) and (k.tag in BLOCK or _has_block(k)) for k in node.kids)


def _all_bold(node: Node) -> bool:
    kids = [k for k in node.kids if not (isinstance(k, str) and not k.strip())]
    return bool(kids) and all(not isinstance(k, str) and k.tag == "strong" for k in kids)


def _strip_bullet(nodes: list) -> bool:
    for i, n in enumerate(nodes):
        if isinstance(n, str):
            if n.strip():
                nodes[i] = BULLET.sub("", n)
                return True
        elif _strip_bullet(n.kids):
            return True
    return False


def _join(parts: list[tuple[str, str]]) -> str:
    out, items = [], []
    for kind, html in [*parts, ("end", "")]:
        if kind == "li":
            items.append(f"<li>{html}</li>")
            continue
        if items:
            out.append(f"<ul>{''.join(items)}</ul>")
            items = []
        if kind == "p":
            note = ' class="note"' if NOTE.match(html) else ""
            out.append(f"<p{note}>{html}</p>")
        elif kind == "html":
            out.append(html)
    return "".join(out)


def _section(title: str) -> str:
    return f"<h3>{escape(title.split(' - Technology readiness')[0].rstrip(': '))}</h3>"


def linkify(text: str) -> str:
    out, pos = [], 0
    for m in LINK.finditer(text):
        href = m[0] if m[1] else f"mailto:{m[0]}"
        out += [str(escape(text[pos:m.start()])),
                f'<a href="{escape(href)}" target="_blank" rel="noopener noreferrer">{escape(m[0])}</a>']
        pos = m.end()
    return "".join([*out, str(escape(text[pos:]))])


def from_html(raw: str) -> str:
    tree = _Tree()
    tree.feed(raw)
    tree.close()
    w = _Writer()
    return w.blocks(tree.root.kids) + w.footnotes()


# ------------------------------------------------------------- plain text

def _numbered(text: str) -> str:
    """"Criteria: 1. quality; 2. impact; 3. team." -> the same with a numbered list."""
    m = re.match(r"(.*?:)\s*\(?1[.)]\s+(.+)$", text)
    if m:
        items = re.split(r";\s*(?:ir |and )?\(?(\d{1,2})[.)]\s+", m[2])
        if len(items) > 1 and items[1::2] == [str(n) for n in range(2, len(items) // 2 + 2)]:
            return linkify(m[1]) + "<ol>" + "".join(f"<li>{linkify(x.strip())}</li>" for x in items[::2]) + "</ol>"
    return linkify(text)


def _points(text: str) -> str:
    """A long run of separate facts reads better as a list, one sentence per point."""
    sentences = [s.strip() for s in SENTENCE.split(text) if s.strip()]
    if len(text) < 260 or len(sentences) < 3:
        body = _numbered(text)
        return f"<p>{body}</p>" if "<ol>" not in body else f"<p>{body.replace('<ol>', '</p><ol>', 1)}"
    return "<ul>" + "".join(f"<li>{_numbered(s)}</li>" for s in sentences) + "</ul>"


def from_text(text: str, *, points: bool = False) -> str:
    """`points`: split long paragraphs into one point per sentence (conditions, not stories)."""
    lines = [x.strip() for x in re.sub(r'^\s*">\s*', "", text).splitlines() if x.strip()]
    labelled = [bool(BULLET.match(x) and LABEL.match(BULLET.sub("", x))) for x in lines]
    parts: list[tuple[str, str]] = []
    for line, has_label in zip(lines, labelled):
        body = BULLET.sub("", line)
        if m := DOCS_INTRO.match(line):
            parts.append(("html", "<h3>From the official call documents</h3>"))
            if m[1]:
                parts.append(("html", f'<p class="muted small">{escape(m[1])}</p>'))
        elif SECTIONS.match(line):
            parts.append(("html", _section(line)))
        elif points and has_label and sum(labelled) > 1:
            m = LABEL.match(body)
            parts.append(("html", f"<h4>{escape(m[1])}</h4>{_points(body[m.end():])}"))
        elif BULLET.match(line):
            head, sep, sub = body.partition(": • ")  # a nested list that was flattened into its parent's line
            parts.append(("li", f"{linkify(head)}:<ul><li>{linkify(sub)}</li></ul>" if sep else linkify(body)))
        else:
            parts.append(("html", _points(line)) if points else ("p", linkify(line)))
    return _join(parts)


def render(text: str | None, raw: str | None = None, *, points: bool = False) -> Markup:
    """HTML for a call text: from the source's own HTML when we have it, else from the plain text."""
    html = from_html(raw) if raw else ""
    return Markup(html or from_text(text or "", points=points))
