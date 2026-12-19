"""Shared fixtures for live LSEG tests."""

import pytest

from lseg_toolkit.client import LsegEquityClient


@pytest.fixture(scope="class")
def lseg_client_class():
    """Share a session across the integration tests in one class."""
    with LsegEquityClient(auto_open=False) as client:
        yield client
