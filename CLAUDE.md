# CVR tracker: rules for every Claude session

This repo is separate from the owner's other alert builds (`form4-tracker`, `tender-tracker`,
`rmt-monitor`). Keep them apart. **Don't change one build while working on another.**

## Non-negotiable rules (from the owner)
1. **Never lie or make anything up.** Only verified, real data from SEC EDGAR or another
   primary source. If something wasn't checked, say so.
2. **Say plainly** when unsure, when something won't work, or when data has gaps.
3. **Test against real past filings** and send a sample alert (title starts `[TEST]`) before
   switching on any change that affects alerts.
4. The owner is new to GitHub: give click-by-click steps.
5. Times shown to the owner are **US Eastern**.
6. ntfy topic names act like passwords: **never write them in any repo file** (repo is public).

## How it works (`cvr.py`, standard library only)
- EDGAR full-text search for "contingent value right(s)", one request per form type. Several
  types in one request gave incomplete counts when tested, so don't combine them.
- `classify()` decides what happened. Merger-contract boilerplate ("phantom stock"...),
  contracts attached as exhibits, risk-factor wording and accounts are filtered out.
- 10-Q/10-K/20-F and filings with accounts: only outcomes are checked, not "new deals".
- `watch_known()` checks open deals for 8-K items 1.02/2.01, which may not mention the CVR.
- Record dates are read only from explicit wording; otherwise "announced, but not read".
- SC TO / 14D9: only the first 30,000 characters (later pages retell rejected bids).
- New deals need a ticker; outcomes don't. CVRs going only to private sellers are skipped.
- `state/cvr_deals.json`: saved deals. `checked_by_hand: true` entries were read by Claude on
  2026-12-28. Status `ignore` silences a company (reason in `note`); remove it if the company
  later gives public shareholders a CVR.
- No stock prices (owner's decision). Chart button opens Yahoo Finance.
- A damaged state file stops the run on purpose, so it never re-alerts everything.

## Secrets (GitHub Actions)
`NTFY_CVR_TOPIC` and `SEC_USER_AGENT` ("Name email").

## Owner's decisions (2026-12-28)
All events; all four CVR types; skip new deals with no ticker; follow deals active since
August 2026; about-hourly checks; reminders 30 and 7 days ahead; overlap with the tender
tracker is fine.
