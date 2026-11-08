"""The chart's per-user burst covers what one page open of the UI sends.

On 2026-11-08 the live browser suite failed its skill test twice: a page open sent about 39
requests in two seconds (27 in one) against a burst of 30, so the last requests were refused with
429, once including the user's own message. The sustained rate (120 a minute) is what bounds a
script; the burst only has to cover a page open, so it must not drop back under what was measured.
"""

from pathlib import Path

import yaml

VALUES = Path(__file__).resolve().parents[1] / "deploy" / "helm" / "chemclaw" / "values.yaml"
#: Requests one page open of the UI sent in two seconds, measured 2026-11-08.
MEASURED_PAGE_OPEN = 39


def _config() -> dict[str, str]:
    config: dict[str, str] = yaml.safe_load(VALUES.read_text(encoding="utf-8"))["config"]
    return config


def test_the_burst_covers_a_page_open_with_headroom() -> None:
    config = _config()
    burst = float(config["CHEMCLAW_SERVICE_RATE_LIMIT_BURST"])
    assert burst >= 2 * MEASURED_PAGE_OPEN, "a page open would overrun the per-user burst"


def test_the_sustained_rate_still_bounds_a_script() -> None:
    """Raising the burst must leave the sustained rate where it was: that is the script bound."""
    config = _config()
    assert float(config["CHEMCLAW_SERVICE_RATE_LIMIT_PER_MINUTE"]) == 120.0
