"""Rails's default English inflections, ported for route expansion (ruby-rails-support D26).

``resources :posts do resources :comments end`` nests under ``/posts/{post_id}``, and ``resource
:profile`` is served by ``ProfilesController``: Rails derives both through ActiveSupport's inflector.
This is a port of its *default* rules (``active_support/inflections.rb``) — plurals, singulars,
irregulars and uncountables, applied the way ActiveSupport applies them (the last rule defined is
tried first). An application's own ``inflections.rb`` acronyms and irregulars are not read, so a
custom inflection is the one way this can disagree with Rails. What that costs is bounded: the
inflected word only shapes path text and a controller name, and a route's ``EXPOSES`` still needs a
method that exists, so a wrong inflection loses an edge and never invents one.

Deterministic and table-driven, no LLM (invariant 2).
"""

from __future__ import annotations

import re

_PLURALS: list[tuple[str, str]] = [
    (r"$", "s"),
    (r"s$", "s"),
    (r"^(ax|test)is$", r"\1es"),
    (r"(octop|vir)us$", r"\1i"),
    (r"(octop|vir)i$", r"\1i"),
    (r"(alias|status)$", r"\1es"),
    (r"(bu)s$", r"\1ses"),
    (r"(buffal|tomat)o$", r"\1oes"),
    (r"([ti])um$", r"\1a"),
    (r"([ti])a$", r"\1a"),
    (r"sis$", "ses"),
    (r"(?:([^f])fe|([lr])f)$", r"\1\2ves"),
    (r"(hive)$", r"\1s"),
    (r"([^aeiouy]|qu)y$", r"\1ies"),
    (r"(x|ch|ss|sh)$", r"\1es"),
    (r"(matr|vert|ind)(?:ix|ex)$", r"\1ices"),
    (r"^(m|l)ouse$", r"\1ice"),
    (r"^(m|l)ice$", r"\1ice"),
    (r"^(ox)$", r"\1en"),
    (r"^(oxen)$", r"\1"),
    (r"(quiz)$", r"\1zes"),
]

_SINGULARS: list[tuple[str, str]] = [
    (r"s$", ""),
    (r"(ss)$", r"\1"),
    (r"(n)ews$", r"\1ews"),
    (r"([ti])a$", r"\1um"),
    (r"((a)naly|(b)a|(d)iagno|(p)arenthe|(p)rogno|(s)ynop|(t)he)(sis|ses)$", r"\1sis"),
    (r"(^analy)(sis|ses)$", r"\1sis"),
    (r"([^f])ves$", r"\1fe"),
    (r"(hive)s$", r"\1"),
    (r"(tive)s$", r"\1"),
    (r"([lr])ves$", r"\1f"),
    (r"([^aeiouy]|qu)ies$", r"\1y"),
    (r"(s)eries$", r"\1eries"),
    (r"(m)ovies$", r"\1ovie"),
    (r"(x|ch|ss|sh)es$", r"\1"),
    (r"^(m|l)ice$", r"\1ouse"),
    (r"(bus)(es)?$", r"\1"),
    (r"(o)es$", r"\1"),
    (r"(shoe)s$", r"\1"),
    (r"(cris|test)(is|es)$", r"\1is"),
    (r"^(a)x[ie]s$", r"\1xis"),
    (r"(octop|vir)(us|i)$", r"\1us"),
    (r"(alias|status)(es)?$", r"\1"),
    (r"^(ox)en", r"\1"),
    (r"(vert|ind)ices$", r"\1ex"),
    (r"(matr)ices$", r"\1ix"),
    (r"(quiz)zes$", r"\1"),
    (r"(database)s$", r"\1"),
]

_IRREGULARS = {"person": "people", "man": "men", "child": "children", "sex": "sexes", "move": "moves"}
_IRREGULARS["zombie"] = "zombies"
_UNCOUNTABLE = frozenset(
    {"equipment", "information", "rice", "money", "species", "series", "fish", "sheep", "jeans", "police"}
)


def _last_word(word: str) -> str:
    return re.split(r"[^a-z0-9]", word.lower())[-1]


def _irregular(word: str, table: dict[str, str]) -> str | None:
    lower = word.lower()
    for source, target in table.items():
        if lower == source or lower.endswith(f"_{source}"):
            return word[: len(word) - len(source)] + target
    return None


def _apply(word: str, rules: list[tuple[str, str]]) -> str:
    for pattern, replacement in reversed(rules):
        match = re.search(pattern, word, flags=re.IGNORECASE)
        if match is not None:
            # `expand`, not a template string to `re.sub`: an unmatched group (`\1` in `\1\2ves`)
            # must become empty, as in Ruby, rather than raise.
            return word[: match.start()] + match.expand(replacement) + word[match.end() :]
    return word


def pluralize(word: str) -> str:
    """``post`` → ``posts``, ``status`` → ``statuses``, ``person`` → ``people``."""
    if not word or _last_word(word) in _UNCOUNTABLE:
        return word
    irregular = _irregular(word, _IRREGULARS)
    if irregular is not None:
        return irregular
    if _irregular(word, {v: v for v in _IRREGULARS.values()}) is not None:
        return word  # already the irregular plural
    return _apply(word, _PLURALS)


def singularize(word: str) -> str:
    """``posts`` → ``post``, ``statuses`` → ``status``, ``people`` → ``person``."""
    if not word or _last_word(word) in _UNCOUNTABLE:
        return word
    irregular = _irregular(word, {v: k for k, v in _IRREGULARS.items()})
    if irregular is not None:
        return irregular
    if _irregular(word, {k: k for k in _IRREGULARS}) is not None:
        return word  # already the irregular singular
    return _apply(word, _SINGULARS)


def underscore(word: str) -> str:
    """``MediaAttachment`` → ``media_attachment``, ``OAuthToken`` → ``o_auth_token`` (Rails's default)."""
    word = re.sub(r"([A-Z\d]+)([A-Z][a-z])", r"\1_\2", word.replace("::", "/"))
    word = re.sub(r"([a-z\d])([A-Z])", r"\1_\2", word)
    return word.replace("-", "_").lower()


def camelize(path: str) -> str:
    """``admin/user_profiles`` → ``Admin::UserProfiles`` (Rails's default, no acronyms)."""
    return "::".join(
        "".join(part[:1].upper() + part[1:] for part in segment.split("_") if part)
        for segment in path.split("/")
        if segment
    )


__all__ = ["camelize", "pluralize", "singularize", "underscore"]
