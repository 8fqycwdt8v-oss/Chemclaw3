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


def running_under_rosetta() -> bool:
    try:
        return "VirtualApple" in Path("/proc/cpuinfo").read_text()
    except OSError:  # pragma: no cover - no procfs, so no Linux emulation to detect
        return False


#: What a warm parse forkserver's resident size grows by under Rosetta, in MiB.
#:
#: Measured 2026-10-27 on the Gitea runner's Docker VM (Apple silicon, Rosetta): 133.3 MiB against
#: the 122 MiB native ceiling, so +11.3. The ceiling's own note says the base reading differs by a
#: few MiB between hosts for the same closure (anonymous pages). Rounded up to leave room for the
#: spread between runs. A closure that grows (pandas, `chemclaw.core.chem`, the agent graph) still
#: goes red.
ROSETTA_RSS_ALLOWANCE_MIB = 20

skip_under_rosetta = pytest.mark.skipif(
    running_under_rosetta(),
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
