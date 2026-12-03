"""Tiny durable JSON store used for the independent disks.

Each station / cubby / receipt endpoint gets its own directory.  Writes are
atomic (tmp file + fsync + rename) because the simulation is about failing
between "I accepted your label" and "here is your reply".
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any

SUFFIX = ".json"


class DiskStore:
    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)

    def _path(self, name: str) -> str:
        return os.path.join(self.root, name + SUFFIX)

    def exists(self, name: str) -> bool:
        return os.path.exists(self._path(name))

    def read(self, name: str, default: Any = None) -> Any:
        path = self._path(name)
        if not os.path.exists(path):
            return default
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def write(self, name: str, payload: Any) -> None:
        path = self._path(name)
        fd, tmp = tempfile.mkstemp(dir=self.root, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, sort_keys=True, indent=1)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def list_names(self) -> list[str]:
        if not os.path.isdir(self.root):
            return []
        return sorted(
            n[: -len(SUFFIX)] for n in os.listdir(self.root) if n.endswith(SUFFIX)
        )
