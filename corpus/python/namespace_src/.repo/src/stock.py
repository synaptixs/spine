"""Stock levels. `src/` has no `__init__.py`: it is a namespace package."""


class Store:
    def save(self, units: int) -> int:
        return units


def reserve_stock(requested: int, available: int) -> int:
    return min(requested, available)
