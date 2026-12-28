# CVR Tracker

Watches SEC EDGAR for **contingent value rights (CVRs)** and sends phone alerts through **ntfy**.
A CVR is a promise of more money later if something happens (a drug approval, a sales target,
the sale of an old asset).

| Alert | Meaning |
|---|---|
| NEW / PROPOSED / REJECTED | A deal or dividend that gives shareholders a CVR, an unsigned proposal, or a proposal the board turned down |
| RECORD DATE | The date you must own the stock by to get the CVR |
| CLOSED / TERMINATED / AMENDED | The deal finished, was called off, or changed |
| HIT / PAYMENT | A milestone was achieved, or money was paid or is about to be |
| WARNING / MISSED / ENDED | The company says a payout looks unlikely, a milestone was missed, or the CVR expired |
| DEADLINE | 30 and 7 days before a deadline in `state/cvr_deals.json` |

Each alert quotes the filing word for word and has Filing and Chart buttons.

## Honest limitations
- Text is read by pattern matching. Anything not found says "not found". **Always open the filing.**
- Many milestone results appear only in a 10-Q or 10-K, weeks or months later. Some buyers,
  especially foreign or private ones, may never file them. **Some outcomes will be missed.**
- Deals whose CVR never uses the words "contingent value right" are missed.
- Terms that are only in the attached contract show as "not found".
- The saved deal list starts with CVR activity from August 2026.
- GitHub runs the schedule roughly hourly.
- No stock prices are checked. This is information, not investment advice.

## Test without sending
```
SEC_USER_AGENT="Name email" python3 cvr.py --no-send --test-filing \
  https://www.sec.gov/Archives/edgar/data/1649904/000110465926137100/0001104659-26-137100-index.htm
```
