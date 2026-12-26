import pytest

from tests.industry_explore import core_seed


@pytest.fixture
async def stored_industries(db_session):
    await core_seed.store(db_session)
