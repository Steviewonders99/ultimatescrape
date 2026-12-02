"""Occupation wage clients (DP-111): BLS OEWS, Eurostat SES, ILOSTAT.

Every test runs against recorded fixtures through an httpx MockTransport; no
test touches the network. Fixtures marked LIVE were recorded on 2026-12-02 with
one small request per source; the top-coded and REQUEST_NOT_PROCESSED ones are
synthesized from the live response shape (see each file's ``_fixture`` key).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx
import pytest

from ultimatescrape.sources.occwage import (
    EURO_AREA,
    ILO_MEAN_HOURLY,
    ILO_MEDIAN_HOURLY,
    OEWS_DATATYPES,
    SES_DATASET,
    OccWage,
    OccWageClient,
    OccWageError,
    isco_major,
    metro_area_code,
    oews_series_id,
    state_area_code,
)

FIX = Path(__file__).parent / "fixtures" / "occwage"
TODAY = "2026-12-02"


def _client(fixture: str, seen: list[httpx.Request] | None = None, **kw) -> OccWageClient:
    """A client whose every request is answered from one or more fixtures.

    ``fixture`` may be a single file, or ``"median.csv|mean.csv"`` to answer
    ILOSTAT's median and mean dataflows from separate recordings.
    """
    files = fixture.split("|")

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        name = files[0]
        if len(files) > 1 and ILO_MEAN_HOURLY in str(request.url):
            name = files[1]
        body = (FIX / name).read_bytes()
        ctype = "application/json" if name.endswith(".json") else "text/csv"
        return httpx.Response(200, content=body, headers={"content-type": ctype})

    kw.setdefault("api_key", "")  # never pick up a real BLS_API_KEY from the env
    return OccWageClient(transport=httpx.MockTransport(handler), today=TODAY, **kw)


# ── Series ids and codes ─────────────────────────────────────────────────────


def test_oews_series_id_la_metro_photographers():
    assert oews_series_id("metro", "0031080", "27-4021", "08") == "OEUM003108000000027402108"
    assert oews_series_id("national", "0000000", "27-4021", "08") == "OEUN000000000000027402108"
    assert oews_series_id("state", "0600000", "27-4021", "13") == "OEUS060000000000027402113"


def test_oews_series_id_rejects_bad_input():
    with pytest.raises(ValueError):
        oews_series_id("county", "0000000", "27-4021", "08")
    with pytest.raises(ValueError):
        oews_series_id("national", "000", "27-4021", "08")
    with pytest.raises(ValueError):
        oews_series_id("national", "0000000", "27-402", "08")


def test_area_code_helpers():
    assert state_area_code("6") == "0600000"
    assert state_area_code("06") == "0600000"
    assert metro_area_code("31080") == "0031080"


def test_oews_datatypes_verbatim():
    assert OEWS_DATATYPES == {
        "hour_mean": "03", "year_mean": "04", "hour_median": "08",
        "hour_p75": "09", "year_median": "13", "year_p75": "14",
    }


def test_constants_verbatim():
    assert SES_DATASET == "earn_ses22_14"
    assert ILO_MEDIAN_HOURLY == "DF_EAR_EHRM_SEX_OCU_CUR_NB"
    assert ILO_MEAN_HOURLY == "DF_EAR_EHRA_SEX_OCU_CUR_NB"
    assert {"DE", "FR", "HR"} <= EURO_AREA and "PL" not in EURO_AREA


def test_isco_major():
    assert isco_major("2643") == "2"
    assert isco_major("3") == "3"
    with pytest.raises(ValueError):
        isco_major("x1")


# ── BLS OEWS ─────────────────────────────────────────────────────────────────


async def test_bls_oews_parses_hourly_median_and_p75():
    seen: list[httpx.Request] = []
    async with _client("bls_la_photographers.json", seen) as client:
        rows = await client.bls_oews("27-4021", area_level="metro", area_code="0031080")
    med = next(r for r in rows if r.stat == "median" and r.period == "hour")
    assert (med.amount, med.currency, med.reference_period, med.code_level) == (
        23.0, "USD", "2025", "detailed")
    assert any(r.stat == "p75" and r.amount == 38.01 for r in rows)
    assert med.series_id == "OEUM003108000000027402108"
    assert med.source == "bls_oews" and med.code_system == "SOC2018"
    assert med.area_level == "metro" and med.retrieved == TODAY
    assert med.url == "https://api.bls.gov/publicAPI/v2/timeseries/data/"
    assert len(rows) == 6
    # One POST, keyless, carrying all six series; no key ever reaches a row url.
    assert len(seen) == 1 and seen[0].method == "POST"
    body = json.loads(seen[0].content)
    assert "registrationkey" not in body and len(body["seriesid"]) == 6


async def test_bls_key_sent_but_never_in_url():
    seen: list[httpx.Request] = []
    async with _client("bls_la_photographers.json", seen, api_key="SECRET123") as client:
        rows = await client.bls_oews("27-4021", area_level="metro", area_code="0031080")
    assert json.loads(seen[0].content)["registrationkey"] == "SECRET123"
    assert all("SECRET123" not in r.url and "SECRET123" not in r.note for r in rows)


async def test_oews_annual_only_flagged():
    async with _client("bls_annual_only.json") as client:
        rows = await client.bls_oews("25-2021")
    assert rows and all(r.period == "year" for r in rows) and "annual only" in rows[0].note
    med = next(r for r in rows if r.stat == "median")
    assert med.amount == 63970.0 and med.area == "US" and med.area_level == "national"


async def test_oews_top_coded_value_noted(caplog):
    with caplog.at_level(logging.WARNING, logger="uscrape.occwage"):
        async with _client("bls_topcoded.json") as client:
            assert await client.bls_oews("29-1211") == []
    assert "top-coded" in caplog.text


async def test_bls_request_not_processed_raises():
    async with _client("bls_refused.json") as client:
        with pytest.raises(OccWageError, match="REQUEST_NOT_PROCESSED"):
            await client.bls_oews("27-4021")


async def test_bls_http_error_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="busy")

    transport = httpx.MockTransport(handler)
    async with OccWageClient(transport=transport, today=TODAY, api_key="") as client:
        with pytest.raises(OccWageError, match="503"):
            await client.bls_oews("27-4021")


async def test_bls_disk_cache_avoids_second_call(tmp_path):
    seen: list[httpx.Request] = []
    async with _client("bls_la_photographers.json", seen, cache_dir=tmp_path) as client:
        first = await client.bls_oews("27-4021", area_level="metro", area_code="0031080")
    async with _client("bls_la_photographers.json", seen, cache_dir=tmp_path) as client:
        second = await client.bls_oews("27-4021", area_level="metro", area_code="0031080")
    assert len(seen) == 1 and first == second


async def test_bls_refusal_is_not_cached(tmp_path):
    seen: list[httpx.Request] = []
    for _ in range(2):
        async with _client("bls_refused.json", seen, cache_dir=tmp_path) as client:
            with pytest.raises(OccWageError):
                await client.bls_oews("27-4021")
    assert len(seen) == 2


async def test_bls_row_records_the_real_post_request():
    seen: list[httpx.Request] = []
    async with _client("bls_la_photographers.json", seen) as client:
        rows = await client.bls_oews("27-4021", area_level="metro", area_code="0031080")
    med = next(r for r in rows if r.stat == "median" and r.period == "hour")
    # url is exactly the endpoint called; the request line names method and series.
    assert med.url == str(seen[0].url)
    assert med.request.startswith("POST " + med.url)
    assert "seriesid=OEUM003108000000027402108" in med.request
    assert "years=latest" in med.request


async def test_bls_cache_key_includes_year_range(tmp_path):
    client = _client("bls_la_photographers.json", cache_dir=tmp_path)
    series = ["OEUN000000000000027402108"]
    assert client._cache_path(series, "latest") != client._cache_path(series, "2024-2025")
    await client.__aexit__()


async def test_bls_cache_expires_after_7_days(tmp_path):
    seen: list[httpx.Request] = []
    async with _client("bls_la_photographers.json", seen, cache_dir=tmp_path) as client:
        await client.bls_oews("27-4021", area_level="metro", area_code="0031080")
    cached = next(tmp_path.glob("bls_*.json"))
    payload = json.loads(cached.read_text())
    payload["saved"] = "2026-11-25"  # 7 days before TODAY: still fresh
    cached.write_text(json.dumps(payload))
    async with _client("bls_la_photographers.json", seen, cache_dir=tmp_path) as client:
        await client.bls_oews("27-4021", area_level="metro", area_code="0031080")
    assert len(seen) == 1
    payload["saved"] = "2026-11-24"  # 8 days: expired, refetched
    cached.write_text(json.dumps(payload))
    async with _client("bls_la_photographers.json", seen, cache_dir=tmp_path) as client:
        await client.bls_oews("27-4021", area_level="metro", area_code="0031080")
    assert len(seen) == 2


# ── Eurostat SES ─────────────────────────────────────────────────────────────


async def test_eurostat_ses_major_group_mean():
    seen: list[httpx.Request] = []
    async with _client("eurostat_ses_de_oc2.json", seen) as client:
        rows = await client.eurostat_ses("2643", "DE")
    r = rows[0]
    assert r.stat == "mean" and r.code == "2" and r.code_level == "major_group"
    assert r.reference_period == "2022"
    assert (r.amount, r.currency, r.period, r.code_system) == (32.37, "EUR", "hour", "ISCO08")
    assert "broad job group" in r.note and "Professionals" in r.note
    q = seen[0].url.params
    assert seen[0].url.path.endswith("/earn_ses22_14")
    assert (q["geo"], q["isco08"], q["unit"], q["sex"], q["age"], q["sizeclas"], q["indic_se"]) == (
        "DE", "OC2", "EUR", "T", "TOTAL", "GE10", "ERN")
    assert r.url == str(seen[0].url)


async def test_eurostat_non_euro_uses_nac():
    seen: list[httpx.Request] = []
    async with _client("eurostat_ses_pl_oc2.json", seen) as client:
        rows = await client.eurostat_ses("2643", "PL")
    assert rows[0].currency == "PLN" and rows[0].amount == 53.49
    assert seen[0].url.params["unit"] == "NAC"


async def test_eurostat_eur_before_adoption_noted():
    note = "converted to EUR by Eurostat; this country used its national currency in the reference year"
    async with _client("eurostat_ses_de_oc2.json") as client:
        hr = await client.eurostat_ses("2643", "HR")  # euro from 2023; SES year 2022
        bg = await client.eurostat_ses("2643", "BG")  # euro from 2026
        de = await client.eurostat_ses("2643", "DE")
    assert note in hr[0].note and note in bg[0].note
    assert hr[0].currency == "EUR"
    assert note not in de[0].note
    assert de[0].request == "GET " + de[0].url


async def test_eurostat_greece_uses_el():
    seen: list[httpx.Request] = []
    async with _client("eurostat_ses_de_oc2.json", seen) as client:
        await client.eurostat_ses("2643", "GR")
    assert seen[0].url.params["geo"] == "EL"


async def test_eurostat_unknown_non_euro_currency_refused():
    async with _client("eurostat_ses_de_oc2.json") as client:
        with pytest.raises(OccWageError, match="currency"):
            await client.eurostat_ses("2643", "ZZ")


# ── ILOSTAT ──────────────────────────────────────────────────────────────────


async def test_ilostat_median_lcu_only():
    seen: list[httpx.Request] = []
    async with _client(
        "ilostat_bra_oc3_median.csv|ilostat_bra_oc3_mean.csv", seen
    ) as client:
        rows = await client.ilostat_earnings("3431", "BRA")
    assert {r.currency for r in rows} == {"BRL"} and rows[0].stat == "median"
    assert rows[0].code == "3" and rows[0].code_level == "major_group"
    assert (rows[0].amount, rows[0].reference_period, rows[0].period) == (17.515, "2025", "hour")
    mean = next(r for r in rows if r.stat == "mean")
    assert mean.amount == 26.693
    assert "broad job group" in rows[0].note
    assert all("CUR_TYPE_LCU" in str(req.url) for req in seen)
    assert all("Mozilla" in req.headers["user-agent"] for req in seen)
    assert rows[0].series_id == f"{ILO_MEDIAN_HOURLY}/BRA.A..SEX_T.OCU_ISCO08_3.CUR_TYPE_LCU"


async def test_ilostat_accepts_iso2():
    seen: list[httpx.Request] = []
    async with _client("ilostat_bra_oc3_median.csv|ilostat_bra_oc3_mean.csv", seen) as client:
        rows = await client.ilostat_earnings("3431", "BR")
    assert rows and "/BRA.A." in str(seen[0].url)


# ── All occupations (total): "area typical pay (all jobs)" ─────────────────


async def test_eurostat_all_occupations_total():
    seen: list[httpx.Request] = []
    async with _client("eurostat_ses_de_total.json", seen) as client:
        rows = await client.eurostat_ses("TOTAL", "DE")
    r = rows[0]
    assert seen[0].url.params["isco08"] == "TOTAL"
    assert (r.code, r.code_level, r.stat, r.period) == ("TOTAL", "total", "mean", "hour")
    assert (r.amount, r.currency, r.reference_period) == (22.23, "EUR", "2022")
    assert r.note.startswith("all occupations (total)")
    assert "broad job group" not in r.note and "not occupation" not in r.note
    assert r.series_id.endswith(".TOTAL.EUR.DE")


async def test_ilostat_all_occupations_total():
    seen: list[httpx.Request] = []
    async with _client(
        "ilostat_bra_total_median.csv|ilostat_bra_total_mean.csv", seen
    ) as client:
        rows = await client.ilostat_earnings("total", "BRA")
    assert all("OCU_ISCO08_TOTAL" in str(req.url) for req in seen)
    med, mean = rows
    assert (med.stat, med.amount, med.currency, med.reference_period) == ("median", 13.112, "BRL", "2025")
    assert (mean.stat, mean.amount) == ("mean", 20.973)
    for r in rows:
        assert (r.code, r.code_level) == ("TOTAL", "total")
        assert r.note.startswith("all occupations (total)") and "broad job group" not in r.note
    assert med.series_id == f"{ILO_MEDIAN_HOURLY}/BRA.A..SEX_T.OCU_ISCO08_TOTAL.CUR_TYPE_LCU"


@pytest.mark.parametrize("code", ["TOTAL", "total", "OCTOTAL", " Total "])
async def test_total_spellings_accepted(code):
    seen: list[httpx.Request] = []
    async with _client("eurostat_ses_de_total.json", seen) as client:
        await client.eurostat_ses(code, "DE")
    assert seen[0].url.params["isco08"] == "TOTAL"


async def test_major_group_still_labelled_broad_job_group():
    async with _client("eurostat_ses_de_oc2.json") as client:
        rows = await client.eurostat_ses("2", "DE")
    assert rows[0].code_level == "major_group" and "broad job group" in rows[0].note


def test_isco_major_still_rejects_total():
    with pytest.raises(ValueError):
        isco_major("TOTAL")


def test_occwage_is_frozen():
    w = OccWage(
        source="bls_oews", code_system="SOC2018", code="27-4021", code_level="detailed",
        area="US", area_level="national", stat="median", period="hour", amount=1.0,
        currency="USD", reference_period="2025", retrieved=TODAY, url="u",
    )
    with pytest.raises(AttributeError):
        w.amount = 2.0  # type: ignore[misc]
    assert w.note == ""


def test_registry_lists_occupation_wages():
    from ultimatescrape.sources.registry import BY_KEY

    for key in ("bls", "eurostat", "ilostat"):
        assert "occupation wages" in BY_KEY[key].coverage
    assert "'#' = top-coded" in BY_KEY["bls"].gotchas
    assert "ISCO major group and mean only" in BY_KEY["eurostat"].gotchas
    assert "median in EHRM/EMTM" in BY_KEY["ilostat"].gotchas


# ── CLI ──────────────────────────────────────────────────────────────────────


def test_cli_occwage_prints_rows_from_fixture(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    import ultimatescrape.sources.occwage as occ
    from ultimatescrape.cli import app

    monkeypatch.setattr(occ, "OccWageClient", lambda **kw: _client("bls_la_photographers.json"))
    out = tmp_path / "o.json"
    res = CliRunner().invoke(
        app, ["occwage", "--soc", "27-4021", "--metro", "31080", "--no-cache", "-o", str(out)]
    )
    assert res.exit_code == 0, res.output
    rows = json.loads(out.read_text())["rows"]  # the table is width-truncated in tests
    assert {r["area"] for r in rows} == {"US metro CBSA 31080"}
    assert "OEUM003108000000027402108" in {r["series_id"] for r in rows}


def test_cli_occwage_rejects_soc_and_isco_together():
    from typer.testing import CliRunner

    from ultimatescrape.cli import app

    res = CliRunner().invoke(app, ["occwage", "--soc", "27-4021", "--isco", "2643"])
    assert res.exit_code != 0
