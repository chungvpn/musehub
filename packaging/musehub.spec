# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for MuseHub.exe (single file, no console window).

Built by ``.github/workflows/build-windows.yml`` and by hand with:

    pyinstaller --noconfirm --clean packaging/musehub.spec

What goes in:

* ``desktop_entry.py`` as the entry script (zero-config .env, desktop window,
  LAN switch, QR);
* ``app/static`` (the whole PWA front-end) next to the code, so
  ``app/paths.py::static_dir()`` finds it under ``sys._MEIPASS``;
* ``uvicorn`` loop/protocol implementations, ``curl_cffi``'s bundled libcurl,
  ``cryptography``, ``protobuf``, ``noiseprotocol`` and ``qrcode`` (whose import
  graph pulls Pillow, so Pillow stays in — it also feeds the tray icon);
* ``pywebview`` + ``pythonnet`` for the Edge WebView2 window, and ``pystray``
  for the tray icon. ``webview/lib`` holds the WebView2 .NET assemblies and
  WebView2Loader.dll, which travel with the exe;
* Playwright's Python package *including its node driver* — the driver is what
  launches the installed Microsoft Edge / Chrome (``channel="msedge"``).
  Chromium itself is deliberately **not** bundled: it is ~200 MB and Windows
  already ships a browser that works.

``console=False`` is what removes the black console window. The startup banner
still reaches a redirected stdout (``Start-Process -RedirectStandardOutput`` in
the CI smoke test) because ``desktop_entry._ensure_std_streams`` reopens the
inherited handle when PyInstaller leaves ``sys.stdout`` as ``None``.
"""

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).resolve().parent  # packaging/ → project root
ENTRY = ROOT / "desktop_entry.py"
ICON = ROOT / "packaging" / "icon.ico"

datas = [(str(ROOT / "app" / "static"), "app/static")]
if ICON.is_file():
    # The tray icon is loaded from the bundle at runtime.
    datas.append((str(ICON), "packaging"))
binaries: list = []
hiddenimports: list = []

# Packages whose data files / dynamic libraries / lazy submodules must travel
# with the exe. collect_all is tolerant of a package that this build machine
# does not have (the Windows-only GUI packages on Linux, playwright's browsers
# are never installed in CI).
for package in (
    "uvicorn",
    "curl_cffi",
    "playwright",
    "cryptography",
    "noiseprotocol",
    "google.protobuf",
    "websockets",
    "httptools",
    "watchfiles",
    "webview",
    "pystray",
):
    try:
        pkg_datas, pkg_binaries, pkg_hidden = collect_all(package)
    except Exception as exc:  # pragma: no cover - build-time only
        print(f"[musehub.spec] skip {package}: {exc}")
        continue
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

# uvicorn loads these by name at runtime ("uvicorn.loops.auto" → …)
hiddenimports += collect_submodules("uvicorn")
hiddenimports += [
    "qrcode",
    "qrcode.constants",
    "qrcode.util",
    "qrcode.main",
    "qrcode.image.svg",
    "app",
    "app.main",
    "app.paths",
    "app.config",
    "app.db",
    "app.hub",
    "app.security",
    "app.attachments",
    "app.desktop",
    "app.desktop_api",
    "app.muse.protocol",
    "app.muse.browser_login",
    "app.muse.cookies",
    "app.muse.proto",
    "app.providers",
    "app.providers.base",
    "app.providers.muse_provider",
    "app.providers.openai_compat",
    "app.providers.gemini",
    "app.providers.textutil",
    "app.providers.demo",
]

if sys.platform == "win32":
    # Imported lazily by the window / tray code, so PyInstaller cannot see them.
    hiddenimports += [
        "webview.platforms.winforms",
        "webview.platforms.edgechromium",
        "webview.platforms.win32",
        "pystray._win32",
        "clr",
        "pythonnet",
        "clr_loader",
    ]

a = Analysis(
    [str(ENTRY)],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "unittest",
        "pydoc_data",
        "matplotlib",
        "numpy",
        "scipy",
        "pandas",
        "PyQt5",
        "PyQt6",
        "PySide2",
        "PySide6",
        "notebook",
        "IPython",
        "webview.platforms.gtk",
        "webview.platforms.qt",
        "webview.platforms.cef",
        "webview.platforms.cocoa",
        "webview.platforms.android",
        "pystray._gtk",
        "pystray._appindicator",
        "pystray._xorg",
        "pystray._darwin",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="MuseHub",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON) if ICON.is_file() else None,
)
