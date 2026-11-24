#!/usr/bin/env python3

import os
import re
import sys
import unicodedata
from html import escape as html_escape
from pathlib import Path
from urllib.parse import quote

import click
import markdown
from atlassian import Confluence
from bs4 import BeautifulSoup, NavigableString
from markdownify import ATX, BACKSLASH, MarkdownConverter


def _credentials():
    """(server, email, token) from CONFLUENCE_*, else the JIRA_* of the same site.

    The Jira fallback points at ${JIRA_SERVER%/}/wiki. None when neither set
    is complete.
    """
    server = os.getenv("CONFLUENCE_SERVER")
    email = os.getenv("CONFLUENCE_EMAIL")
    token = os.getenv("CONFLUENCE_API_TOKEN")
    if all([server, email, token]):
        return server, email, token
    server = os.getenv("JIRA_SERVER")
    email = os.getenv("JIRA_EMAIL")
    token = os.getenv("JIRA_API_TOKEN")
    if all([server, email, token]):
        return server.rstrip("/") + "/wiki", email, token
    return None


def get_confluence_client():
    """Get authenticated Confluence client"""
    creds = _credentials()
    if not creds:
        click.echo(
            "Error: Set CONFLUENCE_SERVER, CONFLUENCE_EMAIL, and CONFLUENCE_API_TOKEN"
            " (or JIRA_SERVER, JIRA_EMAIL, and JIRA_API_TOKEN) in environment",
            err=True,
        )
        sys.exit(1)
    server, email, token = creds
    return Confluence(url=server, username=email, password=token, cloud=True)


def convert_markdown_to_html(md_content):
    """Convert markdown to HTML for Confluence storage format"""
    md = markdown.Markdown(extensions=["fenced_code", "tables", "nl2br"])
    html = md.convert(md_content)

    # Convert <pre><code class="language-X"> to Confluence code macro
    def replace_code_block(match):
        lang = match.group(1) or ""
        code = match.group(2)
        # Unescape HTML entities in code
        code = (
            code.replace("&lt;", "<")
            .replace("&gt;", ">")
            .replace("&amp;", "&")
            .replace("&quot;", '"')
        )
        return f"""<ac:structured-macro ac:name="code" ac:schema-version="1">
<ac:parameter ac:name="language">{lang}</ac:parameter>
<ac:plain-text-body><![CDATA[{code}]]></ac:plain-text-body>
</ac:structured-macro>"""

    # Match <pre><code class="language-X">...</code></pre>
    html = re.sub(
        r'<pre><code class="language-(\w+)">(.*?)</code></pre>',
        replace_code_block,
        html,
        flags=re.DOTALL,
    )

    # Handle <pre><code> without language
    def replace_code_block_no_lang(match):
        code = match.group(1)
        code = (
            code.replace("&lt;", "<")
            .replace("&gt;", ">")
            .replace("&amp;", "&")
            .replace("&quot;", '"')
        )
        return f"""<ac:structured-macro ac:name="code" ac:schema-version="1">
<ac:plain-text-body><![CDATA[{code}]]></ac:plain-text-body>
</ac:structured-macro>"""

    html = re.sub(
        r"<pre><code>(.*?)</code></pre>",
        replace_code_block_no_lang,
        html,
        flags=re.DOTALL,
    )

    # Convert [TOC] placeholder to Confluence TOC macro
    # Markdown wraps [TOC] in <p> tags, so match <p>[TOC]</p>
    html = re.sub(
        r"<p>\[TOC\]</p>",
        '<ac:structured-macro ac:name="toc" ac:schema-version="1"><ac:parameter ac:name="minLevel">1</ac:parameter><ac:parameter ac:name="maxLevel">4</ac:parameter></ac:structured-macro>',
        html,
        flags=re.IGNORECASE,
    )

    return html


def generate_slug(text):
    """Generate GitHub-style anchor slug from heading text"""
    # Lowercase
    slug = text.lower()
    # Replace spaces with hyphens
    slug = re.sub(r"\s+", "-", slug)
    # Remove special characters except hyphens
    slug = re.sub(r"[^\w\-]", "", slug)
    # Remove consecutive hyphens
    slug = re.sub(r"-+", "-", slug)
    # Strip leading/trailing hyphens
    slug = slug.strip("-")
    return slug


PAGE_SIZE = 100
PAGE_EXPAND = "body.storage,version,history,space,ancestors"

# Extensions `--attachments text` keeps: plain text a notes vault can index.
TEXT_EXTENSIONS = frozenset(
    {".md", ".markdown", ".txt", ".csv", ".tsv", ".json", ".yaml", ".yml"}
)

# macOS and Linux allow 255 bytes per name; Cyrillic is 2 bytes per letter.
# Leave room for " (<id>)", ".md" and the extension.
NAME_MAX_BYTES = 150
MAX_EXT_BYTES = 16  # longer "extensions" stay part of the (capped) name
# Unsafe on some filesystem, or special in Obsidian links (# ^ [ ] |).
_UNSAFE_NAME = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|#^\[\]]')
ATTACHMENTS_DIR = "_attachments"

_CDATA = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.DOTALL)
_HEADING = re.compile(r"^h([1-6])$")
# A fenced code block, closed by the same number of backticks.
# Indented too: code inside list items.
_FENCED = re.compile(r"^[ \t]*(`{3,})[^`\n]*\n.*?^[ \t]*\1[ \t]*$", re.M | re.S)
_MERMAID = re.compile(
    r"\s*(?:graph|flowchart|sequenceDiagram|classDiagram|stateDiagram(?:-v2)?"
    r"|erDiagram|gantt|journey|pie|mindmap|timeline|gitGraph)\b"
)

# Confluence panel macros -> Obsidian callout types.
CALLOUTS = {"info": "info", "note": "note", "warning": "warning", "tip": "tip"}


class PageRefType(click.ParamType):
    """Click parameter type that accepts a page ID or a Confluence page URL."""

    name = "page"

    _URL_RES = (
        re.compile(r"/pages/(?:edit-v2/|edit/)?(\d+)(?:[/?#]|$)"),
        re.compile(r"[?&]pageId=(\d+)"),
    )

    def convert(self, value, param, ctx):
        if value is None or value.isdigit():
            return value
        for rx in self._URL_RES:
            m = rx.search(value)
            if m:
                return m.group(1)
        self.fail(f"not a page ID or page URL: {value}", param, ctx)


PAGE_REF = PageRefType()


def _paged(confluence, path, **params):
    """Yield every result of a paginated REST v1 listing."""
    start = 0
    while True:
        res = confluence.get(
            path, params={**params, "start": start, "limit": PAGE_SIZE}
        )
        results = (res or {}).get("results", [])
        yield from results
        if not results or not res.get("_links", {}).get("next"):
            return
        start += len(results)


def fetch_page(confluence, page_id, expand=PAGE_EXPAND):
    return confluence.get(f"rest/api/content/{page_id}", params={"expand": expand})


def iter_children(confluence, page_id):
    return _paged(confluence, f"rest/api/content/{page_id}/child/page")


def iter_attachments(confluence, page_id):
    return _paged(confluence, f"rest/api/content/{page_id}/child/attachment")


def download_attachment(confluence, att):
    return confluence.get(att["_links"]["download"], not_json_response=True)


def is_text_attachment(att):
    return Path(att["title"]).suffix.lower() in TEXT_EXTENSIONS


def web_url(confluence, content):
    """Browser URL of a page or attachment from its REST representation."""
    return confluence.url.rstrip("/") + content["_links"]["webui"]


def safe_name(title, fallback="untitled"):
    """File name from a title: unsafe characters dropped, Cyrillic kept."""
    name = unicodedata.normalize("NFC", title or "")
    name = _UNSAFE_NAME.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = fallback
    return _cap_bytes(name, NAME_MAX_BYTES) or fallback


def _cap_bytes(text, limit):
    return text.encode("utf-8")[:limit].decode("utf-8", "ignore").rstrip(" .")


def _unique_name(stem, exts, taken, suffix):
    """First free of stem, "stem (suffix)", "stem (suffix-2)", ...

    Free means stem+ext is not in taken for every ext in exts: a page claims
    both "<name>.md" and its "<name>" directory. Compared case-insensitively
    (macOS filesystems are); the claimed entries are added to taken.
    """
    n = 1
    base = stem
    while any((base + ext).casefold() in taken for ext in exts):
        n += 1
        base = f"{stem} ({suffix})" if n == 2 else f"{stem} ({suffix}-{n - 1})"
    taken.update((base + ext).casefold() for ext in exts)
    return base


def attachment_file_name(att, taken):
    """Safe, unique file name for an attachment, extension kept."""
    stem, ext = os.path.splitext(att["title"])
    ext = _UNSAFE_NAME.sub("", ext)
    if len(ext.encode("utf-8")) > MAX_EXT_BYTES:
        stem, ext = att["title"], ""
    return _unique_name(safe_name(stem), [ext], taken, att["id"]) + ext


def md_href(path):
    """Relative link target usable in markdown (spaces, parens, # escaped)."""
    return re.sub(r"[ ()<>%#?]", lambda m: f"%{ord(m.group()):02X}", path)


def _relative_href(target, current_md):
    return md_href(os.path.relpath(target, current_md.parent).replace(os.sep, "/"))


class LinkResolver:
    """Resolve links, images and macros of a page to Confluence URLs.

    Used by `page get`; DumpResolver overrides it with local paths.
    Lookups are lazy and cached, so pages without such content cost nothing.
    """

    def __init__(self, confluence, page):
        self.confluence = confluence
        self.page_data = page
        self.space = page.get("space", {}).get("key")
        self._titles = {}
        self._attachments = {}
        self._users = {}

    @property
    def site(self):
        """Atlassian site root (the Confluence URL without /wiki)."""
        return re.sub(r"/wiki/?$", "", self.confluence.url.rstrip("/"))

    def _lookup(self, title, space):
        key = (space or self.space, title)
        if key not in self._titles:
            res = self.confluence.get(
                "rest/api/content",
                params={"title": title, "spaceKey": key[0], "limit": 1},
            )
            results = (res or {}).get("results", [])
            self._titles[key] = results[0] if results else None
        return self._titles[key]

    def _page_attachments(self, page_id):
        if page_id not in self._attachments:
            self._attachments[page_id] = list(
                iter_attachments(self.confluence, page_id)
            )
        return self._attachments[page_id]

    def page(self, title, space=None):
        found = self._lookup(title, space)
        return web_url(self.confluence, found) if found else None

    def attachment(self, filename, page_title=None, space=None):
        page_id = self.page_data["id"]
        if page_title:
            owner = self._lookup(page_title, space)
            if not owner:
                return None
            page_id = owner["id"]
        for att in self._page_attachments(page_id):
            if att["title"] == filename:
                return web_url(self.confluence, att)
        return None

    def attachments(self):
        return [
            (att["title"], web_url(self.confluence, att))
            for att in self._page_attachments(self.page_data["id"])
        ]

    def children(self, all_descendants):
        def walk(page_id):
            return [
                (
                    ch["title"],
                    web_url(self.confluence, ch),
                    walk(ch["id"]) if all_descendants else [],
                )
                for ch in iter_children(self.confluence, page_id)
            ]

        return walk(self.page_data["id"])

    def user(self, account_id):
        if account_id not in self._users:
            try:
                res = self.confluence.get(
                    "rest/api/user", params={"accountId": account_id}
                )
                self._users[account_id] = (res or {}).get("displayName")
            except Exception:
                self._users[account_id] = None
        return self._users[account_id]


def _param(macro, name):
    for p in macro.find_all("ac:parameter", recursive=False):
        if p.get("ac:name") == name:
            return p.get_text()
    return None


def _move_children(src, dst):
    if src is not None:
        for child in list(src.contents):
            dst.append(child.extract())
    return dst


def _callout(soup, kind, title, body, fold=""):
    quote_tag = soup.new_tag("blockquote")
    head = soup.new_tag("p")
    head.string = f"[!{kind}]{fold}" + (f" {title}" if title else "")
    quote_tag.append(head)
    return _move_children(body, quote_tag)


def _link_list(soup, items):
    """Nested <ul> of (title, href, children) tuples."""
    ul = soup.new_tag("ul")
    for title, href, kids in items:
        li = soup.new_tag("li")
        if href:
            a = soup.new_tag("a", href=href)
            a.string = title
            li.append(a)
        else:
            li.append(title)
        if kids:
            li.append(_link_list(soup, kids))
        ul.append(li)
    return ul


def _code_block(soup, macro, plain):
    pre = soup.new_tag("pre")
    pre.string = plain.get_text() if plain is not None else ""
    lang = _param(macro, "language")
    if lang and lang.lower() not in ("none", "text", "plain"):
        pre["data-lang"] = lang
    elif _MERMAID.match(pre.string):
        # Confluence has no mermaid language; keep it renderable in markdown.
        pre["data-lang"] = "mermaid"
    title = _param(macro, "title")
    if not title:
        return pre
    wrap = soup.new_tag("div")
    p = soup.new_tag("p")
    strong = soup.new_tag("strong")
    strong.string = title
    p.append(strong)
    wrap.append(p)
    wrap.append(pre)
    return wrap


def _macro_replacement(soup, macro, resolver):
    """Standard HTML for a Confluence macro, or None to drop it."""
    name = macro.get("ac:name", "")
    body = macro.find("ac:rich-text-body", recursive=False)
    plain = macro.find("ac:plain-text-body", recursive=False)
    title = _param(macro, "title")

    if name in ("code", "noformat"):
        return _code_block(soup, macro, plain)
    if name in CALLOUTS:
        return _callout(soup, CALLOUTS[name], title, body)
    if name == "panel":
        return _callout(soup, "note", title, body)
    if name == "expand":
        return _callout(soup, "note", title or "Details", body, fold="-")
    if name == "children":
        items = resolver.children(_param(macro, "all") == "true") if resolver else []
        return _link_list(soup, items) if items else None
    if name == "attachments":
        items = resolver.attachments() if resolver else []
        return _link_list(soup, [(t, h, []) for t, h in items]) if items else None
    if name == "toc":
        marker = soup.new_tag("toc-marker")
        marker["min"] = _param(macro, "minLevel") or "1"
        marker["max"] = _param(macro, "maxLevel") or "4"
        return marker
    if name == "jira":
        key = _param(macro, "key")
        if not key:
            return None
        if not resolver:
            return key
        a = soup.new_tag("a", href=f"{resolver.site}/browse/{key}")
        a.string = key
        return a
    if name == "status":
        return f"[{title}]" if title else None
    if name == "anchor":
        return None
    if body is not None:
        return _move_children(body, soup.new_tag("div"))
    if plain is not None:
        return _code_block(soup, macro, plain)
    return None


def _url_href(url):
    """URL safe as a markdown link target: whitespace, parens, <>, quotes,
    backslashes and control characters percent-encoded; the rest (non-ASCII
    too) kept, so already encoded URLs stay as they are."""
    return re.sub(
        r'[\s()<>"\\\x00-\x1f\x7f]',
        lambda m: "".join(f"%{b:02X}" for b in m.group().encode("utf-8")),
        url,
    )


def _replace_link(soup, link, resolver):
    body = link.find(["ac:link-body", "ac:plain-text-link-body"], recursive=False)
    text = body.get_text() if body is not None else ""
    page = link.find("ri:page", recursive=False)
    att = link.find("ri:attachment", recursive=False)
    url = link.find("ri:url", recursive=False)
    user = link.find("ri:user", recursive=False)
    href = None
    if att is not None:
        filename = att.get("ri:filename", "")
        owner = att.find("ri:page")
        if resolver:
            href = resolver.attachment(
                filename,
                owner.get("ri:content-title") if owner else None,
                owner.get("ri:space-key") if owner else None,
            )
        text = text or filename
    elif page is not None:
        title = page.get("ri:content-title", "")
        if resolver and title:
            href = resolver.page(title, page.get("ri:space-key"))
        text = text or title
    elif url is not None:
        text = text or url.get("ri:value", "")
        href = _url_href(url.get("ri:value", ""))
    elif user is not None:
        name = resolver.user(user.get("ri:account-id")) if resolver else None
        text = text or f"@{name or 'user'}"
    anchor = link.get("ac:anchor")
    if anchor:
        text = text or anchor
        # A bare "#anchor" only for this page; an unresolved target stays text.
        if href or (page is None and att is None):
            href = (href or "") + "#" + quote(anchor)
    if href:
        a = soup.new_tag("a", href=href)
        a.string = text
        link.replace_with(a)
    else:
        link.replace_with(text)


def _replace_image(soup, image, resolver):
    att = image.find("ri:attachment")
    url = image.find("ri:url")
    alt = image.get("ac:alt") or image.get("ac:title") or ""
    src = None
    if att is not None:
        filename = att.get("ri:filename", "")
        owner = att.find("ri:page")
        if resolver:
            src = resolver.attachment(
                filename,
                owner.get("ri:content-title") if owner else None,
                owner.get("ri:space-key") if owner else None,
            )
        alt = alt or filename
    elif url is not None:
        src = _url_href(url.get("ri:value", ""))
    if src:
        image.replace_with(soup.new_tag("img", src=src, alt=alt))
    else:
        image.replace_with(alt)


def _replace_tasks(soup, task_list):
    ul = soup.new_tag("ul")
    for task in task_list.find_all("ac:task", recursive=False):
        status = task.find("ac:task-status")
        done = status is not None and status.get_text().strip() == "complete"
        li = soup.new_tag("li")
        li.append("[x] " if done else "[ ] ")
        _move_children(task.find("ac:task-body"), li)
        ul.append(li)
    task_list.replace_with(ul)


def _replace_adf(soup, ext):
    """New-editor content stored as ADF: panels become callouts."""
    node = ext.find("ac:adf-node")
    content = node.find("ac:adf-content") if node is not None else None
    if node is not None and node.get("type") == "panel":
        kind = "info"
        for attr in node.find_all("ac:adf-attribute", recursive=False):
            if attr.get("key") == "panel-type":
                kind = attr.get_text().strip() or kind
        ext.replace_with(_callout(soup, CALLOUTS.get(kind, "note"), None, content))
    elif content is not None:
        ext.replace_with(_move_children(content, soup.new_tag("div")))
    else:
        fallback = ext.find("ac:adf-fallback")
        ext.replace_with(_move_children(fallback, soup.new_tag("div")))


def _insert_toc(soup, marker):
    try:
        lo, hi = int(marker.get("min", 1)), int(marker.get("max", 4))
    except ValueError:
        lo, hi = 1, 4
    headings = []
    for h in soup.find_all(_HEADING):
        level = int(h.name[1])
        text = h.get_text().strip()
        if lo <= level <= hi and text:
            headings.append((level, text))
    if not headings:
        marker.decompose()
        return
    root = soup.new_tag("ul")
    stack = [(min(lvl for lvl, _ in headings), root)]
    for level, text in headings:
        while len(stack) > 1 and stack[-1][0] > level:
            stack.pop()
        if level > stack[-1][0]:
            parent_ul = stack[-1][1]
            last_li = parent_ul.find_all("li", recursive=False)
            nested = soup.new_tag("ul")
            (last_li[-1] if last_li else parent_ul).append(nested)
            stack.append((level, nested))
        li = soup.new_tag("li")
        a = soup.new_tag("a", href="#" + generate_slug(text))
        a.string = text
        li.append(a)
        stack[-1][1].append(li)
    wrap = soup.new_tag("div")
    heading = soup.new_tag("h2")
    heading.string = "Table of Contents"
    wrap.append(heading)
    wrap.append(root)
    marker.replace_with(wrap)


# Line break inside a table cell, turned into <br> by convert_td.
_CELL_BR = "\ue000"
_BACKTICKS = re.compile(r"`+")
_ORDERED = re.compile(r"\d+([.)])(?=\s|$)")
# Line starts markdown reads as a bullet, quote or ATX heading; a fence,
# thematic break or setext underline.
_BLOCK_START = re.compile(
    r"(?:[-+*>]|#{1,6})(?=\s|$)|[-=_*~`]{3}|=+\s*$|(?:[-*_][ \t]*){3,}$"
)
# Obsidian reads "#word" as a tag.
_TAG = re.compile(r"(^|\s)#(?=[^\s#])")
# Elements whose text starts on a new line; inline ones pass the question up.
_BLOCKS = frozenset(
    {"[document]", "p", "li", "div", "blockquote", "ul", "ol", "pre", "table"}
)
_INLINE = frozenset(
    {"a", "b", "strong", "em", "i", "u", "s", "del", "span", "sub", "sup", "small"}
)


def _in_cell(el):
    return el.find_parent(["td", "th"]) is not None


def _fence(body):
    longest = max((len(r) for r in _BACKTICKS.findall(body or "")), default=0)
    return "`" * max(3, longest + 1)


_CODE_ENTITIES = {ord(ch): f"&#{ord(ch)};" for ch in "\\`*_[]|~#!"}


def _inline_code(code, in_cell=False):
    """Code span. In a table cell, code with both a pipe and a backslash
    becomes HTML <code>: the table's "\\|" pipe escape would be ambiguous
    there. Other pipes are escaped by convert_td."""
    if in_cell and "|" in code and "\\" in code:
        lead = len(code) - len(code.lstrip(" "))
        # Markdown still parses text between HTML tags: entities for every
        # character it could act on.
        body = html_escape(code[lead:], quote=False).translate(_CODE_ENTITIES)
        return "<code>" + "&nbsp;" * lead + body + "</code>"
    fence = "`" * (max((len(r) for r in _BACKTICKS.findall(code)), default=0) + 1)
    pad = " " if code.startswith("`") or code.endswith("`") else ""
    return f"{fence}{pad}{code}{pad}{fence}"


def _escape_line_start(line):
    """Backslash-escape a marker that would make line a block element."""
    rest = line.lstrip(" \t")
    indent = line[: len(line) - len(rest)]
    m = _ORDERED.match(rest)
    if m:
        return indent + rest[: m.start(1)] + "\\" + rest[m.start(1) :]
    if _BLOCK_START.match(rest):
        return indent + "\\" + rest
    return line


def _starts_line(el):
    """True if text node el begins a line of the markdown output."""
    node = el
    while True:
        prev = node.previous_sibling
        while isinstance(prev, NavigableString) and not str(prev).strip():
            prev = prev.previous_sibling
        if prev is not None:
            name = getattr(prev, "name", None)
            return name == "br" or name in _BLOCKS or bool(_HEADING.match(name or ""))
        parent = node.parent
        if parent is None or parent.name not in _INLINE:
            return True
        node = parent


class _MarkdownConverter(MarkdownConverter):
    """markdownify adapted to Confluence pages.

    - Code fences longer than any backtick run in the code.
    - Table cells keep paragraphs, line breaks, list items (as "• " or
      "1. " lines) and code (one code span per line) separated by <br>;
      pipes are escaped; code holding a pipe and a backslash is HTML <code>.
    - Plain text never turns into markdown: backslashes, backticks, "~~",
      "[[", "#word" tags and line starts that would begin a list, heading,
      quote, fence or thematic break are escaped. Code is left as is.
    - Link and image targets are percent-encoded where markdown needs it.
    """

    def escape(self, text, parent_tags):
        text = text.replace("\\", "\\\\")
        text = super().escape(text, parent_tags)
        text = text.replace("`", "\\`").replace("~~", "\\~\\~")
        text = text.replace("[[", "\\[\\[")
        return _TAG.sub(r"\1\\#", text)

    def process_text(self, el, parent_tags=None):
        text = super().process_text(el, parent_tags)
        parent_tags = parent_tags or set()
        if "_noformat" in parent_tags or "_inline" in parent_tags:
            return text
        lines = text.split("\n")
        start = 0 if _starts_line(el) else 1
        for i in range(start, len(lines)):
            lines[i] = _escape_line_start(lines[i])
        return "\n".join(lines)

    def convert_a(self, el, text, parent_tags):
        if el.get("href"):
            el["href"] = _url_href(el["href"])
        return super().convert_a(el, text, parent_tags)

    def convert_img(self, el, text, parent_tags):
        if el.get("src"):
            el["src"] = _url_href(el["src"])
        return super().convert_img(el, text, parent_tags)

    def convert_code(self, el, text, parent_tags):
        if "_noformat" in parent_tags:
            return text
        # A code span may not span lines: a "- " after the break would
        # start a list (markdown reads the newline as a space anyway).
        text = text.replace("\n", " ")
        if _in_cell(el) and "|" in text and "\\" in text:
            return _inline_code(text, in_cell=True)
        return super().convert_code(el, text, parent_tags)

    def convert_p(self, el, text, parent_tags):
        if _in_cell(el):
            return _CELL_BR + text.strip() + _CELL_BR
        return super().convert_p(el, text, parent_tags)

    def convert_br(self, el, text, parent_tags):
        if _in_cell(el):
            return _CELL_BR
        return super().convert_br(el, text, parent_tags)

    def convert_pre(self, el, text, parent_tags):
        if _in_cell(el):
            lines = [ln for ln in text.strip("\n").split("\n") if ln.strip()]
            spans = (_inline_code(ln, in_cell=True) for ln in lines)
            return _CELL_BR + _CELL_BR.join(spans) + _CELL_BR
        if not text:
            return ""
        lang = el.get("data-lang") or ""
        fence = _fence(text)
        return f"\n\n{fence}{lang}\n{text.strip(chr(10))}\n{fence}\n\n"

    def convert_list(self, el, text, parent_tags):
        if _in_cell(el):
            return _CELL_BR + text + _CELL_BR
        return super().convert_list(el, text, parent_tags)

    convert_ul = convert_list
    convert_ol = convert_list

    def convert_li(self, el, text, parent_tags):
        if not _in_cell(el):
            return super().convert_li(el, text, parent_tags)
        parent = el.parent
        if parent is not None and parent.name == "ol":
            start = parent.get("start", "1")
            start = int(start) if start.isdigit() else 1
            bullet = f"{start + len(el.find_previous_siblings('li'))}. "
        else:
            bullet = "• "
        depth = len(el.find_parents(["ul", "ol"])) - len(
            el.find_parent(["td", "th"]).find_parents(["ul", "ol"])
        )
        indent = "\u00a0\u00a0" * (depth - 1)
        return indent + bullet + text.strip(_CELL_BR + " ") + _CELL_BR

    def convert_td(self, el, text, parent_tags):
        colspan = 1
        if el.get("colspan", "").isdigit():
            colspan = max(1, min(1000, int(el["colspan"])))
        text = re.sub(r"\s*\n+\s*", " ", text)
        # Not \s: it would eat the no-break spaces that indent nested items.
        text = re.sub(rf"[ \t]*(?:{_CELL_BR}[ \t]*)+", _CELL_BR, text).strip(
            _CELL_BR + " "
        )
        text = text.replace(_CELL_BR, "<br>")
        # Text backslashes are already doubled and code with "\\" and "|" is
        # HTML, so every pipe left is literal (GFM unescapes it in code too).
        text = text.replace("|", "\\|")
        return " " + text + " |" * colspan

    convert_th = convert_td


def convert_storage_to_markdown(storage_content, generate_toc=False, resolver=None):
    """Convert Confluence storage format to markdown.

    resolver (LinkResolver) turns page/attachment links, images, and the
    children/attachments macros into links; without it they become plain text.
    """
    # Unwrap CDATA first: html.parser in newer Pythons only reads it inside
    # SVG/MathML, and code bodies may hold "<" or "]]".
    content = _CDATA.sub(
        lambda m: html_escape(m.group(1), quote=False), storage_content
    )
    soup = BeautifulSoup(content, "html.parser")

    for link in soup.find_all("ac:link"):
        _replace_link(soup, link, resolver)
    for image in soup.find_all("ac:image"):
        _replace_image(soup, image, resolver)
    for task_list in reversed(soup.find_all("ac:task-list")):
        _replace_tasks(soup, task_list)
    for ext in reversed(soup.find_all("ac:adf-extension")):
        _replace_adf(soup, ext)
    for emoticon in soup.find_all("ac:emoticon"):
        emoticon.replace_with(emoticon.get("ac:emoji-fallback", ""))
    for t in soup.find_all("time"):
        t.replace_with(t.get("datetime", ""))
    for tag in soup.find_all("ac:placeholder"):
        tag.decompose()
    # Innermost first, so nested macros are converted before their parent.
    for macro in reversed(soup.find_all("ac:structured-macro")):
        new = _macro_replacement(soup, macro, resolver)
        if new is None:
            macro.decompose()
        else:
            macro.replace_with(new)
    for marker in soup.find_all("toc-marker"):
        if generate_toc:
            _insert_toc(soup, marker)
        else:
            marker.decompose()

    md = _MarkdownConverter(
        heading_style=ATX,
        bullets="-",
        escape_underscores=False,
        newline_style=BACKSLASH,
        keep_inline_images_in=["td", "th", "p", "li", "span", "a"],
    ).convert_soup(soup)
    # Dropped macros leave extra blank lines; keep code blocks as they are.
    out, pos = [], 0
    for m in _FENCED.finditer(md):
        out.append(re.sub(r"\n{3,}", "\n\n", md[pos : m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(re.sub(r"\n{3,}", "\n\n", md[pos:]))
    return "".join(out).strip()


@click.group()
def cli():
    """Confluence operations"""
    pass


@cli.group()
def page():
    """Manage pages"""
    pass


@cli.group()
def space():
    """Manage spaces"""
    pass


@page.command("create")
@click.argument("space_key")
@click.argument("title")
@click.option("--body", "-b", default=None, help="Page body (storage format)")
@click.option("--body-file", "-f", default=None, help="Read body from file")
@click.option("--parent-id", "-p", default=None, help="Parent page ID")
def page_create(space_key, title, body, body_file, parent_id):
    """Create a new page"""
    confluence = get_confluence_client()

    if body_file:
        with open(body_file, "r") as f:
            body = f.read()
        # Auto-detect markdown files and convert
        if body_file.endswith(".md"):
            body = convert_markdown_to_html(body)

    if not body:
        body = ""

    result = confluence.create_page(
        space=space_key,
        title=title,
        body=body,
        parent_id=parent_id,
        representation="storage",
    )
    click.echo(f"Created: {result['id']}")
    click.echo(f"URL: {result['_links']['base']}{result['_links']['webui']}")


@page.command("update")
@click.option("--page-id", default=None, help="Page ID")
@click.option("--space", "-s", default=None, help="Space key")
@click.option("--title", "-t", default=None, help="Page title")
@click.option("--body", "-b", default=None, help="Page body (storage format)")
@click.option("--body-file", "-f", default=None, help="Read body from file")
@click.option("--minor", is_flag=True, default=False, help="Mark as minor edit")
def page_update(page_id, space, title, body, body_file, minor):
    """Update a page"""
    confluence = get_confluence_client()

    if body_file:
        with open(body_file, "r") as f:
            body = f.read()
        # Auto-detect markdown files and convert
        if body_file.endswith(".md"):
            body = convert_markdown_to_html(body)

    if not body:
        click.echo("Error: Either --body or --body-file is required", err=True)
        sys.exit(1)

    # Get page by ID or by space+title
    if page_id:
        page = confluence.get_page_by_id(page_id)
        if not page:
            click.echo(f"Error: Page {page_id} not found", err=True)
            sys.exit(1)
        title = title or page["title"]
    elif space and title:
        page = confluence.get_page_by_title(space, title)
        if not page:
            click.echo(f"Error: Page '{title}' not found in space {space}", err=True)
            sys.exit(1)
        page_id = page["id"]
    else:
        click.echo(
            "Error: Either --page-id or both --space and --title are required",
            err=True,
        )
        sys.exit(1)

    result = confluence.update_page(
        page_id=page_id,
        title=title,
        body=body,
        representation="storage",
        minor_edit=minor,
    )
    click.echo(f"Updated: {result['id']}", err=True)


@page.command("get")
@click.argument("page_ref", type=PAGE_REF, required=False)
@click.option("--page-id", type=PAGE_REF, default=None, help="Page ID or page URL")
@click.option("--space", "-s", default=None, help="Space key")
@click.option("--title", "-t", default=None, help="Page title")
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["storage", "info", "markdown"]),
    default="storage",
    help="Output format",
)
@click.option("--output", "-o", default=None, help="Output file path (default: stdout)")
@click.option(
    "--toc",
    is_flag=True,
    default=False,
    help="Generate table of contents from headings (markdown format only)",
)
def page_get(page_ref, page_id, space, title, output_format, output, toc):
    """Get page content.

    PAGE_REF is a page ID or URL (same as --page-id). In markdown, links to
    other pages and attachments, images, and children/attachments macros
    point at Confluence.

    Example:

    \b
      confluence page get https://example.atlassian.net/wiki/spaces/DEV/pages/123/Title --format markdown
    """
    confluence = get_confluence_client()
    page_id = page_ref or page_id

    if page_id:
        page = fetch_page(confluence, page_id, expand="body.storage,version,space")
    elif space and title:
        page = confluence.get_page_by_title(
            space, title, expand="body.storage,version,space"
        )
    else:
        click.echo(
            "Error: Either PAGE_REF, --page-id or both --space and --title are required",
            err=True,
        )
        sys.exit(1)

    if not page:
        click.echo("Error: Page not found", err=True)
        sys.exit(1)

    # Prepare output content
    if output_format == "storage":
        content = page["body"]["storage"]["value"]
    elif output_format == "markdown":
        content = convert_storage_to_markdown(
            page["body"]["storage"]["value"],
            generate_toc=toc,
            resolver=LinkResolver(confluence, page),
        )
    elif output_format == "info":
        content = f"ID: {page['id']}\nTitle: {page['title']}\nVersion: {page['version']['number']}\nSpace: {page['space']['key'] if 'space' in page else 'N/A'}"

    # Write to file or stdout
    if output:
        with open(output, "w") as f:
            f.write(content)
        click.echo(f"Written to {output}", err=True)
    else:
        click.echo(content)


@page.command("children")
@click.argument("page_ref", type=PAGE_REF)
@click.option("--recursive", "-r", is_flag=True, default=False, help="All descendants")
def page_children(page_ref, recursive):
    """List child pages of PAGE_REF (page ID or URL).

    Prints "<id>: <title> (parent <id>)", indented by depth with --recursive.
    """
    confluence = get_confluence_client()

    def walk(parent_id, depth):
        for child in iter_children(confluence, parent_id):
            click.echo(
                f"{'  ' * depth}{child['id']}: {child['title']} (parent {parent_id})"
            )
            if recursive:
                walk(child["id"], depth + 1)

    walk(page_ref, 0)


@page.command("attachments")
@click.argument("page_ref", type=PAGE_REF)
@click.option(
    "--download",
    "-d",
    "download_dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Download the listed attachments into this directory",
)
@click.option(
    "--filter",
    "kind",
    type=click.Choice(["all", "text"]),
    default="all",
    show_default=True,
    help="text: only " + ", ".join(sorted(TEXT_EXTENSIONS)),
)
@click.option("--force", is_flag=True, default=False, help="Overwrite existing files")
def page_attachments(page_ref, download_dir, kind, force):
    """List (and optionally download) attachments of PAGE_REF (page ID or URL).

    --download refuses to overwrite existing files unless --force.
    """
    confluence = get_confluence_client()
    taken = set()
    atts = [
        att
        for att in iter_attachments(confluence, page_ref)
        if kind == "all" or is_text_attachment(att)
    ]
    targets = {}
    if download_dir:
        targets = {
            att["id"]: download_dir / attachment_file_name(att, taken) for att in atts
        }
        conflicts = [
            p for p in targets.values() if p.is_dir() or (p.exists() and not force)
        ]
        if download_dir.exists() and not download_dir.is_dir():
            conflicts.append(download_dir)
        if conflicts:
            raise click.ClickException(
                "Not overwriting (use --force for files):\n"
                + "\n".join(f"  {p}" for p in conflicts)
            )
    for att in atts:
        ext = att.get("extensions", {})
        click.echo(
            f"{att['id']}: {att['title']} ({ext.get('mediaType', '?')}, "
            f"{ext.get('fileSize', '?')} bytes)"
        )
        if download_dir:
            target = targets[att["id"]]
            download_dir.mkdir(parents=True, exist_ok=True)
            target.write_bytes(download_attachment(confluence, att))
            click.echo(f"  wrote {target}", err=True)


class _DumpNode:
    """A page in a dump: its REST data, place in the tree and output paths."""

    def __init__(self, page, parent):
        self.page = page
        self.id = page["id"]
        self.title = page["title"]
        self.space = page.get("space", {}).get("key")
        self.parent = parent
        self.children = []
        self.md_path = None  # <dir>/<name>.md
        self.dir_path = None  # <dir>/<name>/: children and _attachments/
        self.attachments = []  # (attachment, local Path or None)
        self.walked = False  # children listed (dump --recursive)


class DumpResolver(LinkResolver):
    """Links to pages and attachments inside the dump become relative paths."""

    def __init__(self, confluence, node, nodes):
        super().__init__(confluence, node.page)
        self.node = node
        self.nodes = nodes
        self.by_title = {(n.space, n.title): n for n in nodes.values()}

    def _href(self, path):
        return _relative_href(path, self.node.md_path)

    def page(self, title, space=None):
        target = self.by_title.get((space or self.space, title))
        if target:
            return self._href(target.md_path)
        return super().page(title, space)

    def attachment(self, filename, page_title=None, space=None):
        owner = self.node
        if page_title:
            owner = self.by_title.get((space or self.space, page_title))
            if owner is None:
                return super().attachment(filename, page_title, space)
        for att, local in owner.attachments:
            if att["title"] == filename:
                return self._href(local) if local else web_url(self.confluence, att)
        return None

    def attachments(self):
        return [
            (
                att["title"],
                self._href(local) if local else web_url(self.confluence, att),
            )
            for att, local in self.node.attachments
        ]

    def children(self, all_descendants):
        if not self.node.walked:
            # Not walked (dump without --recursive): link to Confluence.
            return super().children(all_descendants)

        def walk(node):
            return [
                (
                    ch.title,
                    self._href(ch.md_path),
                    walk(ch) if all_descendants else [],
                )
                for ch in node.children
            ]

        return walk(self.node)


def _dump_header(confluence, node, nodes):
    page = node.page
    version = page.get("version", {})
    history = page.get("history", {})
    lines = [f"# {node.title}", ""]
    lines.append(f"- **Page ID:** {node.id}")
    lines.append(f"- **URL:** <{web_url(confluence, page)}>")
    if node.space:
        lines.append(f"- **Space:** {node.space}")
    lines.append(f"- **Version:** {version.get('number', '')}")
    updated = version.get("when", "")
    by = version.get("by", {}).get("displayName")
    lines.append(f"- **Updated:** {updated}" + (f" by {by}" if by else ""))
    author = history.get("createdBy", {}).get("displayName")
    if author:
        lines.append(f"- **Author:** {author}")
    if node.parent:
        href = _relative_href(node.parent.md_path, node.md_path)
        lines.append(f"- **Parent:** [{node.parent.title}]({href})")
    elif page.get("ancestors"):
        parent = page["ancestors"][-1]
        lines.append(
            f"- **Parent:** [{parent['title']}]({web_url(confluence, parent)})"
        )
    return "\n".join(lines)


def _owned_by_dump(md_path, page_id):
    """True if md_path is this page's file from an earlier dump."""
    try:
        with md_path.open(encoding="utf-8") as f:
            head = [next(f, "") for _ in range(4)]
    except (OSError, UnicodeDecodeError):
        return False
    return f"- **Page ID:** {page_id}\n" in head


def _dump_conflicts(nodes, force):
    """Existing paths the dump must not overwrite.

    A file where a directory goes, or the reverse, always conflicts. Without
    force, so does any existing file the dump did not write: a page file is
    ours when it carries our header with the same page ID; an attachment
    file only when its page file is ours (same _attachments/ dir).
    """
    conflicts = []
    for node in nodes.values():
        md, folder = node.md_path, node.dir_path
        owned = md.is_file() and _owned_by_dump(md, node.id)
        if md.is_dir() or (md.exists() and not owned and not force):
            conflicts.append(md)
        if folder.exists() and not folder.is_dir():
            conflicts.append(folder)
        for _, local in node.attachments:
            if local is None:
                continue
            if local.is_dir() or (local.exists() and not owned and not force):
                conflicts.append(local)
            elif local.parent.exists() and not local.parent.is_dir():
                conflicts.append(local.parent)
    return conflicts


def dump_fn(page_id, out_dir, recursive, attachments_mode, force=False):
    confluence = get_confluence_client()
    out_dir = Path(out_dir).expanduser()

    # Walk the tree first: links and the children macro need every path.
    root = _DumpNode(fetch_page(confluence, page_id), None)
    root.md_path = out_dir / (safe_name(root.title) + ".md")
    root.dir_path = out_dir / safe_name(root.title)
    nodes = {root.id: root}
    queue = [root]
    while queue:
        node = queue.pop(0)
        click.echo(f"  page {node.id}: {node.title}", err=True)
        if recursive:
            taken = {ATTACHMENTS_DIR.casefold()}
            for child in iter_children(confluence, node.id):
                if child["id"] in nodes:
                    continue
                child_node = _DumpNode(fetch_page(confluence, child["id"]), node)
                name = _unique_name(
                    safe_name(child_node.title), ["", ".md"], taken, child_node.id
                )
                child_node.md_path = node.dir_path / (name + ".md")
                child_node.dir_path = node.dir_path / name
                node.children.append(child_node)
                nodes[child_node.id] = child_node
                queue.append(child_node)
            node.walked = True

        att_taken = set()
        for att in iter_attachments(confluence, node.id):
            local = None
            if attachments_mode == "all" or (
                attachments_mode == "text" and is_text_attachment(att)
            ):
                name = attachment_file_name(att, att_taken)
                local = node.dir_path / ATTACHMENTS_DIR / name
            node.attachments.append((att, local))

    conflicts = _dump_conflicts(nodes, force)
    if conflicts:
        shown = "\n".join(f"  {p}" for p in conflicts[:20])
        more = f"\n  ... and {len(conflicts) - 20} more" if len(conflicts) > 20 else ""
        raise click.ClickException(
            "Not overwriting files this dump did not write (--force for files"
            " only; file/directory clashes always stop):\n" + shown + more
        )

    pages_written = files_written = files_skipped = 0
    for node in nodes.values():
        for att, local in node.attachments:
            if local is None:
                continue
            size = att.get("extensions", {}).get("fileSize")
            if local.exists() and size is not None and local.stat().st_size == size:
                files_skipped += 1
                continue
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(download_attachment(confluence, att))
            files_written += 1

        body = convert_storage_to_markdown(
            node.page["body"]["storage"]["value"],
            resolver=DumpResolver(confluence, node, nodes),
        )
        node.md_path.parent.mkdir(parents=True, exist_ok=True)
        node.md_path.write_text(
            _dump_header(confluence, node, nodes) + "\n\n---\n\n" + body + "\n",
            encoding="utf-8",
        )
        pages_written += 1
        click.echo(f"  wrote {node.md_path.relative_to(out_dir)}", err=True)

    click.echo(
        f"Done. pages={pages_written} attachments written={files_written}"
        f" unchanged={files_skipped}",
        err=True,
    )


@page.command("dump")
@click.argument("page_ref", type=PAGE_REF)
@click.option(
    "--out",
    "-o",
    "out_dir",
    required=True,
    type=click.Path(file_okay=False),
    help="Output directory",
)
@click.option(
    "--recursive", "-r", is_flag=True, default=False, help="Include all descendants"
)
@click.option(
    "--attachments",
    "attachments_mode",
    type=click.Choice(["text", "all", "none"]),
    default="text",
    show_default=True,
    help="Attachments to download. text: only "
    + ", ".join(sorted(TEXT_EXTENSIONS))
    + " (safe for a notes vault); others are linked on Confluence",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Overwrite existing files even if an earlier dump did not write them",
)
def page_dump(page_ref, out_dir, recursive, attachments_mode, force):
    """Dump PAGE_REF (page ID or URL) as markdown, with its tree and attachments.

    Writes <out>/<Title>.md and, for its children and attachments,
    <out>/<Title>/: each child the same way, attachments in
    <Title>/_attachments/. Names keep the title (Cyrillic too), minus
    characters unsafe in file names or Obsidian links; siblings with the
    same name get " (<page id>)". Each file starts with the title, page ID,
    URL, version, last update and author. Links between dumped pages, to
    downloaded attachments, images and the children macro use relative
    paths; anything not dumped links to Confluence. Re-dumping overwrites
    files of an earlier dump; any other existing file at a target path stops
    the dump before it writes anything, unless --force. Attachments with an
    unchanged size are not downloaded again.

    Examples:

    \b
      # Whole tree, text attachments only
      confluence page dump https://example.atlassian.net/wiki/spaces/DEV/pages/123 -o ~/dump -r

    \b
      # One page with every attachment
      confluence page dump 123 -o ~/dump --attachments all
    """
    dump_fn(page_ref, out_dir, recursive, attachments_mode, force)


@page.command("list")
@click.argument("space_key")
@click.option("--limit", "-l", type=int, default=25, help="Max results")
def page_list(space_key, limit):
    """List pages in a space"""
    confluence = get_confluence_client()
    pages = confluence.get_all_pages_from_space(
        space_key, limit=limit, expand="version"
    )

    for p in pages:
        click.echo(f"{p['id']}: {p['title']} (v{p['version']['number']})")


@space.command("list")
def space_list():
    """List all spaces"""
    confluence = get_confluence_client()
    spaces = confluence.get_all_spaces(limit=500)

    for s in spaces:
        click.echo(f"{s['key']}: {s['name']}")


@space.command("get")
@click.argument("space_key")
def space_get(space_key):
    """Get space details"""
    confluence = get_confluence_client()
    s = confluence.get_space(space_key, expand="description.plain,homepage")

    click.echo(f"Key: {s['key']}")
    click.echo(f"Name: {s['name']}")
    click.echo(f"Type: {s['type']}")
    if "description" in s and s["description"].get("plain", {}).get("value"):
        click.echo(f"Description: {s['description']['plain']['value']}")
    if "homepage" in s:
        click.echo(f"Homepage ID: {s['homepage']['id']}")


@cli.command("search")
@click.argument("cql")
@click.option("--limit", "-l", type=int, default=25, help="Max results")
def search(cql, limit):
    """Search using CQL"""
    confluence = get_confluence_client()
    results = confluence.cql(cql, limit=limit)

    for result in results.get("results", []):
        content = result.get("content", result)
        click.echo(
            f"{content.get('id', 'N/A')}: {content.get('title', result.get('title', 'N/A'))}"
        )


def main():
    cli(prog_name="confluence")


if __name__ == "__main__":
    main()
