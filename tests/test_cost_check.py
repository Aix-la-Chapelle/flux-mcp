"""The cost check against a mocked API whose balance shows each charge late."""

from __future__ import annotations

import httpx

from flux_mcp import bfl
from flux_mcp.cost_check import run, summary

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64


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
            return httpx.Response(200, json={"status": "Ready", "result": {"sample": "https://delivery.eu9.bfl.ai/r.jpg"}})
        if path == "/r.jpg":
            return httpx.Response(200, content=JPEG)
        return httpx.Response(404)


def test_measures_reported_vs_charged_and_the_delay():
    api = LateBalanceAPI(lag=3)
    clock = [0.0]
    sleep = lambda s: clock.__setitem__(0, clock[0] + s)
    factory = lambda region: bfl.BFLClient("k", region=region, transport=httpx.MockTransport(api), sleep=lambda _: None)
    rows = run(factory, ["fast", "quality"], ["eu", "global"], 2, poll=10, max_wait=120,
               sleep=sleep, now=lambda: clock[0], log=lambda _: None)
    assert len(rows) == 8
    assert {(r.mode, r.reported_cost, r.charged) for r in rows} == {("fast", 5.5, 0.75), ("quality", 14.0, 1.5)}
    assert all(r.seconds_to_charge == 30 for r in rows)  # third poll at 10 s intervals
    assert [b["mode"] for b in api.bodies[:4]] == ["fast", "fast", "quality", "quality"]  # interleaved
    assert all(b["aspect_ratio"] == "16:9" for b in api.bodies)
    text = summary(rows)
    assert "reported 78 credits, charged 9 credits over 8 calls" in text


def test_timeout_is_reported_not_guessed():
    api = LateBalanceAPI(lag=1000)  # the balance never moves within the wait
    clock = [0.0]
    sleep = lambda s: clock.__setitem__(0, clock[0] + s)
    factory = lambda region: bfl.BFLClient("k", region=region, transport=httpx.MockTransport(api), sleep=lambda _: None)
    rows = run(factory, ["fast"], ["eu"], 1, poll=10, max_wait=30, sleep=sleep, now=lambda: clock[0], log=lambda _: None)
    assert rows[0].charged is None and rows[0].seconds_to_charge is None
