import base64
import copy
import hashlib
import http.server
import json
import logging
import os
import re
import secrets
import socketserver
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import requests
from fastmcp import FastMCP
from oauthlib.oauth1 import Client as OAuth1Client
from requests_oauthlib import OAuth1Session

HTTP_METHODS = {
    "get",
    "post",
    "put",
    "patch",
    "delete",
    "options",
    "head",
    "trace",
}

LOGGER = logging.getLogger("xmcp.x_api")
OAUTH_LOGGER = logging.getLogger("xmcp.oauth1")

REQUEST_TOKEN_URL = "https://api.x.com/oauth/request_token"
AUTHORIZE_URL = "https://api.x.com/oauth/authorize"
ACCESS_TOKEN_URL = "https://api.x.com/oauth/access_token"
OAUTH2_AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
OAUTH2_TOKEN_URL = "https://api.x.com/2/oauth2/token"
OAUTH2_EXPIRY_SKEW_SECONDS = 300


def is_truthy(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def parse_csv_env(key: str) -> set[str]:
    raw = os.getenv(key, "")
    if not raw.strip():
        return set()
    return {item.strip() for item in raw.split(",") if item.strip()}


def should_join_query_param(param: dict) -> bool:
    if param.get("in") != "query":
        return False
    schema = param.get("schema", {})
    if schema.get("type") != "array":
        return False
    return param.get("explode") is False


def collect_comma_params(spec: dict) -> set[str]:
    comma_params: set[str] = set()
    components = spec.get("components", {}).get("parameters", {})
    for param in components.values():
        if isinstance(param, dict) and should_join_query_param(param):
            name = param.get("name")
            if isinstance(name, str):
                comma_params.add(name)

    for item in spec.get("paths", {}).values():
        if not isinstance(item, dict):
            continue
        for method, operation in item.items():
            if method.lower() not in HTTP_METHODS or not isinstance(operation, dict):
                continue
            for param in operation.get("parameters", []):
                if not isinstance(param, dict) or "$ref" in param:
                    continue
                if should_join_query_param(param):
                    name = param.get("name")
                    if isinstance(name, str):
                        comma_params.add(name)

    return comma_params


def load_openapi_spec() -> dict:
    url = os.getenv("X_OPENAPI_SPEC_URL", "https://api.x.com/2/openapi.json").strip() or "https://api.x.com/2/openapi.json"
    timeout = _get_env_float("X_OPENAPI_SPEC_TIMEOUT", _get_env_float("X_API_TIMEOUT", 30.0))
    retries = max(1, _get_env_int("X_OPENAPI_FETCH_RETRIES", 3))
    backoff_seconds = max(0.0, _get_env_float("X_OPENAPI_FETCH_BACKOFF_SECONDS", 2.0))
    cache_path_raw = os.getenv("X_OPENAPI_SPEC_CACHE_PATH", "").strip()
    if cache_path_raw:
        cache_path = Path(cache_path_raw).expanduser()
    else:
        xdg_cache_home = os.getenv("XDG_CACHE_HOME", "").strip()
        cache_root = Path(xdg_cache_home).expanduser() if xdg_cache_home else Path.home() / ".cache"
        cache_path = cache_root / "xmcp" / "openapi_spec.json"

    def _validate_spec(spec: dict) -> dict:
        if not isinstance(spec, dict) or not isinstance(spec.get("paths"), dict):
            raise RuntimeError("OpenAPI spec is missing a valid top-level 'paths' object.")
        return spec

    def _load_cached_spec() -> dict:
        cached = json.loads(cache_path.read_text())
        return _validate_spec(cached)

    def _write_cached_spec(spec: dict) -> None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_path.with_suffix(cache_path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(spec))
        tmp_path.replace(cache_path)

    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            LOGGER.info(
                "Fetching OpenAPI spec from %s (attempt %d/%d)",
                url,
                attempt,
                retries,
            )
            response = requests.get(url, timeout=timeout)
            response.raise_for_status()
            spec = _validate_spec(response.json())
            try:
                _write_cached_spec(spec)
                LOGGER.info("Cached OpenAPI spec at %s", cache_path)
            except Exception as cache_write_exc:
                LOGGER.warning("Fetched live OpenAPI spec but could not update cache %s: %s", cache_path, cache_write_exc)
            return spec
        except Exception as exc:
            last_error = exc
            LOGGER.warning(
                "OpenAPI fetch failed on attempt %d/%d: %s",
                attempt,
                retries,
                exc,
            )
            if attempt < retries and backoff_seconds > 0:
                time.sleep(backoff_seconds * attempt)

    if cache_path.exists():
        try:
            spec = _load_cached_spec()
            cached_at = datetime.fromtimestamp(cache_path.stat().st_mtime, tz=timezone.utc)
            LOGGER.warning(
                "Using cached OpenAPI spec from %s (cached_at=%s) after fetch failure: %s",
                cache_path,
                cached_at.isoformat().replace("+00:00", "Z"),
                last_error,
            )
            return spec
        except Exception as cache_exc:
            LOGGER.warning("Cached OpenAPI spec at %s is unusable: %s", cache_path, cache_exc)

    raise RuntimeError(
        f"Failed to fetch OpenAPI spec from {url} after {retries} attempt(s) and no usable cache was available."
    ) from last_error


def _compile_path_template(path_template: str) -> re.Pattern[str]:
    escaped = re.escape(path_template)
    escaped = re.sub(r"\\\{[^/]+\\\}", r"[^/]+", escaped)
    return re.compile(f"^{escaped}$")


def _get_env_int(key: str, default: int) -> int:
    raw = os.getenv(key, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise RuntimeError(f"{key} must be an integer value.")


def _get_env_float(key: str, default: float) -> float:
    raw = os.getenv(key, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        raise RuntimeError(f"{key} must be a numeric value.")


def _callback_url(host: str, port: int, path: str) -> str:
    return f"http://{host}:{port}{path}"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _format_timestamp(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_timestamp(raw: str) -> datetime | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        return datetime.fromisoformat(raw).astimezone(timezone.utc)
    except ValueError:
        return None


def _parse_scope_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    items: list[str] = []
    for part in re.split(r"[\s,]+", raw.strip()):
        part = part.strip()
        if part and part not in items:
            items.append(part)
    return items


def _basic_auth_header(client_id: str, client_secret: str) -> str:
    encoded = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


def _wait_for_callback(host: str, port: int, path: str, timeout_seconds: int) -> tuple[str, str]:
    params: dict[str, str | None] = {"oauth_token": None, "oauth_verifier": None}
    event = threading.Event()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != path:
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"Not found.")
                return
            query = urllib.parse.parse_qs(parsed.query)
            params["oauth_token"] = (query.get("oauth_token") or [None])[0]
            params["oauth_verifier"] = (query.get("oauth_verifier") or [None])[0]
            event.set()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OAuth complete. You may close this tab.")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A003
            OAUTH_LOGGER.debug("OAuth1 callback: " + format, *args)

    class _Server(socketserver.TCPServer):
        allow_reuse_address = True

    server = _Server((host, port), _Handler)
    server.timeout = 1

    deadline = time.time() + timeout_seconds
    try:
        while time.time() < deadline:
            server.handle_request()
            if event.is_set():
                break
    finally:
        server.server_close()

    oauth_token = params.get("oauth_token")
    oauth_verifier = params.get("oauth_verifier")
    if not oauth_token or not oauth_verifier:
        raise TimeoutError("OAuth callback not received before timeout.")
    return oauth_token, oauth_verifier


def _wait_for_oauth2_callback(host: str, port: int, path: str, timeout_seconds: int) -> tuple[str, str]:
    params: dict[str, str | None] = {"code": None, "state": None}
    event = threading.Event()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != path:
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"Not found.")
                return
            query = urllib.parse.parse_qs(parsed.query)
            params["code"] = (query.get("code") or [None])[0]
            params["state"] = (query.get("state") or [None])[0]
            event.set()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OAuth complete. You may close this tab.")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A003
            OAUTH_LOGGER.debug("OAuth2 callback: " + format, *args)

    class _Server(socketserver.TCPServer):
        allow_reuse_address = True

    server = _Server((host, port), _Handler)
    server.timeout = 1

    deadline = time.time() + timeout_seconds
    try:
        while time.time() < deadline:
            server.handle_request()
            if event.is_set():
                break
    finally:
        server.server_close()

    code = params.get("code")
    state = params.get("state")
    if not code or not state:
        raise TimeoutError("OAuth2 callback not received before timeout.")
    return code, state


def run_oauth1_flow() -> tuple[str, str]:
    consumer_key = os.getenv("X_OAUTH_CONSUMER_KEY")
    consumer_secret = os.getenv("X_OAUTH_CONSUMER_SECRET")
    if not consumer_key or not consumer_secret:
        raise RuntimeError(
            "Missing X_OAUTH_CONSUMER_KEY or X_OAUTH_CONSUMER_SECRET for OAuth1 flow."
        )

    callback_host = os.getenv("X_OAUTH_CALLBACK_HOST", "127.0.0.1")
    callback_port = _get_env_int("X_OAUTH_CALLBACK_PORT", 8976)
    callback_path = os.getenv("X_OAUTH_CALLBACK_PATH", "/oauth/callback")
    callback_timeout = _get_env_int("X_OAUTH_CALLBACK_TIMEOUT", 300)

    callback_url = _callback_url(callback_host, callback_port, callback_path)

    oauth = OAuth1Session(
        client_key=consumer_key,
        client_secret=consumer_secret,
        callback_uri=callback_url,
    )
    request_token = oauth.fetch_request_token(REQUEST_TOKEN_URL)
    resource_owner_key = request_token.get("oauth_token")
    resource_owner_secret = request_token.get("oauth_token_secret")
    if not resource_owner_key or not resource_owner_secret:
        raise RuntimeError("Failed to obtain OAuth request token.")

    authorization_url = oauth.authorization_url(AUTHORIZE_URL)
    print("Open this URL to authorize XMCP:")
    print(authorization_url)
    OAUTH_LOGGER.info("Opening browser for OAuth1 consent.")
    try:
        webbrowser.open(authorization_url)
    except Exception as exc:
        OAUTH_LOGGER.warning("Could not open browser automatically: %s", exc)

    oauth_token, oauth_verifier = _wait_for_callback(
        callback_host, callback_port, callback_path, callback_timeout
    )
    if oauth_token != resource_owner_key:
        raise RuntimeError("OAuth callback token does not match request token.")

    oauth = OAuth1Session(
        client_key=consumer_key,
        client_secret=consumer_secret,
        resource_owner_key=resource_owner_key,
        resource_owner_secret=resource_owner_secret,
        verifier=oauth_verifier,
    )
    access_token = oauth.fetch_access_token(ACCESS_TOKEN_URL)
    access_key = access_token.get("oauth_token")
    access_secret = access_token.get("oauth_token_secret")
    if not access_key or not access_secret:
        raise RuntimeError("Failed to obtain OAuth access token.")
    return access_key, access_secret


def load_env() -> None:
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        return
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(env_path, override=True)


def persist_oauth1_tokens(access_token: str, access_secret: str) -> None:
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        return

    replacements = {
        "X_OAUTH_ACCESS_TOKEN": access_token,
        "X_OAUTH_ACCESS_TOKEN_SECRET": access_secret,
    }
    lines = env_path.read_text().splitlines()
    found: set[str] = set()
    updated: list[str] = []

    for line in lines:
        replaced = False
        for key, value in replacements.items():
            if line.startswith(f"{key}="):
                updated.append(f"{key}={value}")
                found.add(key)
                replaced = True
                break
        if not replaced:
            updated.append(line)

    for key, value in replacements.items():
        if key not in found:
            updated.append(f"{key}={value}")

    env_path.write_text("\n".join(updated) + "\n")


def persist_oauth2_tokens(
    access_token: str,
    refresh_token: str,
    token_type: str,
    expires_at: datetime | None,
    scopes: list[str],
) -> None:
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        return

    replacements = {
        "X_OAUTH2_ACCESS_TOKEN": access_token,
        "X_OAUTH2_REFRESH_TOKEN": refresh_token,
        "X_OAUTH2_TOKEN_TYPE": token_type,
        "X_OAUTH2_EXPIRES_AT": _format_timestamp(expires_at),
        "X_OAUTH2_SCOPES": ",".join(scopes),
    }
    lines = env_path.read_text().splitlines()
    found: set[str] = set()
    updated: list[str] = []

    for line in lines:
        replaced = False
        for key, value in replacements.items():
            if line.startswith(f"{key}="):
                updated.append(f"{key}={value}")
                found.add(key)
                replaced = True
                break
        if not replaced:
            updated.append(line)

    for key, value in replacements.items():
        if key not in found:
            updated.append(f"{key}={value}")

    env_path.write_text("\n".join(updated) + "\n")


class OAuth2TokenManager:
    def __init__(self) -> None:
        self.client_id = os.getenv("CLIENT_ID", "").strip()
        self.client_secret = os.getenv("CLIENT_SECRET", "").strip()
        self.callback_host = os.getenv("X_OAUTH2_CALLBACK_HOST", os.getenv("X_OAUTH_CALLBACK_HOST", "127.0.0.1"))
        self.callback_port = _get_env_int(
            "X_OAUTH2_CALLBACK_PORT",
            _get_env_int("X_OAUTH_CALLBACK_PORT", 8976),
        )
        self.callback_path = os.getenv("X_OAUTH2_CALLBACK_PATH", os.getenv("X_OAUTH_CALLBACK_PATH", "/oauth/callback"))
        self.callback_timeout = _get_env_int(
            "X_OAUTH2_CALLBACK_TIMEOUT",
            _get_env_int("X_OAUTH_CALLBACK_TIMEOUT", 300),
        )
        self.scopes = _parse_scope_list(
            os.getenv(
                "X_OAUTH2_SCOPES",
                "bookmark.read,tweet.read,users.read,offline.access",
            )
        )
        self.access_token = ""
        self.refresh_token = ""
        self.token_type = "Bearer"
        self.expires_at = None
        self.reload_from_env()

    @property
    def redirect_uri(self) -> str:
        return _callback_url(self.callback_host, self.callback_port, self.callback_path)

    def configured(self) -> bool:
        return bool(self.client_id)

    def _token_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if self.client_secret:
            headers["Authorization"] = _basic_auth_header(self.client_id, self.client_secret)
        return headers

    def reload_from_env(self) -> None:
        load_env()
        self.access_token = os.getenv("X_OAUTH2_ACCESS_TOKEN", self.access_token or "").strip()
        self.refresh_token = os.getenv("X_OAUTH2_REFRESH_TOKEN", self.refresh_token or "").strip()
        self.token_type = os.getenv("X_OAUTH2_TOKEN_TYPE", self.token_type or "Bearer").strip() or "Bearer"
        expires_at_raw = os.getenv("X_OAUTH2_EXPIRES_AT", _format_timestamp(self.expires_at))
        self.expires_at = _parse_timestamp(expires_at_raw or "")
        parsed_scopes = _parse_scope_list(os.getenv("X_OAUTH2_SCOPES", ""))
        if parsed_scopes:
            self.scopes = parsed_scopes

    def _persist(self) -> None:
        persist_oauth2_tokens(
            self.access_token,
            self.refresh_token,
            self.token_type,
            self.expires_at,
            self.scopes,
        )

    def _apply_token_payload(self, payload: dict) -> None:
        self.access_token = str(payload.get("access_token", "") or "").strip()
        refreshed_token = str(payload.get("refresh_token", self.refresh_token) or self.refresh_token).strip()
        self.refresh_token = refreshed_token
        self.token_type = str(payload.get("token_type", self.token_type or "Bearer") or "Bearer").strip() or "Bearer"
        raw_expires_in = payload.get("expires_in")
        expires_in: int | None = None
        if isinstance(raw_expires_in, (int, float)):
            expires_in = int(raw_expires_in)
        elif isinstance(raw_expires_in, str) and raw_expires_in.strip().isdigit():
            expires_in = int(raw_expires_in.strip())
        if expires_in is not None:
            self.expires_at = _now_utc() + timedelta(seconds=expires_in)
        elif self.access_token and self.expires_at is None:
            self.expires_at = _now_utc() + timedelta(hours=2)
        scope_value = payload.get("scope")
        parsed_scopes = _parse_scope_list(scope_value if isinstance(scope_value, str) else None)
        if parsed_scopes:
            self.scopes = parsed_scopes
        self._persist()

    def _token_request(self, data: dict[str, str]) -> None:
        if not self.configured():
            raise RuntimeError("CLIENT_ID is required for OAuth2 bookmark access.")
        payload = dict(data)
        if not self.client_secret:
            payload.setdefault("client_id", self.client_id)
        response = requests.post(
            OAUTH2_TOKEN_URL,
            headers=self._token_headers(),
            data=payload,
            timeout=30,
        )
        response.raise_for_status()
        self._apply_token_payload(response.json())

    def _expires_soon(self) -> bool:
        if not self.access_token:
            return True
        if self.expires_at is None:
            return False
        return _now_utc() >= self.expires_at - timedelta(seconds=OAUTH2_EXPIRY_SKEW_SECONDS)

    def authorize(self) -> str:
        if not self.configured():
            raise RuntimeError("CLIENT_ID is required for OAuth2 bookmark access.")
        code_verifier = secrets.token_urlsafe(64)[:128]
        code_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode("utf-8")).digest()
        ).decode("ascii").rstrip("=")
        state = secrets.token_urlsafe(24)
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(self.scopes),
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        authorization_url = OAUTH2_AUTHORIZE_URL + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        print("Open this URL to authorize XMCP OAuth2 bookmarks:")
        print(authorization_url)
        OAUTH_LOGGER.info("Opening browser for OAuth2 consent.")
        try:
            webbrowser.open(authorization_url)
        except Exception as exc:
            OAUTH_LOGGER.warning("Could not open browser automatically: %s", exc)
        code, returned_state = _wait_for_oauth2_callback(
            self.callback_host,
            self.callback_port,
            self.callback_path,
            self.callback_timeout,
        )
        if returned_state != state:
            raise RuntimeError("OAuth2 callback state mismatch.")
        data = {
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": self.redirect_uri,
            "code_verifier": code_verifier,
        }
        self._token_request(data)
        if not self.access_token:
            raise RuntimeError("OAuth2 authorization did not return an access token.")
        return self.access_token

    def refresh(self) -> str:
        if not self.refresh_token:
            raise RuntimeError("OAuth2 refresh token missing.")
        data = {
            "refresh_token": self.refresh_token,
            "grant_type": "refresh_token",
            "client_id": self.client_id,
        }
        self._token_request(data)
        if not self.access_token:
            raise RuntimeError("OAuth2 refresh did not return an access token.")
        return self.access_token

    def ensure_access_token(self) -> str:
        self.reload_from_env()
        if self.access_token and not self._expires_soon():
            return self.access_token
        if self.refresh_token:
            try:
                return self.refresh()
            except requests.RequestException as exc:
                LOGGER.warning("OAuth2 refresh failed; falling back to interactive auth: %s", exc)
        return self.authorize()

def setup_logging() -> bool:
    debug_enabled = is_truthy(os.getenv("X_API_DEBUG", "1"))
    if debug_enabled:
        logging.basicConfig(level=logging.INFO)
        LOGGER.setLevel(logging.INFO)
    return debug_enabled


def should_exclude_operation(path: str, operation: dict) -> bool:
    if "/webhooks" in path or "/stream" in path:
        return True

    tags = [tag.lower() for tag in operation.get("tags", []) if isinstance(tag, str)]
    if "stream" in tags or "webhooks" in tags:
        return True

    if operation.get("x-twitter-streaming") is True:
        return True

    return False


def filter_openapi_spec(spec: dict) -> dict:
    filtered = copy.deepcopy(spec)
    paths = filtered.get("paths", {})
    new_paths = {}
    allow_tags = {tag.lower() for tag in parse_csv_env("X_API_TOOL_TAGS")}
    allow_ops = parse_csv_env("X_API_TOOL_ALLOWLIST")
    deny_ops = parse_csv_env("X_API_TOOL_DENYLIST")

    for path, item in paths.items():
        if not isinstance(item, dict):
            continue

        new_item = {}
        for key, value in item.items():
            if key.lower() in HTTP_METHODS:
                if should_exclude_operation(path, value):
                    continue
                operation_id = value.get("operationId")
                operation_tags = [
                    tag.lower() for tag in value.get("tags", []) if isinstance(tag, str)
                ]
                if allow_tags and not (set(operation_tags) & allow_tags):
                    continue
                if allow_ops and operation_id not in allow_ops:
                    continue
                if deny_ops and operation_id in deny_ops:
                    continue
                new_item[key] = value
            else:
                new_item[key] = value

        if any(method.lower() in HTTP_METHODS for method in new_item.keys()):
            new_paths[path] = new_item

    filtered["paths"] = new_paths
    return filtered


def determine_request_auth_mode(operation: dict) -> str:
    security = operation.get("security") or []
    schemes = {
        scheme
        for item in security
        if isinstance(item, dict)
        for scheme in item.keys()
    }
    if "OAuth2UserToken" in schemes and "UserToken" not in schemes:
        return "oauth2_user"
    if "BearerToken" in schemes and "UserToken" not in schemes and "OAuth2UserToken" not in schemes:
        return "bearer"
    return "oauth1"


def build_auth_routes(spec: dict) -> list[tuple[str, re.Pattern[str], str, str]]:
    ranked_routes: list[tuple[int, int, str, re.Pattern[str], str, str]] = []
    for path, item in spec.get("paths", {}).items():
        if not isinstance(item, dict):
            continue
        for method, operation in item.items():
            if method.lower() not in HTTP_METHODS or not isinstance(operation, dict):
                continue
            op_name = operation.get("operationId") or f"{method.upper()} {path}"
            mode = determine_request_auth_mode(operation)
            ranked_routes.append(
                (
                    path.count("{"),
                    -len(path),
                    method.upper(),
                    _compile_path_template(path),
                    op_name,
                    mode,
                )
            )
    ranked_routes.sort(key=lambda item: (item[0], item[1], item[2], item[4]))
    return [(method, pattern, op_name, mode) for _, _, method, pattern, op_name, mode in ranked_routes]


def resolve_request_auth_mode(
    routes: list[tuple[str, re.Pattern[str], str, str]],
    method: str,
    path: str,
) -> tuple[str, str | None]:
    for route_method, pattern, op_name, mode in routes:
        if route_method == method and pattern.match(path):
            return mode, op_name
    return "oauth1", None


def print_tool_list(spec: dict) -> None:
    tools: list[str] = []
    for path, item in spec.get("paths", {}).items():
        if not isinstance(item, dict):
            continue
        for method, operation in item.items():
            if method.lower() not in HTTP_METHODS or not isinstance(operation, dict):
                continue
            op_id = operation.get("operationId")
            if op_id:
                tools.append(op_id)
            else:
                tools.append(f"{method.upper()} {path}")

    tools.sort()
    print(f"Loaded {len(tools)} tools from OpenAPI:")
    for tool in tools:
        print(f"- {tool}")


def get_auth_headers(oauth_token: str | None = None) -> dict:
    env_oauth_token = os.getenv("X_OAUTH_ACCESS_TOKEN", "").strip()
    bearer_token = os.getenv("X_BEARER_TOKEN", "").strip()
    token = oauth_token or env_oauth_token or bearer_token
    if not token:
        raise RuntimeError("Set X_BEARER_TOKEN or provide OAuth1 access token on startup.")
    return {"Authorization": f"Bearer {token}"}


def build_oauth1_client() -> OAuth1Client:
    consumer_key = os.getenv("X_OAUTH_CONSUMER_KEY")
    consumer_secret = os.getenv("X_OAUTH_CONSUMER_SECRET")
    if not consumer_key or not consumer_secret:
        raise RuntimeError(
            "Missing X_OAUTH_CONSUMER_KEY or X_OAUTH_CONSUMER_SECRET for OAuth1 signing."
        )

    access_token = os.getenv("X_OAUTH_ACCESS_TOKEN", "").strip()
    access_secret = os.getenv("X_OAUTH_ACCESS_TOKEN_SECRET", "").strip()
    if not access_token or not access_secret:
        access_token, access_secret = run_oauth1_flow()
        persist_oauth1_tokens(access_token, access_secret)

    if is_truthy(os.getenv("X_OAUTH_PRINT_TOKENS", "0")):
        print("OAuth1 access token:", access_token)
        print("OAuth1 access token secret:", access_secret)
    LOGGER.info(
        "OAuth1 access token loaded (token_len=%d, secret_len=%d)",
        len(access_token),
        len(access_secret),
    )
    return OAuth1Client(
        client_key=consumer_key,
        client_secret=consumer_secret,
        resource_owner_key=access_token,
        resource_owner_secret=access_secret,
        signature_type="AUTH_HEADER",
    )


def print_oauth1_header_probe(oauth1_client: OAuth1Client, base_url: str) -> None:
    probe_url = f"{base_url}/2/users/me"
    _, signed_headers, _ = oauth1_client.sign(
        probe_url,
        http_method="GET",
        headers={},
    )
    auth_header = signed_headers.get("Authorization")
    if auth_header:
        print("OAuth1 Authorization header (sample GET /2/users/me):", auth_header)
    else:
        print("OAuth1 Authorization header missing from signed probe request.")


def create_mcp() -> FastMCP:
    load_env()
    debug_enabled = setup_logging()
    parser_flag = os.getenv("FASTMCP_EXPERIMENTAL_ENABLE_NEW_OPENAPI_PARSER")
    if parser_flag is not None:
        os.environ["FASTMCP_EXPERIMENTAL_ENABLE_NEW_OPENAPI_PARSER"] = parser_flag

    base_url = os.getenv("X_API_BASE_URL", "https://api.x.com")
    timeout = _get_env_float("X_API_TIMEOUT", 30.0)

    oauth1_client = build_oauth1_client()
    print_oauth_header = is_truthy(os.getenv("X_OAUTH_PRINT_AUTH_HEADER", "0"))
    if print_oauth_header:
        print_oauth1_header_probe(oauth1_client, base_url)

    spec = load_openapi_spec()
    filtered_spec = filter_openapi_spec(spec)
    comma_params = collect_comma_params(filtered_spec)
    auth_routes = build_auth_routes(filtered_spec)
    needs_oauth2_user = any(mode == "oauth2_user" for _, _, _, mode in auth_routes)
    oauth2_manager = OAuth2TokenManager() if needs_oauth2_user else None
    if needs_oauth2_user and oauth2_manager and not oauth2_manager.configured():
        raise RuntimeError(
            "CLIENT_ID is required to expose OAuth2-only X endpoints such as bookmarks."
        )
    print_tool_list(filtered_spec)

    async def normalize_query_params(request: httpx.Request) -> None:
        if not comma_params:
            return
        params = list(request.url.params.multi_items())
        grouped: dict[str, list[str]] = {}
        ordered: list[str] = []
        normalized: list[tuple[str, str]] = []

        for key, value in params:
            if key in comma_params:
                if key not in grouped:
                    ordered.append(key)
                grouped.setdefault(key, []).append(value)
            else:
                normalized.append((key, value))

        if not grouped:
            return

        for key in ordered:
            values: list[str] = []
            for raw in grouped[key]:
                for part in raw.split(","):
                    part = part.strip()
                    if part and part not in values:
                        values.append(part)
            if values:
                normalized.append((key, ",".join(values)))

        request.url = request.url.copy_with(params=normalized)

    b3_flags = os.getenv("X_B3_FLAGS", "1")

    async def apply_request_auth(request: httpx.Request) -> None:
        request.headers["X-B3-Flags"] = b3_flags
        auth_mode, op_name = resolve_request_auth_mode(auth_routes, request.method.upper(), request.url.path)
        request.extensions["xmcp_auth_mode"] = auth_mode
        if op_name:
            request.extensions["xmcp_operation_name"] = op_name

        if auth_mode == "oauth2_user":
            if oauth2_manager is None:
                raise RuntimeError("OAuth2 token manager is not configured for bookmark access.")
            access_token = oauth2_manager.ensure_access_token()
            request.headers["Authorization"] = f"Bearer {access_token}"
            return

        if auth_mode == "bearer":
            bearer_token = os.getenv("X_BEARER_TOKEN", "").strip()
            if not bearer_token:
                raise RuntimeError("X_BEARER_TOKEN is required for bearer-only X endpoints.")
            request.headers["Authorization"] = f"Bearer {bearer_token}"
            return

        headers = dict(request.headers)
        content_type = headers.get("Content-Type", "")
        body: str | None = None
        if content_type.startswith("application/x-www-form-urlencoded"):
            body_bytes = request.content or b""
            body = body_bytes.decode("utf-8")
        signed_url, signed_headers, _ = oauth1_client.sign(
            str(request.url),
            http_method=request.method,
            body=body,
            headers=headers,
        )
        request.url = httpx.URL(signed_url)
        request.headers.update(signed_headers)
        if print_oauth_header:
            auth_header = signed_headers.get("Authorization")
            if auth_header:
                print("OAuth1 Authorization header:", auth_header)
            else:
                print("OAuth1 Authorization header missing from signed request.")

    async def log_request(request: httpx.Request) -> None:
        if not debug_enabled:
            return
        auth_mode = request.extensions.get("xmcp_auth_mode", "unknown")
        op_name = request.extensions.get("xmcp_operation_name", "unknown")
        LOGGER.info("X API request %s %s [%s:%s]", request.method, request.url, auth_mode, op_name)

    async def log_response(response: httpx.Response) -> None:
        if not debug_enabled:
            return
        LOGGER.info(
            "X API response %s %s -> %s",
            response.request.method,
            response.request.url,
            response.status_code,
        )
        if response.status_code >= 400:
            transaction_id = response.headers.get("x-transaction-id")
            if transaction_id:
                LOGGER.warning("X API x-transaction-id: %s", transaction_id)
            body = await response.aread()
            text = body.decode("utf-8", errors="replace")
            if len(text) > 1000:
                text = text[:1000] + "...<truncated>"
            LOGGER.warning("X API error body: %s", text)

    client = httpx.AsyncClient(
        base_url=base_url,
        headers={},
        timeout=timeout,
        event_hooks={
            "request": [normalize_query_params, apply_request_auth, log_request],
            "response": [log_response],
        },
    )
    return FastMCP.from_openapi(
        openapi_spec=filtered_spec,
        client=client,
        name="X API MCP",
    )


def main() -> None:
    load_env()
    host = os.getenv("MCP_HOST", "127.0.0.1")
    port = int(os.getenv("MCP_PORT", "8000"))
    mcp = create_mcp()
    mcp.run(transport="http", host=host, port=port)

if __name__ == "__main__":
    main()
