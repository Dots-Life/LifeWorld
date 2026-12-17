"""Ordinary X11 clipboard ownership for the persona's desktop helper.

Tk services selection requests on its own thread. A pipe wakes that event loop;
there is no periodic polling timer and no privileged clipboard service.
"""

import asyncio
from concurrent.futures import Future
import os
import queue
import threading


class Clipboard:
    def __init__(self):
        self._read, self._write = os.pipe()
        self._requests = queue.Queue()
        self._ready = Future()
        self._closed = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        root = None
        try:
            import tkinter

            root = tkinter.Tk()
            root.withdraw()

            def received(_fd, _mask):
                os.read(self._read, 4096)
                while not self._requests.empty():
                    value, future = self._requests.get_nowait()
                    try:
                        if value is None:
                            root.quit()
                        else:
                            root.clipboard_clear()
                            root.clipboard_append(value)
                            root.update_idletasks()
                        if not future.done():
                            future.set_result(None)
                    except Exception as error:
                        if not future.done():
                            future.set_exception(error)

            root.createfilehandler(self._read, tkinter.READABLE, received)
            self._ready.set_result(None)
            root.mainloop()
        except Exception as error:
            if not self._ready.done():
                self._ready.set_exception(error)
            while not self._requests.empty():
                _, future = self._requests.get_nowait()
                if not future.done():
                    future.set_exception(error)
        finally:
            if root is not None:
                root.destroy()
            os.close(self._read)

    async def set(self, value):
        await asyncio.shield(asyncio.wrap_future(self._ready))
        if self._closed or not self._thread.is_alive():
            raise RuntimeError("desktop clipboard is closed")
        future = Future()
        self._requests.put((value, future))
        os.write(self._write, b"\0")
        await asyncio.wrap_future(future)

    async def close(self):
        if self._closed:
            return
        try:
            if self._thread.is_alive():
                await self.set(None)
        finally:
            self._closed = True
            os.close(self._write)
            await asyncio.to_thread(self._thread.join)
