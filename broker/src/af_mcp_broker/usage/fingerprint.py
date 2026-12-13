"""The normalised form of a failure's error text that the outcome breakdown groups failures by (issue #718).

The same failure rarely repeats its text exactly: a missing event's number,
a missing dataset's name or the worker node a connection failed to reach
changes from one call to the next. ``error_fingerprint`` replaces those
variable parts with placeholders, so such failures group as one entry
instead of one entry per value. It is one pure function, called by every
usage backend after it reads the stored texts, so the backends cannot group
differently.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

# Each rule in order: an earlier rule's placeholder holds no digit and no
# quote, so a later rule never rewrites it, and a quoted name or an HTCondor
# address is replaced whole before the numbers inside it are seen.
_RULES: tuple[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]], ...] = (
    # An HTCondor "sinful string": <ip:port?key=value&...>, whose CCB id and
    # private-network alias vary per worker node. A stored error text is cut
    # at USAGE_ERROR_MAX_CHARS, so the address and quote rules also match one
    # the cut leaves open at the very end of the text (\Z): otherwise where
    # the cut falls would change the fingerprint (issue #725).
    (re.compile(r"<[^<>\s]*:\d+[^<>\s]*(?:>|\Z)"), "<addr>"),
    # A quoted identifier (a dataset, a file, a rule): '...', "..." or `...`.
    # A single quote right after a letter is an apostrophe ("can't"), not
    # the start of a quote.
    (
        re.compile(
            r"(?<![A-Za-z])'[^'\n]*(?:'|\Z)|\"[^\"\n]*(?:\"|\Z)|`[^`\n]*(?:`|\Z)"
        ),
        "<str>",
    ),
    (
        re.compile(
            r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
            r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
        ),
        "<uuid>",
    ),
    # host:port (a dotted host name or an IPv4 address) and a bare IPv4
    # address.
    (re.compile(r"\b(?:[A-Za-z0-9-]+\.)+[A-Za-z0-9-]+:\d+\b"), "<addr>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "<addr>"),
    # A hex id: 0x-prefixed, or 8 or more hex digits mixing letters and
    # digits (all digits is a number, all letters may be a word).
    (
        re.compile(
            r"\b0x[0-9a-fA-F]+\b"
            r"|\b(?=[0-9a-fA-F]*[a-fA-F])(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{8,}\b"
        ),
        "<hex>",
    ),
    # Any other run of digits, with a decimal part: "Event 42", "30.5s". An
    # HTTP status code after "HTTP" or a "status" word ("status: 503",
    # "upstream_status=502") is kept: it says whether the request was refused
    # or the server broke, which a triage must not merge.
    (
        re.compile(r"(?i)\b((?:http|[a-z_]*status)[ :=]+[1-5]\d\d)\b|\d+(?:\.\d+)?"),
        lambda match: match.group(1) or "<num>",
    ),
)


def error_fingerprint(text: str) -> str:
    """Return *text* with its numbers, UUIDs, hex ids, addresses and quoted identifiers replaced by placeholders.

    The placeholders are ``<num>``, ``<uuid>``, ``<hex>``, ``<addr>`` (an
    HTCondor sinful string, a host:port or an IPv4 address) and ``<str>``
    (a single-, double- or backtick-quoted string). An HTTP status code after
    "HTTP" or a "status" word is kept. Two texts that differ only in the
    replaced parts have the same fingerprint.
    """
    for pattern, placeholder in _RULES:
        text = pattern.sub(placeholder, text)
    return text
