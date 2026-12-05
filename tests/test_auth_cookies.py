from fastapi.responses import RedirectResponse

from app.api.auth import _cookie_domain, _set_auth_cookies
from app.config import settings


def test_google_callback_cookies_are_shared_with_frontend(monkeypatch):
    monkeypatch.setattr(settings, "BASE_URL", "https://backend.vynl.maharsh.me")
    monkeypatch.setattr(settings, "FRONTEND_URL", "https://vynl.maharsh.me")
    monkeypatch.setattr(settings, "COOKIE_DOMAIN", None)

    assert _cookie_domain() == ".vynl.maharsh.me"
    response = RedirectResponse("https://vynl.maharsh.me/", status_code=303)
    _set_auth_cookies(response, "access", "refresh", "csrf")
    cookies = response.headers.getlist("set-cookie")
    assert len(cookies) == 3
    assert all("domain=.vynl.maharsh.me" in cookie.lower() for cookie in cookies)
    assert "httponly" in cookies[0].lower()
    assert "httponly" in cookies[1].lower()
    assert "httponly" not in cookies[2].lower()
