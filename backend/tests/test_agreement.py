"""Normalization of field values for comparison (app/agreement.py) — offline."""

from app.agreement import norm_value, values_agree


def test_norm_value_list_sorted_normalized():
    """R6: list → sorted tuple of the normalized elements (order-insensitive)."""
    assert norm_value(["A", "B"]) == ("a", "b")
    assert norm_value(["B", "A"]) == norm_value(["A", "B"])
    assert norm_value([2, 1]) == (1.0, 2.0)  # integers already pass as float


def test_values_agree_lists_order_insensitive():
    assert values_agree(["A", "B"], ["B", "A"]) is True
    assert values_agree(["A"], ["A", "B"]) is False
    assert values_agree(["A"], "A") is False  # different shapes are never equal
