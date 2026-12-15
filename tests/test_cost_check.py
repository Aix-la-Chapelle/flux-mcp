"""The cost check against a mocked API whose balance shows each charge late."""

from __future__ import annotations

import httpx

from flux_mcp import bfl
from flux_mcp.cost_check import run, summary

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + (1344).to_bytes(4, "big") + (768).to_bytes(4, "big") + b"\x08\x02\x00\x00\x00"


class LateBalanceAPI:
    """Reports 5.5 (fast) or 14 (quality), charges 0.75 or 1.5, shows it after `lag` balance reads."""

    REPORTED = {"fast": 5.5, "quality": 14.0}
    CHARGED = {"fast": 0.75, "quality": 1.5}

    def __init__(self, lag: int = 3):
        self.balance = 100.0
        self.lag = lag
        self.pending: list[list] = []  # [reads left, amount]
        self.bodies: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/credits":
            for p in self.pending:
                p[0] -= 1
            self.balance -= sum(a for left, a in self.pending if left <= 0)
            self.pending = [p for p in self.pending if p[0] > 0]
            return httpx.Response(200, json={"credits": self.balance})
        if request.method == "POST":
            import json
            body = json.loads(request.content)
            self.bodies.append(body)
            self.pending.append([self.lag, self.CHARGED[body["mode"]]])
            return httpx.Response(200, json={"id": f"t{len(self.bodies)}", "cost": self.REPORTED[body["mode"]],
                                             "polling_url": "https://api.eu9.bfl.ai/v1/get_result?id=x"})
        if path == "/v1/get_result":
            return httpx.Response(200, json={"id": "x", "status": "Ready", "cost": 0.75 if self.bodies[-1]["mode"] == "fast" else 1.5,
                                             "result": {"sample": "https://delivery.eu9.bfl.ai/r.jpg"}})
        if path == "/r.jpg":
            return httpx.Response(200, content=PNG)
        return httpx.Response(404)


def test_measures_reported_vs_charged_and_the_delay():
    api = LateBalanceAPI(lag=3)
    clock = [0.0]
    sleep = lambda s: clock.__setitem__(0, clock[0] + s)
    factory = lambda region: bfl.BFLClient("k", region=region, transport=httpx.MockTransport(api), sleep=lambda _: None)
    rows = run(factory, ["fast", "quality"], ["global", "us"], 2, poll=10, max_wait=120,
               sleep=sleep, now=lambda: clock[0], log=lambda _: None)
    assert len(rows) == 8
    assert {(r.mode, r.reported_cost, r.settled_cost, r.charged) for r in rows} == {
        ("fast", 5.5, 0.75, 0.75), ("quality", 14.0, 1.5, 1.5)}
    assert all(r.seconds_to_charge == 30 for r in rows)  # third poll at 10 s intervals
    assert all((r.width, r.height) == (1344, 768) for r in rows)  # measured from the image
    assert all(r.settled_cost_later == r.settled_cost for r in rows)  # read again after the charge
    assert [b["mode"] for b in api.bodies[:4]] == ["fast", "fast", "quality", "quality"]  # interleaved
    assert all(b["aspect_ratio"] == "16:9" and b["resolution"] == "1MP" for b in api.bodies)
    text = summary(rows)
    assert "total over 8 calls: submit 78 credits, settled 9 (8 of 8 calls returned one), charged 9 credits" in text


def test_timeout_is_reported_not_guessed():
    api = LateBalanceAPI(lag=1000)  # the balance never moves within the wait
    clock = [0.0]
    sleep = lambda s: clock.__setitem__(0, clock[0] + s)
    factory = lambda region: bfl.BFLClient("k", region=region, transport=httpx.MockTransport(api), sleep=lambda _: None)
    rows = run(factory, ["fast"], ["global"], 1, poll=10, max_wait=30, sleep=sleep, now=lambda: clock[0], log=lambda _: None)
    assert rows[0].charged is None and rows[0].seconds_to_charge is None


def test_auto_resolution_sends_no_resolution():
    api = LateBalanceAPI(lag=1)
    clock = [0.0]
    sleep = lambda s: clock.__setitem__(0, clock[0] + s)
    factory = lambda region: bfl.BFLClient("k", region=region, transport=httpx.MockTransport(api), sleep=lambda _: None)
    rows = run(factory, ["fast"], ["global"], 1, resolution="auto", poll=10, max_wait=60,
               sleep=sleep, now=lambda: clock[0], log=lambda _: None)
    assert "resolution" not in api.bodies[0] and rows[0].resolution == "auto"


def test_image_size_reads_jpeg_and_png():
    from flux_mcp.cost_check import image_size
    import io
    from PIL import Image
    for fmt in ("JPEG", "PNG"):
        buf = io.BytesIO()
        Image.new("RGB", (1333, 750)).save(buf, format=fmt)
        assert image_size(buf.getvalue()) == (1333, 750)
    assert image_size(b"not an image") is None


def test_without_settled_cost_the_row_says_none():
    # What the live API did in all 8 checked calls: no settled cost at Ready or later.
    class NoSettled(LateBalanceAPI):
        def __call__(self, request):
            resp = super().__call__(request)
            if request.url.path == "/v1/get_result":
                body = resp.json()
                body.pop("cost", None)
                return httpx.Response(200, json=body)
            return resp

    api = NoSettled(lag=1)
    clock = [0.0]
    sleep = lambda s: clock.__setitem__(0, clock[0] + s)
    factory = lambda region: bfl.BFLClient("k", region=region, transport=httpx.MockTransport(api), sleep=lambda _: None)
    rows = run(factory, ["fast"], ["global"], 1, poll=10, max_wait=60, sleep=sleep, now=lambda: clock[0], log=lambda _: None)
    assert rows[0].settled_cost is None and rows[0].settled_cost_later is None and rows[0].charged == 0.75
    assert "no settled cost returned" in summary(rows)


def test_a_balance_that_never_settles_stops_the_measurement():
    import pytest
    from flux_mcp.cost_check import wait_until_stable
    values = iter(range(1000, 0, -1))  # keeps moving: something else is spending
    clock = [0.0]
    with pytest.raises(RuntimeError, match="did not settle"):
        wait_until_stable(lambda: float(next(values)), poll=10, max_wait=60,
                          sleep=lambda s: clock.__setitem__(0, clock[0] + s), now=lambda: clock[0])
