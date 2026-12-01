"""Shared lexical boundaries for source recognition and combination spans."""

import re

# Lindy natural-key boundaries. QuickKV also accepts spaces after a colon.
BOUNDARY_CHARS = " \t,，。；;！？!?()（）[]【】{}<>《》"
CLAUSE_BOUNDARY = re.compile(r"[" + re.escape(BOUNDARY_CHARS.strip(" \t") + "、") + "]")
OUTLINE_MARKER = re.compile(r"^[ \t]*(?:>[ \t]*)*(?:[-+*]|\d+[.)]|#{1,6}|>)[ \t]+(?:\[[ xX]\][ \t]+)?")
UNKNOWN_PART = re.compile(r"[^\W\d_]{2,36}(?:[ \t]+[^\W\d_]{2,36})*$")
BOUNDARY_CLASS = re.escape(BOUNDARY_CHARS)
KEY_STOP = re.escape(BOUNDARY_CHARS + ":：`、")
VALUE_STOP = re.escape(BOUNDARY_CHARS + "`、")
VALUE = rf"(?:\[\[[^\r\n]+?\]\]|[^{VALUE_STOP}]+)"
FIELD = re.compile(
    rf"(?:^|(?<=[{BOUNDARY_CLASS}]))(?P<key>[^{KEY_STOP}]+)[:：](?![:：])"
    # A spaced field with no value must not consume the next field as its value.
    rf"(?:[ \t]+(?!(?=[^{KEY_STOP}]+[:：])[^{KEY_STOP}]*[^\W\d_]))?"
    rf"(?P<values>{VALUE}(?:、{VALUE})*)(?=$|[{BOUNDARY_CLASS}])"
)
VALUE_PART = re.compile(VALUE)
OPENERS = dict(zip("(（【{<《", ")）】}>》"))
CLOSERS = frozenset(OPENERS.values())
DECORATION = re.compile(r"^[^\w]+")


def protected_pairs(text, start):
    stack = []
    spans = []
    for index in range(start, len(text)):
        char = text[index]
        if char in OPENERS:
            stack.append((OPENERS[char], index))
        elif char in CLOSERS and stack and stack[-1][0] == char:
            _, left = stack.pop()
            spans.append((left, index + 1))
    return sorted(spans)


def expression_spans(part, *, include_keys=False):
    """Yield offset, source text, contextual eligibility and field membership."""
    marker = OUTLINE_MARKER.match(part)
    start = marker.end() if marker else 0

    def prose(left, right, contextual):
        for end in (*[m.start() for m in CLAUSE_BOUNDARY.finditer(part, left, right)], right):
            raw = part[left:end]
            if (value := raw.strip()) and (not re.search(r"[:：]", value)
                                           or re.fullmatch(r"[\d :.-]+", value)):
                yield left + len(raw) - len(raw.lstrip()), value, contextual, False
            left = end + 1

    excluded = iter(protected_pairs(part, start))
    pair = next(excluded, None)
    found_field = False
    for field in FIELD.finditer(part, start):
        while pair and pair[1] <= field.start():
            pair = next(excluded, None)
        if pair and pair[0] < field.end():
            continue
        key = field["key"]
        key_start = field.start("key")
        if decoration := DECORATION.match(key):
            length = decoration.end()
            for marker_text in ("**", "*", "~~"):
                opening = key.find(marker_text, 0, length)
                if opening >= 0 and key.endswith(marker_text) and len(key) > opening + 2 * len(marker_text):
                    length = min(length, opening)
            key = key[length:]
            key_start += length
        if not any(char.isalpha() for char in key) or field["values"].endswith((":", "：")):
            continue
        yield from prose(start, field.start(), False)
        found_field = True
        if include_keys or "+" in key:
            yield key_start, key, True, True
        for value in VALUE_PART.finditer(field["values"]):
            literal = value.group()
            offset = field.start("values") + value.start()
            if literal.startswith("[["):
                offset += 2
                literal = literal[2:-2]
            yield offset, literal, True, True
        start = field.end()
    yield from prose(start, len(part), bool(marker) and not found_field)
