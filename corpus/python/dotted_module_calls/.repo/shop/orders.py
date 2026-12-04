"""Calls written through the dotted path a plain `import a.b` binds."""

import os.path
import shop.api
import shop.billing.cards
import shop.stock


def checkout(n):
    return shop.stock.reserve(n)


def pay():
    shop.billing.cards.authorize()
    return shop.billing.charge()


def build():
    return shop.stock.Store()


def via_api(n):
    return shop.api.reserve(n)


def path():
    return os.path.join("a", "b")


def make():
    return shop.stock.Store.create(None)


def shadow(shop):
    return shop.stock.reserve(1)
