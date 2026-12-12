"""``/api/desktop/*`` — the routes only the Windows desktop build registers.

They are added by ``create_app(..., desktop=controller)``; the Docker image
calls ``create_app()`` without a controller and therefore never exposes them,
so the online hub's surface stays exactly as it was.
"""

from __future__ import annotations

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel

from .desktop import DesktopController, qr_png, qr_svg
from .security import SESSION_COOKIE

NO_STORE = {"Cache-Control": "no-store"}


class LanToggleIn(BaseModel):
    enabled: bool


def register_desktop_routes(app: FastAPI, controller: DesktopController) -> None:
    """Attach the desktop-only endpoints to ``app``."""

    def require_auth(request: Request) -> None:
        security = app.state.security
        if not security.verify_session(request.cookies.get(SESSION_COOKIE)):
            raise HTTPException(status_code=401, detail="需要登入")

    def require_csrf(request: Request) -> None:
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return
        if request.headers.get("x-musehub") != "1":
            raise HTTPException(status_code=403, detail="缺少 X-MuseHub 標頭")

    @app.get("/api/desktop/lan")
    async def desktop_lan(_: None = Depends(require_auth)):
        return controller.status()

    @app.post("/api/desktop/lan")
    async def desktop_lan_toggle(body: LanToggleIn, request: Request,
                                 _: None = Depends(require_auth)):
        require_csrf(request)
        return controller.switch(bool(body.enabled))

    @app.get("/api/desktop/lan/qr.svg")
    async def desktop_lan_qr_svg(_: None = Depends(require_auth)):
        return _qr_response(controller, "svg")

    @app.get("/api/desktop/lan/qr.png")
    async def desktop_lan_qr_png(_: None = Depends(require_auth)):
        return _qr_response(controller, "png")


def _qr_response(controller: DesktopController, kind: str) -> Response:
    url = controller.lan_url()
    if not url:
        raise HTTPException(status_code=409, detail="尚未開放區網連線")
    if kind == "png":
        return Response(qr_png(url), media_type="image/png", headers=dict(NO_STORE))
    return Response(qr_svg(url), media_type="image/svg+xml", headers=dict(NO_STORE))
