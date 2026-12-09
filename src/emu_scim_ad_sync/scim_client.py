"""Minimal client for GitHub's Enterprise Managed Users SCIM REST API.

Handles authentication, pagination, write pacing, the ~1,000 user provisions/hour guidance,
and retries with backoff for 429 / secondary rate limits / transient 5xx errors.
"""

from __future__ import annotations

import collections
import logging
import random
import time
from typing import Any, Callable, Deque, Dict, Iterator, List, Optional

import requests

from . import __version__
from .config import GitHubConfig
from .models import PATCH_SCHEMA, ScimGroup, ScimUser

log = logging.getLogger(__name__)

RETRY_STATUSES = {429, 500, 502, 503, 504}


class ScimError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class SlidingWindowLimiter:
    """Blocks so that at most ``limit`` events happen in any ``window`` seconds."""

    def __init__(
        self,
        limit: int,
        window: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.limit = limit
        self.window = window
        self.clock = clock
        self.sleep = sleep
        self.events: Deque[float] = collections.deque()

    def acquire(self) -> None:
        if self.limit <= 0:
            return
        while True:
            now = self.clock()
            while self.events and now - self.events[0] >= self.window:
                self.events.popleft()
            if len(self.events) < self.limit:
                self.events.append(now)
                return
            wait = self.window - (now - self.events[0])
            log.warning(
                "user provisioning rate limit reached; pausing",
                extra={"wait_seconds": round(wait, 1), "limit_per_hour": self.limit},
            )
            self.sleep(max(wait, 1.0))


class ScimClient:
    def __init__(
        self,
        cfg: GitHubConfig,
        session: Optional[requests.Session] = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self.base = cfg.scim_base
        self.sleep = sleep
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {cfg.token}",
                "Accept": "application/scim+json",
                "Content-Type": "application/scim+json",
                "User-Agent": f"{cfg.user_agent}/{__version__}",
            }
        )
        if cfg.api_version:
            self.session.headers["X-GitHub-Api-Version"] = cfg.api_version
        self.provision_limiter = SlidingWindowLimiter(cfg.max_user_provisions_per_hour, sleep=sleep)
        self._last_write = 0.0

    # -- transport --------------------------------------------------------------------------

    def _retry_delay(self, resp: Optional[requests.Response], attempt: int) -> float:
        if resp is not None:
            retry_after = resp.headers.get("Retry-After")
            if retry_after:
                try:
                    return max(float(retry_after), 1.0)
                except ValueError:
                    pass
            if resp.headers.get("X-RateLimit-Remaining") == "0":
                reset = resp.headers.get("X-RateLimit-Reset")
                if reset and reset.isdigit():
                    return max(int(reset) - time.time(), 1.0)
            if resp.status_code in (403, 429):
                return 60.0
        return min(2**attempt, 60) + random.uniform(0, 1)

    @staticmethod
    def _is_rate_limited(resp: requests.Response) -> bool:
        if resp.status_code == 429:
            return True
        if resp.status_code == 403:
            text = resp.text.lower()
            return "rate limit" in text or resp.headers.get("X-RateLimit-Remaining") == "0"
        return False

    def request(
        self,
        method: str,
        path: str,
        json: Any = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        url = f"{self.base}/{path.lstrip('/')}"
        is_write = method.upper() != "GET"
        attempt = 0
        while True:
            if is_write and self.cfg.min_write_interval_seconds > 0:
                elapsed = time.monotonic() - self._last_write
                if elapsed < self.cfg.min_write_interval_seconds:
                    self.sleep(self.cfg.min_write_interval_seconds - elapsed)
            resp: Optional[requests.Response] = None
            try:
                resp = self.session.request(
                    method, url, json=json, params=params, timeout=self.cfg.timeout
                )
            except requests.RequestException as exc:
                if attempt >= self.cfg.max_retries:
                    raise ScimError(f"{method} {path} failed: {exc}") from exc
                delay = self._retry_delay(None, attempt)
                log.warning(
                    "SCIM request error; retrying",
                    extra={"method": method, "path": path, "error": str(exc), "delay": delay},
                )
                self.sleep(delay)
                attempt += 1
                continue
            finally:
                if is_write:
                    self._last_write = time.monotonic()

            if resp.status_code in RETRY_STATUSES or self._is_rate_limited(resp):
                if attempt >= self.cfg.max_retries:
                    raise ScimError(
                        f"{method} {path} failed after {attempt} retries: HTTP {resp.status_code}",
                        resp.status_code,
                        resp.text,
                    )
                delay = self._retry_delay(resp, attempt)
                log.warning(
                    "SCIM request throttled or failed; retrying",
                    extra={
                        "method": method,
                        "path": path,
                        "status": resp.status_code,
                        "delay": round(delay, 1),
                    },
                )
                self.sleep(delay)
                attempt += 1
                continue
            if resp.status_code >= 400:
                raise ScimError(
                    f"{method} {path} failed: HTTP {resp.status_code}: {resp.text[:500]}",
                    resp.status_code,
                    resp.text,
                )
            if resp.status_code == 204 or not resp.content:
                return None
            return resp.json()

    def _paginate(self, path: str, params: Optional[Dict[str, Any]] = None) -> Iterator[Dict]:
        start = 1
        count = self.cfg.page_size
        while True:
            query = dict(params or {})
            query.update({"startIndex": start, "count": count})
            page = self.request("GET", path, params=query) or {}
            resources: List[Dict[str, Any]] = page.get("Resources") or []
            yield from resources
            total = int(page.get("totalResults", 0))
            start += len(resources)
            if not resources or start > total:
                return

    # -- users ------------------------------------------------------------------------------

    def list_users(self) -> List[ScimUser]:
        return [ScimUser.from_resource(r) for r in self._paginate("Users")]

    def create_user(self, payload: Dict[str, Any]) -> ScimUser:
        self.provision_limiter.acquire()
        return ScimUser.from_resource(self.request("POST", "Users", json=payload) or {})

    def replace_user(
        self, user_id: str, payload: Dict[str, Any], reactivating: bool = False
    ) -> None:
        if reactivating:
            self.provision_limiter.acquire()
        self.request("PUT", f"Users/{user_id}", json=payload)

    def set_user_active(self, user_id: str, active: bool) -> None:
        if active:
            self.provision_limiter.acquire()
        self.request(
            "PATCH",
            f"Users/{user_id}",
            json={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "replace", "value": {"active": active}}],
            },
        )

    def delete_user(self, user_id: str) -> None:
        self.request("DELETE", f"Users/{user_id}")

    # -- groups -----------------------------------------------------------------------------

    def list_groups(self) -> List[ScimGroup]:
        return [ScimGroup.from_resource(r) for r in self._paginate("Groups")]

    def create_group(self, payload: Dict[str, Any]) -> ScimGroup:
        return ScimGroup.from_resource(self.request("POST", "Groups", json=payload) or {})

    def patch_group(self, group_id: str, operations: List[Dict[str, Any]]) -> None:
        self.request(
            "PATCH",
            f"Groups/{group_id}",
            json={"schemas": [PATCH_SCHEMA], "Operations": operations},
        )

    def delete_group(self, group_id: str) -> None:
        self.request("DELETE", f"Groups/{group_id}")

    # -- diagnostics ------------------------------------------------------------------------

    def ping(self) -> int:
        page = self.request("GET", "Users", params={"startIndex": 1, "count": 1}) or {}
        return int(page.get("totalResults", 0))
