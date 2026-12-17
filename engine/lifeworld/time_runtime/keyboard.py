"""Ordinary X11 key injection with complete chords in each flushed batch.

xdotool synchronizes with X after individual transitions. If it is descheduled
between down/up, the server can autorepeat a supposedly single character. This
client resolves keymaps first and temporarily suppresses per-key autorepeat
while injecting complete chords. It restores the original settings afterwards
and never inspects application contents. Held-key operations use a separate path.
"""

import ctypes as C
from contextlib import contextmanager


class State(C.Structure):
    _fields_ = [
        ("group", C.c_ubyte),
        ("locked_group", C.c_ubyte),
        ("base_group", C.c_ushort),
        ("latched_group", C.c_ushort),
        *[
            (name, C.c_ubyte)
            for name in (
                "mods",
                "base_mods",
                "latched_mods",
                "locked_mods",
                "compat_state",
                "grab_mods",
                "compat_grab_mods",
                "lookup_mods",
                "compat_lookup_mods",
            )
        ],
        ("ptr_buttons", C.c_ushort),
    ]


class Modifiers(C.Structure):
    _fields_ = [("count", C.c_int), ("codes", C.POINTER(C.c_ubyte))]


class KeyboardState(C.Structure):
    _fields_ = [
        ("key_click_percent", C.c_int),
        ("bell_percent", C.c_int),
        ("bell_pitch", C.c_uint),
        ("bell_duration", C.c_uint),
        ("led_mask", C.c_ulong),
        ("global_auto_repeat", C.c_int),
        ("auto_repeats", C.c_ubyte * 32),
    ]


class KeyboardControl(C.Structure):
    _fields_ = [
        (name, C.c_int)
        for name in (
            "key_click_percent",
            "bell_percent",
            "bell_pitch",
            "bell_duration",
            "led",
            "led_mode",
            "key",
            "auto_repeat_mode",
        )
    ]


class Keyboard:
    def __init__(self):
        self.x = C.CDLL("libX11.so.6")
        self.xtest = C.CDLL("libXtst.so.6")
        signatures = {
            "XInitThreads": ([], C.c_int),
            "XOpenDisplay": ([C.c_char_p], C.c_void_p),
            "XCloseDisplay": ([C.c_void_p], C.c_int),
            "XStringToKeysym": ([C.c_char_p], C.c_ulong),
            "XKeysymToKeycode": ([C.c_void_p, C.c_ulong], C.c_ubyte),
            "XkbKeycodeToKeysym": (
                [C.c_void_p, C.c_ubyte, C.c_int, C.c_int],
                C.c_ulong,
            ),
            "XkbGetState": ([C.c_void_p, C.c_uint, C.POINTER(State)], C.c_int),
            "XkbLockModifiers": ([C.c_void_p, C.c_uint, C.c_uint, C.c_uint], C.c_int),
            "XGetModifierMapping": ([C.c_void_p], C.POINTER(Modifiers)),
            "XFreeModifiermap": ([C.POINTER(Modifiers)], C.c_int),
            "XGetKeyboardControl": ([C.c_void_p, C.POINTER(KeyboardState)], C.c_int),
            "XChangeKeyboardControl": (
                [C.c_void_p, C.c_ulong, C.POINTER(KeyboardControl)],
                C.c_int,
            ),
            "XQueryKeymap": ([C.c_void_p, C.c_void_p], C.c_int),
            "XFlush": ([C.c_void_p], C.c_int),
            "XSync": ([C.c_void_p, C.c_int], C.c_int),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.x, name)
            function.argtypes, function.restype = arguments, result
        self.xtest.XTestFakeKeyEvent.argtypes = [
            C.c_void_p,
            C.c_uint,
            C.c_int,
            C.c_ulong,
        ]
        self.xtest.XTestFakeKeyEvent.restype = C.c_int
        # The clipboard runs Tk on its own thread. Initialize Xlib's locks
        # before opening any display, not after that thread has started.
        if not self.x.XInitThreads():
            raise RuntimeError("desktop Xlib does not support threaded clients")
        self.display = self.x.XOpenDisplay(b":0")
        if not self.display:
            raise RuntimeError("cannot open desktop display")

    def close(self):
        if self.display:
            self.x.XCloseDisplay(self.display)
            self.display = None

    def code(self, name):
        aliases = {
            "ctrl": "Control_L",
            "shift": "Shift_L",
            "alt": "Alt_L",
            "super": "Super_L",
        }
        name = aliases.get(name.lower(), name)
        symbol = (
            ord(name)
            if len(name) == 1
            else self.x.XStringToKeysym(name.encode("ascii"))
        )
        code = self.x.XKeysymToKeycode(self.display, symbol)
        if not symbol or not code:
            raise ValueError("key is unavailable in the desktop layout: " + name)
        return code, symbol

    def event(self, code, down):
        if not self.xtest.XTestFakeKeyEvent(self.display, code, down, 0):
            raise RuntimeError("desktop rejected keyboard event")

    @contextmanager
    def cleared_modifiers(self, *, clear_locks=True):
        state = State()
        if self.x.XkbGetState(self.display, 0x100, C.byref(state)) != 0:
            raise RuntimeError("cannot read desktop keyboard state")
        if state.group or state.latched_mods:
            raise ValueError("select the standard keyboard layout before typing")
        pressed = (C.c_ubyte * 32)()
        self.x.XQueryKeymap(self.display, pressed)
        mapping = self.x.XGetModifierMapping(self.display)
        if not mapping:
            raise RuntimeError("cannot read desktop modifier mapping")
        try:
            held = sorted(
                {
                    mapping.contents.codes[i]
                    for i in range(8 * mapping.contents.count)
                    if mapping.contents.codes[i]
                    and pressed[mapping.contents.codes[i] // 8]
                    & (1 << (mapping.contents.codes[i] % 8))
                }
            )
        finally:
            self.x.XFreeModifiermap(mapping)
        try:
            for code in held:
                self.event(code, False)
            if clear_locks:
                self.x.XkbLockModifiers(self.display, 0x100, 255, 0)
            yield
        finally:
            for code in held:
                self.event(code, True)
            if clear_locks:
                self.x.XkbLockModifiers(self.display, 0x100, 255, state.locked_mods)
            self.x.XSync(self.display, False)

    @contextmanager
    def single_events(self, codes):
        # Even a complete XTest batch can be preempted inside the X server.
        # Suppress only the participating keys, preserving their original state.
        state = KeyboardState()
        self.x.XGetKeyboardControl(self.display, C.byref(state))
        repeating = sorted(
            {
                code
                for code in codes
                if state.auto_repeats[code // 8] & (1 << (code % 8))
            }
        )
        try:
            for code in repeating:
                value = KeyboardControl(key=code, auto_repeat_mode=0)
                self.x.XChangeKeyboardControl(
                    self.display, (1 << 6) | (1 << 7), C.byref(value)
                )
            self.x.XSync(self.display, False)
            yield
        finally:
            # All key releases precede restoration on this same X connection.
            for code in repeating:
                value = KeyboardControl(key=code, auto_repeat_mode=1)
                self.x.XChangeKeyboardControl(
                    self.display, (1 << 6) | (1 << 7), C.byref(value)
                )
            self.x.XSync(self.display, False)

    def chord(self, codes):
        # Flush BEFORE a chord to leave enough Xlib buffer space for all its
        # transitions. No round-trip, sleep or keymap lookup while a key is down.
        self.x.XFlush(self.display)
        pressed = []
        try:
            for code in codes:
                self.event(code, True)
                pressed.append(code)
        finally:
            for code in reversed(pressed):
                self.event(code, False)
            self.x.XFlush(self.display)

    def press(self, keys):
        if not 1 <= len(keys) <= 8:
            raise ValueError("a key chord requires 1..8 keys")
        codes = [self.code(key)[0] for key in keys]
        with self.single_events(codes), self.cleared_modifiers(clear_locks=False):
            self.chord(codes)

    def hold(self, keys, down):
        """An explicit held-key transition on the same persistent connection.

        Unlike press(), held keys intentionally retain their ordinary repeat
        settings. Resolve every name before changing any key state.
        """
        if not 1 <= len(keys) <= 8:
            raise ValueError("a held-key transition requires 1..8 keys")
        codes = [self.code(key)[0] for key in keys]
        self.x.XFlush(self.display)
        for code in codes:
            self.event(code, down)
        self.x.XSync(self.display, False)

    def type(self, text):
        if not text.isascii() or any(not 32 <= ord(c) < 127 for c in text):
            raise ValueError("non-ASCII text requires the clipboard")
        if len(text) > 256:
            raise ValueError("long text requires the clipboard")
        shift = self.code("Shift_L")[0]
        chords = []
        for character in text:
            code, symbol = self.code(character)
            levels = [
                self.x.XkbKeycodeToKeysym(self.display, code, 0, i) for i in (0, 1)
            ]
            if symbol not in levels:
                raise ValueError("character unavailable in the desktop layout")
            chords.append(([shift] if levels.index(symbol) else []) + [code])
        with (
            self.single_events([code for chord in chords for code in chord]),
            self.cleared_modifiers(),
        ):
            for chord in chords:
                self.chord(chord)
