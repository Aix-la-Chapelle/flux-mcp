"""MCP server that gives AI agents FLUX image generation, with guardrails.

Tools: generate_image, edit_image, check_credits, list_images.

Guardrails an agent cannot talk its way around:
- a credit budget per server session (FLUX_MCP_MAX_CREDITS),
- an explicit processing region (global / eu / us),
- an allowlist of folders that edit_image may read from, so local files can
  only be uploaded to the API from folders the user chose,
- errors that tell the model what happened and what to do next.

stdout belongs to the MCP protocol on the stdio transport: log to stderr only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

import anyio
import httpx
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from . import bfl

log = logging.getLogger("flux_mcp")
# httpx logs every request URL at INFO, including signed result URLs that work without a key.
# Keep them out of terminals and client log files, however the server is started.
logging.getLogger("httpx").setLevel(logging.WARNING)

Region = Literal["global", "eu", "us"]
Mode = Literal["quality", "fast"]

INSTRUCTIONS = """\
Generates and edits images with the Black Forest Labs FLUX API.
Every image costs credits, and the session has a credit budget: call check_credits
before a large batch. Each result reports its cost and the host that processed it.
Unless the user asks otherwise, the server uses fast mode and resolution 1MP for the default model.
Requests for images larger than the server's size limit (FLUX_MCP_MAX_MP) are refused; "auto"
counts as 4K. Ask the user before asking for a larger size.
Use region "eu" when the user needs processing in the EU; the server refuses "eu" for models
that BFL does not yet host in the EU/EEA, and says which to use instead. If a request is blocked by
content moderation, tell the user and suggest a rephrased prompt; do not retry the
same prompt. edit_image only reads local files from the folders the user allowed.
"""


class BudgetExceeded(Exception):
    pass


class LimitRefused(Exception):
    pass


@dataclass
class Settings:
    api_key: str | None = None
    region: Region | None = None
    max_credits: float | None = 20.0
    output_dir: Path = Path("flux-output")
    input_dirs: list[Path] = field(default_factory=list)
    model: str = bfl.DEFAULT_MODEL
    mode: Mode | None = None  # default mode for the default model; None = the API's default
    # Default resolution for the default model; None = the API's default ("auto"). With "auto"
    # the submit response quoted the 4K price, while billing followed the actual output size.
    resolution: str | None = None
    # Largest image one call may request, in megapixels. Unknown sizes ("auto",
    # "match_first_image") count as 4K, the size BFL quoted for "auto". Caps the
    # worst-case cost of a single call, which the budget alone cannot do.
    max_mp: float | None = 4.2

    @classmethod
    def from_env(cls) -> "Settings":
        limit = os.environ.get("FLUX_MCP_MAX_CREDITS", "20").strip()
        dirs = [Path(d).expanduser() for d in os.environ.get("FLUX_MCP_INPUT_DIRS", "").split(os.pathsep) if d]
        region = os.environ.get("BFL_REGION") or None
        mode = os.environ.get("FLUX_MCP_MODE", "fast").strip().lower()
        if mode not in ("fast", "quality", "none", ""):
            raise ValueError(f"FLUX_MCP_MODE must be fast, quality or none, not {mode!r}")
        resolution = os.environ.get("FLUX_MCP_RESOLUTION", "1MP").strip()
        return cls(
            api_key=_load_api_key(),
            region=region.lower() if region else None,  # type: ignore[arg-type]
            max_credits=float(limit) if limit and limit.lower() != "none" else None,
            output_dir=Path(os.environ.get("FLUX_MCP_OUTPUT_DIR", "flux-output")).expanduser(),
            input_dirs=dirs,
            model=os.environ.get("FLUX_MCP_MODEL", bfl.DEFAULT_MODEL),
            mode=mode if mode in ("fast", "quality") else None,  # type: ignore[arg-type]
            resolution=None if resolution.lower() in ("", "auto", "none") else resolution,
            max_mp=_max_mp(os.environ.get("FLUX_MCP_MAX_MP", "4.2")),
        )


# Megapixels per FLUX 3.1 resolution value (API reference); unknown sizes count as 4K.
_RESOLUTION_MP = {"1k": 1.05, "2k": 4.19, "4k": 16.78, "hd": 0.92, "fhd": 2.07, "qhd": 3.69, "uhd": 8.29}
_UNKNOWN_SIZE_MP = 16.78


def _max_mp(value: str) -> float | None:
    value = value.strip().lower()
    return None if value in ("", "none") else float(value)


def requested_mp(params: dict[str, Any]) -> float | None:
    """Megapixels a request asks for, or None if it does not say (the model's own default)."""
    width, height = params.get("width"), params.get("height")
    if width and height:
        return width * height / 1e6
    res = params.get("resolution")
    if res is None:
        return None
    res = str(res).strip().lower()
    if res.endswith("mp") and res[:-2].replace(".", "", 1).isdigit():
        return float(res[:-2])
    return _RESOLUTION_MP.get(res, _UNKNOWN_SIZE_MP)  # auto, match_first_image, unknown values


def _show(path: Path | str) -> str:
    """A path as shown to the model and the user: the home folder becomes ~.

    Tool results end up in chat transcripts and screenshots, so they should not
    carry the local user name.
    """
    text, home = str(path), str(Path.home())
    if home not in ("", "/") and (text == home or text.startswith(home + os.sep)):
        return "~" + text[len(home):]
    return text


def _load_api_key() -> str | None:
    """Prefer a key file over a key in the environment.

    With BFL_API_KEY_FILE, an MCP client's config file holds only a path, not the key.
    Like SSH, a key file that other users can read is refused.
    """
    path = os.environ.get("BFL_API_KEY_FILE")
    if not path:
        return os.environ.get("BFL_API_KEY") or None
    key_file = Path(path).expanduser()
    if not key_file.is_file():
        log.warning("BFL_API_KEY_FILE %s does not exist", key_file)
        return None
    if os.name == "posix" and key_file.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        log.warning("Refusing %s: other users can read it. Run: chmod 600 %s", key_file, key_file)
        return None
    return key_file.read_text(encoding="utf-8").strip() or None


class Service:
    """Everything the tools share: settings, budget, manifest. Testable without MCP."""

    def __init__(self, settings: Settings, client_factory: Callable[..., bfl.BFLClient] | None = None):
        self.settings = settings
        self.spent = 0.0  # per task: the settled cost if the API reports it, else the submit cost
        self.reported = 0.0  # sum of the costs in the submit responses, for comparison
        self.uncertain = False  # a submit may have been charged without a response
        # Balance when the session first read it, and the last balance seen. The real charge
        # is their difference. The balance updates a little after each call, so it is
        # measured per session, not per call.
        self.start_balance: float | None = None
        self.last_balance: float | None = None
        # Paid calls run one at a time: the cost is known only after a request is submitted,
        # so parallel calls could all pass the budget check and overshoot it together.
        self._paid = threading.Lock()
        self._factory = client_factory or self._default_client
        settings.output_dir.mkdir(parents=True, exist_ok=True)
        self.manifest = settings.output_dir / "manifest.jsonl"

    def _default_client(self, **kw: Any) -> bfl.BFLClient:
        # Use only the key from the settings. Without this check the client would fall back
        # to BFL_API_KEY in the environment, so "no key configured" could still spend credits.
        if not self.settings.api_key:
            raise bfl.AuthError("No API key configured for this server.")
        return bfl.BFLClient(self.settings.api_key, **kw)

    # -- guardrails -------------------------------------------------------
    def check_budget(self) -> None:
        if self.uncertain:
            raise BudgetExceeded(
                "A previous request may have been created and charged without a response, so this "
                "session's spend is unknown. Ask the user to check the BFL dashboard; restarting the "
                "server starts a new session."
            )
        limit = self.settings.max_credits
        if limit is not None and self.counted() >= limit:
            raise BudgetExceeded(
                f"Session budget reached: {self.counted():g} of {limit:g} credits spent. "
                "Ask the user before continuing; they can raise FLUX_MCP_MAX_CREDITS and restart the server."
            )

    def note_balance(self, balance: float | None) -> None:
        if balance is None:
            return
        if self.start_balance is None:
            self.start_balance = balance
        elif self.last_balance is not None and balance > self.last_balance:
            # The balance went up (a top-up): move the baseline, so the top-up
            # does not hide charges made earlier in this session.
            self.start_balance += balance - self.last_balance
        self.last_balance = balance

    def charged(self) -> float | None:
        """Credits charged this session as far as the balance shows so far."""
        if self.start_balance is None or self.last_balance is None:
            return None
        return round(max(self.start_balance - self.last_balance, 0.0), 4)

    def counted(self) -> float:
        """What the budget counts: the larger of the per-task costs and the balance drop.

        The balance is a safety net: it shows charges about 80 s late, but it also catches
        anything the per-task figures miss. Taking the larger means the budget can stop
        early, never late.
        """
        return max(self.spent, self.charged() or 0.0)

    def resolve_input(self, image: str) -> str:
        """https URLs pass through. Local files must sit inside an allowed folder."""
        if image.startswith("https://"):
            return image
        if image.startswith("http://"):
            raise ToolError("Only https URLs are accepted as input images.")
        path = Path(image).expanduser().resolve()
        allowed = [self.settings.output_dir.resolve(), *(d.resolve() for d in self.settings.input_dirs)]
        if not any(path.is_relative_to(root) for root in allowed):
            raise ToolError(
                f"Refused to read {_show(path)}: it is outside the allowed folders "
                f"({', '.join(_show(a) for a in allowed)}). Ask the user to add its folder to "
                "FLUX_MCP_INPUT_DIRS, or pass an https URL."
            )
        if not path.is_file():
            raise ToolError(f"No such file: {_show(path)}")
        return str(path)

    # -- the work ---------------------------------------------------------
    def run(self, tool: str, prompt: str, *, model: str | None, region: Region | None,
            images: list[str] | None = None, **params: Any) -> tuple[dict, bytes]:
        with self._paid:
            return self._run_locked(tool, prompt, model=model, region=region, images=images, **params)

    def _run_locked(self, tool: str, prompt: str, *, model: str | None, region: Region | None,
                    images: list[str] | None, **params: Any) -> tuple[dict, bytes]:
        model = model or self.settings.model
        region = region or self.settings.region
        if model == bfl.DEFAULT_MODEL:  # other models may not accept these parameters
            if params.get("mode") is None and self.settings.mode:
                params["mode"] = self.settings.mode
            sized = any(params.get(k) is not None for k in ("resolution", "width", "height"))
            if not sized and self.settings.resolution:
                params["resolution"] = self.settings.resolution
        mp = requested_mp(params)
        if self.settings.max_mp is not None and mp is not None and mp > self.settings.max_mp:
            raise LimitRefused(
                f"Refused: this request may produce about {mp:g} MP, above this server's limit of "
                f"{self.settings.max_mp:g} MP per image (FLUX_MCP_MAX_MP). Larger images cost more, up to "
                "the 4K price. Ask the user before asking for a larger size; \"auto\" counts as 4K."
            )
        with self._factory(region=region, model=model) as client:
            self.note_balance(_balance(client))  # free call; also catches charges the API under-reports
            self.check_budget()
            started = time.monotonic()
            try:
                result = client.generate(prompt, images=images, **params)
            except bfl.SubmitUncertainError:
                self.uncertain = True
                raise
            except Exception as exc:
                task = getattr(exc, "task", None)
                if task is not None and not isinstance(exc, bfl.ModerationError):
                    # Submitted, then failed: assume it was charged. BFL's pricing page says
                    # "Failed or moderated requests are not charged"; moderation is the one case
                    # the API reports unambiguously, so only that one is left out.
                    cost = float(task.get("cost") or 0)
                    self.spent += cost
                    self.reported += cost
                raise
            seconds = round(time.monotonic() - started, 2)
        # Count the task first: it is paid for even if saving the file fails below.
        # The settled cost from get_result is preferred when the API includes it; with
        # resolution "auto" the submit cost was the 4K price, not what was charged.
        task_cost = result.settled_cost if result.settled_cost is not None else result.cost
        self.spent += float(task_cost or 0)
        self.reported += float(result.cost or 0)
        ext = _extension(result.image_bytes)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        path = self.settings.output_dir / f"{stamp}-{_slug(prompt)}{ext}"
        path.write_bytes(result.image_bytes)
        record = {
            "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tool": tool,
            "model": model,
            "prompt": prompt,
            "params": {k: v for k, v in params.items() if v is not None},
            "file": str(path),
            "cost": result.cost,
            "settled_cost": result.settled_cost,
            "seconds": seconds,
            "endpoint": result.region,
            "processed_by": result.polling_host,
            "delivered_by": result.delivery_host,
            "task_id": result.task_id,
        }
        with self.manifest.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        return record, result.image_bytes

    def summary(self, record: dict) -> str:
        limit = self.settings.max_credits
        counted = self.counted()
        budget = f"{counted:g} of {limit:g}" if limit is not None else f"{counted:g} (no limit)"
        if record.get("settled_cost") is not None:
            cost = f"{record['settled_cost']:g} credits settled"
            if record["settled_cost"] != record["cost"]:
                cost += f" (the submit response said {record['cost']})"
        else:
            cost = f"{record['cost']} credits from the submit response (no settled cost returned)"
        mode = record["params"].get("mode")
        return (
            f"Saved {_show(record['file'])}" + (f" ({mode} mode)" if mode else "") + "\n"
            f"cost: {cost} · session spend: {budget} credits\n"
            f"endpoint: {record['endpoint']} · processed by {record['processed_by']} · "
            f"delivered by {record['delivered_by']} · {record['seconds']} s"
        )


def _balance(client: bfl.BFLClient) -> float | None:
    """The account balance, or None if it cannot be read (the image still counts)."""
    try:
        return client.credits()
    except (bfl.BFLError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        log.warning("Could not read the credit balance: %s", exc)
        return None


def _slug(text: str, n: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:n].strip("-") or "image"


def _extension(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".bin"


def _explain(exc: Exception) -> ToolError:
    """Turn API errors into messages a model can act on."""
    if isinstance(exc, ToolError):
        return exc
    if isinstance(exc, (BudgetExceeded, LimitRefused)):
        return ToolError(str(exc))
    if isinstance(exc, bfl.RegionError):
        return ToolError(f"{exc} Ask the user which they need.")
    if isinstance(exc, bfl.SubmitUncertainError):
        return ToolError(
            f"{exc} Do not retry automatically: tell the user. Further paid calls in this session "
            "are refused until the server is restarted."
        )
    if isinstance(exc, bfl.ModerationError):
        reasons = ", ".join(exc.reasons) or "no reason given"
        return ToolError(
            f"Blocked by content moderation ({exc.stage}; {reasons}). No image was saved. "
            "Tell the user, and suggest a rephrased prompt instead of retrying the same one."
        )
    if isinstance(exc, bfl.AuthError):
        return ToolError(
            "The API key was rejected or is missing. The user needs to set BFL_API_KEY_FILE (a file "
            "with permissions 600) or BFL_API_KEY for this server; the server log says which."
        )
    if isinstance(exc, bfl.InsufficientCreditsError):
        return ToolError("The BFL account is out of credits. The user needs to top up in the BFL dashboard.")
    if isinstance(exc, bfl.RequestValidationError):
        return ToolError(
            f"The API rejected the parameters ({exc}). Parameters differ per model: "
            "remove the ones this model does not support and try again."
        )
    if isinstance(exc, (bfl.BFLError, httpx.HTTPError, ValueError)):
        return ToolError(f"Image generation failed: {exc}")
    raise exc


def create_server(service: Service) -> MCPServer:
    server = MCPServer(name="flux", instructions=INSTRUCTIONS, version="0.4.0")
    paid = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)

    async def _run(tool: str, prompt: str, preview: bool, **kw: Any) -> list:
        try:
            record, data = await anyio.to_thread.run_sync(lambda: service.run(tool, prompt, **kw))
        except Exception as exc:  # noqa: BLE001 - mapped to a ToolError or re-raised
            raise _explain(exc) from exc
        out: list = [service.summary(record)]
        if preview:
            out.append(Image(data=data, format=Path(record["file"]).suffix.lstrip(".").replace("jpg", "jpeg")))
        return out

    @server.tool(annotations=paid, structured_output=False)
    async def generate_image(
        prompt: str,
        aspect_ratio: str | None = None,
        resolution: str | None = None,
        width: int | None = None,
        height: int | None = None,
        mode: Mode | None = None,
        seed: int | None = None,
        output_format: Literal["jpeg", "png"] | None = None,
        model: str | None = None,
        region: Region | None = None,
        return_preview: bool = True,
    ) -> list:
        """Generate an image from a text prompt. Costs credits.

        For the default model the server uses fast mode and resolution "1MP" unless the
        request says otherwise (FLUX_MCP_MODE, FLUX_MCP_RESOLUTION); higher resolutions cost
        more. Leave other optional parameters empty to use the
        model's defaults; parameters differ per model (for example FLUX.2 Klein takes
        width/height and seed). region "eu" routes to EU regions and is refused for models
        BFL does not yet host there. The image is saved to the output folder.
        """
        return await _run(
            "generate_image", prompt, return_preview, model=model, region=region,
            aspect_ratio=aspect_ratio, resolution=resolution, width=width, height=height, mode=mode, seed=seed,
            output_format=output_format,
        )

    @server.tool(annotations=paid, structured_output=False)
    async def edit_image(
        prompt: str,
        image: str,
        mode: Mode | None = None,
        output_format: Literal["jpeg", "png"] | None = None,
        model: str | None = None,
        region: Region | None = None,
        return_preview: bool = True,
    ) -> list:
        """Edit an existing image with a text instruction. Costs credits.

        image is an https URL, or a local file inside an allowed folder (the output folder,
        or a folder listed in FLUX_MCP_INPUT_DIRS). Other local paths are refused.
        """
        source = service.resolve_input(image)
        return await _run(
            "edit_image", prompt, return_preview, model=model, region=region,
            images=[source], mode=mode, output_format=output_format,
        )

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
    async def check_credits(region: Region | None = None) -> str:
        """Show the account's remaining credits and this session's spend and budget. Free."""
        try:
            def remaining() -> float:
                with service._factory(region=region or service.settings.region, model=service.settings.model) as c:
                    return c.credits()
            left = await anyio.to_thread.run_sync(remaining)
        except Exception as exc:  # noqa: BLE001
            raise _explain(exc) from exc
        service.note_balance(left)
        limit = service.settings.max_credits
        budget = f"{service.counted():g} of {limit:g}" if limit is not None else "no limit"
        charged = service.charged()
        if charged:
            charge = f"{charged:g} charged so far (balance since this session started; it updates a little after each call)"
        elif service.spent:
            charge = "no charge visible in the balance yet (it updates a little after each call; check again shortly)"
        else:
            charge = "nothing charged yet"
        per_task = f"{service.spent:g} credits per task (settled cost where the API returns it)"
        if service.reported != service.spent:
            per_task += f"; the submit responses said {service.reported:g}"
        return f"account: {left:g} credits left · session: {per_task}; {charge} · budget counts {budget}"


    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    async def list_images(limit: int = 10) -> str:
        """List the most recent images this server created, newest first, with cost and hosts."""
        if not service.manifest.exists():
            return "No images yet."
        lines = service.manifest.read_text(encoding="utf-8").splitlines()[-max(1, min(limit, 100)):]
        out = []
        for line in reversed(lines):
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                out.append("(unreadable manifest line skipped)")
                continue
            cost = r.get("settled_cost") if r.get("settled_cost") is not None else r.get("cost")
            endpoint = r.get("endpoint", r.get("region"))  # manifests before 0.3.0 used "region"
            out.append(f"{r.get('time')} · {r.get('tool')} · {cost} credits · endpoint {endpoint}, "
                       f"processed by {r.get('processed_by')} · {_show(r.get('file', ''))}")
        return "\n".join(out)

    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(name)s: %(message)s")
    settings = Settings.from_env()
    if not settings.api_key:
        log.warning("BFL_API_KEY is not set: tools will report an authentication error")
    create_server(Service(settings)).run()


if __name__ == "__main__":
    main()
