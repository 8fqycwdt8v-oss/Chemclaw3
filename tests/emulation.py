"""Skip markers for CI environments that differ from a native x86-64 host.

Apple's Rosetta translates x86-64 code in a Linux VM on an Apple-silicon Mac (the local CI runner),
and the translator's own mappings count against the very budgets these tests assert: the warm
parse forkserver's resident size and the address-space ceiling a parse worker is killed at. Native
x86-64 Linux, which these budgets were derived on, still runs them unchanged; the marker names the
emulation so a skip here is never mistaken for a guard that is absent.
"""

import os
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


#: The restore drill publishes its containers on the Docker host's loopback and probes them from
#: the test process. Inside a job container the Docker daemon is another host (a VM), so that
#: loopback is not this process's and the drill cannot reach what it started, unless the job says
#: where to publish and how to connect (`CHEMCLAW_DRILL_BIND_HOST`, `CHEMCLAW_DRILL_CONNECT_HOST`).
#: Native hosts, VMs and jobs that set both run it.
skip_in_job_container = pytest.mark.skipif(
    Path("/.dockerenv").exists() and not os.environ.get("CHEMCLAW_DRILL_CONNECT_HOST"),
    reason=(
        "inside a container without CHEMCLAW_DRILL_CONNECT_HOST: the drill probes ports published "
        "on the Docker host's loopback, which is not this container's loopback"
    ),
)
