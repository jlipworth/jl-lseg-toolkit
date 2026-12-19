"""Session double for snapshot and historical extraction tests."""

from unittest.mock import patch

import pytest


@pytest.fixture
def bloomberg_session():
    with patch(
        "lseg_toolkit.bloomberg.connection.BloombergSession", autospec=True
    ) as factory:
        session = factory.return_value
        session.__enter__.return_value = session
        yield session
        session.__exit__.assert_called_once()
