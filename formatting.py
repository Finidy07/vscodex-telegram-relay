"""Small Markdown subset for Telegram. All entity spans are disjoint."""
from bisect import bisect_right
from itertools import accumulate
import re
from urllib.parse import urlsplit


_SPECIAL = re.compile(r"([\\*#>`\[+\-])")
_INLINE = re.compile(
    r"\\(?P<escape>[\\*#>`\[+\-])"
    r"|`(?P<code>[^`\n]+)`"
    r"|\*\*(?P<bold>(?:\\.|[^\\*\n]|\*(?!\*))+)\*\*"
    r"|\[(?P<label>[^\[\]\n]+)\]\((?P<url>[^()\n]+)\)"
)
_FENCE = re.compile(r"(?m)^ {0,3}`{3}[ \t]*([\w#+.-]{0,32})[ \t]*\r?$")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", re.I)


def literal(text: str) -> str:
    """Quote plain text for use in format_parts, including inside **titles**."""
    return _SPECIAL.sub(r"\\\1", text)


def _url_ok(url):
    if not url.isascii() or len(url) > 1024 or re.search(r'[\x00-\x20\x7f\\<>"`]|%(?![\da-fA-F]{2})', url):
        return False
    try:
        p = urlsplit(url)
        return (p.scheme in ("http", "https") and p.username is None and p.port != 0
                and not p.netloc.endswith(":") and _HOST.fullmatch(p.hostname or ""))
    except ValueError:
        return False


def _inline(line, style):
    start = 0
    for match in _INLINE.finditer(line):
        yield line[start:match.start()], style
        start = match.end()
        if match["escape"]:
            yield match["escape"], style
        elif match["code"]:
            yield match["code"], {"type": "code"}
        elif match["bold"]:
            yield re.sub(r"\\([\\*#>`\[+\-])", r"\1", match["bold"]), {"type": "bold"}
        elif match["label"].strip() and _url_ok(match["url"]):
            yield match["label"], {"type": "text_link", "url": match["url"]}
        else:
            yield match[0], style
    yield line[start:], style


def _lines(text):
    for line in text.splitlines(keepends=True):
        style = {}
        if m := re.match(r"^ {0,3}#{1,6}[ \t]+", line):
            line, style = line[m.end():], {"type": "bold"}
        elif m := re.match(r"^ {0,3}>[ \t]?", line):
            # A quote spans the whole line. Don't interleave it with inline code.
            quote = _inline(line[m.end():], {})
            yield "".join(t + (" (" + e["url"] + ")" if "url" in e else "")
                          for t, e in quote), {"type": "blockquote"}
            continue
        else:
            line = re.sub(r"^([ \t]*)[-*+][ \t]+", r"\1• ", line)
        yield from _inline(line, style)


def _segments(text):
    start = 0
    markers = _FENCE.finditer(text)
    for opening in markers:
        closing = next((m for m in markers if not m[1]), None)
        if closing is None:
            break
        yield from _lines(text[start:opening.start()])
        pre = {"type": "pre"}
        if opening[1] and opening[1].isascii():
            pre["language"] = opening[1]
        code = text[opening.end() + 1:closing.start()]
        yield code.removesuffix("\n").removesuffix("\r"), pre
        start = closing.end()
    yield from _lines(text[start:])


def format_parts(text: str, limit: int = 3800) -> list[tuple[str, list[dict]]]:
    """Split rendered text, then clip entities and translate indices to UTF-16."""
    if not 2 <= limit <= 4096:
        raise ValueError("limit must fit one Unicode code point and a Telegram message")
    parts, pieces, spans = [], [], []
    pos = 0
    text = re.sub(r"[\x00\ud800-\udfff]", "\ufffd", text)
    for piece, style in _segments(text):
        pieces.append(piece)
        if style and piece.strip():
            spans.append((pos, pos + len(piece.rstrip()), style))
        pos += len(piece)
    text = "".join(pieces)
    units = list(accumulate((1 + (ord(c) > 0xffff) for c in text), initial=0))
    start = index = 0
    while start < len(text):
        end = bisect_right(units, units[start] + limit) - 1
        if index + 100 < len(spans):
            end = min(end, spans[index + 100][0])
        if end < len(text):
            split = text.rfind("\n", (start + end) // 2, end)
            if split >= 0:
                end = split + 1
        entities = []
        while index < len(spans) and spans[index][0] < end:
            a, b, style = spans[index]
            a = max(a, start)
            piece = text[a:min(b, end)].rstrip()
            if piece:
                entities.append(dict(style, offset=units[a] - units[start],
                                     length=units[a + len(piece)] - units[a]))
            if b > end:
                break
            index += 1
        if text[start:end].strip():
            parts.append((text[start:end], entities))
        start = end
    return parts
