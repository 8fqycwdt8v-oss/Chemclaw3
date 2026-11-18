"""The image's start scripts get explicit modes, so a private-mode checkout builds a runnable one.

The three scripts under `/usr/local/bin` are root-owned and run as UID 1001. `COPY` keeps the
source file's mode and `chmod +x` honours the build umask, so a checkout whose files are owner-only
(700, as this Mac's are) produced an image whose entrypoint the service user could not execute
(`Permission denied`, kind lane 2026-11-05). The modes are now stated, `0755`, at the `COPY`.
"""

import re
from pathlib import Path

CONTAINERFILE = Path(__file__).resolve().parents[1] / "deploy" / "Containerfile"
SCRIPTS = ("chemclaw-entrypoint", "chemclaw-knowledge-sync", "chemclaw-git-askpass")


def _instructions() -> str:
    """The Containerfile without its comment lines."""
    lines = CONTAINERFILE.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def test_every_start_script_is_copied_with_an_explicit_mode() -> None:
    text = _instructions()
    for script in SCRIPTS:
        copies = re.findall(rf"^COPY (.*) /usr/local/bin/{script}$", text, re.MULTILINE)
        assert len(copies) == 1, f"{script} is not copied exactly once"
        assert "--chmod=0755" in copies[0], f"{script} is copied with the source file's mode"


def test_no_script_relies_on_a_bare_executable_bit() -> None:
    """`chmod +x` adds the bit only for the owner under a restrictive umask: say 0755."""
    text = _instructions()
    assert not re.search(r"chmod \+x\b", text), "a bare `chmod +x` honours the build umask"
    assert re.search(r"chmod 0755 /usr/local/bin/chemclaw-entrypoint", text)
