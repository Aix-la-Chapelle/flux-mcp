"""End-to-end tests through a real MCP client, with the BFL API mocked."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from mcp import Client

from flux_mcp import bfl
from flux_mcp.server import Service, Settings, create_server

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64


class FakeBFL:
    """Mock of the BFL API: submit, poll (on a regional host), download, credits."""

    def __init__(self, status: str = "Ready", cost: float = 0.75, charge: float | None = None,
                 settled: float | None = None, polling_host: str = "api.eu9.bfl.ai",
                 post_error: Exception | None = None, post_status: int = 200, download_status: int = 200):
        self.status = status
        self.cost = cost  # what the submit response reports
        self.settled = settled  # settled cost in get_result; None = field absent
        self.polling_host = polling_host
        self.post_error = post_error
        self.post_status = post_status
        self.download_status = download_status
        self.charge = cost if charge is None else charge  # what the balance really loses
        self.balance = 123.5
        self.bodies: list[dict] = []
        self.hosts: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.hosts.append(request.url.host)
        path = request.url.path
        if request.method == "POST" and path.startswith("/v1/"):
            self.bodies.append(json.loads(request.content))
            self.balance -= self.charge  # the task is accepted (and charged) before any error below
            if self.post_error is not None:
                raise self.post_error
            if self.post_status != 200:
                return httpx.Response(self.post_status, text="server error")
            return httpx.Response(200, json={
                "id": "t1", "cost": self.cost,
                "polling_url": f"https://{self.polling_host}/v1/get_result?id=t1",
            })
        if path == "/v1/get_result":
            assert request.headers.get("x-key") == "test-key"
            if self.status == "Ready":
                body = {"id": "t1", "status": "Ready", "result": {"sample": "https://delivery.eu9.bfl.ai/r.jpg"}}
                if self.settled is not None:
                    body["cost"] = self.settled
                return httpx.Response(200, json=body)
            return httpx.Response(200, json={"status": self.status, "details": {"Moderation Reasons": ["Sexual"]}})
        if path == "/r.jpg":
            assert "x-key" not in request.headers  # the key never goes to the delivery host
            if self.download_status != 200:
                return httpx.Response(self.download_status, text="expired")
            return httpx.Response(200, content=JPEG)
        if path == "/v1/credits":
            return httpx.Response(200, json={"credits": self.balance})
        return httpx.Response(404)


def make_server(tmp_path: Path, fake: FakeBFL, **settings) -> tuple:
    s = Settings(api_key="test-key", output_dir=tmp_path / "out", **settings)
    factory = lambda **kw: bfl.BFLClient(s.api_key, transport=httpx.MockTransport(fake), sleep=lambda _: None, **kw)
    service = Service(s, client_factory=factory)
    return create_server(service), service


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_lists_four_tools_with_annotations(tmp_path):
    server, _ = make_server(tmp_path, FakeBFL())
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {"generate_image", "edit_image", "check_credits", "list_images"}
    assert tools["check_credits"].annotations.read_only_hint is True
    assert tools["generate_image"].annotations.read_only_hint is False


@pytest.mark.anyio
async def test_generate_saves_image_reports_cost_and_region(tmp_path):
    fake = FakeBFL()
    server, service = make_server(tmp_path, fake, region="eu", model="flux-2-klein-9b")
    async with Client(server) as client:
        result = await client.call_tool("generate_image", {"prompt": "A red bicycle", "aspect_ratio": "16:9"})
    assert not result.is_error
    text, image = result.content
    assert "cost: 0.75 credits from the submit response" in text.text
    assert "processed by api.eu9.bfl.ai" in text.text
    assert image.type == "image" and image.mime_type == "image/jpeg"
    assert fake.hosts[0] == "api.eu.bfl.ai"  # region eu -> EU endpoint
    assert fake.bodies[0] == {"prompt": "A red bicycle", "aspect_ratio": "16:9"}  # no empty params sent
    saved = list((tmp_path / "out").glob("*-a-red-bicycle.jpg"))
    assert len(saved) == 1 and saved[0].read_bytes() == JPEG
    record = json.loads(service.manifest.read_text().splitlines()[0])
    assert record["endpoint"] == "eu" and record["cost"] == 0.75 and record["settled_cost"] is None


@pytest.mark.anyio
async def test_budget_stops_further_generation(tmp_path):
    fake = FakeBFL(cost=1.5)
    server, _ = make_server(tmp_path, fake, max_credits=1.0)
    async with Client(server) as client:
        first = await client.call_tool("generate_image", {"prompt": "one"})
        second = await client.call_tool("generate_image", {"prompt": "two"})
    assert not first.is_error
    assert second.is_error and "Session budget reached" in second.content[0].text
    assert len(fake.bodies) == 1  # the second request never reached the API


@pytest.mark.anyio
async def test_moderation_becomes_actionable_message(tmp_path):
    server, _ = make_server(tmp_path, FakeBFL(status="Request Moderated"))
    async with Client(server) as client:
        result = await client.call_tool("generate_image", {"prompt": "something"})
    assert result.is_error
    message = result.content[0].text
    assert "content moderation" in message and "rephrased prompt" in message


@pytest.mark.anyio
async def test_edit_refuses_files_outside_allowed_folders(tmp_path):
    secret = tmp_path / "secret.jpg"
    secret.write_bytes(JPEG)
    fake = FakeBFL()
    server, _ = make_server(tmp_path, fake)
    async with Client(server) as client:
        result = await client.call_tool("edit_image", {"prompt": "make it blue", "image": str(secret)})
    assert result.is_error and "outside the allowed folders" in result.content[0].text
    assert fake.bodies == []  # nothing was uploaded


@pytest.mark.anyio
async def test_edit_accepts_files_in_allowed_folder(tmp_path):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    photo = inputs / "photo.jpg"
    photo.write_bytes(JPEG)
    fake = FakeBFL()
    server, _ = make_server(tmp_path, fake, input_dirs=[inputs])
    async with Client(server) as client:
        result = await client.call_tool("edit_image", {"prompt": "make it blue", "image": str(photo), "return_preview": False})
    assert not result.is_error and len(result.content) == 1
    assert fake.bodies[0]["images"]  # the image was sent as input


@pytest.mark.anyio
async def test_check_credits_and_list_images(tmp_path):
    server, _ = make_server(tmp_path, FakeBFL(), max_credits=10)
    async with Client(server) as client:
        await client.call_tool("generate_image", {"prompt": "a lamp"})
        credits = await client.call_tool("check_credits", {})
        listing = await client.call_tool("list_images", {})
    assert "122.75 credits left" in credits.content[0].text  # 123.5 minus the 0.75 image
    assert "0.75 charged so far" in credits.content[0].text
    assert "budget counts 0.75 of 10" in credits.content[0].text
    assert "generate_image" in listing.content[0].text and "a-lamp" in listing.content[0].text


@pytest.mark.anyio
async def test_missing_api_key_is_explained(tmp_path):
    s = Settings(api_key=None, output_dir=tmp_path / "out")
    server = create_server(Service(s))
    async with Client(server) as client:
        result = await client.call_tool("generate_image", {"prompt": "x"})
    assert result.is_error and "BFL_API_KEY" in result.content[0].text


@pytest.mark.anyio
async def test_parallel_calls_overshoot_budget_by_at_most_one_image(tmp_path):
    import anyio

    fake = FakeBFL(cost=1.5)
    server, service = make_server(tmp_path, fake, max_credits=1.0)
    async with Client(server) as client:
        async with anyio.create_task_group() as tg:
            for i in range(4):
                tg.start_soon(client.call_tool, "generate_image", {"prompt": f"p{i}"})
    assert len(fake.bodies) == 1 and service.spent == 1.5


def test_key_file_is_used_and_beats_env(tmp_path, monkeypatch):
    key = tmp_path / "bfl.key"
    key.write_text("key-from-file\n")
    key.chmod(0o600)
    monkeypatch.setenv("BFL_API_KEY", "key-from-env")
    monkeypatch.setenv("BFL_API_KEY_FILE", str(key))
    assert Settings.from_env().api_key == "key-from-file"


def test_key_file_readable_by_others_is_refused(tmp_path, monkeypatch, caplog):
    key = tmp_path / "bfl.key"
    key.write_text("secret")
    key.chmod(0o644)
    monkeypatch.setenv("BFL_API_KEY_FILE", str(key))
    assert Settings.from_env().api_key is None
    assert "chmod 600" in caplog.text and "secret" not in caplog.text


def test_missing_key_file_and_env_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("BFL_API_KEY_FILE", str(tmp_path / "nope.key"))
    assert Settings.from_env().api_key is None
    monkeypatch.delenv("BFL_API_KEY_FILE")
    monkeypatch.setenv("BFL_API_KEY", "key-from-env")
    assert Settings.from_env().api_key == "key-from-env"


# -- added after the first live demo in a real MCP client ----------------------------------


class LaggingBFL(FakeBFL):
    """Like the live API: the balance shows a charge only on the next read."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.pending = 0.0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/credits":
            shown = self.balance + self.pending  # charges still in flight are not visible yet
            self.pending = 0.0
            return httpx.Response(200, json={"credits": shown})
        if request.method == "POST":
            self.pending += self.charge
        return super().__call__(request)


@pytest.mark.anyio
async def test_check_credits_shows_reported_and_charged(tmp_path):
    # Seen live: the API reported 5.5 credits per fast image, the balance lost 0.75.
    fake = FakeBFL(cost=5.5, charge=0.75)
    server, service = make_server(tmp_path, fake, max_credits=30)
    async with Client(server) as client:
        made = await client.call_tool("generate_image", {"prompt": "van"})
        await client.call_tool("generate_image", {"prompt": "van again"})
        credits = await client.call_tool("check_credits", {})
    assert "5.5 credits from the submit response (no settled cost returned)" in made.content[0].text
    text = credits.content[0].text
    assert "11 credits per task" in text and "1.5 charged so far" in text
    assert "budget counts 11 of 30" in text  # the larger total


@pytest.mark.anyio
async def test_lagging_balance_is_not_read_as_free(tmp_path):
    # Right after a call the balance has not moved yet: that must not count as "nothing charged".
    fake = LaggingBFL(cost=5.5, charge=0.75)
    server, service = make_server(tmp_path, fake)
    async with Client(server) as client:
        await client.call_tool("generate_image", {"prompt": "van"})
        early = await client.call_tool("check_credits", {})
        later = await client.call_tool("check_credits", {})
    assert "no charge visible in the balance yet" in early.content[0].text
    assert "0.75 charged so far" in later.content[0].text
    assert service.counted() == 5.5  # the reported cost still counts while the balance lags


@pytest.mark.anyio
async def test_budget_catches_charges_higher_than_reported(tmp_path):
    # If the API ever under-reported, the balance would still stop the session.
    fake = FakeBFL(cost=0.5, charge=2.0)
    server, _ = make_server(tmp_path, fake, max_credits=1.5)
    async with Client(server) as client:
        first = await client.call_tool("generate_image", {"prompt": "one"})
        second = await client.call_tool("generate_image", {"prompt": "two"})
    assert not first.is_error
    assert second.is_error and "Session budget reached: 2 of 1.5" in second.content[0].text
    assert len(fake.bodies) == 1  # reported spend was only 0.5, the balance stopped it


@pytest.mark.anyio
async def test_default_mode_applies_only_to_default_model(tmp_path):
    fake = FakeBFL()
    server, _ = make_server(tmp_path, fake, mode="fast")
    async with Client(server) as client:
        await client.call_tool("generate_image", {"prompt": "a"})
        await client.call_tool("generate_image", {"prompt": "b", "mode": "quality"})
        await client.call_tool("generate_image", {"prompt": "c", "model": "flux-2-klein-9b"})
    assert fake.bodies[0]["mode"] == "fast"
    assert fake.bodies[1]["mode"] == "quality"  # an explicit choice wins
    assert "mode" not in fake.bodies[2]  # other models may reject the parameter


@pytest.mark.anyio
async def test_default_resolution_applies_only_when_size_not_set(tmp_path):
    fake = FakeBFL()
    server, _ = make_server(tmp_path, fake, resolution="1MP")
    async with Client(server) as client:
        await client.call_tool("generate_image", {"prompt": "a"})
        await client.call_tool("generate_image", {"prompt": "b", "resolution": "4MP"})
        await client.call_tool("generate_image", {"prompt": "c", "width": 512, "height": 512})
        await client.call_tool("generate_image", {"prompt": "d", "model": "flux-2-klein-9b"})
    assert fake.bodies[0]["resolution"] == "1MP"
    assert fake.bodies[1]["resolution"] == "4MP"  # an explicit choice wins
    assert "resolution" not in fake.bodies[2]  # explicit width/height
    assert "resolution" not in fake.bodies[3]  # other models


def test_mode_setting_from_env(monkeypatch):
    assert Settings.from_env().mode == "fast"
    monkeypatch.setenv("FLUX_MCP_MODE", "none")
    assert Settings.from_env().mode is None
    monkeypatch.setenv("FLUX_MCP_MODE", "quality")
    assert Settings.from_env().mode == "quality"
    assert Settings.from_env().resolution == "1MP"
    monkeypatch.setenv("FLUX_MCP_RESOLUTION", "auto")
    assert Settings.from_env().resolution is None
    monkeypatch.setenv("FLUX_MCP_MODE", "turbo")
    with pytest.raises(ValueError):
        Settings.from_env()


@pytest.mark.anyio
async def test_paths_shown_without_home_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    outside = tmp_path / "private" / "van.jpg"
    outside.parent.mkdir()
    outside.write_bytes(JPEG)
    server, _ = make_server(tmp_path, FakeBFL())
    async with Client(server) as client:
        made = await client.call_tool("generate_image", {"prompt": "van"})
        refused = await client.call_tool("edit_image", {"prompt": "blue", "image": str(outside)})
        listed = await client.call_tool("list_images", {})
    for text in (made.content[0].text, refused.content[0].text, listed.content[0].text):
        assert str(tmp_path) not in text
    assert made.content[0].text.startswith("Saved ~/out/")
    assert "~/private/van.jpg" in refused.content[0].text


# -- added after an independent review of 0.2.1 ---------------------------------------------


@pytest.mark.anyio
async def test_settled_cost_is_preferred_and_shown(tmp_path):
    # get_result documents a settled cost; when present, the budget uses it.
    fake = FakeBFL(cost=5.5, charge=0.75, settled=0.75)
    server, service = make_server(tmp_path, fake, max_credits=30)
    async with Client(server) as client:
        made = await client.call_tool("generate_image", {"prompt": "van"})
        credits = await client.call_tool("check_credits", {})
    assert "0.75 credits settled (the submit response said 5.5)" in made.content[0].text
    assert service.spent == 0.75 and service.reported == 5.5
    assert "budget counts 0.75 of 30" in credits.content[0].text
    record = json.loads(service.manifest.read_text().splitlines()[0])
    assert record["cost"] == 5.5 and record["settled_cost"] == 0.75


@pytest.mark.anyio
async def test_eu_refused_for_model_not_hosted_in_eu(tmp_path):
    fake = FakeBFL()
    server, _ = make_server(tmp_path, fake, region="eu")  # default model is flux-3.1-image
    async with Client(server) as client:
        result = await client.call_tool("generate_image", {"prompt": "van"})
    assert result.is_error and "not yet hosted in EU/EEA" in result.content[0].text
    assert fake.bodies == [] and fake.hosts == []  # nothing sent, not even a balance read


@pytest.mark.anyio
async def test_post_read_timeout_is_not_retried_and_blocks_the_session(tmp_path):
    # The task may have been accepted before the timeout: a retry could charge twice.
    fake = FakeBFL(post_error=httpx.ReadTimeout("read timed out"))
    server, _ = make_server(tmp_path, fake)
    async with Client(server) as client:
        first = await client.call_tool("generate_image", {"prompt": "one"})
        second = await client.call_tool("generate_image", {"prompt": "two"})
    assert first.is_error and "may have been created and charged" in first.content[0].text
    assert second.is_error and "spend is unknown" in second.content[0].text
    assert len(fake.bodies) == 1  # one POST, no retry, and nothing after it


@pytest.mark.anyio
async def test_post_server_error_is_not_retried(tmp_path):
    fake = FakeBFL(post_status=502)
    server, _ = make_server(tmp_path, fake)
    async with Client(server) as client:
        result = await client.call_tool("generate_image", {"prompt": "one"})
    assert result.is_error and "may have been created and charged" in result.content[0].text
    assert len(fake.bodies) == 1


def test_post_connect_error_is_retried():
    # A connection that was never made cannot have created a task: safe to retry.
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            calls.append(1)
            if len(calls) == 1:
                raise httpx.ConnectError("refused")
            return httpx.Response(200, json={"id": "t1", "cost": 1, "polling_url": "https://api.bfl.ai/v1/get_result?id=t1"})
        return httpx.Response(404)

    client = bfl.BFLClient("k", transport=httpx.MockTransport(handler), sleep=lambda _: None)
    assert client.submit("x")["id"] == "t1" and len(calls) == 2


@pytest.mark.anyio
async def test_failure_after_submit_still_counts_against_budget(tmp_path):
    # The review reproduced six paid submits through a 1-credit budget when downloads failed.
    fake = FakeBFL(cost=1.5, download_status=403)
    server, service = make_server(tmp_path, fake, max_credits=1.0)
    async with Client(server) as client:
        first = await client.call_tool("generate_image", {"prompt": "one"})
        second = await client.call_tool("generate_image", {"prompt": "two"})
    assert first.is_error and second.is_error
    assert "Session budget reached" in second.content[0].text
    assert len(fake.bodies) == 1 and service.spent == 1.5


@pytest.mark.anyio
async def test_key_is_not_sent_to_a_non_bfl_polling_host(tmp_path):
    fake = FakeBFL(polling_host="attacker.example")
    server, service = make_server(tmp_path, fake)
    async with Client(server) as client:
        result = await client.call_tool("generate_image", {"prompt": "one"})
    assert result.is_error and "not a BFL host" in result.content[0].text
    assert "attacker.example" not in fake.hosts
    assert service.spent == 0.75  # submitted, so still counted


@pytest.mark.anyio
async def test_no_card_generated_is_a_final_status(tmp_path):
    fake = FakeBFL(status="No Card Generated")
    server, _ = make_server(tmp_path, fake)
    async with Client(server) as client:
        result = await client.call_tool("generate_image", {"prompt": "one"})
    assert result.is_error and "No Card Generated" in result.content[0].text
    assert fake.hosts.count("api.eu9.bfl.ai") == 1  # polled once, not until the timeout


@pytest.mark.anyio
async def test_http_image_urls_are_refused(tmp_path):
    fake = FakeBFL()
    server, _ = make_server(tmp_path, fake)
    async with Client(server) as client:
        result = await client.call_tool("edit_image", {"prompt": "blue", "image": "http://example.com/a.jpg"})
    assert result.is_error and "Only https URLs" in result.content[0].text
    assert fake.bodies == []


@pytest.mark.anyio
async def test_path_escape_is_refused(tmp_path):
    secret = tmp_path / "secret.jpg"
    secret.write_bytes(JPEG)
    (tmp_path / "out").mkdir()
    sneaky = str(tmp_path / "out" / ".." / "secret.jpg")
    link = tmp_path / "out" / "link.jpg"
    link.symlink_to(secret)
    fake = FakeBFL()
    server, _ = make_server(tmp_path, fake)
    async with Client(server) as client:
        dotdot = await client.call_tool("edit_image", {"prompt": "blue", "image": sneaky})
        symlink = await client.call_tool("edit_image", {"prompt": "blue", "image": str(link)})
    assert dotdot.is_error and symlink.is_error
    assert fake.bodies == []


@pytest.mark.anyio
async def test_unreadable_manifest_line_does_not_break_the_list(tmp_path):
    server, service = make_server(tmp_path, FakeBFL())
    async with Client(server) as client:
        await client.call_tool("generate_image", {"prompt": "a lamp"})
        with service.manifest.open("a") as f:
            f.write("{not json\n")
        listing = await client.call_tool("list_images", {})
    text = listing.content[0].text
    assert "unreadable manifest line skipped" in text and "a-lamp" in text


# -- added after a second independent review ------------------------------------------------


@pytest.mark.anyio
async def test_large_or_unknown_sizes_are_refused_before_any_request(tmp_path):
    fake = FakeBFL()
    server, _ = make_server(tmp_path, fake, max_mp=4.2)
    async with Client(server) as client:
        big = await client.call_tool("generate_image", {"prompt": "a", "resolution": "4k"})
        auto = await client.call_tool("generate_image", {"prompt": "b", "resolution": "auto"})
        wide = await client.call_tool("generate_image", {"prompt": "c", "width": 3000, "height": 3000})
        ok = await client.call_tool("generate_image", {"prompt": "d", "resolution": "2MP"})
    for result in (big, auto, wide):
        assert result.is_error and "FLUX_MCP_MAX_MP" in result.content[0].text
    assert not ok.is_error
    assert len(fake.bodies) == 1  # only the 2MP request was sent


def test_requested_mp():
    from flux_mcp.server import requested_mp
    assert requested_mp({"resolution": "1MP"}) == 1
    assert requested_mp({"resolution": "2k"}) == 4.19
    assert requested_mp({"resolution": "auto"}) == 16.78  # unknown size counts as 4K
    assert requested_mp({"width": 1024, "height": 768}) == 1024 * 768 / 1e6
    assert requested_mp({}) is None


@pytest.mark.anyio
async def test_cost_is_counted_even_if_saving_the_file_fails(tmp_path, monkeypatch):
    fake = FakeBFL(cost=1.5)
    server, service = make_server(tmp_path, fake)
    real_write = Path.write_bytes

    def failing_write(self, data):
        if self.suffix == ".jpg":
            raise OSError("disk full")
        return real_write(self, data)

    monkeypatch.setattr(Path, "write_bytes", failing_write)
    async with Client(server) as client:
        result = await client.call_tool("generate_image", {"prompt": "one"})
    assert result.is_error
    assert service.spent == 1.5  # paid for, so counted


@pytest.mark.anyio
async def test_a_top_up_does_not_hide_earlier_charges(tmp_path):
    fake = FakeBFL(cost=0.75)
    server, service = make_server(tmp_path, fake)
    async with Client(server) as client:
        await client.call_tool("generate_image", {"prompt": "one"})
        await client.call_tool("check_credits", {})  # sees the 0.75 drop
        fake.balance += 100  # the user tops up
        credits = await client.call_tool("check_credits", {})
    assert "0.75 charged so far" in credits.content[0].text
    assert service.charged() == 0.75


@pytest.mark.anyio
async def test_redirect_on_download_is_an_error_not_an_image(tmp_path):
    fake = FakeBFL(cost=0.75, download_status=302)
    server, service = make_server(tmp_path, fake)
    async with Client(server) as client:
        result = await client.call_tool("generate_image", {"prompt": "one"})
    assert result.is_error and "redirect" in result.content[0].text
    assert service.spent == 0.75 and not list((tmp_path / "out").glob("*.bin"))


def test_base_url_must_be_a_bfl_host_over_https():
    with pytest.raises(ValueError):
        bfl.BFLClient("k", base_url="https://attacker.example")
    with pytest.raises(ValueError):
        bfl.BFLClient("k", base_url="http://api.bfl.ai")


def test_eu_refusal_cannot_be_bypassed_with_a_base_url(monkeypatch):
    monkeypatch.setenv("BFL_BASE_URL", "https://api.eu.bfl.ai")
    with pytest.raises(bfl.RegionError):
        bfl.BFLClient("k")  # default model flux-3.1-image
    assert bfl.BFLClient("k", model="flux-2-klein-9b").base_url == "https://api.eu.bfl.ai"
