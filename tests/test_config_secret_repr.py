"""Settings must never leak secret field values through repr()/str().

Printing a Settings instance — directly, via an f-string, or incidentally
through pytest's assertion-rewriting on a failed comparison — must not expose
api_key or any other credential held on the dataclass. This covers every
field whose name contains key/token/secret/password (the project's own
"any proxy credentials" criterion), not just api_key.
"""

from __future__ import annotations

import dataclasses

from ultimatescrape.config import Settings

SENTINEL = "sk-or-test-SECRET"

_SECRET_FIELD_NAMEPARTS = ("key", "token", "secret", "password", "credential")


def _secret_field_names() -> list[str]:
    """Fields that plausibly hold a credential value.

    Matches the name heuristic (key/token/secret/password/credential) AND
    requires a ``str`` annotation, since a credential is always a string —
    this excludes counters like ``check_max_tokens`` (an int token budget,
    not a token) while still catching any future ``*_key``/``*_token``/
    ``*_secret``/proxy-credential string field without needing to name it.
    """
    return [
        f.name
        for f in dataclasses.fields(Settings)
        if any(part in f.name.lower() for part in _SECRET_FIELD_NAMEPARTS) and f.type == "str"
    ]


def test_settings_has_at_least_one_secret_field():
    # Guards against the field being renamed/removed without updating this test.
    assert "api_key" in _secret_field_names()


def test_repr_and_str_mask_every_secret_field():
    overrides = {name: SENTINEL for name in _secret_field_names()}
    settings = dataclasses.replace(Settings(), **overrides)

    assert SENTINEL not in repr(settings)
    assert SENTINEL not in str(settings)


def test_repr_does_not_leak_api_key_specifically():
    settings = dataclasses.replace(Settings(), api_key=SENTINEL)

    assert SENTINEL not in repr(settings)
    assert SENTINEL not in str(settings)


def test_equality_still_distinguishes_different_api_keys():
    a = dataclasses.replace(Settings(), api_key="key-one")
    b = dataclasses.replace(Settings(), api_key="key-two")
    c = dataclasses.replace(Settings(), api_key="key-one")

    assert a != b
    assert a == c


def test_hash_still_raises_because_fields_are_mutable_lists():
    # Settings is frozen but carries list[str] fields, so it was never
    # hashable; masking repr must not change that.
    settings = Settings()
    try:
        hash(settings)
    except TypeError:
        pass
    else:
        raise AssertionError("expected Settings() to remain unhashable")
