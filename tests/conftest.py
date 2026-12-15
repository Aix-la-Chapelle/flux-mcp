"""Tests must never reach the real BFL API or spend credits."""

import httpx
import pytest


@pytest.fixture(autouse=True)
def no_real_api(monkeypatch):
    # A key loaded in the developer's shell must not leak into tests.
    for name in ("BFL_API_KEY", "BFL_API_KEY_FILE", "BFL_REGION", "BFL_BASE_URL", "FLUX_MCP_MAX_CREDITS",
                 "FLUX_MCP_OUTPUT_DIR", "FLUX_MCP_INPUT_DIRS", "FLUX_MCP_MODEL"):
        monkeypatch.delenv(name, raising=False)

    # Any request that does not go through a test's MockTransport fails loudly.
    def refuse(self, request, *args, **kwargs):
        raise AssertionError(f"test tried to reach the network: {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
