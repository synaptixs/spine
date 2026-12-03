from src.shop.pricing import price


def quote(units: int) -> int:
    return price(units)
