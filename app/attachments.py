"""Attachment validation, classification and on-disk storage.

Uploaded images, videos, audio and documents live under ``data/uploads`` and
are addressed by an opaque id, never by a client-supplied path. The database
keeps the metadata (``attachments`` table) and messages reference attachment
ids; the reader endpoint re-checks the session before serving a file, so a
MuseHub URL cannot be used as a public file host.
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

# Images the chat UI can show inline, plus common documents the agents accept.
IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp"}
VIDEO_EXT = {"mp4", "webm", "mov", "m4v"}
AUDIO_EXT = {"mp3", "wav", "m4a", "ogg", "oga", "aac"}
DOC_EXT = {
    "pdf", "txt", "md", "markdown", "csv", "json", "jsonl", "xml", "yaml", "yml",
    "log", "html", "htm", "css", "js", "ts", "py", "sh", "zip",
    "doc", "docx", "xls", "xlsx", "ppt", "pptx", "rtf",
}
ALLOWED_EXT = IMAGE_EXT | VIDEO_EXT | AUDIO_EXT | DOC_EXT

# Files that must never be treated as chat attachments (executables/scripts
# that a browser or the host might later run).
BLOCKED_EXT = {
    "exe", "msi", "bat", "cmd", "com", "scr", "ps1", "vbs", "jar", "apk",
    "dll", "so", "dylib", "app", "deb", "rpm", "bin", "iso", "dmg",
}

MIME_BY_EXT = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
    "gif": "image/gif", "webp": "image/webp",
    "mp4": "video/mp4", "webm": "video/webm", "mov": "video/quicktime",
    "m4v": "video/x-m4v",
    "mp3": "audio/mpeg", "wav": "audio/wav", "m4a": "audio/mp4",
    "ogg": "audio/ogg", "oga": "audio/ogg", "aac": "audio/aac",
    "pdf": "application/pdf", "txt": "text/plain", "md": "text/markdown",
    "markdown": "text/markdown", "csv": "text/csv", "json": "application/json",
    "jsonl": "application/x-ndjson", "xml": "application/xml",
    "yaml": "text/yaml", "yml": "text/yaml", "log": "text/plain",
    "html": "text/html", "htm": "text/html", "css": "text/css",
    "js": "text/javascript", "ts": "text/plain", "py": "text/x-python",
    "sh": "text/plain", "zip": "application/zip",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "ppt": "application/vnd.ms-powerpoint",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "rtf": "application/rtf",
}

TEXT_EXT = {"txt", "md", "markdown", "csv", "json", "jsonl", "xml", "yaml", "yml",
            "log", "html", "htm", "css", "js", "ts", "py", "sh", "rtf"}

SAFE_NAME_RE = re.compile(r"[^\w\-. ()\[\]\u4e00-\u9fff]+", re.UNICODE)


class AttachmentError(ValueError):
    """A rejected upload with a message that can be shown to the user."""


def extension_of(filename: str) -> str:
    name = (filename or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    if "." not in name:
        return ""
    return name.rsplit(".", 1)[-1].lower().strip()


def safe_filename(filename: str, fallback: str = "file") -> str:
    """Keep the user's name readable while removing path/HTML surprises."""
    name = (filename or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    name = name.replace("\x00", "").strip()
    name = SAFE_NAME_RE.sub("_", name).strip(" ._")
    if not name:
        name = fallback
    if len(name) > 120:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 10:
            name = stem[: 120 - len(ext) - 1] + "." + ext
        else:
            name = name[:120]
    return name


def classify(filename: str, declared_mime: str = "", head: bytes = b"") -> tuple[str, str]:
    """Return (mime, kind) or raise AttachmentError.

    ``head`` is the first chunk of the file; images, PDFs and the container
    formats we accept are checked by magic bytes so a renamed executable does
    not slip through as an image.
    """
    ext = extension_of(filename)
    if not ext:
        raise AttachmentError("檔案沒有副檔名，無法判斷類型。")
    if ext in BLOCKED_EXT:
        raise AttachmentError(f"不允許上傳 .{ext} 執行檔。")
    if ext not in ALLOWED_EXT:
        raise AttachmentError(
            f"不支援 .{ext} 檔案。可上傳圖片（jpg/png/gif/webp）、"
            "影片（mp4/webm）、音訊與常見文件（pdf/txt/md/csv/json/zip…）。")

    mime = MIME_BY_EXT.get(ext) or (declared_mime or "").split(";")[0].strip()
    if not mime:
        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"

    if ext in IMAGE_EXT:
        if not _looks_like_image(head):
            raise AttachmentError("這不是有效的圖片檔（內容與副檔名不符）。")
        return mime, "image"
    if ext == "pdf" and head and not head.lstrip().startswith(b"%PDF"):
        raise AttachmentError("這不是有效的 PDF 檔。")
    if ext in VIDEO_EXT:
        return mime, "video"
    if ext in AUDIO_EXT:
        return mime, "audio"
    return mime, "file"


def _looks_like_image(head: bytes) -> bool:
    if not head:
        return False
    if head.startswith(b"\xff\xd8\xff"):          # JPEG
        return True
    if head.startswith(b"\x89PNG\r\n\x1a\n"):     # PNG
        return True
    if head[:6] in (b"GIF87a", b"GIF89a"):        # GIF
        return True
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":  # WebP
        return True
    return False


def is_texty(mime: str, filename: str = "") -> bool:
    if mime.startswith("text/"):
        return True
    return extension_of(filename) in TEXT_EXT


class AttachmentStore:
    """Writes uploads under one directory and returns metadata rows."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def new_path(self, filename: str) -> tuple[str, Path]:
        ext = extension_of(filename) or "bin"
        now = datetime.now(timezone.utc)
        folder = self.root / f"{now:%Y}" / f"{now:%m}"
        folder.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex
        rel = str(Path(f"{now:%Y}") / f"{now:%m}" / f"{token}.{ext}")
        return rel, folder / f"{token}.{ext}"

    def save_bytes(self, data: bytes, filename: str, declared_mime: str = "",
                   *, origin: str = "user") -> dict:
        if not data:
            raise AttachmentError("檔案是空的。")
        mime, kind = classify(filename, declared_mime, data[:64])
        name = safe_filename(filename)
        rel, target = self.new_path(name)
        target.write_bytes(data)
        os.chmod(target, 0o600)
        return {
            "id": uuid.uuid4().hex,
            "kind": kind,
            "filename": name,
            "mime": mime,
            "size": len(data),
            "path": rel,
            "sha256": hashlib.sha256(data).hexdigest(),
            "origin": origin,
        }

    def save_stream(self, stream, filename: str, declared_mime: str = "",
                    *, max_bytes: int, origin: str = "user") -> dict:
        """Stream an upload to disk while enforcing the size limit."""
        if max_bytes <= 0:
            raise AttachmentError("伺服器沒有設定上傳上限。")
        ext = extension_of(filename)
        if ext in BLOCKED_EXT:
            raise AttachmentError(f"不允許上傳 .{ext} 執行檔。")
        if ext not in ALLOWED_EXT:
            classify(filename, declared_mime)  # raises the friendly error
        name = safe_filename(filename)
        rel, target = self.new_path(name)
        digest = hashlib.sha256()
        size = 0
        head = b""
        try:
            with target.open("wb") as out:
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    if not head:
                        head = chunk[:64]
                    size += len(chunk)
                    if size > max_bytes:
                        raise AttachmentError(
                            f"檔案超過上限（{max_bytes // (1024 * 1024)} MB）。")
                    digest.update(chunk)
                    out.write(chunk)
            if size == 0:
                raise AttachmentError("檔案是空的。")
            mime, kind = classify(name, declared_mime, head)
            os.chmod(target, 0o600)
        except BaseException:
            try:
                target.unlink()
            except OSError:
                pass
            raise
        return {
            "id": uuid.uuid4().hex,
            "kind": kind,
            "filename": name,
            "mime": mime,
            "size": size,
            "path": rel,
            "sha256": digest.hexdigest(),
            "origin": origin,
        }

    def resolve(self, rel: str) -> Path:
        """Resolve a stored relative path, refusing anything outside root."""
        root = self.root.resolve()
        candidate = (root / rel).resolve()
        if candidate != root and root not in candidate.parents:
            raise AttachmentError("檔案路徑不正確。")
        return candidate


def public_attachment(row: dict) -> dict:
    """The shape the browser sees (never the on-disk path)."""
    return {
        "id": row["id"],
        "kind": row.get("kind") or "file",
        "name": row.get("filename") or row.get("name") or "file",
        "filename": row.get("filename") or row.get("name") or "file",
        "mime": row.get("mime") or "application/octet-stream",
        "size": int(row.get("size") or 0),
        "url": f"/api/media/{row['id']}",
        "origin": row.get("origin") or "user",
    }
