"""Composer layout contract (v1.3.0).

The phone composer must be: one compact toolbar row (the 自動討論 pill), the
attachment tray, then a single non-wrapping row holding [attach][textarea]
[stop][send]. The standalone @all button was removed; @all lives in the @
mention popup only.

These are static-asset assertions (no browser): they pin the structure and the
CSS that produced the broken 390px layout (textarea width:100% plus a separate
@all button pushed the send button onto its own line).
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "static"


def _html(client):
    return client.get("/").text


def test_standalone_all_button_is_gone(auth_client):
    html = _html(auth_client)
    assert 'id="btn-all"' not in html
    assert "tool-btn" not in html
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "#btn-all" not in js
    assert "function insertAll" not in js


def test_all_is_still_offered_in_the_mention_popup(auth_client):
    html = _html(auth_client)
    assert 'id="mention-pop"' in html
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    # The @ popup builds its first row from the synthetic ALL_ITEM.
    assert "__all__" in js
    assert "全員討論" in js


def test_textarea_stop_and_send_share_one_row(auth_client):
    html = _html(auth_client)
    row = re.search(r'<div id="composer-row" class="composer-row">(.*?)</div>', html, re.S)
    assert row, "composer-row wrapper missing"
    inner = row.group(1)
    assert 'id="composer-input"' in inner
    assert 'id="btn-stop"' in inner
    assert 'id="btn-send"' in inner
    # Attach sits on the left, then input, stop and send pinned right.
    assert inner.index('id="btn-attach"') < inner.index('id="composer-input"')
    assert inner.index('id="composer-input"') < inner.index('id="btn-stop"') < inner.index('id="btn-send"')
    # The discussion pill stays above, outside the input row.
    tools = re.search(r'<div id="composer-tools"[^>]*>(.*?)</div>', html, re.S)
    assert tools and 'id="btn-discuss"' in tools.group(1)
    assert 'id="btn-discuss"' not in inner


def test_composer_css_never_wraps_and_input_can_shrink(auth_client):
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    row = re.search(r"\.composer-row \{(.*?)\}", css, re.S)
    assert row, ".composer-row rule missing"
    body = row.group(1)
    assert "flex-wrap: nowrap" in body
    assert "width: 100%" in body
    textarea = re.search(r"\.composer textarea \{(.*?)\}", css, re.S)
    assert textarea, ".composer textarea rule missing"
    assert "flex: 1 1 0" in textarea.group(1)
    assert "min-width: 0" in textarea.group(1)
    # The global `textarea { width: 100% }` must be neutralised inside the row.
    assert "width: auto" in textarea.group(1)
    assert "flex: 0 0 auto" in re.search(r"\.composer-row \.send-btn \{(.*?)\}", css, re.S).group(1)


def test_attachment_controls_are_present(auth_client):
    html = _html(auth_client)
    assert 'id="btn-attach"' in html
    assert 'id="attachment-tray"' in html
    assert 'id="lightbox"' in html
    assert 'type="file" id="file-input" multiple' in html
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "/api/uploads" in js
    assert "addEventListener('paste'" in js
    assert "attachment_ids" in js


def test_assets_are_versioned_for_the_new_release(auth_client):
    html = _html(auth_client)
    assert "/static/styles.css?v=1.4.0" in html
    assert "/static/app.js?v=1.4.0" in html
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert "musehub-v10" in sw
    assert "/static/app.js?v=1.4.0" in sw
    assert "/static/styles.css?v=1.4.0" in sw
