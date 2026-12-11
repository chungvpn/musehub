"""Cookie handling for muse.ai accounts.

People paste cookies in several shapes; all of them are normalised to a single
``Cookie:`` header value here:

* ``hatch_sess=...; hatch_gw=...; datr=...``            (DevTools / curl)
* ``Cookie: hatch_sess=...`` line prefix                  (copy as header)
* ``{"hatch_sess": "...", "datr": "..."}``                (JSON object)
* ``[{"name": "hatch_sess", "value": "...", ...}]``       (cookie-editor JSON)
* Netscape ``cookies.txt`` rows (7 tab-separated columns)
"""

from __future__ import annotations

import json
import re
from typing import Iterable

REQUIRED = ("hatch_sess",)
RECOMMENDED = ("hatch_gw", "datr")
KNOWN = ("hatch_sess", "hatch_gw", "datr", "hatch_vml", "hatch_native_auth_device")

# Cookie values are opaque base64url-ish blobs; anything wildly outside this
# range is a paste accident (e.g. a whole HTML page).
_PAIR_RE = re.compile(r"^\s*([A-Za-z0-9_.\-]{1,64})\s*=\s*(\S*)\s*$")


class CookieParseError(ValueError):
    pass


def _from_json(raw: str) -> str | None:
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    pairs: list[tuple[str, str]] = []
    if isinstance(data, dict):
        if isinstance(data.get("cookies"), dict):  # {"cookies": {...}}
            data = data["cookies"]
        for k, v in data.items():
            if isinstance(k, str) and isinstance(v, (str, int, float)):
                pairs.append((k, str(v)))
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and "name" in item and "value" in item:
                pairs.append((str(item["name"]), str(item["value"])))
    if not pairs:
        return None
    return _join(pairs)


def _from_netscape(lines: Iterable[str]) -> str | None:
    pairs: list[tuple[str, str]] = []
    for line in lines:
        line = line.removeprefix("#HttpOnly_")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) >= 7 and cols[0].lower() in ("muse.ai", ".muse.ai"):
            pairs.append((cols[5], cols[6]))
    return _join(pairs) if pairs else None


def _join(pairs: Iterable[tuple[str, str]]) -> str:
    seen: dict[str, str] = {}
    for k, v in pairs:
        k = k.strip()
        if k and k not in seen:
            seen[k] = v
    return "; ".join(f"{k}={v}" for k, v in seen.items())


def parse_cookies(raw: str) -> str:
    """Return a normalised ``a=b; c=d`` cookie header.

    Raises CookieParseError with a Traditional Chinese explanation when the
    input cannot be understood or lacks ``hatch_sess``.
    """
    if not raw or not raw.strip():
        raise CookieParseError("沒有貼上 Cookie。請從瀏覽器 DevTools 複製 muse.ai 的 Cookie。")
    text = raw.strip()
    if len(text) > 60000:
        raise CookieParseError("Cookie 內容過長，請只貼 muse.ai 的 Cookie（不是整頁原始碼）。")

    if text.startswith("{") or text.startswith("["):
        joined = _from_json(text)
        if joined is not None:
            return _require(joined)

    jar = _from_netscape(text.splitlines())
    if jar is not None:
        return _require(jar)

    # Strip a leading "Cookie:" label and surrounding quotes/newlines.
    body = re.sub(r"^\s*cookie\s*:\s*", "", text, flags=re.IGNORECASE)
    body = body.replace("\r", "\n").strip().strip('"').strip("'")
    if "\n" in body:
        # Several lines of "name=value" pairs.
        parts = []
        for line in body.splitlines():
            line = line.strip().rstrip(";")
            if line:
                parts.append(line)
        body = "; ".join(parts)

    pairs: list[tuple[str, str]] = []
    for chunk in body.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        m = _PAIR_RE.match(chunk)
        if not m:
            raise CookieParseError(
                f"Cookie 格式無法辨識（{chunk[:40]!r}）。請貼成 hatch_sess=...; hatch_gw=... 的格式。")
        pairs.append((m.group(1), m.group(2)))
    if not pairs:
        raise CookieParseError("Cookie 內容為空。")
    return _require(_join(pairs))


def _require(header: str) -> str:
    if not header:
        raise CookieParseError("Cookie 內容為空。")
    names = {p.split("=", 1)[0] for p in header.split("; ")}
    missing = [n for n in REQUIRED if n not in names]
    if missing:
        raise CookieParseError(
            "缺少 " + "、".join(missing) + "。請確認是在已登入 muse.ai 的頁面複製 Cookie（包含 hatch_sess）。")
    return header


def cookie_names(header: str) -> list[str]:
    return [p.split("=", 1)[0] for p in header.split("; ") if "=" in p]


def mask(header: str) -> str:
    """Short description of a cookie set for the API/UI (never the values)."""
    names = cookie_names(header)
    return ", ".join(names)
