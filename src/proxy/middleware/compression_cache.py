"""Remember what the compression sidecar made of a text, so the same text is not sent to it
again (G01).

Compression makes one sidecar call per message it compresses. A chat resends its history on every
turn, so without this every turn compresses the whole history again. The sidecar returns the
same output for the same input and settings, so the result can be kept and the text sent to
the model is the same with or without the cache.

An entry remembers which of three things happened, because G01 treats them differently:

* a usable result (shorter and faithful): the compressed text is kept;
* a result G01 refused as unfaithful: only a marker is kept, no text;
* a result no shorter than the input: only a marker is kept, no text.

A failed call is never remembered: it says nothing about the text.

Storage is Redis under the tenant's key prefix (so tenant erase and offboarding remove it),
with an expiry that is renewed on use. Nothing is written for a request in which PII was
found and left in the text, nor for system messages (by default no PII scan covers them:
G29 skips the role, and G31's PII pass is off by default and runs after this stage), and
``x_no_cache`` neither reads nor writes. If Redis fails, the sidecar is called as before; a request never fails because of
this cache.
"""
import asyncio
import hashlib
import json
import logging
from typing import Any, Awaitable, Callable, Dict, Optional

from middleware import RequestContext

logger = logging.getLogger(__name__)

# Bump when the compression call or the faithfulness check changes, so older entries are
# not reused.
FORMAT_VERSION = "2"
DEFAULT_TTL_SECONDS = 3600

# The sidecar answered, and G01 refused the answer as unfaithful. Distinct from "no shorter",
# after which G01 may still try its deterministic fallback.
REFUSED = object()

_USABLE, _REFUSED_MARK, _NO_GAIN_MARK = "T:", "R", "N"
_PII_LEFT_IN_TEXT = frozenset({"flag", "block"})


def _redis():
    """The shared Redis client, looked up at call time."""
    from cache.redis_pool import get_redis
    return get_redis()


class RequestCache:
    """The cache as one request sees it. Counts what happened for the metric."""

    def __init__(self, ctx: RequestContext, cfg: Dict[str, Any]):
        block = cfg.get("result_cache")
        block = block if isinstance(block, dict) else {}
        try:
            self.ttl = int(block.get("ttl_seconds", DEFAULT_TTL_SECONDS))
        except (TypeError, ValueError, OverflowError):
            self.ttl = DEFAULT_TTL_SECONDS
        opted_out = str(ctx.params.get("x_no_cache", "")).strip().lower() in ("true", "1", "yes")
        self.enabled = bool(block.get("enabled", True)) and self.ttl > 0 and not opted_out
        self.may_store = getattr(ctx, "pii_action", None) not in _PII_LEFT_IN_TEXT
        self._ctx = ctx
        self._redis_down = False
        self._locks: Dict[str, asyncio.Lock] = {}
        self.counts: Dict[str, int] = {}

    def _count(self, result: str) -> None:
        self.counts[result] = self.counts.get(result, 0) + 1

    def _key(self, url: str, ratio: float, reserve_digit: bool, text: str, original: str) -> str:
        # repr, not float(): an unreadable ratio must reach the sidecar call, which fails
        # safe, instead of raising here.
        parts = [FORMAT_VERSION, url, repr(ratio), bool(reserve_digit), text,
                 None if original == text else original]
        digest = hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()
        return f"{getattr(self._ctx, 'redis_prefix', '') or ''}g01:result:{digest}"

    def _failed(self, action: str, exc: Exception) -> None:
        # Stop using it for this request: with Redis down, hundreds of messages must not each
        # wait for it. Only the calls already in flight can fail too.
        self._redis_down = True
        self._count("error")
        logger.warning("[%s] G01 result cache %s failed, calling the sidecar instead: %s",
                       getattr(self._ctx, "request_id", "?"), action, exc)

    async def compress(
        self, call: Callable[..., Awaitable[Optional[str]]], url: str, text: str,
        ratio: float, reserve_digit: bool, original: str,
        is_faithful: Callable[[str, str], bool], role: str,
    ):
        """What the sidecar makes of ``text``: a string (shorter, or ``text`` itself when it
        gained nothing), ``REFUSED``, or ``None`` when the call failed.

        ``original`` is the message as the caller wrote it (``text`` differs from it when an
        earlier step already pruned it); faithfulness is judged against it, as G01 does.
        """
        if not url or not self.enabled or self._redis_down:
            return await call(url, text, ratio, reserve_digit)
        key = self._key(url, ratio, reserve_digit, text, original)
        # Calls run side by side: the same text twice in one request waits for the first.
        async with self._locks.setdefault(key, asyncio.Lock()):
            return await self._lookup(key, call, url, text, ratio, reserve_digit,
                                      original, is_faithful, role)

    async def _lookup(self, key, call, url, text, ratio, reserve_digit, original,
                      is_faithful, role):
        try:
            redis = _redis()
            stored = await redis.get(key)
        except Exception as exc:  # noqa: BLE001 — the cache is an optimisation, never required
            self._failed("read", exc)
            return await call(url, text, ratio, reserve_digit)
        if isinstance(stored, bytes):
            stored = stored.decode("utf-8", "replace")
        if isinstance(stored, str) and (stored.startswith(_USABLE)
                                        or stored in (_REFUSED_MARK, _NO_GAIN_MARK)):
            self._count("hit")
            if self.may_store:      # renewing an entry keeps it held for longer
                try:
                    await redis.expire(key, self.ttl)
                except Exception as exc:  # noqa: BLE001
                    self._failed("renew", exc)
            if stored == _REFUSED_MARK:
                return REFUSED
            return text if stored == _NO_GAIN_MARK else stored[len(_USABLE):]
        result = await call(url, text, ratio, reserve_digit)
        if result is None:
            self._count("sidecar_failed")
            return None
        self._count("miss")
        if self.may_store and role != "system":
            # An empty answer counts as "gained nothing": G01 treats it as no result and
            # still runs the fallback, so remembering it as refused would change what is
            # sent on the next turn.
            if not result or len(result) >= len(text):
                value = _NO_GAIN_MARK
            elif is_faithful(original, result):
                value = _USABLE + result
            else:
                value = _REFUSED_MARK
            try:
                await redis.set(key, value, ex=self.ttl)
            except Exception as exc:  # noqa: BLE001
                self._failed("write", exc)
        return result

    def emit(self) -> None:
        if not self.counts:
            return
        try:
            from middleware.g18_observability import G01_RESULT_CACHE_TOTAL
            for result, n in self.counts.items():
                G01_RESULT_CACHE_TOTAL.labels(
                    tenant_id=getattr(self._ctx, "tenant_id", "default"), result=result,
                ).inc(n)
        except Exception as exc:  # noqa: BLE001 — a metric never fails a request
            logger.debug("G01 result cache metric failed: %s", exc)
