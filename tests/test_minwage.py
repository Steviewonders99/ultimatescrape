"""Minimum wage layer tests — the offline parts.

These pin the conversions and classifications that would silently produce a
wrong-but-plausible benchmark: a bad unit conversion looks exactly like a real
rate, and a mis-resolved locale benchmarks the wrong country.
"""

from __future__ import annotations

import json

import pytest

from ultimatescrape.sources.minwage import (
    _LOCAL_PATH,
    HOURS_PER_MONTH,
    NO_STATUTORY,
    MinWageClient,
    NeedsRegion,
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
    rows = most_local("USA", "Fresno", "California")
    assert [r["scope"] for r in rows] == ["state", "national"]
    # The fallback can understate the floor, so it says so.
    assert "Fresno" in rows[0]["caveat"] and "caveat" not in rows[1]


def test_most_local_city_without_region_brings_its_state():
    rows = most_local("USA", "Culver City", None)
    assert [r["region"] for r in rows] == ["Culver City", "California", "Federal floor"]
    assert "caveat" not in rows[0]


def test_most_local_strips_country_suffix():
    rows = most_local("USA", "Culver City, US", None)
    assert rows[0]["region"] == "Culver City" and rows[0]["rate"] == 16.9
    assert most_local("USA", "Culver City, CA, USA", None)[0]["region"] == "Culver City"


def test_most_local_expands_state_abbreviations():
    rows = most_local("US", "los angeles", "CA")
    assert [r["region"] for r in rows] == ["Los Angeles", "California", "Federal floor"]
    assert rows[0]["rate"] == 18.42
    assert most_local("USA", "Seattle", "WA")[0]["region"] == "Washington state"


def test_most_local_unknown_us_city_without_region_needs_region():
    with pytest.raises(NeedsRegion, match="needs region"):
        most_local("USA", "Fresno", None)
    with pytest.raises(NeedsRegion):
        most_local("USA", "Fresno, US", None)


def test_most_local_santa_monica_row():
    rows = most_local("USA", "Santa Monica", None)
    assert [r["region"] for r in rows][:2] == ["Santa Monica", "California"]
    sm = rows[0]
    assert (sm["rate"], sm["as_of"], sm["retrieved"]) == (18.47, "2026-07-01", "2026-12-02")
    assert sm["source"] == "https://www.santamonica.gov/minimum-wage" and "$18.47" in sm["quote"]


def test_unincorporated_la_county_matches_by_alias():
    rows = most_local("USA", "unincorporated LA County", "CA")
    assert rows[0]["scope"] == "county" and rows[0]["rate"] == 18.47
    assert rows[0]["source"].startswith("https://dcba.lacounty.gov/")


def test_nearby_higher_ordinances_never_become_culver_city_floor():
    rows = most_local("USA", "Culver City", "CA")
    assert [r["region"] for r in rows] == ["Culver City", "California", "Federal floor"]
    assert max(r["rate"] for r in rows) == 16.9
    note = rows[0]["nearby_higher_ordinances"]
    assert "Santa Monica" in note and "West Hollywood: not reachable" in note
    assert "never its floor" in note


def test_west_hollywood_unreachable_has_no_number():
    data = json.loads(_LOCAL_PATH.read_text())
    assert not [r for r in data["USA"] if r["region"] == "West Hollywood"]
    weho = [r for r in data["_not_reachable"] if r["region"] == "West Hollywood"]
    assert weho and "rate" not in weho[0] and "verify by hand" in weho[0]["status"]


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


# ── DP-111: all 50 states + DC, each read from its own labour-department page ─

_US_ALL = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN",
    "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH",
    "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT",
    "VT", "VA", "WA", "WV", "WI", "WY",
}


def _usa_states():
    data = json.loads(_LOCAL_PATH.read_text())
    rows = {r["abbr"]: r for r in data["USA"] if r.get("scope") == "state" and r.get("abbr")}
    unreachable = {e["abbr"]: e for e in data["_not_reachable"] if e.get("abbr")}
    return rows, unreachable


def test_every_state_and_dc_is_a_row_or_recorded_unreachable():
    rows, unreachable = _usa_states()
    assert set(rows) | set(unreachable) == _US_ALL
    assert not set(rows) & set(unreachable)


def test_state_rows_carry_quote_dates_and_source():
    rows, _ = _usa_states()
    for code, r in rows.items():
        assert r["source"].startswith("https://"), code
        assert r["quote"] and r["retrieved"] == "2026-12-02" and r["as_of"], code
        assert (r["unit"], r["currency"]) == ("hour", "USD")
        assert r["rate"] >= 7.25, code           # the federal floor is never undercut
        # the figure is in the page's own words (or the row says federal applies)
        assert f"{r['rate']:.2f}".rstrip("0").rstrip(".") in r["quote"].replace(",", "") or (
            "federal $7.25 applies" in r.get("note", "")
        ), code


def test_unreachable_states_have_no_number():
    _, unreachable = _usa_states()
    for code, e in unreachable.items():
        assert "rate" not in e and e["status"].startswith("not reachable, verify by hand"), code


def test_states_below_federal_say_federal_applies():
    rows, _ = _usa_states()
    for code in ("AL", "GA", "MS"):
        r = rows[code]
        assert r["rate"] == 7.25 and r["federal_applies"] is True
        assert "no state minimum" in r["note"] and "federal $7.25 applies" in r["note"]
        assert r["quote"] and r["source"].startswith("https://")


def test_unreachable_state_is_not_available_never_federal():
    rows = most_local("US", "Boston", "MA")
    assert len(rows) == 1
    ma = rows[0]
    assert ma["available"] is False and ma["rate"] is None
    assert ma["status"] == "not available: Massachusetts rate not verified (source unreachable)"
    assert not [r for r in rows if r.get("scope") == "national" or r.get("rate") == 7.25]


def test_unreachable_state_without_city_is_not_available():
    rows = most_local("USA", None, "Texas")
    assert [r["status"] for r in rows] == [
        "not available: Texas rate not verified (source unreachable)"
    ]


def test_follows_federal_state_returns_its_own_row_then_federal():
    rows = most_local("US", "Birmingham", "AL")
    assert [r["region"] for r in rows] == ["Alabama", "Federal floor"]
    assert rows[0]["federal_applies"] is True and rows[0]["rate"] == 7.25
    assert "no state minimum; federal $7.25 applies" in rows[0]["note"]


def test_chicago_il_gets_the_illinois_floor():
    rows = most_local("US", "Chicago", "IL")
    assert [r["region"] for r in rows] == ["Illinois", "Federal floor"]
    assert rows[0]["rate"] == 15.0 and "Chicago" in rows[0]["caveat"]


def test_more_local_rows_still_win():
    assert [r["region"] for r in most_local("US", "Culver City", "CA")][:2] == ["Culver City", "California"]
    assert most_local("US", "New York City", "NY")[0]["rate"] == 17.0
    assert most_local("US", "Buffalo", "NY")[0]["region"] == "New York"


def test_dc_and_washington_updated_to_2026():
    dc = most_local("US", None, "DC")[0]
    assert (dc["rate"], dc["as_of"]) == (18.4, "2026-07-01")
    wa = most_local("US", "Spokane", "WA")[0]
    assert (wa["region"], wa["rate"], wa["as_of"]) == ("Washington state", 17.13, "2026-01-01")


def test_state_abbreviation_matches_without_full_name():
    assert most_local("USA", None, "TX")[0]["region"] == "Texas"
    assert most_local("USA", None, "VA")[0]["region"] == "Virginia"
