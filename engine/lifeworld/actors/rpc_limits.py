"""Finite participant RPC budget, including base64 media and JSON metadata.

The established media contract permits 4 MiB total image bytes per result;
base64 needs 5.34 MiB. The remaining budget covers the bounded text and tool
metadata. Individual image and document validation remains mandatory.
"""

MAX_PARTICIPANT_RPC_BYTES = 8 * 1024 * 1024
MAX_PARTICIPANT_FILE_BYTES = MAX_PARTICIPANT_RPC_BYTES - 256 * 1024
