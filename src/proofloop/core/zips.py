"""Opening a zip (a 3MF) that someone else made."""

from __future__ import annotations

import zipfile

MAX_UNPACKED = 2 * 1024**3  # far above any real plate; stops a small file that unpacks without end


def too_big(z: zipfile.ZipFile) -> bool:
    """Would reading this whole zip take more than ``MAX_UNPACKED``? (``zipfile`` never reads an entry
    past the size it states, so the stated sizes are enough.)"""
    return sum(info.file_size for info in z.infolist()) > MAX_UNPACKED
