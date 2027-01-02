"""Local Phase 4 login and read-only backend adapter for investigate_sources."""
import re
from contextlib import contextmanager

import httpx

from .network import resolve_base_url


class BackendError(ValueError):
    """An Agent request failed. Messages omit credentials and response bodies."""

    def __init__(self, message, *, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def _request(client, method, path, *, expected=200, **kwargs):
    try:
        response = client.request(method, path, **kwargs)
    except httpx.TimeoutException:
        raise BackendError("後端請求逾時") from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError):
        raise BackendError("無法完成本機後端請求") from None
    allowed = (expected,) if isinstance(expected, int) else tuple(expected)
    if response.status_code not in allowed:
        raise BackendError(f"後端回應 HTTP {response.status_code}",
                           status_code=response.status_code)
    if response.status_code == 204:
        return
    try:
        data = response.json()
    except (ValueError, RecursionError):
        raise BackendError("後端回應不是有效 JSON",
                           status_code=response.status_code) from None
    if not isinstance(data, dict):
        raise BackendError("後端回應須為 JSON 物件",
                           status_code=response.status_code)
    return data


@contextmanager
def agent_session(username, password, *, port=8000, mode=None):
    """Yield get(path, **query) only for a verified Agent session (local or explicit compose)."""
    base_url = resolve_base_url("backend", mode=mode, port=port, error_cls=BackendError)
    with httpx.Client(base_url=base_url, timeout=5.0,
                      trust_env=False, follow_redirects=False) as client:
        def get(path, **query):
            if client.is_closed:
                raise BackendError("工作階段已關閉")
            if (not isinstance(path, str)
                    or not re.fullmatch(r"/api/v1(?:/[A-Za-z0-9_.-]{1,80})+", path)
                    or any(part in (".", "..") for part in path.split("/"))):
                raise BackendError("後端查詢路徑無效")
            return _request(client, "GET", path, params=query)

        login = _request(client, "POST", "/api/v1/auth/login",
                         json={"username": username, "password": password})
        token = login.get("access_token")
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
            raise BackendError("後端登入憑證格式無效")
        client.headers["Authorization"] = f"Bearer {token}"
        completed = False
        try:
            if login.get("token_type") != "bearer" or login.get("role") != "agent":
                raise BackendError("須使用 Agent 服務帳號")
            identity = get("/api/v1/auth/me")
            if identity.get("username") != username or identity.get("role") != "agent":
                raise BackendError("無法確認 Agent 帳號與角色")
            yield get
            completed = True
        finally:
            try:
                _request(client, "POST", "/api/v1/auth/logout", expected=204)
            except BackendError:
                if completed:
                    raise
            finally:
                del client.headers["Authorization"]
