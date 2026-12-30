"""Translate text in already sanitized HTML without reserializing the document."""

import re
from html import escape, unescape
from html.parser import HTMLParser


_OPAQUE = {"code", "pre", "kbd", "samp", "script", "style", "textarea", "noscript", "math", "svg"}
_VOID = {"br", "hr", "img", "source"}
_ENTITY = re.compile(r"&(?:#[xX][\da-fA-F]+|#\d+|[a-zA-Z0-9]+);")
# Match every quoted attribute so 'title="..."' inside e.g. a URL isn't
# mistaken for an actual title. Both site renderers quote attribute values.
_ATTRIBUTE = re.compile(r"""([^\s="'<>/]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_ADDRESS = re.compile(r"(?:\.{0,2}/|[\w.-]+\.[a-zA-Z]{2,}(?=[/?#]|$))\S*")
_PROTECTED = re.compile(
    # Match display math before line breaks. See static/js/article.js.
    r"\$\$.*?(?:\$\$|\Z)|\$[^$\\\n]*(?:\\[^\n][^$\\\n]*)*\$|\$"
    r"|\\\(.*?(?:\\\)|\Z)|\\\[.*?(?:\\\]|\Z)"
    r"|[\r\n\t\u00a0\u2028\u2029]+| {2,}"
    r"|(?:https?://|ftp://|mailto:|www\.)[^\s<>，。！？；、]+"
    r"|(?<![\w.+-])[\w.+-]+@[\w.-]+\.\w+"
    r"|(?:/media/|/admin/draft-media/|(?:\.\.?/)?assets/)[^\s<>，。！？；、]+|\Z",
    re.IGNORECASE | re.DOTALL,
)
_UNSAFE = re.compile(
    r"[\x00-\x1f\x7f\u2028\u2029\ud800-\udfff$]|\\[()[\]]|</?[a-zA-Z][^<>]*>"
)
_INLINE = re.compile(r"""(?:</?(?:a|b|i|strong|em|del|span)\b(?:[^"'<>]|"[^"]*"|'[^']*')*>)+""")
_CJK = re.compile(r"[\u3400-\u9fff]")
_WORD = re.compile(r"[A-Za-z0-9]")


def _slots(raw):
    """Yield readable text along with offsets into the HTML-encoded source."""
    text = _ENTITY.sub(lambda match: unescape(match[0]), raw)
    # Character references can encode spaces or even the delimiters of a
    # formula. Locate those in visible text, then map back to original bytes.
    refs = _ENTITY.finditer(raw)
    ref = next(refs, None)
    delta = 0

    def offset(pos):
        nonlocal ref, delta
        while ref and ref.start() < pos + delta:
            delta += len(ref[0]) - len(unescape(ref[0]))
            ref = next(refs, None)
        return pos + delta

    cursor = 0
    for match in _PROTECTED.finditer(text):
        portion = text[cursor:match.start()]
        if any(c.isalpha() for c in portion) and not _ADDRESS.fullmatch(portion.strip()):
            start = cursor + len(portion) - len(portion.lstrip())
            stop = cursor + len(portion.rstrip())
            yield offset(start), offset(stop), text[start:stop]
        cursor = match.end()


class HtmlText(HTMLParser):
    """A fixed sequence of replaceable prose slots in a rendered fragment.

    This is not a sanitizer. The caller supplies output of the existing public
    renderer. The original fragment remains the single source of markup.
    """

    def __init__(self, source: str):
        super().__init__(convert_charrefs=True)
        self.texts: list[str] = []
        self._ranges: list[tuple[int, int]] = []
        self._visible: list[int] = []
        self._source = source
        self._lines = [0] + [m.end() for m in re.finditer("\n", source)]
        self._opaque_depth = 0
        self.feed(source)
        self.close()

    def _position(self):
        row, col = self.getpos()
        return self._lines[row - 1] + col

    def _record(self, pos, raw, *, attribute=False):
        for start, stop, text in _slots(raw):
            if not attribute:
                self._visible.append(len(self.texts))
            self._ranges.append((pos + start, pos + stop))
            self.texts.append(text)

    def handle_starttag(self, tag, attrs):
        classes = (dict(attrs).get("class") or "").split()
        if self._opaque_depth or tag in _OPAQUE or any(c.startswith("katex") for c in classes):
            if tag not in _VOID:
                self._opaque_depth += 1
        elif tag in {"img", "a"}:
            for attr in _ATTRIBUTE.finditer(self.get_starttag_text()):
                if attr[1].lower() in {"alt", "title"}:
                    group = 2 if attr[2] is not None else 3
                    self._record(self._position() + attr.start(group), attr[group], attribute=True)

    def handle_endtag(self, tag):
        if self._opaque_depth and tag not in _VOID:
            self._opaque_depth -= 1

    def handle_data(self, data):
        if self._opaque_depth or not data.strip():
            return
        pos = self._position()
        end = self._source.find("<", pos)
        raw = self._source[pos:] if end == -1 else self._source[pos:end]
        self._record(pos, raw)

    def _space_inline_words(self, values):
        """Add an English word boundary only where Chinese touched inline markup.

        In particular, never split previously contiguous identifiers like
        Need<strong>Lens</strong> or add whitespace to an attribute or code.
        """
        previous = None
        for index in self._visible:
            start, stop = self._ranges[index]
            value = values[index]
            original = self.texts[index]
            if _CJK.match(original[0]) and _WORD.match(value[0]) and self._source.endswith("</code>", 0, start):
                values[index] = " " + value
            if previous is not None and _WORD.match(values[previous][-1]) and _WORD.match(value[0]):
                between = self._source[self._ranges[previous][1]:start]
                if _INLINE.fullmatch(between):
                    left = _CJK.match(self.texts[previous][-1])
                    right = _CJK.match(original[0])
                    if left and (not right or not between.startswith("</")):
                        values[previous] += " "
                    elif right:
                        values[index] = " " + value
            if _CJK.match(original[-1]) and _WORD.match(value[-1]) and self._source.startswith("<code", stop):
                values[index] += " "
            previous = index

    def render(self, translated: list[str]) -> str:
        if not isinstance(translated, list) or len(translated) != len(self._ranges):
            raise ValueError("译文片段数量与原文不一致。")
        values = []
        for original, value in zip(self.texts, translated):
            if value != original and (not isinstance(value, str) or not value.strip() or _UNSAFE.search(value)):
                raise ValueError("译文须为非空的单行纯文本，请勿添加标签或公式。")
            values.append(value.strip())
        self._space_inline_words(values)
        parts = []
        cursor = 0
        for original, value, (start, end) in zip(self.texts, values, self._ranges):
            if value == original:
                continue
            parts.append(self._source[cursor:start])
            parts.append(escape(value, quote=True))
            cursor = end
        parts.append(self._source[cursor:])
        return "".join(parts)
