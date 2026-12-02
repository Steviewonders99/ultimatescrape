"""Minimum wage layer tests — the offline parts.

These pin the conversions and classifications that would silently produce a
wrong-but-plausible benchmark: a bad unit conversion looks exactly like a real
rate, and a mis-resolved locale benchmarks the wrong country.
"""

from __future__ import annotations

import json

from ultimatescrape.sources.minwage import (
    _LOCAL_PATH,
    HOURS_PER_MONTH,
    NO_STATUTORY,
    MinWageClient,
    local_rates,
    most_local,
    to_iso3,
)


def test_to_iso3_accepts_all_shapes():
    assert to_iso3("JPN") == "JPN"
    assert to_iso3("jp") == "JPN"
    assert to_iso3("ja-JP") == "JPN"
    assert to_iso3("zh_CN") == "CHN"
    assert to_iso3("en-GB") == "GBR"
    # Unknown codes pass through rather than guessing.
    assert to_iso3("XYZ") == "XYZ"


def test_hours_convention_matches_ilo():
    # ILO's own JPN 2024 row: hourly 1,055 JPY published as 182,726 monthly.
    assert round(1055 * HOURS_PER_MONTH) == 182726


def test_benchmark_math():
    rows = [{"iso3": "JPN", "hourly_usd": 7.5}]
    out = MinWageClient.benchmark(15.0, rows, minutes=30)
    assert out[0]["covers_minutes"] == 120
    assert out[0]["implied_hourly_usd"] == 30.0
    assert out[0]["vs_min_wage"] == 4.0
    # No hourly rate -> no derived fields, not a crash and not a zero.
    bare = MinWageClient.benchmark(15.0, [{"iso3": "ITA", "statutory": False}])
    assert "covers_minutes" not in bare[0]


def test_no_statutory_and_local_data_are_consistent():
    # Countries flagged as having no statutory minimum must not also carry
    # curated statutory rows.
    data = json.loads(_LOCAL_PATH.read_text())
    overlap = set(data) & set(NO_STATUTORY)
    assert not overlap, f"contradictory entries: {overlap}"


def test_local_rows_carry_provenance():
    data = json.loads(_LOCAL_PATH.read_text())
    for iso3, rows in data.items():
        if iso3.startswith("_"):
            continue
        for row in rows:
            for field in ("region", "rate", "unit", "currency", "as_of", "source"):
                assert row.get(field) not in (None, ""), f"{iso3}: {row.get('region')} missing {field}"
            assert row["unit"] in ("hour", "day", "month")


def test_local_rates_unknown_country_is_empty():
    assert local_rates("ZZZ") == []


# ── DP-111: most-local curated rows (city > state > national) ────────────────


def test_most_local_culver_city_first():
    rows = most_local("USA", "Culver City", "California")
    assert [r["scope"] for r in rows][:2] == ["city", "state"] and rows[0]["region"] == "Culver City"
    assert all(r["source"].startswith("https://") and r["as_of"] for r in rows)


def test_most_local_los_angeles_city_rate():
    rows = most_local("USA", "los angeles", "california")
    assert [r["scope"] for r in rows] == ["city", "state", "national"]
    la, ca, fed = rows
    assert (la["region"], la["rate"], la["as_of"]) == ("Los Angeles", 18.42, "2026-07-01")
    assert la["source"].startswith("https://wagesla.lacity.gov")
    assert (ca["region"], ca["rate"], ca["as_of"]) == ("California", 16.9, "2026-01-01")
    assert ca["source"].startswith("https://www.dir.ca.gov/")
    assert fed["region"] == "Federal floor"
    for r in rows:
        assert r["unit"] == "hour" and r["currency"] == "USD"


def test_culver_city_uses_the_state_rate():
    rows = most_local("USA", "Culver City", "California")
    assert rows[0]["rate"] == rows[1]["rate"] == 16.9
    assert rows[0]["as_of"] == "2026-01-01"


def test_california_row_is_2026_not_stale():
    ca = [r for r in local_rates("USA") if r["region"] == "California"]
    assert len(ca) == 1 and ca[0]["rate"] == 16.9 and ca[0]["as_of"] == "2026-01-01"


def test_most_local_unknown_city_falls_back_to_state_then_national():
    rows = most_local("USA", "Santa Monica", "California")
    assert [r["scope"] for r in rows] == ["state", "national"]
    # The fallback can understate the floor, so it says so.
    assert "Santa Monica" in rows[0]["caveat"] and "caveat" not in rows[1]


def test_most_local_city_without_region_brings_its_state():
    rows = most_local("USA", "Culver City", None)
    assert [r["region"] for r in rows] == ["Culver City", "California", "Federal floor"]
    assert "caveat" not in rows[0]


def test_most_local_no_place_no_region_is_national_only():
    assert [r["scope"] for r in most_local("USA", None, None)] == ["national"]


def test_most_local_does_not_mix_other_states_or_cities():
    rows = most_local("USA", "Los Angeles", "California")
    regions = {r["region"] for r in rows}
    assert not regions & {"New York City", "Washington state", "District of Columbia"}


def test_most_local_unknown_country_is_empty():
    assert most_local("ZZZ", "Anywhere", None) == []


def test_most_local_returns_copies():
    rows = most_local("USA", "Culver City", "California")
    rows[0]["rate"] = 0
    assert most_local("USA", "Culver City", "California")[0]["rate"] == 16.9
