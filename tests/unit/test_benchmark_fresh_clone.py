"""A fresh clone must be able to run the benchmark from its README alone (#242, #243)."""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "examples" / "benchmark"
sys.path.insert(0, str(BENCH))

import fill_logins  # noqa: E402


def _values(path):
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines()
                if "=" in line and not line.startswith("#"))


def test_covers_every_login_compose_requires():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    required = set(re.findall(r"\$\{([A-Z_]+):\?", compose))
    # DB_PASSWORD only warns in compose, but Postgres never gets healthy without it.
    assert required | {"DB_PASSWORD"} <= set(fill_logins.LOGINS)


def test_a_copy_of_the_template_gets_every_login(tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_bytes((ROOT / ".env.template").read_bytes())
    made = fill_logins.fill(env, environ={})
    assert made == list(fill_logins.LOGINS)
    values = _values(env)
    assert all(len(values[n]) == 48 for n in fill_logins.LOGINS)
    assert fill_logins.fill(env, environ={}) == []          # a second run changes nothing


def test_a_key_only_env_keeps_the_key_and_appends(tmp_path):
    env = tmp_path / ".env"
    env.write_bytes(b"\xef\xbb\xbfLLM_KEY_OPENAI=sk-test")        # BOM, no final newline
    fill_logins.fill(env, environ={})
    assert _values(env)["LLM_KEY_OPENAI"] == "sk-test"
    assert set(fill_logins.LOGINS) <= set(_values(env))


@pytest.mark.parametrize("line", ["DB_PASSWORD=mine", "export DB_PASSWORD='mine'"])
def test_a_set_value_is_kept(tmp_path, line):
    env = tmp_path / ".env"
    env.write_text(line + "\n", encoding="utf-8")
    assert "DB_PASSWORD" not in fill_logins.fill(env, environ={})
    assert env.read_text(encoding="utf-8").startswith(line + "\n")


def test_a_value_from_the_environment_is_not_overridden(tmp_path):
    env = tmp_path / ".env"
    env.write_text("DB_PASSWORD=\r\n", encoding="utf-8", newline="")
    assert "DB_PASSWORD" not in fill_logins.fill(env, environ={"DB_PASSWORD": "from-shell"})
    assert b"DB_PASSWORD=\r\n" in env.read_bytes()


def test_values_are_never_printed(tmp_path, capsys, monkeypatch):
    for name in fill_logins.LOGINS:
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    fill_logins.main([str(env)])
    out = capsys.readouterr().out
    assert all(v not in out for v in _values(env).values())


@pytest.mark.parametrize("launcher", ["run.ps1", "run.sh"])
def test_the_launcher_fills_logins_before_compose_and_previews_without_docker(launcher):
    text = (BENCH / launcher).read_text(encoding="utf-8")
    preview = text.index("# A cost preview sends nothing")
    fill = text.index("examples/benchmark/fill_logins.py .env")
    first_up = re.search(r"docker compose \S+(?: \S+)? up -d", text).start()
    assert preview < fill < first_up
    # the preview leaves before a proxy key is made or the config is touched
    assert preview < text.index("showcase.py add-admin-key") < first_up
    assert preview < text.index("pin_config.py --operator-config")
    docker_check = text.index("Docker daemon not running")
    guard = "if (-not $dryRun) {" if launcher == "run.ps1" else 'if [ "$DRY_RUN" = 0 ]; then'
    assert 0 <= text.rfind(guard, 0, docker_check)


@pytest.mark.parametrize("launcher", ["run.sh", "run.ps1"])
def test_the_launcher_waits_for_the_compression_sidecar_before_the_run(launcher):
    """#246: the sidecar's /health answers only after its model has loaded."""
    text = (BENCH / launcher).read_text(encoding="utf-8")
    wait = text.index("localhost:8080/health")
    assert text.index("localhost:4000/health") < wait
    assert "docker compose logs llmlingua" in text
    app = (ROOT / "src" / "llmlingua-sidecar" / "app.py").read_text(encoding="utf-8")
    assert "lifespan=_lifespan" in app and "await asyncio.to_thread(_get_compressor)" in app
