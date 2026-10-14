from email.message import EmailMessage

from app.channels import email as em

OWN = "support@mytronlabs.com"


def make(frm="atul@gmail.com", **headers):
    m = EmailMessage()
    m["From"] = frm
    m["Subject"] = headers.pop("Subject", "Question")
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content("hello")
    return m


def test_automated_detection():
    assert not em.is_automated(make(), "atul@gmail.com", OWN)
    assert em.is_automated(make(), OWN, OWN)  # own address -> loop guard
    assert em.is_automated(make("x@y.com"), "noreply@y.com", OWN)
    assert em.is_automated(make(Auto_Submitted="auto-replied"), "a@b.com", OWN)
    assert em.is_automated(make(Precedence="bulk"), "a@b.com", OWN)
    assert em.is_automated(make(List_Unsubscribe="<mailto:x>"), "a@b.com", OWN)
    assert em.is_automated(make(Subject="Out of office: back Monday"), "a@b.com", OWN)


def test_clean_body_strips_quotes_and_signature():
    raw = "Thanks, how do I get paid?\n\nOn Tue, 7 Oct 2026 at 12:24, MyTron Labs <s@x.com> wrote:\n> Welcome, Atul\n> Your account is ready"
    assert em.clean_body(raw) == "Thanks, how do I get paid?"
    assert em.clean_body("Hi\n> quoted\nmore\n-- \nAtul") == "Hi\nmore"


def test_html_only_body():
    m = EmailMessage()
    m.set_content("<p>Hello <b>there</b></p>", subtype="html")
    assert "Hello" in em._body_text(m) and "<" not in em._body_text(m)


def test_conv_id_hides_address_and_is_stable():
    a = em.conv_id_for("Atul@Gmail.com")
    assert a == em.conv_id_for("atul@gmail.com") and "gmail" not in a


def test_header_injection_blocked():
    assert "\n" not in em._safe_header("Hi\r\nBcc: evil@x.com")
