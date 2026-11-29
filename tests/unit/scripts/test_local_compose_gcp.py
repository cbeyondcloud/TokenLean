"""Backlog #190: the local compose must not hand the proxy GCP_PROJECT_ID.

The local proxy has no GCP credentials. A project id makes it treat GCP as configured, so a
GDPR erase tried the tenant's document bucket and answered 503 "incomplete" (failing closed,
correctly), and key lookups tried Secret Manager. GCP deploys set it themselves."""
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
GCP_VARS = ("GCP_PROJECT_ID", "GOOGLE_CLOUD_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS")


def _environment(path):
    compose = yaml.safe_load((REPO / path).read_text(encoding="utf-8"))
    env = compose["services"]["proxy"].get("environment") or {}
    if isinstance(env, list):
        env = dict(item.split("=", 1) if "=" in item else (item, "") for item in env)
    return env


def test_the_local_proxy_gets_no_gcp_project():
    env = _environment("docker-compose.yml")
    assert not [v for v in GCP_VARS if v in env]


def _needs(path):
    # The commercial override and the erase code are in the private repo only; the public
    # checkout (and its CI) has neither.
    if not (REPO / path).exists():
        pytest.skip(f"{path} is not in this checkout (commercial)")


def test_the_commercial_override_adds_none_either():
    _needs("docker-compose.commercial.yml")
    env = _environment("docker-compose.commercial.yml")
    assert not [v for v in GCP_VARS if v in env]


def test_the_proxy_still_reads_it_on_gcp():
    # The fix is in the local config only: the erase keeps failing closed when a project is
    # set without credentials, which on GCP would mean a broken deploy.
    _needs("src/proxy/api/tenant_provisioning.py")
    src = (REPO / "src/proxy/api/tenant_provisioning.py").read_text(encoding="utf-8")
    assert 'os.getenv("GCP_PROJECT_ID")' in src
