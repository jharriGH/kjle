import asyncio
import pytest
from api.lib import scan_fields as sf
from api.lib import safe_fetch as sfe


def test_email_prefers_business_domain_and_filters_junk():
    h = ('<a href="mailto:noreply@acme.com">x</a><img src="logo@2x.png">'
         '<a href="mailto:acme.owner@gmail.com">g</a><a href="mailto:info@acme.com?subject=hi">b</a>'
         'foo@example.com u003e@sentry.io')
    assert sf.extract_email(h, "www.acme.com") == "info@acme.com"


def test_email_text_fallback_and_none():
    assert sf.extract_email("<p>Call us: bob@smithplumbing.net</p>", "smithplumbing.net") == "bob@smithplumbing.net"
    assert sf.extract_email("<p>nothing</p><img src=a@2x.jpg>", "x.com") is None


def test_whatsapp_variants():
    assert sf.extract_whatsapp('<a href="https://wa.me/15551234567?text=hi">') == "https://wa.me/15551234567"
    assert sf.extract_whatsapp('<a href="https://api.whatsapp.com/send?phone=15551234567&text=x">') == "https://wa.me/15551234567"
    assert sf.extract_whatsapp('<a href="https://web.whatsapp.com/send?text=x&phone=%2B15551234567">') == "https://wa.me/15551234567"
    assert sf.extract_whatsapp('{"url":"https:\\/\\/wa.me\\/+15551234567"}') == "https://wa.me/15551234567"
    # non-phone signals are never stored
    assert sf.extract_whatsapp('<a href="https://wa.link/abc123">') is None
    assert sf.extract_whatsapp('<div class="whatsapp-chat-widget">') is None
    assert sf.extract_whatsapp('<a href="https://wa.me/message/ABCDEF">') is None
    assert sf.extract_whatsapp('<a href="https://chat.whatsapp.com/Abc123">') is None
    assert sf.extract_whatsapp('<a href="tel:+15551234567">WhatsApp us</a>') is None
    assert sf.whatsapp_e164("https://wa.me/15551234567") == "+15551234567"
    assert sf.whatsapp_e164("widget") is None and sf.whatsapp_e164("https://wa.link/x") is None
    assert sf.extract_whatsapp("<p>hello</p>") is None


def test_messenger_variants():
    assert sf.extract_messenger('<a href="https://m.me/acmeplumbing">') == "https://m.me/acmeplumbing"
    assert sf.extract_messenger('<div class="fb-customerchat" page_id="1234567890">') == "https://m.me/1234567890"
    assert sf.extract_messenger('<div class="fb-customerchat">') == "widget"
    assert sf.extract_messenger("<p>hi</p>") is None


def test_yelp_and_owner():
    assert sf.extract_yelp('<a href="https://www.yelp.com/biz/acme-plumbing-long-beach?x=1">') == "https://www.yelp.com/biz/acme-plumbing-long-beach"
    assert sf.extract_owner("<p>Owner: John Smith</p>") == "John Smith"
    assert sf.extract_owner("<p>Founded by Maria Lopez in 1999.</p>") == "Maria Lopez"
    assert sf.extract_owner("<p>Owner: Our Team</p>") is None
    ld = '<script type="application/ld+json">{"@type":"LocalBusiness","founder":{"@type":"Person","name":"Dana Reyes"}}</script>'
    assert sf.extract_owner(ld) == "Dana Reyes"


def test_extract_respects_existing():
    out = sf.extract_fields('<a href="mailto:a@b-co.com">', "https://b-co.com", True, True)
    assert "email" not in out


@pytest.mark.parametrize("ip,ok", [("8.8.8.8", True), ("10.0.0.1", False), ("192.168.1.5", False),
                                    ("127.0.0.1", False), ("169.254.169.254", False), ("100.64.0.1", False),
                                    ("::1", False), ("fd00::1", False), ("::ffff:10.0.0.1", False)])
def test_ip_public(ip, ok):
    assert sfe.ip_is_public(ip) is ok


@pytest.mark.parametrize("site", ["http://127.0.0.1/", "http://169.254.169.254/latest/meta-data", "localhost",
                                  "http://10.1.2.3:8080/", "http://[::1]/", "http://example.com:22/"])
def test_safe_fetch_blocks(site):
    assert asyncio.run(sfe.safe_fetch_html(site)) == (None, None)
