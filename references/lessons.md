# Traps that already cost time (first live run, 30 Sep 2026, 1,095 med spas)

**treg**
- **The agent token has a daily call cap (was 2,000/day).** One business = 7 calls (1 lookup + 6 searches). The first run hit it after ~300 businesses; 757 calls came back 429. Ask the human to raise the cap in the treg dashboard before a big run, or let it resume after the reset.
- **A refused call is not "not found".** The first version stored 721 capped businesses as `geocode_failed` and would never have retried them. Now: any API refusal = `error` (retried), and the first 429 stops the run.
- Maps search pages in steps of 20 (`start=0,20,40`). Cost $0.00015/success, failures free.
- `treg.people.email.verify` routes between providers with different vocabularies (`valid/valid-risky/invalid` vs `ok/catch_all/accept_all`); `verdict()` normalises both.
- **A Google/Microsoft identity check fails info@/hello@ that are groups or aliases** (`reasonCode: invalid_identity_provider`) though they receive mail. For generic inboxes that verdict is `risky`, not `invalid`.

**Websites**
- ~58% of sites list an email; about half are generic. A named owner appears on roughly a third (more with the LLM read).
- Team pages put the name and the title on separate lines ("Dana Van Holt, FNP" / "Founder/Co-Owner"); surnames can be two words.
- Junk that looks like email: `logo@2x.png`, `x@sentry.wixpress.com`, `first.last@company.com`, `example@mysite.com`, font authors' addresses in CSS, `%20name@`, `info@www.domain.com`.
- A Gmail named after the business (`704aesthetics@gmail.com`) is their front desk, not a person.
- A substring is not a name match: "ed" is inside "medspa". A surname-only Gmail may be a spouse's.
- **Owner emails printed on their own site can be dead** (one came back invalid on the first run). Verify everything.
- Some sites have broken TLS certificates; reading the public page without verification is fine.

**Running**
- Don't hammer a self-hosted verifier (Reacher): 8 parallel checks made every call time out. Keep it to 2.
- Piping test output (`pytest | tail`) hides a failing exit code; a failing test got committed that way.
- Results per metro vary a lot; pilot 20 first (`rank --limit 20`) and read `report` before spending on the rest.
