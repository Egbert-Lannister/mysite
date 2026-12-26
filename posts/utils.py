import hashlib
import re
from html import escape, unescape
from html.parser import HTMLParser


class _MathProbe(HTMLParser):
    """Check ambiguous fragments without treating code samples as formulas."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.code_depth = 0
        self.found = False

    def handle_starttag(self, tag, attrs):
        if tag in ("pre", "code"):
            self.code_depth += 1
        if attrs and "katex" in (dict(attrs).get("class") or ""):
            self.found = True

    def handle_endtag(self, tag):
        if tag in ("pre", "code"):
            self.code_depth -= 1

    def handle_data(self, text):
        if not self.code_depth and ("$" in text or r"\(" in text):
            self.found = True


def needs_katex(*fragments: str) -> bool:
    """Inspect sanitized public HTML using the delimiters in js/article.js."""
    for html in fragments:
        if "$" in html or r"\(" in html:
            if "<pre" not in html and "<code" not in html:
                return True
        elif not any(marker in html for marker in ("katex", "&#", "&dollar;", "&bsol;", "&lpar;")):
            continue
        # Bound the extra parsing work for ambiguous code, entities and
        # pre-rendered KaTeX classes. Large fragments keep the original assets.
        if len(html) > 100_000:
            return True
        probe = _MathProbe()
        try:
            probe.feed(html)
            probe.close()
        except (ValueError, AssertionError):
            return True
        if probe.found or probe.code_depth:
            return True
    return False


def slugify_header(text: str, sep: str = '-') -> str:
    """Create URL-safe anchor from header text (supports Chinese)
    
    Args:
        text: Header text to slugify
        sep: Separator to use between words (default: '-')
    """
    # Remove special characters but keep Chinese
    text = re.sub(r'[^\w\s\u4e00-\u9fff-]', '', text)
    text = text.strip().lower()
    # Replace spaces with the separator
    text = re.sub(r'\s+', sep, text)
    # If empty, use hash
    if not text:
        text = hashlib.md5(text.encode()).hexdigest()[:8]
    return text


def _normalize_backticks_for_math(content: str) -> str:
    r"""Common paste/Notion confusables that prevent `` `$...$` `` (LaTeX in backticks) from matching."""
    # Fullwidth grave / spacing chars sometimes used instead of ASCII backtick
    return (
        content.replace("\uff40", "`")  # FULLWIDTH GRAVE ACCENT ｀
        .replace("\u00b4", "`")  # ACUTE ACCENT ´ (wrong but seen in paste)
    )


def _unwrap_math_wrapped_in_backticks(content: str) -> str:
    r"""Unwrap backticks that only wrap LaTeX $...$ or $$...$$ (outside fenced code blocks).

    Otherwise Markdown emits <code>…</code> and KaTeX renderMathInElement skips <code>,
    so math stays as raw literal text.
    """
    parts = re.split(r"(```[\s\S]*?```)", content)
    out: list[str] = []
    for i, part in enumerate(parts):
        if i % 2 == 1:
            out.append(part)
            continue
        p = part
        p = re.sub(r"`(\$\$[\s\S]*?\$\$)`", r"\1", p)
        p = re.sub(r"`(\$[^`]+?\$)`", r"\1", p)
        out.append(p)
    return "".join(out)


def _unwrap_math_wrapped_in_backticks_repeat(content: str, rounds: int = 4) -> str:
    """Repeat unwrap (occasionally nested / duplicated patterns)."""
    content = _normalize_backticks_for_math(content)
    for _ in range(rounds):
        nxt = _unwrap_math_wrapped_in_backticks(content)
        if nxt == content:
            break
        content = nxt
    return content


def _unwrap_code_tags_pure_math(html: str) -> str:
    """
    Remove <code>…</code> when the entire text content is only $…$ / $$…$$ fragments
    (possibly several, separated by spaces). Markdown+CodeHilite often adds classes;
    KaTeX skips <code>, so these must become plain text for renderMathInElement.

    Avoid obvious shell vars like ``$PATH$`` (no LaTeX command with backslash).
    """
    frag = r"(?:\$\$[\s\S]*?\$\$|\$[^$]*\$)"
    only_math_frags = re.compile(r"^\s*(?:" + frag + r"\s*)+$")

    def _looks_tex(s: str) -> bool:
        if re.search(r"\\[a-zA-Z]", s):
            return True
        if "^" in s or "_" in s:
            return True
        if "\\{" in s or "\\}" in s:
            return True
        return False

    def repl(m: re.Match) -> str:
        full = m.group(0)
        # Fenced / highlighted code blocks — do not unwrap
        if re.search(
            r'<code[^>]*\sclass="[^"]*(?:language-|hljs|highlight)',
            full,
            re.IGNORECASE,
        ):
            return full
        inner = m.group(1)
        s = inner.strip()
        if not only_math_frags.match(s):
            return full
        if not _looks_tex(s):
            return full
        return s

    return re.sub(r"<code[^>]*>(.*?)</code>", repl, html, flags=re.DOTALL | re.IGNORECASE)


def _protect_math(content: str) -> tuple[str, list[tuple[str, str]]]:
    """Replace LaTeX math blocks with placeholders before markdown processing.
    Returns (protected_content, [(placeholder, original), ...])
    """
    placeholders = []
    counter = [0]

    def _make_placeholder(match):
        original = match.group(0)
        tag = f"MATHPLACEHOLDER{counter[0]:04d}END"
        counter[0] += 1
        placeholders.append((tag, original))
        return tag

    # Protect fenced code blocks first so we don't touch math inside them
    code_blocks = []
    def _save_code(m):
        tag = f"CODEPLACEHOLDER{len(code_blocks):04d}END"
        code_blocks.append((tag, m.group(0)))
        return tag

    content = re.sub(r'```[\s\S]*?```', _save_code, content)
    content = re.sub(r'`[^`\n]+`', _save_code, content)

    # $$...$$ block math (may span lines)
    content = re.sub(r'\$\$(.+?)\$\$', _make_placeholder, content, flags=re.DOTALL)
    # $...$ inline math — allow optional spaces after opening / before closing $
    # (many authors write "$ \Sigma $" or "$\Sigma $"; old regex skipped these so
    # markdown could corrupt \command, and KaTeX saw broken text nodes.)
    content = re.sub(
        r'(?<!\$)\$(?!\$)\s*(.+?)\s*\$(?!\$)',
        _make_placeholder,
        content,
    )

    # Restore code blocks
    for tag, code in code_blocks:
        content = content.replace(tag, code)

    return content, placeholders


def _restore_math(html: str, placeholders: list[tuple[str, str]]) -> str:
    """Restore LaTeX math from placeholders after markdown processing,
    wrapping them in elements that KaTeX auto-render can pick up.
    """
    for tag, original in placeholders:
        escaped = (original.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
                   .replace('"', '&quot;').replace("'", '&#x27;'))
        html = html.replace(tag, escaped)
    return html


_IMAGE_TABLE_RE = re.compile(r"<table>(.*?)</table>", re.IGNORECASE | re.DOTALL)
_IMAGE_TABLE_CELL_RE = re.compile(r"<t[hd](?:\s[^>]*)?>(.*?)</t[hd]>", re.IGNORECASE | re.DOTALL)
_IMAGE_ONLY_CELL_RE = re.compile(r"^\s*(?:<img\b[^>]*>\s*)+$", re.IGNORECASE | re.DOTALL)
_EMPTY_IMAGE_TABLE_ROW_RE = re.compile(
    r"<tr>\s*(?:<td>\s*</td>\s*)+</tr>\s*", re.IGNORECASE
)

# A gallery is stored as hidden HTML-comment fences around ordinary Markdown
# images. Comments keep generic Markdown viewers from showing the fences, while
# the image syntax keeps the existing upload/copy/rewrite pipeline working.
_GALLERY_BLOCK_RE = re.compile(
    r"(?ms)^[ \t]*<!--\s*atomic-gallery:start(?:\s+cols=(\d+))?\s*-->[ \t]*\r?\n"
    r"(?P<body>.*?)"
    r"^[ \t]*<!--\s*atomic-gallery:end\s*-->[ \t]*(?=\r?$)"
)
_GALLERY_ITEM_RE = re.compile(
    r"^[ \t]*<!--\s*!\[((?:\\.|[^\]\\])*)\]\(([^)\s]+)\)"
    r"(?:\s*\{span=(\d+)\})?\s*-->[ \t]*$"
)


def _gallery_alt(raw: str) -> str:
    """Unescape a Markdown alt/caption stored inside a gallery item."""
    return re.sub(r"\\(.)", r"\1", raw or "")


def _render_gallery_blocks(content: str) -> str:
    """Turn hidden gallery fences into a neutral HTML gallery grid.

    The editor writes ``atomic-gallery:start/end`` comment markers around
    Markdown image lines. Atomic Editor renders the same data as a custom
    gallery widget; the public/admin preview renders it as semantic ``div`` /
    ``span`` cells (no table). The HTML is passed through the normal bleach
    allow-list later, so class-only styling and escaped attributes are safe.
    """
    def replace_gallery(match):
        cols = int(match.group(1) or 3)
        cols = max(2, min(4, cols))
        items = []
        for line in match.group("body").splitlines():
            if not line.strip():
                continue
            item = _GALLERY_ITEM_RE.match(line)
            if item is None:
                return match.group(0)
            alt = _gallery_alt(item.group(1))
            dest = item.group(2)
            span = max(1, min(cols, int(item.group(3) or 1)))
            items.append((alt, dest, span))
        if not items:
            return match.group(0)
        parts = [f'<div class="atomic-gallery cols-{cols}">']
        for alt, dest, span in items:
            item_class = "atomic-gallery-item"
            if span > 1:
                item_class += f" span-{span}"
            parts.append(
                f'<span class="{item_class}">'
                f'<img src="{escape(dest, quote=True)}" alt="{escape(alt, quote=True)}" loading="lazy">'
            )
            if alt:
                parts.append(f'<span class="atomic-gallery-caption">{escape(alt)}</span>')
            parts.append("</span>")
        parts.append("</div>")
        return "\n\n" + "".join(parts) + "\n\n"

    return _GALLERY_BLOCK_RE.sub(replace_gallery, content)


def _mark_image_tables(html: str) -> str:
    """Mark tables whose only content is images as gallery grids.

    Markdown tables are the portable representation of a multi-image grid:
    every editor that can edit Markdown tables can produce one, and the public
    renderer turns it into an equal-column gallery. Python-Markdown emits an
    empty body row for a header-only table (used for two/three images); drop
    those rows so the CSS grid has no phantom row.
    """
    def replace_table(match):
        table = match.group(0)
        cells = _IMAGE_TABLE_CELL_RE.findall(table)
        meaningful = [cell for cell in cells if cell.strip()]
        if not meaningful or not all(_IMAGE_ONLY_CELL_RE.match(cell) for cell in meaningful):
            return table
        table = table.replace("<table>", '<table class="image-grid-table">', 1)
        return _EMPTY_IMAGE_TABLE_ROW_RE.sub("", table)

    return _IMAGE_TABLE_RE.sub(replace_table, html)


_LANG_CLASS_CLEAN_RE = re.compile(r"[^a-z0-9_+#-]")


def render_markdown_with_toc(content: str) -> tuple[str, list[dict]]:
    """
    Render markdown to HTML with syntax highlighting, TOC extraction,
    and LaTeX math preservation (rendered client-side via KaTeX).
    Returns (html, toc_items)
    """
    from django.core.cache import cache
    import markdown
    from markdown.extensions.toc import TocExtension
    from markdown.extensions.codehilite import CodeHiliteExtension
    from markdown.extensions.fenced_code import FencedBlockPreprocessor, FencedCodeExtension

    raw_input = content or ""
    cache_key = f"md:toc:v3:{hashlib.sha256(raw_input.encode('utf-8')).hexdigest()}"
    cached = cache.get(cache_key)
    if cached is not None:
        cached_html, cached_toc = cached
        return cached_html, [dict(item) for item in cached_toc]

    class _LangTaggedFencedBlockPreprocessor(FencedBlockPreprocessor):
        def __init__(self, md_inst, config):
            super().__init__(md_inst, config)
            self.use_attr_list = True

        def run(self, lines: list[str]) -> list[str]:
            self.checked_for_deps = False
            rewritten = []
            in_fence = None
            for line in lines:
                stripped = line.lstrip()
                fence_match = re.match(r"^(`{3,}|~{3,})(.*)$", stripped)
                if fence_match:
                    marker, rest = fence_match.group(1), fence_match.group(2).strip()
                    if in_fence is None:
                        in_fence = marker[0] * len(marker)
                        if rest and not rest.startswith("{") and " " not in rest:
                            clean_lang = _LANG_CLASS_CLEAN_RE.sub("", rest.lower())
                            if clean_lang:
                                indent = line[: len(line) - len(stripped)]
                                line = f"{indent}{marker}{{ .{clean_lang} .language-{clean_lang} }}"
                    elif stripped.startswith(in_fence) and not rest:
                        in_fence = None
                rewritten.append(line)
            result = super().run(rewritten)
            return result

    class _LangTaggedFencedCodeExtension(FencedCodeExtension):
        def extendMarkdown(self, md_inst):
            md_inst.registerExtension(self)
            prep = _LangTaggedFencedBlockPreprocessor(md_inst, self.getConfigs())
            prep.use_attr_list = True
            md_inst.preprocessors.register(prep, "fenced_code_block", 25)

    # Custom image galleries are stored as hidden comment fences around normal
    # Markdown image lines. Convert them to a neutral HTML grid before math /
    # Markdown processing so neither the fences nor individual image paragraphs
    # leak into the public DOM.
    content = _render_gallery_blocks(raw_input)

    # `` `$\Sigma$` `` → $\Sigma$ so math is not turned into <code> (KaTeX ignores code)
    content = _unwrap_math_wrapped_in_backticks_repeat(content)

    # Protect LaTeX math from markdown processing
    content, math_placeholders = _protect_math(content)
    
    extensions = [
        'tables',
        _LangTaggedFencedCodeExtension(),
        CodeHiliteExtension(
            css_class='highlight',
            guess_lang=False,
            linenums=False,
            use_pygments=True,
        ),
        TocExtension(
            slugify=slugify_header,
            toc_depth='1-4',
        ),
    ]
    
    md = markdown.Markdown(extensions=extensions)
    html = md.convert(content)

    # Markdown deliberately accepts raw HTML for authoring flexibility, so the
    # resulting HTML must pass through a strict allow-list before any template
    # marks it safe. Scripts, embeds, event handlers and javascript: URLs are
    # never part of the public or admin preview rendering contract.
    import bleach

    allowed_tags = {
        "p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6",
        "ul", "ol", "li", "strong", "b", "em", "i", "del", "blockquote",
        "pre", "code", "table", "thead", "tbody", "tfoot", "tr", "th", "td",
        "a", "img", "div", "span", "sup", "sub",
    }

    def allowed_attribute(tag, name, value):
        if name == "class" and tag in {"div", "span", "code"}:
            return True
        if name == "id" and tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            return True
        if tag == "a" and name in {"href", "title"}:
            return True
        if tag == "img" and name in {"src", "alt", "title", "width", "height", "loading"}:
            return True
        if tag in {"th", "td"} and name in {"colspan", "rowspan"}:
            return True
        return False

    html = bleach.clean(
        html,
        tags=allowed_tags,
        attributes=allowed_attribute,
        protocols={"http", "https", "mailto"},
        strip=True,
        strip_comments=True,
    )

    # Restore LaTeX math only after sanitizing; _restore_math escapes HTML
    # metacharacters in the original TeX source.
    html = _restore_math(html, math_placeholders)

    # <code>$...$</code> from backtick-wrapped math KaTeX would skip
    html = _unwrap_code_tags_pure_math(html)
    # Image-only tables are the portable 3x2/2x2 gallery representation. Add
    # the gallery class only after sanitizing (bleach does not allow classes on
    # table elements) and after math restoration.
    html = _mark_image_tables(html)
    
    # Extract TOC
    toc_items = []
    toc_tokens = getattr(md, 'toc_tokens', [])
    
    def extract_toc_items(tokens, depth=0):
        for token in tokens:
            toc_items.append({
                'anchor': token['id'],
                'title': unescape(token['name']),
                'level': token['level'],
                'depth': depth,
            })
            if token.get('children'):
                extract_toc_items(token['children'], depth + 1)
    
    extract_toc_items(toc_tokens)
    cache.set(cache_key, (html, [dict(item) for item in toc_items]), timeout=60 * 60 * 24)
    return html, toc_items
