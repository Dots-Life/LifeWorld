"""Small dependency-free A4 text documents for engine tests.

Vendored unchanged from packages/authoring/pdf_layout.py of world-engine MR5
(66c8ef11), with its CMap import pointed at tests/pdf_fixture_cmap.py, so
engine tests do not import content authoring code.


Layout is based on font advances, not source line counts. ASCII uses the PDF
standard Courier font (600 units); CJK uses the predefined STSong CID font
(1000 units). A Unicode CMap preserves extraction. Characters outside the BMP
have a visible code-point label and their original Unicode as ActualText.
There are no task rules, external file reads, or optional rendering packages.
"""

import zlib
from collections.abc import Iterable

from tests.pdf_fixture_cmap import UNIGB_UCS2_H

PAGE_WIDTH = 595
PAGE_HEIGHT = 842
MARGIN = 54
BODY_SIZE = 11
TITLE_SIZE = 18
BODY_LEADING = 17
TITLE_LEADING = 25


def _glyph(character: str) -> tuple[str, str, float]:
    code = ord(character)
    if 0xD800 <= code <= 0xDFFF:
        raise ValueError("PDF text contains an unpaired Unicode surrogate")
    if 32 <= code <= 126:
        return "Latin", character, 0.6
    if code > 0xFFFF or code < 32 or code == 127:
        label = f"[U+{code:04X}]"
        return "Fallback", label, 0.6 * len(label)
    return "CJK", character, 1.0


def _wrapped(text: str, size: int) -> list[list[tuple[str, str, str, float]]]:
    """Keep every input character; a line break changes only layout."""
    output = []
    width_limit = PAGE_WIDTH - 2 * MARGIN
    # CRLF and tabs have normal document whitespace semantics.
    for paragraph in (
        text.replace("\r\n", "\n").replace("\r", "\n").expandtabs(4).split("\n")
    ):
        row = []
        width = 0.0
        for character in paragraph:
            font, visible, advance = _glyph(character)
            advance *= size
            while row and width + advance > width_limit:
                # Prefer word boundaries; an overlong word/URL still wraps.
                spaces = [index for index, item in enumerate(row) if item[2].isspace()]
                split = spaces[-1] + 1 if spaces else len(row)
                output.append(row[:split])
                row = row[split:]
                width = sum(item[3] for item in row)
            row.append((font, visible, character, advance))
            width += advance
        output.append(row)
    return output


def _text_line(row: list[tuple[str, str, str, float]], size: int, y: int) -> bytes:
    commands = []
    x = float(MARGIN)
    for font, visible, original, advance in row:
        name = "F1" if font == "CJK" else "F2"
        encoded = visible.encode("utf-16-be" if font == "CJK" else "ascii").hex()
        if font == "Fallback":
            actual = (b"\xfe\xff" + original.encode("utf-16-be")).hex()
            commands.append(f"/Span << /ActualText <{actual}> >> BDC")
        commands.append(
            f"BT /{name} {size} Tf 1 0 0 1 {x:.3f} {y} Tm <{encoded}> Tj ET"
        )
        if font == "Fallback":
            commands.append("EMC")
        x += advance
    return ("\n".join(commands) + "\n").encode("ascii")


def pdf(title: object, lines: Iterable[object]) -> bytes:
    """Return a complete, paginated PDF without truncating fields or pages."""
    pages = []
    content = bytearray()
    y = PAGE_HEIGHT - MARGIN - TITLE_SIZE

    def emit(text: str, size: int, leading: int) -> None:
        nonlocal content, y
        for row in _wrapped(text, size):
            if y < MARGIN + BODY_SIZE:
                pages.append(bytes(content))
                content = bytearray()
                y = PAGE_HEIGHT - MARGIN - size
            content.extend(_text_line(row, size, y))
            y -= leading

    emit(str(title), TITLE_SIZE, TITLE_LEADING)
    y -= 9
    for line in lines:
        emit(str(line), BODY_SIZE, BODY_LEADING)
    pages.append(bytes(content))

    cmap = b"""/CIDInit /ProcSet findresource begin
12 dict begin begincmap
/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def
/CMapName /UnicodeBMP def /CMapType 2 def
1 begincodespacerange <0000> <FFFF> endcodespacerange
1 beginbfrange <0000> <FFFF> <0000> endbfrange
endcmap CMapName currentdict /CMap defineresource pop end end
"""

    def stream(data: bytes) -> bytes:
        compressed = zlib.compress(data)
        return (
            b"<< /Filter /FlateDecode /Length "
            + str(len(compressed)).encode()
            + b" >>\nstream\n"
            + compressed
            + b"\nendstream"
        )

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",  # Pages is populated once all page object IDs are known.
        b"<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding 7 0 R /DescendantFonts [4 0 R] /ToUnicode 5 0 R >>",
        b"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light /CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 4 >> /DW 1000 >>",
        stream(cmap),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>",
        stream(UNIGB_UCS2_H),
    ]
    page_ids = []
    for index, body in enumerate(pages, 1):
        page_id = len(objects) + 1
        page_ids.append(page_id)
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_WIDTH} {PAGE_HEIGHT}] "
            f"/Resources << /Font << /F1 3 0 R /F2 6 0 R >> >> /Contents {page_id + 1} 0 R >>".encode()
        )
        footer = _text_line(_wrapped(f"{index} / {len(pages)}", 9)[0], 9, 28)
        objects.append(stream(body + footer))
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode()
    result = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, value in enumerate(objects, 1):
        offsets.append(len(result))
        result.extend(f"{index} 0 obj\n".encode() + value + b"\nendobj\n")
    xref = len(result)
    result.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        result.extend(f"{offset:010d} 00000 n \n".encode())
    result.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(result)
