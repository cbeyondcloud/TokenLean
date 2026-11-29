"""The delegate plugin's worker script against a stub proxy (plugins/delegate/scripts/bulk_read.py)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import bulk_read


class Stub:
    """A one-thread HTTP server that records the request and replies as told. `bodies`, when
    set, is a queue of replies, one per request."""

    def __init__(self):
        self.status, self.body, self.headers = 200, {}, {}
        self.bodies = []
        self.statuses = []
        self.seen = {}
        self.all_seen = []
        self.calls = 0
        stub = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                stub.seen = {"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                             "body": json.loads(raw)}
                stub.all_seen.append(stub.seen)
                stub.calls += 1
                body = stub.bodies.pop(0) if stub.bodies else stub.body
                out = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(stub.statuses.pop(0) if stub.statuses else stub.status)
                for k, v in stub.headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def env(self):
        return {"TOKENLEAN_BASE_URL": f"http://127.0.0.1:{self.server.server_port}/v1",
                "TOKENLEAN_API_KEY": "placeholder-key"}


@pytest.fixture
def stub():
    s = Stub()
    yield s
    s.server.shutdown()
    s.server.server_close()


def ok(answer="- `f` at a.py:2", **extra):
    return {"model": "gpt-4o-mini", "choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 900, "completion_tokens": 12}, **extra}


def test_corpus_numbers_every_line_and_reports_what_it_skipped(tmp_path):
    a = tmp_path / "a.py"
    a.write_text("import os\ndef f():\n    pass\n", encoding="utf-8")
    blob = tmp_path / "b.dat"
    blob.write_bytes(b"\0\0\0")
    corpus, skipped = bulk_read.build_corpus([str(a), str(blob), str(tmp_path / "gone.py"), "x.png"])
    assert f'<file path="{a}" lines="3">' in corpus
    assert "1: import os\n2: def f():\n3:     pass" in corpus
    assert len(skipped) == 3 and "binary" in skipped[0] and "not a text file" in skipped[2]


def test_request_carries_attribution_no_cache_and_a_low_temperature(stub):
    stub.body = ok()
    stub.headers = {"x-tokenlean-cost-usd": "0.000150"}
    res = bulk_read.ask("where is f?", "<file>1: x</file>", {**stub.env, "TOKENLEAN_DELEGATE_RUN_ID": "run-7"})
    seen = stub.seen
    assert seen["path"] == "/v1/chat/completions"          # a trailing /v1 on the base is not doubled
    assert seen["headers"]["authorization"] == "Bearer placeholder-key"
    assert seen["headers"]["x-agentic-agent"] == "bulk-reader"
    assert seen["headers"]["x-agentic-parent-agent"] == "claude-code"
    assert seen["headers"]["x-agentic-run-id"] == "run-7"
    assert seen["headers"]["x-no-cache"] == "true"
    assert seen["headers"]["x-preserve-content"] == "true"
    body = seen["body"]
    assert body["model"] == "gpt-4o-mini" and body["temperature"] == 0.2 and body["stream"] is False
    assert body["messages"][0]["role"] == "system" and "where is f?" in body["messages"][1]["content"]
    assert res == {"answer": "- `f` at a.py:2", "model": "gpt-4o-mini", "prompt_tokens": 900,
                   "completion_tokens": 12, "cost_usd": 0.00015, "attempts": 1}
    assert stub.calls == 1


def test_model_is_configurable_and_cost_falls_back_to_the_body(stub):
    stub.body = ok(_token_opt={"cost_actual_usd": 0.002})
    res = bulk_read.ask("q", "c", {**stub.env, "TOKENLEAN_DELEGATE_MODEL": "some-cheap-model"})
    assert stub.seen["body"]["model"] == "some-cheap-model"
    assert res["cost_usd"] == 0.002


@pytest.mark.parametrize("status,body,expect", [
    (400, {"error": {"message": "This model's maximum context length is 128000 tokens"}}, "too large"),
    (401, {"error": "Invalid proxy API key"}, "rejected the key"),
    (402, {"error": "no provider key"}, "refused the call"),
    (429, {"error": "slow down"}, "rate-limited"),
    (500, {"error": "boom"}, "HTTP 500"),
])
def test_http_failures_become_actionable_messages(stub, status, body, expect):
    stub.status, stub.body = status, body
    with pytest.raises(bulk_read.DelegateError, match=expect):
        bulk_read.ask("q", "c", stub.env)


def test_guardrail_block_empty_answer_and_non_json_are_failures(stub):
    stub.body = {"choices": [{"message": {"content": "blocked"}, "finish_reason": "content_filter"}]}
    with pytest.raises(bulk_read.DelegateError, match="guardrail"):
        bulk_read.ask("q", "c", stub.env)
    stub.body = ok(answer="   ")
    with pytest.raises(bulk_read.DelegateError, match="empty answer 2 times"):
        bulk_read.ask("q", "c", stub.env)
    stub.body = b"<html>gateway</html>"
    with pytest.raises(bulk_read.DelegateError, match="not JSON"):
        bulk_read.ask("q", "c", stub.env)


def test_unreachable_proxy_and_unconfigured_are_failures():
    env = {"TOKENLEAN_BASE_URL": "http://127.0.0.1:9", "TOKENLEAN_API_KEY": "placeholder-key",
           "TOKENLEAN_DELEGATE_TIMEOUT": "2"}
    with pytest.raises(bulk_read.DelegateError, match="could not be reached"):
        bulk_read.ask("q", "c", env)
    with pytest.raises(bulk_read.DelegateError, match="not configured"):
        bulk_read.ask("q", "c", {})


def test_main_prints_only_the_answer_on_stdout_and_the_net_line_on_stderr(stub, tmp_path, monkeypatch, capsys):
    f = tmp_path / "a.py"
    f.write_text("def f():\n    return 1\n" * 300, encoding="utf-8")
    stub.body = ok()
    stub.headers = {"x-tokenlean-cost-usd": "0.000150"}
    for k, v in stub.env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("TOKENLEAN_DELEGATE", raising=False)
    assert bulk_read.main(["--question", "where is f?", str(f)]) == 0
    io = capsys.readouterr()
    assert io.out.strip() == "- `f` at a.py:2"
    assert "worker_cost=$0.000150" in io.err and "kept_out_of_context~" in io.err and "estimate" in io.err


def test_main_exit_codes_tell_the_agent_to_read_directly(stub, tmp_path, monkeypatch, capsys):
    for k, v in stub.env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("TOKENLEAN_DELEGATE", raising=False)
    assert bulk_read.main(["--question", "q", str(tmp_path / "gone.py")]) == 2
    f = tmp_path / "a.py"
    f.write_text("x\n", encoding="utf-8")
    stub.status, stub.body = 429, {"error": "slow"}
    assert bulk_read.main(["--question", "q", str(f)]) == 3
    assert capsys.readouterr().err.count("offset and limit") == 2


def test_an_empty_answer_is_asked_once_more_and_both_attempts_are_counted(stub):
    stub.headers = {"x-tokenlean-cost-usd": "0.000100"}
    stub.bodies = [ok(answer=""), ok()]
    res = bulk_read.ask("q", "c", stub.env)
    assert stub.calls == 2
    assert res["answer"] == "- `f` at a.py:2" and res["attempts"] == 2
    assert res["prompt_tokens"] == 1800 and res["completion_tokens"] == 24
    assert res["cost_usd"] == pytest.approx(0.0002)


def test_an_answer_on_the_first_try_is_not_asked_again(stub):
    stub.bodies = [ok(), ok(answer="second")]
    assert bulk_read.ask("q", "c", stub.env)["answer"] == "- `f` at a.py:2"
    assert stub.calls == 1


@pytest.mark.parametrize("status", [400, 401, 402, 429, 500])
def test_an_http_failure_is_not_retried(stub, status):
    stub.status, stub.body = status, {"error": "x"}
    with pytest.raises(bulk_read.DelegateError):
        bulk_read.ask("q", "c", stub.env)
    assert stub.calls == 1


def test_a_guardrail_block_is_not_retried(stub):
    stub.body = {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]}
    with pytest.raises(bulk_read.DelegateError, match="guardrail"):
        bulk_read.ask("q", "c", stub.env)
    assert stub.calls == 1


def test_main_reports_a_retry_on_stderr(stub, tmp_path, monkeypatch, capsys):
    f = tmp_path / "a.py"
    f.write_text("x\n", encoding="utf-8")
    stub.bodies = [ok(answer=""), ok()]
    for k, v in stub.env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("TOKENLEAN_DELEGATE", raising=False)
    assert bulk_read.main(["--question", "q", str(f)]) == 0
    assert "attempts=2" in capsys.readouterr().err



def test_no_preset_env_sends_no_preset_header_and_the_built_in_instructions(stub):
    stub.body = ok()
    bulk_read.ask("q", "c", stub.env)
    assert "x-preset" not in stub.seen["headers"]
    assert stub.seen["body"]["messages"][0]["role"] == "system"


def test_a_preset_sends_the_header_and_leaves_instructions_to_the_proxy(stub):
    stub.body = ok()
    bulk_read.ask("q", "c", dict(stub.env, TOKENLEAN_DELEGATE_PRESET=" bulk-reader "))
    assert stub.seen["headers"]["x-preset"] == "bulk-reader"
    body = stub.seen["body"]
    assert [m["role"] for m in body["messages"]] == ["user"]
    assert "temperature" not in body
    assert stub.seen["headers"]["x-agentic-agent"] == "bulk-reader"


def test_an_unknown_preset_falls_back_once_to_the_built_in_instructions(stub, capsys):
    stub.statuses = [400]
    stub.bodies = [{"error": {"code": "preset_not_found", "message": "x"}}, ok()]
    res = bulk_read.ask("q", "c", dict(stub.env, TOKENLEAN_DELEGATE_PRESET="gone"))
    assert res["answer"] == "- `f` at a.py:2" and stub.calls == 2
    first, second = stub.all_seen
    assert first["headers"]["x-preset"] == "gone" and "x-preset" not in second["headers"]
    assert second["body"]["messages"][0]["role"] == "system"
    assert "not on the proxy" in capsys.readouterr().err


def test_another_400_with_a_preset_is_not_retried(stub):
    stub.status, stub.body = 400, {"error": {"code": "model_not_configured"}}
    with pytest.raises(bulk_read.DelegateError):
        bulk_read.ask("q", "c", dict(stub.env, TOKENLEAN_DELEGATE_PRESET="p"))
    assert stub.calls == 1
