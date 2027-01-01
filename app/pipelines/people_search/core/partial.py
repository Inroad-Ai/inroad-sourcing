"""The people a running search has found so far. The checks have run on them,
but the stored result is the final word: a later stage can still drop or merge
someone."""

from __future__ import annotations

from app.core.partial_results import PartialResults
from app.pipelines.people_search.schemas.search import FoundPerson

_STORE = PartialResults("people-search", FoundPerson)
write = _STORE.write
read = _STORE.read
