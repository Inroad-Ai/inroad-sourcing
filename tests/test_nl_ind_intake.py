"""NL IND sponsor register intake. No real network."""

from __future__ import annotations

import httpx
import pytest

from app.discovery import nl_ind_register
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.jobs import worker
from app.jobs.nl_ind_intake import POLICY
from app.net.fetcher import SafeFetcher
from app.services import nl_ind_intake
from tests.mock_transport import StreamingMockTransport, streaming_response

_PAGE = (
    "<html><body><table><thead><tr><th scope='col'>Organisation</th>"
    "<th scope='col'>KVK (Chamber of Commerce) number</th></tr></thead><tbody>"
    "<tr><th scope='row'>Acme &amp; Sons B.V.</th><td>16051874</td></tr>"
    "<tr><th scope='row'>  Beta   Labs  B.V.</th><td>82701695</td></tr>"
    "<tr><th scope='row'>Beta Labs Holding</th><td>82701695</td></tr>"
    "<tr><th scope='row'>No Number B.V.</th><td></td></tr>"
    "</tbody></table></body></html>"
)


class _Store:
    def __init__(self) -> None:
        self.batches: list[list[RegisterEntry]] = []

    async def __call__(self, entries: list[RegisterEntry]) -> int:
        self.batches.append(entries)
        return len(entries)


def _fetcher(handler) -> SafeFetcher:
    return SafeFetcher(POLICY, transport=StreamingMockTransport(handler))


def test_parse_decodes_names_and_dedupes_by_kvk():
    sponsors = nl_ind_register.parse_sponsor_list(_PAGE)
    assert [(s.name, s.kvk_number) for s in sponsors] == [
        ("Acme & Sons B.V.", "16051874"),
        ("Beta Labs B.V.", "82701695"),
    ]


def test_parse_rejects_a_page_without_the_table():
    with pytest.raises(nl_ind_register.IndParseError):
        nl_ind_register.parse_sponsor_list("<html><body>blocked</body></html>")


@pytest.mark.asyncio
async def test_intake_stores_leads_keyed_by_kvk():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return streaming_response(
            200, content=_PAGE.encode(), headers={"content-type": "text/html"}
        )

    store = _Store()
    fetcher = _fetcher(handler)
    outcome = await nl_ind_intake.run(fetcher=fetcher, policy=POLICY, store=store)
    await fetcher.aclose()
    assert len(seen) == 1 and seen[0].url.host == nl_ind_register.IND_HOST
    assert (outcome.found, outcome.stored, outcome.failed) == (2, 2, 0)
    first = store.batches[0][0]
    assert first.source == RegisterSource.NL_IND
    assert (first.external_id, first.country) == ("16051874", "NL")


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body", [(403, b"denied"), (200, b"<html>no table</html>")])
async def test_intake_fails_quietly_on_bad_page(status, body):
    def handler(request: httpx.Request) -> httpx.Response:
        return streaming_response(status, content=body, headers={"content-type": "text/html"})

    store = _Store()
    fetcher = _fetcher(handler)
    outcome = await nl_ind_intake.run(fetcher=fetcher, policy=POLICY, store=store)
    await fetcher.aclose()
    assert outcome.failed == 1 and not store.batches


def test_cron_is_registered_with_a_fixed_job_id():
    assert "nl-ind-intake" in {c.job_id for c in worker.WorkerSettings.cron_jobs}
