"""Strict SSE framing shared by provider admission and delivery evidence."""

import codecs
import json


def _plain(value):
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else value


class StreamEvents:
    def __init__(self):
        self.utf8 = codecs.getincrementaldecoder("utf-8")("strict")
        self.buffer = ""
        self.done = False
        self.invalid = False

    def decode(self, value):
        if isinstance(value, bytes):
            return self.utf8.decode(value, final=False)
        if self.utf8.getstate()[0]:
            raise ValueError("stream changed representation inside a UTF-8 character")
        return _plain(value)

    def finish(self):
        self.utf8.decode(b"", final=True)
        if self.invalid or self.buffer.strip():
            raise ValueError("stream ended with incomplete or invalid SSE data")

    def feed(self, value):
        if isinstance(value, dict):
            return [value]
        if not isinstance(value, str):
            self.invalid = True
            return []
        self.buffer = (self.buffer + value).replace("\r\n", "\n")
        events = []
        while "\n\n" in self.buffer:
            block, self.buffer = self.buffer.split("\n\n", 1)
            data = "\n".join(
                line[5:].lstrip()
                for line in block.splitlines()
                if line.startswith("data:")
            )
            if data == "[DONE]":
                self.done = True
            elif data:
                try:
                    parsed = json.loads(data)
                    if not isinstance(parsed, dict):
                        raise ValueError("SSE data must be an object")
                    events.append(parsed)
                except ValueError:
                    self.invalid = True
        return events
