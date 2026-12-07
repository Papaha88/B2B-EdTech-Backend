"""Unmask streamed model output without splitting a label between chunks.

Only a tail that can still grow into a label (`[`, `[PERS`, `[PERSON_1`, `[PERSON_1.fi`) is held back;
everything before it is released at once, so the stream keeps its pace.
"""

import re
from collections.abc import Callable

_LABEL_PREFIX = re.compile(r"\[[A-Z]{0,10}(?:_\d{0,6}(?:\.[a-z]{0,6})?)?$")


class StreamUnmasker:
    def __init__(self, unmask: Callable[[str], str]) -> None:
        self._unmask = unmask
        self._pending = ""

    def feed(self, text: str) -> str:
        data = self._pending + text
        cut = data.rfind("[")
        if cut != -1 and _LABEL_PREFIX.fullmatch(data, cut):
            self._pending, data = data[cut:], data[:cut]
        else:
            self._pending = ""
        return self._unmask(data) if data else ""

    def flush(self) -> str:
        data, self._pending = self._pending, ""
        return self._unmask(data) if data else ""
