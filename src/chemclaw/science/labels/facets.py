"""One facet query, and the honest denominator every answer over it must carry.

The precedent questions are one search with different fields filled in (species, role, named
reaction, functional group), so there is one `Facet`, one selection over it, and several
presentations, rather than several queries that drift.

Every answer carries `CorpusCoverage` scoped to the facet's rows: a count over a half-labelled
corpus is a lower bound, and the drain does not proceed uniformly across reaction types, so
corpus-wide coverage would mislead.
"""

import re

from pydantic import BaseModel, ConfigDict, Field, computed_field

from chemclaw.science.labels.records import CorpusCoverage, ReactionLabel
from chemclaw.science.labels.vocabulary import SpeciesRole


def name_key(name: str) -> str:
    """`name` as lower-case alphanumeric words joined by single spaces, for `name_matches`."""
    return " ".join(re.findall(r"[a-z0-9]+", name.lower()))


def name_matches(stored: str | None, wanted: str) -> bool:
    """Whether the stored reaction name contains `wanted` as whole words, ignoring case/punctuation.

    The SQL twin in `store._facet_sql` applies the same rule to the same normalisation.
    """
    key = name_key(wanted)
    return bool(key) and f" {key} " in f" {name_key(stored or '')} "


class Facet(BaseModel):
    """Which reactions an answer is about. Every field is a narrowing; all of them AND together.

    A facet with nothing set selects the whole index, which is meaningful exactly once — as the
    denominator of an operator's "how much of this corpus is labelled".
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    named_reaction: str | None = Field(
        default=None,
        description=(
            "The stored name must contain this name as whole words, ignoring case and punctuation: "
            "`Buchwald-Hartwig` selects `N-arylation (Buchwald-Hartwig/Ullmann-Goldberg)`. A "
            "namer's labels are long and spelled its own way, so an exact match answered 0 "
            "reactions to the name a chemist would type."
        ),
    )
    rxno_id: str | None = Field(
        default=None,
        description=(
            "Exact match on the RXNO ontology id — the vocabulary-independent key. Prefer it over "
            "`named_reaction` wherever the caller has one: NameRxn, Rxn-INSIGHT and RXNO are three "
            "name strings for one transformation, so matching the string answers from whichever "
            "fraction of the corpus happened to use that spelling, silently."
        ),
    )
    species_smiles: str | None = Field(
        default=None, description="A standardized structure the reaction must contain."
    )
    species_roles: frozenset[SpeciesRole] = Field(
        default_factory=frozenset,
        description="Roles `species_smiles` may hold. Empty means any role.",
    )
    product_smiles: frozenset[str] = Field(
        default_factory=frozenset,
        description=(
            "Restrict to reactions making one of these products — how a similarity pre-pass feeds "
            "this query: the neighbours are found in fingerprint space, then their reactions here."
        ),
    )
    product_functional_group: str | None = Field(
        default=None,
        description=(
            "An Ertl functional-group name the *product* must carry. Answered by array containment "
            "on `reaction_species.functional_groups`, so no SMARTS matching happens at query time."
        ),
    )
    reaction_keys: frozenset[tuple[str, str]] = Field(
        default_factory=frozenset,
        description=(
            "Restrict to these reactions, each a `(source, reaction_id)` pair — how a DRFP "
            "similarity pre-pass over `corpus_reactions` feeds this query, the way an ECFP "
            "pre-pass feeds `product_smiles`. The pair and not the bare id, because two sources "
            "may use one entry id and this is the narrowing that would otherwise merge them; a "
            "`Match` has carried both halves since "
            "`D-2026-08-27-a-fingerprint-is-keyed-by-its-source`, so nothing composes or splits a "
            "string to build it."
        ),
    )
    sources: frozenset[str] = Field(
        default_factory=frozenset,
        description="Restrict to these registry sources. Empty means all.",
    )


class FacetSelection(BaseModel):
    """The reactions a facet selected, what fraction of them is labelled, and whether it truncated.

    `truncated` is carried in the payload rather than logged for the reason
    `FingerprintSearch.scan_truncated` spells out: a truncation known only to the log cannot reach
    the model that writes the answer, and a capped page read as a total is the same defect in a
    different place.
    """

    model_config = ConfigDict(frozen=True)

    rows: list[ReactionLabel] = Field(default_factory=list)
    coverage: CorpusCoverage
    truncated: bool = False
    matching: int = Field(
        default=0,
        ge=0,
        description=(
            "Every labelled reaction the facet selects, not just the page in `rows`: the answer to "
            '"how many". Not `coverage.total`, which is the denominator the labelled share is '
            "taken over and, for a name facet, is the whole index."
        ),
    )


class SimilarName(BaseModel):
    """A stored reaction name sharing words with one that matched nothing, and how many it holds."""

    model_config = ConfigDict(frozen=True)

    name: str
    reactions: int = Field(ge=1, description="Labelled reactions carrying exactly this name.")


class AgentCount(BaseModel):
    """One species in one role, and how often the facet's reactions used it.

    `share` is of the reactions that *named a species in this role*, not of all matching reactions —
    a reaction whose ligand nobody recorded is not evidence that no ligand was used, so counting it
    in the denominator would make every ligand look rarer than it is.
    """

    model_config = ConfigDict(frozen=True)

    role: SpeciesRole
    smiles: str
    count: int = Field(ge=1)
    share: float = Field(ge=0.0, le=1.0)
    median_yield_percent: float | None = None


class FrequencyReport(BaseModel):
    """A roll-up of what the facet's reactions actually used, by role, most common first."""

    model_config = ConfigDict(frozen=True)

    agents: list[AgentCount] = Field(default_factory=list)
    reactions_in_scope: int = Field(
        default=0, ge=0, description="Labelled reactions the roll-up counted over."
    )
    reactions_matching: int = Field(
        default=0,
        ge=0,
        description=(
            "How many labelled reactions the facet selects in all: the number to quote for "
            '"how many reactions of this kind". `reactions_in_scope` is only the page that was '
            "counted over, and `coverage.total` is a denominator, not a match count."
        ),
    )
    coverage: CorpusCoverage
    truncated: bool = False
    similar_names: list[SimilarName] = Field(
        default_factory=list,
        description=(
            "Only when the facet's name matched nothing: the stored names that share its words, "
            "with their counts. The name facet is an exact match, so ask again with one of these "
            "exactly."
        ),
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def verdict(self) -> str:
        """What the reader must know before quoting a number from this table.

        A `computed_field` so the sentence is serialized with the result.
        """
        if self.reactions_matching == 0:
            stored = ""
            if self.similar_names:
                listed = "; ".join(
                    f"'{s.name}' ({s.reactions} reactions)" for s in self.similar_names
                )
                stored = (
                    f"Stored names that share its words: {listed}. The name is matched exactly, so "
                    "ask again with one of these exactly. "
                )
            return (
                "NO MATCH: 0 labelled reaction(s) match this facet, so the question was not "
                "answered. The name may be spelt differently in the corpus (try the RXNO id, or a "
                f"search by structure). {stored}"
                f"{self.coverage.verdict} Its totals are the denominator the labelled share is "
                "taken over, not a number of matches: do not quote them as one."
            )
        if not self.agents:
            return (
                "NO COUNTS: no labelled reaction matching this facet recorded a species in the "
                f"requested role(s). {self.coverage.verdict} Do not report this as 'no ligand was "
                "used' or 'none is known' — it means nothing matching was labelled and recorded."
            )
        counted = (
            f"{self.reactions_in_scope} of the {self.reactions_matching} labelled reaction(s) "
            "this facet matches"
            if self.reactions_in_scope < self.reactions_matching
            else f"{self.reactions_in_scope} labelled reaction(s)"
        )
        head = (
            f'Counted over {counted}. For "how many reactions" quote `reactions_matching` '
            "(here "
            f"{self.reactions_matching}), never a figure from the coverage sentence, which is a "
            "denominator. Popularity is not suitability: a frequent reagent is the field's "
            "default, not a recommendation for this substrate."
        )
        if self.truncated:
            return (
                f"PARTIAL: {head} The selection hit its row cap, so these counts are a lower bound "
                f"over a sample rather than totals. {self.coverage.verdict}"
            )
        return f"{head} {self.coverage.verdict}"
