"""
engine.py - vendor onboarding rules engine (Python standard library only).

Pipeline (7 stages):
  1 intake      completeness + basic sanity
  2 normalize   canonical forms for names / tax IDs / bank refs
  3 tax         tax-ID format + checksum, per country
  4 bank        bank-detail validation + account-holder vs legal-name match
  5 docs        required documents, expiry, name-on-document
  6 crossref    sanctions screen, duplicate / fraud-pattern detection, email sanity
  7 decision    deterministic rules -> approved | pending | rejected + vendor reply

Every check returns an "outcome":
  pass    all good
  info    FYI only
  warn    small risk signal (2+ warnings => human review)
  fix     vendor can fix it -> status PENDING, we ask the vendor
  review  needs a human, vendor is NOT told why -> status PENDING
  block   hard stop -> status REJECTED
Checks flagged internal=True never appear in the vendor-facing message
(e.g. fraud signals and sanctions hits must not be disclosed to the submitter).
"""
import difflib
import json
import os
import re
import time
import unicodedata
from datetime import date, datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")

SUPPORTED = {"US", "IN", "GB", "DE"}
COUNTRY_NAMES = {"US": "United States", "IN": "India", "GB": "United Kingdom", "DE": "Germany"}
IBAN_COUNTRIES = {"DE", "GB"}
IBAN_LEN = {"DE": 22, "GB": 22}
FREE_EMAIL = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "proton.me",
              "protonmail.com", "icloud.com", "aol.com", "rediffmail.com"}
LEGAL_SUFFIXES = {"ltd", "limited", "llc", "inc", "incorporated", "corp", "corporation", "gmbh",
                  "pvt", "private", "co", "company", "llp", "plc", "ag", "sa", "bv", "srl", "lp",
                  "the", "and", "of"}

REQUIRED_FIELDS = [
    ("company.legal_name", "legal company name"),
    ("company.country", "country of registration"),
    ("company.address", "registered address"),
    ("contact.name", "contact name"),
    ("contact.email", "contact email"),
    ("tax.tax_id", "tax ID"),
    ("bank.account_holder", "bank account holder name"),
    ("bank.country", "bank country"),
]

TAX_PATTERNS = {
    "US": ("EIN", re.compile(r"^\d{2}-\d{7}$")),
    "IN": ("GSTIN", re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")),
    "GB": ("VAT number", re.compile(r"^GB(\d{9}|\d{12})$")),
    "DE": ("VAT number (USt-IdNr.)", re.compile(r"^DE\d{9}$")),
}
PAN_RE = re.compile(r"^[A-Z]{5}\d{4}[A-Z]$")
IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
GST_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

DOC_LABELS = {
    "incorporation_certificate": "certificate of incorporation / trade register extract",
    "bank_letter": "bank confirmation letter",
    "w9": "IRS Form W-9",
    "gst_certificate": "GST registration certificate",
    "vat_certificate": "VAT registration certificate",
}
COUNTRY_DOCS = {"US": ["w9"], "IN": ["gst_certificate"], "GB": ["vat_certificate"], "DE": ["vat_certificate"]}
BASE_DOCS = ["incorporation_certificate", "bank_letter"]
NAME_MATCH_THRESHOLD = 0.85


# --------------------------------------------------------------------------- helpers
def _load(name):
    with open(os.path.join(DATA, name), encoding="utf-8") as f:
        return json.load(f)


def check(label, outcome, detail="", ask=None, internal=False):
    return {"label": label, "outcome": outcome, "detail": detail, "ask": ask, "internal": internal}


def g(sub, path):
    """Safe nested getter -> stripped string ('' if missing / wrong type)."""
    cur = sub
    for part in path.split("."):
        if not isinstance(cur, dict):
            return ""
        cur = cur.get(part)
    return "" if cur is None else str(cur).strip()


def name_tokens(s):
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode()
    s = s.lower().replace("&", " and ")
    tokens = re.sub(r"[^a-z0-9]+", " ", s).split()
    stripped = [t for t in tokens if t not in LEGAL_SUFFIXES]
    return stripped or tokens


def name_similarity(a, b):
    """0..1. Ignores case, punctuation, word order and legal suffixes (Pvt Ltd == Private Limited)."""
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb:
        return 0.0
    sa, sb = " ".join(sorted(ta)), " ".join(sorted(tb))
    if sa == sb:
        return 1.0
    small, big = (set(ta), set(tb)) if len(ta) <= len(tb) else (set(tb), set(ta))
    if len(small) >= 2 and small <= big:
        return 0.9
    return difflib.SequenceMatcher(None, sa, sb).ratio()


def normalize_tax(country, raw):
    s = re.sub(r"[\s.\-]", "", str(raw)).upper()
    if country == "US" and re.fullmatch(r"\d{9}", s):
        return f"{s[:2]}-{s[2:]}"
    return s


def gstin_checksum_ok(gstin):
    if len(gstin) != 15 or any(c not in GST_CHARS for c in gstin):
        return False
    total = 0
    for i, ch in enumerate(gstin[:14]):
        prod = GST_CHARS.index(ch) * (1 if i % 2 == 0 else 2)
        total += prod // 36 + prod % 36
    return GST_CHARS[(36 - total % 36) % 36] == gstin[14]


def iban_valid(iban):
    s = iban.replace(" ", "").upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", s):
        return False
    rearranged = s[4:] + s[:4]
    return int("".join(str(int(c, 36)) for c in rearranged)) % 97 == 1


def aba_valid(routing):
    if not re.fullmatch(r"\d{9}", routing):
        return False
    d = [int(c) for c in routing]
    return (3 * (d[0] + d[3] + d[6]) + 7 * (d[1] + d[4] + d[7]) + (d[2] + d[5] + d[8])) % 10 == 0


def clean_id(s):
    return re.sub(r"[\s-]", "", str(s)).upper()


def bank_ref(sub, bank_country):
    """Canonical bank identifier used for duplicate detection."""
    b = lambda k: clean_id(g(sub, "bank." + k))
    if bank_country in IBAN_COUNTRIES:
        return b("iban")
    if bank_country == "US":
        return f"{b('routing_number')}-{b('account_number')}" if b("account_number") else ""
    return b("account_number")


def parse_date(s):
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def domain_of(url_or_email):
    s = str(url_or_email).strip().lower()
    if "@" in s:
        return s.split("@")[-1]
    s = re.sub(r"^[a-z]+://", "", s)
    s = s.split("/")[0]
    return s[4:] if s.startswith("www.") else s


# --------------------------------------------------------------------------- stage 1
def stage_intake(ctx):
    sub, checks = ctx["sub"], []
    if not isinstance(sub, dict):
        return [check("Submission readable", "fix", "The submission is not a JSON object.",
                      ask="Your onboarding form could not be read. Please resubmit it.")]
    missing = [(p, lbl) for p, lbl in REQUIRED_FIELDS if not g(sub, p)]
    if not missing:
        checks.append(check("Required fields", "pass", f"All {len(REQUIRED_FIELDS)} required fields are present."))
    for path, lbl in missing:
        checks.append(check(f"Missing: {lbl}", "fix", f"'{path}' is empty or absent.",
                            ask=f"Please provide your {lbl}."))
    email = g(sub, "contact.email")
    if email:
        if re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            checks.append(check("Contact email format", "pass", email))
        else:
            checks.append(check("Contact email format", "fix", f"'{email}' is not a valid email address.",
                                ask="Please provide a valid contact email address."))
    country = g(sub, "company.country").upper()
    if country and country not in SUPPORTED:
        checks.append(check("Country rule pack", "warn",
                            f"No automated tax/bank rules for '{country}'. Generic checks only - verify manually.",
                            ask=None))
    elif country:
        checks.append(check("Country rule pack", "pass", f"{COUNTRY_NAMES[country]} rules loaded."))
    return checks


# --------------------------------------------------------------------------- stage 2
def stage_normalize(ctx):
    sub, n = ctx["sub"], ctx["n"]
    n["country"] = g(sub, "company.country").upper()
    n["bank_country"] = g(sub, "bank.country").upper()
    n["tax_id"] = normalize_tax(n["country"], g(sub, "tax.tax_id"))
    n["bank_ref"] = bank_ref(sub, n["bank_country"])
    docs = sub.get("documents") if isinstance(sub, dict) else None
    ctx["docs"] = [d for d in docs if isinstance(d, dict)] if isinstance(docs, list) else []
    out = []
    legal, holder = g(sub, "company.legal_name"), g(sub, "bank.account_holder")
    if legal:
        out.append(check("Legal name", "info", f"'{legal}' -> '{' '.join(name_tokens(legal))}' (legal suffixes, case, punctuation removed)"))
    if holder:
        out.append(check("Account holder", "info", f"'{holder}' -> '{' '.join(name_tokens(holder))}'"))
    raw_tax = g(sub, "tax.tax_id")
    if raw_tax:
        out.append(check("Tax ID", "info", f"'{raw_tax}' -> '{n['tax_id']}'"))
    if n["bank_ref"]:
        out.append(check("Bank identifier", "info", f"Canonical reference: {n['bank_ref']}"))
    out.append(check("Documents received", "info", f"{len(ctx['docs'])} document(s): " +
                     (", ".join(str(d.get('type', '?')) for d in ctx["docs"]) or "none")))
    return out


# --------------------------------------------------------------------------- stage 3
def stage_tax(ctx):
    sub, n = ctx["sub"], ctx["n"]
    c, tid, raw = n["country"], n["tax_id"], g(sub, "tax.tax_id")
    if not c or not tid:
        return [check("Tax ID validation", "info", "Skipped - country or tax ID missing (already requested).")]
    if c not in TAX_PATTERNS:
        return [check("Tax ID validation", "warn", f"No format rules for '{c}'. Needs manual verification.")]
    label, pat = TAX_PATTERNS[c]
    checks = []
    if not pat.match(tid):
        others = [k for k, (_, p) in TAX_PATTERNS.items() if k != c and p.match(tid)]
        detail = f"'{raw}' is not a valid {label} for {c}."
        hint = ""
        if others:
            hint = f" It matches the format used in {', '.join(others)}."
            detail += hint + " The vendor may have entered a tax ID from another country."
        return [check(f"{label} format ({c})", "fix", detail,
                      ask=f"The {label} you entered ('{raw}') is not valid for {COUNTRY_NAMES[c]}.{hint} "
                          f"Please send the correct {label} registered in {COUNTRY_NAMES[c]}.")]
    checks.append(check(f"{label} format ({c})", "pass", f"{tid} matches the {c} {label} pattern."))
    if c == "IN":
        if gstin_checksum_ok(tid):
            checks.append(check("GSTIN check character", "pass", "Mod-36 checksum is valid."))
        else:
            checks.append(check("GSTIN check character", "fix", f"Checksum fails for {tid} - probably a typo.",
                                ask="The GSTIN you entered fails its built-in check digit. Please re-check it for typos."))
        embedded = tid[2:12]
        pan = clean_id(g(sub, "tax.pan"))
        if pan and not PAN_RE.match(pan):
            checks.append(check("PAN format", "fix", f"'{pan}' is not a valid PAN.", ask="Please provide a valid PAN."))
        elif pan and pan != embedded:
            checks.append(check("PAN vs GSTIN", "fix", f"PAN {pan} differs from the PAN embedded in the GSTIN ({embedded}).",
                                ask="The PAN you entered does not match the PAN inside your GSTIN. Please confirm which is correct."))
        elif pan:
            checks.append(check("PAN vs GSTIN", "pass", f"PAN {pan} matches the PAN embedded in the GSTIN."))
        else:
            checks.append(check("PAN", "info", f"No separate PAN supplied; GSTIN embeds {embedded}."))
    return checks


# --------------------------------------------------------------------------- stage 4
def stage_bank(ctx):
    sub, n = ctx["sub"], ctx["n"]
    bc, cc, checks = n["bank_country"], n["country"], []
    if not bc:
        return [check("Bank validation", "info", "Skipped - bank country missing (already requested).")]
    if cc and bc != cc:
        checks.append(check("Bank country vs company country", "warn",
                            f"Company registered in {cc} but the bank account is in {bc}.",
                            ask=f"Your bank account is in {bc} while your company is registered in {cc}. "
                                f"Please explain why payments should go to this account."))
    elif cc:
        checks.append(check("Bank country vs company country", "pass", f"Both {cc}."))

    if bc in IBAN_COUNTRIES:
        iban = clean_id(g(sub, "bank.iban"))
        if not iban:
            checks.append(check("IBAN", "fix", f"IBAN required for {bc} but missing.", ask="Please provide your IBAN."))
        elif len(iban) != IBAN_LEN[bc] or not iban_valid(iban):
            why = "wrong length" if len(iban) != IBAN_LEN[bc] else "mod-97 checksum fails"
            checks.append(check("IBAN validity", "fix", f"{iban}: {why} - probably a typo.",
                                ask=f"The IBAN you entered ({iban}) failed validation. Please re-check it and send it again."))
        elif not iban.startswith(bc):
            checks.append(check("IBAN country", "fix", f"IBAN starts with {iban[:2]} but bank country is {bc}.",
                                ask="Your IBAN country prefix does not match your bank country. Please confirm."))
        else:
            checks.append(check("IBAN validity", "pass", f"{iban} - length and mod-97 checksum OK."))
    elif bc == "US":
        routing, acct = clean_id(g(sub, "bank.routing_number")), clean_id(g(sub, "bank.account_number"))
        if not aba_valid(routing):
            checks.append(check("ABA routing number", "fix", f"'{routing}' fails the 9-digit ABA checksum.",
                                ask="Your bank routing number is invalid. Please re-check it."))
        else:
            checks.append(check("ABA routing number", "pass", f"{routing} - checksum OK."))
        if not re.fullmatch(r"\d{4,17}", acct):
            checks.append(check("Account number", "fix", "Must be 4-17 digits.", ask="Please provide a valid bank account number."))
        else:
            checks.append(check("Account number", "pass", f"{len(acct)} digits."))
    elif bc == "IN":
        acct, ifsc = clean_id(g(sub, "bank.account_number")), clean_id(g(sub, "bank.ifsc"))
        if not re.fullmatch(r"\d{9,18}", acct):
            checks.append(check("Account number", "fix", "Must be 9-18 digits.", ask="Please provide a valid bank account number."))
        else:
            checks.append(check("Account number", "pass", f"{len(acct)} digits."))
        if not IFSC_RE.match(ifsc):
            checks.append(check("IFSC code", "fix", f"'{ifsc}' is not a valid IFSC.", ask="Please provide a valid IFSC code."))
        else:
            checks.append(check("IFSC code", "pass", f"{ifsc} format OK."))
    else:
        checks.append(check("Bank detail rules", "warn", f"No automated bank-format rules for '{bc}'."))

    holder, legal, trade = g(sub, "bank.account_holder"), g(sub, "company.legal_name"), g(sub, "company.trade_name")
    if holder and legal:
        s = name_similarity(holder, legal)
        if s >= NAME_MATCH_THRESHOLD:
            how = "identical" if holder.lower() == legal.lower() else "match after normalising case, punctuation and legal suffixes"
            checks.append(check("Account holder = legal name", "pass", f"'{holder}' vs '{legal}': similarity {s:.2f} ({how})."))
        elif trade and name_similarity(holder, trade) >= NAME_MATCH_THRESHOLD:
            checks.append(check("Account holder = legal name", "warn",
                                f"Account is in the trade name '{trade}', not the legal name '{legal}'.",
                                ask="Your bank account is held under your trade name. Please send a bank letter linking it to your legal entity."))
        else:
            checks.append(check("Account holder = legal name", "fix",
                                f"'{holder}' vs '{legal}': similarity {s:.2f} (threshold {NAME_MATCH_THRESHOLD}).",
                                ask=f"The bank account holder ('{holder}') does not match your legal company name ('{legal}'). "
                                    f"Please provide an account held in the company's name, or a bank letter confirming the link."))
    return checks


# --------------------------------------------------------------------------- stage 5
def stage_docs(ctx):
    sub, n, docs = ctx["sub"], ctx["n"], ctx["docs"]
    legal, holder, today = g(sub, "company.legal_name"), g(sub, "bank.account_holder"), date.today()
    required = BASE_DOCS + COUNTRY_DOCS.get(n["country"], [])
    checks = []
    for rtype in required:
        label = DOC_LABELS[rtype]
        doc = next((d for d in docs if str(d.get("type", "")).lower() == rtype), None)
        if not doc:
            checks.append(check(f"Missing: {label}", "fix", f"Required document '{rtype}' was not supplied.",
                                ask=f"Please upload your {label}."))
            continue
        issues, notes = [], []
        exp_raw = str(doc.get("expiry_date") or "").strip()
        if exp_raw:
            exp = parse_date(exp_raw)
            if not exp:
                issues.append(("fix", f"Expiry date '{exp_raw}' is not a valid date (YYYY-MM-DD).",
                               f"The expiry date on your {label} could not be read. Please upload a clearer copy."))
            elif exp < today:
                issues.append(("fix", f"Expired on {exp.isoformat()}.",
                               f"Your {label} expired on {exp.isoformat()}. Please upload a current version."))
            elif exp < today + timedelta(days=30):
                issues.append(("warn", f"Expires soon ({exp.isoformat()}).",
                               f"Your {label} expires on {exp.isoformat()}. Please send the renewed version when available."))
            else:
                notes.append(f"valid until {exp.isoformat()}")
        expected = holder if rtype == "bank_letter" else legal
        found = str(doc.get("name_on_document") or "").strip()
        if not found:
            issues.append(("warn", "No entity name recorded on the document.",
                           f"We could not read the company name on your {label}. Please upload a clearer copy."))
        elif expected:
            s = name_similarity(found, expected)
            if s < NAME_MATCH_THRESHOLD:
                who = "bank account holder" if rtype == "bank_letter" else "legal company name"
                issues.append(("fix", f"Name on document '{found}' vs {who} '{expected}': similarity {s:.2f}.",
                               f"The name on your {label} ('{found}') does not match your {who} ('{expected}'). Please send the correct document."))
            else:
                notes.append("name matches")
        if not issues:
            checks.append(check(f"{label[:1].upper()}{label[1:]}", "pass", "Present; " + ", ".join(notes) + "."))
        for outcome, detail, ask in issues:
            checks.append(check(f"{label[:1].upper()}{label[1:]}", outcome, detail, ask=ask))
    extras = [str(d.get("type")) for d in docs if str(d.get("type", "")).lower() not in required]
    if extras:
        checks.append(check("Additional documents", "info", "Not required for this country: " + ", ".join(extras)))
    return checks


# --------------------------------------------------------------------------- stage 6
def stage_crossref(ctx):
    sub, n = ctx["sub"], ctx["n"]
    master, sanc = _load("vendor_master.json")["vendors"], _load("sanctions_list.json")["entries"]
    legal, trade, holder = g(sub, "company.legal_name"), g(sub, "company.trade_name"), g(sub, "bank.account_holder")
    checks = []

    # sanctions / watchlist
    hit = None
    for nm in {x for x in (legal, trade, holder) if x}:
        for entry in sanc:
            sc = name_similarity(nm, entry["name"])
            if sc >= 0.9 and (not hit or sc > hit[2]):
                hit = (nm, entry, sc)
    if hit:
        checks.append(check("Sanctions / watchlist screen", "block",
                            f"'{hit[0]}' matches watchlist entry '{hit[1]['name']}' ({hit[1]['list']}), similarity {hit[2]:.2f}.",
                            internal=True))
    else:
        checks.append(check("Sanctions / watchlist screen", "pass", f"No match across {len(sanc)} screened entries (demo list)."))

    # duplicate / fraud-pattern detection against the vendor master
    ref, tid, flagged = n.get("bank_ref", ""), n.get("tax_id", ""), False
    for v in master:
        bank_match = bool(ref) and v["bank_ref"] == ref
        tax_match = bool(tid) and v["tax_id"] == tid and v["country"] == n.get("country")
        sim = name_similarity(legal, v["legal_name"]) if legal else 0.0
        same_entity = sim >= NAME_MATCH_THRESHOLD
        if bank_match and not same_entity:
            flagged = True
            checks.append(check("Bank account already on file", "block",
                                f"This bank account is already registered to a different legal entity: {v['legal_name']} ({v['id']}). "
                                f"Submitted name '{legal}' (similarity {sim:.2f}). Classic vendor-impersonation / shared-account fraud pattern. "
                                f"Escalate to Fraud / Security; do not discuss specifics with the submitter.",
                                internal=True))
        elif tax_match and not same_entity:
            flagged = True
            checks.append(check("Tax ID already on file", "review",
                                f"Tax ID {tid} belongs to {v['legal_name']} ({v['id']}) but the submitted name is '{legal}'. "
                                f"Possible rename, or identity misuse.", internal=True))
        elif bank_match or tax_match:
            flagged = True
            checks.append(check("Possible existing vendor", "warn",
                                f"Matches existing vendor {v['legal_name']} ({v['id']}) on "
                                f"{'bank account' if bank_match else 'tax ID'}. Treat as an update, not a new vendor.",
                                ask=None, internal=True))
        elif sim >= 0.88:
            flagged = True
            checks.append(check("Look-alike vendor name", "review",
                                f"Name '{legal}' is nearly identical (similarity {sim:.2f}) to {v['legal_name']} ({v['id']}) "
                                f"but tax ID and bank differ. Possible impersonation.", internal=True))
    if not flagged:
        checks.append(check("Duplicate / fraud-pattern check", "pass",
                            f"No bank-account, tax-ID or name collisions across {len(master)} vendors in master data."))

    # email sanity
    email = g(sub, "contact.email")
    if email and "@" in email:
        edom = domain_of(email)
        if edom in FREE_EMAIL:
            checks.append(check("Contact email domain", "warn", f"Free webmail address ({edom}) for a company contact.",
                                ask="Please provide a contact email on your company's own domain."))
        else:
            web = g(sub, "company.website")
            if web:
                wdom = domain_of(web)
                if edom == wdom or edom.endswith("." + wdom) or wdom.endswith("." + edom):
                    checks.append(check("Contact email domain", "pass", f"{edom} matches website {wdom}."))
                else:
                    checks.append(check("Contact email domain", "warn", f"Email domain {edom} differs from website {wdom}.",
                                        ask=f"Your email domain ({edom}) differs from your website ({wdom}). Please confirm they belong to the same company."))
            else:
                checks.append(check("Contact email domain", "pass", f"{edom} is a company domain (no website supplied to compare)."))
    return checks


# --------------------------------------------------------------------------- stage 7
def _flat(stages):
    return [(s["title"], c) for s in stages for c in s["checks"]]


def decide(ctx, stages):
    flat = _flat(stages)
    blocks = [c for _, c in flat if c["outcome"] == "block"]
    fixes = [c for _, c in flat if c["outcome"] == "fix"]
    reviews = [c for _, c in flat if c["outcome"] == "review"]
    warns = [c for _, c in flat if c["outcome"] == "warn"]
    passes = [c for _, c in flat if c["outcome"] == "pass"]
    score = min(100, 60 * len(blocks) + 30 * len(reviews) + 10 * len(fixes) + 8 * len(warns))

    if blocks:
        status, headline = "rejected", f"Rejected: {len(blocks)} blocking finding(s). Escalated internally."
    elif fixes or reviews:
        status = "pending"
        headline = f"Pending: {len(fixes)} item(s) the vendor can fix" + (f", {len(reviews)} routed to a human reviewer." if reviews else ".")
    elif len(warns) >= 2:
        status, headline = "pending", f"Pending: {len(warns)} warnings together exceed the auto-approve limit; routed to a human reviewer."
    else:
        status = "approved"
        headline = f"Approved: {len(passes)} checks passed" + (f", {len(warns)} warning noted." if warns else ", no warnings.")

    fired = {"R1": bool(blocks), "R2": bool(fixes or reviews), "R3": len(warns) >= 2}
    rules = [
        check("R1  Any blocking finding -> Rejected", "info", f"{'FIRED' if fired['R1'] else 'not triggered'} ({len(blocks)} found)"),
        check("R2  Any fixable or review finding -> Pending", "info", f"{'FIRED' if fired['R2'] else 'not triggered'} ({len(fixes)} fixable, {len(reviews)} review)"),
        check("R3  Two or more warnings -> Pending (human review)", "info", f"{'FIRED' if fired['R3'] else 'not triggered'} ({len(warns)} warnings)"),
        check("R4  Otherwise -> Approved", "info", "FIRED" if status == "approved" else "not reached (an earlier rule fired)"),
    ]

    vendor_checks = [c for c in blocks + fixes + warns if not c["internal"] and c["ask"]]
    asks, seen = [], set()
    for c in vendor_checks:
        if c["ask"] not in seen:
            seen.add(c["ask"])
            asks.append(c["ask"])

    first = (g(ctx["sub"], "contact.name").split() or ["there"])[0]
    company = g(ctx["sub"], "company.legal_name") or "your company"
    if status == "approved":
        msg = {"subject": f"Welcome aboard - {company} is approved",
               "body": f"Hi {first},\n\nThanks for completing onboarding. {company} has been approved as a vendor and "
                       f"payment setup will be enabled shortly.\n\nProcurement Team"}
    elif status == "pending" and asks:
        lines = "\n".join(f"  {i}. {a}" for i, a in enumerate(asks, 1))
        msg = {"subject": f"Action needed to finish onboarding {company}",
               "body": f"Hi {first},\n\nThanks for your submission. Before we can approve {company}, we need the following:\n\n"
                       f"{lines}\n\nReply with the corrected details or documents and we will re-run the review straight away.\n\nProcurement Team"}
    elif status == "pending":
        msg = {"subject": f"Your onboarding for {company} is under review",
               "body": f"Hi {first},\n\nThanks for your submission. It needs an additional verification step on our side. "
                       f"We will contact you within 5 business days if anything further is needed.\n\nProcurement Team"}
    else:
        public = [c["ask"] or c["detail"] for c in blocks if not c["internal"]]
        extra = ("\n\nReason: " + "; ".join(public)) if public else ""
        msg = {"subject": f"Update on your onboarding request for {company}",
               "body": f"Hi {first},\n\nAfter review, we are unable to complete onboarding for {company} at this time.{extra}\n\n"
                       f"If you believe this is a mistake, please contact the procurement team.\n\nProcurement Team"}

    internal = []
    for title, c in flat:
        if c["internal"] and c["outcome"] in ("block", "review", "warn"):
            internal.append({"outcome": c["outcome"], "label": c["label"], "detail": c["detail"]})
    if status == "pending" and not asks and not internal:
        internal.append({"outcome": "warn", "label": "Manual review", "detail": "Multiple warnings; reviewer should sign off."})

    next_step = {
        "approved": "Create vendor record in ERP and enable payment setup (simulated).",
        "pending": "Hold vendor creation. Vendor has been emailed; re-run the review on resubmission. SLA: 5 business days.",
        "rejected": "Block vendor creation. Route to Fraud / Compliance queue. Vendor receives a neutral notice only.",
    }[status]

    return {"status": status, "headline": headline, "risk_score": score,
            "counts": {"pass": len(passes), "warn": len(warns), "fix": len(fixes), "review": len(reviews), "block": len(blocks)},
            "rules": rules, "vendor_message": msg, "internal_notes": internal, "next_step": next_step}


# --------------------------------------------------------------------------- runner
STAGES = [
    ("intake", "Intake and completeness", stage_intake),
    ("normalize", "Normalisation", stage_normalize),
    ("tax", "Tax registration", stage_tax),
    ("bank", "Bank details", stage_bank),
    ("docs", "Compliance documents", stage_docs),
    ("crossref", "Cross-reference and screening", stage_crossref),
]
TOTAL_STAGES = len(STAGES) + 1


def _finish_stage(stage, checks):
    outs = [c["outcome"] for c in checks]
    issues = sum(o in ("block", "fix", "review") for o in outs)
    warns = outs.count("warn")
    passed = outs.count("pass")
    stage["checks"] = checks
    stage["status"] = "issue" if issues else "warn" if warns else "ok"
    bits = []
    if passed:
        bits.append(f"{passed} passed")
    if warns:
        bits.append(f"{warns} warning{'s' if warns > 1 else ''}")
    if issues:
        bits.append(f"{issues} need{'s' if issues == 1 else ''} action")
    stage["summary"] = ", ".join(bits) if bits else "informational"


def run_pipeline(submission, on_update=None, delay=0.0):
    """Runs all stages. on_update(stages) is called whenever a stage starts or ends."""
    notify = on_update or (lambda s: None)
    ctx = {"sub": submission, "n": {}, "docs": []}
    stages = []
    for sid, title, fn in STAGES:
        st = {"id": sid, "title": title, "status": "running", "summary": "running...", "checks": []}
        stages.append(st)
        notify(stages)
        time.sleep(delay)
        try:
            checks = fn(ctx)
        except Exception as e:  # never crash a run: route to a human instead
            checks = [check("Unexpected error in stage", "review", f"{type(e).__name__}: {e}", internal=True)]
        _finish_stage(st, checks)
        notify(stages)
    dec_stage = {"id": "decision", "title": "Decision and vendor reply", "status": "running", "summary": "running...", "checks": []}
    stages.append(dec_stage)
    notify(stages)
    time.sleep(delay)
    decision = decide(ctx, stages[:-1])
    dec_stage["checks"] = decision["rules"]
    dec_stage["status"] = {"approved": "ok", "pending": "warn", "rejected": "issue"}[decision["status"]]
    dec_stage["summary"] = decision["status"]
    notify(stages)
    return stages, decision
