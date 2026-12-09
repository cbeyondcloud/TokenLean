"""#250 leftovers: the sidecar's load settings reach the container on every deploy path,
and the proxy's log tells overload ("busy") from an outage."""
import asyncio
import logging
import re
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src" / "proxy"))

from middleware import g01_compression as g01  # noqa: E402

SIDECAR = (ROOT / "src" / "llmlingua-sidecar" / "app.py").read_text(encoding="utf-8")


def _sidecar_default(name: str) -> str:
    return re.search(rf'getenv\("{name}",\s*"([^"]+)"\)', SIDECAR).group(1)


@pytest.mark.parametrize("name", ["LLMLINGUA_CONCURRENCY", "LLMLINGUA_MAX_WAIT_SECONDS"])
def test_compose_and_gcp_deploy_pass_the_setting_with_the_sidecars_own_default(name):
    default = _sidecar_default(name)
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    deploy = (ROOT / "scripts" / "gcp" / "gcp-deploy.sh").read_text(encoding="utf-8")
    assert f"{name}: ${{{name}:-{default}}}" in compose
    assert f"{name}=${{{name}:-{default}}}" in deploy


class _Client:
    """An httpx client stand-in whose post answers with a fixed response."""

    def __init__(self, response):
        self._response = response

    def __call__(self, *a, **k):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):
        return self._response


def _call(monkeypatch, response):
    monkeypatch.setattr(g01.httpx, "AsyncClient", _Client(response))
    import ml_models
    monkeypatch.setattr(ml_models, "cloud_run_auth_headers", lambda url: {})
    return asyncio.run(g01._call_llmlingua("http://sidecar/compress", "text", 0.5))


def _response(status, body):
    return httpx.Response(status, text=body, request=httpx.Request("POST", "http://sidecar"))


def test_a_busy_refusal_is_named_as_overload(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING):
        out = _call(monkeypatch, _response(503, '{"detail":"busy: no compression slot in time"}'))
    assert out is None
    assert "sidecar busy" in caplog.text
    assert "unavailable" not in caplog.text


@pytest.mark.parametrize("status,body", [(503, "model not loaded"), (500, "busy"), (502, "")])
def test_any_other_failure_is_still_unavailable(monkeypatch, caplog, status, body):
    with caplog.at_level(logging.WARNING):
        out = _call(monkeypatch, _response(status, body))
    assert out is None
    assert "sidecar unavailable" in caplog.text
    assert "sidecar busy" not in caplog.text
