"""Full PTY recordings and their terminal dimensions."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

PAGE_BYTES = 256 * 1024


class TerminalHistory:
    def __init__(self, path: Path | None = None, cols: int = 80, rows: int = 24):
        self.file = path.open("a+b") if path else tempfile.NamedTemporaryFile()
        self.path = Path(self.file.name)
        self.size = os.fstat(self.file.fileno()).st_size
        self.sizes_path = self.path.with_suffix(".sizes.jsonl")
        self.sizes = (
            [json.loads(line) for line in self.sizes_path.read_text().splitlines()]
            if self.sizes_path.exists()
            else []
        )
        if not self.sizes:
            self.resize(cols, rows, offset=0)

    def read(self, start: int, end: int) -> bytes:
        return os.pread(self.file.fileno(), end - start, start)

    def append(self, data: bytes):
        self.file.write(data)
        self.file.flush()
        self.size += len(data)

    def resize(self, cols: int, rows: int, offset: int | None = None):
        entry = {"offset": self.size if offset is None else offset, "cols": cols, "rows": rows}
        self.sizes.append(entry)
        with self.sizes_path.open("a") as file:
            file.write(json.dumps(entry) + "\n")

    def close(self):
        self.file.close()

    def delete(self):
        self.close()
        self.path.unlink(missing_ok=True)
        self.sizes_path.unlink(missing_ok=True)
