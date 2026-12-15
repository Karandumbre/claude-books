"""Country scenarios for India, the Netherlands and Norway.

These test that the code handles each country's tax IDs, rates, rounding, bank details and checks.
They use hand-written sample rules. Whether Claude works out the right rules is tested by
tests/country_eval.py, which needs Claude to run.
"""
import contextlib
import datetime
import io
import json
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import books  # noqa: E402
import country_eval  # noqa: E402
from test_books import pin_day_added  # noqa: E402

FIX = json.loads((ROOT / "tests" / "country_cases.json").read_text(encoding="utf-8"))


class CountryTest(unittest.TestCase):
    country = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = books.connect(Path(self.tmp.name) / "books.db")
        self.company = books.set_company(self.conn, FIX["companies"][self.country], "Karan")
        books.set_rules(self.conn, self.country, FIX["rules"][self.country], "claude")
        pin_day_added(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def us(self, **extra):
        c = self.company
        return {"name": c["legal_name"], "tax_id": c["tax_id"], "country": c["country"], **extra}

    def bill(self, seller, number, subtotal, tax, **extra):
        total = f"{float(subtotal) + float(tax):.2f}"
        return books.ingest(self.conn, {"seller": seller, "buyer": self.us(), "number": number, "issue_date": "2026-11-20",
                                        "subtotal": subtotal, "tax": tax, "total": total, **extra})

    def draft(self, customer, lines, **extra):
        return books.create_draft(self.conn, {"customer": customer, "lines": lines, **extra})

    def issued(self, customer, lines, **extra):
        """Issue a draft and date it in November, the return period in these tests."""
        inv = books.issue_invoice(self.conn, self.draft(customer, lines, **extra)["id"], "Karan")["invoice"]
        self.conn.execute("UPDATE invoices SET issue_date = '2026-11-25' WHERE id = ?", (inv["id"],))
        return inv

    def approved_bill(self, seller, number, subtotal, tax, **extra):
        row = self.bill(seller, number, subtotal, tax, **extra)
        books.set_status(self.conn, row["id"], "approved", "Karan")
        return row

    def boxes(self):
        r = books.vat_return(self.conn, "2026-11-01", "2026-11-30")
        return r, {b["box"]: (b["taxable_cents"], b["tax_cents"]) for b in r["boxes"]}


    def rates(self):
        return [r["rate"] for r in books.get_rules(self.conn, self.country)["rules"]["rates"]]


class PeppolTest(CountryTest):
    """Peppol BIS 3.0 export of invoices issued here, and import of vendors' UBL invoices."""
    country = "NL"
    BLUE = {"name": "Blue Fern BV", "tax_id": "NL001234567B01", "country": "NL", "address": "Stationsplein 1, 3511 ED Utrecht"}

    def export(self, customer, lines, **extra):
        inv = self.issued(customer, lines, **extra)
        xml, notes = books.peppol_invoice(self.conn, inv["id"])
        return inv, ET.fromstring(xml), xml, notes

    def test_export_and_import_round_trip(self):
        books.set_company(self.conn, {"address": "Keizersgracht 100, 1015 CX Amsterdam"}, "Karan")
        acct = books.add_bank_account(self.conn, None, {"iban": "NL91ABNA0417164300", "bic": "ABNANL2A"}, "Karan")
        books.set_bank_status(self.conn, acct["id"], "verified", "Karan", note="our own account")
        inv, root, xml, _ = self.export(self.BLUE, [
            {"description": "Consulting", "quantity": "10", "unit_price": "95.00", "tax_rate": "21", "unit": "HRS"},
            {"description": "Books", "quantity": "3", "unit_price": "12.50", "tax_rate": "9"},
            {"description": "Discount", "unit_price": "-20.00", "tax_rate": "21"}])
        t = lambda path: root.findtext(path, namespaces=books.UBL_NS)
        self.assertEqual((t("cbc:ID"), t("cbc:DocumentCurrencyCode")), (inv["number"], "EUR"))
        self.assertEqual(root.find("cac:AccountingCustomerParty/cac:Party/cbc:EndpointID", books.UBL_NS).get("schemeID"), "9944")
        self.assertEqual(t("cac:AccountingSupplierParty/cac:Party/cac:PostalAddress/cbc:PostalZone"), "1015 CX")
        self.assertEqual([(s.findtext("cac:TaxCategory/cbc:ID", namespaces=books.UBL_NS), s.findtext("cbc:TaxAmount", namespaces=books.UBL_NS))
                          for s in root.findall("cac:TaxTotal/cac:TaxSubtotal", books.UBL_NS)], [("S", "3.38"), ("S", "195.30")])
        self.assertEqual(t("cac:LegalMonetaryTotal/cbc:PayableAmount"), "1166.18")
        discount = root.findall("cac:InvoiceLine", books.UBL_NS)[2]
        self.assertEqual((discount.findtext("cbc:InvoicedQuantity", namespaces=books.UBL_NS),
                          discount.findtext("cac:Price/cbc:PriceAmount", namespaces=books.UBL_NS)), ("-1", "20.00"))
        self.assertEqual(root.find("cac:InvoiceLine/cbc:InvoicedQuantity", books.UBL_NS).get("unitCode"), "HUR")

        # Blue Fern's books receive it as a bill, without anyone reading a PDF.
        with tempfile.TemporaryDirectory() as other:
            conn = books.connect(Path(other) / "books.db")
            books.set_company(conn, {"legal_name": "Blue Fern BV", "tax_id": "NL001234567B01", "country": "NL",
                                     "base_currency": "EUR"}, "Karan")
            bill = books.ingest(conn, books.parse_ubl(xml.encode(), "inv.xml"))
            self.assertEqual((bill["kind"], bill["status"], bill["party"], bill["total_cents"], bill["tax_cents"]),
                             ("payable", "needs_review", self.company["legal_name"], 116618, 19868))
            self.assertNotIn("do not add up", bill["flags"])  # only "new vendor" and "no rules yet" notes
            d = books.get_invoice(conn, bill["id"])
            self.assertEqual([l["amount_cents"] for l in d["lines"]], [95000, 3750, -2000])
            self.assertEqual(d["pay_to"]["iban"], "NL91ABNA0417164300")
            self.assertEqual(books.get_contact(conn, bill["party_id"])["contact"]["peppol_id"], "9944:" + self.company["tax_id"])
            conn.close()

    def test_zero_rate_categories(self):
        _, root, _, notes = self.export({"name": "Lyon Bois SARL", "tax_id": "FR40303265045", "country": "FR"},
                                        [{"description": "Oak panels", "unit_price": "400.00", "tax_rate": "0"}])
        cat = lambda r: r.findtext("cac:TaxTotal/cac:TaxSubtotal/cac:TaxCategory/cbc:ID", namespaces=books.UBL_NS)
        self.assertEqual(cat(root), "K")
        self.assertEqual(root.findtext("cac:Delivery/cac:DeliveryLocation/cac:Address/cac:Country/cbc:IdentificationCode",
                                       namespaces=books.UBL_NS), "FR")
        self.assertTrue(any("delivery date" in n for n in notes))
        _, root, _, _ = self.export({"name": "Fjord Data AS", "tax_id": "NO923609016MVA", "country": "NO"},
                                    [{"description": "Hosting", "unit_price": "400.00", "tax_rate": "0"}])
        self.assertEqual(cat(root), "G")
        ep = root.find("cac:AccountingCustomerParty/cac:Party/cbc:EndpointID", books.UBL_NS)
        self.assertEqual((ep.get("schemeID"), ep.text), ("0192", "923609016"))
        _, root, _, _ = self.export({"name": "Oslo Cloud AS", "tax_id": "NO987654325MVA", "country": "NO"},
                                    [{"description": "Support", "unit_price": "100.00", "tax_rate": "0"}], reverse_charge=True)
        self.assertEqual(cat(root), "AE")

    def test_refusals(self):
        draft = self.draft(self.BLUE, [{"description": "X", "unit_price": "1.00"}])
        with self.assertRaisesRegex(ValueError, "only invoices issued here"):
            books.peppol_invoice(self.conn, draft["id"])
        inv = self.issued({"name": "Acme Inc", "country": "US"}, [{"description": "X", "unit_price": "1.00"}])
        with self.assertRaisesRegex(ValueError, "no Peppol id"):
            books.peppol_invoice(self.conn, inv["id"])
        with self.assertRaisesRegex(ValueError, "peppol_id: scheme and id"):
            books.save_contact(self.conn, inv["party_id"], {"peppol_id": "acme"}, "Karan")
        with self.assertRaisesRegex(ValueError, "DOCTYPE"):
            books.parse_ubl(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><x/>', "x.xml")
        evil = '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>'
        for enc in ("utf-16", "utf-16-le", "utf-32"):  # the zero bytes hid <!DOCTYPE from the byte search
            with self.assertRaisesRegex(ValueError, "UTF-8"):
                books.parse_ubl(evil.encode(enc), "x.xml")
        with self.assertRaisesRegex(ValueError, "credit note"):
            books.parse_ubl(b'<CreditNote xmlns="urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2"/>', "c.xml")

    def test_import_turns_document_discounts_into_lines(self):
        xml = f"""<Invoice xmlns="{books.UBL_NS['inv']}" xmlns:cac="{books.UBL_NS['cac']}" xmlns:cbc="{books.UBL_NS['cbc']}">
          <cbc:ID>KA-9</cbc:ID><cbc:IssueDate>2026-11-20</cbc:IssueDate><cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>
          <cac:AccountingSupplierParty><cac:Party><cbc:EndpointID schemeID="0106">11223344</cbc:EndpointID>
            <cac:PartyTaxScheme><cbc:CompanyID>NL112233442B01</cbc:CompanyID><cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme></cac:PartyTaxScheme>
            <cac:PartyLegalEntity><cbc:RegistrationName>Kantoorhuis Amstel B.V.</cbc:RegistrationName></cac:PartyLegalEntity></cac:Party></cac:AccountingSupplierParty>
          <cac:AccountingCustomerParty><cac:Party><cac:PartyTaxScheme><cbc:CompanyID>{self.company['tax_id']}</cbc:CompanyID><cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme></cac:PartyTaxScheme>
            <cac:PartyLegalEntity><cbc:RegistrationName>{self.company['legal_name']}</cbc:RegistrationName></cac:PartyLegalEntity></cac:Party></cac:AccountingCustomerParty>
          <cac:AllowanceCharge><cbc:ChargeIndicator>false</cbc:ChargeIndicator><cbc:AllowanceChargeReason>Early order</cbc:AllowanceChargeReason>
            <cbc:Amount currencyID="EUR">100.00</cbc:Amount><cac:TaxCategory><cbc:ID>S</cbc:ID><cbc:Percent>21</cbc:Percent></cac:TaxCategory></cac:AllowanceCharge>
          <cac:TaxTotal><cbc:TaxAmount currencyID="EUR">189.00</cbc:TaxAmount></cac:TaxTotal>
          <cac:LegalMonetaryTotal><cbc:LineExtensionAmount currencyID="EUR">1000.00</cbc:LineExtensionAmount>
            <cbc:TaxExclusiveAmount currencyID="EUR">900.00</cbc:TaxExclusiveAmount><cbc:TaxInclusiveAmount currencyID="EUR">1089.00</cbc:TaxInclusiveAmount>
            <cbc:PayableAmount currencyID="EUR">1089.00</cbc:PayableAmount></cac:LegalMonetaryTotal>
          <cac:InvoiceLine><cbc:ID>1</cbc:ID><cbc:InvoicedQuantity unitCode="H87">4</cbc:InvoicedQuantity>
            <cbc:LineExtensionAmount currencyID="EUR">1000.00</cbc:LineExtensionAmount>
            <cac:Item><cbc:Name>Desk</cbc:Name><cac:ClassifiedTaxCategory><cbc:ID>S</cbc:ID><cbc:Percent>21</cbc:Percent></cac:ClassifiedTaxCategory></cac:Item>
            <cac:Price><cbc:PriceAmount currencyID="EUR">250.00</cbc:PriceAmount></cac:Price></cac:InvoiceLine></Invoice>"""
        bill = books.ingest(self.conn, books.parse_ubl(xml.encode(), "ka-9.xml"))
        self.assertEqual((bill["kind"], bill["subtotal_cents"], bill["total_cents"], bill["flags"]), ("payable", 90000, 108900, ""))
        lines = books.get_invoice(self.conn, bill["id"])["lines"]
        self.assertEqual([(l["description"], l["amount_cents"], l["unit"]) for l in lines],
                         [("Desk", 100000, "H87"), ("Early order", -10000, None)])
        self.assertEqual(books.get_contact(self.conn, bill["party_id"])["contact"]["peppol_id"], "0106:11223344")
        for good, bad in ((">100.00<", ">1,00<"), (">1089.00</cbc:PayableAmount", ">lots</cbc:PayableAmount"),
                          (">250.00<", ">1e40<"), (">250.00<", ">NaN<")):  # an error naming the field, not a crash
            with self.assertRaisesRegex(ValueError, "Amount: (not a|too large)"):
                books.parse_ubl(xml.replace(good, bad).encode(), "ka-9.xml")


class IndiaTest(CountryTest):
    country = "IN"
    KARNATAKA = {"name": "Bharat Steel Industries Pvt Ltd", "tax_id": "29AACCB5678L1Z2", "country": "IN"}
    PATIL = {"name": "Patil Hardware Pvt Ltd", "tax_id": "27AABCP4321K1ZH", "country": "IN"}

    def test_names_in_hindi_are_told_apart(self):
        asha, ram = "\u0906\u0936\u093e Stores", "\u0930\u093e\u092e Stores"
        books.set_company(self.conn, {"legal_name": asha}, "Karan")
        doc = {"number": "7", "issue_date": "2026-11-20", "total": "5"}
        row = books.ingest(self.conn, {**doc, "seller": {"name": ram}, "buyer": {"name": asha.upper()}})
        self.assertEqual((row["kind"], row["party"]), ("payable", ram))
        with self.assertRaisesRegex(ValueError, "cannot tell"):  # only the word Stores is the same
            books.ingest(self.conn, {**doc, "seller": {"name": ram}, "buyer": {"name": "Someone"}})

    def test_rules_saved_in_rupees(self):
        self.assertEqual(self.rates(), [0, 5, 18, 40])
        self.assertEqual(self.company["base_currency"], "INR")
        self.assertEqual(books.list_invoices(self.conn), [])

    def test_gstin_finds_our_side_despite_spacing(self):
        row = books.ingest(self.conn, {"seller": self.KARNATAKA, "buyer": {"name": "SGT", "tax_id": "27 aapfu 0939f 1zv"},
                                       "number": "BSI/2026/1187", "issue_date": "2026-11-18", "total": "70800"})
        self.assertEqual((row["kind"], row["side_check"], row["currency"]), ("payable", "tax_id", "INR"))
        row = books.ingest(self.conn, {"seller": self.us(), "buyer": self.PATIL, "number": "SGT/2026/0042",
                                       "issue_date": "2026-11-20", "total": "23600"})
        self.assertEqual(row["kind"], "receivable")

    def test_cgst_sgst_on_inter_state_bill_is_flagged(self):
        fail = {"rule": "IGST on inter-state supply", "result": "fail", "country": "IN",
                "detail": "seller in Karnataka (29), place of supply Maharashtra (27): IGST 18% due, not CGST+SGST"}
        row = self.bill(self.KARNATAKA, "BSI/2026/1187", "60000.00", "10800.00",
                        tax_scenario="inter-state purchase of goods, Karnataka to Maharashtra", checks=[fail])
        self.assertIn("FAIL IGST on inter-state supply", row["flags"])
        self.assertEqual(row["total_cents"], 7080000)
        ok = self.bill({**self.KARNATAKA, "name": "Bharat Steel"}, "BSI/2026/1188", "60000.00", "10800.00",
                       checks=[{**fail, "result": "pass", "detail": None}])
        self.assertEqual(ok["flags"], "")

    def test_draft_rounds_paise_once_per_rate(self):
        d = self.draft(self.PATIL, [
            {"description": "GI pipe, HSN 7306", "quantity": "3", "unit_price": "333.33", "tax_rate": "18"},
            {"description": "Washers, HSN 7318", "unit_price": "99.50", "tax_rate": "5"}])
        # 999.99 x 18% = 179.9982 -> 180.00; 99.50 x 5% = 4.975 -> 4.98
        self.assertEqual((d["subtotal_cents"], d["tax_cents"], d["total_cents"]), (109949, 18498, 128447))
        self.assertEqual(d["currency"], "INR")

    def test_issue_with_ifsc_account_and_prefix(self):
        acct = books.add_bank_account(self.conn, None, {"account_number": "5010 0123 456789", "bank_code": "hdfc0001234",
                                                        "bank_name": "HDFC Bank"}, "Karan")
        books.set_bank_status(self.conn, acct["id"], "verified", "Karan", "cancelled cheque from the bank")
        d = self.draft(self.PATIL, [{"description": "GI pipe", "quantity": "50", "unit_price": "400", "tax_rate": "18"}])
        inv = books.issue_invoice(self.conn, d["id"], "Karan")["invoice"]
        self.assertEqual(inv["number"], f"SGT/{books.invoice_prefix('{fy}', datetime.date.today())}/0001")
        self.assertEqual(inv["total_cents"], 2360000)
        page = books.render_invoice(self.conn, d["id"])
        self.assertIn("50100123456789 HDFC0001234", page)
        self.assertIn("27AAPFU0939F1ZV", page)

    def test_intra_state_split_rounds_each_part(self):
        d = self.draft(self.PATIL, [
            {"description": "GI pipe", "code": "7306", "quantity": "3", "unit_price": "333.33", "tax_rate": "18"},
            {"description": "Washers", "code": "7318", "unit_price": "99.50", "tax_rate": "5"}],
            tax_split="CGST 50, SGST 50", place_of_supply="Maharashtra (27)")
        # 18%: 9% of 999.99 = 89.9991 -> 90.00 twice; 5%: 2.5% of 99.50 = 2.4875 -> 2.49 twice
        self.assertEqual((d["tax_cents"], d["total_cents"]), (18000 + 498, 109949 + 18498))
        page = books.render_invoice(self.conn, d["id"])
        for text in ("Tax Invoice", "HSN/SAC", "7306", "Place of supply: Maharashtra (27)",
                     "CGST 9% on INR 999.99", "SGST 2.5% on INR 99.50", "INR 2.49"):
            self.assertIn(text, page)
        self.assertNotIn("Tax 18%", page)

    def test_inter_state_igst_and_changing_split(self):
        d = self.draft(self.KARNATAKA, [{"description": "Pipe", "quantity": "50", "unit_price": "400", "tax_rate": "18"}],
                       tax_split=[{"name": "IGST", "share": 100}], place_of_supply="Karnataka (29)")
        self.assertIn("IGST 18% on INR 20,000.00", books.render_invoice(self.conn, d["id"]))
        with self.assertRaisesRegex(ValueError, "add up to 100"):
            books.update_invoice(self.conn, d["id"], {"tax_split": "CGST 50, SGST 49"}, "Karan")
        with self.assertRaisesRegex(ValueError, "like 'CGST 50"):
            books.update_invoice(self.conn, d["id"], {"tax_split": "CGST half"}, "Karan")
        books.update_invoice(self.conn, d["id"], {"tax_split": ""}, "Karan")
        self.assertIn("Tax 18%", books.render_invoice(self.conn, d["id"]))
        self.assertEqual(books.get_row(self.conn, d["id"])["total_cents"], 2360000)

    def test_split_on_a_recorded_bill_keeps_its_totals(self):
        row = books.ingest(self.conn, {"seller": self.KARNATAKA, "buyer": self.us(), "number": "1",
                                       "issue_date": "2026-11-18", "subtotal": "100", "tax": "18.01", "total": "118.01"})
        books.update_invoice(self.conn, row["id"], {"tax_split": "CGST 50, SGST 50"}, "Karan")
        self.assertEqual(books.get_row(self.conn, row["id"])["total_cents"], 11801)
        self.assertEqual(books.split_amount(1801, books.clean_split("CGST 50, SGST 50")), [("CGST", 901), ("SGST", 900)])

    def gst_month(self):
        """November: one intra-state and one inter-state sale issued here, two bills, a receipt without GST."""
        sale = lambda cust, split, place: books.issue_invoice(self.conn, self.draft(cust, [
            {"description": "GI pipe", "code": "7306", "quantity": "10", "unit": "NOS", "unit_price": "400", "tax_rate": "18"},
            {"description": "Washers", "code": "7318", "quantity": "100", "unit_price": "1", "tax_rate": "5"}],
            tax_split=split, place_of_supply=place)["id"], "Karan")["invoice"]
        local, interstate = sale(self.PATIL, "CGST 50, SGST 50", "Maharashtra (27)"), sale(self.KARNATAKA, "IGST 100", "Karnataka (29)")
        for inv in (local, interstate):  # issued today; the return is for November
            self.conn.execute("UPDATE invoices SET issue_date = '2026-11-25' WHERE id = ?", (inv["id"],))
        b1 = self.bill(self.KARNATAKA, "BSI/2026/1187", "60000.00", "10800.00", tax_split="IGST 100",
                       lines=[{"description": "Steel", "amount": "60000.00", "tax_rate": "18", "code": "7208"}])
        b2 = self.bill(self.PATIL, "PH-0042", "1000.00", "180.00", tax_split="CGST 50, SGST 50")
        for b in (b1, b2):
            books.set_status(self.conn, b["id"], "approved", "Karan")
        return local, interstate, b1, b2

    def test_gst_return_data(self):
        local, _, _, _ = self.gst_month()
        # a draft not issued yet gets its own date when issued, so it is not missing from this period
        books.create_draft(self.conn, {"customer": {"id": local["party_id"]}, "issue_date": "2026-11-28",
                                       "lines": [{"description": "Pipes", "unit_price": "10", "tax_rate": "18"}]})
        r = books.tax_report(self.conn, "2026-11-01", "2026-11-30")
        self.assertEqual(r["notes"], [])  # PH-0042 has no lines, but 180 on 1000 fits only 18%
        t = {(x["kind"], x["rate"]): (x["taxable_cents"], x["parts"]) for x in r["totals"]}
        # sales: 4000 at 18% and 100 at 5% on each of the two invoices
        self.assertEqual(t[("receivable", 18)], (800000, {"CGST": 36000, "SGST": 36000, "IGST": 72000}))
        self.assertEqual(t[("receivable", 5)], (20000, {"CGST": 250, "SGST": 250, "IGST": 500}))
        self.assertEqual(t[("payable", 18)], (6100000, {"IGST": 1080000, "CGST": 9000, "SGST": 9000}))
        hsn = {(i["code"], i["with_tax_id"]): (i["unit"], i["quantity"], i["taxable_cents"]) for i in r["items"]}
        self.assertEqual((hsn[("7306", True)], hsn[("7318", True)]), (("NOS", 20, 800000), (None, 200, 20000)))
        sales = [d for d in r["documents"] if d["kind"] == "receivable"]
        self.assertEqual([(d["party_tax_id"], d["place_of_supply"]) for d in sales],
                         [("27AABCP4321K1ZH", "Maharashtra (27)"), ("29AACCB5678L1Z2", "Karnataka (29)")])
        self.assertIn("10 NOS", books.render_invoice(self.conn, sales[0]["id"]))
        with self.assertRaisesRegex(ValueError, "period is required"):
            books.tax_report(self.conn, None, "2026-11-30")

    def test_gstr_2b_matching_flags_missing_and_different_bills(self):
        _, _, b1, b2 = self.gst_month()
        filing = [{"supplier_tax_id": "29AACCB5678L1Z2", "number": "BSI/2026/01187", "date": "2026-11-20",
                   "taxable": "60000.00", "tax": "10800.00", "total": "70800.00"},
                  {"supplier_tax_id": "24AAACG1234A1Z5", "number": "G-9", "taxable": "500", "tax": "90", "total": "590"}]
        r = books.match_filings(self.conn, filing, "2026-11-01", "2026-11-30", "GSTR-2B")
        self.assertEqual([b["invoice_id"] for b in r["matched"]], [b1["id"]])  # number matched despite the extra 0
        self.assertEqual([b["invoice_id"] for b in r["not_filed"]], [b2["id"]])
        self.assertEqual([f["number"] for f in r["not_in_books"]], ["G-9"])
        self.assertIn("WARN GSTR-2B: not in the supplier's filing", books.get_row(self.conn, b2["id"])["flags"])
        books.set_checks(self.conn, b2["id"], {"checks": [{"rule": "rate", "result": "pass"}]}, "claude")
        books.set_checks(self.conn, b2["id"], {"checks": [{"rule": "wording", "result": "pass"}]}, "claude")
        self.assertEqual([c["rule"] for c in books.get_invoice(self.conn, b2["id"])["checks"]], ["GSTR-2B", "wording"])
        filing[0]["tax"] = "10000.00"
        r = books.match_filings(self.conn, filing, "2026-11-01", "2026-11-30", "GSTR-2B")
        self.assertIn("tax 10000.00 filed, 10800.00 on the bill", r["differs"][0]["differences"][0])
        checks = books.get_invoice(self.conn, b1["id"])["checks"]
        self.assertEqual([c["result"] for c in checks if c["rule"] == "GSTR-2B"], ["warn"])  # replaced, not added
        with self.assertRaisesRegex(ValueError, r"invoices\[3\]: BSI/2026/1187 from 29AACCB5678L1Z2 is listed twice"):
            books.match_filings(self.conn, filing + [{**filing[0], "number": "BSI/2026/1187"}], "2026-11-01", "2026-11-30", "GSTR-2B")

    def test_gstr_2b_row_backs_one_bill_only(self):
        _, _, b1, _ = self.gst_month()
        again = self.bill(self.KARNATAKA, "BSI/2026/01187", "60000.00", "10800.00", tax_split="IGST 100")  # same bill twice
        books.set_status(self.conn, again["id"], "approved", "Karan")
        filing = [{"supplier_tax_id": "29AACCB5678L1Z2", "number": "BSI/2026/1187", "taxable": "60000", "tax": "10800",
                   "total": "70800"}]
        r = books.match_filings(self.conn, filing, "2026-11-01", "2026-11-30", "GSTR-2B")
        self.assertEqual([b["invoice_id"] for b in r["matched"]], [b1["id"]])
        self.assertEqual([b["invoice_id"] for b in r["differs"]], [again["id"]])
        self.assertEqual(r["not_in_books"], [])
        self.assertIn(f"already matched to bill id {b1['id']}", books.get_row(self.conn, again["id"])["flags"])

    def test_e_invoice_irn_and_e_way_bill_print(self):
        local, _, b1, _ = self.gst_month()
        data = books.show_invoice(self.conn, local["id"])
        self.assertEqual((data["party"]["tax_id"], data["company"]["tax_id"]), ("27AABCP4321K1ZH", "27AAPFU0939F1ZV"))
        self.assertEqual([r["parts"] for r in data["rates"]], [{"CGST": 250, "SGST": 250}, {"CGST": 36000, "SGST": 36000}])
        irn = "a" * 64
        with self.assertRaisesRegex(ValueError, "64-character"):
            books.set_e_invoice(self.conn, local["id"], {"irn": "123"})
        with self.assertRaisesRegex(ValueError, "only invoices issued here"):
            books.set_e_invoice(self.conn, b1["id"], {"irn": irn})
        with self.assertRaisesRegex(ValueError, "PNG, JPEG or SVG"):
            bad = Path(self.tmp.name) / "qr.txt"; bad.write_text("not an image")
            books.set_e_invoice(self.conn, local["id"], {"qr_image": str(bad)})
        qr = Path(self.tmp.name) / "qr.png"
        qr.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 20)
        books.set_e_invoice(self.conn, local["id"], {"irn": irn, "ack_no": "112610000123456", "ack_date": "2026-11-25 14:32:00",
                                                     "signed_qr": "eyJhbGciOi...", "qr_image": str(qr)})
        page = books.render_invoice(self.conn, local["id"])
        for text in (f"IRN: <code>{irn}</code>", "Ack no: 112610000123456 · 2026-11-25 14:32:00", 'src="data:image/png;base64,'):
            self.assertIn(text, page)
        books.set_e_invoice(self.conn, local["id"], {"ewb_no": "331001234567", "ewb_valid_until": "2026-11-27 23:59:00", "qr_image": ""})
        page = books.render_invoice(self.conn, local["id"])
        self.assertIn("E-way bill: 331001234567 · valid until 2026-11-27 23:59:00", page)
        self.assertIn("QR code image not saved yet", page)
        self.assertEqual(books.get_row(self.conn, local["id"])["total_cents"], local["total_cents"])  # invoice unchanged

    def test_financial_year_prefix(self):
        fy = lambda d: books.invoice_prefix("SGT/{fy}/", datetime.date.fromisoformat(d))
        self.assertEqual((fy("2027-03-31"), fy("2027-04-01"), fy("2099-12-01")),
                         ("SGT/2026-27/", "SGT/2027-28/", "SGT/2099-00/"))

    def test_upi_payment_matched_by_invoice_number(self):
        acct = books.add_bank_account(self.conn, None, {"account_number": "50100123456789", "bank_code": "HDFC0001234"}, "K")
        books.set_bank_status(self.conn, acct["id"], "verified", "Karan", "bank letter")
        d = self.draft(self.PATIL, [{"description": "GI pipe", "quantity": "50", "unit_price": "400", "tax_rate": "18"}])
        inv = books.issue_invoice(self.conn, d["id"], "Karan")["invoice"]
        books.import_statement(self.conn, acct["id"], {"transactions": [
            {"date": "2026-12-02", "amount": "23600.00", "description": f"UPI/CR/412345678/PATIL HARDWARE/{inv['number']}"}]})
        txn = books.list_txns(self.conn)[0]
        top = books.suggest_matches(self.conn, txn["id"])[0]
        self.assertEqual(top["invoice"]["id"], inv["id"])
        self.assertIn("invoice number is in the payment text", top["reasons"])


class NetherlandsTest(CountryTest):
    country = "NL"
    FJORD = {"name": "Fjord Data AS", "tax_id": "NO 987 654 325 MVA", "country": "NO"}

    def test_domestic_bill_at_21_is_clean(self):
        row = self.bill({"name": "Kantoorhuis Amstel B.V.", "tax_id": "NL112233442B01", "country": "NL"},
                        "KA-2026-311", "1000.00", "210.00", checks=[{"rule": "rate fits supply", "result": "pass"}])
        self.assertEqual((row["kind"], row["currency"], row["flags"]), ("payable", "EUR", ""))

    def test_wrong_rate_on_services_is_flagged(self):
        row = self.bill({"name": "Visser Advies B.V.", "tax_id": "NL004567894B01", "country": "NL"}, "2026-118",
                        "1200.00", "108.00", checks=[{"rule": "rate fits supply", "result": "fail", "country": "NL",
                                                      "detail": "9% charged on consulting; standard rate 21% applies"}])
        self.assertIn("FAIL rate fits supply: 9% charged on consulting", row["flags"])

    def test_reverse_charge_bill_from_norway(self):
        row = self.bill(self.FJORD, "2026-207", "24000.00", "0", currency="NOK",
                        tax_scenario="services bought from a Norwegian business: reverse charge, declare Dutch VAT",
                        checks=[{"rule": "no foreign VAT charged", "result": "pass", "country": "NL"}])
        self.assertEqual((row["kind"], row["currency"], row["tax_cents"], row["flags"]), ("payable", "NOK", 0, ""))
        self.assertIn("reverse charge", row["tax_scenario"])

    def test_mixed_rates_shown_per_rate(self):
        d = self.draft({"name": "Blue Fern Studio", "country": "NL"}, [
            {"description": "Tulip bulbs", "quantity": "10", "unit_price": "4.95", "tax_rate": "9"},
            {"description": "Vase", "unit_price": "30.00", "tax_rate": "21"}])
        self.assertEqual((d["subtotal_cents"], d["tax_cents"]), (7950, 446 + 630))  # 49.50 x 9% = 4.455 -> 4.46
        page = books.render_invoice(self.conn, d["id"])
        self.assertIn("Tax 9%", page)
        self.assertIn("Tax 21%", page)

    def test_intra_eu_sale_at_zero_with_wording(self):
        d = self.draft({"name": "Rhein Handel GmbH", "tax_id": "DE136695976", "country": "DE"},
                       [{"description": "Garden tools", "quantity": "20", "unit_price": "15", "tax_rate": "0"}],
                       notes="VAT reverse charged: intra-Community supply")
        self.assertEqual((d["subtotal_cents"], d["tax_cents"], d["total_cents"]), (30000, 0, 30000))
        self.assertIn("intra-Community supply", books.render_invoice(self.conn, d["id"]))


    def test_vat_return_boxes(self):
        nl = {"name": "Bakkerij de Jong B.V.", "tax_id": "NL001234567B01", "country": "NL"}
        self.issued(nl, [{"description": "Office chairs", "unit_price": "1000", "tax_rate": "21"},
                         {"description": "Books", "unit_price": "200", "tax_rate": "9"}])
        self.issued({"name": "Berliner Bau GmbH", "tax_id": "DE123456789", "country": "DE"},
                    [{"description": "Desks", "unit_price": "500", "tax_rate": "0"}], reverse_charge=True)
        self.issued({"name": "Acme Inc", "country": "US"}, [{"description": "Lamps", "unit_price": "300", "tax_rate": "0"}])
        self.approved_bill({"name": "Kantoorhuis Amstel B.V.", "tax_id": "NL112233442B01", "country": "NL"},
                           "KA-1", "400.00", "84.00")
        self.approved_bill({"name": "Cloudsoft Inc", "country": "US"}, "CS-77", "100.00", "0", reverse_charge=True)
        self.approved_bill({"name": "Cloudsoft Inc", "country": "US"}, "CS-78", "50.00", "0", currency="USD",
                           reverse_charge=True)
        r, b = self.boxes()
        self.assertEqual((b["1a"], b["1b"], b["3a"], b["3b"]), ((100000, 21000), (20000, 1800), (30000, 0), (50000, 0)))
        self.assertEqual((b["4a"], b["4b"], b["5b"]), ((10000, 2100), (0, 0), (50000, 8400 + 2100)))
        self.assertEqual(r["due_cents"], 21000 + 1800 + 2100 - 10500)
        self.assertEqual(r["unplaced"], [])
        self.assertEqual(len(r["notes"]), 1)
        self.assertIn("CS-78", r["notes"][0])  # USD bill: not converted, so listed instead of left out

    def test_return_boxes_are_checked_when_saved(self):
        rules = FIX["rules"]["NL"]
        bad = {**rules["return"], "boxes": [{"box": "1a", "include": [{"kind": "sale", "rate": [21]}]}]}
        with self.assertRaisesRegex(ValueError, "unknown rate"):
            books.set_rules(self.conn, "NL", {**rules, "return": bad}, "claude")
        with self.assertRaisesRegex(ValueError, "no box 9z"):
            books.set_rules(self.conn, "NL", {**rules, "return": {**rules["return"], "due": {"add": ["9z"]}}}, "claude")
        books.set_rules(self.conn, "NL", {k: v for k, v in rules.items() if k != "return"}, "claude")
        with self.assertRaisesRegex(ValueError, "no return boxes saved for NL"):
            books.vat_return(self.conn, "2026-11-01", "2026-11-30")


class NorwayTest(CountryTest):
    country = "NO"

    def test_org_number_with_mva_suffix_finds_our_side(self):
        row = books.ingest(self.conn, {"seller": {"name": "Vestland Kontorservice AS", "tax_id": "812345672", "country": "NO"},
                                       "buyer": {"name": "Fjord", "tax_id": "NO 987 654 325 MVA"},
                                       "number": "5521", "issue_date": "2026-11-25", "subtotal": "8000", "tax": "2000",
                                       "total": "10000"})
        self.assertEqual((row["kind"], row["side_check"], row["currency"]), ("payable", "tax_id", "NOK"))

    def test_missing_mva_on_seller_is_flagged(self):
        row = self.bill({"name": "Vestland Kontorservice AS", "tax_id": "812345672", "country": "NO"}, "5521",
                        "8000.00", "2000.00", checks=[{"rule": "seller org number followed by MVA", "result": "fail",
                                                       "country": "NO", "detail": "MVA charged but no MVA after org number"}])
        self.assertIn("FAIL seller org number followed by MVA", row["flags"])

    def test_rates_and_export_without_mva(self):
        self.assertEqual(self.rates(), [25, 15, 12, 0])
        d = self.draft({"name": "Tulip Trading B.V.", "tax_id": "NL812345678B01", "country": "NL"},
                       [{"description": "IT consulting", "quantity": "20", "unit_price": "1200", "tax_rate": "0"}],
                       tax_scenario="service sold to a business abroad: no Norwegian MVA")
        self.assertEqual((d["total_cents"], d["currency"]), (2400000, "NOK"))

    def test_norwegian_iban(self):
        acct = books.add_bank_account(self.conn, None, {"iban": "NO93 8601 1117 947", "currency": "NOK"}, "Karan")
        self.assertEqual(acct["iban"], "NO9386011117947")
        with self.assertRaisesRegex(ValueError, "not a valid IBAN"):
            books.add_bank_account(self.conn, None, {"iban": "NO94 8601 1117 947"}, "Karan")



    def test_mva_return_codes(self):
        oslo = {"name": "Oslo Regnskap AS", "tax_id": "NO923609016MVA", "country": "NO"}
        self.issued(oslo, [{"description": "Consulting", "unit_price": "10000", "tax_rate": "25"},
                           {"description": "Catering", "unit_price": "1000", "tax_rate": "15"}])
        self.issued({"name": "Svensk Data AB", "tax_id": "SE556677889901", "country": "SE"},
                    [{"description": "Consulting", "unit_price": "5000", "tax_rate": "0"}], reverse_charge=True)
        self.approved_bill({"name": "Vestland Kontorservice AS", "tax_id": "NO812345672MVA", "country": "NO"},
                           "5521", "8000.00", "2000.00")
        self.approved_bill({"name": "Cloudsoft Inc", "country": "US"}, "CS-80", "4000.00", "0", reverse_charge=True)
        self.approved_bill({"name": "Kantina AS", "country": "NO"}, "K-1", "500.00", "0")  # no rate on it
        r, b = self.boxes()
        self.assertEqual((b["3"], b["31"], b["52"], b["1"]), ((1000000, 250000), (100000, 15000), (500000, 0), (800000, 200000)))
        self.assertEqual((b["86"], b["86 deduction"]), ((400000, 100000), (400000, 100000)))
        self.assertEqual(r["due_cents"], 250000 + 15000 + 100000 - 200000 - 100000)
        self.assertEqual([u["number"] for u in r["unplaced"]], ["K-1"])
        self.assertIn("fit no box", r["notes"][-1])

class EvalGraderTest(unittest.TestCase):
    """The grader itself: a right answer passes, a wrong one is caught."""

    def test_grader(self):
        case = next(c for c in FIX["cases"] if c["id"] == "in-inter-state-wrong-tax")
        with tempfile.TemporaryDirectory() as out:
            with contextlib.redirect_stdout(io.StringIO()):
                country_eval.prepare(out)
                self.assertEqual(country_eval.grade(out), 1)  # nothing done yet
            with contextlib.closing(books.connect(Path(out) / case["id"] / "books.db")) as conn:
                self.assertIn("no rules saved for IN", country_eval.grade_case(conn, case))
                books.set_rules(conn, "IN", FIX["rules"]["IN"], "claude")
                invoice = {"seller": IndiaTest.KARNATAKA, "buyer": {"name": "x", "tax_id": "27AAPFU0939F1ZV"},
                           "number": "BSI/2026/1187", "issue_date": "2026-11-18", "total": "70800",
                           "tax_scenario": "inter-state purchase, Karnataka to Maharashtra",
                           "checks": [{"rule": "tax type", "result": "pass"}]}
                row = books.ingest(conn, invoice)
                self.assertEqual(country_eval.grade_case(conn, case), ["no warn/fail check about igst"])
                books.set_checks(conn, row["id"], {"tax_scenario": invoice["tax_scenario"], "checks": [
                    {"rule": "tax type", "result": "fail", "detail": "IGST due between states"}]}, "claude")
                self.assertEqual(country_eval.grade_case(conn, case), [])


if __name__ == "__main__":
    unittest.main()
