"""
Shared conversation-history helpers.

Two history primitives are needed by more than one middleware group (G10 memory's
sliding window and G26 budget-aware compaction), so they live here rather than
being imported across groups:

  * ``safe_window_split`` — tool-pairing-aware cut index.
  * ``summarise_turns``   — cheap-model summary of an old conversation span.
  * ``plan_history_compaction`` — how many of the oldest turns a history window set to
    compact a given share of the conversation will replace with a summary.
  * ``window_unread_indices`` — the turns that window will drop without the
    summariser ever reading them, for stages that run before the window.

Both were extracted verbatim from ``g10_memory`` (which now alias-imports them),
so their behaviour — including the ``"[summary unavailable]"`` failure string,
BYOK key resolution, LLM-time accounting and circuit-breaker feed — is unchanged.
"""
import logging
import time
from typing import Any, Dict, List

from middleware import RequestContext

logger = logging.getLogger(__name__)

# ``summarise_turns``'s default view: the oldest 20 turns of whatever it is given. Kept for
# the callers that summarise a short span (session memory); the history window passes its
# own size budget instead, see ``DEFAULT_WINDOW_SUMMARY_INPUT_TOKENS``.
WINDOW_SUMMARY_MAX_TURNS = 20

# How much of a conversation's history the history window may replace with a summary, as a
# percentage of the history's tokens, oldest first. 0 = never; 100 = everything older than
# the protected newest exchanges. Whatever is replaced is gone from the request, and a short
# summary cannot carry every fact in it, so it ships at 0. Raising the default needs test
# runs showing no quality loss against sending the history whole.
DEFAULT_COMPACT_PCT = 0

# How much of the replaced span the summariser is shown, newest part first kept. Reading all
# of it on every request would cost about as many tokens as sending it, so the read is
# bounded; what falls outside is dropped without being read.
DEFAULT_WINDOW_SUMMARY_INPUT_TOKENS = 8000
# Output budget for the one retry of a summary that came back empty because a reasoning
# model spent its whole budget thinking (see ``summarise_turns``).
DEFAULT_SUMMARY_RETRY_MAX_TOKENS = 2048
SUMMARY_UNAVAILABLE = "[summary unavailable]"

# The instruction the summariser gets. Its notes replace the turns they cover, so a figure,
# date or name it leaves out is gone for every later question (#237: "3-4 compact sentences"
# dropped a go-live date stated once among filler). It asks for every specific detail kept
# verbatim and puts no sentence count on the notes; their length is bounded by the caller's
# ``max_tokens`` only. Details come FIRST: notes that try to keep every sentence run past a
# 400-token cap and are cut, and the cut fell on the go-live date; listed first, the
# details survive the cut and only the filler is lost.
SUMMARY_PROMPT = (
    "Write notes that will replace the conversation history below; later questions will be "
    "answered from your notes alone. First list every specific detail exactly as written, each "
    "with what it refers to: numbers, amounts, dates, names, identifiers, file paths. Then the "
    "decisions and open questions. Then, only if room remains, one line on everything else. "
    "Short bullet points."
)


def safe_window_split(turns: List[Dict], keep: int) -> int:
    """Index at which to split ``turns`` into (summarised-old, kept-recent) so the
    kept tail never begins with an orphaned tool result.

    A blind positional cut — ``turns[-keep:]`` — can start the kept tail on a
    ``role:"tool"`` message whose declaring ``assistant``/``tool_calls`` turn was
    pushed into the summarised region. That leaves a ``tool_call_id`` with no
    matching assistant ``tool_calls[].id`` in the list handed to the provider,
    which litellm / OpenAI / Anthropic reject with a **400** — and it strikes
    exactly on the long multi-turn agentic (tool-calling) conversation that trips
    the window in the first place. Tool results always immediately follow their
    assistant turn in OpenAI shape, so snap the boundary earlier over any leading
    run of tool results: the tail then starts on the assistant turn that declared
    them and the whole tool exchange stays intact. Returns 0 when no clean cut
    exists (pathological all-tool history) so the caller trims nothing.

    A non-positive ``keep`` is a misconfiguration, and both plausible readings of it are
    destructive: taken literally it protects nothing, so the caller would replace the
    ENTIRE conversation — including the question being asked right now — with a summary.
    (Left unclamped it instead indexes past the end of the list and raises ``IndexError``,
    which a caller's broad exception handler swallows, silently disabling compaction for
    good.) Return 0 instead: trim nothing, and let the caller pass the request through
    untouched.
    """
    keep = int(keep)
    if keep <= 0:
        return 0
    start = max(0, len(turns) - keep)
    while 0 < start < len(turns) and turns[start].get("role") == "tool":
        start -= 1
    return start


def clamp_compact_pct(value: Any) -> int:
    """A compaction share as an integer 0..100. Anything unreadable is 0: an unreadable
    setting must never turn compaction ON."""
    try:
        return max(0, min(100, int(float(value))))
    except (TypeError, ValueError, OverflowError):
        return 0


def _turn_tokens(turn: Dict, model: str) -> int:
    from savings.calculator import count_messages_tokens
    return count_messages_tokens([turn], model)


def plan_history_compaction(messages: List[Dict], window: int, compact_pct: Any,
                            model: str = "") -> tuple:
    """Decide what a history window replaces with a summary.

    Returns ``(idx, cut)``: ``idx`` are the positions in ``messages`` of the conversation's
    turns (everything that is not a system message), oldest first, and ``cut`` is how many
    of the oldest of them are replaced. ``cut == 0`` means nothing is.

    ``compact_pct`` is the share of the history's tokens that may be replaced, counted from
    the oldest turn. Three things are never replaced whatever it says: system messages; the
    newest ``window`` exchanges (``window * 2`` messages); and a tool result is never left
    without the assistant turn that asked for it, so a cut that would fall between them
    moves back to keep both. At 100 the cut is the whole span older than the protected
    newest exchanges.
    """
    idx = [i for i, m in enumerate(messages) if m.get("role") != "system"]
    pct = clamp_compact_pct(compact_pct)
    keep = int(window) * 2
    if pct <= 0 or keep <= 0 or len(idx) <= keep:
        return idx, 0
    turns = [messages[i] for i in idx]
    limit = safe_window_split(turns, keep)       # first turn of the protected tail
    if limit == 0 or pct >= 100:
        return idx, limit
    costs = [_turn_tokens(t, model) for t in turns]
    budget = sum(costs) * pct / 100.0
    cut = used = 0
    for cost in costs[:limit]:
        if used + cost > budget:
            break
        used += cost
        cut += 1
    while 0 < cut < len(turns) and turns[cut].get("role") == "tool":
        cut -= 1
    return idx, cut


def summary_read_start(turns: List[Dict], max_input_tokens: int, ctx: RequestContext) -> int:
    """How many of the OLDEST ``turns`` a summariser with this input budget does not read."""
    if max_input_tokens <= 0 or not turns:
        return 0
    try:
        from savings.calculator import estimate_tokens
        model = getattr(ctx, "model", "") or ""
        costs = [estimate_tokens(_content_to_text(m.get("content")), model) + 4 for m in turns]
    except Exception:
        return 0
    total = sum(costs)
    start = 0
    while start < len(turns) - 1 and total > max_input_tokens:
        total -= costs[start]
        start += 1
    return start


def history_window_plan(ctx: RequestContext, window: int, compact_pct: Any,
                        summary_input_tokens: int) -> tuple:
    """``(turns, cut, unread)`` for this request's history window, decided ONCE.

    ``turns`` is the roles of the conversation turns the request had when the decision was made,
    ``cut`` how many of the oldest are replaced by a summary, and ``unread`` how many of
    those the summariser is not shown (its input budget keeps the newest part of the
    replaced span). The first caller fixes the decision on ``ctx``; later callers get the
    same one for as long as the conversation still has the same number of turns. That is
    what lets a stage before the window skip work on unread turns and the window still do
    exactly what that stage assumed, even though the text in between has been rewritten
    and would count differently.
    """
    messages = ctx.messages
    # The turns' roles, not just their number: a change of shape means a new decision, so a
    # cut made for one list can never split a tool call from its result in another.
    n_turns = tuple(m.get("role") for m in messages if m.get("role") != "system")
    plan = getattr(ctx, "history_window_plan", None)
    if plan and plan[0] == n_turns and plan[3:] == (window, clamp_compact_pct(compact_pct),
                                                    summary_input_tokens):
        return plan[:3]
    idx, cut = plan_history_compaction(messages, window, compact_pct,
                                       getattr(ctx, "model", "") or "")
    unread = (summary_read_start([messages[i] for i in idx[:cut]], summary_input_tokens, ctx)
              if cut else 0)
    ctx.history_window_plan = (n_turns, cut, unread, window, clamp_compact_pct(compact_pct),
                               summary_input_tokens)
    return n_turns, cut, unread


def window_unread_indices(messages: List[Dict], window: int, compact_pct: Any,
                          summary_input_tokens: int, ctx: RequestContext) -> set:
    """Indices into ``ctx.messages`` of the turns the history window will DROP without its
    summariser reading them: not sent to the model and not shown to the summariser. A stage
    that runs before the window and pays per message (a compression sidecar call) can skip
    exactly these and change nothing about what is sent. ``messages`` must be
    ``ctx.messages``; the decision is the one ``history_window_plan`` fixes on ``ctx``.
    """
    _n, _cut, unread = history_window_plan(ctx, window, compact_pct, summary_input_tokens)
    idx = [i for i, m in enumerate(messages) if m.get("role") != "system"]
    return set(idx[:unread])


def _content_to_text(content: Any) -> str:
    """Flatten a message's content to plain text for summarisation.

    Multimodal parts are replaced by a short placeholder rather than serialised: an
    ``image_url`` part can carry a megabyte of base64, and pasting that into a summarisation
    prompt burns the budget on data the summariser cannot read anyway.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if not isinstance(part, dict):
                parts.append(str(part))
            elif part.get("type") == "text":
                parts.append(str(part.get("text", "")))
            else:
                parts.append(f"[{part.get('type', 'attachment')}]")
        return " ".join(p for p in parts if p)
    return str(content)


def _fit_turns_to_budget(
    turns: List[Dict], max_input_tokens: int, ctx: RequestContext
) -> List[Dict]:
    """Trim ``turns`` from the OLDEST end until it fits ``max_input_tokens``."""
    start = summary_read_start(turns, max_input_tokens, ctx)
    if start:
        logger.debug("summarisation span trimmed to fit budget: dropped %d oldest turns", start)
    return turns[start:]


def _merge_call_params(base: Dict, extra: Dict) -> Dict:
    """``base`` with ``extra`` added; a key holding a dict in both (``extra_body``) is merged
    one level down, so routing params from ``build_call`` are never replaced."""
    out = dict(base or {})
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = {**out[key], **value}
        else:
            out.setdefault(key, value)
    return out


async def summarise_turns(
    turns: List[Dict],
    summary_model: str,
    ctx: RequestContext,
    max_turns: int = WINDOW_SUMMARY_MAX_TURNS,
    max_tokens: int = 150,
    max_input_tokens: int = 0,
    empty_retry_max_tokens: int = DEFAULT_SUMMARY_RETRY_MAX_TOKENS,
) -> str:
    """Summarise old conversation turns using a cheap model.

    ``max_turns`` bounds how much of the span is actually shown to the summariser and
    ``max_tokens`` bounds the summary it writes back. The defaults reproduce G10's original
    behaviour exactly. G26 raises both: its span is a whole conversation rather than a
    sliding window, so a 20-turn view would silently drop everything said in the middle of
    a long thread — and losing mid-conversation facts is precisely the failure the budget
    compaction is supposed to avoid.

    ``max_input_tokens`` (0 = unbounded, G10's original behaviour) additionally bounds the
    span by SIZE, not just message count. Message count alone is not a safety property: 80
    messages of a large-payload agentic thread can be hundreds of thousands of tokens, which
    the summariser model itself would reject — and a failed summariser means no compaction at
    all. When the budget is exceeded the OLDEST messages are dropped first, keeping the part
    of the history closest to the live conversation.

    ``empty_retry_max_tokens``: a summary that stops at ``max_tokens``
    (``finish_reason: "length"``) is retried once with this larger budget (0 or not above
    ``max_tokens`` = no retry). Two causes: a model that reasons before answering counts its
    thinking inside ``max_tokens`` and can come back empty, and notes that keep every detail
    can run past the cap and be cut mid-list, losing whatever came after the cut (#239). A
    summary that is still empty or still cut after the retry is returned as "" and callers
    must keep the history they would have replaced: a cut summary cannot be told apart from
    a complete one by its readers, so using it would drop facts silently.
    """
    if not turns:
        return ""
    try:
        import litellm
        from providers import get_adapter, get_provider_entry
        from providers.key_resolver import resolve_provider_key, ProviderKeyError
        from providers.resilience import request_timeout_for
        summary_adapter = get_adapter(summary_model, ctx.config.get("providers", []))
        # BYOK: resolve the summary model's key for THIS tenant (strict denial or no key →
        # skip summarisation gracefully, exactly like the prior missing-key path).
        try:
            provider_key = await resolve_provider_key(
                summary_adapter.name, getattr(ctx, "tenant_id", "default"), ctx
            )
        except ProviderKeyError:
            return SUMMARY_UNAVAILABLE
        if not provider_key and summary_adapter.requires_api_key():
            logger.warning(
                "summarisation: provider key unavailable for %s", summary_adapter.name
            )
            return SUMMARY_UNAVAILABLE

        selected = _fit_turns_to_budget(turns[:max(1, max_turns)], max_input_tokens, ctx)
        text = "\n".join(f"{m.get('role','')}: {_content_to_text(m.get('content'))}"
                         for m in selected)
        _call_model, _call_kwargs = summary_adapter.build_call(
            summary_model,
            get_provider_entry(summary_model, ctx.config.get("providers", [])) or {},
            provider_key,
        )
        # A summary needs no thinking; on a model that reasons by default the thinking can
        # spend the whole budget and leave the summary empty (#237), so ask for none.
        _call_kwargs = _merge_call_params(_call_kwargs,
                                          summary_adapter.no_reasoning_params(ctx.config))
        # This is a real provider call made inside the request pipeline; count its
        # wall-time as LLM (not proxy) time so the SLA latency split stays honest.
        budgets = [max_tokens]
        if empty_retry_max_tokens and empty_retry_max_tokens > max_tokens:
            budgets.append(empty_retry_max_tokens)
        content = ""
        for budget in budgets:
            _t0 = time.time()
            _exc = None
            try:
                response = await litellm.acompletion(
                    model=_call_model,
                    messages=[
                        {
                            "role": "user",
                            "content": f"{SUMMARY_PROMPT}\n\n{text}",
                        }
                    ],
                    **_call_kwargs,
                    max_tokens=budget,
                    timeout=request_timeout_for(ctx.config, summary_model),
                )
            except BaseException as e:
                _exc = e
                raise
            finally:
                try:
                    ctx.llm_elapsed_ms += (time.time() - _t0) * 1000.0
                except Exception as err:
                    logger.debug("LLM time not added: %r", err)
                # Feed the breaker (observation only; review K7 — summary calls are real
                # provider traffic the breaker must see).
                try:
                    from providers.resilience import note_provider_outcome
                    note_provider_outcome(
                        getattr(summary_adapter, "name", ""), _exc, ctx.config or {}
                    )
                except Exception as err:
                    logger.debug("provider outcome not recorded: %r", err)
            # A paid call that is not the answer: G18 adds it to the request's cost.
            from middleware import record_provider_call
            record_provider_call(ctx, summary_model, response, side=True)
            content = response.choices[0].message.content or ""
            finish = getattr(response.choices[0], "finish_reason", "") or ""
            if finish != "length":
                break
            # Stopped at the cap: empty (reasoning spent it) or cut mid-notes (#239).
            what = "cut off" if content.strip() else "empty"
            if budget != budgets[-1]:
                logger.info("summary came back %s at %d output tokens; retrying once with "
                            "more room", what, budget)
            else:
                logger.warning("summary came back %s at %d output tokens; keeping the "
                               "history as sent", what, budget)
                content = ""
        return content
    except Exception as exc:
        logger.warning("summarisation failed: %s", exc)
        return SUMMARY_UNAVAILABLE
