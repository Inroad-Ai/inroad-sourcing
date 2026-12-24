"""Why a candidate was dropped, as counted in the result's "removed" (the
names inroad-api's founder result shows)."""

from __future__ import annotations

REMOVED_OWN = "own_product"
REMOVED_COMPETITOR = "competitors"
REMOVED_EXCLUDED = "excluded"
# Already in the founder's list from an earlier search.
REMOVED_ALREADY_FOUND = "already_found"
REMOVED_NOT_COMPANY = "not_companies"
REMOVED_CHAIN = "chains"
REMOVED_CLOSED = "closed"
REMOVED_GOVERNMENT = "government"
REMOVED_GIANT = "giants"
REMOVED_AGENCY = "agencies"
REMOVED_WRONG_PLACE = "wrong_place"
REMOVED_NOT_A_FIT = "not_a_fit"
# Passed every check, but there are already enough of its kind to show.
REMOVED_OVER_LIMIT = "over_the_limit"
