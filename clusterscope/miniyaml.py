"""A deliberately small YAML subset parser.

Supported: nested maps by indentation, block lists of scalars, inline lists of
scalars, int/float/bool/null/string scalars, quotes and comments. Anything else
(anchors, inline maps, block strings, tabs, duplicate keys) is an error rather
than a guess.
"""

import math
import re


class YamlError(ValueError):
    def __init__(self, message, line=None):
        super().__init__(f"line {line}: {message}" if line else message)
        self.line = line


_INT = re.compile(r"[-+]?\d+")
_FLOAT = re.compile(r"[-+]?(\d+\.\d*|\.\d+|\d+(?=[eE]))([eE][-+]?\d+)?")
_KEY = re.compile(r"""("[^"]*"|'[^']*'|[A-Za-z_][\w.-]*)\s*:(?:\s+(.*))?""")
_ESCAPES = {"n": "\n", "t": "\t", '"': '"', "\\": "\\"}


def _strip_comment(text):
    quote = None
    i = 0
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\" and quote == '"':
                i += 1
            elif c == quote:
                quote = None
        # A quote only opens a string at the start of a token (not in "it's").
        elif c in "\"'" and (i == 0 or text[i - 1] in " ,["):
            quote = c
        elif c == "#" and (i == 0 or text[i - 1] in " \t"):
            return text[:i].rstrip()
        i += 1
    return text.rstrip()


def _unquote(text, line):
    quote = text[0]
    out, i = [], 1
    while i < len(text):
        c = text[i]
        if quote == '"' and c == "\\":
            i += 1
            if i >= len(text) or text[i] not in _ESCAPES:
                raise YamlError("unsupported escape in double-quoted string", line)
            out.append(_ESCAPES[text[i]])
        elif c == quote:
            if quote == "'" and text[i + 1:i + 2] == "'":
                out.append("'")
                i += 1
            elif i != len(text) - 1:
                raise YamlError("unexpected text after closing quote", line)
            else:
                return "".join(out)
        else:
            out.append(c)
        i += 1
    raise YamlError("unterminated quoted string", line)


def _split_inline(body, line):
    """Split the inside of [a, b] on commas that are outside quotes."""
    items, current, quote, i = [], "", None, 0
    while i < len(body):
        c = body[i]
        if quote:
            if c == "\\" and quote == '"':
                current += c
                i += 1
                c = body[i:i + 1]
            elif c == quote:
                quote = None
        elif c in "\"'" and not current.strip():
            quote = c
        elif c in "[]{}":
            raise YamlError("nested inline collections are not supported", line)
        elif c == ",":
            items.append(current.strip())
            current = ""
            i += 1
            continue
        current += c
        i += 1
    if current.strip():
        items.append(current.strip())
    if "" in items:
        raise YamlError("empty item in inline list", line)
    return items


def parse_scalar(text, line=None):
    if text in ("", "~", "null"):
        return None
    if text[0] in "\"'":
        return _unquote(text, line)
    if text[0] == "[":
        if text[-1] != "]" or len(text) < 2:
            raise YamlError("unterminated inline list", line)
        return [parse_scalar(x, line) for x in _split_inline(text[1:-1], line)]
    if text[0] in "{&*!|>%@`":
        raise YamlError(f"unsupported YAML syntax starting with {text[0]!r}", line)
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    if _INT.fullmatch(text):
        try:
            return int(text)
        except ValueError:
            # Python caps int string conversion (4300 digits by default);
            # surface that as a YAML error, not a bare ValueError traceback.
            raise YamlError("integer literal is too large", line) from None
    if _FLOAT.fullmatch(text):
        value = float(text)
        if not math.isfinite(value):
            raise YamlError("number literal is out of range", line)
        return value
    if ": " in text:
        raise YamlError("unexpected ': ' in unquoted value (quote it)", line)
    return text


def loads(text):
    lines = []
    for number, raw in enumerate(text.lstrip("﻿").splitlines(), 1):
        stripped = _strip_comment(raw)
        if not stripped.strip() or (not lines and stripped == "---"):
            continue
        indent = len(stripped) - len(stripped.lstrip())
        if "\t" in stripped[:indent]:
            raise YamlError("tabs are not allowed for indentation", number)
        lines.append((indent, stripped.strip(), number))
    if not lines:
        return {}
    value, position = _block(lines, 0, lines[0][0])
    if position != len(lines):
        raise YamlError("unexpected indentation", lines[position][2])
    return value


def _block(lines, pos, indent):
    if lines[pos][1].startswith("- ") or lines[pos][1] == "-":
        return _list(lines, pos, indent)
    result = {}
    while pos < len(lines) and lines[pos][0] == indent:
        _, content, number = lines[pos]
        match = _KEY.fullmatch(content)
        if not match:
            raise YamlError("expected 'key: value'", number)
        key, rest = match.group(1).strip("\"'"), (match.group(2) or "").strip()
        if key in result:
            raise YamlError(f"duplicate key {key!r}", number)
        pos += 1
        if rest:
            result[key] = parse_scalar(rest, number)
        elif pos < len(lines) and (
            lines[pos][0] > indent
            or (lines[pos][0] == indent and lines[pos][1].startswith("- "))
        ):
            result[key], pos = _block(lines, pos, lines[pos][0])
        else:
            result[key] = None
    if pos < len(lines) and lines[pos][0] > indent:
        raise YamlError("unexpected indentation", lines[pos][2])
    return result, pos


def _list(lines, pos, indent):
    result = []
    while pos < len(lines) and lines[pos][0] == indent and lines[pos][1].startswith("-"):
        _, content, number = lines[pos]
        item = content[1:].strip()
        if not item or content[1] != " " or (item[0] not in "\"'[" and _KEY.fullmatch(item)):
            raise YamlError("block lists may only contain scalars", number)
        result.append(parse_scalar(item, number))
        pos += 1
    return result, pos
