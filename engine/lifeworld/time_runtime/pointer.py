"""Ordinary X11 pointer input on a persistent XTest connection.

Complete clicks are queued as down/up pairs without a process launch, client
sleep or round-trip while the button is held. The caller observes application
effects through a subsequent fresh screenshot, never by replaying an input.
"""

import ctypes as C


class Pointer:
    def __init__(self, display):
        self.display = display
        self.x = C.CDLL("libX11.so.6")
        self.xtest = C.CDLL("libXtst.so.6")
        signatures = {
            "XGetGeometry": (
                [
                    C.c_void_p,
                    C.c_ulong,
                    C.POINTER(C.c_ulong),
                    C.POINTER(C.c_int),
                    C.POINTER(C.c_int),
                    C.POINTER(C.c_uint),
                    C.POINTER(C.c_uint),
                    C.POINTER(C.c_uint),
                    C.POINTER(C.c_uint),
                ],
                C.c_int,
            ),
            "XDefaultRootWindow": ([C.c_void_p], C.c_ulong),
            "XQueryPointer": (
                [
                    C.c_void_p,
                    C.c_ulong,
                    C.POINTER(C.c_ulong),
                    C.POINTER(C.c_ulong),
                    C.POINTER(C.c_int),
                    C.POINTER(C.c_int),
                    C.POINTER(C.c_int),
                    C.POINTER(C.c_int),
                    C.POINTER(C.c_uint),
                ],
                C.c_int,
            ),
            "XFlush": ([C.c_void_p], C.c_int),
            "XSync": ([C.c_void_p, C.c_int], C.c_int),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.x, name)
            function.argtypes, function.restype = args, result
        for name, args in (
            (
                "XTestFakeMotionEvent",
                [C.c_void_p, C.c_int, C.c_int, C.c_int, C.c_ulong],
            ),
            ("XTestFakeButtonEvent", [C.c_void_p, C.c_uint, C.c_int, C.c_ulong]),
            ("XTestGrabControl", [C.c_void_p, C.c_int]),
        ):
            function = getattr(self.xtest, name)
            function.argtypes, function.restype = args, C.c_int
        # Window managers can grab the server during input transitions. XTest
        # explicitly supports an input client which remains usable during a
        # grab; this neither releases another client's grab nor bypasses UI.
        if not self.xtest.XTestGrabControl(self.display, True):
            raise RuntimeError("desktop rejected persistent input control")
        self.x.XSync(self.display, False)

    def size(self):
        root, x, y = C.c_ulong(), C.c_int(), C.c_int()
        width, height, border, depth = C.c_uint(), C.c_uint(), C.c_uint(), C.c_uint()
        if (
            not self.x.XGetGeometry(
                self.display,
                self.x.XDefaultRootWindow(self.display),
                C.byref(root),
                C.byref(x),
                C.byref(y),
                C.byref(width),
                C.byref(height),
                C.byref(border),
                C.byref(depth),
            )
            or not width.value
            or not height.value
        ):
            raise RuntimeError("desktop geometry is unavailable")
        return {"width": width.value, "height": height.value}

    def position(self):
        root, child = C.c_ulong(), C.c_ulong()
        x, y, wx, wy = C.c_int(), C.c_int(), C.c_int(), C.c_int()
        mask = C.c_uint()
        if not self.x.XQueryPointer(
            self.display,
            self.x.XDefaultRootWindow(self.display),
            C.byref(root),
            C.byref(child),
            C.byref(x),
            C.byref(y),
            C.byref(wx),
            C.byref(wy),
            C.byref(mask),
        ):
            raise RuntimeError("pointer is not on the desktop screen")
        return {"x": x.value, "y": y.value}

    def move(self, x, y):
        if not self.xtest.XTestFakeMotionEvent(self.display, -1, x, y, 0):
            raise RuntimeError("desktop rejected pointer motion")

    def button(self, button, down):
        if not self.xtest.XTestFakeButtonEvent(self.display, button, down, 0):
            raise RuntimeError("desktop rejected pointer button")

    def click(self, button, count=1):
        for _ in range(count):
            self.x.XFlush(self.display)
            try:
                self.button(button, True)
            finally:
                self.button(button, False)

    def finish(self):
        self.x.XFlush(self.display)
        self.x.XSync(self.display, False)
