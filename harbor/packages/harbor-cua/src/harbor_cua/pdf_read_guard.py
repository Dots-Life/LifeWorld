"""Read compatibility hook for connections without native PDF input.

The hook uses only the Python standard library and the selected local file.
Other documents pass through unchanged; PDFs remain readable with local tools.
"""

import json
import os
import stat
import sys


def is_pdf(path):
    path = os.path.expanduser(path)
    if path.lower().endswith(".pdf"):
        return True
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    except (OSError, ValueError):
        return False
    try:
        return stat.S_ISREG(os.fstat(fd).st_mode) and os.read(fd, 5) == b"%PDF-"
    finally:
        os.close(fd)


def decision(payload):
    if payload.get("tool_name") != "Read":
        return {}
    path = payload.get("tool_input", {}).get("file_path")
    if not isinstance(path, str) or not is_pdf(path):
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "This connection does not support PDF attachments in Read. "
                "Use Bash with pdfinfo and pdftotext -layout to read the file. "
                "For scans or visual layout, render selected pages with "
                "pdftoppm -png, then Read the images or use tesseract "
                "with -l chi_sim+eng. These programs are installed. "
                "This does not prevent access to the PDF file."
            ),
        }
    }


if __name__ == "__main__":
    try:
        value = decision(json.load(sys.stdin))
    except (ValueError, TypeError, AttributeError) as error:
        # Exit 2 is Claude's blocking hook error. Malformed hook input must not
        # accidentally permit a request the connection cannot transport.
        print("Invalid PDF read hook input: " + str(error), file=sys.stderr)
        sys.exit(2)
    if value:
        print(json.dumps(value))
