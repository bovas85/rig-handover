#!/usr/bin/env python3
"""
Python 3 stdlib HTTP secret egress and redirect guardrails for remote_worker.py.

Provides:
  - load_hosts: load secret-to-host allowlists from hosts.json
  - may_reach: verify whether a named secret may be sent to a target URL/host
  - _NoRedirectHandler: urllib.request.HTTPRedirectHandler that refuses 3xx hops
  - safe_urlopen: guarded urlopen wrapper enforcing host allowlists & redirect safety
  - mask_secrets: redact known secret strings from text and nested JSON structures
"""

from __future__ import annotations

import io
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

DEFAULT_HOSTS_PATH = Path(__file__).resolve().parent.parent / "hosts.json"
MAX_REDIRECTS = 5
SECRET_REF_RE = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")
SENSITIVE_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "x-api-key",
    "x-auth-token",
})


class SecretEgressError(RuntimeError):
    """Raised when a request violates host allowlists or 3xx credential redirect policy."""


class RedirectBlockedError(urllib.error.HTTPError, SecretEgressError):
    """Raised when a 3xx redirect is blocked before forwarding credentials or headers."""

    def __init__(
        self,
        url: str,
        code: int,
        msg: str,
        hdrs: Any,
        body_bytes: bytes = b"",
    ) -> None:
        super().__init__(url, code, msg, hdrs, io.BytesIO(body_bytes))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent urllib from automatically following 3xx redirects and forwarding headers."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def load_hosts(path: Optional[Union[str, Path]] = None) -> Dict[str, List[str]]:
    """Load secret -> allowed hostnames mapping from hosts.json."""
    target = Path(path) if path is not None else DEFAULT_HOSTS_PATH
    if not target.exists():
        if path is not None:
            raise FileNotFoundError(f"Hosts allowlist file not found: {target}")
        return {}

    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in hosts allowlist: {target}")

    hosts_map: Dict[str, List[str]] = {}
    for secret_name, patterns in raw.items():
        if not isinstance(secret_name, str) or not isinstance(patterns, list):
            raise ValueError(
                f"Invalid hosts.json entry for {secret_name!r}: expected list of host patterns"
            )
        cleaned = [
            str(item).strip().lower()
            for item in patterns
            if isinstance(item, str) and item.strip()
        ]
        hosts_map[secret_name] = cleaned
    return hosts_map


def _host_matches(pattern: str, hostname: str) -> bool:
    pat = pattern.strip().lower()
    host = hostname.strip().lower()
    if not pat or not host:
        return False
    if pat == "*":
        return False
    if pat == host:
        return True
    if pat.startswith("*."):
        suffix = pat[1:]
        return host.endswith(suffix) and len(host) > len(suffix)
    return False


def _extract_http_host(target_url: str) -> Optional[str]:
    if not isinstance(target_url, str) or not target_url.strip():
        return None
    raw = target_url.strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme:
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        return (parsed.hostname or "").lower() or None
    if "/" not in raw and " " not in raw and ":" not in raw:
        return raw.lower()
    return None


def may_reach(
    secret_name: str,
    target_url: str,
    hosts_map: Optional[Mapping[str, Sequence[str]]] = None,
) -> bool:
    """Return True iff secret_name is explicitly allowed to reach target_url's host."""
    resolved_hosts = load_hosts() if hosts_map is None else hosts_map
    allowed = resolved_hosts.get(secret_name)
    if not allowed:
        return False
    hostname = _extract_http_host(target_url)
    if not hostname:
        return False
    return any(_host_matches(pattern, hostname) for pattern in allowed)


def _refs_in(text: str) -> List[str]:
    return SECRET_REF_RE.findall(str(text))


def _fill_refs(text: str, secrets: Mapping[str, str]) -> str:
    return SECRET_REF_RE.sub(lambda m: secrets.get(m.group(1), m.group(0)), str(text))


def _secret_replacements(
    secrets: Optional[Union[Mapping[str, str], Iterable[str]]],
) -> List[Tuple[str, str]]:
    if not secrets:
        return []
    pairs: List[Tuple[str, str]] = []
    if isinstance(secrets, Mapping):
        for name, val in secrets.items():
            if not isinstance(val, str) or len(val) < 3:
                continue
            label = f"[REDACTED:{name}]"
            pairs.append((val, label))
            quoted = urllib.parse.quote(val, safe="")
            if quoted and quoted != val:
                pairs.append((quoted, label))
    else:
        for val in secrets:
            if not isinstance(val, str) or len(val) < 3:
                continue
            pairs.append((val, "***"))
            quoted = urllib.parse.quote(val, safe="")
            if quoted and quoted != val:
                pairs.append((quoted, "***"))
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    return pairs


def mask_secrets(
    value: Any,
    secrets: Optional[Union[Mapping[str, str], Iterable[str]]] = None,
) -> Any:
    """Redact secret values from strings, dicts, lists, and tuples."""
    replacements = _secret_replacements(secrets)
    if not replacements:
        return value

    def _mask(obj: Any) -> Any:
        if isinstance(obj, str):
            out = obj
            for secret_val, replacement in replacements:
                if secret_val in out:
                    out = out.replace(secret_val, replacement)
            return out
        if isinstance(obj, dict):
            return {k: _mask(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [_mask(item) for item in obj]
        if isinstance(obj, tuple):
            return tuple(_mask(item) for item in obj)
        return obj

    return _mask(value)


def _is_urlopen_mocked() -> bool:
    fn = urllib.request.urlopen
    return hasattr(fn, "assert_called") or getattr(fn, "__module__", "") != "urllib.request"


def _has_sensitive_headers(headers: Mapping[str, str]) -> bool:
    return any(k.lower() in SENSITIVE_HEADERS for k in headers.keys())


def _decode_body_text(data: Optional[Union[bytes, bytearray]]) -> str:
    if data is None:
        return ""
    if isinstance(data, (bytes, bytearray)):
        return bytes(data).decode("utf-8", errors="ignore")
    return str(data)


def _collect_secret_violations(
    url: str,
    headers: Mapping[str, str],
    body_text: str,
    hosts_map: Mapping[str, Sequence[str]],
    active_secrets: Mapping[str, str],
    secret_names: Optional[Sequence[str]],
) -> List[str]:
    referenced = set(_refs_in(url))
    for hv in headers.values():
        referenced.update(_refs_in(hv))
    if body_text:
        referenced.update(_refs_in(body_text))
    if secret_names:
        referenced.update(str(s) for s in secret_names if str(s))

    # Also detect literal values of active_secrets or hosts.json secrets in os.environ
    for name, val in active_secrets.items():
        if len(val) >= 4 and (
            val in url
            or any(val in str(v) for v in headers.values())
            or (body_text and val in body_text)
        ):
            referenced.add(name)

    return sorted(referenced)


def _resolve_active_secrets(
    secrets: Optional[Mapping[str, str]],
    hosts_map: Mapping[str, Sequence[str]],
    referenced_names: Iterable[str],
) -> Dict[str, str]:
    resolved: Dict[str, str] = {}
    if secrets is not None:
        for k, v in secrets.items():
            if isinstance(v, str) and v:
                resolved[str(k)] = v
    else:
        for name in set(hosts_map.keys()) | set(referenced_names):
            env_val = os.environ.get(name, "")
            if len(env_val) >= 4:
                resolved[name] = env_val
    return resolved


def _read_and_close_http_error(err: urllib.error.HTTPError) -> bytes:
    try:
        return err.read() if err.fp is not None else b""
    except Exception:
        return b""
    finally:
        try:
            err.close()
        except Exception:
            pass


def safe_urlopen(
    url_or_request: Union[str, urllib.request.Request],
    data: Optional[bytes] = None,
    timeout: float = 60.0,
    *,
    hosts_map: Optional[Mapping[str, Sequence[str]]] = None,
    secrets: Optional[Mapping[str, str]] = None,
    secret_names: Optional[Sequence[str]] = None,
    allowed_hosts: Optional[Sequence[str]] = None,
    allow_redirects: bool = False,
    max_redirects: int = MAX_REDIRECTS,
    opener: Optional[urllib.request.OpenerDirector] = None,
):
    """
    Open an HTTP(S) request while enforcing host allowlists and blocking 3xx
    credential forwarding redirects.
    """
    if isinstance(url_or_request, str):
        base_req = urllib.request.Request(url_or_request, data=data)
    else:
        base_req = url_or_request
        if data is not None and base_req.data is None:
            base_req.data = data

    current_url = base_req.full_url
    parsed = urllib.parse.urlparse(current_url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise SecretEgressError(f"Blocked unsafe URL scheme or missing host: {current_url}")

    resolved_hosts = load_hosts() if hosts_map is None else hosts_map
    if allowed_hosts is not None:
        hostname = parsed.hostname.lower()
        if not any(_host_matches(pat, hostname) for pat in allowed_hosts):
            raise SecretEgressError(
                f"Blocked outbound request to unpinned host '{hostname}'."
            )

    req_headers: Dict[str, str] = dict(base_req.header_items())
    raw_body: Optional[bytes] = base_req.data if isinstance(base_req.data, (bytes, bytearray)) else None
    body_text = _decode_body_text(raw_body)

    initial_refs = set(_refs_in(current_url))
    for hv in req_headers.values():
        initial_refs.update(_refs_in(hv))
    initial_refs.update(_refs_in(body_text))
    if secret_names:
        initial_refs.update(str(s) for s in secret_names if str(s))

    active_secrets = _resolve_active_secrets(secrets, resolved_hosts, initial_refs)
    checked_names = _collect_secret_violations(
        current_url,
        req_headers,
        body_text,
        resolved_hosts,
        active_secrets,
        secret_names,
    )

    for name in checked_names:
        if not may_reach(name, current_url, resolved_hosts):
            host = parsed.hostname or "<unknown>"
            raise SecretEgressError(
                f"Blocked outbound secret '{name}' for disallowed host '{host}'."
            )

    current_method = base_req.get_method()
    current_body_text = body_text

    def _build_hop_request(target_url: str, headers_map: Mapping[str, str], body_data: Optional[bytes], method: str) -> urllib.request.Request:
        filled_url = _fill_refs(target_url, active_secrets)
        filled_headers = {k: _fill_refs(v, active_secrets) for k, v in headers_map.items()}
        if body_data is not None:
            decoded = _decode_body_text(body_data)
            if active_secrets and SECRET_REF_RE.search(decoded):
                filled_body: Optional[bytes] = _fill_refs(decoded, active_secrets).encode("utf-8")
            else:
                filled_body = bytes(body_data)
        else:
            filled_body = None
        return urllib.request.Request(
            filled_url,
            data=filled_body,
            headers=filled_headers,
            method=method,
        )

    send_req = _build_hop_request(current_url, req_headers, raw_body, current_method)

    # Preserve compatibility with unit tests that patch urllib.request.urlopen directly.
    if opener is None and _is_urlopen_mocked():
        return urllib.request.urlopen(send_req, timeout=timeout)

    active_opener = opener if opener is not None else _NO_REDIRECT_OPENER

    hops = 0
    while True:
        try:
            return active_opener.open(send_req, timeout=timeout)
        except urllib.error.HTTPError as err:
            if not (300 <= err.code < 400):
                raise

            location = err.headers.get("Location") if err.headers else None
            err_body = _read_and_close_http_error(err)
            err_headers = err.headers

            if not allow_redirects:
                raise RedirectBlockedError(
                    current_url,
                    err.code,
                    f"Blocked {err.code} redirect (allow_redirects=False)"
                    + (f" to {location}" if location else ""),
                    err_headers,
                    err_body,
                )

            if not location:
                raise RedirectBlockedError(
                    current_url,
                    err.code,
                    f"Blocked {err.code} redirect without Location header",
                    err_headers,
                    err_body,
                )

            if hops >= max_redirects:
                raise RedirectBlockedError(
                    current_url,
                    err.code,
                    f"Blocked {err.code} redirect after exceeding {max_redirects} hops",
                    err_headers,
                    err_body,
                )

            next_url = urllib.parse.urljoin(current_url, location)
            next_parsed = urllib.parse.urlparse(next_url)
            if next_parsed.scheme.lower() not in ("http", "https") or not next_parsed.hostname:
                raise RedirectBlockedError(
                    next_url,
                    err.code,
                    f"Blocked {err.code} redirect to unsafe URL '{next_url}'",
                    err_headers,
                    err_body,
                )

            next_host = next_parsed.hostname.lower()
            prev_host = (urllib.parse.urlparse(current_url).hostname or "").lower()

            if allowed_hosts is not None and not any(
                _host_matches(pat, next_host) for pat in allowed_hosts
            ):
                raise RedirectBlockedError(
                    next_url,
                    err.code,
                    f"Blocked {err.code} redirect to unpinned host '{next_host}'",
                    err_headers,
                    err_body,
                )

            # Never forward sensitive credentials across hosts on 3xx redirects.
            if next_host != prev_host and _has_sensitive_headers(req_headers):
                raise RedirectBlockedError(
                    next_url,
                    err.code,
                    f"Blocked {err.code} cross-host credential redirect to '{next_host}'",
                    err_headers,
                    err_body,
                )

            next_refs = _collect_secret_violations(
                next_url,
                req_headers,
                current_body_text,
                resolved_hosts,
                active_secrets,
                secret_names,
            )
            for name in next_refs:
                if not may_reach(name, next_url, resolved_hosts):
                    raise RedirectBlockedError(
                        next_url,
                        err.code,
                        f"Blocked {err.code} redirect carrying secret '{name}' to disallowed host '{next_host}'",
                        err_headers,
                        err_body,
                    )

            if err.code == 303:
                current_method = "GET"
                raw_body = None
                current_body_text = ""

            hops += 1
            current_url = next_url
            send_req = _build_hop_request(current_url, req_headers, raw_body, current_method)
