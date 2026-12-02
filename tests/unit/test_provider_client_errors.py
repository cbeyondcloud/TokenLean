"""A request the provider refuses because of what the CALLER sent is answered with the
provider's 400, not the proxy's 502.

A 502 says the upstream is broken, so a caller (or its retry logic) treats a prompt that is
simply too long as an outage. The provider's refusal says exactly what is wrong. Only a
prompt over the model's window and a content-policy refusal are passed on: litellm raises the
same error class for operator faults, whose text is not the caller's business.
"""
from unittest.mock import AsyncMock, patch

import litellm
import pytest

import main

_HEADERS = {"Authorization": "Bearer test-key"}
_BODY = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "Summarise this."}]}
_TOO_LONG = (
    "litellm.ContextWindowExceededError: ContextWindowExceededError: OpenAIException - "
    "Error code: 400 - {'error': {'message': \"This model's maximum context length is "
    "128000 tokens. However, your messages resulted in 130114 tokens. Please reduce the "
    "length of the messages.\", 'type': 'invalid_request_error', 'param': 'messages', "
    "'code': 'context_length_exceeded'}}")
_OPENROUTER_TOO_LONG = (
    "litellm.BadRequestError: OpenrouterException - {\"error\":{\"message\":\"This "
    "endpoint's maximum context length is 128000 tokens. However, you requested about "
    "140013 tokens.\",\"code\":400}}")
_POLICY = (
    "litellm.ContentPolicyViolationError: AzureException - {'error': {'message': "
    "'The response was filtered due to the prompt triggering content management policy.', "
    "'code': 'content_filter'}}")
_BILLING = (
    "litellm.BadRequestError: AnthropicException - {\"type\":\"error\",\"error\":{\"type\":"
    "\"invalid_request_error\",\"message\":\"Your credit balance is too low to access the "
    "Anthropic API.\"}}")
_VERTEX_OFF = (
    "litellm.BadRequestError: VertexAIException - {'error': {'code': 403, 'message': "
    "'Generative Language API has not been used in project 123456789012 before or it is "
    "disabled. Enable it by visiting https://console.developers.google.com/apis/api/x'}}")
_REJECTED = (
    "litellm.BadRequestError: OpenAIException - Error code: 400 - {'error': {'message': "
    "\"Invalid value for 'temperature'.\", 'type': 'invalid_request_error', "
    "'param': 'temperature', 'code': None}}")


def _error(cls, message):
    return cls(message=message, model="gpt-4o-mini", llm_provider="openai")


def _context_error(message=_TOO_LONG):
    return _error(litellm.exceptions.ContextWindowExceededError, message)


def _bad_request(message=_REJECTED):
    return _error(litellm.exceptions.BadRequestError, message)


async def _post(client, error, path="/v1/chat/completions", body=None):
    with patch("litellm.acompletion", new_callable=AsyncMock, side_effect=error) as call:
        response = await client.post(path, json=body or _BODY, headers=_HEADERS)
    return response, call


# ─── What is passed on ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_prompt_over_the_window_comes_back_as_the_providers_400(client):
    response, call = await _post(client, _context_error())
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "context_length_exceeded"
    assert error["type"] == "invalid_request_error"
    assert "maximum context length is 128000 tokens" in error["message"]
    assert "130114 tokens" in error["message"]
    assert call.await_count == 1, "a refusal is never retried"


@pytest.mark.asyncio
async def test_a_provider_litellm_does_not_classify_is_recognised_by_what_it_says(client):
    response, _ = await _post(client, _bad_request(_OPENROUTER_TOO_LONG))
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "context_length_exceeded"
    assert "maximum context length is 128000 tokens" in error["message"]


@pytest.mark.asyncio
async def test_a_content_policy_refusal_is_the_providers_400(client):
    response, _ = await _post(
        client, _error(litellm.exceptions.ContentPolicyViolationError, _POLICY))
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "content_policy_violation"
    assert "content management policy" in error["message"]


@pytest.mark.asyncio
async def test_a_message_that_cannot_be_read_gets_a_plain_one(client):
    response, _ = await _post(client, _context_error("<<not the usual shape>>"))
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "context_length_exceeded"
    assert "context window" in error["message"].lower()
    assert "<<not the usual shape>>" not in error["message"]


@pytest.mark.asyncio
async def test_the_providers_message_is_scrubbed_of_credentials(client):
    message = ("litellm.ContextWindowExceededError: OpenAIException - Error code: 400 - "
               "{'error': {'message': 'maximum context length is 128000 tokens; "
               "api_key=sk-secretsecretsecret12345 Authorization: Bearer abcdefgh12345678 "
               "key AIzaSyA1234567890abcdefghijklmnop'}}")
    response, _ = await _post(client, _context_error(message))
    assert response.status_code == 400
    for leaked in ("sk-secretsecretsecret12345", "abcdefgh12345678",
                   "AIzaSyA1234567890abcdefghijklmnop"):
        assert leaked not in response.text
    assert "maximum context length is 128000 tokens" in response.text


# ─── What is not ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("message", [_BILLING, _VERTEX_OFF, _REJECTED],
                         ids=["low-balance", "api-disabled", "rejected-parameter"])
async def test_a_refusal_that_may_be_the_operators_fault_stays_a_generic_502(client, message):
    response, _ = await _post(client, _bad_request(message))
    assert response.status_code == 502
    assert "project" not in response.text and "credit" not in response.text
    assert response.json()["detail"] == "LLM provider error (upstream call failed)"


@pytest.mark.asyncio
async def test_a_server_error_is_still_a_502(client):
    error = _error(litellm.exceptions.InternalServerError, "boom")
    assert (await _post(client, error))[0].status_code == 502


@pytest.mark.asyncio
async def test_a_provider_that_does_not_know_the_model_is_still_the_proxys_502(client):
    """A 404 is a proxy configuration fault, not something the caller can fix."""
    error = _error(litellm.exceptions.NotFoundError, "no such model")
    assert (await _post(client, error))[0].status_code == 502


@pytest.mark.asyncio
async def test_authentication_and_rate_limits_keep_their_statuses(client):
    auth = _error(litellm.exceptions.AuthenticationError, "bad key")
    limited = _error(litellm.exceptions.RateLimitError, "slow down")
    assert (await _post(client, auth))[0].status_code == 401
    assert (await _post(client, limited))[0].status_code == 429


@pytest.mark.asyncio
@pytest.mark.parametrize("wording", [
    "context length handling failed for the batch job",
    "reduce the length of the batch before retrying the export"])
async def test_wording_alone_without_a_size_is_not_enough(client, wording):
    message = "litellm.BadRequestError: SomeException - {'error': {'message': '%s'}}" % wording
    assert (await _post(client, _bad_request(message)))[0].status_code == 502


# ─── Bookkeeping ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_refusal_is_recorded_as_a_400_and_is_not_billable(client, monkeypatch):
    recorded = []
    monkeypatch.setattr(
        main, "_record_outcome",
        lambda ctx, start, status, response=None: recorded.append((status, response)))
    emitted = []
    monkeypatch.setattr(main, "_emit_resilience_metrics", lambda ctx: emitted.append(1))
    response, _ = await _post(client, _context_error())
    assert response.status_code == 400
    assert recorded == [("400", None)], "billing writes a usage row only for a served 2xx"
    assert emitted, "the resilience counters are still emitted"


@pytest.mark.asyncio
async def test_the_trace_is_finished_on_the_400_exit(client, monkeypatch):
    finished = []
    monkeypatch.setattr(main.langfuse_tracing, "finish_trace",
                        lambda ctx, response: finished.append(response))
    response, _ = await _post(client, _context_error())
    assert response.status_code == 400 and finished == [None]


@pytest.mark.asyncio
async def test_a_refusal_never_trips_the_breaker_or_fails_over(client):
    from providers.resilience import get_resilience_store

    store = get_resilience_store()
    before = store.peek_provider_state("openai")
    response, call = await _post(client, _context_error())
    assert response.status_code == 400 and call.await_count == 1
    assert store.peek_provider_state("openai") == before


# ─── Every protocol ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_anthropic_route_gets_the_same_400_in_its_own_shape(client):
    response, _ = await _post(
        client, _context_error(), "/v1/messages",
        {"model": "gpt-4o-mini", "max_tokens": 16,
         "messages": [{"role": "user", "content": "Summarise this."}]})
    assert response.status_code == 400
    body = response.json()
    assert body["type"] == "error" and body["error"]["type"] == "invalid_request_error"
    assert "maximum context length is 128000 tokens" in body["error"]["message"]


@pytest.mark.asyncio
async def test_the_gemini_route_gets_the_same_400_in_its_own_shape(client):
    response, _ = await _post(
        client, _context_error(), "/v1beta/models/gpt-4o-mini:generateContent",
        {"contents": [{"role": "user", "parts": [{"text": "Summarise this."}]}]})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == 400 and error["status"] == "INVALID_ARGUMENT"
    assert "maximum context length is 128000 tokens" in error["message"]


@pytest.mark.asyncio
async def test_the_responses_route_gets_the_same_400(client):
    response, _ = await _post(client, _context_error(), "/v1/responses",
                              {"model": "gpt-4o-mini", "input": "Summarise this."})
    assert response.status_code == 400
    assert "maximum context length is 128000 tokens" in response.text


# ─── The message reader ──────────────────────────────────────────────────────

def test_the_message_reader_handles_each_provider_shape():
    read = main._provider_error_message
    assert read(_TOO_LONG).startswith("This model's maximum context length is 128000")
    assert read(_OPENROUTER_TOO_LONG).startswith("This endpoint's maximum context length")
    assert read("prompt is too long: 210000 tokens > 200000 maximum") == "", (
        "text outside the provider's own error object is the wrapper: not returned")
    assert read("litellm.BadRequestError: AnthropicException - "
                '{"type":"error","error":{"type":"invalid_request_error",'
                '"message":"prompt is too long: 210000 tokens > 200000 maximum"}}'
                ).endswith("210000 tokens > 200000 maximum")
    assert read("") == "" and read(None) == ""
    assert len(read("{'message': '" + "x" * 5000 + "'}")) == 1000


def test_the_innermost_message_is_the_providers_not_the_wrappers():
    nested = ("{'error': {'message': 'litellm wrapper text', 'details': "
              "{'message': 'the provider says: too many tokens'}}}")
    assert main._provider_error_message(nested) == "the provider says: too many tokens"


@pytest.mark.parametrize("quoted,expected", [
    (r"{'message': 'C:\\new\\temp is tab\there'}", "C:\\new\\temp is tab here"),
    (r"{'message': 'it\'s fine'}", "it's fine"),
    (r'{"message": "she said \"stop\" \u00e9"}', 'she said "stop" é'),
    (r"{'message': 'two\nlines'}", "two lines"),
])
def test_escapes_are_decoded_the_way_the_provider_wrote_them(quoted, expected):
    assert main._provider_error_message(quoted) == expected


def test_a_very_long_hostile_message_is_read_in_linear_time():
    import time

    start = time.perf_counter()
    main._provider_error_message("{'message': '" + "\\" * 200000 + "'")
    main._provider_error_message("'message': '" * 20000)
    assert time.perf_counter() - start < 2.0


@pytest.mark.parametrize("text", [
    "Authorization: Bearer abcdefgh12345678", "key=AIzaSyA1234567890abcdefghijklmnop",
    "sk-abcdef1234567890", "api_key=hunter2hunter2"])
def test_redaction_covers_bearer_tokens_and_google_keys(text):
    cleaned = main._redact_secrets(text)
    for secret in ("abcdefgh12345678", "AIzaSyA1234567890abcdefghijklmnop",
                   "sk-abcdef1234567890", "hunter2hunter2"):
        assert secret not in cleaned
