"""Small PDF document used only by the explicit model capability preflight."""

import base64


def verification_pdf(code: str) -> bytes:
    if not code.isascii() or not code.isalnum():
        raise ValueError("PDF probe code must be ASCII alphanumeric")
    content = f"BT /F1 24 Tf 72 700 Td ({code}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
    ]
    data = b"%PDF-1.4\n"
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"
    start = len(data)
    data += b"xref\n0 6\n0000000000 65535 f \n"
    data += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets[1:])
    data += f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode()
    return data


def document_messages(code: str) -> list[dict]:
    return [
        {
            "role": "user",
            "content": "Read /tmp/check.pdf and call echo with the code printed inside it.",
        },
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "pdf_preflight_read",
                    "name": "Read",
                    "input": {"file_path": "/tmp/check.pdf"},
                }
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "pdf_preflight_read",
                    "content": [
                        {
                            "type": "document",
                            "source": {
                                "type": "base64",
                                "media_type": "application/pdf",
                                "data": base64.b64encode(
                                    verification_pdf(code)
                                ).decode(),
                            },
                        }
                    ],
                }
            ],
        },
    ]
