"""Author-managed machine identities use a portable ASCII representation."""

import re

ID_PATTERN = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}"


def valid_package_id(value):
    return (
        isinstance(value, str)
        and ".." not in value
        and re.fullmatch(ID_PATTERN, value) is not None
    )
