"""
Session management for LSEG API.

Handles opening, closing, and context management for LSEG data sessions.
"""

import logging
import threading
import warnings

import lseg.data as rd

from ..exceptions import SessionError
from .config import load_app_key

logger = logging.getLogger(__name__)

# All toolkit session owners share LSEG's process-global default session.
SESSION_LOCK = threading.RLock()
_session_users = 0
_session_ready = False

# Suppress FutureWarnings from LSEG library about pandas replace() downcasting
# These warnings come from lseg.data._tools._dataframe.py:192 and are not in our control
warnings.filterwarnings(
    "ignore", category=FutureWarning, module="lseg.data._tools._dataframe"
)


class SessionManager:
    """
    Manages LSEG Data session lifecycle.

    Provides context manager support for automatic session cleanup.
    """

    def __init__(self, auto_open: bool = True):
        """
        Initialize session manager.

        Args:
            auto_open: Automatically open LSEG session (default: True)
        """
        self._session_opened = False
        self._context_depth = 0
        if auto_open:
            self.open_session()

    def open_session(self):
        """
        Open LSEG Data session.

        Automatically loads app key from config files (if present):
        1. .lseg-config.json (local project config)
        2. ~/.lseg/config.json (global user config)
        3. Falls back to LSEG default if no config found

        Requires LSEG Workspace Desktop to be running and authenticated.
        WSL2 users must have mirrored networking enabled (see docs/GETTING_STARTED.md).

        To create a config file with your app key, run:
            uv run lseg-setup
        """
        global _session_users, _session_ready
        with SESSION_LOCK:
            if not _session_ready:
                self._open_default_session()
                _session_ready = True
            if not self._session_opened:
                _session_users += 1
                self._session_opened = True

    @staticmethod
    def _open_default_session():
        """Open the SDK session while holding SESSION_LOCK."""
        try:
            # Load app key from config files (returns None if not found)
            app_key = load_app_key()

            # The SDK repeats throttled (429) requests for its other endpoints only.
            rd.get_config().set_param(
                "apis.data.datagrid.auto-retry", True, auto_create=True
            )

            session = rd.open_session(app_key=app_key) if app_key else rd.open_session()
            state = getattr(session, "open_state", None)
            if str(getattr(state, "name", state)).split(".")[-1].casefold() == "closed":
                raise SessionError("LSEG returned a closed session")

        except Exception as e:
            error_msg = (
                f"Failed to open LSEG session: {e}\n\n"
                "Possible solutions:\n"
                "1. Ensure LSEG Workspace Desktop is running and logged in\n"
                "2. Create an app key in LSEG Workspace and configure it:\n"
                "   Run: uv run lseg-setup\n"
                "3. On WSL2: Ensure mirrored networking is enabled (see docs/GETTING_STARTED.md)"
            )
            raise SessionError(error_msg) from e

    @staticmethod
    def _close_default_session():
        global _session_ready
        if _session_ready:
            _session_ready = False
            try:
                rd.close_session()
            except Exception as e:
                logger.warning(f"Error closing LSEG session: {e}")

    def reconnect(self) -> None:
        """Replace the default SDK session without releasing any owner's lease."""
        with SESSION_LOCK:
            self._close_default_session()
            self.open_session()

    def close_session(self):
        """Close LSEG Data session."""
        global _session_users
        with SESSION_LOCK:
            if not getattr(self, "_session_opened", False):
                return
            self._session_opened = False
            _session_users = max(0, _session_users - 1)
            if not _session_users:
                self._close_default_session()

    def __enter__(self):
        """Context manager entry."""
        with SESSION_LOCK:
            self.open_session()
            self._context_depth += 1
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        with SESSION_LOCK:
            self._context_depth -= 1
            if not self._context_depth:
                self.close_session()

    def __del__(self):
        """Cleanup on deletion."""
        self.close_session()

    @property
    def is_open(self) -> bool:
        """Check if session is currently open."""
        with SESSION_LOCK:
            return self._session_opened and _session_ready
