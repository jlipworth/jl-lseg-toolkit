import argparse
from unittest.mock import Mock

import pytest

from bloomberg_scripts._legacy import legacy_surface_message
from lseg_toolkit.bloomberg.cli import create_parser, main, parse_date
from lseg_toolkit.bloomberg.connection import BloombergError, format_bloomberg_error
from lseg_toolkit.exceptions import ConfigurationError


def test_parse_date():
    result = parse_date("2026-03-24")
    assert result.isoformat() == "2026-03-24"


def test_parse_date_rejects_invalid_format():
    with pytest.raises(argparse.ArgumentTypeError):
        parse_date("03/24/2026")


@pytest.mark.parametrize("command", ["jgb", "fx-atm-vol"])
def test_historical_requires_start_date(command):
    with pytest.raises(SystemExit, match="--start-date is required with --historical"):
        main([command, "--historical"])


def test_cli_supports_only_jgb_and_fx_atm_vol():
    parser = create_parser()
    choices = parser._subparsers._group_actions[0].choices

    assert set(choices.keys()) == {"jgb", "fx-atm-vol"}


@pytest.mark.parametrize(
    ("command", "extractor", "error", "exit_code", "category", "hint"),
    [
        (
            "jgb",
            "extract_jgb_snapshot",
            ConfigurationError("Install with uv sync --group bloomberg"),
            2,
            "configuration",
            "uv sync --group bloomberg",
        ),
        (
            "fx-atm-vol",
            "extract_fx_atm_vol_snapshot",
            BloombergError(
                format_bloomberg_error("Failed to start Bloomberg session.")
            ),
            1,
            "runtime",
            "nc -z localhost 8194",
        ),
    ],
)
def test_main_reports_error(
    monkeypatch, capsys, command, extractor, error, exit_code, category, hint
):
    monkeypatch.setattr(
        f"lseg_toolkit.bloomberg.cli.{extractor}", Mock(side_effect=error)
    )
    assert main([command]) == exit_code
    stderr = capsys.readouterr().err
    assert f"Bloomberg {category} error:" in stderr
    assert hint in stderr


@pytest.mark.parametrize(
    ("command", "extractor"),
    [("jgb", "extract_jgb_snapshot"), ("fx-atm-vol", "extract_fx_atm_vol_snapshot")],
)
def test_cli_handles_partial_provider_failures(
    monkeypatch, capsys, command, extractor, tmp_path
):
    import pandas as pd

    df = pd.DataFrame({"ticker": ["A"]})
    df.attrs["security_errors"] = {"B": "denied"}
    monkeypatch.setattr(f"lseg_toolkit.bloomberg.cli.{extractor}", lambda **kwargs: df)
    output = tmp_path / "partial.csv"
    assert main([command, "--output", str(output)]) == 1
    assert "denied" in capsys.readouterr().err
    assert output.read_text().splitlines() == ["ticker", "A"]
    df.attrs.clear()
    assert main([command]) == 0


def test_legacy_surface_message_points_to_supported_cli():
    message = legacy_surface_message(
        "bloomberg_scripts.jgb_yields",
        replacement="bbg-extract jgb",
        note="This path is retained for archaeology.",
    )

    assert "legacy/research Bloomberg path" in message
    assert "bbg-extract jgb" in message
    assert "docs/instruments/BLOOMBERG.md" in message
