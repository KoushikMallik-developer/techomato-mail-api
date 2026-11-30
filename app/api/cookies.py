from fastapi import Response

from app.api.deps import ACCESS_COOKIE, REFRESH_COOKIE
from app.core.config import get_settings
from app.services.auth import IssuedSession


def set_auth_cookies(response: Response, issued: IssuedSession) -> None:
    s = get_settings()
    common = {"httponly": True, "secure": s.cookie_secure, "samesite": s.cookie_samesite, "domain": s.cookie_domain}
    response.set_cookie(ACCESS_COOKIE, issued.access_token, max_age=s.access_token_ttl_minutes * 60,
                        path="/", **common)
    # Refresh cookie only travels to the auth endpoints.
    response.set_cookie(REFRESH_COOKIE, issued.refresh_token, max_age=s.refresh_token_ttl_days * 86400,
                        path=f"{s.api_prefix}/auth", **common)


def clear_auth_cookies(response: Response) -> None:
    s = get_settings()
    common = {"httponly": True, "secure": s.cookie_secure, "samesite": s.cookie_samesite, "domain": s.cookie_domain}
    response.delete_cookie(ACCESS_COOKIE, path="/", **common)
    response.delete_cookie(REFRESH_COOKIE, path=f"{s.api_prefix}/auth", **common)
