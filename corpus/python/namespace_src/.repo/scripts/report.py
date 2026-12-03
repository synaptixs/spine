"""`src.helpers` names no file under `src/`; only another distribution's `src` could supply it."""

from src.helpers import audit, reserve_stock


def run():
    audit(5, 3)
    return reserve_stock(5, 3)
