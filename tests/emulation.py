"""Skip marker for tests whose subject is memory measured on native x86-64 Linux.

Apple's Rosetta translates x86-64 code in a Linux VM on an Apple-silicon Mac (the local CI runner),
and the translator's own mappings count against the very budgets these tests assert: the warm
parse forkserver's resident size and the address-space ceiling a parse worker is killed at. Native
x86-64 Linux, which these budgets were derived on, still runs them unchanged; the marker names the
emulation so a skip here is never mistaken for a guard that is absent.
"""

from pathlib import Path

import pytest


def _under_rosetta() -> bool:
    try:
        return "VirtualApple" in Path("/proc/cpuinfo").read_text()
    except OSError:  # pragma: no cover - no procfs, so no Linux emulation to detect
        return False


skip_under_rosetta = pytest.mark.skipif(
    _under_rosetta(),
    reason=(
        "x86-64 code translated by Apple's Rosetta: its mappings change the resident size and the "
        "address space this memory budget was derived against on native x86-64 Linux"
    ),
)
