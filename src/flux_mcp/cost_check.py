"""Compare the cost figures the BFL API returns with what the account is charged.

Run:  flux-mcp-cost-check                      (defaults: fast+quality x eu+global x 3)
      flux-mcp-cost-check --modes fast --regions eu --reps 2

For every call it records the cost in the submit response, the settled cost in get_result
(when the API includes it), and the real pixel size of the image. Then it polls the free
/v1/credits endpoint until the balance drops and stays put, which gives the amount charged
and how long the balance took to show it (to within the poll interval). Finally it reads
get_result once more, to see whether a settled cost has appeared by then.

Method, so the numbers can be trusted:
- One call at a time, and the next call starts only after the previous charge has
  settled in the balance. The balance belongs to the whole account, so nothing else
  may use the account during a run.
- Same prompt, aspect ratio (16:9), resolution (1MP unless --resolution says otherwise; "auto"
  leaves it to the API) and model for every call; only mode and region vary. The model
  version is the API's default ("latest").
  Runs are interleaved (rep 1 of every combination, then rep 2, ...) so a change over
  time does not hit one combination only.
- Results go to a CSV with no URLs and no key. Cross-check the total afterwards with the
  usage export in the BFL dashboard.
"""

from __future__ import annotations

import argparse
import csv
import struct
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from itertools import product
from pathlib import Path
from typing import Callable

from . import bfl
from .server import _load_api_key

PROMPT = (
    "Studio product photo of a plain white panel van, three-quarter front view, "
    "no logos, light grey seamless background"
)
# Credits per 1 MP image, as billed on 13-15 Dec 2026 (50% launch discount until 17 Dec).
# Only used for the estimate shown before a run; the run itself measures the real charge.
LIST_PRICE = {"fast": 0.75, "quality": 1.5}


@dataclass
class Row:
    n: int
    time_utc: str
    mode: str
    region: str
    resolution: str
    reported_cost: float | None  # submit response
    settled_cost: float | None  # get_result at Ready, if present
    settled_cost_later: float | None  # get_result again after the charge showed in the balance
    charged: float | None  # balance drop
    balance_before: float
    balance_after: float | None
    seconds_to_charge: float | None  # when the drop was first seen; true delay is up to one poll interval less
    generation_seconds: float
    output_mp: float | None  # as stated in the submit response
    width: int | None  # measured from the image file
    height: int | None
    processed_by: str | None
    task_id: str


def image_size(data: bytes) -> tuple[int, int] | None:
    """Width and height from a JPEG or PNG header, without extra dependencies."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            length = struct.unpack(">H", data[i + 2:i + 4])[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                height, width = struct.unpack(">HH", data[i + 5:i + 9])
                return width, height
            i += 2 + length
    return None


def wait_for_charge(read: Callable[[], float], before: float, *, poll: float, max_wait: float,
                    sleep: Callable[[float], None], now: Callable[[], float]) -> tuple[float | None, float | None]:
    """Poll the balance until it drops and then holds for one more poll.

    Returns (balance after, seconds until the drop was first seen), or (None, None) on timeout.
    """
    start = now()
    seen_at = None
    last = before
    while now() - start <= max_wait:
        sleep(poll)
        current = read()
        if current < before - 1e-9:
            if seen_at is None:
                seen_at = now() - start
            elif abs(current - last) < 1e-9:
                return current, round(seen_at, 1)  # dropped and stable
        last = current
    return None, None


def wait_until_stable(read: Callable[[], float], *, poll: float, sleep: Callable[[float], None],
                      max_wait: float = 600.0, now: Callable[[], float] = time.monotonic) -> float:
    """Wait until two balance reads in a row agree, so earlier charges have settled.

    Gives up after max_wait: a balance that keeps moving means something else is using
    the account, and the measurement would be wrong anyway.
    """
    start = now()
    last = read()
    while now() - start <= max_wait:
        sleep(poll)
        current = read()
        if abs(current - last) < 1e-9:
            return current
        last = current
    raise RuntimeError("the balance did not settle: is something else using this account? Measurement stopped.")


def run(factory: Callable[[str], bfl.BFLClient], modes: list[str], regions: list[str], reps: int, *,
        resolution: str = "1MP", poll: float = 10.0, max_wait: float = 600.0, out: Callable[[Row], None] = lambda r: None,
        sleep: Callable[[float], None] = time.sleep, now: Callable[[], float] = time.monotonic,
        log: Callable[[str], None] = print) -> list[Row]:
    rows: list[Row] = []
    with factory("global") as reader:
        balance = wait_until_stable(reader.credits, poll=poll, sleep=sleep, max_wait=max_wait, now=now)
        log(f"start balance: {balance:g} credits (stable)")
        for n, (rep, mode, region) in enumerate(product(range(reps), modes, regions), start=1):
            with factory(region) as client:
                started = now()
                size = {} if resolution == "auto" else {"resolution": resolution}
                result = client.generate(PROMPT, mode=mode, aspect_ratio="16:9", **size)
                gen_seconds = round(now() - started, 2)
            after, delay = wait_for_charge(reader.credits, balance, poll=poll, max_wait=max_wait,
                                           sleep=sleep, now=now)
            charged = round(balance - after, 4) if after is not None else None
            later = None
            if result.polling_url:
                try:
                    later = reader.get_result(result.polling_url).get("cost")
                except bfl.BFLError as exc:
                    log(f"    could not read the result again: {exc}")
            size = image_size(result.image_bytes)
            row = Row(
                n=n, time_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                mode=mode, region=region, resolution=resolution, reported_cost=result.cost, settled_cost=result.settled_cost,
                settled_cost_later=later, charged=charged, width=size[0] if size else None,
                height=size[1] if size else None,
                balance_before=balance, balance_after=after, seconds_to_charge=delay,
                generation_seconds=gen_seconds, output_mp=result.output_mp,
                processed_by=result.polling_host, task_id=result.task_id,
            )
            rows.append(row)
            out(row)
            pixels = f"{size[0]}x{size[1]} ({size[0] * size[1] / 1e6:.2f} MP)" if size else "size unknown"
            log(f"{n:>2}. {mode:<7} {region:<6} submit {result.cost} · settled {result.settled_cost}, later {later} · charged "
                f"{'?' if charged is None else f'{charged:g}'} · balance moved after "
                f"{'timeout' if delay is None else f'~{delay:g} s'} · {pixels} · {result.polling_host}")
            if after is None:
                log("    the balance did not move within --max-wait; waiting until it is stable before the next call")
                after = wait_until_stable(reader.credits, poll=poll, sleep=sleep, max_wait=max_wait, now=now)
            balance = after
    return rows


def summary(rows: list[Row]) -> str:
    lines = ["", "mode     region  calls  submit cost   settled (at Ready / later)   charged   image MP   seconds until charge seen (median / max)"]
    for mode, region in sorted({(r.mode, r.region) for r in rows}):
        group = [r for r in rows if r.mode == mode and r.region == region]
        def values(attr: str) -> str:
            return str(sorted({getattr(r, attr) for r in group}, key=lambda v: (v is None, v)))

        delays = [r.seconds_to_charge for r in group if r.seconds_to_charge is not None]
        delay = f"{statistics.median(delays):g} / {max(delays):g}" if delays else "n/a"
        mps = str(sorted({round(r.width * r.height / 1e6, 2) for r in group if r.width and r.height}))
        settled = f"{values('settled_cost')} / {values('settled_cost_later')}"
        lines.append(f"{mode:<8} {region:<7} {len(group):>5}  {values('reported_cost'):<13} "
                     f"{settled:<28} {values('charged'):<9} {mps:<10} {delay}")
    rep = sum(r.reported_cost or 0 for r in rows)
    settled = [r.settled_cost for r in rows if r.settled_cost is not None]
    chg = sum(r.charged or 0 for r in rows)
    settled_text = f"settled {sum(settled):g} ({len(settled)} of {len(rows)} calls returned one)" if settled else "no settled cost returned"
    lines.append(f"\ntotal over {len(rows)} calls: submit {rep:g} credits, {settled_text}, charged {chg:g} credits")
    lines.append(f"poll interval resolution: the delay is when the charge was first seen; the true delay is up to one interval less.")
    lines.append("Cross-check the charged total with the usage export in the BFL dashboard.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--modes", nargs="+", default=["fast", "quality"], choices=["fast", "quality"])
    # FLUX 3.1 is not hosted in the EU, so the client refuses "eu" with the default model.
    p.add_argument("--regions", nargs="+", default=["global", "us"], choices=["eu", "global", "us"])
    p.add_argument("--reps", type=int, default=3)
    p.add_argument("--resolution", default="1MP",
                   help='resolution sent with every call (default 1MP); "auto" sends none, so the API decides')
    p.add_argument("--poll", type=float, default=10.0, help="seconds between balance checks")
    p.add_argument("--max-wait", type=float, default=600.0, help="seconds to wait for each charge")
    p.add_argument("--out", type=Path, default=Path("cost-check"))
    p.add_argument("--yes", action="store_true", help="do not ask before spending")
    a = p.parse_args(argv)

    key = _load_api_key()
    if not key:
        print("No API key: set BFL_API_KEY_FILE (recommended) or BFL_API_KEY.", file=sys.stderr)
        return 2
    calls = len(a.modes) * len(a.regions) * a.reps
    expected = sum(LIST_PRICE[m] for m in a.modes) * len(a.regions) * a.reps
    print(f"{calls} calls ({', '.join(a.modes)} x {', '.join(a.regions)} x {a.reps}, resolution {a.resolution}), "
          f"expected charge about {expected:g} credits (${expected / 100:.2f}).")
    if a.resolution.lower() not in ("1mp", "1k", "auto"):
        print(f"Note: the estimate uses 1 MP prices; resolution {a.resolution} costs more per image "
              "(see https://bfl.ai/pricing).")
    print("Nothing else may use this BFL account during the run: the balance is shared.")
    if not a.yes and input("Start? [y/N] ").strip().lower() != "y":
        return 1

    a.out.mkdir(parents=True, exist_ok=True)
    path = a.out / f"cost_check_{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(Row.__dataclass_fields__))
        writer.writeheader()

        def out(row: Row) -> None:
            writer.writerow(asdict(row))
            f.flush()

        rows = run(lambda region: bfl.BFLClient(key, region=region), a.modes, a.regions, a.reps,
                   resolution=a.resolution, poll=a.poll, max_wait=a.max_wait, out=out)
    print(summary(rows))
    print(f"\nraw results: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
