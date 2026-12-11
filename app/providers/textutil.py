"""Shared text helpers for provider adapters."""

from __future__ import annotations


def friendly_http_error(status: int, body: str) -> str:
    body = (body or "").strip().replace("\n", " ")
    if status == 400:
        return f"請求被拒絕（400）：{body[:200]}"
    if status == 404:
        return "找不到模型或端點（404）。請確認模型名稱與 API 網址。"
    if status == 429:
        return "達到速率或額度上限（429），請稍後再試。"
    if status >= 500:
        return f"對方伺服器錯誤（{status}），請稍後再試。"
    return f"API 回應錯誤（{status}）：{body[:200]}"


def error_message_from_body(body: str) -> str:
    """Extract the message field from common error JSON shapes."""
    import json
    try:
        data = json.loads(body)
    except ValueError:
        return body[:300]
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])[:300]
        if isinstance(err, str):
            return err[:300]
        if data.get("message"):
            return str(data["message"])[:300]
        if data.get("detail"):
            return str(data["detail"])[:300]
    return body[:300]
