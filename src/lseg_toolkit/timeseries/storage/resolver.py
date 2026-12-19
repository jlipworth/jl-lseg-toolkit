"""
Symbol resolution utilities for storage operations.

This module provides the SymbolResolver class for resolving symbols/RICs
to instrument IDs with in-memory caching.
"""

from __future__ import annotations

from typing import Any

import psycopg

from lseg_toolkit.exceptions import StorageError

from .queries import Queries


class SymbolResolver:
    """
    Resolves symbols/RICs to instrument IDs with caching.

    This class provides efficient symbol resolution by caching lookups
    in memory. Useful when performing batch operations on the same
    instruments.

    Example:
        >>> with get_connection() as conn:
        ...     resolver = SymbolResolver(conn)
        ...     id1 = resolver.resolve("TYc1")  # DB lookup
        ...     id2 = resolver.resolve("TYc1")  # Cache hit
    """

    def __init__(self, conn: psycopg.Connection[dict[str, Any]]):
        """
        Initialize resolver with database connection.

        Args:
            conn: PostgreSQL connection.
        """
        self.conn = conn
        self._cache: dict[str, int] = {}

    def resolve(self, symbol_or_ric: str) -> int:
        """
        Resolve symbol or RIC to instrument ID.

        Args:
            symbol_or_ric: Internal symbol or LSEG RIC.

        Returns:
            Instrument ID.

        Raises:
            StorageError: If symbol not found.
        """
        if symbol_or_ric in self._cache:
            return self._cache[symbol_or_ric]

        sql, params = Queries.get_instrument_id(symbol_or_ric)
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            result = cur.fetchone()

        if not result:
            raise StorageError(f"Unknown symbol/RIC: {symbol_or_ric}")

        instrument_id = result["id"]
        self._cache[symbol_or_ric] = instrument_id
        return instrument_id

    def resolve_many(self, symbols: list[str]) -> dict[str, int]:
        """
        Resolve multiple symbols to instrument IDs.

        Args:
            symbols: List of symbols or RICs.

        Returns:
            Dict mapping symbol -> instrument_id.

        Raises:
            StorageError: If any symbol not found.
        """
        missing = list(dict.fromkeys(s for s in symbols if s not in self._cache))
        self.preload(missing)
        for symbol in missing:
            if symbol not in self._cache:
                raise StorageError(f"Unknown symbol/RIC: {symbol}")
        return {symbol: self._cache[symbol] for symbol in symbols}

    def try_resolve(self, symbol_or_ric: str) -> int | None:
        """
        Try to resolve symbol, returning None if not found.

        Args:
            symbol_or_ric: Internal symbol or LSEG RIC.

        Returns:
            Instrument ID or None if not found.
        """
        try:
            return self.resolve(symbol_or_ric)
        except StorageError:
            return None

    def clear_cache(self) -> None:
        """Clear the resolution cache."""
        self._cache.clear()

    def preload(self, symbols: list[str] | None = None) -> int:
        """
        Preload cache with instruments.

        Args:
            symbols: Optional list of symbols to preload. If None, loads all.

        Returns:
            Number of instruments loaded.
        """
        if symbols == []:
            return 0
        with self.conn.cursor() as cur:
            query = "SELECT symbol, lseg_ric, id FROM instruments"
            if symbols is None:
                cur.execute(query + " ORDER BY id")
            else:
                cur.execute(
                    query + " WHERE symbol = ANY(%s) OR lseg_ric = ANY(%s) ORDER BY id",
                    [symbols, symbols],
                )
            rows = cur.fetchall()

        # Only cache requested aliases. Another instrument may own an alias
        # as its exact symbol outside this subset.
        requested = set(symbols) if symbols is not None else None
        for row in rows:
            ric = row.get("lseg_ric")
            if ric and (requested is None or ric in requested):
                self._cache.setdefault(ric, row["id"])
        for row in rows:
            self._cache[row["symbol"]] = row["id"]
        return len(rows)
