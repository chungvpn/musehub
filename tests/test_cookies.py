import pytest

from app.muse.cookies import CookieParseError, mask, parse_cookies

HEADER = "hatch_sess=abc123; hatch_gw=gw_1; datr=xyz"


def test_header_string():
    assert parse_cookies(HEADER) == HEADER


def test_cookie_prefix_and_quotes():
    assert parse_cookies('Cookie: "hatch_sess=abc123; datr=xyz"') == "hatch_sess=abc123; datr=xyz"


def test_json_object():
    raw = '{"hatch_sess": "abc123", "datr": "x y"}'
    assert parse_cookies(raw) == "hatch_sess=abc123; datr=x y"


def test_nested_json_cookies():
    raw = '{"cookies": {"hatch_sess": "abc", "hatch_gw": "gw"}}'
    assert parse_cookies(raw) == "hatch_sess=abc; hatch_gw=gw"


def test_json_array_from_extension():
    raw = '[{"name": "hatch_sess", "value": "abc", "domain": ".muse.ai"},' \
          ' {"name": "datr", "value": "d1"}]'
    assert parse_cookies(raw) == "hatch_sess=abc; datr=d1"


def test_netscape_jar():
    jar = "\n".join([
        "# Netscape HTTP Cookie File",
        "#HttpOnly_.muse.ai\tTRUE\t/\tTRUE\t1999999999\thatch_sess\tabc",
        ".muse.ai\tTRUE\t/\tTRUE\t1999999999\tdatr\tdd",
        ".example.com\tTRUE\t/\tTRUE\t1999999999\tnope\tno",
    ])
    assert parse_cookies(jar) == "hatch_sess=abc; datr=dd"


def test_multiline_pairs():
    assert parse_cookies("hatch_sess=abc;\nhatch_gw=g1;") == "hatch_sess=abc; hatch_gw=g1"


def test_missing_hatch_sess_is_an_error():
    with pytest.raises(CookieParseError) as exc:
        parse_cookies("datr=xyz; foo=bar")
    assert "hatch_sess" in str(exc.value)


def test_garbage_is_an_error():
    with pytest.raises(CookieParseError):
        parse_cookies("<!DOCTYPE html><html>login page</html>")
    with pytest.raises(CookieParseError):
        parse_cookies("   ")


def test_duplicates_keep_first():
    assert parse_cookies("hatch_sess=a; hatch_sess=b") == "hatch_sess=a"


def test_mask_never_shows_values():
    masked = mask(HEADER)
    assert "abc123" not in masked and "hatch_sess" in masked
