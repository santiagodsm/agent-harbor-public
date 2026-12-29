"""One shared neutralizer for text that goes inside an untrusted-data fence (review round 1,
finding 18). Standard library only: the worker steps and the coordinator both import it.

`neutralize(text)` removes what could break out of a fence or forge evidence:
- any fence marker, also a near copy ("--- end untrusted data ---", other case or dash count),
  wherever it sits in a line;
- message-id tags like "[m123]" (learning cites HIS messages by these tags; a quoted or forwarded
  text must not carry one).
"""

from __future__ import annotations

import re

FENCE_BEGIN = "-----BEGIN UNTRUSTED DATA-----"
FENCE_END = "-----END UNTRUSTED DATA-----"

# a marker line or an inline marker: dashes, BEGIN|END, UNTRUSTED, the rest of the marker words
_MARKER = re.compile(r"-+\s*(BEGIN|END)\s+UNTRUSTED\b[^\n]*?(?:-+|$)", re.IGNORECASE | re.MULTILINE)
_ID_TAG = re.compile(r"\[\s*m\s*\d+\s*\]", re.IGNORECASE)


def neutralize(text) -> str:
    """The text with fence markers and [m<id>] tags removed (never raises)."""
    s = str(text or "")
    s = _MARKER.sub(lambda m: f"[fence {m.group(1).lower()} removed]", s)
    return _ID_TAG.sub("[id removed]", s)
