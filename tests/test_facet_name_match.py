"""A reaction name typed the natural way selects the namer's longer label.

Measured on a live bring-up: 2,638 reactions were labelled
`N-arylation (Buchwald-Hartwig/Ullmann-Goldberg)` and
`reagent_frequency(named_reaction="Buchwald-Hartwig")` found none of them, because the facet
compared whole strings. A chemist, and the model, say "Buchwald-Hartwig".
"""

from __future__ import annotations

import pytest

from chemclaw.science.labels.facets import Facet, name_key, name_matches
from chemclaw.science.labels.store import _facet_sql

_STORED = "N-arylation (Buchwald-Hartwig/Ullmann-Goldberg)"


@pytest.mark.parametrize(
    "wanted",
    ["Buchwald-Hartwig", "buchwald hartwig", "BUCHWALD–HARTWIG", "Ullmann-Goldberg", _STORED],
)
def test_a_natural_name_selects_the_longer_stored_label(wanted: str) -> None:
    assert name_matches(_STORED, wanted)


@pytest.mark.parametrize(
    "wanted", ["Suzuki", "amide coupling", "Buchwald-Hartwig amination", "arylat"]
)
def test_a_name_the_label_does_not_contain_selects_nothing(wanted: str) -> None:
    """Whole words only: `arylat` is no word of the label, and a longer phrase is not contained."""
    assert not name_matches(_STORED, wanted)


@pytest.mark.parametrize("stored", [None, ""])
def test_an_unnamed_reaction_matches_no_name(stored: str | None) -> None:
    assert not name_matches(stored, "Buchwald-Hartwig")


def test_a_name_with_no_letters_matches_nothing_rather_than_everything() -> None:
    assert not name_matches(_STORED, "()/-")


def test_the_sql_and_the_python_rule_share_one_normalisation() -> None:
    sql, params = _facet_sql(Facet(named_reaction="Buchwald-Hartwig"))

    assert params["named_like"] == f"% {name_key('Buchwald-Hartwig')} %" == "% buchwald hartwig %"
    assert "regexp_replace(lower(r.named_reaction)" in sql
    assert "Buchwald" not in sql, "no value may reach the statement text"
