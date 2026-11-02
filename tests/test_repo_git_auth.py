"""How the pinned `chemclaw-contracts` git dependency reaches a private Gitea.

GitHub is retired, so `pyproject.toml` and `uv.lock` name the dependency on the NAS Gitea. That URL
is private and carries no credential, so every place that resolves it (CI steps, the image build)
adds one at run time with `infra/ci/repo-git-auth.sh`. These tests pin the three halves: where the
lock points, what the script writes (and that it writes nothing without a token), and that the image
build takes the credential as a BuildKit secret rather than an argument.
"""

import re
import subprocess
import tomllib
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "infra" / "ci" / "repo-git-auth.sh"
_PINNED = "http://git-server.internal:3030/robert/Chemclaw3-mcp.git"


def _run(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(_SCRIPT), *args],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", **env},
        check=False,
    )


def test_the_contracts_dependency_points_at_the_gitea_not_at_github() -> None:
    """Both files name the same private repository, in lower case (uv lower-cases the host)."""
    dependencies = tomllib.loads((_ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    (contracts,) = [d for d in dependencies if d.startswith("chemclaw-contracts")]
    assert f"git+{_PINNED}@" in contracts, contracts
    assert "github.com" not in contracts

    lock = (_ROOT / "uv.lock").read_text()
    sources = re.findall(r'git = "([^"]+Chemclaw3-mcp[^"]*)"', lock)
    assert sources, "uv.lock no longer records the contracts git source"
    assert all(source.startswith(_PINNED + "?") for source in sources), sources
    # The lock and the pin agree on the commit, or `uv sync --locked` re-resolves.
    pinned_rev = re.search(r"@([0-9a-f]{40})#", contracts)
    assert pinned_rev
    assert all(f"rev={pinned_rev.group(1)}" in source for source in sources)


def test_the_script_writes_a_private_git_config_that_rewrites_the_pinned_url(
    tmp_path: Path,
) -> None:
    """`gitconfig` mode: the file maps the pinned URL to the runner's server with the token."""
    target = tmp_path / "gitconfig"
    result = _run(
        "gitconfig",
        str(target),
        env={
            "SERVER_URL": "http://192.0.2.10:3030",
            "SIBLING_REPO_TOKEN": "tok-123",
            "REPO_OWNER": "robert",
        },
    )
    assert result.returncode == 0, result.stderr
    text = target.read_text()
    assert f"insteadOf = {_PINNED.rsplit('robert', 1)[0]}" in text
    assert "http://robert:tok-123@192.0.2.10:3030/" in text
    assert target.stat().st_mode & 0o077 == 0, "the file holds a token: owner-only"
    assert "tok-123" not in result.stderr, "the token is masked, never narrated"


def test_env_mode_exports_a_git_config_triple(tmp_path: Path) -> None:
    """`env` mode appends GIT_CONFIG_* to the file the runner reads between steps."""
    github_env = tmp_path / "github_env"
    result = _run(
        "env",
        env={
            "SERVER_URL": "https://git.example.invalid",
            "SIBLING_REPO_TOKEN": "tok-456",
            "GITHUB_ENV": str(github_env),
            "GITHUB_REPOSITORY_OWNER": "robert",
        },
    )
    assert result.returncode == 0, result.stderr
    lines = github_env.read_text().splitlines()
    assert "GIT_CONFIG_COUNT=1" in lines
    assert "GIT_CONFIG_KEY_0=url.https://robert:tok-456@git.example.invalid/.insteadOf" in lines
    assert "GIT_CONFIG_VALUE_0=http://git-server.internal:3030/" in lines


def test_without_a_token_or_on_github_the_script_changes_nothing(tmp_path: Path) -> None:
    """A fork, a local run or github.com is unchanged, and says so on stderr."""
    for env in (
        {"SERVER_URL": "http://192.0.2.10:3030"},
        {"SERVER_URL": "https://github.com", "SIBLING_REPO_TOKEN": "tok-789"},
        {"SIBLING_REPO_TOKEN": "tok-789"},
    ):
        target = tmp_path / "gitconfig"
        result = _run("gitconfig", str(target), env=env)
        assert result.returncode == 0, result.stderr
        assert not target.exists()
        assert "git is left unchanged" in result.stderr


def test_an_unknown_mode_is_refused() -> None:
    """A typo in a workflow must fail the step, not silently do nothing."""
    result = _run(
        "bogus",
        env={"SERVER_URL": "http://h:1", "SIBLING_REPO_TOKEN": "t", "GITHUB_ENV": "/dev/null"},
    )
    assert result.returncode == 2


def test_the_image_takes_the_credential_as_a_secret_and_not_an_argument() -> None:
    """The token must reach no layer: a BuildKit secret mount, optional, never ARG or ENV."""
    containerfile = (_ROOT / "deploy" / "Containerfile").read_text()
    mount = re.search(r"^RUN --mount=type=secret,id=repo_gitconfig\S*", containerfile, re.MULTILINE)
    assert mount, "the contracts install no longer mounts the credential as a secret"
    assert "required=false" in mount.group(0), "the mount must be optional (no token, no secret)"
    assert not re.search(r"^(ARG|ENV)\s+\S*(TOKEN|GIT_CONFIG)", containerfile, flags=re.MULTILINE)
    image = (_ROOT / ".github" / "workflows" / "image.yml").read_text()
    assert "--secret" in image and "repo_gitconfig" in image
    assert "--build-arg SIBLING_REPO_TOKEN" not in image
