---
name: local-visibility-prospecting
description: Find well-reviewed local businesses that DON'T show up when people nearby search Google Maps, get the owner's contact from the business's own website, verify it, and produce a 4-step cold email sequence whose opening line is built from that business's own measured searches, plus a checkable rank map per lead. Use for any local vertical (med spas first; dentists, clinics, trades via a vertical config) when asked to prospect local businesses for SEO / local visibility / GEO / "get found" outreach. Never sends email. Complements local-geo-prospecting (that one targets businesses with NO website).
---

# Local visibility prospecting

One job: turn "businesses in these metros" into **verified owner contacts + ready-to-send emails + a rank map each**, where every fact in the email is measured, never invented.

```
source (Maps, per metro) ─► rank (6 neighbourhood searches) ─► contacts (own website) ─► verify ─► emails + maps ─► STOP: human reviews & sends
```

## Before you start: ask the human only this
1. **Vertical**: an existing `verticals/<name>.json` (e.g. `medspa`), or make one from `verticals/_template.json`
   (search words customers type, business noun, floor). Show them the config's `_why` notes.
2. **Metros**: e.g. `"Austin, Texas; Tampa, Florida"`, OR a CSV they already have (`name,website,address,city`).
3. **Sender first name** for the sign-off (or leave it as `{{sender_first_name}}` for their sending tool).

Everything else has a decided default; see `references/decisions.md`. Don't re-litigate them unless the human asks.

## Requirements
- Python 3.10+, **stdlib only** (nothing to install).
- `TREG_TOKEN` env var **or** a logged-in `treg` CLI (https://treg.to). Spend ~ **$0.001 per business ranked + ~$0.0015 per email verified**.
- Optional `ANTHROPIC_API_KEY`: reads owner names off About/Team pages (better yield). Without it a line-pattern fallback runs (finds "Jane Doe, NP / Founder" team cards; lower yield). Either way **a name only counts if it is literally on the page**.

## Run it
```bash
S=~/.agents/skills/local-visibility-prospecting/scripts/lvp.py
python3 $S init   --project ./lvp-<client>-<vertical> --vertical medspa
python3 $S run    --project ./lvp-<client>-<vertical> --metros "Austin, Texas; Tampa, Florida" --sender Andy
#   or: --csv existing.csv instead of --metros
python3 $S report --project ./lvp-<client>-<vertical>
```
Single stages: `source | import | rank | contacts | verify | emails | maps | report` (each takes `--project`; `rank/contacts` take `--workers`, `--limit`).
**Every stage is resumable**: re-run the same command and it skips finished rows and retries errored ones.
Pilot first: `rank --limit 20`, look at `report`, then run the rest.

## What you hand back
- `out/leads.csv`: one row per sendable lead (owner name, email, contact type, rating, reviews, the measured facts).
- `out/emails.csv`: 4 rows per lead (step, delay_days, thread new/reply, subject, body), spintax resolved per lead.
- `out/maps/<domain>.html`: the map E1 offers ("want me to send you the map?"), with a Google Maps link per search.
  PNG for attaching: `"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless=new --window-size=800,1500 --screenshot=map.png file://$PWD/out/maps/<domain>.html`
- The `report` numbers: places, ranked, qualified, contacts by type, verified, sendable, spend.

Show the human **3 rendered E1s and one map** before they load anything into a sending tool.

## Hard rules
- **Never send.** Output stops at files. Activation/sending is the human's call, in their own tool.
- **Never invent a fact.** The opener only says "more than any of them" when it is true; rivals, ranks, counts are from the stored searches.
- **Only verified addresses are sendable** (`verify=valid`; `risky` only if `accept_risky_email: true` in the config). Addresses printed on the business's own site can be dead.
- **No price, guarantee, or fast-results promise in any email.** SEO takes months; the copy says so.
- **Respect treg's daily cap.** On a 429 the run stops itself; re-run after the reset. A refused call is an *error* (retried), never "not found".
- Don't commit `out/*.csv` to git: they hold personal emails.

## Files
- `scripts/lvp.py`: the pipeline. `scripts/test_lvp.py`: `python3 scripts/test_lvp.py` (no network, no spend; run after any edit).
- `verticals/medspa.json`: med spa config + copy. `verticals/_template.json`: start a new vertical here.
- `references/decisions.md`: every default and why (from the 30 Sep 2026 grilling). Read before changing a default.
- `references/lessons.md`: traps that already cost time. Read before debugging.
