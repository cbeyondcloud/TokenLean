"""Backlog #251: a test run must not reach the developer's real cloud project."""
import os

import pytest

_LOADED = ("GCP_PROJECT_ID", "CONFIG_GCS_BUCKET", "LLM_KEY_OPENAI")


@pytest.fixture(scope="module")
def settings_loaded_before_the_test():
    """What an import that reads .env leaves behind (set before each test's own fixtures)."""
    with pytest.MonkeyPatch.context() as mp:
        for name in _LOADED:
            mp.setenv(name, "from-the-developers-env-file")
        yield


def test_a_test_does_not_see_cloud_settings_loaded_earlier(settings_loaded_before_the_test):
    assert [n for n in _LOADED if n in os.environ] == []


def test_the_real_storage_client_refuses():
    storage = pytest.importorskip("google.cloud.storage")
    from google.cloud import storage as as_the_proxy_imports_it

    for client in (storage.Client, as_the_proxy_imports_it.Client):
        with pytest.raises(RuntimeError, match="real Cloud Storage"):
            client(project="any")
