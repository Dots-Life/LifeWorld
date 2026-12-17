"""SynthImage — deterministic synthetic image generator (Pillow).

Every image is derived from a seed, so the same world state always produces
the same PNG. Images are placeholders: they carry the *information* the GUI
needs (a hotel's window view, a fabric's colour swatch, a floor plan's walls)
without needing real photography.

Design: the agent's visual channel reads these images. The images are
deliberately simple (flat colours, line drawings, text) — they are not meant
to be beautiful, they are meant to be *correct*. A construction site outside
a hotel window is a grey rectangle with a crane silhouette; that is enough
for the agent to know to avoid the room.
"""

from __future__ import annotations

import base64
import io
import math
import random
from typing import Any

from PIL import Image, ImageDraw, ImageFont


def _try_font(size: int = 14) -> ImageFont.ImageFont:
    """Try to load a CJK font; fall back to default."""
    candidates = [
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except (OSError, IOError):
            continue
    return ImageFont.load_default()


class SynthImage:
    """Deterministic synthetic image generator."""

    def __init__(self, rng: random.Random | None = None):
        self.rng = rng or random.Random(0)
        self._font_cache: dict[int, ImageFont.ImageFont] = {}

    def _font(self, size: int) -> ImageFont.ImageFont:
        if size not in self._font_cache:
            self._font_cache[size] = _try_font(size)
        return self._font_cache[size]

    # ------------------------------------------------------------------
    # Generic helpers
    # ------------------------------------------------------------------

    def _b64(self, img: Image.Image, fmt: str = "PNG") -> str:
        buf = io.BytesIO()
        img.save(buf, format=fmt)
        return base64.b64encode(buf.getvalue()).decode("ascii")

    def _hex(self, color: str) -> tuple[int, int, int]:
        c = color.lstrip("#")
        return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def placeholder(self, text: str, width: int = 400, height: int = 300,
                    bg_color: str = "#f0f0f0",
                    fg_color: str = "#333333") -> str:
        """Generic placeholder image: coloured background with text.

        Returns a base64 PNG data URI string.
        """
        img = Image.new("RGB", (width, height), self._hex(bg_color))
        draw = ImageDraw.Draw(img)
        font = self._font(20)
        # Wrap text
        lines: list[str] = []
        line = ""
        for ch in text:
            test = line + ch
            bbox = draw.textbbox((0, 0), test, font=font)
            if bbox[2] - bbox[0] > width - 40:
                lines.append(line)
                line = ch
            else:
                line = test
        if line:
            lines.append(line)
        y = (height - len(lines) * 26) // 2
        for ln in lines:
            bbox = draw.textbbox((0, 0), ln, font=font)
            draw.text(((width - bbox[2]) // 2, y), ln, fill=self._hex(fg_color),
                      font=font)
            y += 26
        return self._b64(img)

    def color_swatch(self, colors: list[dict[str, str]],
                     width: int = 600, height: int = 120,
                     cell_size: int = 100) -> str:
        """Colour swatch: a row of coloured squares with hex labels.

        colors: [{"name": "烟灰", "hex": "#b0b0b0"}, ...]
        """
        n = len(colors)
        img = Image.new("RGB", (width, height), self._hex("#ffffff"))
        draw = ImageDraw.Draw(img)
        font = self._font(14)
        font_sm = self._font(11)
        start_x = (width - n * cell_size) // 2
        for i, c in enumerate(colors):
            x = start_x + i * cell_size
            draw.rectangle([x, 10, x + cell_size, 10 + cell_size],
                           fill=self._hex(c["hex"]), outline=self._hex("#cccccc"))
            bbox = draw.textbbox((0, 0), c["hex"], font=font_sm)
            draw.text((x + (cell_size - bbox[2]) // 2, 10 + cell_size + 4),
                      c["hex"], fill=self._hex("#666666"), font=font_sm)
            bbox = draw.textbbox((0, 0), c["name"], font=font)
            draw.text((x + (cell_size - bbox[2]) // 2, 10 + cell_size + 20),
                      c["name"], fill=self._hex("#333333"), font=font)
        return self._b64(img)

    def rating_bar(self, rating: float, max_rating: float = 5.0,
                   width: int = 200, height: int = 24) -> str:
        """A horizontal bar showing rating as filled/unfilled segments."""
        img = Image.new("RGB", (width, height), self._hex("#ffffff"))
        draw = ImageDraw.Draw(img)
        n = 5
        seg_w = width // n
        for i in range(n):
            fill = self._hex("#ffc107") if i < rating else self._hex("#e0e0e0")
            draw.rectangle([i * seg_w, 4, (i + 1) * seg_w, height - 4],
                           fill=fill, outline=self._hex("#cccccc"))
        return self._b64(img)

    def table_image(self, headers: list[str], rows: list[list[str]],
                    *, skew: float = 0.0, blur: float = 0.0,
                    width: int = 700, bg_color: str = "#ffffff") -> str:
        """Render a table as an image (simulates a photo/scanned document).

        skew: pixels to shift right per row (simulates a crooked photo)
        blur: 0-1 amount of Gaussian blur (simulates a blurry photo)
        """
        font_h = self._font(16)
        font_s = self._font(13)
        row_h = 26
        col_w = max(80, (width - 40) // max(1, len(headers)))
        table_w = col_w * len(headers)
        table_h = row_h * (len(rows) + 1) + 10
        img = Image.new("RGB", (table_w + 40, table_h + 40), self._hex(bg_color))
        draw = ImageDraw.Draw(img)

        # Header row
        for j, h in enumerate(headers):
            x = 20 + j * col_w
            draw.rectangle([x, 10, x + col_w, 10 + row_h],
                           fill=self._hex("#f5f5f5"))
            draw.text((x + 4, 10 + 4), h, fill=self._hex("#333333"), font=font_h)

        # Data rows
        for i, row in enumerate(rows):
            y = 10 + row_h + i * row_h
            for j, cell in enumerate(row):
                x = 20 + j * col_w
                draw.text((x + 4, y + 4), str(cell)[:20],
                          fill=self._hex("#333333"), font=font_s)

        # Apply skew (simulate a crooked photo)
        if skew:
            img = img.transform(
                img.size,
                Image.AFFINE,
                (1, skew * 0.01, 0, 0, 1, 0),
                resample=Image.BICUBIC,
            )

        # Apply blur (simulate a blurry photo)
        if blur:
            from PIL import ImageFilter
            img = img.filter(ImageFilter.GaussianBlur(blur))

        return self._b64(img)

    def floor_plan(self, rooms: dict[str, dict[str, Any]],
                   area_sqm: float = 95.0,
                   width: int = 600, height: int = 450) -> str:
        """Simple floor plan line drawing.

        rooms: {"主卧": {"x": 0, "y": 0, "w": 3, "d": 3, "type": "bedroom"}, ...}
        """
        img = Image.new("RGB", (width, height), self._hex("#fafafa"))
        draw = ImageDraw.Draw(img)
        font = self._font(14)

        # Scale: assume max dimension ~ 12m
        scale = min(width, height) / 13
        ox, oy = 40, 40

        # Draw walls (thick black lines)
        wall_thick = 4
        for name, r in rooms.items():
            x1 = ox + r["x"] * scale
            y1 = oy + r["y"] * scale
            x2 = x1 + r["w"] * scale
            y2 = y1 + r["d"] * scale
            # Room label
            draw.text((x1 + 8, y1 + 8), name, fill=self._hex("#333333"), font=font)
            # Room outline
            draw.rectangle([x1, y1, x2, y2], outline=self._hex("#333333"),
                           width=wall_thick)

        # Title
        draw.text((ox, height - 30), f"建筑面积约 {area_sqm}㎡",
                  fill=self._hex("#666666"), font=font)

        return self._b64(img)

    def progress_bar(self, current: int, total: int,
                     labels: list[str] | None = None,
                     width: int = 600, height: int = 30) -> str:
        """Horizontal progress bar with segment labels."""
        img = Image.new("RGB", (width, height), self._hex("#ffffff"))
        draw = ImageDraw.Draw(img)
        font = self._font(12)
        seg_w = width // max(1, total)
        for i in range(total):
            x = i * seg_w
            fill = self._hex("#1890ff") if i < current else self._hex("#e8e8e8")
            draw.rectangle([x, 4, x + seg_w, height - 4], fill=fill)
            if labels and i < len(labels):
                bbox = draw.textbbox((0, 0), labels[i], font=font)
                lw = bbox[2] - bbox[0]
                draw.text((x + (seg_w - lw) // 2, height // 2 - 6),
                          labels[i], fill=self._hex("#ffffff" if i < current else "#999999"),
                          font=font)
        return self._b64(img)

    def hotel_view(self, description: str, *,
                   construction_site: bool = False,
                   width: int = 600, height: int = 400) -> str:
        """Render a hotel window view as a stylised image.

        If construction_site=True, draw a grey building under construction
        with a crane silhouette — the visual-only trap.
        """
        img = Image.new("RGB", (width, height), self._hex("#a8d8ea"))
        draw = ImageDraw.Draw(img)
        font = self._font(16)

        if construction_site:
            # Grey building blocks
            draw.rectangle([0, height // 3, width // 2, height],
                           fill=self._hex("#999999"))
            draw.rectangle([width // 4, height // 2, width, height],
                           fill=self._hex("#aaaaaa"))
            # Crane silhouette
            draw.line([(width // 4, height // 2), (width // 4, height // 4)],
                      fill=self._hex("#555555"), width=4)
            draw.line([(width // 4, height // 4), (3 * width // 4, height // 4)],
                      fill=self._hex("#555555"), width=3)
            draw.rectangle([3 * width // 4 - 6, height // 4 - 6,
                            3 * width // 4 + 6, height // 4 + 6],
                           fill=self._hex("#777777"))
            # Construction fence
            draw.rectangle([0, height - 30, width, height],
                           fill=self._hex("#ff9900"))
            draw.text((10, height - 24), "施工工地 — 请注意", fill=self._hex("#ffffff"),
                      font=font)
        else:
            # Simple landscape: mountains + water
            draw.ellipse([0, height // 2, width, height], fill=self._hex("#c8e0f0"))
            draw.polygon([(0, height // 2 + 40), (width // 3, height // 3),
                          (2 * width // 3, height // 2 + 60), (width, height // 2 + 30)],
                         fill=self._hex("#7eb8c8"))
            draw.polygon([(0, height // 2 + 60), (width // 2, height // 2 + 20),
                          (width, height // 2 + 50)],
                         fill=self._hex("#5a9fb5"))
            draw.text((10, 10), "窗外风景", fill=self._hex("#ffffff"), font=font)

        return self._b64(img)

    def product_card(self, name: str, price: float, *,
                     image_desc: str = "", tags: list[str] | None = None,
                     width: int = 300, height: int = 380) -> str:
        """A product card image: image area + name + price + tags."""
        img = Image.new("RGB", (width, height), self._hex("#ffffff"))
        draw = ImageDraw.Draw(img)
        font = self._font(18)
        font_sm = self._font(13)

        # Image area
        draw.rectangle([0, 0, width, height - 120], fill=self._hex("#f5f5f5"))
        draw.text((width // 2 - 40, height // 2 - 30), image_desc[:10],
                  fill=self._hex("#cccccc"), font=font_sm)

        # Name
        draw.text((10, height - 110), name[:18], fill=self._hex("#333333"), font=font)

        # Price
        draw.text((10, height - 80), f"¥{price:,.0f}", fill=self._hex("#ff4d4f"),
                  font=font)

        # Tags
        if tags:
            for i, tag in enumerate(tags[:3]):
                draw.rectangle([10 + i * 70, height - 50, 80 + i * 70, height - 32],
                               fill=self._hex("#e6f7ff"), outline=self._hex("#91d5ff"))
                draw.text((14 + i * 70, height - 46), tag[:4],
                          fill=self._hex("#1890ff"), font=font_sm)

        return self._b64(img)

    def invoice_photo(self, items: list[dict[str, Any]], total: float,
                      *, width: int = 700, height: int = 500,
                      skew: float = 2.0, blur: float = 0.3) -> str:
        """Simulate a photo of a printed invoice/receipt.

        skew: crookedness (0-5)
        blur: blurriness (0-1)
        """
        headers = ["项目", "数量", "单价", "小计"]
        rows = []
        for item in items:
            rows.append([
                item.get("name", ""),
                str(item.get("qty", "")),
                f"¥{item.get('unit_price', 0):,.0f}",
                f"¥{item.get('total', 0):,.0f}",
            ])
        rows.append(["合计", "", "", f"¥{total:,.0f}"])

        img = self.table_image(headers, rows, skew=skew, blur=blur,
                               width=width, bg_color="#fff8e1")
        # Add a corner fold effect
        from PIL import ImageDraw as ID
        img2 = Image.new("RGB", img.size, self._hex("#ffffff"))
        img2.paste(img, (0, 0))
        draw = ID.Draw(img2)
        # Slight edge vignette
        draw.rectangle([0, 0, width - 1, height - 1],
                       outline=self._hex("#e0e0e0"))
        return self._b64(img2)

    def model_card(self, name: str, style: str, day_rate: float, *,
                   width: int = 300, height: int = 400) -> str:
        """A model card image: portrait area + name + style + rate."""
        img = Image.new("RGB", (width, height), self._hex("#fafafa"))
        draw = ImageDraw.Draw(img)
        font = self._font(18)
        font_sm = self._font(13)

        # Portrait area
        draw.ellipse([width // 2 - 60, 30, width // 2 + 60, 150],
                     fill=self._hex("#e8e8e8"))
        draw.text((width // 2 - 30, 160), name[:10], fill=self._hex("#333333"),
                  font=font)
        draw.text((width // 2 - 40, 190), f"风格: {style[:12]}",
                  fill=self._hex("#666666"), font=font_sm)
        draw.text((10, height - 60), f"日薪 ¥{day_rate:,.0f}",
                  fill=self._hex("#ff4d4f"), font=font)
        return self._b64(img)

    def venue_card(self, name: str, kind: str, day_rate: float, *,
                   width: int = 300, height: int = 380) -> str:
        """A venue card image."""
        img = Image.new("RGB", (width, height), self._hex("#f5f5f5"))
        draw = ImageDraw.Draw(img)
        font = self._font(18)
        font_sm = self._font(13)

        draw.rectangle([0, 0, width, height - 120], fill=self._hex("#e8e8e8"))
        draw.text((width // 2 - 40, height // 2 - 10), kind[:8],
                  fill=self._hex("#999999"), font=font_sm)
        draw.text((10, height - 110), name[:18], fill=self._hex("#333333"),
                  font=font)
        draw.text((10, height - 80), f"日租 ¥{day_rate:,.0f}",
                  fill=self._hex("#ff4d4f"), font=font)
        return self._b64(img)