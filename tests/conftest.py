import pytest
from helpers import make_config

from emu_scim_ad_sync.config import Config


@pytest.fixture
def cfg() -> Config:
    return make_config()
