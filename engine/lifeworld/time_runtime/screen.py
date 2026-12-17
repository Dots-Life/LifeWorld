"""Read the live X11 root through the desktop worker's established connection.

Opening a second connection for each capture can block behind a server grab,
even when the worker's input connection is already impervious to that grab.
XGetImage uses the same ordered, ordinary X11 connection as the other reads;
no cached frame or privileged framebuffer access is involved.
"""

import ctypes as C


class XImage(C.Structure):
    _fields_ = [
        ("width", C.c_int),
        ("height", C.c_int),
        ("xoffset", C.c_int),
        ("format", C.c_int),
        ("data", C.c_void_p),
        ("byte_order", C.c_int),
        ("bitmap_unit", C.c_int),
        ("bitmap_bit_order", C.c_int),
        ("bitmap_pad", C.c_int),
        ("depth", C.c_int),
        ("bytes_per_line", C.c_int),
        ("bits_per_pixel", C.c_int),
        ("red_mask", C.c_ulong),
        ("green_mask", C.c_ulong),
        ("blue_mask", C.c_ulong),
        ("obdata", C.c_void_p),
        ("functions", C.c_void_p * 6),
    ]


class Screen:
    def __init__(self, pointer):
        self.pointer = pointer
        self.x = pointer.x
        self.x.XGetImage.argtypes = [
            C.c_void_p,
            C.c_ulong,
            C.c_int,
            C.c_int,
            C.c_uint,
            C.c_uint,
            C.c_ulong,
            C.c_int,
        ]
        self.x.XGetImage.restype = C.POINTER(XImage)
        self.x.XDestroyImage.argtypes = [C.POINTER(XImage)]
        self.x.XDestroyImage.restype = C.c_int

    def capture(self):
        from PIL import Image

        size = self.pointer.size()
        width, height = size["width"], size["height"]
        if width * height > 16 * 1024 * 1024:
            raise RuntimeError("desktop framebuffer exceeds the capture limit")
        display = self.pointer.display
        image = self.x.XGetImage(
            display,
            self.x.XDefaultRootWindow(display),
            0,
            0,
            width,
            height,
            C.c_ulong(-1),
            2,
        )
        if not image:
            raise RuntimeError("desktop did not return a framebuffer")
        try:
            value = image.contents
            # The sealed guest explicitly uses a TrueColor 24-bit Xvfb screen.
            # Reject incompatible layouts instead of returning corrupt pixels.
            if (
                value.width != width
                or value.height != height
                or value.format != 2
                or value.xoffset != 0
                or value.depth != 24
                or value.bits_per_pixel not in (24, 32)
                or value.red_mask != 0xFF0000
                or value.green_mask != 0xFF00
                or value.blue_mask != 0xFF
                or value.byte_order not in (0, 1)
                or not value.data
                or not width * value.bits_per_pixel // 8
                <= value.bytes_per_line
                <= width * 4 + 4
            ):
                raise RuntimeError("desktop returned an unsupported pixel layout")
            raw = C.string_at(value.data, value.bytes_per_line * height)
            mode = {
                (24, 0): "BGR",
                (24, 1): "RGB",
                (32, 0): "BGRX",
                (32, 1): "XRGB",
            }[value.bits_per_pixel, value.byte_order]
            return Image.frombytes(
                "RGB", (width, height), raw, "raw", mode, value.bytes_per_line, 1
            )
        finally:
            self.x.XDestroyImage(image)
