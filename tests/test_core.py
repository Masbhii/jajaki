import ast
from pathlib import Path

import pytest

from app.contacts import extract_role_emails, is_mobile_id, normalize_email, normalize_phone_id, wa_link
from app.leads import branch_counts, normalize_website, parse_overpass, size_bucket
from app.netguard import BlockedURL, check_url, pinned_request
from app.templating import render, render_subject


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0812-3456-7890", "+6281234567890"),
        ("+62 812 3456 7890", "+6281234567890"),
        ("+62 (0)812 3456 7890", "+6281234567890"),
        ("(021) 8983 1234", "+622189831234"),
        ("021 89831234; 0812 3456 789", "+622189831234"),
        ("021-5551234 ext. 12", "+62215551234"),
        ("0812 3456 7890 x99", "+6281234567890"),
        ("0812 3456 7890 #99", "+6281234567890"),
        ("+1 415 555 0100", None),
        ("14045", None),
        ("hubungi 0812345678", None),
        ("", None),
        # Real-world Indonesian formats (mobile, regional landlines, delimiters)
        ("6281234567890", "+6281234567890"),
        ("0812.3456.7890", "+6281234567890"),
        ("0851-5555-6666", "+6285155556666"),
        ("022-4231234", "+62224231234"),
        ("(031) 534 1234", "+62315341234"),
        ("0274-512345", "+62274512345"),
        ("061-4567890 extn 5", "+62614567890"),
        ("081234567890 / 021-5551234", "+6281234567890"),
        ("081398765432 | 081234567890", "+6281398765432"),
        ("1500123", None),
        ("+65 6123 4567", None),
        ("0812345", None),
    ],
)
def test_phone(raw, expected):
    assert normalize_phone_id(raw) == expected


def test_is_mobile_id_distinguishes_mobile_and_landline():
    assert is_mobile_id("+6281234567890") is True
    assert is_mobile_id("+6285155556666") is True
    assert is_mobile_id("+622189831234") is False
    assert is_mobile_id("+62224231234") is False


def test_only_role_emails_and_no_filenames():
    text = "Info@Toko.co.id budi.santoso@toko.co.id info@toko.co.id logo@2x.png sales@toko.com."
    assert extract_role_emails(text) == ["info@toko.co.id", "sales@toko.com"]


def test_obfuscated_and_tagged_addresses():
    assert extract_role_emails("kontak: info (at) toko (dot) co.id") == ["info@toko.co.id"]
    text = "info+web@toko.co.id sales.jkt@toko.co.id budi@toko.co.id"
    assert extract_role_emails(text) == ["info+web@toko.co.id", "sales.jkt@toko.co.id"]


def test_indonesian_role_emails_and_personal_filtering():
    text = (
        "Hubungi Halo@KopiSenja.id, kontak [at] ptmaju [dot] co.id, "
        "cs.bandung@toko.co.id, admin+order@usaha.id, sales {at} pabrik (dot) id, "
        "atau dewi.kartika@ptmaju.co.id dan rahmat@kopisenja.id."
    )
    assert extract_role_emails(text) == [
        "halo@kopisenja.id",
        "cs.bandung@toko.co.id",
        "admin+order@usaha.id",
        "kontak@ptmaju.co.id",
        "sales@pabrik.id",
    ]


def test_normalize_email():
    assert normalize_email(" <Info@Toko.co.id>. ") == "info@toko.co.id"
    assert normalize_email("bukan-email") is None


def test_wa_needs_opt_in_and_mobile():
    with pytest.raises(PermissionError):
        wa_link("+6281234567890", "halo", opted_in=False)
    with pytest.raises(ValueError):
        wa_link("+622189831234", "halo")
    with pytest.raises(ValueError):
        wa_link("+6281234567890", "   ")
    assert wa_link("+6281234567890", "a & b").endswith("?text=a%20%26%20b")


@pytest.mark.parametrize(
    "url",
    ["ftp://x.com", "http://user:pw@x.com", "http://x.com:8080", "http://[bad", "http://x.com:99999"],
)
def test_blocked_shapes(url):
    with pytest.raises(BlockedURL):
        check_url(url, lambda _: ["93.184.216.34"])


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "10.0.0.5",
        "169.254.169.254",
        "192.168.1.1",
        "100.64.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "fd00::1",
        "0.0.0.0",
        "224.0.0.1",
    ],
)
def test_blocked_addresses(ip):
    with pytest.raises(BlockedURL):
        check_url("https://evil.example", lambda _: ["93.184.216.34", ip])


def test_garbage_address_is_blocked_not_crashing():
    with pytest.raises(BlockedURL):
        check_url("https://x.example", lambda _: ["not-an-ip"])


def test_public_address_allowed_and_pinned():
    assert check_url("https://ok.example/a", lambda _: ["93.184.216.34"]) == ["93.184.216.34"]
    url, headers = pinned_request("https://ok.example/a?b=1", lambda _: ["93.184.216.34"])
    assert url == "https://93.184.216.34/a?b=1" and headers["Host"] == "ok.example"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("kopia.example", "https://kopia.example"),
        ("//kopia.example/x", "https://kopia.example/x"),
        ("mailto:info@kopia.example", None),
        ("bukan domain", None),
        ("", None),
    ],
)
def test_normalize_website(raw, expected):
    assert normalize_website(raw) == expected


def test_parse_overpass_and_size():
    node = {
        "type": "node",
        "id": 1,
        "tags": {
            "name": "Kopi\n A",
            "brand": "Kopi A",
            "contact:website": "kopia.example",
            "phone": "0812 3456 7890",
            "email": "info@kopia.example, sales@kopia.example",
        },
    }
    payload = {
        "elements": [
            node,
            node,
            {"type": "way", "id": 2, "tags": {"name": "kopi a"}},
            {"type": "node", "id": 3, "tags": {}},
        ]
    }
    leads = parse_overpass(payload)
    assert [lead.source_ref for lead in leads] == ["node/1", "way/2"]
    assert leads[0].name == "Kopi A"
    assert leads[0].website == "https://kopia.example"
    assert leads[0].alt_emails == ("sales@kopia.example",)
    assert branch_counts(leads)["kopi a"] == 2
    assert size_bucket(2) == "belum diketahui"
    assert size_bucket(12) == "besar"
    assert size_bucket(12, employees=5) == "kecil"


def test_render_is_strict():
    with pytest.raises(ValueError):
        render("Halo $nama", {})
    with pytest.raises(ValueError):
        render("Halo $nama", {"nama": "  "})
    out = render("Halo $nama", {"nama": "PT\r\nBcc: x@y.z"})
    assert out.startswith("Halo PT Bcc: x@y.z\n") and "STOP" in out


def test_dollar_before_digit_is_literal_and_stop_line_is_idempotent():
    assert render("Harga $5 untuk $nama", {"nama": "A"}).startswith("Harga $5 untuk A")
    assert render("Biaya $$5", {"nama": "A"}).startswith("Biaya $5")
    once = render("Halo $nama", {"nama": "A"})
    assert once.count("STOP") == 1 and render(once, {"nama": "A"}).count("STOP") == 1


def test_subject_is_single_line_and_capped():
    assert render_subject("Halo $nama", {"nama": "PT\nA"}) == "Halo PT A"
    with pytest.raises(ValueError):
        render_subject("x" * 130, {})


@pytest.mark.parametrize("module_name", ["contacts.py", "leads.py", "templating.py"])
def test_pure_domain_modules_have_no_io_imports(module_name: str) -> None:
    forbidden = {"socket", "httpx", "psycopg", "os", "pathlib", "subprocess", "urllib.request"}
    source = (Path(__file__).resolve().parents[1] / "app" / module_name).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert not (imported & forbidden), f"Unexpected I/O import in {module_name}: {imported & forbidden}"
