"""Official occupation wages: BLS OEWS, Eurostat SES and ILOSTAT (DP-111).

Three sources, at three different levels of detail, kept honestly apart:

  BLS OEWS       US only, detailed SOC 2018 occupation, national / state / metro,
                 mean, median and 75th percentile, hourly and annual. The public
                 API serves only the latest OEWS year (May 2025 at the time of
                 writing). Keyless use is allowed: 25 queries a day and 25
                 series per query; ``BLS_API_KEY`` raises that to 500/50. We
                 send one query of six series per occupation and area, and
                 cache successful answers on disk when a cache dir is given.
  Eurostat SES   EU/EEA, ISCO-08 *major group only* (one digit), mean hourly
                 earnings only (no median), reference year 2022, enterprises
                 with 10+ employees. Labelled "broad job group" on every row.
  ILOSTAT        Global, ISCO-08 *major group only*, median and mean hourly
                 earnings in local currency, latest year the country reports.
                 Also labelled "broad job group".

Every row carries its source, series id, reference period, unit (``period``
and ``currency``), retrieval date and the exact request URL (never a key).

BLS non-numeric values: ``-`` not published (often "annual only" occupations
such as teachers, whose hourly series are blank), ``*`` not available,
``#`` top-coded (at or above the top wage BLS publishes). None of these is
ever turned into a number.

UK ONS ASHE is deliberately not here: its API (api.beta.ons.gov.uk dataset
``ashe-tables-3``) is UK SOC 2020 at two digits, ends at 2023, and has no
ISCO crosswalk, so it is not a cheap fit for either code system.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import re
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import httpx

from ..config import api_key_for
from .clients import _flatten_jsonstat
from .minwage import _BROWSER_UA, _CURRENCY, to_iso3

log = logging.getLogger("uscrape.occwage")

# ── Public constants ─────────────────────────────────────────────────────────

OEWS_DATATYPES = {
    "hour_mean": "03",
    "year_mean": "04",
    "hour_median": "08",
    "hour_p75": "09",
    "year_median": "13",
    "year_p75": "14",
}

SES_DATASET = "earn_ses22_14"
ILO_MEDIAN_HOURLY = "DF_EAR_EHRM_SEX_OCU_CUR_NB"
ILO_MEAN_HOURLY = "DF_EAR_EHRA_SEX_OCU_CUR_NB"

#: Euro-area members (ISO2, plus Eurostat's EL for Greece). Bulgaria joined on
#: 1 Jan 2026. Every other country is read in national currency (``NAC``):
#: Eurostat's EUR unit for a non-euro country is a conversion, not what anyone
#: is paid.
EURO_AREA = frozenset({
    "AT", "BE", "BG", "CY", "DE", "EE", "EL", "GR", "ES", "FI", "FR", "HR", "IE",
    "IT", "LT", "LU", "LV", "MT", "NL", "PT", "SI", "SK",
})

#: National currency for the non-euro countries SES covers.
_NAC_CURRENCY = {
    "CZ": "CZK", "DK": "DKK", "HU": "HUF", "PL": "PLN", "RO": "RON", "SE": "SEK",
    "NO": "NOK", "IS": "ISK", "CH": "CHF", "RS": "RSD", "MK": "MKD", "AL": "ALL",
    "TR": "TRY", "ME": "EUR", "BA": "BAM",
}

BLS_URL = "https://api.bls.gov/publicAPI/v2/timeseries/data"
EUROSTAT_URL = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data"
ILO_URL = "https://sdmx.ilo.org/rest/data"

_AREA_PREFIX = {"national": "N", "state": "S", "metro": "M"}
_BLS_STAT = {
    "03": ("mean", "hour"), "04": ("mean", "year"),
    "08": ("median", "hour"), "09": ("p75", "hour"),
    "13": ("median", "year"), "14": ("p75", "year"),
}
_BLS_MISSING = {"-": "not published", "*": "not available", "#": "top-coded"}
_TOP_CODE_NOTE = "top-coded: at or above the highest wage BLS publishes"

#: OEWS publishes once a year (spring); a 7-day TTL bounds how long a cached
#: answer can outlive a new release. The key also carries the year range.
_CACHE_TTL_DAYS = 7
#: We send no startyear/endyear, so BLS answers with its latest OEWS year.
_BLS_YEAR_RANGE = "latest"

#: Year each country adopted the euro (ISO2, plus Eurostat's EL). A reference
#: year before adoption means Eurostat's EUR figure is a conversion.
EURO_ADOPTION_YEAR = {
    "AT": 1999, "BE": 1999, "DE": 1999, "ES": 1999, "FI": 1999, "FR": 1999,
    "IE": 1999, "IT": 1999, "LU": 1999, "NL": 1999, "PT": 1999,
    "EL": 2001, "GR": 2001, "SI": 2007, "CY": 2008, "MT": 2008, "SK": 2009,
    "EE": 2011, "LV": 2014, "LT": 2015, "HR": 2023, "BG": 2026,
}
_EUR_CONVERTED_NOTE = (
    "converted to EUR by Eurostat; this country used its national currency in the "
    "reference year"
)


# ── Data ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class OccWage:
    source: str  # "bls_oews" | "eurostat_ses" | "ilostat"
    code_system: str  # "SOC2018" | "ISCO08"
    code: str
    code_level: str  # "detailed" | "major_group" | "total" (all occupations)
    area: str
    area_level: str  # "national" | "state" | "metro"
    stat: str  # "median" | "p75" | "mean"
    period: str  # "hour" | "year"
    amount: float
    currency: str
    reference_period: str
    retrieved: str  # ISO date
    url: str
    note: str = ""
    series_id: str = ""
    #: What was actually called, e.g. "POST https://... seriesid=OEU...".
    request: str = ""


class OccWageError(Exception):
    """A source refused or failed the request. Never a silent empty answer."""


# ── Codes ────────────────────────────────────────────────────────────────────


def _soc_digits(soc: str) -> str:
    digits = soc.replace("-", "").strip()
    if len(digits) != 6 or not digits.isdigit():
        raise ValueError(f"SOC code must have 6 digits, got {soc!r}")
    return digits


def _soc_display(soc: str) -> str:
    d = _soc_digits(soc)
    return f"{d[:2]}-{d[2:]}"


def oews_series_id(area_level: str, area_code: str, soc: str, datatype: str) -> str:
    """``OEU`` + N/S/M + area(7) + industry ``000000`` + SOC(6) + datatype(2)."""
    if area_level not in _AREA_PREFIX:
        raise ValueError(f"area_level must be national/state/metro, got {area_level!r}")
    if len(area_code) != 7 or not area_code.isdigit():
        raise ValueError(f"OEWS area code must have 7 digits, got {area_code!r}")
    if datatype not in _BLS_STAT:
        raise ValueError(f"unknown OEWS datatype {datatype!r}")
    return f"OEU{_AREA_PREFIX[area_level]}{area_code}000000{_soc_digits(soc)}{datatype}"


def state_area_code(fips: str) -> str:
    """State FIPS ("6" or "06") -> OEWS area code "0600000"."""
    f = fips.strip()
    if not f.isdigit() or len(f) > 2:
        raise ValueError(f"state FIPS must be 1-2 digits, got {fips!r}")
    return f.zfill(2) + "00000"


def metro_area_code(cbsa: str) -> str:
    """CBSA ("31080") -> OEWS area code "0031080"."""
    c = cbsa.strip()
    if not c.isdigit() or len(c) != 5:
        raise ValueError(f"CBSA code must have 5 digits, got {cbsa!r}")
    return "00" + c


def isco_major(isco: str) -> str:
    """ISCO-08 code at any level -> its major group, e.g. "2643" -> "2"."""
    i = isco.strip().upper().removeprefix("OC")
    if not i or not i.isdigit():
        raise ValueError(f"ISCO-08 code must be digits, got {isco!r}")
    return i[0]


#: Label for the all-occupations total ("area typical pay (all jobs)").
ALL_OCCUPATIONS_LABEL = "all occupations (total)"


def _is_total(isco: str) -> bool:
    return isco.strip().upper().removeprefix("OC") == "TOTAL"


def _isco_group(isco: str) -> tuple[str, str]:
    """``(code, code_level)``: ``("TOTAL", "total")`` for all occupations, else the
    ISCO-08 major group, e.g. ``("2", "major_group")``."""
    return ("TOTAL", "total") if _is_total(isco) else (isco_major(isco), "major_group")


def _eur_conversion_note(geo: str, unit: str, reference_year: str) -> str:
    """'; converted to EUR ...' when a EUR figure predates the euro there."""
    adopted = EURO_ADOPTION_YEAR.get(geo)
    if unit != "EUR" or adopted is None or not reference_year[:4].isdigit():
        return ""
    return f"; {_EUR_CONVERTED_NOTE}" if int(reference_year[:4]) < adopted else ""


def _area_label(area_level: str, area_code: str) -> str:
    if area_level == "national":
        return "US"
    if area_level == "state":
        return f"US state FIPS {area_code[:2]}"
    return f"US metro CBSA {area_code[2:]}"


# ── Client ───────────────────────────────────────────────────────────────────


class OccWageClient:
    """Async client for the three official occupation wage sources.

    ``api_key`` None reads ``BLS_API_KEY`` from the environment; "" forces a
    keyless call. ``cache_dir`` enables a small on-disk cache of successful
    BLS answers (keyless use is 25 queries a day). ``transport`` and ``today``
    exist for tests.
    """

    def __init__(
        self,
        *,
        timeout: float = 60.0,
        api_key: str | None = None,
        cache_dir: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        today: str | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": _BROWSER_UA},
            transport=transport,
        )
        self._key = api_key_for("BLS_API_KEY") if api_key is None else api_key
        self._cache_dir = Path(cache_dir).expanduser() if cache_dir else None
        self._today = today or datetime.now(UTC).date().isoformat()

    async def __aenter__(self) -> OccWageClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.aclose()

    # ── cache ────────────────────────────────────────────────────────────────

    def _cache_path(
        self, series: list[str], year_range: str = _BLS_YEAR_RANGE
    ) -> Path | None:
        if not self._cache_dir:
            return None
        material = ",".join(sorted(series)) + "|years=" + year_range
        digest = hashlib.sha256(material.encode()).hexdigest()[:20]
        return self._cache_dir / f"bls_{digest}.json"

    def _cache_read(self, series: list[str]) -> list[OccWage] | None:
        path = self._cache_path(series)
        if not path or not path.exists():
            return None
        try:
            payload = json.loads(path.read_text())
            age = (date.fromisoformat(self._today) - date.fromisoformat(payload["saved"])).days
            if age > _CACHE_TTL_DAYS:
                return None
            return [OccWage(**row) for row in payload["rows"]]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.debug("occwage cache unreadable %s: %s", path, exc)
            return None

    def _cache_write(self, series: list[str], rows: list[OccWage]) -> None:
        path = self._cache_path(series)
        if not path:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"saved": self._today, "rows": [asdict(r) for r in rows]}
            path.write_text(json.dumps(payload, indent=1))
        except OSError as exc:
            log.debug("occwage cache not written %s: %s", path, exc)

    # ── BLS OEWS ─────────────────────────────────────────────────────────────

    async def bls_oews(
        self, soc: str, *, area_level: str = "national", area_code: str = "0000000"
    ) -> list[OccWage]:
        """Latest OEWS mean, median and p75 (hourly and annual) for one SOC code.

        Returns [] when BLS publishes nothing usable (all top-coded, or no
        estimate for that area); the reason is logged. Raises OccWageError when
        BLS refuses the request (HTTP error or REQUEST_NOT_PROCESSED).
        """
        soc_d = _soc_display(soc)
        by_series = {
            oews_series_id(area_level, area_code, soc, dt): dt for dt in OEWS_DATATYPES.values()
        }
        series = list(by_series)
        cached = self._cache_read(series)
        if cached is not None:
            return cached

        body: dict = {"seriesid": series}
        if self._key:
            body["registrationkey"] = self._key
        try:
            resp = await self._client.post(BLS_URL + "/", json=body)
        except httpx.HTTPError as exc:
            raise OccWageError(f"BLS request failed: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise OccWageError(f"BLS HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise OccWageError("BLS returned non-JSON") from exc
        status = data.get("status", "")
        if status != "REQUEST_SUCCEEDED":
            msg = "; ".join(data.get("message") or [])
            raise OccWageError(f"BLS {status or 'no status'}: {msg}".strip())

        found: dict[str, tuple[str, str, str]] = {}  # datatype -> (year, value, footnote)
        for s in (data.get("Results") or {}).get("series") or []:
            dt = by_series.get(s.get("seriesID", ""))
            points = s.get("data") or []
            if not dt or not points:
                continue
            latest = next((p for p in points if p.get("latest") == "true"), None)
            latest = latest or max(points, key=lambda p: p.get("year", ""))
            foot = "; ".join(f["text"] for f in latest.get("footnotes") or [] if f.get("text"))
            found[dt] = (latest.get("year", ""), str(latest.get("value", "")).strip(), foot)

        def numeric(v: str) -> bool:
            try:
                float(v.replace(",", ""))
                return True
            except ValueError:
                return False

        hourly = [dt for dt, (_, per) in _BLS_STAT.items() if per == "hour"]
        top_coded = [dt for dt, (_, v, _) in found.items() if v == "#"]
        annual_only = (
            all(found.get(dt, ("", "-", ""))[1] in ("-", "") for dt in hourly)
            and any(numeric(v) for dt, (_, v, _) in found.items() if dt not in hourly)
        )

        area = _area_label(area_level, area_code)
        level = "major_group" if soc_d.endswith("0000") else "detailed"
        rows: list[OccWage] = []
        for sid, dt in by_series.items():
            if dt not in found:
                continue
            year, value, foot = found[dt]
            stat, period = _BLS_STAT[dt]
            if not numeric(value):
                if value in _BLS_MISSING and value != "-":
                    log.info("BLS %s %s: %s", sid, value, _BLS_MISSING[value])
                continue
            notes = []
            if annual_only:
                notes.append("annual only: BLS publishes no hourly wage for this occupation")
                if foot:
                    notes.append(foot)
            if top_coded:
                cut = ", ".join(f"{_BLS_STAT[d][0]}/{_BLS_STAT[d][1]}" for d in top_coded)
                notes.append(f"{cut} {_TOP_CODE_NOTE}")
            rows.append(
                OccWage(
                    source="bls_oews",
                    code_system="SOC2018",
                    code=soc_d,
                    code_level=level,
                    area=area,
                    area_level=area_level,
                    stat=stat,
                    period=period,
                    amount=float(value.replace(",", "")),
                    currency="USD",
                    reference_period=year,
                    retrieved=self._today,
                    url=BLS_URL + "/",
                    request=f"POST {BLS_URL}/ seriesid={sid} years={_BLS_YEAR_RANGE}",
                    note="; ".join(notes),
                    series_id=sid,
                )
            )

        if not rows:
            if top_coded:
                log.warning(
                    "BLS OEWS %s %s: every published value is top-coded ('#'); no amount",
                    soc_d, area,
                )
            else:
                log.warning("BLS OEWS %s %s: no published estimate", soc_d, area)
        if rows:
            self._cache_write(series, rows)
        return rows

    # ── Eurostat SES ─────────────────────────────────────────────────────────

    async def eurostat_ses(self, isco: str, geo: str) -> list[OccWage]:
        """SES 2022 mean hourly earnings for the ISCO major group of ``isco``, or for all
        occupations when ``isco`` is ``"TOTAL"`` (Eurostat ``isco08=TOTAL``)."""
        major, level = _isco_group(isco)
        isco_param = "TOTAL" if level == "total" else f"OC{major}"
        g = geo.strip().upper()
        if g == "GR":
            g = "EL"
        if g in EURO_AREA:
            unit, currency = "EUR", "EUR"
        elif g in _NAC_CURRENCY:
            unit, currency = "NAC", _NAC_CURRENCY[g]
        else:
            raise OccWageError(
                f"no national currency known for Eurostat geo {g!r}; refusing to guess"
            )
        params = {
            "geo": g, "isco08": isco_param, "sex": "T", "age": "TOTAL",
            "sizeclas": "GE10", "indic_se": "ERN", "unit": unit,
        }
        url = f"{EUROSTAT_URL}/{SES_DATASET}"
        try:
            resp = await self._client.get(url, params=params)
        except httpx.HTTPError as exc:
            raise OccWageError(f"Eurostat request failed: {type(exc).__name__}") from exc
        if resp.status_code == 404:
            log.warning("Eurostat %s %s %s: no data", SES_DATASET, g, isco_param)
            return []
        if resp.status_code != 200:
            raise OccWageError(f"Eurostat HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise OccWageError("Eurostat returned non-JSON") from exc
        request_url = str(resp.request.url)

        rows: list[OccWage] = []
        for r in _flatten_jsonstat(data):
            if r.get("unit_code") != unit or r.get("value") is None:
                continue
            group = r.get("isco08", isco_param)
            ref = str(r.get("time_code") or r.get("time") or "")
            what = (
                f"{ALL_OCCUPATIONS_LABEL}: area typical pay, all jobs"
                if level == "total"
                else f"broad job group: ISCO-08 major group {major} ({group}), not occupation {isco}"
            )
            rows.append(
                OccWage(
                    source="eurostat_ses",
                    code_system="ISCO08",
                    code=major,
                    code_level=level,
                    area=g,
                    area_level="national",
                    stat="mean",
                    period="hour",
                    amount=float(r["value"]),
                    currency=currency,
                    reference_period=ref,
                    retrieved=self._today,
                    url=request_url,
                    request=f"GET {request_url}",
                    note=(
                        f"{what}; mean gross hourly earnings (SES publishes "
                        "no median by occupation); enterprises with 10+ employees"
                        + _eur_conversion_note(g, unit, ref)
                    ),
                    series_id=f"{SES_DATASET}:A.T.ERN.TOTAL.GE10.{isco_param}.{unit}.{g}",
                )
            )
        return rows

    # ── ILOSTAT ──────────────────────────────────────────────────────────────

    async def _ilo_latest(self, dataflow: str, key: str) -> tuple[dict | None, str]:
        url = f"{ILO_URL}/ILO,{dataflow}/{key}"
        try:
            resp = await self._client.get(url, params={"format": "csvfilewithlabels"})
        except httpx.HTTPError as exc:
            raise OccWageError(f"ILOSTAT request failed: {type(exc).__name__}") from exc
        request_url = str(resp.request.url)
        if resp.status_code == 404:
            return None, request_url
        if resp.status_code != 200 or resp.text.lstrip().startswith("<"):
            raise OccWageError(f"ILOSTAT {dataflow} HTTP {resp.status_code}")
        best: dict | None = None
        for rec in csv.DictReader(io.StringIO(resp.text)):
            if rec.get("CUR") != "CUR_TYPE_LCU":
                continue  # LCU only; ILO's USD series is a conversion
            try:
                float(rec.get("OBS_VALUE", ""))
            except ValueError:
                continue
            if best is None or rec.get("TIME_PERIOD", "") > best.get("TIME_PERIOD", ""):
                best = rec
        return best, request_url

    async def ilostat_earnings(self, isco: str, iso3: str) -> list[OccWage]:
        """Latest median, then mean, hourly earnings in local currency for the
        ISCO major group of ``isco``, or for all occupations when ``isco`` is ``"TOTAL"``
        (ILOSTAT ``OCU_ISCO08_TOTAL``). Accepts ISO3, ISO2 or a locale."""
        major, level = _isco_group(isco)
        country = to_iso3(iso3)
        key = f"{country}.A..SEX_T.OCU_ISCO08_{major}.CUR_TYPE_LCU"
        rows: list[OccWage] = []
        for stat, dataflow in (("median", ILO_MEDIAN_HOURLY), ("mean", ILO_MEAN_HOURLY)):
            rec, request_url = await self._ilo_latest(dataflow, key)
            if rec is None:
                log.warning("ILOSTAT %s %s OC%s: no data", dataflow, country, major)
                continue
            note_classif = rec.get("NOTE_CLASSIF", "")
            m = re.search(r"\b([A-Z]{3}):", note_classif)
            currency = m.group(1) if m else _CURRENCY.get(country, "")
            if not currency:
                log.warning("ILOSTAT %s %s: currency unknown; row dropped", dataflow, country)
                continue
            group = rec.get("Occupation") or f"ISCO-08 major group {major}"
            extras = [
                f"{ALL_OCCUPATIONS_LABEL}: area typical pay, all jobs"
                if level == "total"
                else f"broad job group: {group}, not occupation {isco}",
                "average" if stat == "mean" else "median",
                "hourly earnings of employees",
            ]
            if rec.get("SOURCE"):
                extras.append(f"survey: {rec['SOURCE']}")
            if rec.get("Observation status"):
                extras.append(rec["Observation status"].lower())
            rows.append(
                OccWage(
                    source="ilostat",
                    code_system="ISCO08",
                    code=major,
                    code_level=level,
                    area=country,
                    area_level="national",
                    stat=stat,
                    period="hour",
                    amount=float(rec["OBS_VALUE"]) * 10 ** int(rec.get("UNIT_MULT") or 0),
                    currency=currency,
                    reference_period=rec.get("TIME_PERIOD", ""),
                    retrieved=self._today,
                    url=request_url,
                    request=f"GET {request_url}",
                    note="; ".join(extras),
                    series_id=f"{dataflow}/{key}",
                )
            )
        return rows
