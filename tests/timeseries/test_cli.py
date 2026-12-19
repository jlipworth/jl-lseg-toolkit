"""
Unit tests for the CLI module.

Tests date parsing, argument handling, and help output.
These tests don't require LSEG Workspace.
"""

import argparse
from datetime import date
from unittest.mock import patch

import pytest

from lseg_toolkit.timeseries.cli import list_instruments, parse_date


@pytest.mark.parametrize(
    "expected",
    [
        date(2024, 1, 15),
        date(2024, 1, 31),
        date(2024, 2, 29),
        date(2024, 1, 1),
        date(2024, 12, 31),
    ],
)
def test_valid_date(expected):
    assert parse_date(expected.isoformat()) == expected


@pytest.mark.parametrize(
    "value",
    ["01-15-2024", "01/15/2024", "20240115", "2024-13-01", "2024-02-30", "", "   "],
)
def test_invalid_date(value):
    with pytest.raises(
        argparse.ArgumentTypeError, match="Invalid date format.*YYYY-MM-DD"
    ):
        parse_date(value)


@pytest.mark.parametrize(
    "section,examples",
    [
        ("BOND FUTURES", ["ZN", "ZB", "10-Year T-Note"]),
        ("FX SPOT", ["EURUSD", "USDJPY"]),
        ("OIS CURVE", []),
        ("TREASURY YIELDS", []),
        ("Examples:", ["lseg-extract"]),
    ],
)
def test_list_instruments(capsys, section, examples):
    list_instruments()
    output = capsys.readouterr().out
    assert section in output
    for example in examples:
        assert example in output


@pytest.mark.parametrize(
    "args",
    [
        ["--roll-method", "expiry"],
        ["--roll-method", "fixed-days"],
        ["--roll-method", "first-notice"],
        ["--interval", "hourly"],
    ],
)
def test_unsupported_custom_roll_fails_during_parsing(args):
    from lseg_toolkit.timeseries.cli import main

    with (
        patch("sys.argv", ["lseg-extract", "ZN", "--continuous", *args]),
        patch("lseg_toolkit.timeseries.cli.TimeSeriesExtractionPipeline") as pipeline,
        pytest.raises(SystemExit) as exit_info,
    ):
        main()
    assert exit_info.value.code == 2
    pipeline.assert_not_called()


def test_deprecated_roll_days_accepted_for_volume(capsys):
    from lseg_toolkit.timeseries.cli import main
    from lseg_toolkit.timeseries.enums import RollMethod

    with (
        patch(
            "sys.argv",
            [
                "lseg-extract",
                "ZN",
                "--continuous",
                "--roll-method",
                "volume",
                "--roll-days",
                "5",
            ],
        ),
        patch("lseg_toolkit.timeseries.cli.TimeSeriesExtractionPipeline") as pipeline,
    ):
        pipeline.return_value.run.return_value.failure_count = 0
        main()
    config = pipeline.call_args.args[0]
    assert config.continuous and config.roll_method == RollMethod.VOLUME_SWITCH
    assert "--roll-days is deprecated" in capsys.readouterr().err
