"""A later import rebinds `shop`, so `shop.stock` is no longer the module."""

import shop.stock
from lib import shop


def rebound():
    return shop.stock.reserve(1)
