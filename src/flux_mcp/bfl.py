"""Small, production-minded client for the Black Forest Labs (BFL) FLUX API.

Adapted from the upfitter-visualizer project by the same author.

Flow: submit a task -> poll its polling_url until it is Ready -> download the
result right away (result URLs are short-lived signed URLs).
"""

from __future__ import annotations

import base64
import logging
import os
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import httpx

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.bfl.ai"
DEFAULT_MODEL = "flux-3.1-image"

# Where requests are processed (per BFL's integration guidelines):
#   global: any region, automatic failover (default)
#   eu:     EU regions only, for EU data-residency / GDPR needs
#   us:     US regions only
REGIONS = {
    "global": "https://api.bfl.ai",
    "eu": "https://api.eu.bfl.ai",
    "us": "https://api.us.bfl.ai",
}

# Transient errors worth retrying: rate limit, server errors, maintenance.
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MODERATED = {"Request Moderated", "Content Moderated"}
FAILED = {"Error", "Failed", "Task not found"}


class BFLError(Exception):
    """Base error for everything this client raises."""


class AuthError(BFLError):
    """Missing or invalid API key, or no access to the endpoint (401/403)."""


class InsufficientCreditsError(BFLError):
    """Account is out of credits or has a payment problem (402)."""


class RequestValidationError(BFLError):
    """The API rejected the request body (400/422)."""


class TaskFailedError(BFLError):
    """The task finished with an error or no longer exists."""


class PollTimeoutError(BFLError):
    """The task did not become Ready within the poll timeout."""


class ModerationError(BFLError):
    """Input (Request Moderated) or output (Content Moderated) was blocked."""

    def __init__(self, stage: str, reasons: list[str]):
        self.stage = stage
        self.reasons = reasons
        super().__init__(f"{stage}: {', '.join(reasons) or 'no reason given'}")


@dataclass
class GenerationResult:
    task_id: str
    image_url: str
    image_bytes: bytes = field(repr=False)
    cost: float | None = None
    input_mp: float | None = None
    output_mp: float | None = None
    seconds: float = 0.0
    saved_to: Path | None = None
    region: str = "global"
    # Hosts that actually handled the task: evidence of where it was processed.
    polling_host: str | None = None
    delivery_host: str | None = None


def encode_image(source: str | Path) -> str:
    """Return a URL unchanged, or a local file as base64 (the API accepts both)."""
    text = str(source)
    if text.startswith(("http://", "https://")):
        return text
    return base64.b64encode(Path(source).read_bytes()).decode("ascii")


class BFLClient:
    def __init__(
        self,
        api_key: str | None = None,
        *,
        region: str | None = None,
        base_url: str | None = None,
        model: str = DEFAULT_MODEL,
        timeout: float = 30.0,
        max_retries: int = 5,
        poll_interval: float = 1.0,
        poll_timeout: float = 300.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        api_key = api_key or os.environ.get("BFL_API_KEY")
        if not api_key:
            raise AuthError("No API key. Set BFL_API_KEY or pass api_key=...")
        self.model = model
        self.max_retries = max_retries
        self.poll_interval = poll_interval
        self.poll_timeout = poll_timeout
        self._sleep = sleep
        # Precedence: explicit base_url > explicit region > BFL_BASE_URL > BFL_REGION > global.
        # An explicitly chosen region is never silently overridden by an environment
        # variable, because for EU customers that would break data residency.
        if region is None and not base_url and os.environ.get("BFL_BASE_URL"):
            base_url = os.environ["BFL_BASE_URL"]
        if base_url:
            self.region = "custom"
        else:
            region = (region or os.environ.get("BFL_REGION") or "global").lower()
            if region not in REGIONS:
                raise ValueError(f"unknown region {region!r}, choose one of {sorted(REGIONS)}")
            self.region = region
            base_url = REGIONS[region]
        self.base_url = base_url
        # Authenticated client: only for BFL API calls (submit + polling).
        self._api = httpx.Client(
            base_url=base_url,
            headers={"x-key": api_key, "accept": "application/json"},
            timeout=timeout,
            transport=transport,
        )
        # Separate client WITHOUT the key for downloading results, so the API
        # key is never sent to the storage/CDN host that serves the image.
        self._files = httpx.Client(timeout=timeout, transport=transport)

    # -- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        self._api.close()
        self._files.close()

    def __enter__(self) -> "BFLClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- low level ---------------------------------------------------------
    def _backoff(self, attempt: int, retry_after: str | None) -> None:
        try:
            delay = float(retry_after) if retry_after else None
        except ValueError:
            delay = None
        if delay is None:
            delay = min(30.0, 2.0**attempt) * (0.5 + random.random() / 2)  # jitter
        log.info("retrying in %.1fs (attempt %d)", delay, attempt + 1)
        self._sleep(delay)

    def _send(self, client: httpx.Client, method: str, url: str, **kw: Any) -> httpx.Response:
        for attempt in range(self.max_retries + 1):
            last = attempt == self.max_retries
            try:
                resp = client.request(method, url, **kw)
            except httpx.TransportError as exc:
                if last:
                    raise BFLError(f"network error: {exc}") from exc
                self._backoff(attempt, None)
                continue
            if resp.status_code in RETRYABLE_STATUS and not last:
                self._backoff(attempt, resp.headers.get("retry-after"))
                continue
            _raise_for_status(resp)
            return resp
        raise AssertionError("unreachable")

    # -- public API --------------------------------------------------------
    def submit(self, prompt: str, *, images: Iterable[str | Path] | None = None, **params: Any) -> dict:
        """Start a task. Returns the API response with `id` and `polling_url`.

        Only pass parameters the endpoint knows: the API rejects unknown fields.
        """
        body: dict[str, Any] = {"prompt": prompt}
        body.update({k: v for k, v in params.items() if v is not None})
        if images:
            body["images"] = [encode_image(i) for i in images]
        resp = self._send(self._api, "POST", f"/v1/{self.model}", json=body)
        task = resp.json()
        log.info("submitted task %s (cost=%s)", task.get("id"), task.get("cost"))
        return task

    def wait(self, task: dict) -> dict:
        """Poll until Ready. Always use the polling_url the API returned: it can
        point to a different (regional) host than the one you submitted to."""
        url = task["polling_url"]
        deadline = time.monotonic() + self.poll_timeout
        while True:
            data = self._send(self._api, "GET", url).json()
            status = data.get("status")
            if status == "Ready":
                return data
            if status in MODERATED:
                reasons = (data.get("details") or {}).get("Moderation Reasons", [])
                raise ModerationError(status, list(reasons))
            if status in FAILED:
                raise TaskFailedError(f"task {task.get('id')}: {status} {data.get('details') or ''}".strip())
            if time.monotonic() > deadline:
                raise PollTimeoutError(f"task {task.get('id')} still {status!r} after {self.poll_timeout}s")
            self._sleep(self.poll_interval)

    def download(self, url: str) -> bytes:
        return self._send(self._files, "GET", url).content

    def credits(self) -> float:
        """Remaining credits on the account. Free to call: a cheap way to test a key."""
        return float(self._send(self._api, "GET", "/v1/credits").json()["credits"])

    def generate(
        self,
        prompt: str,
        *,
        images: Iterable[str | Path] | None = None,
        out_path: str | Path | None = None,
        **params: Any,
    ) -> GenerationResult:
        """Submit, wait and download in one call. Pass images=[...] to edit."""
        start = time.monotonic()
        task = self.submit(prompt, images=images, **params)
        data = self.wait(task)
        url = (data.get("result") or {}).get("sample")
        if not url:
            raise TaskFailedError(f"task {task.get('id')} is Ready but has no result URL")
        image = self.download(url)  # right away: the signed URL expires
        saved = None
        if out_path:
            saved = Path(out_path)
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.write_bytes(image)
        return GenerationResult(
            task_id=task["id"],
            image_url=url,
            image_bytes=image,
            cost=task.get("cost"),
            input_mp=task.get("input_mp"),
            output_mp=task.get("output_mp"),
            seconds=round(time.monotonic() - start, 2),
            saved_to=saved,
            region=self.region,
            polling_host=httpx.URL(task["polling_url"]).host,
            delivery_host=httpx.URL(url).host,
        )


def _raise_for_status(resp: httpx.Response) -> None:
    code = resp.status_code
    if code < 400:
        return
    detail = resp.text[:500]
    if code in (401, 403):
        raise AuthError(f"{code}: {detail}")
    if code == 402:
        raise InsufficientCreditsError(f"{code}: out of credits or payment issue")
    if code in (400, 422):
        raise RequestValidationError(f"{code}: {detail}")
    raise BFLError(f"{code}: {detail}")
