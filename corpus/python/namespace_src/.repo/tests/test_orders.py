from src.orders import checkout


def test_checkout_caps_at_available() -> None:
    assert checkout(5, 3) == 3
