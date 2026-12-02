"""Salary and freelance research recipe (DP-111 Task 2).

Pins Steven's collection rules: public pages only, no login, no bot-protection
bypass, no browser on salary hosts, and a blocked page is recorded once and
never retried. Every figure carries its URL, date, sample size and units.
No network: the fetch paths run against fakes and httpx.MockTransport.
"""

from __future__ import annotations

import httpx
import pytest

from ultimatescrape.config import settings
from ultimatescrape.fetch import browser as browser_mod
from ultimatescrape.fetch.extract import Extracted
from ultimatescrape.fetch.http import Fetcher, FetchResult
from ultimatescrape.fetch.politeness import NO_BROWSER_HOSTS, browser_allowed, unwrap_redirect
from ultimatescrape.swarm.merge import merge_findings
from ultimatescrape.swarm.orchestrator import Swarm
from ultimatescrape.swarm.recipes import (
    RECIPES,
    SALARY_CONTRACT,
    SALARY_DIMENSIONS,
    salary_research,
)
from ultimatescrape.swarm.spec import SwarmSpec

PUBLIC_RULE = (
    "Use only publicly visible pages: do not log in, do not use cached copies behind a "
    "sign-in, and skip any page that shows a captcha or access block. Report the figure "
    "exactly as the page states it, with its period, the sample size if the page shows one, "
    "and the page's date."
)


# ── recipe ────────────────────────────────────────────────────────────────────


def test_salary_spec_public_only_and_cited():
    spec = salary_research("Photographers", ["Los Angeles, US"])
    assert spec.public_only and spec.verify_mode == "search"
    assert all(
        k in SALARY_CONTRACT for k in ('"url"', '"as_of"', '"sample_size"', '"quote"', '"period"')
    )


def test_contract_has_every_interface_field_and_units():
    for key in (
        "name", "source_name", "url", "amount", "currency", "period", "stat",
        "sample_size", "as_of", "place", "kind", "quote",
    ):
        assert f'"{key}"' in SALARY_CONTRACT, key
    for period in ("hour", "day", "week", "month", "year", "asset"):
        assert period in SALARY_CONTRACT
    for stat in ("median", "average", "p25", "p75", "low", "high", "typical"):
        assert stat in SALARY_CONTRACT
    # Blocked or login pages are recorded, not silently skipped.
    assert '"not_reachable"' in SALARY_CONTRACT


def test_occupation_kind_runs_salary_and_freelance_only():
    spec = salary_research("Photographers", ["Los Angeles, US", "Culver City, US"])
    for target in spec.targets:
        active = [d.key for d in spec.dimensions if d.applies_to(target)]
        assert active == ["salary_pages", "freelance_rates"]
    assert len(spec.work_units()) == 4


def test_participant_kind_runs_incentive_dimension_only():
    spec = salary_research("VR study participants", ["Culver City, US"], kind="participant")
    active = [
        d.key
        for d in spec.dimensions
        if d.activates_when is None or d.activates_when(spec.targets[0])
    ]
    assert active == ["participant_incentives"]


def test_dimension_keys_and_unknown_kind_rejected():
    assert [d.key for d in SALARY_DIMENSIONS] == [
        "salary_pages", "freelance_rates", "participant_incentives",
    ]
    with pytest.raises(ValueError):
        salary_research("Photographers", ["Los Angeles, US"], kind="vendor")


def test_prompts_forbid_login_and_bypass():
    text = " ".join(d.prompt for d in SALARY_DIMENSIONS)
    assert "publicly visible" in text and "do not log in" in text and "sample size" in text


def test_every_prompt_carries_the_public_rule_verbatim():
    for d in SALARY_DIMENSIONS:
        assert PUBLIC_RULE in d.prompt, d.key


def test_dimension_sources_match_the_brief():
    by_key = {d.key: d.prompt for d in SALARY_DIMENSIONS}
    for name in ("Glassdoor", "Indeed", "PayScale", "Salary.com", "ZipRecruiter", "Hiring Lab"):
        assert name in by_key["salary_pages"], name
    assert "professional association" in by_key["freelance_rates"]
    assert "public rate page" in by_key["freelance_rates"]
    assert "IRB" in by_key["participant_incentives"]
    assert "universit" in by_key["participant_incentives"]


def test_prompts_render_with_target_context():
    spec = salary_research("Photographers", ["Los Angeles, US"])
    target = spec.targets[0]
    for d in spec.dimensions:
        if d.applies_to(target):
            text = d.render(target, spec.topic)
            assert "Photographers" in text and "Los Angeles, US" in text


def test_recipe_registered():
    assert RECIPES["salary"] is salary_research


def test_public_only_round_trips_through_resume():
    spec = salary_research("Photographers", ["Los Angeles, US"])
    again = SwarmSpec.from_dict(spec.as_dict())
    assert again.public_only is True
    assert SwarmSpec.from_dict(
        salary_research("x", ["y"]).as_dict() | {"public_only": False}
    ).public_only is False


def test_public_only_defaults_off():
    assert SwarmSpec(topic="t", targets=[], dimensions=[], system_prompt="", output_contract="{}").public_only is False


# ── no browser on salary hosts ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "https://www.glassdoor.com/Salaries/x",
        "https://uk.indeed.com/career/salaries",
        "https://www.upwork.com/hire/photographers/cost/",
        "https://www.glassdoor.co.uk/Salaries/x",
        "https://www.linkedin.com/salary/",
        "https://www.ziprecruiter.com/Salaries/x",
        "https://www.salary.com/research/salary/x",
        "https://www.payscale.com/research/US/Job=x",
        "https://www.levels.fyi/t/x",
        "https://www.fiverr.com/x",
        "https://hiringlab.indeed.com/x",
        # country domains: any host label naming a salary-site brand
        "https://www.glassdoor.com.pe/Sueldos/x",
        "https://pk.indeed.com.pk/x",
        "https://www.indeed.com.pk/x",
        "https://www.upwork.co.il/x",
        "https://indeed.example.org/x",
        # redirectors: resolved where the target is in the query, otherwise blocked
        "https://www.google.com/url?q=https://www.glassdoor.com/Salaries/x&sa=D",
        "https://example.com/track?u=https%3A%2F%2Fuk.indeed.com%2Fcareer%2Fsalaries",
        "https://t.co/abc123",
        "https://bit.ly/abc",
        "https://lnkd.in/xyz",
    ],
)
def test_browser_never_allowed_on_salary_hosts(url):
    assert browser_allowed(url) is False


@pytest.mark.parametrize(
    "url",
    [
        "https://www.bls.gov/oes/",
        "https://example.com/",
        "https://notglassdoor.com/x",       # suffix match is on a label boundary
        "https://www.dir.ca.gov/dlse/faq_minimumwage.htm",
        "https://www.google.com/url?q=https://www.bls.gov/oes/",
    ],
)
def test_browser_allowed_elsewhere(url):
    assert browser_allowed(url) is True


def test_no_browser_hosts_cover_the_constraint_list():
    for name in ("glassdoor", "indeed", "linkedin", "ziprecruiter", "salary.com",
                 "payscale", "levels.fyi", "upwork", "fiverr"):
        assert any(h.startswith(name) for h in NO_BROWSER_HOSTS), name


async def test_browser_fetcher_refuses_salary_hosts_without_opening_a_page():
    bf = object.__new__(browser_mod.BrowserFetcher)
    opened: list[str] = []

    class Crawler:
        async def arun(self, url, config):
            opened.append(url)
            raise AssertionError("browser must not open a NO_BROWSER_HOSTS page")

        async def arun_many(self, urls, config, dispatcher):
            opened.extend(urls)
            return []

    bf._crawler = Crawler()
    bf.options = browser_mod.BrowserOptions()
    res = await bf.fetch("https://www.glassdoor.com/Salaries/x")
    assert res.ok is False and "not allowed" in (res.error or "")
    many = await bf.fetch_many(["https://uk.indeed.com/career/salaries"])
    assert many[0].ok is False and "not allowed" in (many[0].error or "")
    assert opened == []


# ── HTTP fetch: one attempt, no retry ─────────────────────────────────────────


async def test_fetcher_retries_false_makes_one_attempt_on_429():
    calls: list[str] = []

    def wire(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(429, headers={"retry-after": "0"}, text="slow down")

    assert settings.max_attempts > 1      # so one attempt really is "no retry"
    fetcher = Fetcher(respect_robots=False)
    fetcher._client = httpx.AsyncClient(transport=httpx.MockTransport(wire))
    async with fetcher:
        rows = await fetcher.fetch_many(["https://www.glassdoor.com/x"], retries=False)
    assert len(calls) == 1
    assert rows[0].ok is False and rows[0].status == 429 and rows[0].attempts == 1


# ── orchestrator: public_only page fetch ──────────────────────────────────────


class FakeFetcher:
    def __init__(self, results: dict[str, FetchResult]):
        self.results = results
        self.calls = 0
        self.kwargs: list[dict] = []

    async def fetch_many(self, urls, **kwargs):
        self.calls += 1
        self.kwargs.append(kwargs)
        return [self.results[u] for u in urls]


def _page(url: str, text: str) -> FetchResult:
    return FetchResult(
        url=url, ok=True, status=200,
        doc=Extracted(url=url, markdown=text, text=text, word_count=len(text.split()), strategy="raw"),
    )


@pytest.fixture
def fake_fetcher():
    return FakeFetcher({"https://www.glassdoor.com/x": FetchResult(
        url="https://www.glassdoor.com/x", ok=False, status=403, error="HTTP 403")})


async def test_public_only_blocked_page_not_retried(fake_fetcher):   # 403 once
    orch = Swarm(fetcher=fake_fetcher)
    orch._public_only = True                                          # spec.public_only=True
    await orch._fetch_pages(["https://www.glassdoor.com/x"])
    await orch._fetch_pages(["https://www.glassdoor.com/x"])          # a later round reuses it
    assert fake_fetcher.calls == 1 and orch._pages["https://www.glassdoor.com/x"] is None
    assert orch._page_stats.get("blocked") == 1
    assert fake_fetcher.kwargs[0].get("retries") is False


async def test_public_only_counts_401_429_and_captcha_as_blocked():
    words = " ".join(["salary"] * 400)
    urls = {
        "https://a.example/401": FetchResult(url="https://a.example/401", ok=False, status=401),
        "https://a.example/429": FetchResult(url="https://a.example/429", ok=False, status=429),
        "https://a.example/cap": _page("https://a.example/cap",
                                       "Please verify you are a human. " + words),
        "https://a.example/ok": _page("https://a.example/ok", "Median pay $23.00 per hour. " + words),
        "https://a.example/404": FetchResult(url="https://a.example/404", ok=False, status=404),
    }
    fetcher = FakeFetcher(urls)
    orch = Swarm(fetcher=fetcher)
    orch._public_only = True
    await orch._fetch_pages(list(urls))
    assert orch._page_stats["blocked"] == 3
    assert orch._pages["https://a.example/cap"] is None        # a captcha page is never evidence
    assert orch._pages["https://a.example/ok"] is not None
    assert orch._pages["https://a.example/404"] is None


async def test_legacy_fetch_unchanged_without_public_only(fake_fetcher):
    orch = Swarm(fetcher=fake_fetcher)
    await orch._fetch_pages(["https://www.glassdoor.com/x"])
    assert "blocked" not in orch._page_stats
    assert "retries" not in fake_fetcher.kwargs[0]


# ── review fixes: dedupe, redirects and robots in check_urls, retrieved stamp ──



def test_unwrap_redirect():
    assert unwrap_redirect("https://www.google.com/url?q=https://a.example/x&sa=D") == "https://a.example/x"
    assert unwrap_redirect("https://t.co/abc") is None
    assert unwrap_redirect("https://a.example/page?id=3") == "https://a.example/page?id=3"


def _fig(stat, amount, *, period="year", place="Los Angeles, US", agent="a"):
    return {"name": "Photographer", "url": "https://www.payscale.com/research/US/Job=Photographer",
            "stat": stat, "amount": amount, "period": period, "place": place, "_agent": agent}


def test_page_figures_stay_separate_records():
    spec = salary_research("Photographers", ["Los Angeles, US"])
    merged = merge_findings(
        [_fig("median", 52000), _fig("p10", 31000), _fig("p90", 89000),
         _fig("median", 25, period="hour"), _fig("median", 50000, place="California, US")],
        dedupe_fields=spec.dedupe_fields,
    )
    assert len(merged) == 5
    assert all(r["_corroborations"] == 1 for r in merged)


def test_same_page_same_figure_still_merges():
    spec = salary_research("Photographers", ["Los Angeles, US"])
    merged = merge_findings(
        [_fig("median", 52000, agent="a"), _fig("Median", 52000, agent="b")],
        dedupe_fields=spec.dedupe_fields,
    )
    assert len(merged) == 1 and merged[0]["_corroborations"] == 2


def test_composite_key_falls_back_without_url():
    merged = merge_findings(
        [{"name": "X", "stat": "median"}, {"name": "X", "stat": "p90"}],
        dedupe_fields=("url+stat+period+place", "name"),
    )
    assert len(merged) == 1


def test_contract_and_prompt_label_p10_p90():
    assert "p10" in SALARY_CONTRACT and "p90" in SALARY_CONTRACT
    for d in SALARY_DIMENSIONS:
        assert "p10 or p90, never low or high" in d.prompt


def _robots_wire(log, page_status=200):
    def wire(request: httpx.Request) -> httpx.Response:
        log.append(str(request.url))
        if request.url.path == "/robots.txt":
            if request.url.host.endswith("glassdoor.com"):
                return httpx.Response(200, text="User-agent: *\nDisallow: /Salaries/\n")
            return httpx.Response(404)
        return httpx.Response(page_status)
    return wire


async def test_check_urls_public_only_honours_robots_for_salary_urls():
    log: list[str] = []
    fetcher = Fetcher(respect_robots=False)
    fetcher._client = httpx.AsyncClient(transport=httpx.MockTransport(_robots_wire(log)))
    async with fetcher:
        out = await fetcher.check_urls(
            ["https://www.glassdoor.com/Salaries/x", "https://t.co/abc",
             "https://www.google.com/url?q=https://www.glassdoor.com/Salaries/y",
             "https://www.bls.gov/oes/"],
            public_only=True,
        )
    assert out["https://www.glassdoor.com/Salaries/x"] == "blocked_robots"
    assert out["https://t.co/abc"] == "blocked_redirector"
    assert out["https://www.google.com/url?q=https://www.glassdoor.com/Salaries/y"] == "blocked_robots"
    assert out["https://www.bls.gov/oes/"] == "ok"
    pages = [u for u in log if not u.endswith("/robots.txt")]
    assert pages == ["https://www.bls.gov/oes/"]          # no salary page, no shortener requested


async def test_check_urls_public_only_never_retries_salary_urls():
    log: list[str] = []
    fetcher = Fetcher(respect_robots=False)
    fetcher._client = httpx.AsyncClient(transport=httpx.MockTransport(_robots_wire(log, 503)))
    async with fetcher:
        out = await fetcher.check_urls(["https://www.payscale.com/research/x"], public_only=True)
    assert out["https://www.payscale.com/research/x"] == "unchecked_503"
    assert [u for u in log if not u.endswith("/robots.txt")] == ["https://www.payscale.com/research/x"]
    assert fetcher.url_check_counts["retried"] == 0


async def test_public_only_fetch_blocks_shortener_and_unwraps_redirector():
    words = " ".join(["salary"] * 400)
    target = "https://a.example/pay"
    fetcher = FakeFetcher({target: _page(target, "Median $23.00 per hour. " + words)})
    orch = Swarm(fetcher=fetcher)
    orch._public_only = True
    wrapped = "https://www.google.com/url?q=" + target
    await orch._fetch_pages(["https://bit.ly/x", wrapped])
    assert orch._pages["https://bit.ly/x"] is None and orch._page_stats["blocked"] == 1
    assert orch._pages[wrapped] is not None


def test_collect_stamps_retrieved_on_public_only_runs():
    units = [{"findings": [{"name": "x", "url": "https://a.example", "retrieved": "1999-01-01"}],
              "_meta": {"target": "LA", "dimension": "salary_pages", "retrieved": "2026-12-02"}}]
    spec = salary_research("Photographers", ["LA"])
    assert Swarm._collect(spec, units)[0]["retrieved"] == "2026-12-02"
    units[0]["_meta"].pop("retrieved")
    stamped = Swarm._collect(spec, units)[0]["retrieved"]
    assert len(stamped) == 10 and stamped != "1999-01-01"
    legacy = SwarmSpec(topic="t", targets=[], dimensions=[], system_prompt="", output_contract="{}")
    assert Swarm._collect(legacy, units)[0]["retrieved"] == "1999-01-01"
