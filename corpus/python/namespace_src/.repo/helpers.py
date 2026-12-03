"""A root-level module, outside `src/`: `src.helpers` is not this file."""

from stock import reserve_stock


def audit(requested, available):
    return reserve_stock(requested, available)
