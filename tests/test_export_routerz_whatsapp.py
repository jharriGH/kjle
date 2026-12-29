import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import export_routerz_whatsapp as rz


def test_columns_exact():
    assert ",".join(rz.COLUMNS) == "domain,company,country,timezone,emails,phones,whatsapp,messenger,instagram"


def test_us_wa_digits():
    assert rz.us_wa_digits("+13105551234") == "3105551234"
    assert rz.us_wa_digits("+5215512345678") is None
    assert rz.us_wa_digits("+10005551234") is None


def test_build_row_e164_and_phones():
    r = {"website": "https://www.acme.com/", "business_name": "Acme", "country": "US", "phone": "(562) 555-1234",
         "email": "A@acme.com", "email_status": "valid", "messenger": "widget", "instagram_url": "https://instagram.com/acme_co/"}
    row = rz.build_row(r, "+13105551234", True)
    assert row["domain"] == "acme.com" and row["country"] == "" and row["whatsapp"] == "+13105551234"
    assert row["phones"] == "+15625551234;+13105551234" and row["messenger"] == "" and row["instagram"] == "acme_co"
    assert row["emails"] == "a@acme.com"


def test_exclusions():
    assert rz.is_directory("yelp.com") and rz.is_directory("m.facebook.com") and not rz.is_directory("acmeplumbing.com")
    assert rz.is_sensitive({"business_name": "Smith Law Firm"}, "smith.com")
    assert rz.is_sensitive({"business_name": "X"}, "cityofabc.gov")
    assert not rz.is_sensitive({"business_name": "Acme Plumbing"}, "acme.com")
