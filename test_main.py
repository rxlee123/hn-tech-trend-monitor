import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
from pydantic import ValidationError

import main as hn

NOW = 1700000000
STORY = dict(
    id=11,
    title="AI and cloud",
    type="story",
    score=20,
    descendants=5,
    time=NOW - 3600,
    by="author",
    url="https://www.Example.org:8080/path",
)
HIT = dict(
    objectID="11",
    title=STORY["title"],
    points=20,
    num_comments=5,
    created_at_i=STORY["time"],
    author="author",
    url=STORY["url"],
)


@pytest.fixture(autouse=True)
def pause(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(hn.asyncio, "sleep", sleep)
    return sleep


@pytest.mark.parametrize(
    "bad",
    [
        dict(feed="all"),
        dict(hoursBack=0),
        dict(hoursBack=8761),
        dict(minPoints=-1),
        dict(minComments=-1),
        dict(maxItems=0),
        dict(maxItems=201),
        dict(maxItems=True),
        dict(maxItems="1"),
        dict(keywords="rust"),
        dict(keywords=["  "]),
        dict(keywords=["x" * 81]),
        dict(keywords=["a"] * 26),
        dict(tagTopics=1),
        dict(query="x" * 201),
        dict(secretField=1),
        dict(query=None),
        dict(minComments=1.5),
    ],
)
def test_invalid(bad):
    with pytest.raises(ValidationError):
        hn.Options(**bad)


@pytest.mark.parametrize(
    "patch",
    [
        {"dead": True},
        {"deleted": True},
        {"type": "comment"},
        {"type": "job"},
        {"title": ""},
        {"title": None},
        {"id": "12a"},
        {"id": 0},
        {"time": NOW + 1},
        {"time": NOW - 72 * 3600 - 1},
        {"score": -1},
        {"descendants": "3"},
        {"time": None},
    ],
)
def test_skip(patch):
    assert hn.normalize(STORY | patch, hn.Options(), NOW) is None


@pytest.mark.parametrize(
    "url,domain",
    [
        ("https://www.Example.com:8080/a", "example.com"),
        ("http://x.ai", "x.ai"),
        (None, "news.ycombinator.com"),
        ("javascript:void(0)", "news.ycombinator.com"),
        ("https://[", "news.ycombinator.com"),
        ("/", "news.ycombinator.com"),
    ],
)
def test_domain(url, domain):
    assert hn.normalize(STORY | dict(url=url), hn.Options(), NOW)["domain"] == domain


@pytest.mark.parametrize(
    "title,tags",
    [
        ("mail", []),
        ("AI CLI", ["AI", "DevTools"]),
        ("MCP", ["MCP"]),
        ("LLMs", ["LLM"]),
        ("CVE-2026", ["Security"]),
        ("AWS", ["Cloud"]),
        ("SQL", ["Data"]),
    ],
)
def test_topics(title, tags):
    assert hn.normalize(STORY | dict(title=title), hn.Options(), NOW)["topics"] == tags


@pytest.mark.parametrize(
    "options,keep",
    [
        (dict(minComments=6), False),
        (dict(minPoints=21), False),
        (dict(hoursBack=1, minPoints=20, minComments=5), True),
        (dict(query="CLOUD"), True),
        (dict(query="example.org"), True),
        (dict(query="rust"), False),
        (dict(keywords=["rust", "ai"]), True),
        (dict(keywords=["rust"]), False),
    ],
)
def test_filters(options, keep):
    assert bool(hn.normalize(STORY, hn.Options(**options), NOW)) == keep


def test_tag_switch():
    row = hn.normalize(
        STORY, hn.Options(tagTopics=False, keywords=[" AI ", "ai", "Rust"]), NOW
    )
    assert row["matchedKeywords"] == ["ai"] and row["topics"] == []


@pytest.mark.parametrize(
    "points,comments,age,velocity,ratio,signal",
    [
        (0, 0, 0, 0, 0, 0),
        (0, 2, 0, 0, 2, 0),
        (10, 0, 0, 40, 0, 40),
        (10, 10, 900, 40, 1, 80),
        (20, 5, 3600, 20, 0.25, 25),
        (1, 20, 7200, 0.5, 20, 1.5),
        (3, 1, 3600, 3, 0.333, 4),
    ],
)
def test_metrics(points, comments, age, velocity, ratio, signal):
    assert hn.metrics(points, comments, age) == dict(
        pointsPerHour=velocity, engagementRatio=ratio, signalScore=signal
    )


def test_source_parity():
    firebase = hn.normalize(STORY, hn.Options(), NOW)
    search = hn.normalize(HIT, hn.Options(feed="search"), NOW)
    assert firebase | {"feed": "search"} == search
    assert (
        search["author"] == "author" and search["id"] == 11 and search["comments"] == 5
    )


def test_schema():
    base = Path(__file__).parent / ".actor"
    config = json.loads((base / "actor.json").read_text())
    fields = config["storages"]["dataset"]["views"]["signals"]["transformation"][
        "fields"
    ]
    assert set(fields) == set(hn.normalize(STORY, hn.Options(), NOW))
    output = json.loads((base / config["output"]).read_text())
    assert (
        output["properties"]["stories"]["template"]
        == "{{links.apiDefaultDatasetUrl}}/items"
    )
    schema = json.loads((base / config["input"]).read_text())
    assert set(schema["properties"]) == set(hn.Options.model_fields)


def run_http(handler, fn):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fn(client)

    return asyncio.run(go())


@pytest.mark.parametrize("failure", [408, 429, 500, 502, 503, "bad json", "timeout"])
def test_retry(failure, pause):
    def handler(req):
        if pause.await_count > 1:
            return httpx.Response(200, json=[1])
        if failure == "timeout":
            raise httpx.ReadTimeout("test")
        if failure == "bad json":
            return httpx.Response(200, text="{")
        return httpx.Response(failure, headers={"Retry-After": "5"})

    assert run_http(handler, lambda c: hn.fetch(c, hn.SEARCH)) == [1]
    assert pause.await_args_list == [
        call(0.25),
        call(5 if isinstance(failure, int) else 1),
        call(0.25),
    ]


@pytest.mark.parametrize("code,count", [(400, 1), (404, 1), (503, 3), (429, 3)])
def test_error(code, count):
    handler = Mock(return_value=httpx.Response(code))
    with pytest.raises(httpx.HTTPStatusError):
        run_http(handler, lambda c: hn.fetch(c, hn.SEARCH))
    assert handler.call_count == count


def actor(home=False, ppe=False):
    a = Mock()
    a.is_at_home.return_value = home
    m = a.get_charging_manager.return_value
    m.get_pricing_info.return_value = SimpleNamespace(
        is_pay_per_event=ppe, per_event_prices={hn.EVENT: Decimal("0.003")}
    )
    m.is_event_charge_limit_reached.return_value = False
    a.charge = AsyncMock(
        return_value=SimpleNamespace(charged_count=1, event_charge_limit_reached=False)
    )
    a.push_data = AsyncMock()
    return a


def handler(req):
    if "stories.json" in req.url.path:
        return httpx.Response(200, json=[11, 11, 12])
    return httpx.Response(
        200, json=STORY | dict(id=int(req.url.path.split("/")[-1].split(".")[0]))
    )


def run(a, source=handler, **opts):
    return run_http(source, lambda c: hn.monitor(c, hn.Options(**opts), a, NOW))


@pytest.mark.parametrize("feed", ["top", "best", "new", "show", "ask"])
def test_feeds(feed):
    source = Mock(side_effect=handler)
    assert run(actor(), source, feed=feed) == 2
    assert (
        str(source.call_args_list[0].args[0].url) == hn.FIREBASE + feed + "stories.json"
    )
    assert source.call_count == 3


def test_search_pages():
    def pages(req):
        assert req.url.params["query"] == "AI"
        assert req.url.params["tags"] == "story"
        assert "points>=5" in req.url.params["numericFilters"]
        return httpx.Response(
            200,
            json={
                "nbPages": 2,
                "hits": [
                    HIT,
                    HIT | dict(objectID=str(11 + int(req.url.params["page"]))),
                ],
            },
        )

    a = actor(True, True)
    assert run(a, pages, feed="search", query="AI", minPoints=5) == 2
    assert a.charge.await_count == 2


@pytest.mark.parametrize("feed", ["search", "top"])
def test_malformed_feed(feed):
    with pytest.raises(ValueError):
        run(actor(), lambda req: httpx.Response(200, json={}), feed=feed)


@pytest.mark.parametrize("home,ppe", [(False, False), (False, True), (True, False)])
def test_bypass(home, ppe):
    a = actor(home, ppe)
    assert run(a, maxItems=1) == 1
    a.charge.assert_not_awaited()
    if not home:
        a.get_charging_manager.assert_not_called()


def test_key():
    a = actor(True, True)
    assert run(a, maxItems=1) == 1
    a.charge.assert_awaited_once_with(
        "story-monitored", count=1, idempotency_key="story-11"
    )


def test_no_budget():
    a = actor(True, True)
    a.get_charging_manager.return_value.is_event_charge_limit_reached.return_value = (
        True
    )
    source = Mock()
    assert run(a, source) == 0
    source.assert_not_called()
    a.charge.assert_not_awaited()


@pytest.mark.parametrize("charged", [0, 1])
def test_final_charge(charged):
    a = actor(True, True)
    a.charge.return_value = SimpleNamespace(
        charged_count=charged, event_charge_limit_reached=True
    )
    assert run(a) == charged
    assert a.push_data.await_count == charged
    assert a.charge.await_count == 1


def test_wrong_price():
    a = actor(True, True)
    a.get_charging_manager.return_value.get_pricing_info.return_value.per_event_prices = {}
    with pytest.raises(RuntimeError):
        run(a)
    a.charge.assert_not_awaited()


def test_charge_failure():
    a = actor(True, True)
    a.charge.side_effect = RuntimeError("unavailable")
    with pytest.raises(RuntimeError):
        run(a)
    a.push_data.assert_not_awaited()
