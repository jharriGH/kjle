import csv
from scripts import export_realpricez as ex


def test_columns_exact_order():
    assert ",".join(ex.COLUMNS) == ("domain,company,country,timezone,emails,phones,whatsapp,messenger,"
                                    "instagram,address,owner_name,linkedin,yelp")


def test_domain_and_phone_helpers():
    assert ex.domain_of("https://www.Acme.com/x") == "acme.com"
    assert ex.domain_of("acme.com") == "acme.com"
    assert ex.is_business_phone("(310) 555-1234") is True
    assert ex.is_business_phone("310-555-0123") is False       # 555-01xx fictional
    assert ex.is_business_phone("1111111111") is False
    assert ex.is_business_phone("123") is False
    assert ex.is_business_phone("0105551234") is False


def test_build_row_and_widget_blank():
    r = {"website": "https://www.acme.com", "business_name": "Acme", "state": "CA", "city": "Long Beach",
         "zip": "90802", "address": "1 Main St", "email": "A@Acme.com", "email_status": "valid",
         "phone": "3105551234", "whatsapp": "widget", "messenger": "https://m.me/acme",
         "instagram_url": "https://instagram.com/acme", "owner_name": "J Smith", "yelp_url": "https://www.yelp.com/biz/a"}
    row = ex.build_row(r, True, True)
    assert list(row) == ex.COLUMNS
    assert row["domain"] == "acme.com" and row["emails"] == "a@acme.com" and row["phones"] == "+13105551234"
    assert row["whatsapp"] == "" and row["messenger"] == "https://m.me/acme"
    assert row["address"] == "1 Main St, Long Beach, CA 90802" and row["country"] == "US"
    assert ex.build_row(r, False, False)["phones"] == "" and ex.build_row(r, False, False)["emails"] == ""
