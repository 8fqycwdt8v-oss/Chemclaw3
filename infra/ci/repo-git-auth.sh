#!/usr/bin/env bash
# Let `git` (and so `uv`, and the image build) fetch the pinned `chemclaw-contracts` package.
#
# `pyproject.toml` and `uv.lock` name it as `http://git-server.internal:3030/robert/Chemclaw3-mcp.git`
# (lower case: uv lower-cases the host, and git's `insteadOf` match is case-sensitive). That URL is
# private and carries no credential, and a CI container may not resolve the `.local` name at all.
# This script supplies both, at run time and outside the lockfile, as a git `insteadOf` rewrite to
# the server the job runs on, with a read-only token:
#
#   repo-git-auth.sh env                 append GIT_CONFIG_* to $GITHUB_ENV, for the later steps of a job
#   repo-git-auth.sh gitconfig <path>    write a git config file (mode 600) for `docker build --secret`
#
# Inputs: SERVER_URL (default `$GITHUB_SERVER_URL`), SIBLING_REPO_TOKEN (the user-level Actions
# secret that is already the sibling checkouts' read token), REPO_OWNER (default
# `$GITHUB_REPOSITORY_OWNER`, else `robert`). Without a token, or on github.com, it does nothing and
# says so, so a fork or a local run is unchanged. The token is masked and never printed.
set -euo pipefail

mode="${1:?usage: repo-git-auth.sh env | gitconfig <path>}"
server="${SERVER_URL:-${GITHUB_SERVER_URL:-}}"
token="${SIBLING_REPO_TOKEN:-}"
owner="${REPO_OWNER:-${GITHUB_REPOSITORY_OWNER:-robert}}"
pinned="http://git-server.internal:3030/"

if [[ -z "${server}" || -z "${token}" || "${server}" == "https://github.com" ]]; then
  echo "repo-git-auth: no server or no SIBLING_REPO_TOKEN (or github.com); git is left unchanged" >&2
  exit 0
fi

scheme="${server%%://*}"
rest="${server#*://}"
rewritten="${scheme}://${owner}:${token}@${rest%/}/"
echo "::add-mask::${token}"

case "${mode}" in
  env)
    : "${GITHUB_ENV:?repo-git-auth.sh env needs \$GITHUB_ENV}"
    {
      echo "GIT_CONFIG_COUNT=1"
      echo "GIT_CONFIG_KEY_0=url.${rewritten}.insteadOf"
      echo "GIT_CONFIG_VALUE_0=${pinned}"
    } >> "${GITHUB_ENV}"
    ;;
  gitconfig)
    path="${2:?usage: repo-git-auth.sh gitconfig <path>}"
    umask 077
    printf '[url "%s"]\n\tinsteadOf = %s\n' "${rewritten}" "${pinned}" > "${path}"
    ;;
  *)
    echo "repo-git-auth: unknown mode '${mode}'" >&2
    exit 2
    ;;
esac
echo "repo-git-auth: ${pinned} now resolves to ${rest%/} for git (${mode})" >&2
