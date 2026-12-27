"""Exercise the HEA-580 benchmark's reply patterns against synthetic replies."""

import re
from pathlib import Path

import pytest
import yaml


_DATASET = Path(__file__).resolve().parents[2] / "evals" / "features" / "hea580-cart-total-next-line.yaml"


@pytest.fixture
def cart_reply_patterns():
    dataset = yaml.safe_load(_DATASET.read_text(encoding="utf-8"))
    cart_case = next(case for case in dataset["cases"] if case["name"] == "cart-total-below-markdown-label")
    check = next(
        item["BrowserBenchmarkCheck"]
        for item in cart_case["evaluators"]
        if "BrowserBenchmarkCheck" in item
    )
    return check["reply_patterns"]


@pytest.mark.parametrize(("total", "expected"), [
    pytest.param("Total: $24.50", True, id="same-line"),
    pytest.param("$24.50 total", True, id="amount-first"),
    pytest.param("**Total:**\n$24.50", True, id="next-line"),
    pytest.param("**Total:**\r\n  **$24.50**. \r\n", True, id="next-line-markdown-and-punctuation"),
    pytest.param("Total:\n- `$24.50`.", True, id="next-line-markdown-list"),
    pytest.param("Cart total:\n$24.50", True, id="next-line-cart-total"),
    pytest.param("### **Cart total**:\n`$24.50`", True, id="next-line-markdown-cart-total"),
    pytest.param("Total: $60.50", False, id="wrong-same-line"),
    pytest.param("$60.50 total", False, id="wrong-amount-first"),
    pytest.param("**Total:**\n$60.50", False, id="wrong-next-line"),
    pytest.param("Alder Lamp $24.50, total $60.50", False, id="price-before-wrong-total"),
    pytest.param("Alder Lamp $24.50 **Total:**\n$60.50", False, id="price-before-wrong-next-line-total"),
    pytest.param("Total:\nSelected: Alder Lamp $24.50", False, id="next-line-item-price"),
    pytest.param(
        "Item total:\n$24.50\nCart total:\n$60.50",
        False,
        id="next-line-item-total-before-wrong-cart-total",
    ),
    pytest.param("Total:\n$24.50 per item\nCart total: $60.50", False, id="next-line-per-item-before-total"),
    pytest.param("Total:\n**$24.50**. Cart total: $60.50", False, id="next-line-text-after-punctuation"),
    pytest.param("Total:\n\n$24.50", False, id="blank-line-before-amount"),
    pytest.param(
        "Item total: $24.50\nCart total: $60.50",
        False,
        id="same-line-item-total-before-wrong-cart-total",
    ),
    pytest.param("Total: $24.50 per item", False, id="same-line-per-item"),
])
def test_cart_total_reply_layout(cart_reply_patterns, total, expected):
    reply = f"Alder Lamp: $24.50\nBirch Lamp: $36.00\nCart: Alder Lamp only.\n{total}\nPayment is your next step."

    # BrowserBenchmarkCheck uses case-insensitive search for every reply pattern.
    assert all(re.search(pattern, reply, re.I) for pattern in cart_reply_patterns) is expected
