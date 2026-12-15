"""HTTP, authentication and pagination shared by the BlackLine exports."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests

Record = dict[str, Any]
MAX_PAGES = 500
AJD_CONFIG_ENDPOINT = "/v1/journalsconfigurations/ajd-definitions"


class PaginationError(Exception):
    """The API did not allow us to confirm a complete export."""


class ApiError(Exception):
    """Non-retryable API error (400/403 etc.) carrying BlackLine's response body."""

    def __init__(self, status: int, url: str, body: str) -> None:
        super().__init__(f"HTTP {status} on {url}: {body[:500]}")
        self.status = status
        self.url = url
        self.body = body


def load_env_file(env_path: Path) -> None:
    """Load key=value pairs from .env into os.environ. Values in .env WIN over
    variables already set in the shell, so a stale variable cannot silently override them."""
    if not env_path.exists():
        raise FileNotFoundError(f"Missing required .env file at: {env_path}")

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ[key] = value


def get_base_url() -> str:
    explicit_url = os.getenv("BLACKLINE_BASE_URL", "").strip()
    if explicit_url:
        return explicit_url.rstrip("/") + "/"

    env_val = os.getenv("BLACKLINE_ENV", "us").strip()
    if env_val.startswith("http://") or env_val.startswith("https://"):
        return env_val.rstrip("/") + "/"

    subdomain = env_val.strip(".")
    return f"https://{subdomain}.api.blackline.com/"


def get_role_id() -> int:
    """Every API request uses the configured role ID."""
    raw = os.getenv("BLACKLINE_ROLE_ID", "").strip()
    if not raw:
        raise RuntimeError("BLACKLINE_ROLE_ID is missing in .env (integer role id, e.g. BLACKLINE_ROLE_ID=14).")
    try:
        return int(raw)
    except ValueError:
        raise RuntimeError(f"BLACKLINE_ROLE_ID must be an integer, got: {raw!r}")


class BlackLineClient:
    """One HTTP session for one BlackLine role. Refresh the token as needed."""

    def __init__(self, base_url: str, role_id: int, timeout: int = 30, max_retries: int = 3) -> None:
        self.base_url = base_url
        self.role_id = role_id
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})
        self.access_token: str | None = None
        self.token_expiry: float = 0.0

    def authenticate(self) -> None:
        token_url = os.getenv("BLACKLINE_TOKEN_URL", "").strip()
        if not token_url:
            token_path = os.getenv("BLACKLINE_TOKEN_PATH", "/connect/token").lstrip("/")
            token_url = urljoin(self.base_url, token_path)
        grant_type = os.getenv("BLACKLINE_AUTH_GRANT_TYPE", "password").strip()

        client_id = os.getenv("BLACKLINE_CLIENT_ID", "").strip()
        client_secret = os.getenv("BLACKLINE_CLIENT_SECRET", "").strip()
        scope = os.getenv("BLACKLINE_SCOPE", "").strip()
        if not scope:
            raise RuntimeError("BLACKLINE_SCOPE is empty - include your instance_<GUID> scope.")

        payload: dict[str, str] = {
            "grant_type": grant_type,
            "scope": scope,
            "client_id": client_id,
            "client_secret": client_secret,
        }

        if grant_type != "client_credentials":
            payload["username"] = os.getenv("BLACKLINE_USERNAME", "").strip()
            payload["password"] = os.getenv("BLACKLINE_API_KEY", "").strip()

        resp = self.session.post(
            token_url,
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=self.timeout,
        )
        if not resp.ok:
            raise RuntimeError(f"Token request failed ({resp.status_code}) at {token_url}")
        token_data = resp.json()

        token = token_data.get("access_token")
        if not token:
            raise RuntimeError("Authentication succeeded but no access_token returned")

        self.access_token = token
        expires_in = int(token_data.get("expires_in", 3600))
        self.token_expiry = time.time() + max(expires_in - 60, 30)
        self.session.headers.update({"Authorization": f"Bearer {self.access_token}"})

    def for_worker(self) -> BlackLineClient:
        """Share the initial token, but keep connections and token refreshes thread-local."""
        worker = BlackLineClient(self.base_url, self.role_id, self.timeout, self.max_retries)
        worker.access_token = self.access_token
        worker.token_expiry = self.token_expiry
        worker.session.headers.update(self.session.headers)
        return worker

    def _ensure_token(self) -> None:
        if not self.access_token or time.time() >= self.token_expiry:
            self.authenticate()

    def _headers(self) -> dict[str, str]:
        """Headers added explicitly to EVERY API request."""
        return {"bl-roleid": str(self.role_id)}

    def request_json(
        self,
        method: str,
        path_or_url: str,
        params: Record | None = None,
    ) -> tuple[Any, dict[str, str]]:
        """Return the JSON body and headers. A missing detail (404) yields a None body."""
        self._ensure_token()
        url = path_or_url if path_or_url.startswith("http") else urljoin(self.base_url, path_or_url.lstrip("/"))

        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self.session.request(
                    method, url, params=params, headers=self._headers(), timeout=self.timeout
                )
                if resp.status_code == 401 and attempt < self.max_retries:
                    self.authenticate()
                    continue
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    delay = retry_delay(resp.status_code, resp.headers.get("Retry-After"), attempt)
                    if resp.status_code == 429:
                        print(f"Rate limited by BlackLine. Retrying in {delay} seconds.", flush=True)
                    time.sleep(delay)
                    continue
                if resp.status_code == 404:
                    print(f"WARNING: 404 Not Found on {url}")
                    return None, dict(resp.headers)
                if resp.status_code in (400, 403):
                    # Not retryable: raise immediately with BlackLine's message
                    raise ApiError(resp.status_code, url, resp.text)
                if not resp.ok:
                    print(f"HTTP {resp.status_code} on {url}\nBody: {resp.text[:1000]}")
                resp.raise_for_status()
                if not resp.text.strip():
                    return None, dict(resp.headers)
                return resp.json(), dict(resp.headers)
            except requests.RequestException:
                if attempt == self.max_retries:
                    raise
                time.sleep(2 ** attempt)

        return None, {}

    @staticmethod
    def _extract_items(payload: Any) -> tuple[list[Record], Record]:
        """Normalize list/envelope responses into (items, pagination_meta)."""
        meta: Record = {}
        if isinstance(payload, list):
            return [x for x in payload if isinstance(x, dict)], meta

        if isinstance(payload, dict):
            for key in (
                "items",
                "data",
                "results",
                "records",
                "importDefinitions",
                "automatedJournalDefinitions",
                "ajdDefinitions",
                "matchSets",
                "journals",
            ):
                val = payload.get(key)
                if isinstance(val, list):
                    meta = {k: v for k, v in payload.items() if k != key}
                    return [x for x in val if isinstance(x, dict)], meta

            # Single-object response fallback
            return [payload], meta

        return [], meta

    def fetch_all_paginated(
        self,
        endpoint_path: str,
        base_params: Record | None = None,
        page_size: int = 100,
        id_keys: list[str] | None = None,
    ) -> list[Record]:
        """Read through the last page even if the server caps the requested size."""
        if page_size < 1:
            raise ValueError("PAGE_SIZE must be positive")
        base = dict(base_params or {})
        url = urljoin(self.base_url, endpoint_path.lstrip("/"))
        origin = urlsplit(url)
        index_key, size_key = "pageStartIndex", "pageSize"
        if endpoint_path == AJD_CONFIG_ENDPOINT:
            index_key, size_key = "PageStartIndex", "PageSize"
            page_size = min(page_size, 100)
        params = {**base, index_key: 0, size_key: page_size}
        records = []
        seen = set()
        total = pages = None
        mode = "pageStartIndex"
        offset = 0

        for page in range(1, MAX_PAGES + 1):
            payload, headers = self.request_json("GET", url, params=params)
            if payload is None:
                raise PaginationError(f"{endpoint_path}: no response body on page {page}")
            items, meta = self._extract_items(payload)
            if isinstance(payload, dict) and items and items[0] is payload:
                raise PaginationError(f"{endpoint_path}: unknown list format, keys {list(payload)}")

            info = pagination_fields(meta, headers)
            total = first_number(info, ("totalcount", "totalrecords", "totalitems", "total"), total)
            pages = first_number(info, ("totalpages", "pagecount"), pages)
            nxt = next_link(info, headers)

            # pageStartIndex counts pages from zero. The console numbers them from one.
            start = info.get("pagestartindex")
            if items and mode == "pageStartIndex" and start is not None and str(start) != str(page - 1):
                raise PaginationError(f"{endpoint_path}: requested index {page - 1}, received {start}")

            previous = len(records)
            for item in items:
                identity = extract_id(item, id_keys or ["id"])
                key = str(identity) if identity is not None else json.dumps(item, sort_keys=True)
                if key not in seen:
                    seen.add(key)
                    records.append(item)

            print(f"{endpoint_path} page {page}: received {len(items)}, cumulative {len(records)}"
                  + (f" of {total}" if total is not None else ""))

            # A short page alone proves nothing. BlackLine can cap the requested size.
            if total is not None and len(records) >= total:
                return records
            has_more = info.get("hasnextpage", info.get("hasmore"))
            last_page = pages is not None and page >= pages
            more_expected = (total is not None and len(records) < total) or has_more is True or (
                pages is not None and page < pages
            )
            if not items or (not nxt and (has_more is False or last_page)):
                if more_expected or nxt:
                    raise PaginationError(f"{endpoint_path}: ended early after {len(records)} records")
                return records

            if len(records) == previous:
                raise PaginationError(f"{endpoint_path}: repeated page {page} after {previous} records")

            offset += len(items)
            if nxt:
                # The session carries credentials. Follow only same-origin links.
                url = urljoin(url, nxt)
                target = urlsplit(url)
                if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
                    raise PaginationError("Refusing next link outside the original API origin")
                params = None
                mode = "link"
            elif mode == "link":
                if more_expected:
                    raise PaginationError(f"{endpoint_path}: missing next link on page {page}")
                return records
            elif "offset" in info or mode == "offset":
                mode = "offset"
                params = {**base, "offset": offset, "limit": page_size}
            elif "skip" in info or mode == "skip":
                mode = "skip"
                params = {**base, "skip": offset, "take": page_size}
            else:
                params = {**base, index_key: page, size_key: page_size}

        raise PaginationError(f"{endpoint_path}: {MAX_PAGES}-request limit reached after {len(records)} records")


def extract_id(obj: Record, candidates: list[str]) -> Any:
    for key in candidates:
        if key in obj and obj[key] is not None:
            return obj[key]
    return None


def retry_delay(status: int, retry_after: str | None, attempt: int) -> int:
    """Quota resets can take longer than the ordinary server-error backoff."""
    seconds = int(retry_after) if retry_after and retry_after.isdigit() else None
    if status == 429:
        return seconds if seconds is not None else 30 * attempt
    return min(seconds if seconds is not None else 2 ** attempt, 15)


def pagination_fields(meta: Record, headers: dict[str, str]) -> Record:
    """Flatten common metadata envelopes. Body fields take precedence over headers."""
    h = requests.structures.CaseInsensitiveDict(headers)
    info = {}

    def read_fields(fields):
        if not isinstance(fields, dict):
            return
        for name, value in fields.items():
            key = name.lower().replace("_", "").replace("-", "")
            if key in ("pagination", "paging", "meta", "metadata", "pageinfo"):
                read_fields(value)
            else:
                info[key] = value

    for name in ("X-Pagination", "Pagination"):
        try:
            read_fields(json.loads(h.get(name, "{}")))
        except ValueError:
            continue
    for name in ("Total-Count", "Total-Pages", "Total-Records"):
        value = h.get("X-" + name, h.get(name))
        if value is not None:
            read_fields({name: value})
    read_fields(meta)
    return info


def first_number(info, names, previous):
    """Some APIs provide totals on the first page only."""
    for name in names:
        if str(info.get(name)).isdigit():
            return int(info[name])
    return previous


def next_link(info: Record, headers: dict[str, str]) -> str | None:
    h = requests.structures.CaseInsensitiveDict(headers)
    for link in requests.utils.parse_header_links(h.get("Link", "")):
        if link.get("rel") == "next":
            return link["url"]

    links = info.get("links")
    value = info.get("nextlink") or info.get("nextpageurl") or info.get("next")
    if not value and isinstance(links, dict):
        value = links.get("next")
    if isinstance(value, dict):
        value = value.get("href") or value.get("url")
    return value if isinstance(value, str) and not value.isdigit() else None
