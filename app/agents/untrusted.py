"""Mark outside text (release notes, changelog lines) as untrusted data inside an LLM prompt.

The shared helper is app.prompts.untrusted_block. Until that function is on
this branch, the stand-in below produces the same block format, so prompts
look the same either way.
"""

from __future__ import annotations

import re

from app import prompts

_UNTRUSTED_LABEL = re.compile(r"[^A-Z0-9]+")
_MARKER_RUN = re.compile(r"<{3,}|>{3,}")


def _local_untrusted_block(label: str, text: str) -> str:
    """Same output as app.prompts.untrusted_block: the text between START and END markers named after the label."""
    name = _UNTRUSTED_LABEL.sub("_", str(label).upper()).strip("_") or "TEXT"
    body = _MARKER_RUN.sub(lambda m: " ".join(m.group(0)), str(text or ""))
    return f"<<<UNTRUSTED_{name} START>>>\n{body}\n<<<UNTRUSTED_{name} END>>>"


def untrusted_block(label: str, text: str) -> str:
    """Wrap text in a clearly marked untrusted block, using app.prompts.untrusted_block when it exists."""
    shared = getattr(prompts, "untrusted_block", None)
    if callable(shared):
        return shared(label, text)
    return _local_untrusted_block(label, text)
