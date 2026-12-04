"""The alias form, which always bound."""

import shop.stock as st


def alias_root():
    return st.reserve(1)
