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

# Regional endpoints (per BFL's integration guide):
#   global: any region, automatic failover (default)
#   eu:     multi-cluster routing limited to EU regions, for models hosted there
#   us:     US regions only
REGIONS = {
    "global": "https://api.bfl.ai",
    "eu": "https://api.eu.bfl.ai",
    "us": "https://api.us.bfl.ai",
}

# Models the integration guide says are NOT yet hosted in EU/EEA regions (checked 15 Dec 2026).
# For EU/EEA-only processing it points to EU-hosted models such as FLUX 3 or FLUX.2.
NOT_EU_HOSTED = {"flux-3.1-image", "flux-3.1-video"}

# Transient errors worth retrying on reads: rate limit, server errors, maintenance.
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
# A paid submit is retried only when the request cannot have been accepted:
# rate limited (429) or no connection made. A read timeout or a 5xx after sending
# may mean the task was accepted and charged, so it is not retried.
SAFE_SUBMIT_STATUS = {429}
SAFE_SUBMIT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
MODERATED = {"Request Moderated", "Content Moderated"}
FAILED = {"Error", "Failed", "Task not found", "No Card Generated"}
# The API key is only sent to these hosts, even if a response names another host.
TRUSTED_SUFFIX = ".bfl.ai"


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


class SubmitUncertainError(BFLError):
    """A submit failed in a way that may still have created (and charged) a task."""


class RegionError(BFLError):
    """The EU endpoint was chosen for a model that BFL does not host in the EU/EEA."""


def is_bfl_host(host: str) -> bool:
    return host == "bfl.ai" or host.endswith(TRUSTED_SUFFIX)


def is_eu_endpoint(base_url: str) -> bool:
    """True for the EU endpoint and the legacy EU ones (api.eu.bfl.ai, api.eu1.bfl.ai, ...)."""
    return httpx.URL(base_url).host.startswith("api.eu")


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
    cost: float | None = None  # from the submit response
    settled_cost: float | None = None  # from get_result, when the API includes it
    input_mp: float | None = None
    output_mp: float | None = None
    seconds: float = 0.0
    saved_to: Path | None = None
    region: str = "global"
    # Hosts that actually handled the task: evidence of where it was processed.
    polling_url: str | None = None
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
        u = httpx.URL(base_url)
        if u.scheme != "https" or not is_bfl_host(u.host):
            # The key goes to this host with every request, so only BFL hosts over https.
            raise ValueError(f"base URL must be https on a bfl.ai host, not {base_url!r}")
        # Decided on the actual endpoint, so BFL_BASE_URL cannot route around it.
        if is_eu_endpoint(base_url) and model in NOT_EU_HOSTED:
            raise RegionError(
                f"{model} is not yet hosted in EU/EEA regions, according to BFL's integration guide, "
                "so the EU endpoint is refused for it. For EU/EEA-only processing use an EU-hosted "
                "model (the guide names FLUX 3 and FLUX.2); otherwise use the global or US endpoint."
            )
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

    def _send(self, client: httpx.Client, method: str, url: str, *, paid: bool = False,
              **kw: Any) -> httpx.Response:
        """Send with retries. For a paid submit, retry only what cannot have created a task."""
        retry_status = SAFE_SUBMIT_STATUS if paid else RETRYABLE_STATUS
        for attempt in range(self.max_retries + 1):
            last = attempt == self.max_retries
            try:
                resp = client.request(method, url, **kw)
            except httpx.TransportError as exc:
                if paid and not isinstance(exc, SAFE_SUBMIT_ERRORS):
                    raise SubmitUncertainError(
                        f"network error after sending ({exc.__class__.__name__}); the task may have been "
                        "created and charged. Check the dashboard before retrying."
                    ) from exc
                if last:
                    raise BFLError(f"network error: {exc}") from exc
                self._backoff(attempt, None)
                continue
            if resp.status_code in retry_status and not last:
                self._backoff(attempt, resp.headers.get("retry-after"))
                continue
            if paid and resp.status_code >= 500:
                raise SubmitUncertainError(
                    f"{resp.status_code} from the API after sending; the task may have been created "
                    "and charged. Check the dashboard before retrying."
                )
            _raise_for_status(resp)
            return resp
        raise AssertionError("unreachable")

    def _check_trusted(self, url: str) -> None:
        """Refuse to send the API key anywhere but a BFL host over https."""
        u = httpx.URL(url)
        if u.scheme != "https" or not is_bfl_host(u.host):
            raise BFLError(f"refusing to send the API key to {u.scheme}://{u.host}: not a BFL host over https")

    # -- public API --------------------------------------------------------
    def submit(self, prompt: str, *, images: Iterable[str | Path] | None = None, **params: Any) -> dict:
        """Start a task. Returns the API response with `id` and `polling_url`.

        Only pass parameters the endpoint knows: the API rejects unknown fields.
        """
        body: dict[str, Any] = {"prompt": prompt}
        body.update({k: v for k, v in params.items() if v is not None})
        if images:
            body["images"] = [encode_image(i) for i in images]
        resp = self._send(self._api, "POST", f"/v1/{self.model}", paid=True, json=body)
        task = resp.json()
        log.info("submitted task %s (cost=%s)", task.get("id"), task.get("cost"))
        return task

    def wait(self, task: dict) -> dict:
        """Poll until Ready. Always use the polling_url the API returned: it can
        point to a different (regional) host than the one you submitted to."""
        url = task["polling_url"]
        self._check_trusted(url)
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

    def get_result(self, polling_url: str) -> dict:
        """One read of a task's result, for example to check its settled cost later."""
        self._check_trusted(polling_url)
        return self._send(self._api, "GET", polling_url).json()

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
        """Submit, wait and download in one call. Pass images=[...] to edit.

        If anything fails after the submit, the raised error carries the submit
        response as `.task`, so a caller can still account for the cost.
        """
        start = time.monotonic()
        task = self.submit(prompt, images=images, **params)
        saved = None
        try:
            data = self.wait(task)
            url = (data.get("result") or {}).get("sample")
            if not url:
                raise TaskFailedError(f"task {task.get('id')} is Ready but has no result URL")
            image = self.download(url)  # right away: the signed URL expires
            if out_path:
                saved = Path(out_path)
                saved.parent.mkdir(parents=True, exist_ok=True)
                partial = saved.with_name(saved.name + ".part")
                partial.write_bytes(image)
                partial.replace(saved)  # atomic: a crash never leaves a truncated file that a rerun would skip
        except Exception as exc:
            # Whatever failed (API, network, bad JSON, disk), the task was submitted and may
            # be charged: attach it so the caller can still account for it.
            exc.task = task  # type: ignore[attr-defined]
            raise
        return GenerationResult(
            task_id=task["id"],
            image_url=url,
            image_bytes=image,
            cost=task.get("cost"),
            settled_cost=data.get("cost"),
            input_mp=task.get("input_mp"),
            output_mp=task.get("output_mp"),
            seconds=round(time.monotonic() - start, 2),
            saved_to=saved,
            region=self.region,
            polling_url=task["polling_url"],
            polling_host=httpx.URL(task["polling_url"]).host,
            delivery_host=httpx.URL(url).host,
        )


def _raise_for_status(resp: httpx.Response) -> None:
    code = resp.status_code
    if code < 300:
        return
    if code < 400:
        # httpx does not follow redirects here; a redirect body is not a result.
        raise BFLError(f"{code}: unexpected redirect to {resp.headers.get('location', 'unknown')}")
    detail = resp.text[:500]
    if code in (401, 403):
        raise AuthError(f"{code}: {detail}")
    if code == 402:
        raise InsufficientCreditsError(f"{code}: out of credits or payment issue")
    if code in (400, 422):
        raise RequestValidationError(f"{code}: {detail}")
    raise BFLError(f"{code}: {detail}")
