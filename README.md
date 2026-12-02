# Vendor Onboarding Review Desk

A small service that takes a vendor onboarding submission in JSON input and decides whether to approve it, hold it for
more information, or reject it - with the reasoning for that decision visible at every step.

Vendor onboarding is normally a manual slog: someone checks a form against a tax registry's format rules,
cross-checks the bank details, matches names across documents, and looks for anything that resembles an
existing vendor under a different name. This project automates that review end to end: a submission goes
in as JSON, it passes through seven checking stages, and it comes out the other side as a status, a
reply to send the vendor, and a set of internal notes for anything that needs a human.

Python 3.8+, standard library only - nothing to install.

## Running it locally

```bash
cd vendor-onboarding
python3 app.py
# open http://127.0.0.1:8000
```

Environment variables, both optional:

- `PORT` - defaults to 8000
- `STAGE_DELAY` - seconds paused between stages so the live view is easy to watch; defaults to 0.8, set to 0 for instant runs

## Trying it out

The **Review a vendor** tab has four sample submissions preloaded, or you can paste your own JSON into the
editor and run it directly.

| Sample                      | Outcome  | Why                                                                                                                                                                                                              |
| --------------------------- | -------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Happy path                  | Approved | A clean US vendor; every check passes                                                                                                                                                                            |
| Messy but legitimate        | Approved | An Indian vendor with inconsistent capitalisation, spacing, and a `Pvt. Ltd.` vs `PRIVATE LIMITED` mismatch - the normalisation logic reconciles these rather than rejecting a legitimate vendor over formatting |
| Incomplete and inconsistent | Pending  | A German vendor with a UK-shaped VAT number, a mistyped IBAN, a personal bank account, a missing certificate, and a free webmail address - returns one consolidated list of what's needed                        |
| Clean but fraudulent        | Rejected | Every field passes its individual check; only cross-referencing against existing vendor records reveals the bank account is already registered to someone else                                                   |

The **History** tab shows every run so far, filterable by outcome, with a link into the full audit trail
for each one. **Run all samples** replays all four in one click.

## How a submission is processed

```
submission JSON
  1 Intake and completeness   required fields, email format, country supported?
  2 Normalisation             names (case/punctuation/legal suffix), tax ID, bank reference
  3 Tax registration          format per country (US EIN, IN GSTIN + mod-36 checksum + PAN cross-check, GB/DE VAT)
                              wrong-country detection ("this looks like a UK VAT number")
  4 Bank details              IBAN mod-97, US ABA checksum, IN IFSC + account format,
                              bank country vs company country, account holder vs legal name
  5 Compliance documents      required set per country, expiry, name-on-document match
  6 Cross-reference           sanctions screen, bank/tax/name collisions vs vendor master, email domain sanity
  7 Decision and reply        4 deterministic rules -> status, risk score, vendor email, internal notes
```

Every check resolves to one of six outcomes: `pass`, `info` (no bearing on the decision, just a note),
`warn` (a minor signal), `fix` (something the vendor can correct), `review` (needs a human; the vendor
isn't told why), or `block` (a hard stop).

The final status is decided by four rules, applied in order:

1. Any `block` -> **Rejected**
2. Any `fix` or `review` -> **Pending**
3. Two or more `warn` -> **Pending**, routed to a human reviewer
4. Otherwise -> **Approved**

## Why these particular edge cases

Most of the risk in vendor onboarding isn't in the obvious cases - it's in the two failure modes that
look identical on the surface but need opposite handling:

- **Rejecting a legitimate vendor over formatting.** A vendor whose name, tax ID, or bank details are
  technically fine but written inconsistently (different capitalisation, "Pvt Ltd" vs "Private Limited",
  spaces in an ID) shouldn't fail just because a naive string match doesn't recognise it. Name comparison
  here normalises case, punctuation, word order, and legal suffixes before comparing, specifically so this
  doesn't happen.
- **Approving a vendor that looks fine but isn't.** A submission can pass every individual field check
  and still be fraudulent - the giveaway is usually only visible when you cross-reference it against
  other vendors already on file (same bank account under a different name is the classic pattern). This
  is why cross-referencing is its own stage, separate from field-level validation.

## A few design decisions

- **The decision is made by explicit rules, not a model call.** Every outcome can be traced back to a
  specific check and a specific rule, which matters for anything touching payments or compliance. A
  model is a better fit for reading unstructured attachments or drafting prose, not for the approve/reject
  call itself.
- **What's disclosed to the vendor and what stays internal are kept separate.** A typo becomes a request
  back to the vendor. A sanctions hit or a bank-account collision becomes an internal note only - the
  vendor gets a neutral reply, so the process doesn't tip off anyone it's flagged as suspicious.
- **A stage failing doesn't crash the run.** An unexpected error inside any stage is converted into an
  internal review item rather than an exception, so a submission always ends in a definite state.

## Known limitations

- The submission format is structured JSON; attached documents are represented by metadata (type, dates,
  name recorded on the document) rather than parsed from an actual PDF or scan.
- Tax ID and bank-detail rules are implemented for four countries (US, IN, GB, DE); anything else is
  flagged for manual review rather than silently passed.
- The vendor master and sanctions list in `data/` are small illustrative files, not a live registry or
  screening provider.
- GSTIN, IBAN, and US ABA routing numbers are checked against their real public checksum algorithms. EIN
  and VAT numbers are checked for format only, not verified against a registry.
- History is stored in a local SQLite file (`data/runs.db`); it resets if the file is deleted or the
  deployment's disk is reset.

## Project layout

```
app.py                  server, API, SQLite history, background runs
engine.py               all rules, stages, decision logic, vendor message
static/index.html       UI: live run view, history dashboard, run detail
data/vendor_master.json mock existing vendors (for duplicate / fraud detection)
data/sanctions_list.json fictional watchlist
samples/*.json          happy path + 3 edge cases (index.json holds titles and expected outcomes)
```
