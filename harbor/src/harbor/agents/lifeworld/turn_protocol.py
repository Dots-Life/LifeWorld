"""Explicit task completion with nonterminal ordinary text."""

import hashlib
import inspect
from pathlib import Path

from harbor_cua.explicit_turn import ExplicitTurnProtocol, INSTRUCTIONS

TURN_INSTRUCTIONS = (
    INSTRUCTIONS
    + """
New email, text messages and app updates do not reach you by themselves. If
you need to follow up on them, set up your own background check of the app and
have it send you a message in this conversation, or keep working now. The
person writes to you in this same conversation.
"""
)


class PROTOCOL(ExplicitTurnProtocol):
    instructions = TURN_INSTRUCTIONS


def profile_revision(profile_file):
    digest = hashlib.sha256()
    for path in (
        Path(profile_file),
        Path(__file__),
        Path(inspect.getfile(ExplicitTurnProtocol)),
    ):
        digest.update(path.read_bytes())
    return digest.hexdigest()
