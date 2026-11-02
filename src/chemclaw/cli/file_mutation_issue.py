#!/usr/bin/env python3
"""File, or comment on, the "weekly mutation run needs attention" issue through the Gitea API.

Gitea's Actions runner exports `github.api_url` (`<server>/api/v1`) and a job token that can write
issues when the workflow grants `issues: write`, so the behaviour is a handful of REST calls.

The behaviour the tests pin:
  * the `mutation-testing` label is created if the repository lacks it (an `issue create` with an
    unknown label would otherwise fail, and a label search over an unknown label answers empty);
  * a failure that persists is one open issue with a comment per run, not one issue per week.

Environment: `GITEA_API_URL` (the server's `/api/v1` base), `GITEA_REPOSITORY` (`owner/name`),
`GITEA_TOKEN`, `RUN_URL`, `OUTCOME`. The token is sent in a header and never printed.
Standard library only, so it runs before or without `uv sync`.
"""

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

LABEL = "mutation-testing"
LABEL_COLOR = "ededed"
LABEL_DESCRIPTION = "the weekly mutants workflow reported something"
TITLE = "Weekly mutation run needs attention"


def _body(outcome: str, run_url: str) -> str:
    return (
        "The scheduled `mutants` workflow failed: the kill rate fell below the floor recorded in "
        "`.github/workflows/mutants.yml`, the `no_tests` share rose above its ceiling, the "
        "harness reported a `suspicious` or `segfault` mutant, the stats file lost a category this "
        "gate reads, or the run was **cancelled** — which is what a job-level timeout looks like, "
        f"and which produces no stats and no artifact at all. This run: `{outcome}`. Counts and "
        f"the full non-killed list are in the run's summary and its `mutation-report` artifact: "
        f"{run_url} — see `D-2026-08-27-a-survivor-is-not-a-failing-build` for what each category "
        "means. A **survivor** alone does not fail this job: re-apply one to the real source and "
        "run the whole suite before treating it as a finding."
    )


class Gitea:
    """The four calls this script needs, with the token kept in a header."""

    def __init__(self, api_url: str, repository: str, token: str) -> None:
        """Bind the repository's API root and the job token."""
        self._base = f"{api_url.rstrip('/')}/repos/{repository}"
        self._token = token

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """One JSON request; exits with Gitea's status and message on an HTTP error."""
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            f"{self._base}{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"token {self._token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            # Never echo the request (it carries the token); the status and Gitea's message suffice.
            detail = exc.read().decode(errors="replace")[:300]
            sys.exit(f"{method} {path} -> HTTP {exc.code}: {detail}")
        return json.loads(raw) if raw else None


def ensure_label(gitea: Gitea) -> int:
    """The id of the `mutation-testing` label, creating it when the repository has none."""
    page = 1
    while True:
        labels = gitea.call("GET", f"/labels?limit=50&page={page}")
        for label in labels:
            if label["name"] == LABEL:
                return int(label["id"])
        if len(labels) < 50:
            break
        page += 1
    created = gitea.call(
        "POST",
        "/labels",
        {"name": LABEL, "color": f"#{LABEL_COLOR}", "description": LABEL_DESCRIPTION},
    )
    return int(created["id"])


def main() -> None:
    """Comment on the open mutation issue, or file one."""
    gitea = Gitea(
        os.environ["GITEA_API_URL"], os.environ["GITEA_REPOSITORY"], os.environ["GITEA_TOKEN"]
    )
    run_url = os.environ["RUN_URL"]
    outcome = os.environ.get("OUTCOME", "failed")
    label_id = ensure_label(gitea)
    # `type=issues` keeps pull requests out of the answer; the label is matched by name.
    open_issues = gitea.call("GET", f"/issues?state=open&type=issues&labels={LABEL}&limit=1")
    if open_issues:
        number = open_issues[0]["number"]
        gitea.call(
            "POST",
            f"/issues/{number}/comments",
            {"body": f"Weekly mutation run reported again (`{outcome}`): {run_url}"},
        )
        print(f"commented on issue #{number}")
    else:
        issue = gitea.call(
            "POST",
            "/issues",
            {"title": TITLE, "body": _body(outcome, run_url), "labels": [label_id]},
        )
        print(f"filed issue #{issue['number']}")


if __name__ == "__main__":
    main()
