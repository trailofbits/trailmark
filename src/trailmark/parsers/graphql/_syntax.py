"""Offset-preserving grammar input for GraphQL strings."""

import json
import re

_LEXEME = re.compile(
    rb'#[^\n\r]*|"""(?:\\"""|[\s\S])*?"""|"(?:\\[^\n\r]|[^"\\\n\r])*"',
)
_STRING_MASK = re.compile(rb"\\[^\n\r]|#")
_UNICODE = re.compile(r"\\(?:u\{([0-9a-fA-F]+)\}|.)")


def decode_graphql_string(text: str) -> str | None:
    """Decode the fixed/variable-width escapes in GraphQL September 2025 strings.

    https://spec.graphql.org/September2025/#sec-String-Value
    """

    def expand(match: re.Match[str]) -> str:
        digits = match.group(1)
        if digits is None:
            return match.group()
        digits = digits.lstrip("0") or "0"
        if len(digits) > 6:
            raise ValueError("Invalid Unicode scalar")
        scalar = int(digits, 16)
        if scalar > 0x10FFFF or 0xD800 <= scalar <= 0xDFFF:
            raise ValueError("Invalid Unicode scalar")
        return json.dumps(chr(scalar))[1:-1]

    try:
        value = json.loads(_UNICODE.sub(expand, text), strict=False)
    except ValueError:
        return None
    if not isinstance(value, str) or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        return None
    return value


def mask_graphql_escapes(source: bytes) -> bytes:
    """Mask string and comment syntax rejected by the grammar without moving spans.

    The grammar can mistake a leading hash inside a string for a comment.
    The tree supplies structure only. Literal consumers decode the original bytes.
    """

    def mask(match: re.Match[bytes]) -> bytes:
        lexeme = match.group()
        if lexeme.startswith(b"#"):
            # GraphQL also ends comments at a bare CR. Keep the terminator
            # intact so tree-sitter and source readers agree on byte columns.
            end = match.end()
            if source.startswith(b"\r", end) and not source.startswith(b"\r\n", end):
                return b" " * len(lexeme)
            return lexeme
        if lexeme.startswith(b'"""'):
            body = lexeme[3:-3].replace(b'\\"""', b"____").replace(b"#", b"_")
            return lexeme[:3] + body + lexeme[-3:]
        try:
            if decode_graphql_string(lexeme.decode()) is None:
                return lexeme
        except UnicodeDecodeError:
            return lexeme
        return _STRING_MASK.sub(lambda item: b"_" * len(item.group()), lexeme)

    return _LEXEME.sub(mask, source)
