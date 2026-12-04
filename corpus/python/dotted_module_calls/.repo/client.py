"""`as` names the binding, not what is imported: the submodule is set on the package all the same."""

import shop
import shop.billing.cards as cards_mod


def aliased():
    return shop.billing.cards.authorize()


def unknowable():
    return shop.stock.reserve(1)
