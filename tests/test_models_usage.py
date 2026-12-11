#!/usr/bin/env python3
"""
Unit tests for usage models in pymercury.api.models (base, electricity, gas)
"""

import pytest
from pymercury.api.models.base import (
    ServiceUsage,
    _extract_usage_arrays,
    _extract_usage_data,
    _emit_empty_usage_warning,
    _envelope_present,
)
from pymercury.api.models.electricity import ElectricityUsage
from pymercury.api.models.gas import GasUsage


class TestExtractUsageArrays:
    """Test the envelope-detection helper that scans for the usage arrays."""

    def test_canonical_usage_key(self):
        data = {"usage": [{"label": "actual", "data": [{"consumption": 1}]}]}
        assert _extract_usage_arrays(data) == data["usage"]

    def test_alternative_top_level_keys(self):
        # Mercury's gas response may use a different envelope key.
        for key in ("monthlyUsage", "hourlyUsage", "dailyUsage", "consumption", "usageData", "data"):
            data = {key: [{"consumption": 5, "date": "2026-01-01"}]}
            assert _extract_usage_arrays(data) == data[key], f"failed for key {key}"

    def test_nested_summary_usage(self):
        # Some endpoints nest usage under a summary key (like electricity_summary).
        data = {"monthlySummary": {"usage": [{"consumption": 7}]}}
        assert _extract_usage_arrays(data) == [{"consumption": 7}]

    def test_returns_empty_when_nothing_matches(self):
        assert _extract_usage_arrays({"unrelated": "stuff"}) == []
        assert _extract_usage_arrays({}) == []
        # Empty list under a known key still returns []
        assert _extract_usage_arrays({"usage": []}) == []

    def test_returns_empty_when_value_is_not_a_list(self):
        # Non-list value at envelope key should be skipped
        assert _extract_usage_arrays({"usage": "not a list"}) == []


class TestExtractUsageData:
    """Test the usage-points extraction across the three observed shapes."""

    def test_grouped_merges_actual_and_estimate(self):
        # Both groups are kept; each point is tagged with is_estimated
        # and read_type so callers can distinguish actuals from estimates.
        groups = [
            {"label": "estimate", "data": [{"consumption": 1, "date": "2026-02-01"}]},
            {"label": "actual", "data": [{"consumption": 10, "date": "2026-01-01"},
                                         {"consumption": 20, "date": "2026-03-01"}]},
        ]
        result = _extract_usage_data(groups)
        # Merged + sorted by date.
        assert [p["date"] for p in result] == ["2026-01-01", "2026-02-01", "2026-03-01"]
        assert [p["consumption"] for p in result] == [10, 1, 20]
        # Estimate point tagged.
        feb = next(p for p in result if p["date"] == "2026-02-01")
        assert feb["is_estimated"] is True
        assert feb["read_type"] == "estimate"
        # Actual points tagged is_estimated=False.
        for d in ("2026-01-01", "2026-03-01"):
            actual = next(p for p in result if p["date"] == d)
            assert actual["is_estimated"] is False
            assert actual["read_type"] == "actual"

    def test_grouped_unknown_labels_are_skipped(self):
        # Only actual/estimate/estimated (or unlabeled) groups are merged.
        # Labels like 'forecast'/'summary' carry totalizers or projections,
        # not per-period readings, so they're skipped to avoid polluting
        # the merged series with cumulative numbers.
        groups = [
            {"label": "estimate", "data": [{"consumption": 5, "date": "2026-01-01"}]},
            {"label": "forecast", "data": [{"consumption": 6, "date": "2026-02-01"}]},
            {"label": "summary",  "data": [{"consumption": 999, "date": "2026-03-01"}]},
        ]
        result = _extract_usage_data(groups)
        assert len(result) == 1
        assert result[0]["read_type"] == "estimate"
        assert result[0]["is_estimated"] is True

    def test_grouped_estimated_label_variant_also_recognized(self):
        # Mercury may use the past-tense 'estimated' instead of 'estimate'.
        groups = [
            {"label": "estimated", "data": [{"consumption": 5, "date": "2026-01-01"}]},
        ]
        result = _extract_usage_data(groups)
        assert len(result) == 1
        assert result[0]["is_estimated"] is True
        assert result[0]["read_type"] == "estimated"

    def test_flat_list_of_usage_points(self):
        # No label/data wrapper — just a list of usage points directly.
        flat = [
            {"date": "2026-01-01", "consumption": 5},
            {"date": "2026-01-02", "consumption": 7},
        ]
        assert _extract_usage_data(flat) == flat

    def test_empty_input(self):
        assert _extract_usage_data([]) == []

    def test_first_item_not_a_dict(self):
        # Non-dict first element triggers the final fallback (returns []).
        assert _extract_usage_data(["not a dict"]) == []

    def test_first_item_dict_with_data_key_is_a_group(self):
        # Heuristic: if first dict has 'data' as a list, treat as group.
        groups = [{"label": "actual", "data": [{"consumption": 99}]}]
        result = _extract_usage_data(groups)
        assert len(result) == 1
        assert result[0]["consumption"] == 99
        assert result[0]["is_estimated"] is False
        assert result[0]["read_type"] == "actual"

    def test_first_item_has_usage_keys_AND_data_list_treated_as_group(self):
        # Edge case: a group dict that ALSO has 'date' or 'consumption' on it
        # (some endpoints embed usage-point-like fields on the group). The
        # heuristic should still treat it as a group because it has a 'data' list.
        groups = [{"date": "2026-01-01", "data": [{"consumption": 42}]}]
        result = _extract_usage_data(groups)
        assert len(result) == 1
        assert result[0]["consumption"] == 42
        # No 'label' on the group → read_type is None, is_estimated stays False.
        assert result[0]["is_estimated"] is False
        assert result[0]["read_type"] is None

    def test_non_dict_points_inside_group_data_are_skipped(self):
        # A group's 'data' list may contain non-dict junk (defensive against
        # malformed payloads); those entries are skipped, valid points remain.
        groups = [
            {"label": "actual", "data": [
                {"consumption": 10, "date": "2026-01-01"},
                "garbage",
                None,
                {"consumption": 20, "date": "2026-01-02"},
            ]}
        ]
        result = _extract_usage_data(groups)
        assert [p["consumption"] for p in result] == [10, 20]


class TestRatePeriodGroups:
    """Time-of-use plans (Flex Rates): usage split into peak/off-peak groups.

    Before 1.1.6 these labels failed the actual/estimate allowlist, so the
    response parsed to zero points with no error (home-assistant-mercury-co-nz
    #35). The groups cover the same dates and must be SUMMED per date.
    """

    # Shape reported on a Flex Rates account (values from the report).
    FLEX_RESPONSE = {
        "serviceType": "Electricity",
        "usagePeriod": "Daily",
        "startDate": "2026-11-28T00:00:00+13:00",
        "endDate": "2026-11-29T00:00:00+13:00",
        "annotations": [],
        "averageTemperature": None,
        "usage": [
            {"label": "peak", "data": [
                {"date": "2026-11-28T00:00:00+13:00", "invoiceFrom": None, "invoiceTo": None,
                 "cost": 4.12, "consumption": 7.87, "freePower": False, "freePowerDays": None},
                {"date": "2026-11-29T00:00:00+13:00", "invoiceFrom": None, "invoiceTo": None,
                 "cost": 3.00, "consumption": 6.00, "freePower": False, "freePowerDays": None},
            ]},
            {"label": "off-peak", "data": [
                {"date": "2026-11-28T00:00:00+13:00", "invoiceFrom": None, "invoiceTo": None,
                 "cost": 4.61, "consumption": 13.98, "freePower": False, "freePowerDays": None},
                {"date": "2026-11-29T00:00:00+13:00", "invoiceFrom": None, "invoiceTo": None,
                 "cost": 2.00, "consumption": 10.00, "freePower": False, "freePowerDays": None},
            ]},
        ],
    }

    def test_flex_response_sums_peak_and_off_peak_per_date(self):
        usage = ElectricityUsage(self.FLEX_RESPONSE)
        assert usage.data_points == 2
        first, second = usage.daily_usage
        assert first["date"] == "2026-11-28T00:00:00+13:00"
        assert first["consumption"] == pytest.approx(21.85)
        assert first["cost"] == pytest.approx(8.73)
        assert second["consumption"] == pytest.approx(16.0)
        assert usage.total_usage == pytest.approx(37.85)
        assert usage.total_cost == pytest.approx(13.73)
        assert first["is_estimated"] is False
        assert first["read_type"] is None
        assert first["free_power"] is False

    def test_per_period_breakdown_is_kept(self):
        usage = ElectricityUsage(self.FLEX_RESPONSE)
        assert usage.usage_data[0]["rate_periods"] == {
            "peak": {"consumption": 7.87, "cost": 4.12},
            "off-peak": {"consumption": 13.98, "cost": 4.61},
        }

    def test_consumption_periods_has_one_entry_per_date(self):
        usage = ElectricityUsage(self.FLEX_RESPONSE)
        periods = usage.consumption_periods
        assert [p["consumption"] for p in periods] == [pytest.approx(21.85), pytest.approx(16.0)]

    @pytest.mark.parametrize("label", ["Peak", "OFF-PEAK", "off peak", "off_peak", "offpeak", " shoulder "])
    def test_label_variants_recognised(self, label):
        groups = [{"label": label, "data": [{"date": "2026-01-01", "consumption": 2, "cost": 1}]}]
        result = _extract_usage_data(groups)
        assert len(result) == 1
        assert result[0]["rate_periods"] == {label: {"consumption": 2, "cost": 1}}

    def test_dates_missing_from_one_group_are_kept(self):
        groups = [
            {"label": "peak", "data": [{"date": "2026-01-01", "consumption": 1, "cost": 0.5},
                                       {"date": "2026-01-02", "consumption": 2, "cost": 1}]},
            {"label": "off-peak", "data": [{"date": "2026-01-02", "consumption": 3, "cost": 1}]},
        ]
        result = _extract_usage_data(groups)
        assert [(p["date"], p["consumption"]) for p in result] == [
            ("2026-01-01", 1), ("2026-01-02", 5),
        ]

    def test_ignored_when_actual_groups_present(self):
        # A breakdown next to an actual total must never be added on top of
        # it. Accounts that already parse keep exactly their old output.
        groups = [
            {"label": "actual", "data": [{"date": "2026-01-01", "consumption": 10, "cost": 4}]},
            {"label": "peak", "data": [{"date": "2026-01-01", "consumption": 6, "cost": 3}]},
            {"label": "off-peak", "data": [{"date": "2026-01-01", "consumption": 4, "cost": 1}]},
        ]
        result = _extract_usage_data(groups)
        assert [p["consumption"] for p in result] == [10]
        assert "rate_periods" not in result[0]

    def test_unknown_labels_still_skipped_alongside_rate_groups(self):
        groups = [
            {"label": "summary", "data": [{"date": "2026-01-01", "consumption": 999}]},
            {"label": 7, "data": [{"date": "2026-01-01", "consumption": 888}]},
            {"label": "peak", "data": [{"date": "2026-01-01", "consumption": 1, "cost": 1}]},
        ]
        result = _extract_usage_data(groups)
        assert [p["consumption"] for p in result] == [1]

    def test_missing_values_stay_none_and_free_power_is_any(self):
        groups = [
            {"label": "peak", "data": [
                {"date": "2026-01-01", "consumption": None, "cost": None, "freePower": False},
                "junk",
            ]},
            {"label": "off-peak", "data": [
                {"date": "2026-01-01", "consumption": None, "cost": 1.5, "freePower": True},
            ]},
        ]
        (point,) = _extract_usage_data(groups)
        assert point["consumption"] is None
        assert point["cost"] == 1.5
        assert point["freePower"] is True

    def test_points_without_free_power_field_do_not_gain_one(self):
        groups = [{"label": "peak", "data": [{"date": "2026-01-01", "consumption": 1}]}]
        (point,) = _extract_usage_data(groups)
        assert "freePower" not in point

    def test_server_sent_estimate_flag_is_kept(self):
        groups = [
            {"label": "peak", "data": [{"date": "2026-01-01", "consumption": 1, "is_estimated": True}]},
            {"label": "off-peak", "data": [{"date": "2026-01-01", "consumption": 2}]},
        ]
        (point,) = _extract_usage_data(groups)
        assert point["is_estimated"] is True


class TestExtractUsageArraysNestedNonDict:
    """Cover the `if isinstance(nested, dict)` False branch in _extract_usage_arrays."""

    def test_nested_summary_key_is_not_a_dict(self):
        # data['monthlySummary'] is a string, not a dict — the inner check skips it.
        assert _extract_usage_arrays({"monthlySummary": "not a dict"}) == []

    def test_nested_summary_dict_with_empty_usage_continues_loop(self):
        # monthlySummary is a dict but its 'usage' is empty — loop continues
        # to next nested_key and ultimately returns [].
        assert _extract_usage_arrays({"monthlySummary": {"usage": []}}) == []


class TestEnvelopePresent:
    """Test the helper that distinguishes 'empty but recognized' from 'unrecognized'."""

    def test_top_level_envelope_key_present_even_if_empty(self):
        # 'usage' key with empty list — envelope IS recognized.
        assert _envelope_present({"usage": []}) is True
        # 'usage' key absent — not recognized.
        assert _envelope_present({"unrelated": 1}) is False

    def test_nested_summary_envelope_recognized(self):
        # monthlySummary is a dict with 'usage' inside — recognized even if empty.
        assert _envelope_present({"monthlySummary": {"usage": []}}) is True

    def test_nested_summary_without_usage_key_not_recognized(self):
        # monthlySummary present but lacks 'usage' inner — not recognized.
        assert _envelope_present({"monthlySummary": {"otherStuff": []}}) is False

    def test_non_dict_input_not_recognized(self):
        assert _envelope_present("not a dict") is False
        assert _envelope_present([1, 2, 3]) is False
        assert _envelope_present(None) is False


class TestServiceUsageWarningGating:
    """Test that the empty-usage warning fires only when truly unrecognized."""

    def test_warning_silent_when_envelope_present_but_empty(self, capsys):
        # Mercury returned the canonical envelope but no data points.
        # That's a normal "no readings in window" response — no warning.
        ServiceUsage({"usage": [], "serviceType": "Gas"})
        assert capsys.readouterr().err == ""

    def test_warning_fires_when_no_envelope_recognized(self, capsys):
        ServiceUsage({"completelyDifferentShape": "value"})
        assert "ServiceUsage parsed 0 usage points" in capsys.readouterr().err

    def test_warning_silent_for_subclass_construction(self, capsys):
        # GasUsage / ElectricityUsage construction shouldn't double-fire the
        # warning (avoids noise when get_gas_usage wraps ServiceUsage).
        from pymercury.api.models.gas import GasUsage
        GasUsage({"completelyDifferentShape": "value"})  # subclass — no warning
        assert capsys.readouterr().err == ""


class TestEmitEmptyUsageWarning:
    """Test the diagnostic warning emitted when no usage parses."""

    def test_warning_printed_to_stderr(self, capsys):
        _emit_empty_usage_warning({"foo": 1, "bar": 2})
        captured = capsys.readouterr()
        # Stdout is clean; stderr has the diag line.
        assert captured.out == ""
        assert "ServiceUsage parsed 0 usage points" in captured.err
        assert "['bar', 'foo']" in captured.err

    def test_warning_suppressed_by_env_var(self, capsys, monkeypatch):
        monkeypatch.setenv("MERCURY_NO_USAGE_DIAG", "1")
        _emit_empty_usage_warning({"foo": 1})
        assert capsys.readouterr().err == ""

    def test_warning_handles_non_dict(self, capsys):
        _emit_empty_usage_warning(["not a dict"])
        assert "list" in capsys.readouterr().err


class TestServiceUsage:
    """Test ServiceUsage base class"""

    def test_basic_initialization(self):
        """Test basic ServiceUsage initialization"""
        data = {
            'serviceType': 'Electricity',
            'usagePeriod': 'Daily',
            'startDate': '2025-01-01T00:00:00+12:00',
            'endDate': '2025-01-10T00:00:00+12:00',
            'usage': [
                {
                    'label': 'actual',
                    'data': [
                        {'date': '2025-01-01', 'consumption': 10.5, 'cost': 5.25},
                        {'date': '2025-01-02', 'consumption': 8.3, 'cost': 4.15},
                        {'date': '2025-01-03', 'consumption': 12.1, 'cost': 6.05}
                    ]
                }
            ]
        }

        usage = ServiceUsage(data)

        assert usage.service_type == 'Electricity'
        assert usage.usage_period == 'Daily'
        assert usage.start_date == '2025-01-01T00:00:00+12:00'
        assert usage.end_date == '2025-01-10T00:00:00+12:00'
        assert len(usage.usage_data) == 3
        assert usage.total_usage == 30.9  # 10.5 + 8.3 + 12.1
        assert usage.total_cost == 15.45   # 5.25 + 4.15 + 6.05
        assert usage.data_points == 3
        assert usage.max_daily_usage == 12.1
        assert usage.min_daily_usage == 8.3
        assert abs(usage.average_daily_usage - 10.3) < 0.01  # 30.9 / 3 (handle floating point precision)

    def test_multiple_usage_arrays(self):
        """Both actual and estimate groups are merged and tagged.

        Mercury's piped-gas series interleaves estimated months between
        actual meter reads (typical for non-smart gas meters in NZ).
        Dropping estimates would punch holes in the user's billed series.
        """
        data = {
            'serviceType': 'Gas',
            'usagePeriod': 'Monthly',
            'usage': [
                {
                    'label': 'estimate',
                    'data': [
                        {'date': '2026-02-26', 'consumption': 397.0, 'cost': 49.5}
                    ]
                },
                {
                    'label': 'actual',
                    'data': [
                        {'date': '2026-01-30', 'consumption': 350.0, 'cost': 45.0},
                        {'date': '2026-03-27', 'consumption': 460.0, 'cost': 60.0},
                    ]
                }
            ]
        }

        usage = ServiceUsage(data)

        # Merged + sorted chronologically.
        assert len(usage.usage_data) == 3
        assert [p['date'] for p in usage.usage_data] == [
            '2026-01-30', '2026-02-26', '2026-03-27'
        ]
        # Estimate tagged.
        feb = next(p for p in usage.usage_data if p['date'] == '2026-02-26')
        assert feb['is_estimated'] is True
        assert feb['read_type'] == 'estimate'
        assert feb['consumption'] == 397.0
        # Stats include both actual and estimate consumption.
        assert usage.total_usage == 350.0 + 397.0 + 460.0
        assert usage.total_cost == 45.0 + 49.5 + 60.0
        assert usage.max_daily_usage == 460.0
        assert usage.min_daily_usage == 350.0
        # daily_usage exposes the flag so downstream callers can render it.
        assert any(d['is_estimated'] for d in usage.daily_usage)
        assert sum(1 for d in usage.daily_usage if not d['is_estimated']) == 2
        assert len(usage.all_usage_arrays) == 2

    def test_no_actual_data(self):
        """When only 'estimate' is present, points are kept and tagged."""
        data = {
            'serviceType': 'Electricity',
            'usage': [
                {
                    'label': 'estimate',
                    'data': [
                        {'date': '2025-01-01', 'consumption': 5.0, 'cost': 2.5}
                    ]
                }
            ]
        }

        usage = ServiceUsage(data)

        assert len(usage.usage_data) == 1
        assert usage.usage_data[0]['consumption'] == 5.0
        assert usage.usage_data[0]['is_estimated'] is True
        assert usage.usage_data[0]['read_type'] == 'estimate'
        assert usage.total_usage == 5.0

    def test_empty_usage_data(self):
        """Test ServiceUsage with empty usage data"""
        data = {
            'serviceType': 'Gas',
            'usagePeriod': 'Daily',
            'usage': []
        }

        usage = ServiceUsage(data)

        assert usage.usage_data == []
        assert usage.total_usage == 0
        assert usage.total_cost == 0
        assert usage.data_points == 0
        assert usage.max_daily_usage == 0
        assert usage.min_daily_usage == 0
        assert usage.average_daily_usage == 0

    def test_temperature_data(self):
        """Test ServiceUsage with temperature data (electricity only)"""
        data = {
            'serviceType': 'Electricity',
            'usage': [
                {
                    'label': 'actual',
                    'data': [{'consumption': 10.0}]
                }
            ],
            'averageTemperature': {
                'data': [
                    {'temp': 15.5},
                    {'temp': 18.2},
                    {'temp': 16.8}
                ]
            }
        }

        usage = ServiceUsage(data)

        assert len(usage.temperature_data) == 3
        assert usage.average_temperature == 16.833333333333332  # (15.5 + 18.2 + 16.8) / 3

    def test_no_temperature_data(self):
        """Test ServiceUsage without temperature data"""
        data = {
            'serviceType': 'Gas',
            'usage': [
                {
                    'label': 'actual',
                    'data': [{'consumption': 10.0}]
                }
            ]
        }

        usage = ServiceUsage(data)

        assert usage.temperature_data == []
        assert usage.average_temperature is None

    def test_daily_usage_breakdown(self):
        """Test ServiceUsage daily usage breakdown"""
        data = {
            'usage': [
                {
                    'label': 'actual',
                    'data': [
                        {
                            'date': '2025-01-01',
                            'consumption': 10.0,
                            'cost': 5.0,
                            'freePower': 0.5,
                            'invoiceFrom': '2025-01-01',
                            'invoiceTo': '2025-01-02'
                        }
                    ]
                }
            ]
        }

        usage = ServiceUsage(data)

        assert len(usage.daily_usage) == 1
        daily = usage.daily_usage[0]
        assert daily['date'] == '2025-01-01'
        assert daily['consumption'] == 10.0
        assert daily['cost'] == 5.0
        assert daily['free_power'] == 0.5
        assert daily['invoice_from'] == '2025-01-01'
        assert daily['invoice_to'] == '2025-01-02'

    def test_legacy_fields(self):
        """Test ServiceUsage legacy field mapping"""
        data = {
            'serviceId': 'E123456',
            'accountId': 'A789012',
            'usagePeriod': 'Hourly',
            'startDate': '2025-01-01',
            'endDate': '2025-01-02',
            'usage': [
                {
                    'label': 'actual',
                    'data': [{'consumption': 1.0}, {'consumption': 2.0}]
                }
            ],
            'annotations': ['Note 1', 'Note 2']
        }

        usage = ServiceUsage(data)

        assert usage.service_id == 'E123456'
        assert usage.account_id == 'A789012'
        assert usage.interval == 'hourly'
        assert usage.period_start == '2025-01-01'
        assert usage.period_end == '2025-01-02'
        assert usage.days_in_period == 2
        assert usage.annotations == ['Note 1', 'Note 2']


class TestElectricityUsage:
    """Test ElectricityUsage inheritance"""

    def test_inheritance(self):
        """Test that ElectricityUsage inherits from ServiceUsage"""
        data = {
            'serviceType': 'Electricity',
            'usage': [
                {
                    'label': 'actual',
                    'data': [{'consumption': 10.0, 'cost': 5.0}]
                }
            ]
        }

        electricity = ElectricityUsage(data)

        # Should be instance of both classes
        assert isinstance(electricity, ElectricityUsage)
        assert isinstance(electricity, ServiceUsage)

        # Should have all ServiceUsage functionality
        assert electricity.total_usage == 10.0
        assert electricity.total_cost == 5.0
        assert electricity.service_type == 'Electricity'

    def test_electricity_specific_behavior(self):
        """Test electricity-specific behavior (if any)"""
        data = {
            'serviceType': 'Electricity',
            'usage': [
                {
                    'label': 'actual',
                    'data': [{'consumption': 15.5, 'cost': 7.75}]
                }
            ],
            'averageTemperature': {
                'data': [{'temp': 20.0}]
            }
        }

        electricity = ElectricityUsage(data)

        # Should handle temperature data (typical for electricity)
        assert electricity.average_temperature == 20.0


class TestGasUsage:
    """Test GasUsage inheritance"""

    def test_inheritance(self):
        """Test that GasUsage inherits from ServiceUsage"""
        data = {
            'serviceType': 'Gas',
            'usage': [
                {
                    'label': 'actual',
                    'data': [{'consumption': 324.0, 'cost': 91.08}]
                }
            ]
        }

        gas = GasUsage(data)

        # Should be instance of both classes
        assert isinstance(gas, GasUsage)
        assert isinstance(gas, ServiceUsage)

        # Should have all ServiceUsage functionality
        assert gas.total_usage == 324.0
        assert gas.total_cost == 91.08
        assert gas.service_type == 'Gas'

    def test_gas_specific_behavior(self):
        """Test gas-specific behavior"""
        data = {
            'serviceType': 'Gas',
            'usage': [
                {
                    'label': 'actual',
                    'data': [{'consumption': 100.0, 'cost': 50.0}]
                }
            ]
            # Note: No temperature data for gas
        }

        gas = GasUsage(data)

        # Gas typically doesn't have temperature data
        assert gas.average_temperature is None
        assert gas.temperature_data == []


class TestUsageComparison:
    """Test comparisons between different usage types"""

    def test_same_data_different_classes(self):
        """Test that same data produces same results across usage classes"""
        data = {
            'serviceType': 'TestService',
            'usage': [
                {
                    'label': 'actual',
                    'data': [
                        {'consumption': 10.0, 'cost': 5.0},
                        {'consumption': 20.0, 'cost': 10.0}
                    ]
                }
            ]
        }

        base_usage = ServiceUsage(data)
        electricity_usage = ElectricityUsage(data)
        gas_usage = GasUsage(data)

        # All should have same calculated values
        for usage in [base_usage, electricity_usage, gas_usage]:
            assert usage.total_usage == 30.0
            assert usage.total_cost == 15.0
            assert usage.data_points == 2
            assert usage.max_daily_usage == 20.0
            assert usage.min_daily_usage == 10.0
            assert usage.average_daily_usage == 15.0


class TestGasMonthlyB3Regression:
    """Regression test for the user-reported 158240 vs 460 anomaly.

    The original report (investigation-gas-bad-values-and-missing-estimates.md):
      - 2026-03-27 displayed as 158240 kWh in pymercury vs 460 kWh on the
        Mercury dashboard (~344x error).
      - 2026-02-26 (estimated, 397 kWh) missing from output entirely.
      - 2026-01-30 correct.

    Hypothesis B3 from the investigation: Mercury emits a third group
    (label='summary' or 'forecast') containing a year-to-date totalizer
    of 158240, and the SDK was either reading it as the only group or
    polluting the merged series.

    This test pins the user's specific values into a synthetic B3 shape
    and asserts the parser:
      1. Skips the summary/forecast totalizer group entirely.
      2. Merges actual + estimate groups, sorted by date.
      3. Tags estimated entries with is_estimated=True.
      4. Never produces 158240 in usage_data.
    """

    def test_summary_group_with_totalizer_is_skipped(self):
        """The B3 shape: actual + estimate + summary; summary is skipped."""
        data = {
            'serviceType': 'Gas',
            'usagePeriod': 'Monthly',
            'usage': [
                {
                    'label': 'actual',
                    'data': [
                        {'date': '2026-01-30', 'consumption': 350.0, 'cost': 45.0},
                        {'date': '2026-03-27', 'consumption': 460.0, 'cost': 60.0},
                    ],
                },
                {
                    'label': 'estimate',
                    'data': [
                        {'date': '2026-02-26', 'consumption': 397.0, 'cost': 49.5},
                    ],
                },
                {
                    'label': 'summary',
                    'data': [
                        # Year-to-date totalizer that previously polluted output.
                        {'date': '2026-03-27', 'consumption': 158240.0, 'cost': 0.0},
                    ],
                },
            ],
        }

        usage = GasUsage(data)

        # Summary group skipped → only 3 points (2 actual + 1 estimate).
        assert usage.data_points == 3
        consumptions = [p['consumption'] for p in usage.usage_data]
        assert 158240.0 not in consumptions, (
            "Summary group's totalizer must be skipped, not merged into usage_data"
        )

        # Merged + sorted by date.
        assert [p['date'] for p in usage.usage_data] == [
            '2026-01-30', '2026-02-26', '2026-03-27'
        ]

        # 27 March shows the real per-period delta, NOT the cumulative totalizer.
        mar = next(p for p in usage.daily_usage if p['date'] == '2026-03-27')
        assert mar['consumption'] == 460.0
        assert mar['is_estimated'] is False
        assert mar['read_type'] == 'actual'

        # 26 Feb estimate is preserved and tagged.
        feb = next(p for p in usage.daily_usage if p['date'] == '2026-02-26')
        assert feb['consumption'] == 397.0
        assert feb['is_estimated'] is True
        assert feb['read_type'] == 'estimate'

        # 30 Jan unchanged.
        jan = next(p for p in usage.daily_usage if p['date'] == '2026-01-30')
        assert jan['consumption'] == 350.0
        assert jan['is_estimated'] is False

        # Stats reconcile to actual + estimate ONLY (no totalizer pollution).
        assert usage.total_usage == 350.0 + 397.0 + 460.0
        assert usage.max_daily_usage == 460.0
        assert usage.min_daily_usage == 350.0

    def test_forecast_group_is_also_skipped(self):
        """Variant of B3 where the polluting label is 'forecast'."""
        data = {
            'usage': [
                {'label': 'actual', 'data': [
                    {'date': '2026-03-27', 'consumption': 460.0}
                ]},
                {'label': 'forecast', 'data': [
                    {'date': '2026-04-30', 'consumption': 999.0}
                ]},
            ]
        }
        usage = GasUsage(data)
        assert usage.data_points == 1
        assert usage.usage_data[0]['consumption'] == 460.0
        assert 999.0 not in [p['consumption'] for p in usage.usage_data]


class TestConsumptionPeriods:
    """Tests for ServiceUsage.consumption_periods — the collapsed-pair view.

    Mercury returns each billing period as two parallel entries: one in
    'estimate', one in 'actual', with one zero and one non-zero per pair.
    consumption_periods collapses the pair to one entry, preferring the
    non-zero value (preferring actual on ties). Downstream consumers (HA
    statistics, reporting tools) can iterate consumption_periods directly
    without bucketize-and-overwrite logic.

    Reference values pinned from the live API capture on 2026-04-28
    (sanitized) — see investigation-gas-164220-ha-recurrence.md.
    """

    @pytest.fixture
    def real_gas_monthly_response(self):
        # 10 billing periods × 2 groups = 20 entries.
        # Values match the user's actual account at the time of capture.
        return {
            'serviceType': 'Gas',
            'usagePeriod': 'Monthly',
            'usage': [
                {'label': 'estimate', 'data': [
                    {'date': '2025-07-01', 'invoiceFrom': '2025-06-14', 'invoiceTo': '2025-07-01', 'consumption': 0,   'cost': 0},
                    {'date': '2025-07-30', 'invoiceFrom': '2025-07-02', 'invoiceTo': '2025-07-30', 'consumption': 517, 'cost': 145.86},
                    {'date': '2025-08-29', 'invoiceFrom': '2025-07-31', 'invoiceTo': '2025-08-29', 'consumption': 0,   'cost': 0},
                    {'date': '2025-09-30', 'invoiceFrom': '2025-08-30', 'invoiceTo': '2025-09-30', 'consumption': 571, 'cost': 183.68},
                    {'date': '2025-10-30', 'invoiceFrom': '2025-10-01', 'invoiceTo': '2025-10-30', 'consumption': 0,   'cost': 0},
                    {'date': '2025-11-27', 'invoiceFrom': '2025-10-31', 'invoiceTo': '2025-11-27', 'consumption': 0,   'cost': 0},
                    {'date': '2025-12-27', 'invoiceFrom': '2025-11-28', 'invoiceTo': '2025-12-27', 'consumption': 493, 'cost': 165.11},
                    {'date': '2026-01-30', 'invoiceFrom': '2025-12-28', 'invoiceTo': '2026-01-30', 'consumption': 0,   'cost': 0},
                    {'date': '2026-02-26', 'invoiceFrom': '2026-01-31', 'invoiceTo': '2026-02-26', 'consumption': 397, 'cost': 139.20},
                    {'date': '2026-03-27', 'invoiceFrom': '2026-02-27', 'invoiceTo': '2026-03-27', 'consumption': 0,   'cost': 0},
                ]},
                {'label': 'actual', 'data': [
                    {'date': '2025-07-01', 'invoiceFrom': '2025-06-14', 'invoiceTo': '2025-07-01', 'consumption': 324, 'cost': 91.08},
                    {'date': '2025-07-30', 'invoiceFrom': '2025-07-02', 'invoiceTo': '2025-07-30', 'consumption': 0,   'cost': 0},
                    {'date': '2025-08-29', 'invoiceFrom': '2025-07-31', 'invoiceTo': '2025-08-29', 'consumption': 539, 'cost': 151.61},
                    {'date': '2025-09-30', 'invoiceFrom': '2025-08-30', 'invoiceTo': '2025-09-30', 'consumption': 0,   'cost': 0},
                    {'date': '2025-10-30', 'invoiceFrom': '2025-10-01', 'invoiceTo': '2025-10-30', 'consumption': 635, 'cost': 193.68},
                    {'date': '2025-11-27', 'invoiceFrom': '2025-10-31', 'invoiceTo': '2025-11-27', 'consumption': 463, 'cost': 154.67},
                    {'date': '2025-12-27', 'invoiceFrom': '2025-11-28', 'invoiceTo': '2025-12-27', 'consumption': 0,   'cost': 0},
                    {'date': '2026-01-30', 'invoiceFrom': '2025-12-28', 'invoiceTo': '2026-01-30', 'consumption': 443, 'cost': 163.84},
                    {'date': '2026-02-26', 'invoiceFrom': '2026-01-31', 'invoiceTo': '2026-02-26', 'consumption': 0,   'cost': 0},
                    {'date': '2026-03-27', 'invoiceFrom': '2026-02-27', 'invoiceTo': '2026-03-27', 'consumption': 460, 'cost': 156.28},
                ]},
            ],
        }

    def test_collapses_to_one_entry_per_period(self, real_gas_monthly_response):
        usage = GasUsage(real_gas_monthly_response)
        assert len(usage.daily_usage) == 20
        assert len(usage.consumption_periods) == 10

    def test_consumption_periods_sum_matches_total_usage(self, real_gas_monthly_response):
        # Iterating consumption_periods gives the SAME total without
        # double-counting or losing values to the pair-overwrite trap.
        usage = GasUsage(real_gas_monthly_response)
        period_sum = sum(p.get('consumption') or 0 for p in usage.consumption_periods)
        assert period_sum == usage.total_usage
        assert period_sum == 4842

    def test_estimated_periods_keep_real_value_and_tag(self, real_gas_monthly_response):
        # 26 Feb is the user's reported estimated month (397 kWh per Mercury
        # dashboard) — must NOT be overwritten by its actual=0 partner.
        usage = GasUsage(real_gas_monthly_response)
        feb = next(p for p in usage.consumption_periods if p['invoice_to'] == '2026-02-26')
        assert feb['consumption'] == 397
        assert feb['is_estimated'] is True
        assert feb['read_type'] == 'estimate'

    def test_actual_periods_pick_actual_over_zero_estimate(self, real_gas_monthly_response):
        # 27 Mar is the user's reported actual month (460 kWh per Mercury
        # dashboard) — must read the actual, not the estimate=0 partner.
        usage = GasUsage(real_gas_monthly_response)
        mar = next(p for p in usage.consumption_periods if p['invoice_to'] == '2026-03-27')
        assert mar['consumption'] == 460
        assert mar['is_estimated'] is False
        assert mar['read_type'] == 'actual'

    def test_chronological_order(self, real_gas_monthly_response):
        usage = GasUsage(real_gas_monthly_response)
        invoice_tos = [p['invoice_to'] for p in usage.consumption_periods]
        assert invoice_tos == sorted(invoice_tos)
        for d in ('2026-01-30', '2026-02-26', '2026-03-27'):
            assert d in invoice_tos

    def test_empty_usage_returns_empty_list(self):
        usage = ServiceUsage({'usage': []})
        assert usage.consumption_periods == []

    def test_actual_only_response_unchanged(self):
        # Electricity-style payload (only 'actual' group). consumption_periods
        # should produce entries 1:1 with daily_usage, all is_estimated=False.
        data = {
            'usage': [{'label': 'actual', 'data': [
                {'date': '2026-01-01', 'invoiceFrom': '2026-01-01', 'invoiceTo': '2026-01-01', 'consumption': 5, 'cost': 1},
                {'date': '2026-01-02', 'invoiceFrom': '2026-01-02', 'invoiceTo': '2026-01-02', 'consumption': 7, 'cost': 1.5},
            ]}]
        }
        usage = ServiceUsage(data)
        assert len(usage.consumption_periods) == 2
        assert [p['consumption'] for p in usage.consumption_periods] == [5, 7]
        assert all(not p['is_estimated'] for p in usage.consumption_periods)

    def test_tie_breaker_prefers_actual_over_estimate(self):
        # Both groups same non-zero value (Mercury correction scenario).
        # Convention: actual wins on ties.
        data = {
            'usage': [
                {'label': 'estimate', 'data': [{'date': '2026-01-01', 'invoiceTo': '2026-01-01', 'consumption': 100, 'cost': 30}]},
                {'label': 'actual',   'data': [{'date': '2026-01-01', 'invoiceTo': '2026-01-01', 'consumption': 100, 'cost': 30}]},
            ]
        }
        usage = ServiceUsage(data)
        assert len(usage.consumption_periods) == 1
        assert usage.consumption_periods[0]['is_estimated'] is False
        assert usage.consumption_periods[0]['read_type'] == 'actual'

    def test_picks_larger_non_zero_when_both_have_values(self):
        # Defensive: if Mercury sends both with different non-zero values
        # (a corrected/finalized read), pick the larger.
        data = {
            'usage': [
                {'label': 'estimate', 'data': [{'date': '2026-01-01', 'invoiceTo': '2026-01-01', 'consumption': 50, 'cost': 15}]},
                {'label': 'actual',   'data': [{'date': '2026-01-01', 'invoiceTo': '2026-01-01', 'consumption': 75, 'cost': 22}]},
            ]
        }
        usage = ServiceUsage(data)
        assert len(usage.consumption_periods) == 1
        assert usage.consumption_periods[0]['consumption'] == 75
        assert usage.consumption_periods[0]['is_estimated'] is False

    def test_all_zero_pair_keeps_actual(self):
        # Both estimate and actual are zero (the period had no real read at
        # capture time). Tie-breaker still picks actual.
        data = {
            'usage': [
                {'label': 'estimate', 'data': [{'date': '2026-01-01', 'invoiceTo': '2026-01-01', 'consumption': 0, 'cost': 0}]},
                {'label': 'actual',   'data': [{'date': '2026-01-01', 'invoiceTo': '2026-01-01', 'consumption': 0, 'cost': 0}]},
            ]
        }
        usage = ServiceUsage(data)
        assert len(usage.consumption_periods) == 1
        assert usage.consumption_periods[0]['is_estimated'] is False
        assert usage.consumption_periods[0]['read_type'] == 'actual'
