# Hacker News Tech Trend & Signal Monitor

Take a snapshot of a Hacker News feed, filter stories, and compare their discussion activity. Schedule repeated runs and join snapshots by `id` to track changes over time. Each run writes one default dataset in feed order. Sort by `signalScore` downstream for a ranked view.

## Example input

```json
{
  "feed": "search",
  "query": "compiler",
  "keywords": ["rust", "llvm"],
  "hoursBack": 720,
  "minPoints": 5,
  "minComments": 2,
  "maxItems": 20,
  "tagTopics": true
}
```

| Input | Default | Meaning |
|---|---|---|
| `feed` | `top` | One of `top`, `new`, `best`, `ask`, `show` ([Firebase](https://github.com/HackerNews/API)) or `search` ([Algolia HN](https://hn.algolia.com/api)) |
| `query` | empty | Up to 200 characters. Sent to Algolia for search, otherwise a case-insensitive substring of the title or domain |
| `keywords` | `[]` | Additional filter. At least one supplied substring must match the title or domain, case-insensitive. Up to 25 nonblank terms of 80 characters each |
| `hoursBack` | 72 | 1–8760 hours before the observation time, inclusive |
| `minPoints`, `minComments` | 0 each | Inclusive integer thresholds from 0 to 1,000,000 |
| `maxItems` | 25 | 1–200 distinct matches per run |
| `tagTopics` | true | Enable title and domain word rules for AI, MCP, LLM, DevTools, Security, Cloud and Data |

## Dataset and scoring

`stories` links to the dataset items. Each record contains integer `id`, `points`, `comments`, strings `feed`, `title`, `author`, `url`, `discussionUrl`, `domain`, UTC ISO 8601 timestamps `publishedAt`, `observedAt` (run start), and string arrays `matchedKeywords` (case folded) and `topics` (empty when disabled). Missing external links fall back to the HN discussion. Domains are lowercase hostnames without a leading `www.`. Missing counts default to zero.

Three numeric fields are rounded independently to three decimals after calculation.

- `pointsPerHour = points / max(ageHours, 0.25)` limits early spikes during the first 15 minutes.
- `engagementRatio = comments / max(points, 1)` measures discussion per point.
- `signalScore = pointsPerHour * (1 + min(engagementRatio, 2))` caps the discussion boost at 3×. A two-hour-old story with 40 points and 10 comments scores 25.

These are lifetime averages. Topics are heuristic and a high score can reflect controversy.

## Limits and operation

A Firebase snapshot inspects up to 500 IDs from the selected feed. Search reads up to ten pages of 100 stories, newest first. Results can be empty or incomplete as feeds change, filters narrow or indexing lags. Deleted, dead, malformed and future stories are skipped. The Actor never visits linked sites. It makes sequential public API requests at most four times per second with 12-second I/O timeouts and up to two retries for transient errors. Long scans need several minutes. A persistent API failure fails the run and earlier rows may remain.

Local and non-PPE runs skip event charging. Only a platform pay-per-event configuration with `story-monitored` priced at $0.003 per story enables the hook. The Actor checks the run budget before charging, uses the story ID as a run-scoped idempotency key and stops when the budget is exhausted. Charging and dataset writes are separate operations. A storage failure after charging may leave an unwritten row. No input can turn on pricing.

## Local development

Use Python 3.12 in a fresh virtual environment.

```sh
python -m pip install -r requirements.txt pytest
python -m pytest -q
mkdir -p storage/key_value_stores/default
printf '%s\n' '{"feed":"top","maxItems":10}' > storage/key_value_stores/default/INPUT.json
python main.py
```

Read local rows under `storage/datasets/default/`. The MIT license covers the code. HN submissions belong to their respective authors.

[RannyX on Apify](https://apify.com/rannyx) · [Live data monitors](https://rxlee123.github.io/#apify) · [7-in-1 Developer Suite ($49)](https://rxlee3.gumroad.com/l/memccg)
