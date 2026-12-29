"""Common spelling for Erlang names across parser and analysis passes."""

import re

# Other arities, including exit/2 and exit/3, do not directly raise here.
ERLANG_RAISES = frozenset({"throw/1", "exit/1", "error/1", "error/2", "error/3"})

# OTP's erl_scan accepts Latin-1 letters in bare atoms. The keywords include
# maybe and else, which are reserved by default since OTP 27.
_BARE = re.compile(r"'([a-z\xdf-\xf6\xf8-\xff][a-zA-Z0-9_@\xc0-\xd6\xd8-\xf6\xf8-\xff]*)'")
_RESERVED = frozenset(
    [
        "after",
        "begin",
        "case",
        "try",
        "cond",
        "catch",
        "andalso",
        "orelse",
        "end",
        "fun",
        "if",
        "let",
        "of",
        "receive",
        "when",
        "bnot",
        "not",
        "div",
        "rem",
        "band",
        "and",
        "bor",
        "bxor",
        "bsl",
        "bsr",
        "or",
        "xor",
        "maybe",
        "else",
    ]
)


def erlang_atom(text: str) -> str:
    """Remove only redundant quotes, preserving escapes and required quoting."""
    if text.startswith("'") and (match := _BARE.fullmatch(text)) and match[1] not in _RESERVED:
        return match[1]
    return text


def erlang_callee(text: str) -> str:
    """Normalize a local or module-qualified failure API name."""
    module, sep, name = text.rpartition(":")
    return erlang_atom(module.strip()) + sep + erlang_atom(name.strip())
