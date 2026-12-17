"""Agent-visible machine identity for the native guest (v3.6 F-11).

A personal computer is named after its owner or its model, never after the
platform that runs it. The name is stable for a Trial and only uses
characters a distribution installer would accept.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata

_MODELS = (
    "thinkpad-x1",
    "xps-13",
    "matebook-14",
    "zenbook",
    "legion-5",
    "redmibook-pro",
    "ideapad-5",
    "swift-3",
)


def _ascii_slug(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", folded.lower()).strip("-")


def personal_hostname(owner: str | None, *, seed: str = "") -> str:
    """`<given-name>-laptop` for a Latin owner name, else a common model name.

    Chinese personas have no ASCII given name here; installers then default to
    the machine model, which is what such users typically keep.
    """
    if owner:
        first = _ascii_slug(owner.split()[0])
        if 2 <= len(first) <= 20 and first[0].isalpha():
            return f"{first}-laptop"
    digest = hashlib.sha256((seed or owner or "").encode()).digest()
    return _MODELS[digest[0] % len(_MODELS)]
