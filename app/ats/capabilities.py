"""What each provider is *known* to guarantee about its public listing.

Every flag defaults to False and flips to True only after the behavior has
been verified against real boards and recorded here (see the PR's manual
validation checklist). While a flag the scan needs is False, the scan is
reported INCOMPLETE (reason `unverified_provider_behavior`): jobs are still
ingested and refreshed, but absence is never read as closure. The provider
docs do not state any of these guarantees, so shipping them as False is the
safe default, not an omission."""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.job_board import JobProvider


@dataclass(frozen=True)
class ProviderCapabilities:
    # A single response is the provider's entire listing (no hidden page
    # cap). Used by providers whose docs describe no pagination.
    single_response_complete: bool = False
    # The listing's declared `total` is the count of every job on the
    # board, so equality with the received entries proves completeness.
    total_field_verified: bool = False
    # Paging past the end returns an empty page (rather than an error or
    # a repeat), so an empty page proves the end of the list.
    end_of_list_by_empty_page: bool = False
    # An empty listing means "zero jobs", not "no such board".
    empty_listing_authoritative: bool = False
    # When an entry has no `id`, an id may be derived from its job URL.
    id_fallback_from_url: bool = False


CAPABILITIES: dict[JobProvider, ProviderCapabilities] = {
    JobProvider.GREENHOUSE: ProviderCapabilities(),
    JobProvider.LEVER: ProviderCapabilities(),
    JobProvider.ASHBY: ProviderCapabilities(),
    JobProvider.SMARTRECRUITERS: ProviderCapabilities(),
    JobProvider.WORKABLE: ProviderCapabilities(),
    JobProvider.RECRUITEE: ProviderCapabilities(),
    JobProvider.WORKDAY: ProviderCapabilities(),
    JobProvider.ICIMS: ProviderCapabilities(),
}
