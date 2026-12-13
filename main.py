"""Bounded Hacker News snapshots from public story APIs."""

import asyncio
import re
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from apify import Actor
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

FIREBASE = "https://hacker-news.firebaseio.com/v0/"
SEARCH = "https://hn.algolia.com/api/v1/search_by_date"
EVENT = "story-monitored"
TOPICS = {
    "AI": r"ai|machine learning|artificial intelligence|openai|anthropic",
    "MCP": r"mcp|model context protocol",
    "LLM": r"llms?|large language models?|gpt|claude|llama",
    "DevTools": r"github|git|compiler|ide|sdk|cli|debugger|devtools",
    "Security": r"security|privacy|encryption|cve",
    "Cloud": r"cloud|aws|azure|gcp|kubernetes|serverless",
    "Data": r"database|sql|postgresql|analytics",
}
Keyword = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
]


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    feed: Literal["top", "new", "best", "ask", "show", "search"] = "top"
    query: str = Field(default="", max_length=200)
    keywords: list[Keyword] = Field(default_factory=list, max_length=25)
    hoursBack: int = Field(default=72, ge=1, le=8760)
    minPoints: int = Field(default=0, ge=0, le=1000000)
    minComments: int = Field(default=0, ge=0, le=1000000)
    maxItems: int = Field(default=25, ge=1, le=200)
    tagTopics: bool = True

    @field_validator("keywords")
    @classmethod
    def distinct(cls, values):
        return list(dict.fromkeys(s.casefold() for s in values))


def metrics(points, comments, age_seconds):
    velocity = points / max(age_seconds / 3600, 0.25)
    ratio = comments / max(points, 1)
    return dict(
        pointsPerHour=round(velocity, 3),
        engagementRatio=round(ratio, 3),
        signalScore=round(velocity * (1 + min(ratio, 2)), 3),
    )


def normalize(raw, opts, now):
    search = opts.feed == "search"
    if not isinstance(raw, dict) or raw.get("dead") or raw.get("deleted"):
        return None
    if not search and raw.get("type") != "story":
        return None
    title = raw.get("title")
    sid = str(raw.get("objectID" if search else "id"))
    if (
        not re.fullmatch("[1-9][0-9]{0,17}", sid)
        or not isinstance(title, str)
        or not title.strip()
    ):
        return None
    stamp = raw.get("created_at_i" if search else "time")
    points = raw.get("points" if search else "score") or 0
    comments = raw.get("num_comments" if search else "descendants") or 0
    if any(type(v) is not int for v in (stamp, points, comments)):
        return None
    age = now - stamp
    if (
        not 0 <= age <= opts.hoursBack * 3600
        or points < opts.minPoints
        or comments < opts.minComments
    ):
        return None
    discussion = f"https://news.ycombinator.com/item?id={sid}"
    url = raw.get("url") or discussion
    try:
        parsed = urlsplit(url) if isinstance(url, str) else None
        if (
            not parsed
            or parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
        ):
            raise ValueError
        domain = parsed.hostname.removeprefix("www.")
    except ValueError:
        url, domain = discussion, "news.ycombinator.com"
    text = f"{title} {domain}".casefold()
    if not search and opts.query.casefold() not in text:
        return None
    matches = [k for k in opts.keywords if k in text]
    if opts.keywords and not matches:
        return None
    tags = (
        [
            tag
            for tag, pattern in TOPICS.items()
            if re.search(rf"\b(?:{pattern})\b", text)
        ]
        if opts.tagTopics
        else []
    )
    return dict(
        id=int(sid),
        feed=opts.feed,
        title=title.strip(),
        author=raw.get("author" if search else "by") or "",
        url=url,
        discussionUrl=discussion,
        domain=domain,
        points=points,
        comments=comments,
        publishedAt=datetime.fromtimestamp(stamp, UTC).isoformat(),
        observedAt=datetime.fromtimestamp(now, UTC).isoformat(),
        topics=tags,
        matchedKeywords=matches,
        **metrics(points, comments, age),
    )


async def fetch(client, url, **params):
    for attempt in range(3):
        await asyncio.sleep(0.25)
        try:
            response = await client.get(url, params=params)
            response.raise_for_status()
            return response.json()
        except (httpx.TransportError, httpx.HTTPStatusError, ValueError) as exc:
            delay = 2**attempt
            if isinstance(exc, httpx.HTTPStatusError):
                if (
                    response.status_code not in (408, 429)
                    and response.status_code < 500
                ):
                    raise
                retry = response.headers.get("Retry-After", "")
                if retry:
                    if not retry.isdecimal() or int(retry) > 60:
                        raise
                    delay = max(delay, int(retry))
            if attempt == 2:
                raise
            await asyncio.sleep(delay)


async def candidates(client, opts, now):
    if opts.feed == "search":
        filters = f"created_at_i>={now - opts.hoursBack * 3600},points>={opts.minPoints},num_comments>={opts.minComments}"
        for page in range(10):
            data = await fetch(
                client,
                SEARCH,
                tags="story",
                query=opts.query,
                numericFilters=filters,
                page=page,
                hitsPerPage=100,
            )
            if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
                raise ValueError("Invalid search result")
            for hit in data["hits"]:
                yield hit
            if not data["hits"] or page + 1 >= data["nbPages"]:
                break
    else:
        ids = await fetch(client, f"{FIREBASE}{opts.feed}stories.json")
        if not isinstance(ids, list):
            raise ValueError("Invalid Firebase feed")
        for sid in dict.fromkeys(ids[:500]):
            if type(sid) is int and sid > 0:
                yield await fetch(client, f"{FIREBASE}item/{sid}.json")


async def monitor(client, opts, actor, now):
    manager = actor.get_charging_manager() if actor.is_at_home() else None
    pricing = manager.get_pricing_info() if manager else None
    ppe = pricing and pricing.is_pay_per_event
    if ppe and pricing.per_event_prices.get(EVENT) != Decimal("0.003"):
        raise RuntimeError("Unexpected story event configuration")
    seen = set()
    if ppe and manager.is_event_charge_limit_reached(EVENT):
        return 0
    async for raw in candidates(client, opts, now):
        row = normalize(raw, opts, now)
        if not row or row["id"] in seen:
            continue
        if ppe:
            if manager.is_event_charge_limit_reached(EVENT):
                break
            result = await actor.charge(
                EVENT, count=1, idempotency_key=f"story-{row['id']}"
            )
            if result.charged_count != 1:
                break
        await actor.push_data(row)
        seen.add(row["id"])
        if len(seen) >= opts.maxItems or (ppe and result.event_charge_limit_reached):
            break
    return len(seen)


async def main():
    async with Actor:
        raw = await Actor.get_input()
        opts = Options.model_validate({} if raw is None else raw)
        async with httpx.AsyncClient(
            timeout=12, headers={"User-Agent": "hn-tech-trend-monitor/1.0"}
        ) as client:
            count = await monitor(client, opts, Actor, int(time.time()))
            Actor.log.info("Saved %d distinct stories", count)


if __name__ == "__main__":
    asyncio.run(main())
