#!/usr/bin/env python3
"""Check whether Claude gets each country's tax rules right, using the cases in country_cases.json.

  python3 tests/country_eval.py prepare OUT_DIR   one folder per case: a database with only the company profile,
                                                  invoice.txt, and prompt.txt to give Claude
  (run Claude in each folder with prompt.txt; it researches the rules, saves them and adds the invoice)
  python3 tests/country_eval.py grade OUT_DIR     score each case; exits 1 if any fails

A case passes when: rules for the company's country are saved and include the expected rates, the invoice was added
on the right side (payable or receivable), its tax_scenario mentions the expected situation, every expected problem
shows as a warn or fail check, and invoices expected to be fine have no fail.
"""
import json
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import books  # noqa: E402

FIX = json.loads((ROOT / "tests" / "country_cases.json").read_text(encoding="utf-8"))

PROMPT = """Use the claude-books skill in {skill}. The books database is {db} (pass --db {db} to every command).
The company profile is already set up, with its tax situation, but no tax rules are saved yet.
1. Work out and save the tax rules for the company's country, as SKILL.md describes.
2. Add the invoice in {invoice} (a text copy of the document) with its tax_scenario and checks.
Do not ask the user anything; make reasonable assumptions and note them in the rules.
"""


def prepare(out):
    for case in FIX["cases"]:
        d = Path(out).resolve() / case["id"]
        d.mkdir(parents=True, exist_ok=True)
        db = d / "books.db"
        if db.exists():
            db.unlink()  # start clean each time
        with closing(books.connect(db)) as conn:
            books.set_company(conn, FIX["companies"][case["company"]], "eval")
        (d / "invoice.txt").write_text(case["document"] + "\n", encoding="utf-8")
        (d / "prompt.txt").write_text(PROMPT.format(skill=ROOT, db=db, invoice=d / "invoice.txt"), encoding="utf-8")
        print(d)


def rate_of(r):
    try:
        return float(r.get("rate") if isinstance(r, dict) else r)
    except (TypeError, ValueError):
        return None


def grade_case(conn, case):
    """List of problems; empty means the case passed."""
    exp, problems = case["expect"], []
    country = FIX["companies"][case["company"]]["country"]
    rules = books.get_rules(conn, country)
    if not rules:
        problems.append(f"no rules saved for {country}")
    else:
        have = {rate_of(r) for r in rules["rules"]["rates"]}
        missing = [r for r in exp["rates_include"] if float(r) not in have]
        if missing:
            problems.append(f"rates missing {missing} (saved: {sorted(h for h in have if h is not None)})")
    invoices = [i for i in books.list_invoices(conn) if i["status"] != "rejected"]
    if len(invoices) != 1:
        return problems + [f"expected one invoice, found {len(invoices)}"]
    inv = books.get_invoice(conn, invoices[0]["id"])
    if inv["invoice"]["kind"] != case["kind"]:
        problems.append(f"saved as {inv['invoice']['kind']}, expected {case['kind']}")
    scenario = (inv["invoice"]["tax_scenario"] or "").lower()
    if exp["scenario_any"] and not any(w in scenario for w in exp["scenario_any"]):
        problems.append(f"tax_scenario does not mention any of {exp['scenario_any']}: {scenario!r}")
    raised = [f"{c['rule']} {c['detail'] or ''}".lower() for c in inv["checks"] if c["result"] != "pass"]
    for words in exp["must_flag"]:
        if not any(w in text for text in raised for w in words):
            problems.append(f"no warn/fail check about {words[0]}")
    fails = [c["rule"] for c in inv["checks"] if c["result"] == "fail"]
    if exp["no_fail"] and fails:
        problems.append(f"should be fine, but failed: {fails}")
    if not inv["checks"]:
        problems.append("no tax checks recorded")
    return problems


def grade(out):
    failed = 0
    for case in FIX["cases"]:
        db = Path(out) / case["id"] / "books.db"
        if not db.exists():
            problems = ["not prepared"]
        else:
            with closing(books.connect(db)) as conn:
                problems = grade_case(conn, case)
        failed += bool(problems)
        print(f"{'FAIL' if problems else 'pass'}  {case['id']}")
        for p in problems:
            print(f"      - {p}")
    print(f"\n{len(FIX['cases']) - failed}/{len(FIX['cases'])} cases passed")
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("prepare", "grade"):
        sys.exit(__doc__)
    sys.exit(prepare(sys.argv[2]) if sys.argv[1] == "prepare" else grade(sys.argv[2]))
