# Vendor review desk (PS-2: vendor onboarding)

A working process that takes a vendor submission (JSON) and returns **approved / pending / rejected**
with visible reasoning, a vendor-facing reply, and internal notes. No pip installs: Python 3.8+ standard library only.

## Run it

```bash
cd vendor-onboarding
python3 app.py
# open http://127.0.0.1:8000
```

Optional settings: `PORT=9000 python3 app.py`, `STAGE_DELAY=0 python3 app.py` (instant runs; default 0.8 s per stage so the live view is watchable).

## Check it works (3 minutes)

1. **Review a vendor** tab. The happy path sample is preloaded. Select **Run review**.
   You should see 7 stages complete one by one, then a green **Approved** verdict (risk 0).
2. Select each edge-case sample and run it:

| Sample | Expected | What proves it works |
|---|---|---|
| Happy path | Approved | 14 checks pass, no duplicates |
| Edge 1: messy but legitimate | Approved | Lowercase GSTIN with spaces, `Pvt. Ltd.` vs `PRIVATE LIMITED`, lowercase IFSC all normalise and match. No false rejection |
| Edge 2: incomplete and inconsistent | Pending | One reply listing 6 specific fixes (see below) |
| Edge 3: clean but fraudulent | Rejected | Every field is valid; bank account already belongs to another vendor. Vendor gets a neutral reply, internal notes get the fraud detail |

3. **History** tab: stats, filter by outcome, select any row to reopen its full audit trail.
   **Run all samples** fills the dashboard in one click.
4. Paste broken JSON in the editor to see input validation; delete fields from a sample to see the completeness checks.

## The process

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

Each check has an outcome: `pass`, `info`, `warn`, `fix` (vendor can fix it), `review` (human needed, vendor not told why), `block` (hard stop).

**Decision rules** (shown on every run):
- R1 any `block` -> **Rejected**
- R2 any `fix` or `review` -> **Pending**
- R3 two or more `warn` -> **Pending** (human review)
- R4 otherwise -> **Approved**

## Edge cases and why they were chosen

1. **Messy but legitimate (should approve).** The expensive failure in onboarding is not only letting fraud through, it is rejecting honest vendors over formatting. Name matching ignores case, punctuation, word order and legal suffixes (Pvt Ltd = Private Limited), and IDs are cleaned before validation.
2. **Incomplete and inconsistent (should pend with a precise checklist).** Several independent problems at once, each turned into a specific request: UK-format VAT number for a German company, IBAN that fails its checksum, a personal bank account for a company, a missing VAT certificate, an expired register extract, a webmail contact. The vendor gets one consolidated email instead of six rounds of back-and-forth.
3. **Clean but fraudulent (should reject quietly).** Per-field validation passes everything. Only cross-referencing against the vendor master shows the bank account belongs to Harborline Logistics (V-1001). That is the classic vendor-impersonation / payment-diversion pattern. The vendor reply is deliberately neutral so the process does not tip off a fraudster; details go to internal notes.

## Design choices worth saying out loud

- **Deterministic rules, not an LLM, make the decision.** Every outcome is reproducible and explainable line by line. That matters for an audit trail and for payment-fraud controls. An LLM would be a sensible add-on for reading unstructured attachments (scanned certificates) or polishing the vendor email, but not for the approve/reject call.
- **Fixable vs suspicious are separated.** A typo (`fix`) is a request to the vendor. A collision with another vendor (`block` / `review`) is an internal escalation and is never disclosed in the reply (`internal: true`).
- **Failure never crashes a run.** An unexpected error inside a stage becomes an internal `review` finding, so a human sees it rather than the vendor getting a wrong answer.
- **Zero dependencies.** Nothing to install or break before a live demo. State lives in a local SQLite file (`data/runs.db`).

## Assumptions (note these for the interview)

- Input is structured JSON, as the problem statement lets candidates choose the submission format. Document *contents* are represented by metadata (type, dates, name on document); reading real PDFs/scans would be a stage-1 extension.
- Supported country rule packs: US, IN, GB, DE. Other countries are flagged as a warning needing manual verification, not silently passed.
- The vendor master and sanctions list are small mock files in `data/`. In production these would be the ERP and a screening provider.
- Name match threshold is 0.85 similarity after normalisation. Thresholds sit at the top of `engine.py`.
- Approval does not write a vendor record back to the master (simulated in the "next step" text).
- GSTIN, IBAN and ABA checks use the real public checksum algorithms. EIN and VAT checks are format-only (no registry lookup).

## What I would build next

Read real PDF/scan attachments (OCR + LLM extraction) feeding the same rules; live registry lookups (VIES for EU VAT, IRS TIN matching, GST portal); vendor resubmission linked to the original run; a human-review queue with approve/reject buttons for `review` cases; email delivery of the vendor reply.

## Files

```
app.py                  server, API, SQLite history, background runs
engine.py               all rules, stages, decision logic, vendor message
static/index.html       UI: live run view, history dashboard, run detail
data/vendor_master.json mock existing vendors (for duplicate / fraud detection)
data/sanctions_list.json fictional watchlist
samples/*.json          happy path + 3 edge cases (index.json holds titles/expectations)
```

## 5-minute demo outline

1. (0:30) State the problem and the three outcomes.
2. (1:15) Run the happy path. Narrate the 7 stages and open the decision rules.
3. (1:15) Run Edge 2: show the single consolidated vendor email and the wrong-country VAT detection.
4. (1:30) Run Edge 3: show that every field passes, the cross-reference catches it, and the vendor email stays neutral while internal notes carry the fraud detail.
5. (0:30) History tab; mention Edge 1 (no false rejects), the design choices and the next steps.
