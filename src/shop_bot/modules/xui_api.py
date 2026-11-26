import uuid
import time
import json
import asyncio
import hashlib
import hmac
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from shop_bot.utils import time_utils
import logging
import threading
from functools import wraps
from urllib.parse import parse_qsl, quote, urlparse, urlsplit, urlunsplit
from typing import List, Dict

import requests
from py3xui import Api, Client, Inbound

from shop_bot.data_manager.database import (
    get_host,
    get_key_by_email,
    get_keys_for_host,
    update_key_by_email,
)
from shop_bot.modules.host_selector import panel_group_key
from shop_bot.modules import subscription_operations

logger = logging.getLogger(__name__)

# A panel can replace an entire inbound from a stale snapshot. Keep every
# read-modify-write on that physical panel in one worker thread at a time.
# The lock belongs to the worker, so cancelling an awaiting coroutine cannot
# release it while the HTTP request is still running.
_panel_write_locks: dict[str, threading.Lock] = {}
_panel_write_locks_guard = threading.Lock()


def _get_panel_write_lock(host_url: str) -> threading.Lock:
    panel_key = panel_group_key(host_url)
    with _panel_write_locks_guard:
        return _panel_write_locks.setdefault(panel_key, threading.Lock())


def _serialize_host_write(operation):
    @wraps(operation)
    def guarded(host_name: str, *args, **kwargs):
        host = get_host(host_name)
        if not host:
            return operation(host_name, *args, **kwargs)
        with _get_panel_write_lock(host["host_url"]):
            return operation(host_name, *args, **kwargs)

    return guarded


def _serialize_host_info_write(operation):
    @wraps(operation)
    def guarded(host_info: dict, *args, **kwargs):
        with _get_panel_write_lock(host_info["host_url"]):
            return operation(host_info, *args, **kwargs)

    return guarded


def _serialize_preflight_write(operation):
    @wraps(operation)
    def guarded(host_url: str, *args, **kwargs):
        with _get_panel_write_lock(host_url):
            return operation(host_url, *args, **kwargs)

    return guarded


# Error rate limiting: track last error per host to avoid log spam
_host_error_cache: dict[str, tuple[str, float]] = {}
_host_bearer_failure_cache: dict[str, float] = {}
_ERROR_LOG_INTERVAL = 300  # Log same error once per 5 minutes
_BEARER_FAILURE_CACHE_SECONDS = 300
_XUI_LOGIN_ATTEMPTS = 3
_XUI_LOGIN_RETRY_DELAYS_SECONDS = (1, 2)
_LINK_FETCH_MAX_WORKERS = 6
_SERVER_REMARK_MAX_LENGTH = 100
_IP_ACTIVITY_FINGERPRINT_KEY = secrets.token_bytes(32)
_TRANSIENT_NETWORK_ERROR_MARKERS = (
    "connection aborted",
    "connection reset",
    "connect timeout",
    "max retries exceeded",
    "name or service not known",
    "nameresolutionerror",
    "network is unreachable",
    "read timed out",
    "temporary failure in name resolution",
    "timed out",
)

COUNTRY_FLAGS = {
    "🇱🇻": ["latvia", "latvija", "riga", "рига", "latvian"],
    "🇺🇸": [
        "usa",
        "united states",
        "america",
        "сша",
        "kansas",
        "new york",
        "los angeles",
        "chicago",
        "miami",
        "dallas",
    ],
    "🇨🇦": ["canada", "канада", "toronto", "montreal", "vancouver"],
    "🇲🇽": ["mexico", "мексика", "mexico city"],
    "🇩🇪": ["germany", "deutschland", "германия", "berlin", "frankfurt"],
    "🇳🇱": [
        "netherlands",
        "nederland",
        "niderland",
        "niderlands",
        "holland",
        "нидерланды",
        "amsterdam",
    ],
    "🇫🇷": ["france", "french", "франция", "paris"],
    "🇬🇧": [
        "uk",
        "united kingdom",
        "great britain",
        "britain",
        "england",
        "англия",
        "великобритания",
        "london",
        "лондон",
    ],
    "🇮🇹": ["italy", "italia"],
    "🇪🇸": ["spain", "españa"],
    "🇸🇪": ["sweden", "sverige"],
    "🇳🇴": ["norway", "norge"],
    "🇩🇰": ["denmark", "danmark"],
    "🇫🇮": ["finland", "suomi"],
    "🇨🇭": ["switzerland", "schweiz"],
    "🇦🇹": ["austria", "österreich"],
    "🇵🇱": ["poland", "polska", "польша", "warszawa", "warsaw", "варшава"],
    "🇨🇿": ["czech", "česká"],
    "🇭🇺": ["hungary", "magyarország"],
    "🇷🇴": ["romania", "românia"],
    "🇧🇬": ["bulgaria", "българия"],
    "🇬🇷": ["greece", "ελλάδα"],
    "🇹🇷": ["turkey", "türkiye"],
    "🇵🇹": ["portugal"],
    "🇯🇵": ["japan", "nihon"],
    "🇸🇬": ["singapore"],
    "🇰🇷": ["south korea", "korea"],
    "🇹🇼": ["taiwan", "中華民國"],
    "🇭🇰": ["hong kong"],
    "🇮🇳": ["india", "भारत"],
    "🇦🇪": ["uae", "emirates"],
    "🇦🇺": ["australia"],
    "🇧🇷": ["brazil", "brasil"],
    "🇪🇪": ["estonia", "eesti", "tallinn"],
    "🇱🇹": ["lithuania", "lietuva", "vilnius"],
    "🇺🇦": ["ukraine", "україна", "kyiv", "kiev"],
    "🇰🇿": ["kazakhstan", "казахстан"],
    "🇲🇩": ["moldova", "молдова"],
    "🇧🇾": ["belarus", "беларусь"],
    "🇮🇱": ["israel", "израиль"],
}


def get_country_flag_by_host(host_name: str) -> str:
    """
    Determine country flag based on host name using a dictionary lookup.
    Checks if any alias in the dictionary is a substring of the host name.
    """
    host_lower = host_name.lower()
    logger.debug(f"Detecting flag for host: '{host_name}'")

    # Check for direct flag match in name first
    for flag in COUNTRY_FLAGS.keys():
        if flag in host_name:
            return flag

    # Check for aliases
    for flag, aliases in COUNTRY_FLAGS.items():
        for alias in aliases:
            if alias in host_lower:
                return flag

    logger.warning(
        "No country flag detected for host '%s'. Add a country, city, or flag to the host name.",
        host_name,
    )
    return "🌐"


def _build_server_remark(host_name: str) -> str:
    """Build a client-visible server name without discarding Unicode.

    An explicitly supplied country flag is part of the administrator's chosen
    name and must not be duplicated. Names without a known flag keep their
    original text and receive the country detected from their city/country
    alias. Only URI-breaking control characters are replaced.
    """
    country_flag = get_country_flag_by_host(host_name)
    display_name = "".join(
        " " if ord(character) < 32 or ord(character) == 127 else character
        for character in str(host_name or "")
    )
    display_name = display_name.strip()[:_SERVER_REMARK_MAX_LENGTH]

    if any(flag in display_name for flag in COUNTRY_FLAGS):
        return display_name
    if not display_name:
        return country_flag
    return f"{country_flag} {display_name}"[:_SERVER_REMARK_MAX_LENGTH]


def _replace_link_remark(connection_string: str, remark: str) -> str:
    if not connection_string or not remark:
        return connection_string

    parts = urlsplit(connection_string)
    if not parts.scheme:
        return connection_string

    return urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            parts.path,
            parts.query,
            quote(remark, safe=""),
        )
    )


def connection_strings_equivalent(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return left == right

    try:
        left_parts = urlsplit(left.strip())
        right_parts = urlsplit(right.strip())
    except Exception:
        return left == right

    if (
        left_parts.scheme,
        left_parts.netloc,
        left_parts.path,
    ) != (
        right_parts.scheme,
        right_parts.netloc,
        right_parts.path,
    ):
        return False

    volatile_params = {"sid", "spx"}

    def _stable_query(query: str) -> dict[str, str]:
        result = {}
        for key, value in parse_qsl(query, keep_blank_values=True):
            if key in volatile_params:
                continue
            if key == "encryption" and value == "none":
                continue
            result[key] = value
        return result

    if _stable_query(left_parts.query) != _stable_query(right_parts.query):
        return False

    if left_parts.fragment == right_parts.fragment:
        return True

    # 3x-ui may rotate sid/spx and return its own remark in the same refresh.
    # Treat that combined response as equivalent, but keep a remark-only change
    # significant so an intentional host rename is saved for clients.
    def _volatile_query(query: str) -> dict[str, str]:
        return {
            key: value
            for key, value in parse_qsl(query, keep_blank_values=True)
            if key in volatile_params
        }

    return _volatile_query(left_parts.query) != _volatile_query(right_parts.query)


def _log_host_error(host_url: str, error: Exception) -> None:
    """Log host connection errors with rate limiting to reduce log spam."""
    error_type = type(error).__name__
    error_key = f"{host_url}:{error_type}"
    error_msg = str(error)[:150]  # Truncate long messages
    now = time.time()

    # Check if we've logged this error recently
    last_error = _host_error_cache.get(error_key)
    if last_error:
        _, last_time = last_error
        if now - last_time < _ERROR_LOG_INTERVAL:
            return  # Skip duplicate error within interval

    _host_error_cache[error_key] = (error_msg, now)

    # Log concise message without full traceback for known error types
    if "SSL" in error_type or "SSL" in error_msg:
        logger.error(f"SSL error for '{host_url}': {error_msg}")
    elif "Connection" in error_type:
        logger.error(f"Connection failed to '{host_url}': {error_msg}")
    else:
        # Only log full traceback for unexpected errors
        logger.error(f"Error connecting to '{host_url}': {error_msg}", exc_info=True)


def _is_transient_network_error(error: Exception) -> bool:
    error_type = type(error).__name__.lower()
    error_msg = str(error).lower()

    if any(token in error_type for token in ("connection", "timeout")):
        return True

    return any(marker in error_msg for marker in _TRANSIENT_NETWORK_ERROR_MARKERS)


def _bearer_recently_failed(host_url: str) -> bool:
    failed_at = _host_bearer_failure_cache.get(host_url)
    return bool(failed_at and time.time() - failed_at < _BEARER_FAILURE_CACHE_SECONDS)


def _remember_bearer_failure(host_url: str) -> None:
    _host_bearer_failure_cache[host_url] = time.time()


def _set_api_request_timeouts(api: Api) -> None:
    """Bound py3xui HTTP calls so outer asyncio timeouts do not leak threads."""
    for api_part in (api.client, api.inbound, api.database, api.server):
        if getattr(api_part, "_shop_bot_timeout_wrapped", False):
            continue
        original_request = api_part._request_with_retry

        def _request_with_timeout(
            method, url, headers, _original=original_request, **kwargs
        ):
            kwargs.setdefault("timeout", (5, 15))
            return _original(method, url, headers, **kwargs)

        api_part._request_with_retry = _request_with_timeout
        api_part._shop_bot_timeout_wrapped = True


def _set_cookie_auth(
    api: Api, cookie_name: str, cookie_value: str, csrf_token: str | None = None
) -> None:
    for api_part in (api.client, api.inbound, api.database, api.server):
        api_part.session = cookie_value
        api_part.cookie_name = cookie_name
        if csrf_token:
            original_request = api_part._request_with_retry

            def _request_with_csrf(
                method, url, headers, _original=original_request, **kwargs
            ):
                auth_headers = dict(headers or {})
                auth_headers["X-CSRF-Token"] = csrf_token
                return _original(method, url, auth_headers, **kwargs)

            api_part._request_with_retry = _request_with_csrf

    api.session = cookie_value
    api.cookie_name = cookie_name


def _login_with_csrf(api: Api, host_url: str, username: str, password: str) -> bool:
    """
    Explicit compatibility login for 3x-ui builds that require a CSRF token.

    Keeping this small fallback independent from the SDK also covers panels
    with non-standard session-cookie behavior. The native SDK login remains
    the final fallback for older installations.
    """
    session = requests.Session()
    csrf_url = f"{host_url.rstrip('/')}/csrf-token"
    login_url = f"{host_url.rstrip('/')}/login"
    try:
        csrf_response = session.get(
            csrf_url, headers={"Accept": "application/json"}, timeout=10
        )
        csrf_response.raise_for_status()
        csrf_payload = csrf_response.json()
        csrf_token = str(csrf_payload.get("obj") or "").strip()
        if not csrf_token:
            return False

        login_response = session.post(
            login_url,
            headers={
                "Accept": "application/json",
                "X-CSRF-Token": csrf_token,
            },
            json={"username": username, "password": password},
            timeout=10,
        )
        login_response.raise_for_status()
        payload = login_response.json()
        if not payload.get("success"):
            logger.warning(
                "CSRF-aware XUI login failed for '%s': %s",
                host_url,
                payload.get("msg"),
            )
            return False

        for cookie in session.cookies:
            if cookie.value:
                _set_cookie_auth(api, cookie.name, cookie.value, csrf_token=csrf_token)
                return True
    except Exception as e:
        logger.debug("CSRF-aware XUI login failed for '%s': %s", host_url, e)

    return False


def _login_without_csrf(api: Api, host_url: str, username: str, password: str) -> bool:
    """Retain cookie login compatibility with pre-CSRF 3x-ui panels."""
    session = requests.Session()
    login_url = f"{host_url.rstrip('/')}/login"
    try:
        login_response = session.post(
            login_url,
            headers={"Accept": "application/json"},
            json={"username": username, "password": password},
            timeout=10,
        )
        login_response.raise_for_status()
        payload = login_response.json()
        if not payload.get("success"):
            return False

        for cookie in session.cookies:
            if cookie.value:
                _set_cookie_auth(api, cookie.name, cookie.value)
                return True
    except Exception as e:
        logger.debug("Legacy XUI login failed for '%s': %s", host_url, e)

    return False


def _json_string_to_dict(value):
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else value
        except json.JSONDecodeError:
            return value
    return value


def _normalize_inbound_payload(data: dict) -> dict:
    normalized = dict(data)
    for field_name in ("settings", "streamSettings", "sniffing"):
        if field_name in normalized:
            normalized[field_name] = _json_string_to_dict(normalized[field_name])

    # Current 3x-ui versions expose streamSettings as optional. They may
    # serialize an absent value as null (or an empty object), while py3xui
    # 0.7.0 only accepts a modeled object or an empty string.
    if normalized.get("streamSettings") in (None, {}):
        normalized["streamSettings"] = ""

    # 3x-ui also permits an empty/default sniffing object. py3xui 0.7.0
    # still requires the enabled field, so supply the panel's false default
    # without changing any other sniffing options returned by the panel.
    sniffing = normalized.get("sniffing")
    if sniffing in (None, ""):
        normalized["sniffing"] = {"enabled": False}
    elif isinstance(sniffing, dict) and "enabled" not in sniffing:
        normalized["sniffing"] = {**sniffing, "enabled": False}
    return normalized


def _validate_inbound_payload(data: dict) -> Inbound:
    """Validate an inbound while retaining transports unknown to py3xui.

    Keep the normalized raw stream payload on the model so future 3x-ui
    transport fields remain available to share-link generation even before
    the SDK models them explicitly.
    """
    normalized = _normalize_inbound_payload(data)
    inbound = Inbound.model_validate(normalized)
    raw_stream_settings = normalized.get("streamSettings")
    stream_settings = getattr(inbound, "stream_settings", None)
    if isinstance(raw_stream_settings, dict) and stream_settings is not None:
        object.__setattr__(
            stream_settings,
            "_shop_bot_raw_stream_settings",
            raw_stream_settings,
        )
    return inbound


def _get_inbound_list_compat(api: Api) -> list[Inbound]:
    endpoint = "panel/api/inbounds/list"
    url = api.inbound._url(endpoint)
    response = api.inbound._request_with_retry(
        requests.get,
        url,
        {"Accept": "application/json"},
    )
    inbounds_json = response.json().get("obj") or []
    return [_validate_inbound_payload(data) for data in inbounds_json]


def _get_inbound_by_id_compat(api: Api, inbound_id: int) -> Inbound | None:
    endpoint = f"panel/api/inbounds/get/{inbound_id}"
    url = api.inbound._url(endpoint)
    response = api.inbound._request_with_retry(
        requests.get,
        url,
        {"Accept": "application/json"},
    )
    inbound_json = response.json().get("obj")
    if not inbound_json:
        return None
    return _validate_inbound_payload(inbound_json)


def _update_inbound_compat(api: Api, inbound_id: int, inbound: Inbound) -> None:
    """Update an inbound without dropping stream fields unknown to py3xui."""
    raw_stream_settings = getattr(
        getattr(inbound, "stream_settings", None),
        "_shop_bot_raw_stream_settings",
        None,
    )
    if not isinstance(raw_stream_settings, dict):
        api.inbound.update(inbound_id, inbound)
        return

    payload = inbound.to_json()
    modeled_stream_settings = _json_string_to_dict(payload.get("streamSettings"))
    merged_stream_settings = dict(raw_stream_settings)
    if isinstance(modeled_stream_settings, dict):
        merged_stream_settings.update(modeled_stream_settings)
    payload["streamSettings"] = json.dumps(
        merged_stream_settings,
        separators=(",", ":"),
    )
    _raw_api_request(
        api,
        requests.post,
        f"panel/api/inbounds/update/{inbound_id}",
        payload,
    )


def login_to_host(
    host_url: str,
    username: str,
    password: str,
    inbound_id: int,
    api_token: str | None = None,
) -> tuple[Api | None, Inbound | None]:
    host_url = host_url.rstrip("/")
    token = (api_token or "").strip()

    def _load_target_inbound(api: Api) -> Inbound | None:
        inbounds: List[Inbound] = _get_inbound_list_compat(api)
        return next((inbound for inbound in inbounds if inbound.id == inbound_id), None)

    def _cookie_login_api() -> Api:
        api = Api(host=host_url, username=username, password=password)
        _set_api_request_timeouts(api)
        if _login_with_csrf(api, host_url, username, password):
            return api
        if _login_without_csrf(api, host_url, username, password):
            return api
        api.login()
        return api

    for attempt in range(1, _XUI_LOGIN_ATTEMPTS + 1):
        try:
            if token and not _bearer_recently_failed(host_url):
                api = Api(
                    host=host_url,
                    username=username,
                    password=password,
                    token=token,
                )
                _set_api_request_timeouts(api)
                try:
                    target_inbound = _load_target_inbound(api)
                except Exception as token_error:
                    _remember_bearer_failure(host_url)
                    logger.warning(
                        "XUI Bearer API auth failed for '%s': %s. Falling back to CSRF/cookie login.",
                        host_url,
                        str(token_error)[:150],
                    )
                    api = _cookie_login_api()
                    target_inbound = _load_target_inbound(api)
            else:
                api = _cookie_login_api()
                target_inbound = _load_target_inbound(api)

            if target_inbound is None:
                logger.error(
                    f"Inbound with ID '{inbound_id}' not found on host '{host_url}'"
                )
                return api, None
            return api, target_inbound
        except ValueError as ve:
            logger.error(f"Configuration error for host '{host_url}': {ve}")
            return None, None
        except Exception as e:
            is_retryable = _is_transient_network_error(e)
            if is_retryable and attempt < _XUI_LOGIN_ATTEMPTS:
                delay = _XUI_LOGIN_RETRY_DELAYS_SECONDS[attempt - 1]
                logger.warning(
                    "Transient XUI login error for '%s' on attempt %s/%s: %s. Retrying in %ss.",
                    host_url,
                    attempt,
                    _XUI_LOGIN_ATTEMPTS,
                    e,
                    delay,
                )
                time.sleep(delay)
                continue

            _log_host_error(host_url, e)
            return None, None

    return None, None


def _get_stream_network_security(inbound: Inbound) -> tuple[str, str]:
    network = "tcp"
    security = "none"
    ss = getattr(inbound, "stream_settings", None)
    if ss:
        network = getattr(ss, "network", "tcp") or "tcp"
        security = getattr(ss, "security", None) or "none"
        if getattr(ss, "reality_settings", None):
            security = "reality"
    return network, security


def _set_unlimited_traffic_fields(client: Client) -> bool:
    """
    Force client to unlimited traffic in all commonly used fields.
    Returns True if at least one field value changed.
    """
    changed = False

    for attr, value in (("total_gb", 0), ("reset", 0), ("total", 0)):
        try:
            current = getattr(client, attr, None)
            if current != value:
                setattr(client, attr, value)
                changed = True
        except Exception:
            # Some py3xui versions may not expose all fields.
            continue

    return changed


def _find_client_by_email(inbound: Inbound, email: str) -> Client | None:
    clients = getattr(getattr(inbound, "settings", None), "clients", None) or []
    for client in clients:
        if getattr(client, "email", None) == email:
            return client
    return None


def _get_client_identifier_for_protocol(protocol: str, client: Client) -> str | None:
    protocol = (protocol or "").lower()
    if protocol == "vless":
        return getattr(client, "password", None) or getattr(client, "id", None)
    if protocol == "trojan":
        return getattr(client, "password", None)
    if protocol == "shadowsocks":
        return getattr(client, "email", None)
    if protocol in {"hysteria", "hysteria2"}:
        return getattr(client, "auth", None) or getattr(client, "id", None)
    return getattr(client, "id", None)


def _raw_client_id_field_for_protocol(protocol: str) -> str:
    protocol = (protocol or "").lower()
    if protocol == "trojan":
        return "password"
    if protocol == "shadowsocks":
        return "email"
    if protocol in {"hysteria", "hysteria2"}:
        return "auth"
    return "id"


def _protocol_uses_raw_client_api(protocol: str | None) -> bool:
    """
    Protocols whose client credential fields are not represented by py3xui's
    Client model. Use 3x-ui's JSON API directly so auth/password fields match
    the panel's own schema.
    """
    return (protocol or "").lower() in {"hysteria", "hysteria2"}


def _build_client_for_inbound(
    inbound: Inbound,
    email: str,
    enable: bool,
    expiry_time: int,
    flow: str = "",
    telegram_id: str | None = None,
    client_identifier: str | None = None,
) -> tuple[Client, str]:
    """
    Build a 3x-ui client using the credential field required by the inbound protocol.

    3x-ui validates VLESS/VMess by id, Trojan by password, and Shadowsocks by
    email. Sending only id to a Trojan inbound makes the panel reject addClient
    with "empty client ID" even though the UUID is present in JSON.
    """
    protocol = (getattr(inbound, "protocol", "") or "").lower()
    identifier = client_identifier or str(uuid.uuid4())

    client_kwargs = {
        "email": email,
        "enable": enable,
        "flow": flow,
        "expiry_time": expiry_time,
        "sub_id": uuid.uuid4().hex[:16],
        "total_gb": 0,
        "reset": 0,
        "tg_id": telegram_id,
    }

    if protocol == "trojan":
        client_kwargs["password"] = identifier
    elif protocol == "shadowsocks":
        # Shadowsocks uses email as the panel-side client key. Keep a generated
        # password for panels/configs that require a non-empty credential.
        identifier = email
        client_kwargs["password"] = client_identifier or str(uuid.uuid4())
    elif protocol in {"hysteria", "hysteria2"}:
        # py3xui 0.7.0 does not model Hysteria's auth field, so Hysteria clients
        # are created via raw API helpers instead of this Pydantic model.
        client_kwargs["id"] = identifier
    else:
        client_kwargs["id"] = identifier

    client = Client(**client_kwargs)
    _set_unlimited_traffic_fields(client)
    return client, identifier


def _ensure_client_identifier_for_protocol(
    protocol: str, client: Client, fallback_email: str
) -> str:
    protocol = (protocol or "").lower()

    if protocol == "trojan":
        identifier = getattr(client, "password", None)
        if not identifier:
            identifier = str(uuid.uuid4())
            client.password = identifier
        return str(identifier)

    if protocol == "shadowsocks":
        identifier = getattr(client, "email", None) or fallback_email
        client.email = identifier
        if not getattr(client, "password", None):
            client.password = str(uuid.uuid4())
        return str(identifier)

    identifier = getattr(client, "id", None)
    if not identifier:
        identifier = str(uuid.uuid4())
        client.id = identifier
    return str(identifier)


def _link_matches_inbound(link: str, inbound: Inbound) -> bool:
    try:
        parsed = urlsplit(link)
    except Exception:
        return False

    expected_scheme = (getattr(inbound, "protocol", "") or "").lower()
    if expected_scheme == "hysteria":
        expected_schemes = {"hysteria", "hysteria2"}
    else:
        expected_schemes = {expected_scheme}

    if expected_scheme and parsed.scheme.lower() not in expected_schemes:
        return False

    try:
        link_port = parsed.port
    except ValueError:
        link_port = None

    return link_port == getattr(inbound, "port", None)


def _filter_links_for_inbound(links: list[str], inbound: Inbound) -> list[str]:
    matched = [link for link in links if _link_matches_inbound(link, inbound)]
    if matched or len(links) <= 1:
        return matched or links
    logger.debug(
        "Panel returned %s links for inbound %s but none matched port/protocol.",
        len(links),
        getattr(inbound, "id", ""),
    )
    return []


def _get_client_links_from_panel(api: Api, inbound: Inbound, email: str) -> list[str]:
    """Ask 3x-ui to build protocol URLs using its official clients API."""
    try:
        endpoint = f"panel/api/clients/links/{quote(email, safe='')}"
        url = api.inbound._url(endpoint)
        response = api.inbound._request_with_retry(
            requests.get,
            url,
            {"Accept": "application/json"},
        )
        payload = response.json()
        links = [str(link) for link in (payload.get("obj") or []) if link]
        if links:
            return _filter_links_for_inbound(links, inbound)
    except Exception as e:
        logger.debug(
            "Could not get v3 panel-generated client links for '%s' on inbound %s: %s",
            email,
            getattr(inbound, "id", ""),
            e,
        )

    try:
        endpoint = (
            f"panel/api/inbounds/getClientLinks/{inbound.id}/"
            f"{quote(email, safe='')}"
        )
        url = api.inbound._url(endpoint)
        response = api.inbound._request_with_retry(
            requests.get,
            url,
            {"Accept": "application/json"},
        )
        payload = response.json()
        links = [str(link) for link in (payload.get("obj") or []) if link]
        return _filter_links_for_inbound(links, inbound)
    except Exception as e:
        logger.debug(
            "Could not get legacy panel-generated client links for '%s' on inbound %s: %s",
            email,
            getattr(inbound, "id", ""),
            e,
        )
        return []


def _protocol_prefers_panel_links(protocol: str | None) -> bool:
    """
    Protocols whose share-link format is panel-specific or not implemented
    locally. Ask 3x-ui's own link provider first for these protocols.
    """
    return (protocol or "").lower() in {
        "http",
        "mixed",
        "shadowsocks",
        "tunnel",
        "wireguard",
    }


def _inbound_prefers_panel_links(inbound: Inbound) -> bool:
    protocol = (getattr(inbound, "protocol", "") or "").lower()
    if _protocol_prefers_panel_links(protocol):
        return True

    network, _ = _get_stream_network_security(inbound)
    return protocol == "vless" and network in {"xhttp", "splithttp", "httpupgrade"}


def _connection_string_for_client(
    api: Api,
    inbound: Inbound,
    host_url: str,
    email: str,
    client_identifier: str | None,
    remark: str,
) -> str | None:
    protocol = getattr(inbound, "protocol", "") or ""
    protocol_lower = protocol.lower()
    connection_string = None

    panel_links = _get_client_links_from_panel(api, inbound, email)
    if panel_links:
        candidate = panel_links[0]
        if protocol_lower in {"vless", "trojan"} and client_identifier:
            try:
                candidate_identifier = urlsplit(candidate).username
            except Exception:
                candidate_identifier = None
            if candidate_identifier and candidate_identifier != client_identifier:
                logger.warning(
                    "Panel-generated link for '%s' on inbound %s has identifier '%s', "
                    "expected '%s'; using panel link because it matches the panel-side email.",
                    email,
                    getattr(inbound, "id", ""),
                    candidate_identifier,
                    client_identifier,
                )
                connection_string = candidate
            else:
                connection_string = candidate
        else:
            connection_string = candidate
    if (
        connection_string is None
        and protocol_lower in {"hysteria", "hysteria2"}
        and client_identifier
    ):
        connection_string = get_connection_string(
            inbound, client_identifier, host_url, remark=remark
        )
    elif connection_string is None and client_identifier:
        connection_string = get_connection_string(
            inbound, client_identifier, host_url, remark=remark
        )

    return _replace_link_remark(connection_string, remark)


def _connection_strings_for_client_rows(
    api: Api,
    inbound: Inbound,
    host_url: str,
    host_name: str,
    client_rows,
) -> dict[str, str]:
    """Build panel-accurate links concurrently with bounded request pressure."""
    rows = [
        (str(email), str(client_identifier))
        for email, client_identifier in client_rows
        if email and client_identifier
    ]
    if not rows:
        return {}

    server_remark = _build_server_remark(host_name)

    # VLESS URLs share inbound transport/TLS parameters; only the UUID and
    # client flow differ. Fetch one panel-generated URL per flow instead of
    # making hundreds of HTTP requests (and exceeding the admin job timeout).
    # Keep other protocols on the per-client path: their credentials and URL
    # formats need not follow the VLESS authority layout.
    templates = {}
    client_flows = {}
    if (getattr(inbound, "protocol", "") or "").lower() == "vless":
        client_flows = {
            (str(client.email), str(client.id)): getattr(client, "flow", "") or ""
            for client in getattr(getattr(inbound, "settings", None), "clients", [])
        }
        for email, client_identifier in rows:
            profile = client_flows.get((email, client_identifier))
            if profile is None or profile in templates:
                continue
            link = _connection_string_for_client(
                api, inbound, host_url, email, client_identifier, server_remark
            )
            try:
                parsed = urlsplit(link or "")
                valid = (
                    parsed.scheme == "vless"
                    and parsed.username == client_identifier
                    and parsed.password is None
                    and parsed.hostname
                    and parsed.port
                )
            except ValueError:
                valid = False
            templates[profile] = parsed if valid else None

    def _build(row: tuple[str, str]) -> tuple[str, str | None]:
        email, client_identifier = row
        template = templates.get(client_flows.get((email, client_identifier)))
        if template is not None:
            authority = template.netloc.rsplit("@", 1)[1]
            return email, urlunsplit(
                template._replace(
                    netloc=f"{quote(client_identifier, safe='')}@{authority}"
                )
            )
        connection_string = _connection_string_for_client(
            api=api,
            inbound=inbound,
            host_url=host_url,
            email=email,
            client_identifier=client_identifier,
            remark=server_remark,
        )
        return email, connection_string

    worker_count = min(_LINK_FETCH_MAX_WORKERS, len(rows))
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        generated = executor.map(_build, rows)

    return {email: conn for email, conn in generated if conn}


def _raw_api_request(
    api: Api, method, endpoint: str, payload: dict | None = None
) -> dict:
    url = api.inbound._url(endpoint)
    kwargs = {}
    if payload is not None:
        kwargs["json"] = payload
    response = api.inbound._request_with_retry(
        method,
        url,
        {"Accept": "application/json"},
        **kwargs,
    )
    try:
        result = response.json()
    except ValueError as e:
        body_preview = (getattr(response, "text", "") or "").strip()[:200]
        raise RuntimeError(
            f"3x-ui returned non-JSON response from {endpoint}: {body_preview or 'empty response'}"
        ) from e
    if isinstance(result, dict) and result.get("success") is False:
        raise RuntimeError(result.get("msg") or f"3x-ui API request failed: {endpoint}")
    return result


def _ip_value_from_panel_record(value) -> str | None:
    if isinstance(value, dict):
        raw = value.get("ip") or value.get("address")
    else:
        raw = value
    text = str(raw or "").strip()
    if not text:
        return None
    # Current 3x-ui returns values such as "203.0.113.10 (24.07.2026 12:00)".
    return text.split(" (", 1)[0].strip() or None


def _ip_timestamp_from_panel_record(value) -> int | None:
    if not isinstance(value, dict):
        return None
    try:
        timestamp = float(value.get("timestamp"))
    except (TypeError, ValueError):
        return None
    if timestamp > 10_000_000_000:
        timestamp /= 1000
    if timestamp <= 0:
        return None
    return int(timestamp)


def _fingerprint_ip(ip: str) -> str:
    """Return a process-local fingerprint so callers never receive raw IPs."""
    return hmac.new(
        _IP_ACTIVITY_FINGERPRINT_KEY,
        ip.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _activity_from_panel_values(values) -> list[dict]:
    latest_by_fingerprint: dict[str, int] = {}
    for value in values or []:
        ip = _ip_value_from_panel_record(value)
        timestamp = _ip_timestamp_from_panel_record(value)
        if not ip or timestamp is None:
            continue
        fingerprint = _fingerprint_ip(ip)
        previous = latest_by_fingerprint.get(fingerprint)
        if previous is None or timestamp > previous:
            latest_by_fingerprint[fingerprint] = timestamp
    return [
        {"fingerprint": fingerprint, "timestamp": timestamp}
        for fingerprint, timestamp in latest_by_fingerprint.items()
    ]


def get_client_ip_counts_for_host(
    host_name: str, expected_emails: set[str] | None = None
) -> dict:
    """Return per-client unique IP counts without returning or logging IP values."""
    host_data = get_host(host_name)
    if not host_data:
        raise ValueError(f"Host '{host_name}' not found")

    api, inbound = login_to_host(
        host_url=host_data["host_url"],
        username=host_data["host_username"],
        password=host_data["host_pass"],
        inbound_id=host_data["host_inbound_id"],
        api_token=host_data.get("api_token"),
    )
    if not api or not inbound:
        raise ConnectionError(f"Could not connect to host '{host_name}'")

    wanted = set(expected_emails or ())
    try:
        payload = _raw_api_request(api, requests.get, "panel/api/server/clientIps")
        rows = payload.get("obj") or []
        counts: dict[str, int] = {}
        activity: dict[str, list[dict]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            email = str(row.get("clientEmail") or row.get("email") or "").strip()
            if not email or (wanted and email not in wanted):
                continue
            unique_ips = {
                ip
                for ip in (
                    _ip_value_from_panel_record(value)
                    for value in (row.get("ips") or [])
                )
                if ip
            }
            counts[email] = len(unique_ips)
            activity[email] = _activity_from_panel_values(row.get("ips") or [])
        if wanted:
            for email in wanted:
                counts.setdefault(email, 0)
                activity.setdefault(email, [])
        return {
            "host": host_name,
            "counts": counts,
            "activity": activity,
            "fail2ban": get_host_fail2ban_status_from_api(api),
        }
    except Exception as bulk_error:
        if not _is_endpoint_not_found_error(bulk_error):
            raise

    # Compatibility path for older panels. It is intentionally bounded to the
    # keys expected on this physical panel.
    counts = {}
    activity = {}
    for email in sorted(wanted):
        values = api.client.get_ips(email) or []
        unique_ips = {
            ip for ip in (_ip_value_from_panel_record(value) for value in values) if ip
        }
        counts[email] = len(unique_ips)
        activity[email] = _activity_from_panel_values(values)
    return {
        "host": host_name,
        "counts": counts,
        "activity": activity,
        "fail2ban": get_host_fail2ban_status_from_api(api),
    }


def get_host_fail2ban_status_from_api(api: Api) -> dict:
    try:
        payload = _raw_api_request(api, requests.get, "panel/api/server/fail2banStatus")
        status = payload.get("obj") or {}
        return {
            "enabled": bool(status.get("enabled")),
            "installed": bool(status.get("installed")),
            "usable": bool(status.get("usable")),
        }
    except Exception as e:
        logger.warning("Could not read 3x-ui Fail2ban status: %s", e)
        return {"enabled": False, "installed": False, "usable": False}


async def get_client_ip_counts(
    host_name: str, expected_emails: set[str] | None = None
) -> dict:
    return await asyncio.to_thread(
        get_client_ip_counts_for_host, host_name, expected_emails
    )


def _is_endpoint_not_found_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return "404" in message and "not found" in message


def _is_legacy_client_write_fallback_error(exc: Exception) -> bool:
    """Legacy 3x-ui client writes can fail with 404 or empty/non-JSON bodies."""
    if _is_endpoint_not_found_error(exc):
        return True
    message = str(exc).lower()
    return any(
        marker in message
        for marker in (
            "empty response",
            "non-json response",
            "expecting value",
            "http/0.9",
            "invalid json",
        )
    )


def _is_duplicate_client_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(marker in message for marker in ("already", "exist", "duplicate"))


def _safe_int(value, default: int = 0) -> int:
    try:
        if value in (None, ""):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _client_payload_for_clients_api(client: Client, client_identifier: str) -> dict:
    return {
        "email": getattr(client, "email", "") or "",
        "subId": getattr(client, "sub_id", None) or uuid.uuid4().hex[:16],
        "id": client_identifier,
        "password": getattr(client, "password", None) or client_identifier,
        "auth": getattr(client, "auth", None) or client_identifier,
        "flow": getattr(client, "flow", None) or "",
        "totalGB": _safe_int(getattr(client, "total_gb", 0)),
        "expiryTime": _safe_int(getattr(client, "expiry_time", 0)),
        "limitIp": _safe_int(getattr(client, "limit_ip", 0)),
        "tgId": _safe_int(getattr(client, "tg_id", 0)),
        "comment": getattr(client, "comment", None) or "",
        "enable": bool(getattr(client, "enable", True)),
    }


def _raw_client_payload_for_clients_api(client: dict) -> dict:
    identifier = (
        client.get("auth")
        or client.get("id")
        or client.get("password")
        or client.get("email")
        or str(uuid.uuid4())
    )
    return {
        "email": client.get("email") or "",
        "subId": client.get("subId") or uuid.uuid4().hex[:16],
        "id": client.get("id") or identifier,
        "password": client.get("password") or identifier,
        "auth": client.get("auth") or identifier,
        "flow": client.get("flow") or "",
        "security": client.get("security") or "",
        "totalGB": _safe_int(client.get("totalGB")),
        "expiryTime": _safe_int(client.get("expiryTime")),
        "limitIp": _safe_int(client.get("limitIp")),
        "tgId": _safe_int(client.get("tgId")),
        "comment": client.get("comment") or "",
        "enable": bool(client.get("enable", True)),
        "reset": _safe_int(client.get("reset")),
    }


def _canonical_client_update_payload(
    api: Api, email: str, changes: dict, current: dict | None = None
) -> dict:
    """Preserve the complete canonical client; overlay only bot-owned access state."""
    if current is None:
        current = _get_canonical_client(api, email)
    payload = dict(current)
    # The editor accepts model.Client, whereas GET returns ClientRecord.
    # Its numeric id is not the VPN credential, and allowedIPs is stored JSON.
    payload.pop("id", None)
    if current.get("uuid"):
        payload["id"] = current["uuid"]
    payload.pop("uuid", None)
    for field in ("allowedIPs", "reverse"):
        value = payload.get(field)
        if isinstance(value, str):
            payload[field] = json.loads(value) if value else None
    for source, target in (("createdAt", "created_at"), ("updatedAt", "updated_at")):
        if source in payload:
            payload[target] = payload.pop(source)
    for field in ("inboundIds", "traffic", "externalLinks", "usedTraffic", "tunnelAllowedIPs"):
        payload.pop(field, None)
    for field in ("expiryTime", "enable", "totalGB", "reset", "limitIp"):
        if field in changes:
            payload[field] = changes[field]
    if not current.get("tgId") and changes.get("tgId"):
        payload["tgId"] = changes["tgId"]
    return payload


def _add_client_v3(
    api: Api,
    inbound_id: int,
    client_payload: dict,
    update_payload: dict | None = None,
) -> None:
    email = client_payload.get("email") or client_payload.get("id") or ""
    try:
        _raw_api_request(
            api,
            requests.post,
            "panel/api/clients/add",
            {"client": client_payload, "inboundIds": [inbound_id]},
        )
    except Exception as e:
        if not _is_duplicate_client_error(e):
            raise
        if not email:
            raise
        _update_canonical_client(api, str(email), update_payload or client_payload)
        _raw_api_request(
            api,
            requests.post,
            f"panel/api/clients/{quote(str(email), safe='')}/attach",
            {"inboundIds": [inbound_id]},
        )


def _add_client_compat(
    api: Api, inbound_id: int, client: Client, client_identifier: str
) -> None:
    payload = _client_payload_for_clients_api(client, client_identifier)
    try:
        _add_client_v3(api, inbound_id, payload)
        return
    except Exception as e:
        if not _is_legacy_client_write_fallback_error(e):
            raise

    api.client.add(inbound_id, [client])


def _update_client_compat(api: Api, client_identifier: str, client: Client) -> None:
    email = getattr(client, "email", "") or client_identifier
    try:
        _update_canonical_client(
            api, email, _client_payload_for_clients_api(client, client_identifier),
            expected_identifier=client_identifier,
        )
        return
    except Exception as exc:
        if not _is_endpoint_not_found_error(exc):
            raise
    api.client.update(client_identifier, client)


def _delete_client_compat(
    api: Api, inbound_id: int, client_identifier: str, email: str
) -> None:
    try:
        _raw_api_request(
            api,
            requests.post,
            f"panel/api/clients/del/{quote(email or client_identifier, safe='')}",
        )
        return
    except Exception as e:
        if not _is_legacy_client_write_fallback_error(e):
            raise

    api.client.delete(inbound_id, client_identifier)


def _reset_client_traffic_compat(api: Api, inbound_id: int, email: str) -> None:
    try:
        _raw_api_request(
            api,
            requests.post,
            f"panel/api/clients/resetTraffic/{quote(email, safe='')}",
        )
        return
    except Exception as e:
        if not _is_legacy_client_write_fallback_error(e):
            raise

    api.client.reset_stats(inbound_id, email)


def _get_client_traffic_compat(api: Api, email: str):
    try:
        payload = _raw_api_request(
            api,
            requests.get,
            f"panel/api/clients/traffic/{quote(email, safe='')}",
        )
        return payload.get("obj")
    except Exception as e:
        if not _is_legacy_client_write_fallback_error(e):
            raise

    return api.client.get_by_email(email)


def _get_raw_inbound_obj(api: Api, inbound_id: int) -> dict:
    payload = _raw_api_request(
        api,
        requests.get,
        f"panel/api/inbounds/get/{inbound_id}",
    )
    return payload.get("obj") or {}


def _get_raw_clients(api: Api, inbound_id: int) -> list[dict]:
    inbound_obj = _get_raw_inbound_obj(api, inbound_id)
    settings_raw = inbound_obj.get("settings") or "{}"
    settings = (
        json.loads(settings_raw) if isinstance(settings_raw, str) else settings_raw
    )
    return settings.get("clients") or []


def _get_raw_client_identifier_by_email(
    api: Api, inbound_id: int, protocol: str, email: str
) -> str | None:
    id_field = _raw_client_id_field_for_protocol(protocol)
    for raw_client in _get_raw_clients(api, inbound_id):
        if raw_client.get("email") != email:
            continue
        if (protocol or "").lower() == "vless":
            identifier = raw_client.get("password") or raw_client.get("id")
        else:
            identifier = (
                raw_client.get(id_field)
                or raw_client.get("id")
                or raw_client.get("password")
                or raw_client.get("auth")
                or raw_client.get("email")
            )
        return str(identifier) if identifier else None
    return None


def _build_raw_client_for_protocol(
    protocol: str,
    email: str,
    enable: bool,
    expiry_time: int,
    flow: str = "",
    telegram_id: str | None = None,
    client_identifier: str | None = None,
) -> tuple[dict, str]:
    protocol = (protocol or "").lower()
    id_field = _raw_client_id_field_for_protocol(protocol)
    identifier = client_identifier or str(uuid.uuid4())

    client = {
        "email": email,
        "limitIp": 0,
        "totalGB": 0,
        "expiryTime": expiry_time,
        "enable": enable,
        "tgId": telegram_id or 0,
        "subId": uuid.uuid4().hex[:16],
        "comment": "",
        "reset": 0,
    }

    if id_field == "email":
        identifier = email
    elif id_field == "auth":
        client["security"] = ""
        client["auth"] = identifier
    elif id_field == "password":
        client["password"] = identifier
    else:
        client["id"] = identifier
        client["flow"] = flow

    return client, identifier


def _add_raw_client(api: Api, inbound_id: int, client: dict) -> None:
    client_payload = _raw_client_payload_for_clients_api(client)
    try:
        _add_client_v3(api, inbound_id, client_payload)
        return
    except Exception as e:
        if not _is_legacy_client_write_fallback_error(e):
            raise

    _raw_api_request(
        api,
        requests.post,
        "panel/api/inbounds/addClient",
        {"id": inbound_id, "settings": json.dumps({"clients": [client]})},
    )


def _update_raw_client(api: Api, inbound_id: int, client_identifier: str, client: dict) -> None:
    email = client.get("email") or client_identifier
    try:
        _update_canonical_client(
            api, email, _raw_client_payload_for_clients_api(client),
            expected_identifier=client_identifier,
        )
        return
    except Exception as exc:
        if not _is_endpoint_not_found_error(exc):
            raise
    _raw_api_request(api, requests.post,
        f"panel/api/inbounds/updateClient/{quote(client_identifier, safe='')}",
        {"id": inbound_id, "settings": json.dumps({"clients": [client]})})


def _delete_raw_client(
    api: Api,
    inbound_id: int,
    client_identifier: str,
    email: str | None = None,
) -> None:
    delete_key = email or client_identifier
    try:
        _raw_api_request(
            api,
            requests.post,
            f"panel/api/clients/del/{quote(delete_key, safe='')}",
        )
        return
    except Exception as e:
        if not _is_legacy_client_write_fallback_error(e):
            raise

    _raw_api_request(
        api,
        requests.post,
        (
            f"panel/api/inbounds/{inbound_id}/delClient/"
            f"{quote(client_identifier, safe='')}"
        ),
    )


def _update_client_direct(api: Api, inbound_id: int, client: Client) -> bool:
    """Update one client through the same API path the 3x-ui UI uses."""
    client_uuid = getattr(client, "id", None)
    if not client_uuid:
        return False

    try:
        client.inbound_id = inbound_id
        _update_client_compat(api, str(client_uuid), client)
        return True
    except Exception as e:
        logger.warning(
            "Could not update client '%s' via client.update on inbound %s: %s",
            getattr(client, "email", ""),
            inbound_id,
            e,
        )
        return False


def _set_client_enabled_state(
    api: Api, inbound_id: int, email: str, enabled: bool
) -> bool:
    """Best-effort single-client enable toggle, preferring client.update."""
    try:
        inbound_fresh = _get_inbound_by_id_compat(api, inbound_id)
        if not inbound_fresh:
            return False
        if inbound_fresh.settings.clients is None:
            inbound_fresh.settings.clients = []

        client = _find_client_by_email(inbound_fresh, email)
        if not client:
            return False

        if bool(getattr(client, "enable", True)) == enabled:
            return True

        client.enable = enabled
        if _update_client_direct(api, inbound_id, client):
            return True

        _update_inbound_compat(api, inbound_id, inbound_fresh)
        return True
    except Exception as e:
        logger.warning(
            "Could not set enable=%s for client '%s' on inbound %s: %s",
            enabled,
            email,
            inbound_id,
            e,
        )
    return False


def _refresh_reactivated_client_visual_state(
    api: Api, inbound_id: int, email: str
) -> None:
    """
    Clear stale traffic state without toggling real access off and on.

    Expiry and enable are applied by the caller's client update. A visual badge
    must not introduce a second disable operation or leave a renewed client
    disabled when a best-effort re-enable request fails.
    """
    try:
        _normalize_client_traffic_state(api, inbound_id, email)
        logger.debug(
            "Refreshed visual exhausted-state for reactivated client '%s' on inbound %s",
            email,
            inbound_id,
        )
    except Exception as e:
        logger.warning(
            "Could not refresh visual exhausted-state for '%s' on inbound %s: %s",
            email,
            inbound_id,
            e,
        )


def _normalize_client_traffic_state(api: Api, inbound_id: int, email: str) -> bool:
    """Repair depleted active access only; a reset must never revive expired access."""
    try:
        try:
            current = _get_canonical_client(api, email)
        except Exception as exc:
            if not _is_endpoint_not_found_error(exc):
                raise
            inbound = _get_inbound_by_id_compat(api, inbound_id)
            client = _find_client_by_email(inbound, email) if inbound else None
            if not client:
                return False
            current = {"enable": bool(client.enable), "expiryTime": client.expiry_time}
        expiry = int(current.get("expiryTime") or 0)
        now = time_utils.get_timestamp_ms(time_utils.get_msk_now())
        if not current.get("enable") or (expiry != 0 and expiry <= now):
            return False
        if not _client_traffic_is_disabled(api, email):
            return True
        _reset_client_traffic_compat(api, inbound_id, email)
        return True
    except Exception:
        logger.warning("Active client traffic recovery could not be verified")
        return False


def _client_traffic_is_disabled(api: Api, email: str) -> bool:
    """Return True when clientTraffics says the client is disabled/exhausted."""
    try:
        traffic_client = _get_client_traffic_compat(api, email)
        if not traffic_client:
            return False
        if isinstance(traffic_client, dict):
            return not bool(traffic_client.get("enable", True))
        return not bool(getattr(traffic_client, "enable", True))
    except Exception as e:
        logger.debug("Could not inspect clientTraffics for '%s': %s", email, e)
        return False


@_serialize_preflight_write
def validate_host_write_access(
    host_url: str,
    username: str,
    password: str,
    inbound_id: int,
    api_token: str | None = None,
) -> tuple[bool, str]:
    """
    Verify that a 3x-ui host can both read the inbound and write clients.

    Login-only checks are not enough for recent 3x-ui builds: a panel can allow
    /inbounds/list but reject /addClient when CSRF/API permissions are wrong.
    """
    api, inbound = login_to_host(
        host_url=host_url,
        username=username,
        password=password,
        inbound_id=inbound_id,
        api_token=api_token,
    )
    if not api or not inbound:
        return False, "не удалось войти в 3x-ui или найти указанный inbound"

    probe_email = f"shopbot-preflight-{uuid.uuid4().hex[:12]}"
    protocol = (getattr(inbound, "protocol", "") or "").lower()
    probe_expiry = time_utils.get_timestamp_ms(time_utils.get_msk_now())
    if _protocol_uses_raw_client_api(protocol):
        probe_client, probe_identifier = _build_raw_client_for_protocol(
            protocol=protocol,
            email=probe_email,
            enable=False,
            expiry_time=probe_expiry,
        )
    else:
        probe_client, probe_identifier = _build_client_for_inbound(
            inbound=inbound,
            email=probe_email,
            enable=False,
            expiry_time=probe_expiry,
        )

    try:
        if _protocol_uses_raw_client_api(protocol):
            _add_raw_client(api, inbound.id, probe_client)
        else:
            _add_client_compat(api, inbound.id, probe_client, probe_identifier)
    except Exception as e:
        return False, f"панель не разрешила создать тестового клиента: {e}"

    try:
        if _protocol_uses_raw_client_api(protocol):
            _delete_raw_client(api, inbound.id, probe_identifier, probe_email)
        else:
            _delete_client_compat(api, inbound.id, probe_identifier, probe_email)
    except Exception as e:
        logger.warning(
            "Host write preflight created test client '%s' but could not delete it from inbound %s: %s",
            probe_email,
            inbound.id,
            e,
        )
        return (
            False,
            "тестовый клиент был создан, но не удалился; проверьте права API и удалите "
            f"'{probe_email}' вручную",
        )

    return True, "ok"


def get_connection_string(
    inbound: Inbound, user_uuid: str, host_url: str, remark: str
) -> str | None:
    if not inbound:
        logger.error("Inbound is None")
        return None

    parsed_url = urlparse(host_url)
    port = inbound.port
    protocol = getattr(inbound, "protocol", "unknown")

    # Determine network type (transport)
    network, _ = _get_stream_network_security(inbound)

    if not port:
        logger.error("Inbound port is missing")
        return None

    # Keep original remark (including Unicode flag)
    safe_remark = remark

    logger.debug(
        f"Generating connection string - protocol: {protocol}, network: {network}, port: {port}, hostname: {parsed_url.hostname}, remark: {safe_remark}"
    )

    # Определяем тип протокола
    protocol_lower = protocol.lower()

    if protocol_lower == "vless":
        return _get_vless_connection_string(
            inbound, user_uuid, parsed_url.hostname, port, safe_remark, network
        )
    elif protocol_lower == "vmess":
        return _get_vmess_connection_string(
            inbound, user_uuid, parsed_url.hostname, port, safe_remark
        )
    elif protocol_lower == "trojan":
        return _get_trojan_connection_string(
            inbound, user_uuid, parsed_url.hostname, port, safe_remark
        )
    elif protocol_lower in {"hysteria", "hysteria2"}:
        return _get_hysteria_connection_string(
            inbound, user_uuid, parsed_url.hostname, port, safe_remark
        )
    elif _protocol_prefers_panel_links(protocol_lower):
        logger.debug(
            "Protocol '%s' uses panel-generated links; manual link builder skipped.",
            protocol,
        )
        return None
    else:
        logger.error(f"Unsupported protocol: {protocol}")
        return None


def _get_hysteria_connection_string(
    inbound: Inbound, auth: str, hostname: str, port: int, remark: str
) -> str | None:
    stream_settings = getattr(inbound, "stream_settings", None)
    tls_settings = {}
    if stream_settings:
        tls_settings = getattr(stream_settings, "tls_settings", None) or {}

    sni = tls_settings.get("serverName") or hostname
    settings = tls_settings.get("settings") or {}
    fingerprint = settings.get("fingerprint") or "chrome"
    alpn_values = tls_settings.get("alpn") or ["h3"]
    alpn = alpn_values[0] if isinstance(alpn_values, list) and alpn_values else "h3"

    if not auth or not hostname or not port:
        logger.error("Cannot build Hysteria link: auth, hostname, or port is missing.")
        return None

    query = (
        f"alpn={quote(str(alpn), safe='')}"
        f"&fp={quote(str(fingerprint), safe='')}"
        "&security=tls"
        f"&sni={quote(str(sni), safe='')}"
    )
    return f"hysteria2://{auth}@{hostname}:{port}?{query}#{quote(remark, safe='')}"


def _get_vless_connection_string(
    inbound: Inbound,
    user_uuid: str,
    hostname: str,
    port: int,
    remark: str,
    network: str,
) -> str | None:
    """Generate VLESS connection string with automatic parameter detection"""

    stream_settings = inbound.stream_settings
    logger.debug(
        f"Generating VLESS connection string for inbound protocol: {getattr(inbound, 'protocol', 'unknown')}, network: {network}, port: {port}"
    )

    # Common parameters
    base_link = f"vless://{user_uuid}@{hostname}:{port}?type={network}&encryption=none"

    raw_stream_settings = getattr(stream_settings, "_shop_bot_raw_stream_settings", {})
    if not isinstance(raw_stream_settings, dict):
        raw_stream_settings = {}

    transport_settings = {}
    if network in {"xhttp", "splithttp"}:
        for field_name in ("xhttpSettings", "splithttpSettings"):
            candidate = raw_stream_settings.get(field_name)
            if isinstance(candidate, dict):
                transport_settings = candidate
                break

    def _append_xhttp_params(link: str, fallback_host: str) -> str:
        if network not in {"xhttp", "splithttp"}:
            return link

        path = str(transport_settings.get("path") or "/")
        mode = str(transport_settings.get("mode") or "auto")
        request_host = str(transport_settings.get("host") or fallback_host or hostname)
        link += (
            f"&path={quote(path, safe='')}"
            f"&mode={quote(mode, safe='')}"
            f"&host={quote(request_host, safe='')}"
        )
        extra = transport_settings.get("extra")
        if isinstance(extra, dict) and extra:
            link += f"&extra={quote(json.dumps(extra, separators=(',', ':')), safe='')}"
        return link

    # Проверяем Reality настройки (основной случай)
    if (
        hasattr(stream_settings, "reality_settings")
        and stream_settings.reality_settings
    ):
        settings = stream_settings.reality_settings.get("settings")
        if not settings:
            logger.warning("Reality settings not found in stream_settings")
            return None

        public_key = settings.get("publicKey")
        fp = settings.get("fingerprint")
        server_names = stream_settings.reality_settings.get("serverNames")
        short_ids = stream_settings.reality_settings.get("shortIds")

        logger.debug(
            f"Reality params - public_key: {bool(public_key)}, server_names: {bool(server_names)}, short_ids: {bool(short_ids)}"
        )

        if not all([public_key, server_names, short_ids]):
            logger.warning("Missing required Reality parameters")
            return None

        short_id = short_ids[0]
        server_name = server_names[0]
        pqv = settings.get("mldsa65Verify") or ""

        base_link = _append_xhttp_params(base_link, server_name)

        # Determine flow
        # XTLS-Vision flow is only valid for TCP + TLS/Reality
        flow_param = ""
        if network == "tcp":
            flow_param = "&flow=xtls-rprx-vision"

        if network == "grpc":
            # Extract grpc serviceName if available
            service_name = ""
            if hasattr(stream_settings, "grpc_settings"):
                grpc_settings = stream_settings.grpc_settings
                if isinstance(grpc_settings, dict):
                    service_name = grpc_settings.get("serviceName", "")
                elif hasattr(grpc_settings, "service_name"):  # Try object attribute
                    service_name = grpc_settings.service_name

            if service_name:
                base_link += f"&serviceName={service_name}"

            # gRPC usually works with mode=gun or multi
            base_link += "&mode=gun"

        connection_string = (
            f"{base_link}"
            f"&security=reality&pbk={public_key}&fp={fp}&sni={server_name}"
            f"&sid={short_id}&spx=%2F"
        )
        if pqv:
            connection_string += f"&pqv={quote(str(pqv), safe='')}"
        connection_string += f"{flow_param}#{remark}"
        logger.debug(
            "Generated Reality connection string for %s on %s", user_uuid, hostname
        )
        return connection_string

    # Проверяем TLS настройки
    elif hasattr(stream_settings, "tls_settings") and stream_settings.tls_settings:
        tls_settings = stream_settings.tls_settings.get("settings", {})
        server_name = tls_settings.get("serverName", hostname)
        fp = tls_settings.get("fingerprint", "chrome")

        base_link = _append_xhttp_params(base_link, server_name)

        if network == "grpc":
            # Extract grpc serviceName
            service_name = ""
            if hasattr(stream_settings, "grpc_settings"):
                grpc_settings = stream_settings.grpc_settings
                if isinstance(grpc_settings, dict):
                    service_name = grpc_settings.get("serviceName", "")
                elif hasattr(grpc_settings, "service_name"):
                    service_name = grpc_settings.service_name

            if service_name:
                base_link += f"&serviceName={service_name}"
            base_link += "&mode=gun"

        connection_string = (
            f"{base_link}" f"&security=tls&sni={server_name}&fp={fp}#{remark}"
        )
        logger.debug(
            "Generated TLS connection string for %s on %s", user_uuid, hostname
        )
        return connection_string

    # Без безопасности
    else:
        connection_string = f"{base_link}&security=none#{remark}"
        logger.debug(
            "Generated plain connection string for %s on %s", user_uuid, hostname
        )
        return connection_string


# ... (VMess and Trojan functions remain similar but skipped for brevity as VLESS is focus) ...


def _get_vmess_connection_string(
    inbound: Inbound, user_uuid: str, hostname: str, port: int, remark: str
) -> str | None:
    """Generate VMess connection string"""
    # Placeholder - VMess implementation isn't changing in this task
    logger.warning("VMess protocol not fully implemented yet")
    return None


def _get_trojan_connection_string(
    inbound: Inbound, user_uuid: str, hostname: str, port: int, remark: str
) -> str | None:
    """Generate Trojan connection string"""
    # Placeholder
    logger.warning("Trojan protocol not fully implemented yet")
    return None


def update_or_create_client_on_panel(
    api: Api,
    inbound_id: int,
    email: str,
    days_to_add: int = 0,
    seconds_to_add: int | None = None,
    telegram_id: str = None,
    absolute_expiry_ms: int | None = None,
    preserve_longer_expiry: bool = True,
    client_identifier: str | None = None,
    loaded_inbound: Inbound | None = None,
) -> tuple[str | None, int | None]:
    def _is_record_not_found_error(exc: Exception) -> bool:
        return "record not found" in str(exc).lower()

    try:
        # Issuance already loaded this inbound while holding the panel write
        # lock. Other callers retain the fresh-read behavior by default.
        inbound_to_modify = (
            loaded_inbound
            if loaded_inbound is not None
            else _get_inbound_by_id_compat(api, inbound_id)
        )
        if loaded_inbound is not None and loaded_inbound.id != inbound_id:
            raise ValueError("Loaded inbound does not match the requested inbound")
        if not inbound_to_modify:
            raise ValueError(f"Could not find inbound with ID {inbound_id}")

        if inbound_to_modify.settings.clients is None:
            inbound_to_modify.settings.clients = []

        # Determine appropriate flow settings based on inbound config
        target_flow = ""
        is_tcp_reality_vision = False

        network, security = _get_stream_network_security(inbound_to_modify)
        protocol = (getattr(inbound_to_modify, "protocol", "") or "").lower()
        if network == "tcp" and security == "reality":
            target_flow = "xtls-rprx-vision"
            is_tcp_reality_vision = True

        logger.debug(
            f"Determined target flow for client: '{target_flow}' (is_reality_vision={is_tcp_reality_vision})"
        )

        client_index = -1
        for i, client in enumerate(inbound_to_modify.settings.clients):
            if client.email == email:
                client_index = i
                break

        if absolute_expiry_ms is not None:
            try:
                target_expiry_ms = int(absolute_expiry_ms)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Invalid absolute_expiry_ms value: {absolute_expiry_ms}"
                ) from exc
            if target_expiry_ms <= 0:
                raise ValueError(
                    f"absolute_expiry_ms must be positive, got: {target_expiry_ms}"
                )

            # Idempotent path for auto-provision by default:
            # never decrease expiry for existing clients, only move forward.
            # Admin-issued replacements may opt out and set the exact target expiry.
            if client_index != -1:
                if preserve_longer_expiry:
                    existing_client = inbound_to_modify.settings.clients[client_index]
                    current_ms = int(getattr(existing_client, "expiry_time", 0) or 0)
                    new_expiry_ms = max(current_ms, target_expiry_ms)
                else:
                    new_expiry_ms = target_expiry_ms
            else:
                new_expiry_ms = target_expiry_ms
        else:
            if seconds_to_add is not None:
                delta = timedelta(seconds=int(seconds_to_add))
            else:
                delta = timedelta(days=int(days_to_add))

            # Calculate expiry time for additive updates.
            if client_index != -1:
                existing_client = inbound_to_modify.settings.clients[client_index]
                if existing_client.expiry_time > time_utils.get_timestamp_ms(
                    time_utils.get_msk_now()
                ):
                    current_expiry_dt = time_utils.from_timestamp_ms(
                        existing_client.expiry_time
                    )
                    new_expiry_dt = current_expiry_dt + delta
                else:
                    new_expiry_dt = time_utils.get_msk_now() + delta
            else:
                new_expiry_dt = time_utils.get_msk_now() + delta

            new_expiry_ms = time_utils.get_timestamp_ms(new_expiry_dt)

        current_ts_ms = time_utils.get_timestamp_ms(time_utils.get_msk_now())
        should_enable_client = new_expiry_ms > current_ts_ms

        if _protocol_uses_raw_client_api(protocol):
            raw_clients = _get_raw_clients(api, inbound_id)
            raw_client = next(
                (client for client in raw_clients if client.get("email") == email),
                None,
            )
            if raw_client:
                raw_client["expiryTime"] = new_expiry_ms
                raw_client["enable"] = should_enable_client
                raw_client["totalGB"] = 0
                raw_client["reset"] = 0
                if telegram_id and not raw_client.get("tgId"):
                    raw_client["tgId"] = telegram_id
                client_uuid = str(raw_client.get("auth") or uuid.uuid4())
                raw_client["auth"] = client_uuid
                _update_raw_client(api, inbound_id, client_uuid, raw_client)
                logger.info(
                    "Updated existing Hysteria client '%s' on inbound %s",
                    email,
                    inbound_id,
                )
            else:
                raw_client, client_uuid = _build_raw_client_for_protocol(
                    protocol=protocol,
                    email=email,
                    enable=should_enable_client,
                    expiry_time=new_expiry_ms,
                    telegram_id=telegram_id,
                    client_identifier=client_identifier,
                )
                _add_raw_client(api, inbound_id, raw_client)
                logger.info(
                    "Added new Hysteria client '%s' on inbound %s",
                    email,
                    inbound_id,
                )

            _normalize_client_traffic_state(api, inbound_id, email)
            return client_uuid, new_expiry_ms

        if client_index != -1:
            # Update existing client
            client_to_update = inbound_to_modify.settings.clients[client_index]
            client_to_update.expiry_time = new_expiry_ms
            client_to_update.enable = should_enable_client

            # Update flow ONLY if we determined a specific one is required (like Reality Vision)
            # Or if it's explicitly NOT vision anymore (e.g. switched to grpc) we might want to clear it?
            # Safer: explicitly set what we determined.
            client_to_update.flow = target_flow

            # Ensure all required parameters exist
            if not hasattr(client_to_update, "sub_id") or not client_to_update.sub_id:
                client_to_update.sub_id = uuid.uuid4().hex[:16]

            # Normalize to unlimited traffic for consistency across global hosts.
            # Otherwise legacy non-zero caps may cause "exhausted" on one host only.
            _set_unlimited_traffic_fields(client_to_update)

            if telegram_id and (
                not hasattr(client_to_update, "tg_id") or not client_to_update.tg_id
            ):
                client_to_update.tg_id = telegram_id

            client_uuid = _ensure_client_identifier_for_protocol(
                protocol, client_to_update, email
            )
            # Never recreate an existing account after a failed write.
            _update_client_compat(api, client_uuid, client_to_update)
            logger.info("Updated existing client access after canonical verification")

            # Recover stale traffic only after the canonical access write.
            _normalize_client_traffic_state(api, inbound_id, email)

        else:
            new_client, client_uuid = _build_client_for_inbound(
                inbound=inbound_to_modify,
                email=email,
                enable=should_enable_client,
                flow=target_flow,
                expiry_time=new_expiry_ms,
                telegram_id=telegram_id,
                client_identifier=client_identifier,
            )

            _add_client_compat(api, inbound_id, new_client, client_uuid)
            actual_uuid = _get_raw_client_identifier_by_email(
                api, inbound_id, protocol, email
            )
            if actual_uuid and actual_uuid != client_uuid:
                logger.warning(
                    "Added client '%s' returned identifier '%s', but panel stores '%s'. Using panel identifier.",
                    email,
                    client_uuid,
                    actual_uuid,
                )
                client_uuid = actual_uuid
            logger.info("Added new client '%s'", email)

        return client_uuid, new_expiry_ms

    except ValueError as ve:
        logger.error(f"Validation error in update_or_create_client_on_panel: {ve}")
        return None, None
    except ConnectionError as ce:
        logger.error(f"Network error in update_or_create_client_on_panel: {ce}")
        return None, None
    except Exception as e:
        logger.error(f"Error in update_or_create_client_on_panel: {e}", exc_info=True)
        return None, None


async def create_or_update_key_on_host(
    host_name: str, email: str, days_to_add: int, telegram_id: str = None
) -> Dict | None:
    return await asyncio.to_thread(
        _create_or_update_key_on_host_sync,
        host_name,
        email,
        days_to_add,
        None,
        telegram_id,
        None,
    )


async def create_or_update_key_on_host_seconds(
    host_name: str, email: str, seconds_to_add: int, telegram_id: str = None
) -> Dict | None:
    return await subscription_operations.run_worker(
        _create_or_update_key_on_host_sync,
        host_name,
        email,
        0,
        int(seconds_to_add),
        telegram_id,
        None,
    )


async def create_or_update_key_on_host_absolute_expiry(
    host_name: str,
    email: str,
    target_expiry_ms: int,
    telegram_id: str = None,
    preserve_longer_expiry: bool = True,
) -> Dict | None:
    return await subscription_operations.run_worker(
        _create_or_update_key_on_host_sync,
        host_name,
        email,
        0,
        None,
        telegram_id,
        int(target_expiry_ms),
        preserve_longer_expiry,
    )


@_serialize_host_write
def _create_or_update_key_on_host_sync(
    host_name: str,
    email: str,
    days_to_add: int,
    seconds_to_add: int | None,
    telegram_id: str = None,
    absolute_expiry_ms: int | None = None,
    preserve_longer_expiry: bool = True,
) -> Dict | None:
    host_data = get_host(host_name)
    if not host_data:
        logger.error(f"Workflow failed: Host '{host_name}' not found in the database.")
        return None

    api, inbound = login_to_host(
        host_url=host_data["host_url"],
        username=host_data["host_username"],
        password=host_data["host_pass"],
        inbound_id=host_data["host_inbound_id"],
        api_token=host_data.get("api_token"),
    )
    if not api or not inbound:
        logger.error(
            f"Workflow failed: Could not log in or find inbound on host '{host_name}'."
        )
        return None

    client_uuid, new_expiry_ms = update_or_create_client_on_panel(
        api,
        inbound.id,
        email,
        days_to_add=days_to_add,
        seconds_to_add=seconds_to_add,
        telegram_id=telegram_id,
        absolute_expiry_ms=absolute_expiry_ms,
        preserve_longer_expiry=preserve_longer_expiry,
        loaded_inbound=inbound,
    )
    if not client_uuid:
        logger.error(
            f"Workflow failed: Could not create/update client '{email}' on host '{host_name}'."
        )
        return None

    server_remark = _build_server_remark(host_name)
    connection_string = _connection_string_for_client(
        api=api,
        inbound=inbound,
        host_url=host_data["host_url"],
        email=email,
        client_identifier=client_uuid,
        remark=server_remark,
    )

    logger.info(f"Successfully processed key for '{email}' on host '{host_name}'.")

    return {
        "client_uuid": client_uuid,
        "email": email,
        "expiry_timestamp_ms": new_expiry_ms,
        "connection_string": connection_string,
        "host_name": host_name,
    }


async def get_key_details_from_host(key_data: dict) -> dict | None:
    return await asyncio.to_thread(_get_key_details_from_host_sync, key_data)


def _get_key_details_from_host_sync(key_data: dict) -> dict | None:
    host_name = key_data.get("host_name")
    if not host_name:
        logger.error(
            f"Could not get key details: host_name is missing for key_id {key_data.get('key_id')}"
        )
        return None

    host_db_data = get_host(host_name)
    if not host_db_data:
        logger.error(
            f"Could not get key details: Host '{host_name}' not found in the database."
        )
        return None

    api, inbound = login_to_host(
        host_url=host_db_data["host_url"],
        username=host_db_data["host_username"],
        password=host_db_data["host_pass"],
        inbound_id=host_db_data["host_inbound_id"],
        api_token=host_db_data.get("api_token"),
    )
    if not api or not inbound:
        return None

    server_remark = _build_server_remark(host_name)
    connection_string = _connection_string_for_client(
        api=api,
        inbound=inbound,
        host_url=host_db_data["host_url"],
        email=key_data["key_email"],
        client_identifier=key_data["xui_client_uuid"],
        remark=server_remark,
    )
    return {"connection_string": connection_string}


async def get_client_traffic(key_data: dict) -> dict | None:
    return await asyncio.to_thread(_get_client_traffic_sync, key_data)


def _get_client_traffic_sync(key_data: dict) -> dict | None:
    host_name = key_data.get("host_name")
    if not host_name:
        return None

    host_db_data = get_host(host_name)
    if not host_db_data:
        return None

    api, inbound = login_to_host(
        host_url=host_db_data["host_url"],
        username=host_db_data["host_username"],
        password=host_db_data["host_pass"],
        inbound_id=host_db_data["host_inbound_id"],
        api_token=host_db_data.get("api_token"),
    )
    if not api or not inbound or not inbound.settings.clients:
        return None

    target_uuid = key_data.get("xui_client_uuid")
    protocol = getattr(inbound, "protocol", "") or ""
    for client in inbound.settings.clients:
        if _get_client_identifier_for_protocol(protocol, client) == target_uuid:
            return {
                "up": client.up,
                "down": client.down,
                "total": client.total,
                "expiry_time": client.expiry_time,
            }
    return None


async def get_connection_strings_for_host(host_name: str) -> dict[str, str]:
    return await asyncio.to_thread(_get_connection_strings_for_host_sync, host_name)


def _get_connection_strings_for_host_sync(host_name: str) -> dict[str, str]:
    host_db_data = get_host(host_name)
    if not host_db_data:
        raise RuntimeError(
            f"Could not get connection strings: Host '{host_name}' not found in the database."
        )

    api, inbound = login_to_host(
        host_url=host_db_data["host_url"],
        username=host_db_data["host_username"],
        password=host_db_data["host_pass"],
        inbound_id=host_db_data["host_inbound_id"],
        api_token=host_db_data.get("api_token"),
    )
    if not api or not inbound:
        raise RuntimeError("Could not log in or find inbound during config sync")

    inbound_fresh = _get_inbound_by_id_compat(api, inbound.id)
    if not inbound_fresh:
        raise RuntimeError("Could not refresh inbound during config sync")
    if not inbound_fresh.settings.clients:
        return {}

    protocol = getattr(inbound_fresh, "protocol", "") or ""
    if _protocol_uses_raw_client_api(protocol):
        client_rows = (
            (raw_client.get("email"), raw_client.get("auth"))
            for raw_client in _get_raw_clients(api, inbound.id)
        )
    else:
        client_rows = (
            (
                getattr(client, "email", None),
                _get_client_identifier_for_protocol(protocol, client),
            )
            for client in inbound_fresh.settings.clients
        )

    return _connection_strings_for_client_rows(
        api=api,
        inbound=inbound_fresh,
        host_url=host_db_data["host_url"],
        host_name=host_name,
        client_rows=client_rows,
    )


async def fix_client_parameters_on_host(host_name: str, client_email: str) -> bool:
    """Fix flow and encryption parameters for existing client on host"""
    return await asyncio.to_thread(
        _fix_client_parameters_on_host_sync, host_name, client_email
    )


@_serialize_host_write
def _fix_client_parameters_on_host_sync(host_name: str, client_email: str) -> bool:
    """Sync version of fix_client_parameters_on_host"""
    host_data = get_host(host_name)
    if not host_data:
        logger.error(f"Cannot fix client: Host '{host_name}' not found.")
        return False

    api, inbound = login_to_host(
        host_url=host_data["host_url"],
        username=host_data["host_username"],
        password=host_data["host_pass"],
        inbound_id=host_data["host_inbound_id"],
        api_token=host_data.get("api_token"),
    )

    if not api or not inbound:
        logger.error(
            f"Cannot fix client: Login or inbound lookup failed for host '{host_name}'."
        )
        return False

    try:
        inbound_to_modify = _get_inbound_by_id_compat(api, inbound.id)
        if not inbound_to_modify:
            raise ValueError(f"Could not find inbound with ID {inbound.id}")

        if inbound_to_modify.settings.clients is None:
            inbound_to_modify.settings.clients = []

        client_index = -1
        for i, client in enumerate(inbound_to_modify.settings.clients):
            if client.email == client_email:
                client_index = i
                break

        if client_index == -1:
            logger.warning(f"Client '{client_email}' not found on host '{host_name}'.")
            return False

        protocol = (getattr(inbound_to_modify, "protocol", "") or "").lower()
        if protocol != "vless":
            logger.info(
                "Skipping parameter fix for client '%s' on host '%s': protocol '%s' does not use VLESS flow fields.",
                client_email,
                host_name,
                protocol,
            )
            return True

        # Determine correct flow
        target_flow = ""
        network, security = _get_stream_network_security(inbound_to_modify)
        if network == "tcp" and security == "reality":
            target_flow = "xtls-rprx-vision"

        # Fix client parameters
        inbound_to_modify.settings.clients[client_index].flow = target_flow
        _set_unlimited_traffic_fields(inbound_to_modify.settings.clients[client_index])
        try:
            inbound_to_modify.settings.clients[client_index].encryption = "none"
        except (ValueError, AttributeError):
            pass  # Field might not exist in some library versions, skip it

        _update_inbound_compat(api, inbound.id, inbound_to_modify)

        logger.info(
            f"Successfully fixed parameters for client '{client_email}' on host '{host_name}'."
        )
        return True

    except Exception as e:
        logger.error(
            f"Failed to fix client '{client_email}' on host '{host_name}': {e}",
            exc_info=True,
        )
        return False


async def fix_all_client_parameters_on_host(host_name: str) -> int:
    return await asyncio.to_thread(_fix_all_client_parameters_on_host_sync, host_name)


@_serialize_host_write
def _fix_all_client_parameters_on_host_sync(host_name: str) -> int:
    host_data = get_host(host_name)
    if not host_data:
        logger.error(f"Cannot fix clients: Host '{host_name}' not found.")
        return 0

    api, inbound = login_to_host(
        host_url=host_data["host_url"],
        username=host_data["host_username"],
        password=host_data["host_pass"],
        inbound_id=host_data["host_inbound_id"],
        api_token=host_data.get("api_token"),
    )

    if not api or not inbound:
        logger.error(
            f"Cannot fix clients: Login or inbound lookup failed for host '{host_name}'."
        )
        return 0

    try:
        keys_in_db = get_keys_for_host(host_name)
        now = time_utils.get_msk_now()

        # Fetch inbound once to detect missing clients
        inbound_to_modify = _get_inbound_by_id_compat(api, inbound.id)
        if not inbound_to_modify:
            raise ValueError(f"Could not find inbound with ID {inbound.id}")

        if inbound_to_modify.settings.clients is None:
            inbound_to_modify.settings.clients = []

        existing_emails = {
            c.email
            for c in inbound_to_modify.settings.clients
            if getattr(c, "email", None)
        }

        # Ensure all DB keys exist on panel (recreate if missing only)
        for key in keys_in_db:
            email = key.get("key_email")
            expiry_str = key.get("expiry_date")
            if not email or not expiry_str:
                continue

            if email in existing_emails:
                continue

            expiry_dt = time_utils.parse_iso_to_msk(expiry_str)
            if not expiry_dt or expiry_dt <= now:
                continue

            remaining_seconds = int((expiry_dt - now).total_seconds())
            if remaining_seconds <= 0:
                continue

            try:
                client_uuid, new_expiry_ms = update_or_create_client_on_panel(
                    api,
                    inbound.id,
                    email,
                    days_to_add=0,
                    seconds_to_add=remaining_seconds,
                    telegram_id=None,
                )
                if client_uuid and new_expiry_ms:
                    server_remark = _build_server_remark(host_name)
                    conn = _connection_string_for_client(
                        api=api,
                        inbound=inbound,
                        host_url=host_data["host_url"],
                        email=email,
                        client_identifier=client_uuid,
                        remark=server_remark,
                    )
                    update_key_by_email(
                        key_email=email,
                        host_name=host_name,
                        xui_client_uuid=client_uuid,
                        expiry_timestamp_ms=new_expiry_ms,
                        connection_string=conn,
                        plan_id=key.get("plan_id"),
                    )
                    existing_emails.add(email)
                time.sleep(0.2)
            except Exception as e:
                logger.error(
                    f"Failed to ensure client '{email}' on host '{host_name}': {e}",
                    exc_info=True,
                )

        # Refresh inbound after potential additions and fix parameters in bulk
        inbound_to_modify = _get_inbound_by_id_compat(api, inbound.id)
        if not inbound_to_modify:
            raise ValueError(f"Could not find inbound with ID {inbound.id}")

        if inbound_to_modify.settings.clients is None:
            inbound_to_modify.settings.clients = []

        protocol = (getattr(inbound_to_modify, "protocol", "") or "").lower()

        if protocol != "vless":
            logger.info(
                "No client parameter normalization is required for protocol '%s' on host '%s'.",
                protocol,
                host_name,
            )
            return 0

        network, security = _get_stream_network_security(inbound_to_modify)
        target_flow = ""
        if network == "tcp" and security == "reality":
            target_flow = "xtls-rprx-vision"

        updated = 0
        for client in inbound_to_modify.settings.clients:
            client.flow = target_flow
            _set_unlimited_traffic_fields(client)
            try:
                client.encryption = "none"
            except (ValueError, AttributeError):
                pass
            updated += 1

        _update_inbound_compat(api, inbound.id, inbound_to_modify)
        logger.info(f"Fixed parameters for {updated} clients on host '{host_name}'.")
        return updated

    except Exception as e:
        logger.error(f"Failed to fix clients on host '{host_name}': {e}", exc_info=True)
        return 0


async def sync_clients_state_on_host(
    host_name: str, desired_by_email: dict[str, dict]
) -> dict:
    return await asyncio.to_thread(
        _sync_clients_state_with_user_guards, host_name, desired_by_email
    )


def _sync_clients_state_with_user_guards(host_name, desired_by_email):
    """A delayed DB snapshot must not roll back a foreground grant.

    Reservations live in this worker until HTTP writes really finish, including
    when an asyncio caller times out. Unavailable users retry next cycle.
    """
    reserved = set()
    deferred_users = set()
    safe = {}
    try:
        for state in desired_by_email.values():
            if state.get("expiry_timestamp_ms") is None or not state.get("telegram_id"):
                continue  # Compatibility for IP-limit-only administrative calls.
            user_id = int(state["telegram_id"])
            if user_id not in reserved and user_id not in deferred_users:
                if subscription_operations.try_acquire(user_id):
                    reserved.add(user_id)
                else:
                    deferred_users.add(user_id)
        current = (
            {key["key_email"]: key for key in get_keys_for_host(host_name)}
            if reserved
            else {}
        )
        for email, state in desired_by_email.items():
            if state.get("expiry_timestamp_ms") is None or not state.get("telegram_id"):
                safe[email] = state
                continue
            if int(state["telegram_id"]) in deferred_users:
                continue
            key = current.get(email)
            expiry = (
                time_utils.parse_iso_to_msk(key.get("expiry_date")) if key else None
            )
            if (
                not expiry
                or abs(
                    time_utils.get_timestamp_ms(expiry)
                    - int(state["expiry_timestamp_ms"])
                )
                > 1000
            ):
                continue
            if str(key.get("xui_client_uuid")) != str(state.get("client_identifier")):
                continue
            safe[email] = state
        result = _sync_clients_state_on_host_sync(host_name, safe)
        result["deferred"] = len(desired_by_email) - len(safe)
        if result["deferred"]:
            logger.info(
                "Deferred %s subscription states on host %s during concurrent changes.",
                result["deferred"],
                host_name,
            )
        return result
    finally:
        for user_id in reserved:
            subscription_operations.release(user_id)


@_serialize_host_write
def _sync_clients_state_on_host_sync(
    host_name: str, desired_by_email: dict[str, dict]
) -> dict:
    """
    Synchronize clients on one host to the target state from DB:
    - enable/disable status
    - expiry timestamp
    - unlimited traffic fields
    """
    result = {
        "host": host_name,
        "checked": 0,
        "updated": 0,
        "recreated": 0,
        "already_ok": 0,
        "not_found": 0,
        "traffic_fixed": 0,
        "ip_limit_fixed": 0,
        "errors": 0,
    }

    if not desired_by_email:
        return result

    host_data = get_host(host_name)
    if not host_data:
        logger.error(f"Cannot sync clients state: Host '{host_name}' not found.")
        result["errors"] += 1
        return result

    api, inbound = login_to_host(
        host_url=host_data["host_url"],
        username=host_data["host_username"],
        password=host_data["host_pass"],
        inbound_id=host_data["host_inbound_id"],
        api_token=host_data.get("api_token"),
    )

    if not api or not inbound:
        logger.error(
            f"Cannot sync clients state: Login or inbound lookup failed for host '{host_name}'."
        )
        result["errors"] += 1
        return result

    try:
        inbound_to_modify = _get_inbound_by_id_compat(api, inbound.id)
        if not inbound_to_modify:
            raise ValueError(f"Could not find inbound with ID {inbound.id}")

        if inbound_to_modify.settings.clients is None:
            inbound_to_modify.settings.clients = []

        protocol = (getattr(inbound_to_modify, "protocol", "") or "").lower()
        if _protocol_uses_raw_client_api(protocol):
            raw_clients = _get_raw_clients(api, inbound.id)
            raw_clients_by_email = {
                str(client.get("email")): client
                for client in raw_clients
                if client.get("email")
            }

            for email, state in desired_by_email.items():
                result["checked"] += 1
                raw_client = raw_clients_by_email.get(email)
                if not raw_client:
                    if state.get("recreate_missing"):
                        recreated_identifier, _ = update_or_create_client_on_panel(
                            api=api,
                            inbound_id=inbound.id,
                            email=email,
                            absolute_expiry_ms=state.get("expiry_timestamp_ms"),
                            preserve_longer_expiry=False,
                            telegram_id=state.get("telegram_id"),
                            client_identifier=state.get("client_identifier"),
                        )
                        if recreated_identifier:
                            result["updated"] += 1
                            result["recreated"] += 1
                            continue
                        result["errors"] += 1
                    result["not_found"] += 1
                    continue

                changed = False
                needs_traffic_reset = False
                target_enabled = bool(state.get("enabled", True))
                if bool(raw_client.get("enable", True)) != target_enabled:
                    raw_client["enable"] = target_enabled
                    changed = True
                    needs_traffic_reset = True

                target_expiry_ms = state.get("expiry_timestamp_ms")
                if target_expiry_ms is not None:
                    try:
                        target_expiry_ms = int(target_expiry_ms)
                        current_expiry_ms = int(raw_client.get("expiryTime") or 0)
                        if abs(current_expiry_ms - target_expiry_ms) > 1000:
                            raw_client["expiryTime"] = target_expiry_ms
                            changed = True
                            needs_traffic_reset = True
                    except Exception:
                        result["errors"] += 1

                if state.get("force_unlimited", False):
                    if raw_client.get("totalGB", 0) != 0:
                        raw_client["totalGB"] = 0
                        changed = True
                        needs_traffic_reset = True
                    if raw_client.get("reset", 0) != 0:
                        raw_client["reset"] = 0
                        changed = True
                        needs_traffic_reset = True

                target_ip_limit = state.get("ip_limit")
                if target_ip_limit is not None:
                    try:
                        target_ip_limit = max(0, int(target_ip_limit))
                        if int(raw_client.get("limitIp") or 0) != target_ip_limit:
                            raw_client["limitIp"] = target_ip_limit
                            changed = True
                            result["ip_limit_fixed"] += 1
                    except (TypeError, ValueError):
                        result["errors"] += 1

                client_identifier = raw_client.get("auth")
                if not client_identifier:
                    client_identifier = str(uuid.uuid4())
                    raw_client["auth"] = client_identifier
                    changed = True

                if changed:
                    _update_raw_client(
                        api, inbound.id, str(client_identifier), raw_client
                    )
                    result["updated"] += 1
                    if needs_traffic_reset and target_enabled:
                        if not _normalize_client_traffic_state(api, inbound.id, email):
                            result["errors"] += 1
                else:
                    result["already_ok"] += 1

            return result

        clients_by_email = {
            c.email: c
            for c in inbound_to_modify.settings.clients
            if getattr(c, "email", None)
        }
        traffic_by_email = {
            getattr(client, "email", None): client
            for client in (getattr(inbound_to_modify, "client_stats", None) or [])
            if getattr(client, "email", None)
        }

        # Only active records may need stale traffic recovery. A reset can
        # re-enable a canonical client, so it must never follow a disable.
        emails_to_reset_stats: set[str] = set()
        client_updates: list[Client] = []

        for email, state in desired_by_email.items():
            result["checked"] += 1
            client = clients_by_email.get(email)
            if not client:
                if state.get("recreate_missing"):
                    recreated_identifier, _ = update_or_create_client_on_panel(
                        api=api,
                        inbound_id=inbound.id,
                        email=email,
                        absolute_expiry_ms=state.get("expiry_timestamp_ms"),
                        preserve_longer_expiry=False,
                        telegram_id=state.get("telegram_id"),
                        client_identifier=state.get("client_identifier"),
                    )
                    if recreated_identifier:
                        result["updated"] += 1
                        result["recreated"] += 1
                        continue
                    result["errors"] += 1
                result["not_found"] += 1
                continue

            changed = False
            needs_traffic_reset = False

            target_enabled = bool(state.get("enabled", True))
            was_enabled = bool(getattr(client, "enable", True))
            current_expiry_ms = int(getattr(client, "expiry_time", 0) or 0)
            enable_state_changed = was_enabled != target_enabled
            if enable_state_changed:
                client.enable = target_enabled
                changed = True
                needs_traffic_reset = True

            target_expiry_ms = state.get("expiry_timestamp_ms")
            if target_expiry_ms is not None:
                try:
                    target_expiry_ms = int(target_expiry_ms)
                    if abs(current_expiry_ms - target_expiry_ms) > 1000:
                        client.expiry_time = target_expiry_ms
                        changed = True
                        needs_traffic_reset = True
                except Exception:
                    result["errors"] += 1

            if state.get("force_unlimited", False):
                if _set_unlimited_traffic_fields(client):
                    changed = True
                    needs_traffic_reset = True

            target_ip_limit = state.get("ip_limit")
            if target_ip_limit is not None:
                try:
                    target_ip_limit = max(0, int(target_ip_limit))
                    if int(getattr(client, "limit_ip", 0) or 0) != target_ip_limit:
                        client.limit_ip = target_ip_limit
                        changed = True
                        result["ip_limit_fixed"] += 1
                except (TypeError, ValueError):
                    result["errors"] += 1

            if target_enabled:
                # Renewals can keep client.enable=true while only expiry/caps change.
                # In that case 3x-ui may still show a stale exhausted badge until
                # resetClientTraffic is called explicitly.
                if changed and needs_traffic_reset:
                    emails_to_reset_stats.add(email)
                else:
                    traffic_client = traffic_by_email.get(email)
                    if traffic_client and not bool(
                        getattr(traffic_client, "enable", True)
                    ):
                        logger.info(
                            "Client '%s' on host '%s' is active in DB but disabled/exhausted in clientTraffics; refreshing.",
                            email,
                            host_name,
                        )
                        emails_to_reset_stats.add(email)
                        result["traffic_fixed"] += 1

            if changed:
                client_updates.append(client)
            else:
                result["already_ok"] += 1

        # Client-only writes preserve newly recreated/attached clients and
        # avoid replacing the full inbound from an earlier snapshot.
        for client in client_updates:
            try:
                client_identifier = _ensure_client_identifier_for_protocol(
                    protocol, client, client.email
                )
                _update_client_compat(api, client_identifier, client)
                result["updated"] += 1
            except Exception as e:
                result["errors"] += 1
                emails_to_reset_stats.discard(client.email)
                logger.warning(
                    "Could not update client '%s' on host '%s': %s",
                    getattr(client, "email", ""),
                    host_name,
                    e,
                )

        # Recover only active clients after a verified write. The helper
        # refuses expired/disabled records and skips healthy traffic state.
        for email in emails_to_reset_stats:
            if not _normalize_client_traffic_state(api, inbound.id, email):
                result["errors"] += 1

        return result

    except Exception as e:
        logger.error(
            f"Failed to sync clients state on host '{host_name}': {e}", exc_info=True
        )
        result["errors"] += 1
        return result


async def delete_client_on_host(host_name: str, client_email: str) -> bool:
    return await asyncio.to_thread(_delete_client_on_host_sync, host_name, client_email)


@_serialize_host_write
def _delete_client_on_host_sync(host_name: str, client_email: str) -> bool:
    host_data = get_host(host_name)
    if not host_data:
        logger.error(f"Cannot delete client: Host '{host_name}' not found.")
        return False

    api, inbound = login_to_host(
        host_url=host_data["host_url"],
        username=host_data["host_username"],
        password=host_data["host_pass"],
        inbound_id=host_data["host_inbound_id"],
        api_token=host_data.get("api_token"),
    )

    if not api or not inbound:
        logger.error(
            f"Cannot delete client: Login or inbound lookup failed for host '{host_name}'."
        )
        return False

    try:
        client_to_delete = get_key_by_email(client_email)
        if not client_to_delete:
            logger.warning(
                f"Client '{client_email}' not found in local database for host '{host_name}' (already deleted or out of sync)."
            )
            return True

        _delete_client_compat(
            api,
            inbound.id,
            client_to_delete["xui_client_uuid"],
            client_email,
        )
        logger.info(
            f"Successfully deleted client '{client_to_delete['xui_client_uuid']}' from host '{host_name}'."
        )
        return True

    except Exception as e:
        logger.error(
            f"Failed to delete client '{client_email}' from host '{host_name}': {e}",
            exc_info=True,
        )
        return False


async def sync_inbounds_xtls_from_all_hosts() -> dict[str, dict]:
    """
    Synchronize XTLS settings across all hosts.

    For each host and inbound:
    - Determine protocol type (Reality TCP, gRPC, etc.)
    - Validate XTLS settings match protocol requirements
    - Auto-fix if mismatch detected
    - Report results

    Runs at startup and periodically in background (every 5-10 min).

    Returns: dict with sync results for each host
    """
    from shop_bot.data_manager.database import get_all_hosts

    # Database access and py3xui both use blocking I/O. Keep the existing
    # sequential host order, but never block the application's shared asyncio
    # loop (Telegram polling, payments and scheduler timers run on it too).
    all_hosts = await asyncio.to_thread(get_all_hosts, only_enabled=True)
    if not all_hosts:
        logger.warning("No hosts configured in database. XTLS sync skipped.")
        return {"status": "no_hosts"}

    results = {}

    for host_info in all_hosts:
        host_name = host_info.get("host_name")
        logger.info(f"Starting XTLS sync for host: {host_name}")
        results[host_name] = await asyncio.to_thread(_sync_xtls_for_host, host_info)

    return results


@_serialize_host_info_write
def _sync_xtls_for_host(host_info: dict) -> dict:
    """
    Synchronize XTLS settings for a single host.

    Returns: dict with sync result for the host
    """
    host_name = host_info.get("host_name")
    try:
        # Login to host
        api, inbound = login_to_host(
            host_url=host_info["host_url"],
            username=host_info["host_username"],
            password=host_info["host_pass"],
            inbound_id=host_info["host_inbound_id"],
            api_token=host_info.get("api_token"),
        )

        if not api or not inbound:
            logger.error(f"Could not connect to host '{host_name}' for XTLS sync")
            return {"status": "connection_failed", "fixed": 0}

        # Get fresh inbound data
        inbound_fresh = _get_inbound_by_id_compat(api, inbound.id)
        if not inbound_fresh or not inbound_fresh.settings.clients:
            logger.warning(f"No clients found on host '{host_name}'")
            return {"status": "no_clients", "fixed": 0}

        # Determine inbound protocol type
        protocol = getattr(inbound_fresh, "protocol", "unknown").lower()
        network, security = _get_stream_network_security(inbound_fresh)

        logger.info(
            f"Host '{host_name}' - protocol: {protocol}, network: {network}, security: {security}"
        )

        # Validate and fix XTLS for each client
        fixed_count = 0
        issues_found = []

        for client in inbound_fresh.settings.clients:
            client_email = client.email
            client_flow = getattr(client, "flow", "") or ""

            # Determine expected XTLS config
            expected_flow = ""
            if protocol == "vless" and network == "tcp" and security == "reality":
                expected_flow = "xtls-rprx-vision"

            # Check if fix needed
            needs_fix = False
            fix_reason = ""

            if protocol == "vless" and network == "tcp" and security == "reality":
                # Reality TCP MUST have XTLS flow
                if client_flow != "xtls-rprx-vision":
                    needs_fix = True
                    fix_reason = f"Flow '{client_flow}' != 'xtls-rprx-vision' (Reality TCP requires XTLS-Vision)"
            elif protocol == "vless" and network == "grpc":
                # gRPC should not have XTLS flow
                if "xtls" in client_flow.lower():
                    needs_fix = True
                    fix_reason = f"Flow contains XTLS ('{client_flow}') but gRPC doesn't use XTLS"

            if needs_fix:
                logger.info(f"Client '{client_email}' needs XTLS fix: {fix_reason}")
                issues_found.append(
                    {
                        "email": client_email,
                        "reason": fix_reason,
                        "current_flow": client_flow,
                        "expected_flow": expected_flow,
                    }
                )
                # Collect the fix in memory; apply a single API call after the loop.
                client.flow = expected_flow
                fixed_count += 1

        # Apply all collected XTLS fixes in one inbound update instead of one per client.
        if fixed_count > 0:
            try:
                _update_inbound_compat(api, inbound.id, inbound_fresh)
                logger.info(
                    f"Applied XTLS flow fix for {fixed_count} client(s) on inbound {inbound.id}"
                )
            except Exception as fix_error:
                logger.error(
                    f"Failed to apply XTLS fixes for host '{host_name}': {fix_error}"
                )
                fixed_count = 0

        result = {
            "status": "success",
            "fixed": fixed_count,
            "issues": issues_found,
            "protocol": protocol,
            "network": network,
            "security": security,
        }

        if fixed_count > 0:
            logger.info(
                f"XTLS sync completed for host '{host_name}': {fixed_count} clients fixed"
            )
        else:
            logger.debug(f"XTLS sync completed for host '{host_name}': all clients OK")

        return result

    except Exception as e:
        logger.error(f"XTLS sync failed for host '{host_name}': {e}", exc_info=True)
        return {"status": "error", "error": str(e), "fixed": 0}


def sync_inbounds_xtls_for_hosts(host_names: set[str]) -> dict[str, dict]:
    from shop_bot.data_manager.database import get_all_hosts

    if not host_names:
        return {}

    results = {}
    all_hosts = get_all_hosts(only_enabled=True)
    if not all_hosts:
        logger.warning("No hosts configured in database. XTLS sync skipped.")
        return {"status": "no_hosts"}

    selected_hosts = [h for h in all_hosts if h.get("host_name") in host_names]
    if not selected_hosts:
        logger.warning("Requested hosts not found in database. XTLS sync skipped.")
        return {"status": "no_matching_hosts"}

    for host_info in selected_hosts:
        host_name = host_info.get("host_name")
        logger.info(f"Starting XTLS sync for host: {host_name}")
        results[host_name] = _sync_xtls_for_host(host_info)

    return results


def _get_canonical_client(api: Api, email: str) -> dict:
    response = _raw_api_request(
        api, requests.get, f"panel/api/clients/get/{quote(email, safe='')}"
    )
    obj = response.get("obj")
    current = obj.get("client", obj) if isinstance(obj, dict) else None
    if not isinstance(current, dict) or current.get("email") != email:
        raise ValueError("Canonical client lookup returned an invalid record")
    return current


def _update_canonical_client(
    api: Api, email: str, changes: dict, expected_identifier: str | None = None
) -> None:
    """Write one client, skip no-ops, and reject unverified access updates."""
    before = _get_canonical_client(api, email)
    if expected_identifier and expected_identifier not in {
        before.get("uuid"), before.get("password"), before.get("auth")
    }:
        raise ValueError("Canonical client identity differs from the loaded client")
    payload = _canonical_client_update_payload(api, email, changes, current=before)
    owned = ("expiryTime", "enable", "totalGB", "reset", "limitIp", "tgId")
    if all(before.get(k) == payload.get(k) for k in owned):
        return
    _raw_api_request(
        api, requests.post, f"panel/api/clients/update/{quote(email, safe='')}", payload
    )
    after = _get_canonical_client(api, email)
    if any(after.get(k) != payload.get(k) for k in owned):
        raise ValueError("Canonical client access read-back failed")
    # Do not silently accept loss of credentials, panel-managed fields or labels.
    ignored = set(owned) | {"updatedAt", "updated_at", "traffic", "usedTraffic"}
    if any(after.get(k) != v for k, v in before.items() if k not in ignored):
        raise ValueError("Canonical client preservation read-back failed")
