"""Filters on values stored in a normalized form: a trial's OpenAlex id, a ROR (oxjob #3262).

Their own module, importing only core.fields and the contract, so works.fields can filter a work's trial links
(clinical_trials.id) without importing the /clinical-trials fields, which import works.schemas through awards.
"""
import re

from clinical_trials.contract import TRIAL_ID
from core.fields import TermField


class _NormalizedTermField(TermField):
    """A TermField whose values are rewritten to the stored form first (a leading ! is kept)."""

    def normalize(self, bare):
        raise NotImplementedError

    def _stored(self, value):
        value = value.strip()
        neg, bare = ("!", value[1:]) if value.startswith("!") else ("", value)
        return neg + self.normalize(bare.strip())

    def build_query(self):
        self.value = self._stored(self.value)
        return super().build_query()

    def build_terms_query(self, values):
        return super().build_terms_query([self._stored(v) for v in values])


class TrialRorField(_NormalizedTermField):
    """A ROR on keyword + `lower`, stored as https://ror.org/<id>: a bare ROR id or ror.org/... reads as that URL."""

    def normalize(self, bare):
        m = re.fullmatch(r"(?:(?:https?://)?(?:www\.)?ror\.org/)?(0[0-9a-z]{6}[0-9]{2})/?", bare.lower())
        return "https://ror.org/" + m.group(1) if m else bare


class TrialIdField(_NormalizedTermField):
    """A trial's OpenAlex id on the keyword `id` (https://openalex.org/R123): R123, r123 or any URL form reads as it."""

    def normalize(self, bare):
        m = TRIAL_ID.fullmatch(bare)
        return f"https://openalex.org/R{int(m.group(1))}" if m else bare
