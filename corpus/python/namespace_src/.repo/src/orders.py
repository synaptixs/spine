from src.stock import Store, reserve_stock


def checkout(requested: int, available: int) -> int:
    return reserve_stock(requested, available)


def persist(store: Store, units: int) -> int:
    return store.save(units)
