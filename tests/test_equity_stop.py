import pytest

from trenddeck.setups.risk import equity_stop_check


def test_reference_is_not_a_position():
    report = {"asset_type": "CS", "close": 100, "invalidation_level": 91}
    check = equity_stop_check(report)
    assert check["status"] == "reference_only"
    assert check["close_at_or_below_stop"] is None
    assert check["structure_within_limit"] is False
    assert check["stop_price"] == 92


def test_entry_and_repair_boundary():
    report = {"asset_type": "ADRC", "close": 92}
    assert equity_stop_check(report, 100)["close_at_or_below_stop"] is True
    report.update(close=100, pullback={"base_role": "active", "support_distance": 0.08})
    assert equity_stop_check(report, 100)["structure_within_limit"] is True
    report["pullback"]["base_role"] = "historical_attempt"
    assert equity_stop_check(report, 100)["structure_within_limit"] is None
    with pytest.raises(ValueError):
        equity_stop_check(report, 0)


def test_no_stock_stop_for_index_etfs_or_unknown_assets():
    assert equity_stop_check({"asset_type": "ETF", "close": 90}, 100) == {"status": "not_applicable"}
    assert equity_stop_check({"close": 90}, 100) == {"status": "unknown_asset"}
