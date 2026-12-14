import hashlib
import json
import logging
import os
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

_GCP_PROJECT = os.getenv("GCP_PROJECT_ID", "")
_PROXY_KEYS_SECRET = os.getenv("PROXY_KEYS_SECRET_NAME", "token-proxy-api-keys")
_LOCAL_PROXY_KEYS_FILE = os.getenv("LOCAL_PROXY_KEYS_FILE", "")

# In-process cache — refreshed on each validate call after TTL (simple approach)
_KEY_CACHE: dict = {}
_CACHE_TTL_SECONDS = int(os.getenv("KEY_CACHE_TTL_SECONDS", "300"))
import time
_CACHE_LOADED_AT: float = 0.0

# ── Pluggable key-store backend seam (WS24) ──────────────────────────────────
# OSS default: the JSON blob (local file / Secret Manager) below — byte-identical
# behaviour. The commercial layer may install a Postgres-backed store at startup
# (auth/pg_key_store.py) to lift the ~300-key blob ceiling + cross-instance write
# races. Contract: load_fn() -> dict|None (None = "no fresh data, keep the current
# cache" — used on the event-loop thread where blocking is forbidden);
# persist_fn(store) writes the FULL store. Both are sync callables; writes always
# run on worker threads (asyncio.to_thread), so persist_fn may block.
# Optional transact_fn(mutation) runs one lifecycle change atomically: it reads the
# current store, calls mutation(store) -> (changed, result), writes the store when
# changed, and returns (result, store_after). A store shared by several instances must
# install it: the process-local write lock cannot serialise their writes.
# Optional on_change(tenant_id) is called after every lifecycle write, so the other
# instances can re-read that tenant now rather than at their next cache refresh.
# Optional max_stale_seconds (ST-9): when the backend's refresher has not replaced the cache
# for longer than this, no key validates (key_store_stale): a revocation made on another
# instance is then never honoured later than this bound, even while the store is
# unreachable. 0 (the default) keeps serving the last snapshot, as the blob backends do.
_BACKEND_LOAD = None
_BACKEND_PERSIST = None
_BACKEND_TRANSACT = None
_BACKEND_ON_CHANGE = None
_BACKEND_MAX_STALE_SECONDS = 0.0


def install_key_store_backend(load_fn, persist_fn, name: str = "external",
                              transact_fn=None, on_change=None,
                              max_stale_seconds: float = 0) -> None:
    global _BACKEND_LOAD, _BACKEND_PERSIST, _BACKEND_TRANSACT, _BACKEND_ON_CHANGE
    global _BACKEND_MAX_STALE_SECONDS
    _BACKEND_LOAD, _BACKEND_PERSIST = load_fn, persist_fn
    _BACKEND_TRANSACT, _BACKEND_ON_CHANGE = transact_fn, on_change
    _BACKEND_MAX_STALE_SECONDS = max(0.0, float(max_stale_seconds or 0))
    logger.info("key-store backend installed: %s", name)


def reset_key_store_backend() -> None:
    """Restore the OSS blob backend (used by tests)."""
    global _BACKEND_LOAD, _BACKEND_PERSIST, _BACKEND_TRANSACT, _BACKEND_ON_CHANGE
    global _BACKEND_MAX_STALE_SECONDS
    _BACKEND_LOAD = _BACKEND_PERSIST = _BACKEND_TRANSACT = _BACKEND_ON_CHANGE = None
    _BACKEND_MAX_STALE_SECONDS = 0.0


def key_store_stale() -> bool:
    """Whether an installed backend's cache is older than its ``max_stale_seconds`` (its
    refresher has not reached the store for that long). Then no key validates: a key revoked
    elsewhere must not keep working past the bound. Always False for the blob backends and
    for a backend installed without a bound."""
    if _BACKEND_LOAD is None or _BACKEND_MAX_STALE_SECONDS <= 0:
        return False
    return time.monotonic() - _CACHE_LOADED_AT > _BACKEND_MAX_STALE_SECONDS


def replace_cache(store: dict) -> None:
    """Swap the in-process validate cache (background refresher for the PG backend). The
    store is current, so no check of the blob store is due yet either."""
    global _KEY_CACHE, _CACHE_LOADED_AT, _last_version_check
    _KEY_CACHE = store
    _CACHE_LOADED_AT = _last_version_check = time.monotonic()


def clear_cache() -> None:
    """Empty the validate cache and mark it never loaded (a backend that is not wired yet:
    with a staleness bound, :func:`key_store_stale` then holds until a load replaces it)."""
    global _KEY_CACHE, _CACHE_LOADED_AT
    _KEY_CACHE = {}
    _CACHE_LOADED_AT = float("-inf")


def replace_tenants_in_cache(tenant_ids, entries: dict) -> None:
    """Swap only these tenants' keys in the validate cache for ``entries``, their current
    rows (another instance changed them). Every other tenant's keys are left as they are."""
    global _KEY_CACHE
    tenant_ids = set(tenant_ids)
    kept = {h: e for h, e in _KEY_CACHE.items()
            if not (isinstance(e, dict) and e.get("tenant_id") in tenant_ids)}
    kept.update(entries)
    _KEY_CACHE = kept
# Reload-on-miss throttle: a key just issued on another instance/worker may not be in
# this process's TTL cache yet. On a miss we force one reload, but no more often than
# this interval so a bad-key flood can't hammer Secret Manager.
_last_forced_reload: float = 0.0
_FORCED_RELOAD_MIN_INTERVAL = int(os.getenv("KEY_FORCED_RELOAD_MIN_INTERVAL_SECONDS", "5"))
# A lookup that has to reload runs in a worker thread (main._validate_key): concurrent
# lookups queue on this lock and share one fetch (waiting at most _LOCK_WAIT_SECONDS, so a
# hung fetch cannot pin worker threads), and _last_load_attempt keeps a failing store
# (Secret Manager down) from being retried more than once per interval while a stale
# cache can still answer.
_LOAD_LOCK = threading.Lock()
_LOCK_WAIT_SECONDS = 5.0
_last_load_attempt: float = 0.0
# Has the blob store changed since the cache was loaded? A lookup asks at most this often:
# the local key file by its identity (a stat), Secret Manager by the name of the keys
# secret's latest version (a metadata call: secretmanager.versions.get, which Terraform
# grants the proxy on that secret). A changed store is reloaded at once, so a key revoked or
# suspended through another instance stops working here within the interval, not at the
# cache TTL, which stays as the backstop. An installed backend (Postgres) has its own refresher.
_FILE_CHECK_SECONDS = float(os.getenv("KEY_FILE_CHECK_SECONDS", "1"))
_SECRET_CHECK_SECONDS = float(os.getenv("KEY_SECRET_CHECK_SECONDS", "5"))
_VERSION_LOCK = threading.Lock()
_cache_version = None                # the store version the cache was loaded from (None: unknown)
_last_version_check: float = 0.0
_version_check_failing = False


def key_store_backend_installed() -> bool:
    """Whether a host installed a key-store backend (Postgres): its load never blocks on
    the event loop, and its own refresher keeps the cache warm."""
    return _BACKEND_LOAD is not None


def key_cached_and_fresh(api_key: str) -> bool:
    """Whether ``api_key`` can be validated from the cache with no reload and no store check
    (either may block, so main runs any other lookup in a worker thread)."""
    now = time.monotonic()
    return (bool(_KEY_CACHE) and now - _CACHE_LOADED_AT <= _CACHE_TTL_SECONDS
            and not _version_check_due(now)
            and hashlib.sha256(api_key.encode("utf-8")).hexdigest() in _KEY_CACHE)


def _store_version():
    """The blob store's version now: the key file's identity, or the name of the keys
    secret's latest version. None when it cannot be told (no file, a failed call)."""
    global _version_check_failing
    if _using_local_backend():
        try:
            st = os.stat(_LOCAL_PROXY_KEYS_FILE)
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size, st.st_ino
    try:
        from google.cloud import secretmanager

        client = secretmanager.SecretManagerServiceClient()
        name = f"projects/{_GCP_PROJECT}/secrets/{_PROXY_KEYS_SECRET}/versions/latest"
        version = client.get_secret_version(request={"name": name}).name
    except Exception as exc:
        if not _version_check_failing:
            logger.warning("Secret Manager version check failed [%s], so a revoked key keeps "
                           "working on other instances until their cache TTL: %s",
                           _PROXY_KEYS_SECRET, exc)
        _version_check_failing = True
        return None
    _version_check_failing = False
    return version


def _version_check_due(now: float) -> bool:
    """Whether a lookup at ``now`` must first ask the blob store whether it changed."""
    if _BACKEND_LOAD is not None or not _KEY_CACHE:
        return False
    interval = _FILE_CHECK_SECONDS if _using_local_backend() else _SECRET_CHECK_SECONDS
    return now - _last_version_check >= interval


def _check_store_version(asked_at: float) -> None:
    """Reload the cache now if the blob store changed since it was loaded. One check at a
    time: a lookup queued behind another's uses its answer."""
    global _last_version_check
    if not _VERSION_LOCK.acquire(timeout=_LOCK_WAIT_SECONDS):
        return                                   # answer from the cache as it is
    try:
        if _last_version_check >= asked_at:
            return
        _last_version_check = time.monotonic()
        version = _store_version()
        if version is not None and version != _cache_version:
            _reload(asked_at, lambda: _cache_version != version)
    finally:
        _VERSION_LOCK.release()


def _reload(asked_at: float, still_needed, *, miss: bool = False) -> None:
    """Reload the key cache, one reload at a time. Under the lock the caller's need is
    checked again: a reload another lookup finished meanwhile is used, not repeated, and
    neither is one attempted after this lookup began (``asked_at``), which may have failed:
    a failing store is not retried back to back. A reload for a miss is also throttled to
    one per _FORCED_RELOAD_MIN_INTERVAL."""
    global _last_forced_reload, _last_load_attempt
    if not _LOAD_LOCK.acquire(timeout=_LOCK_WAIT_SECONDS):
        return                                   # answer from the cache as it is
    try:
        if not still_needed() or _last_load_attempt >= asked_at:
            return
        if miss:
            if asked_at - _last_forced_reload < _FORCED_RELOAD_MIN_INTERVAL:
                return
            _last_forced_reload = asked_at
        _last_load_attempt = time.monotonic()
        _load_key_cache()
    finally:
        _LOAD_LOCK.release()


def _fetch_secret(secret_name: str) -> Optional[str]:
    try:
        from google.cloud import secretmanager

        client = secretmanager.SecretManagerServiceClient()
        name = f"projects/{_GCP_PROJECT}/secrets/{secret_name}/versions/latest"
        response = client.access_secret_version(request={"name": name})
        return response.payload.data.decode("UTF-8")
    except Exception as exc:
        logger.error("Secret Manager fetch failed [%s]: %s", secret_name, exc)
        return None


def _load_key_cache() -> None:
    global _KEY_CACHE, _CACHE_LOADED_AT, _cache_version, _last_version_check

    # Installed backend (e.g. Postgres) takes precedence. load_fn returning None
    # means "no fresh data right now" (loop-thread guard) — keep the current cache;
    # the background refresher keeps it warm.
    if _BACKEND_LOAD is not None:
        try:
            data = _BACKEND_LOAD()
        except Exception as exc:
            logger.warning("key-store backend load failed: %s", exc)
            return
        if data is not None:
            _KEY_CACHE = data
            _CACHE_LOADED_AT = time.monotonic()
        return

    # Local dev: read keys from a local JSON file (generated by
    # scripts/local/deploy-local.sh) instead of Secret Manager.
    # STORAGE_BACKEND=local forces file-based auth even if LOCAL_PROXY_KEYS_FILE is unset.
    # The store's version is read BEFORE its data: a write in between is then seen as a
    # change at the next check, never taken for the version the cache holds.
    storage_backend = os.getenv("STORAGE_BACKEND", "gcs").lower().strip()
    if _LOCAL_PROXY_KEYS_FILE or storage_backend == "local":
        version = _store_version()
        try:
            with open(_LOCAL_PROXY_KEYS_FILE, "r", encoding="utf-8") as f:
                _KEY_CACHE = json.load(f)
            _CACHE_LOADED_AT = time.monotonic()
            _cache_version, _last_version_check = version, _CACHE_LOADED_AT
        except FileNotFoundError:
            logger.warning("Local proxy keys file not found: %s", _LOCAL_PROXY_KEYS_FILE)
        except json.JSONDecodeError as exc:
            logger.error("Invalid local proxy keys JSON [%s]: %s", _LOCAL_PROXY_KEYS_FILE, exc)
        return

    version = _store_version()
    raw = _fetch_secret(_PROXY_KEYS_SECRET)
    if raw:
        try:
            _KEY_CACHE = json.loads(raw)
            _CACHE_LOADED_AT = time.monotonic()
            _cache_version, _last_version_check = version, _CACHE_LOADED_AT
        except json.JSONDecodeError as exc:
            logger.error("Invalid proxy keys JSON: %s", exc)


def validate_proxy_key(api_key: str) -> Tuple[bool, Optional[str], Optional[dict]]:
    """
    Validate a developer proxy API key.

    Returns (is_valid, user_id_or_tenant_id, tenant_metadata).

    The secret in Secret Manager (or local-keys.json) is JSON with two supported formats:
        Legacy: { "<sha256_of_key>": "<user_id>", ... }
        New:    { "<sha256_of_key>": {"tenant_id": "...", "tier": "..."}, ... }

    For new format, returns (True, tenant_id, metadata_dict).
    For legacy format, returns (True, user_id, None).

    Proxy admins add keys via gcp-deploy.sh / admin CLI.
    Developers never see LLM provider keys — only their proxy key.
    """
    now = time.monotonic()
    if key_store_stale():
        logger.warning("key store not refreshed for over %ss: refusing every key until it is",
                       int(_BACKEND_MAX_STALE_SECONDS))
        return False, None, None

    def _cold_or_stale() -> bool:
        return not _KEY_CACHE or (time.monotonic() - _CACHE_LOADED_AT) > _CACHE_TTL_SECONDS

    # Cold, or past its TTL (a failed reload is not retried within the interval: the stale
    # cache answers meanwhile).
    if not _KEY_CACHE or ((now - _CACHE_LOADED_AT) > _CACHE_TTL_SECONDS
                          and now - _last_load_attempt >= _FORCED_RELOAD_MIN_INTERVAL):
        _reload(now, _cold_or_stale)
    # Changed since it was loaded (a revoke or suspend through another instance)? Asked at
    # most once per check interval.
    if _version_check_due(now):
        _check_store_version(now)

    key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    entry = _KEY_CACHE.get(key_hash)

    # Reload-on-miss: a freshly issued key (e.g. self-serve signup on another instance)
    # may not be in this process's TTL cache yet. On a miss, force one throttled reload
    # and re-check so new keys work within seconds everywhere, not after the full TTL.
    if entry is None:
        _reload(now, lambda: key_hash not in _KEY_CACHE, miss=True)
        entry = _KEY_CACHE.get(key_hash)

    if entry is None:
        return False, None, None
    
    # Support both legacy string format and new object format
    if isinstance(entry, dict):
        # New format: {tenant_id, tier, created}
        tenant_id = entry.get("tenant_id", "default")
        return True, tenant_id, entry
    else:
        # Legacy format: entry is a user_id string
        return True, entry, None


def is_admin_key(metadata: Optional[dict]) -> bool:
    """Return True when a validated key carries the admin flag. For anything that
    reaches beyond one team use ``is_platform_admin``.

    Admin keys may (a) assume another tenant via the ``X-Tenant-ID`` header
    (cross-tenant impersonation), (b) name an arbitrary RAG collection via
    ``x_rag_collection``, and (c) call the cross-tenant admin/GDPR endpoints.
    Legacy string-format keys (metadata is None) are never admin.
    """
    return bool(isinstance(metadata, dict) and metadata.get("admin"))


def is_platform_admin(metadata: Optional[dict]) -> bool:
    """Return True for an admin key with NO team binding: the only keys that may act
    across teams and tenants. A team-bound admin key manages its own team of its own
    tenant (``admin_api.common.admin_scope``) and nothing wider.
    """
    return is_admin_key(metadata) and key_team(metadata) is None


def is_gateway_key(metadata: Optional[dict]) -> bool:
    """Return True when a validated key belongs to a customer's API gateway.

    A gateway stamps ``X-Team`` on every request, overwriting whatever the calling app
    sent, so only such a key's ``X-Team`` may select a G00 bucket, a ``per_team`` limit or
    a team metric label (``tenancy.resolver.resolve_team``); any other key is its bound
    team (``key_team``) or ``"default"``. A team binding outranks a gateway's ``X-Team``.
    Set at issuance only (``create_key(gateway=True)`` /
    ``issue-key.sh --gateway``) — never through ``create_key(extra=…)``. Strictly a JSON
    ``true``: a trust flag must not be switched on by a stray truthy string. Legacy
    string-format keys (metadata is None) are never gateway keys.
    """
    return bool(isinstance(metadata, dict) and metadata.get("gateway") is True)


def key_team(metadata: Optional[dict]) -> Optional[str]:
    """The team a validated key is bound to (ST-1), or ``None``.

    Set at issuance only (``create_key(team=...)``), never through ``extra``: the team
    selects a spend cap and a config overlay (``tenancy.teams``), and it outranks a gateway
    key's ``X-Team`` (``tenancy.resolver.resolve_team``). Any non-blank string is returned
    stripped, so a key edited into the store by hand still binds; issuance is what keeps
    names to the safe set. Legacy string-format keys (metadata is None) have no team.
    """
    team = metadata.get("team") if isinstance(metadata, dict) else None
    if not isinstance(team, str) or not team.strip():
        return None
    return team.strip()


def key_user(metadata: Optional[dict]) -> Optional[str]:
    """The user a validated key is bound to (ST-9), or ``None``.

    Set at issuance only (``create_key(user=...)``), never through ``extra``: the user is the
    key's identity (main uses it as the request's user and rate-limit principal, and an
    ``X-User-ID`` override cannot replace it). Read like ``key_team``: any non-blank string,
    stripped. Legacy string-format keys have no user.
    """
    user = metadata.get("user") if isinstance(metadata, dict) else None
    if not isinstance(user, str) or not user.strip():
        return None
    return user.strip()


def parse_expiry(value) -> datetime:
    """``expires_at`` as an aware UTC time. ValueError for anything but ISO 8601 with an
    offset (or ``Z``)."""
    if isinstance(value, str):
        try:
            when = datetime.fromisoformat(
                value[:-1] + "+00:00" if value.endswith("Z") else value)
            if when.tzinfo is not None:
                return when.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    raise ValueError(
        "expires_at must be an ISO 8601 time with an offset, e.g. 2027-01-31T00:00:00Z")


def future_expiry(value) -> datetime:
    """A new key's ``expires_at`` (:func:`parse_expiry`), which must be in the future."""
    when = parse_expiry(value)
    if when <= datetime.now(timezone.utc):
        raise ValueError("expires_at must be in the future")
    return when


def is_expired(metadata: Optional[dict], now: Optional[datetime] = None) -> bool:
    """Whether a validated key's ``expires_at`` has come: from that instant on the proxy
    refuses it (HTTP 401) at ``_authenticate``. Checked against this replica's clock on every
    request, so no replica waits for a store refresh. A key without one never expires; one
    set to something unreadable (a store edited by hand) is expired, not eternal."""
    raw = metadata.get("expires_at") if isinstance(metadata, dict) else None
    if raw is None:
        return False
    try:
        when = parse_expiry(raw)
    except ValueError:
        return True
    return (now or datetime.now(timezone.utc)) >= when


_USER_NAME = re.compile(r"[A-Za-z0-9._@+-]{1,128}")


def valid_user_name(name) -> bool:
    """Whether ``name`` may be bound to a proxy key: 1-128 of ``A-Z a-z 0-9 . _ @ + -`` (an
    e-mail address or a directory id), safe in a log field and a Redis key segment."""
    return isinstance(name, str) and bool(_USER_NAME.fullmatch(name))


def is_suspended(metadata: Optional[dict]) -> bool:
    """Return True when a validated key is flagged suspended in its metadata.

    Two independent flags, either one enough: ``suspended`` (the tenant's every key,
    ``set_suspended``) and ``key_suspended`` (this one key, ``set_key_suspended``). The
    proxy only *enforces* them — a suspended key authenticates to a known tenant but is
    rejected (HTTP 403) at ``_authenticate``. Legacy string-format keys (metadata is None)
    can never be suspended.
    """
    return bool(isinstance(metadata, dict)
                and (metadata.get("suspended") or metadata.get("key_suspended")))


def is_contract_inactive(metadata: Optional[dict]) -> bool:
    """Return True when a validated key's tenant has an inactive/pending contract.

    Mirrors ``is_suspended``: the *blocking* state is stamped into the key metadata
    (``contract_inactive``) by the commercial admin lifecycle via
    ``set_contract_active``; this proxy only *enforces* it (HTTP 403 at
    ``_authenticate``). The flag's ABSENCE means "active" — so legacy keys that
    predate the contract feature (and every key of an active tenant) are never
    blocked. ``tenant_contracts.contract_status`` (per tenant; the ``companies`` row
    is only a fallback for tenants that predate it) is the source-of-record — this
    metadata field is the derived per-request enforcement copy.
    """
    return bool(isinstance(metadata, dict) and metadata.get("contract_inactive"))


def get_ip_allowlist(metadata: Optional[dict]) -> List[str]:
    """Return the per-tenant source-IP CIDR allowlist stamped in the key metadata.

    Written by the commercial admin lifecycle via ``set_ip_allowlist`` (and carried to the
    tenant's later keys); read at ``_authenticate`` alongside the global allowlist from
    ``config.yaml``. An empty list means "no per-tenant restriction" (the tenant is
    governed only by the global allowlist, if any). The key metadata is the list's only
    record: what is enforced is what is stored.
    """
    if isinstance(metadata, dict):
        val = metadata.get("ip_allowlist")
        if isinstance(val, list):
            return [str(c) for c in val]
    return []


def get_tenant_for_key(api_key: str) -> Optional[dict]:
    """
    Get tenant metadata for a validated API key.
    
    Returns the metadata dict if the key is in new format, None otherwise.
    Used by tenancy resolver to build TenantContext.
    """
    key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    entry = _KEY_CACHE.get(key_hash)
    
    if isinstance(entry, dict):
        return entry
    return None


# ── Platform LLM keys ─────────────────────────────────────────────────────────
# `LLM_KEY_<P>` answers first and is read on every lookup. Otherwise the key comes from Secret
# Manager, and its answers are cached (backlog #107: every lookup used to build a client and
# make a blocking call, uncached, with an ERROR line per lookup when the secret had no
# version). A key, or a secret that is not there to read (missing, no version, not readable,
# no credentials or library), is kept for LLM_KEY_CACHE_SECONDS; any other failure (Secret
# Manager unreachable) is retried after _LLM_KEY_RETRY_SECONDS, and meanwhile the last key it
# gave is still served. A rotated or newly added platform key takes up to the TTL to apply.
_LLM_KEY_CACHE_SECONDS = float(os.getenv("LLM_KEY_CACHE_SECONDS", "60"))
_LLM_KEY_RETRY_SECONDS = 5.0
_LLM_KEY_CACHE: dict = {}            # secret name -> (key or None, expires at)
_LLM_SM_CLIENT = None
_LLM_SM_CLIENT_LOCK = threading.Lock()
_NO_KEY_ERRORS = frozenset({"NotFound", "PermissionDenied", "FailedPrecondition",
                            "InvalidArgument", "DefaultCredentialsError"})
_now = time.monotonic


def _llm_key_secret_name(provider: str) -> str:
    env_var = f"SECRET_{provider.upper().replace('-', '_')}_API_KEY"
    return os.getenv(env_var, f"llm-key-{provider.lower()}")


def _secret_manager_client():
    """One Secret Manager client for every platform-key read (a failed build is not kept)."""
    global _LLM_SM_CLIENT
    with _LLM_SM_CLIENT_LOCK:
        if _LLM_SM_CLIENT is None:
            from google.cloud import secretmanager
            _LLM_SM_CLIENT = secretmanager.SecretManagerServiceClient()
        return _LLM_SM_CLIENT


def _access_llm_key_secret(secret_name: str) -> str:
    """One blocking Secret Manager read; raises on any failure."""
    name = f"projects/{_GCP_PROJECT}/secrets/{secret_name}/versions/latest"
    response = _secret_manager_client().access_secret_version(request={"name": name})
    return response.payload.data.decode("UTF-8")


def _cached_llm_key(secret_name: str) -> Tuple[bool, Optional[str]]:
    entry = _LLM_KEY_CACHE.get(secret_name)
    if entry is not None and entry[1] > _now():
        return True, entry[0]
    return False, None


def _refresh_llm_key(provider: str, secret_name: str) -> Optional[str]:
    """Read and cache one platform key. The log names the provider, never the secret: its name
    comes from SECRET_<P>_API_KEY, which invites the key itself, so it is kept out of the
    error's text too."""
    try:
        value = _access_llm_key_secret(secret_name)
    except Exception as exc:  # noqa: BLE001 — every failure is classified: no key, or retry soon
        if isinstance(exc, ImportError) or type(exc).__name__ in _NO_KEY_ERRORS:
            logger.error("Secret Manager has no %s platform key to read (%s); asking again in %ss",
                         provider, type(exc).__name__, int(_LLM_KEY_CACHE_SECONDS))
            _LLM_KEY_CACHE[secret_name] = (None, _now() + _LLM_KEY_CACHE_SECONDS)
            return None
        previous = (_LLM_KEY_CACHE.get(secret_name) or (None, 0.0))[0]
        reason = str(exc).replace(secret_name, "<secret>") if secret_name else str(exc)
        logger.error("Secret Manager read of the %s platform key failed: %s; %s, retrying in %ss",
                     provider, reason,
                     "serving the last key it gave" if previous else "no key until then",
                     int(_LLM_KEY_RETRY_SECONDS))
        _LLM_KEY_CACHE[secret_name] = (previous, _now() + _LLM_KEY_RETRY_SECONDS)
        return previous
    _LLM_KEY_CACHE[secret_name] = (value, _now() + _LLM_KEY_CACHE_SECONDS)
    return value


def llm_provider_key_cached(provider: str) -> Tuple[bool, Optional[str]]:
    """``(True, key or None)`` when `LLM_KEY_<P>` or a fresh cache entry answers with no Secret
    Manager call; ``(False, None)`` when only a (blocking) read can."""
    value = os.getenv(f"LLM_KEY_{provider.upper()}")  # local dev override
    if value:
        return True, value
    return _cached_llm_key(_llm_key_secret_name(provider))


def get_llm_provider_key(provider: str) -> Optional[str]:
    """
    Fetch the LLM provider API key: `LLM_KEY_<P>`, else Secret Manager (cached, see above).
    Called only by the proxy — developers never receive this value. A cache miss blocks, so
    async code calls ``get_llm_provider_key_async``.
    """
    known, value = llm_provider_key_cached(provider)
    if known:
        return value
    return _refresh_llm_key(provider, _llm_key_secret_name(provider))


async def get_llm_provider_key_async(provider: str) -> Optional[str]:
    """``get_llm_provider_key`` for async code: a cache miss is read in a worker thread, so a
    Secret Manager call never blocks the event loop."""
    known, value = llm_provider_key_cached(provider)
    if known:
        return value
    import asyncio
    return await asyncio.to_thread(get_llm_provider_key, provider)


# ─── Key-store lifecycle engine (write side) ──────────────────────────────────
# Read/enforce (validate_proxy_key / is_suspended / is_admin_key) is used by core
# main.py. These WRITE helpers are the programmatic equivalent of scripts/issue-key.sh
# (create/revoke) plus a suspend that previously had no tool. They ship in the OSS core
# as an UNWIRED engine — self-hosters can drive them, and the commercial management
# console (api/admin.py) is the paid product that exposes them over HTTP. Core main.py /
# pipeline.py never import these; the barricade holds.
#
# Store shape is unchanged: { sha256(raw_key): {tenant_id, tier, created_at, admin?, suspended?} }.
# Every mutation goes through _mutate_store: a fresh load-modify-persist under a lock (never
# trusts the TTL cache), or one backend transaction when the backend installs a transact
# hook. Either way it refreshes the in-process cache so a running proxy sees the change
# immediately.

_KEY_PREFIX = "tok-"
_STORE_WRITE_LOCK = threading.Lock()


def _using_local_backend() -> bool:
    """True when keys live in a local JSON file rather than Secret Manager."""
    storage_backend = os.getenv("STORAGE_BACKEND", "gcs").lower().strip()
    return bool(_LOCAL_PROXY_KEYS_FILE) or storage_backend == "local"


def _load_full_store() -> dict:
    """Read the COMPLETE key store fresh from the active backend (bypasses the TTL cache).

    Lifecycle writes operate on this, never on ``_KEY_CACHE``, so a mutation can't drop
    entries that were added since the last cache load. Returns ``{}`` if the store is
    missing/empty; re-raises on corrupt JSON (refuse to overwrite a broken store).
    """
    if _BACKEND_LOAD is not None:
        data = _BACKEND_LOAD()
        if data is None:
            # Writes always run on worker threads where the backend can block for a
            # fresh read; None here means the seam was misused — refuse to write blind.
            raise RuntimeError("key-store backend returned no data for a write path")
        return data
    return _load_blob_store()


def _load_blob_store() -> dict:
    """Read the COMPLETE blob store (local file or Secret Manager), whatever backend is
    installed: the one-time import into Postgres reads it while Postgres is being wired."""
    if _using_local_backend():
        if not _LOCAL_PROXY_KEYS_FILE:
            raise RuntimeError("LOCAL_PROXY_KEYS_FILE must be set for key-store writes")
        try:
            with open(_LOCAL_PROXY_KEYS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}
    raw = _fetch_secret(_PROXY_KEYS_SECRET)
    if not raw:
        return {}
    return json.loads(raw)


def _write_secret_version(secret_name: str, payload: str) -> None:
    """Add a new version to a Secret Manager secret (GCP backend)."""
    from google.cloud import secretmanager

    client = secretmanager.SecretManagerServiceClient()
    parent = f"projects/{_GCP_PROJECT}/secrets/{secret_name}"
    client.add_secret_version(
        request={"parent": parent, "payload": {"data": payload.encode("utf-8")}}
    )


def _persist_store(store: dict) -> None:
    """Write the full store back to the active backend + refresh the in-process cache."""
    global _KEY_CACHE, _CACHE_LOADED_AT
    if _BACKEND_PERSIST is not None:
        _BACKEND_PERSIST(store)
        _KEY_CACHE = store
        _CACHE_LOADED_AT = time.monotonic()
        return
    payload = json.dumps(store, indent=2)
    if _using_local_backend():
        if not _LOCAL_PROXY_KEYS_FILE:
            raise RuntimeError("LOCAL_PROXY_KEYS_FILE must be set for key-store writes")
        # Atomic write: temp file + os.replace so a crash never truncates the store.
        tmp = f"{_LOCAL_PROXY_KEYS_FILE}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, _LOCAL_PROXY_KEYS_FILE)
    else:
        _write_secret_version(_PROXY_KEYS_SECRET, payload)
    _KEY_CACHE = store
    _CACHE_LOADED_AT = time.monotonic()


def _mutate_store(mutation, tenant_id: str, *, announce: bool = True):
    """Apply ``mutation(store) -> (changed, result)`` to the current full store, persist
    it when ``changed``, refresh the cache and return ``result``.

    With a transact hook the change is one backend transaction whose read happens inside
    it, so a write from another instance is never overwritten by a stale snapshot. An
    exception from ``mutation`` propagates and nothing is written. The process lock is
    held on both paths, so one process never queues more than one write on the backend.
    A successful call is then announced for ``tenant_id`` (see ``_announce_change``), unless
    ``announce`` is False (the caller announces the tenant it learnt from the store).
    """
    global _KEY_CACHE, _CACHE_LOADED_AT
    with _STORE_WRITE_LOCK:
        if _BACKEND_TRANSACT is not None:
            result, store = _BACKEND_TRANSACT(mutation)
            _KEY_CACHE = store
            _CACHE_LOADED_AT = time.monotonic()
        else:
            store = _load_full_store()
            changed, result = mutation(store)
            if changed:
                _persist_store(store)
    if announce:
        _announce_change(tenant_id)
    return result


def _announce_change(tenant_id: str) -> None:
    """Pass a tenant whose keys were just written to the on_change hook, if one is
    installed. A write that changed nothing is announced too; that costs the other
    instances one tenant re-read. Best-effort: the write has already committed, and the
    other instances still catch up at their next full cache refresh."""
    if _BACKEND_ON_CHANGE is None:
        return
    try:
        _BACKEND_ON_CHANGE(tenant_id)
    except Exception as exc:
        logger.warning("key-store change announcement failed tenant=%s: %s", tenant_id, exc)


def _tenant_allowlist(store: dict, tenant_id: str) -> List[str]:
    """The tenant's source-IP allowlist as its keys carry it: the newest non-empty list among
    them (set_ip_allowlist stamps every key alike, so they only differ when a key was issued
    before keys inherited the list, and the intent then was the restriction)."""
    lists = [(e.get("created_at") or "", e.get("ip_allowlist")) for e in store.values()
             if isinstance(e, dict) and e.get("tenant_id") == tenant_id
             and isinstance(e.get("ip_allowlist"), list) and e.get("ip_allowlist")]
    return [str(c) for c in max(lists, key=lambda pair: pair[0])[1]] if lists else []


def get_tenant_ip_allowlist(tenant_id: str) -> List[str]:
    """The allowlist enforced for ``tenant_id``, read from the key store (a fresh read: run
    it on a worker thread where the backend may block)."""
    return _tenant_allowlist(_load_full_store(), (tenant_id or "").strip())


# Fields ``create_key``'s ``extra`` cannot set: each has its own argument or lifecycle call.
_RESERVED_EXTRA = ("tenant_id", "tier", "created_at", "admin", "suspended",
                   "contract_inactive", "ip_allowlist", "gateway", "team", "user",
                   "key_suspended", "key_suspend_locked", "expires_at")


def create_key(
    tenant_id: str,
    tier: str = "free",
    admin: bool = False,
    raw_key: Optional[str] = None,
    extra: Optional[dict] = None,
    *,
    gateway: bool = False,
    team: Optional[str] = None,
    user: Optional[str] = None,
    user_team_scope: Optional[str] = None,
    expires_at: Optional[str] = None,
) -> Tuple[str, str, dict]:
    """Create a proxy key for a tenant, persist it, refresh the cache.

    Returns ``(raw_key, key_hash, metadata)``. The RAW key is returned exactly once —
    the store only ever holds its sha256 hash, so it can never be recovered later.
    Pass ``raw_key`` only for deterministic tests; production always auto-generates.
    ``extra`` merges additional metadata fields (e.g. ``owner_domain`` for the
    per-tenant X-User-ID allowlist — WS25); reserved keys are not overridable.
    ``gateway`` marks the key as a customer API gateway's (see ``is_gateway_key``); like
    ``admin`` it is a trust flag, so it is reserved in ``extra`` and set only here.
    ``team`` binds the key to a team of the tenant (see ``key_team``): 1-64 characters of
    ``A-Z a-z 0-9 . _ -``, not ``default``. Reserved in ``extra`` for the same reason.
    ``user`` binds the key to a user (see ``key_user``): 1-128 characters of
    ``A-Z a-z 0-9 . _ @ + -``. Reserved in ``extra`` too. ``user_team_scope`` (a
    team-bound admin issuing the key) refuses, with :class:`KeyScopeError` and nothing
    written, a ``user`` who already holds a key of this tenant outside that team (another
    team's, or a tenant-level one): a team's admin must not take another team's user.
    ``expires_at`` (ISO 8601 with an offset, in the future; stored in UTC) is when the proxy
    stops accepting the key (see ``is_expired``). Reserved in ``extra``.
    """
    from tenancy.teams import valid_team_name

    tenant_id = (tenant_id or "").strip()
    if not tenant_id:
        raise ValueError("tenant_id is required")
    if team is not None and not valid_team_name(team):
        raise ValueError("team must be 1-64 characters of A-Z a-z 0-9 . _ - and not 'default'")
    if user is not None and not valid_user_name(user):
        raise ValueError("user must be 1-128 characters of A-Z a-z 0-9 . _ @ + -")
    if expires_at is not None:
        expires_at = future_expiry(expires_at).isoformat()
    raw = raw_key or f"{_KEY_PREFIX}{secrets.token_hex(24)}"
    key_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    metadata: dict = {}
    if isinstance(extra, dict):
        metadata.update({k: v for k, v in extra.items()
                         if k not in _RESERVED_EXTRA})
    metadata.update({
        "tenant_id": tenant_id,
        "tier": (tier or "free").strip().lower(),
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    if admin:
        metadata["admin"] = True
    if gateway:
        metadata["gateway"] = True
    if team is not None:
        metadata["team"] = team
    if user is not None:
        metadata["user"] = user
    if expires_at is not None:
        metadata["expires_at"] = expires_at

    def add(store):
        if key_hash in store:
            raise ValueError("key already exists")
        if user is not None and user_team_scope is not None:
            for entry in store.values():
                if (isinstance(entry, dict) and entry.get("tenant_id") == tenant_id
                        and key_user(entry) == user and key_team(entry) != user_team_scope):
                    raise KeyScopeError("that user holds a key of this tenant outside the team")
        # The tenant's source-IP restriction applies to every key it holds: a key issued
        # after the CIDRs were set would otherwise be an unrestricted way in.
        cidrs = _tenant_allowlist(store, tenant_id)
        if cidrs:
            metadata["ip_allowlist"] = cidrs
        store[key_hash] = metadata
        return True, None

    _mutate_store(add, tenant_id)
    logger.info(
        "Created proxy key tenant=%s tier=%s admin=%s", tenant_id, metadata["tier"], admin
    )
    return raw, key_hash, metadata


def set_suspended(tenant_id: str, suspended: bool = True) -> int:
    """Set/clear the ``suspended`` flag on ALL keys for a tenant. Returns count changed.

    Enforcement already exists (``is_suspended`` → HTTP 403 at ``main.py`` ``_authenticate``);
    this is the tool that was missing to actually set the flag. Idempotent.

    Pattern note: ``set_contract_active`` and ``set_ip_allowlist`` mirror this exact
    load-modify-persist shape — the invariant across all three is that the commercial
    source-of-record (``companies``) is written by ``api/admin.py``, and the derived
    per-request enforcement copy rides the key metadata that core reads here.
    """
    tenant_id = (tenant_id or "").strip()

    def apply(store):
        changed = 0
        for entry in store.values():
            if isinstance(entry, dict) and entry.get("tenant_id") == tenant_id:
                if bool(entry.get("suspended")) != bool(suspended):
                    if suspended:
                        entry["suspended"] = True
                    else:
                        entry.pop("suspended", None)
                    changed += 1
        return bool(changed), changed

    changed = _mutate_store(apply, tenant_id)
    logger.info(
        "%s %d key(s) tenant=%s", "Suspended" if suspended else "Unsuspended", changed, tenant_id
    )
    return changed


def set_contract_active(tenant_id: str, active: bool = True) -> int:
    """Set/clear the ``contract_inactive`` flag on ALL keys for a tenant.

    Mirrors ``set_suspended`` exactly, but with the OPPOSITE sense: the *blocking*
    state (``contract_inactive``) is stored, and its absence means active — so a key
    that predates this feature is never accidentally locked out. When ``active`` is
    False the flag is stamped; when True it is popped. Enforcement lives in
    ``is_contract_inactive`` → HTTP 403 at ``main.py`` ``_authenticate``. Idempotent.
    Returns the number of keys changed.
    """
    tenant_id = (tenant_id or "").strip()
    want_inactive = not active

    def apply(store):
        changed = 0
        for entry in store.values():
            if isinstance(entry, dict) and entry.get("tenant_id") == tenant_id:
                if bool(entry.get("contract_inactive")) != want_inactive:
                    if want_inactive:
                        entry["contract_inactive"] = True
                    else:
                        entry.pop("contract_inactive", None)
                    changed += 1
        return bool(changed), changed

    changed = _mutate_store(apply, tenant_id)
    logger.info(
        "Contract %s %d key(s) tenant=%s",
        "deactivated" if want_inactive else "activated", changed, tenant_id,
    )
    return changed


def set_ip_allowlist(tenant_id: str, cidrs: List[str]) -> int:
    """Set the per-tenant source-IP CIDR allowlist on ALL keys for a tenant.

    An empty/None ``cidrs`` clears the restriction (the ``ip_allowlist`` key is
    popped). CIDR *validation* is the caller's responsibility (the commercial admin
    endpoint validates with ``ipaddress`` before calling this) — the engine stays
    dumb. Enforcement lives in ``get_ip_allowlist`` + the ``net.ip_allowlist``
    checker at ``main.py`` ``_authenticate``. Idempotent. Returns keys changed.
    """
    tenant_id = (tenant_id or "").strip()
    new_val = [str(c) for c in (cidrs or [])]

    def apply(store):
        changed = 0
        for entry in store.values():
            if isinstance(entry, dict) and entry.get("tenant_id") == tenant_id:
                cur = entry.get("ip_allowlist") or []
                if list(cur) != new_val:
                    if new_val:
                        entry["ip_allowlist"] = list(new_val)
                    else:
                        entry.pop("ip_allowlist", None)
                    changed += 1
        return bool(changed), changed

    changed = _mutate_store(apply, tenant_id)
    logger.info("Set ip_allowlist (%d cidr) on %d key(s) tenant=%s",
                len(new_val), changed, tenant_id)
    return changed


def delete_tenant_keys(tenant_id: str) -> int:
    """Remove ALL keys for a tenant from the store. Returns count removed.

    Revokes access but does NOT erase the tenant's stored data — use the GDPR erase
    endpoint (``api/gdpr.py``) for right-to-erasure. Irreversible.
    """
    tenant_id = (tenant_id or "").strip()

    def remove(store):
        to_remove = [
            h for h, e in store.items()
            if isinstance(e, dict) and e.get("tenant_id") == tenant_id
        ]
        for h in to_remove:
            del store[h]
        return bool(to_remove), len(to_remove)

    removed = _mutate_store(remove, tenant_id)
    logger.info("Deleted %d key(s) tenant=%s", removed, tenant_id)
    return removed


def _rotated_key(newest: dict, old: dict, tenant_id: str) -> Tuple[str, str, dict]:
    """A fresh key replacing ``newest`` (whose extra metadata includes any expiry and per-key
    suspension): its tier, extra metadata and trust flags, the
    tenant's IP allowlist, and suspension if any old key of the tenant was suspended."""
    raw = f"{_KEY_PREFIX}{secrets.token_hex(24)}"
    key_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    metadata: dict = {
        "tenant_id": tenant_id,
        "tier": (newest.get("tier") or "free"),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    # Carry over extra metadata (owner_domain etc.) so rotation doesn't drop
    # the per-tenant X-User-ID allowlist or other stamped fields.
    for k, v in newest.items():
        if k not in metadata and k not in ("admin", "suspended", "gateway", "ip_allowlist",
                                           "team"):
            metadata[k] = v
    # The tenant's source-IP restriction, even if the newest key was issued without it.
    cidrs = _tenant_allowlist(old, tenant_id)
    if cidrs:
        metadata["ip_allowlist"] = cidrs
    if newest.get("admin"):
        metadata["admin"] = True
    # Trust flags are carried explicitly, never as a generic extra: a rotated gateway key
    # stays a gateway key, and only a strict JSON true survives (is_gateway_key).
    if newest.get("gateway") is True:
        metadata["gateway"] = True
    team = key_team(newest)
    if team:
        metadata["team"] = team
    if any(e.get("suspended") for e in old.values()):
        metadata["suspended"] = True
    return raw, key_hash, metadata


@dataclass(frozen=True)
class RotationCaller:
    """Who asks for a rotation, when it is not the operator (TL-179): the sha256 of the proxy
    key it called with, or ``None`` for a portal session, which holds no key and is never an
    admin. Its rights are read from the store inside the rotation's own write.
    ``reserved_users``: users it may not bind on create (a team-bound admin: the users listed
    in ``rate_limit.per_user``), so it may not rotate their keys either."""
    key_hash: Optional[str] = None
    reserved_users: frozenset = frozenset()


class KeyRightsRefused(PermissionError):
    """A rotation that would hand its caller, or take away from another holder, an admin or
    gateway key the caller may not issue. Nothing is written."""


_RIGHTS_REFUSAL = ("Refused: this would replace an admin or gateway key, which only an unbound "
                   "admin key may do. Ask your platform team.")


# What a team-bound admin can set when it creates a key (``admin_api.keys._check_create``), plus
# the lifecycle fields that only restrict a key; a key holding anything else it did not create.
_TEAM_ROTATABLE = frozenset({"tenant_id", "tier", "created_at", "created", "team", "user",
                             "label", "expires_at", "suspended", "key_suspended",
                             "key_suspend_locked", "contract_inactive", "ip_allowlist"})


def _trusted(entry) -> bool:
    """Whether a stored key carries a trust flag (admin, gateway) as the auth reads it."""
    return is_admin_key(entry) or is_gateway_key(entry)


def _caller_rights(store: dict, caller: Optional[RotationCaller]) -> Tuple[bool, Optional[dict]]:
    """``(restricted, own_entry)``. The operator (``caller`` None) and an unbound admin key are
    unrestricted. A key that called must still be a usable key of the store (not revoked,
    expired or suspended since it authenticated), else KeyRightsRefused."""
    if caller is None:
        return False, None
    own = store.get(caller.key_hash) if caller.key_hash else None
    if own is not None and not isinstance(own, dict):
        raise KeyRightsRefused("Refused: a legacy-format key cannot rotate keys. Ask your "
                               "platform team for a current key.")
    if caller.key_hash and (own is None or is_expired(own) or is_suspended(own)):
        raise KeyRightsRefused("Refused: the key you called with is no longer a usable key.")
    return not is_platform_admin(own), own


def _could_not_create(store: dict, entry: dict, own: Optional[dict],
                      caller: RotationCaller) -> Optional[str]:
    """Why a restricted caller could not have created ``entry`` (so may not rotate it and take
    the new secret), or None. Mirrors what create refuses a team-bound admin key."""
    if _trusted(entry):
        return _RIGHTS_REFUSAL
    if own is None or entry.get("tier", "free") != own.get("tier", "free"):
        return "Refused: you can rotate only keys of your own tier."
    user = key_user(entry)
    if user is not None and user in caller.reserved_users:
        return ("Refused: this key is bound to a user with a limit of their own "
                "(rate_limit.per_user). Ask an unbound admin.")
    if user is not None and any(
            isinstance(e, dict) and e.get("tenant_id") == entry.get("tenant_id")
            and key_user(e) == user and key_team(e) != key_team(entry)
            for e in store.values()):
        return ("Refused: this key's user holds a key of the tenant outside your team. Ask an "
                "unbound admin.")
    extra = sorted(k for k in entry if k not in _TEAM_ROTATABLE)
    if extra:
        return (f"Refused: this key carries fields you cannot set ({', '.join(extra)}). Ask an "
                "unbound admin.")
    return None


def _rotate(tenant_id: str, *, single: bool,
            caller: Optional[RotationCaller] = None) -> Tuple[List[Tuple[str, str, dict]], int]:
    """One new key per binding (unbound first, then teams by name; within each, keys bound
    to no user first, then users by name), every old key revoked, in ONE atomic store write.
    A binding is the key's team and user (ST-9): a team's users each keep a key of their
    own. Expired keys are revoked with the rest but give no binding and no template; a tenant
    with no unexpired key is refused, writing nothing. A binding with a usable key (unexpired,
    not suspended on its own) gets a usable one, and its suspended keys are only revoked: those
    secrets are dead for good. A binding with none gets a suspended key, locked if any of
    its unexpired keys was. ``single``: refuse, writing nothing, when the unexpired keys span
    more than one binding.

    ``caller`` (TL-179): none is the operator, as before. With one, the caller's binding copies
    the caller's OWN key (a key of another tenant: only an unbound admin's, which then copies
    that tenant's keys as the operator does), and a caller that is not an unbound admin key is
    refused (KeyRightsRefused, nothing written) when any unexpired key the rotation replaces,
    other than its own, is an admin or gateway key, and when the tenant's unexpired keys span
    more than one binding (it would receive every other binding's new raw key)."""
    tenant_id = (tenant_id or "").strip()
    if not tenant_id:
        raise ValueError("tenant_id is required")

    def rotate(store):
        restricted, own = _caller_rights(store, caller)
        if own is not None and own.get("tenant_id") != tenant_id:
            if restricted:
                raise KeyRightsRefused("Refused: a key rotates only its own tenant's keys.")
            own = None
        old = {
            h: e for h, e in store.items()
            if isinstance(e, dict) and e.get("tenant_id") == tenant_id
        }
        if not old:
            raise ValueError("tenant has no keys to rotate")
        if restricted and any(_trusted(e) and not is_expired(e)
                              for h, e in old.items() if h != caller.key_hash):
            raise KeyRightsRefused(_RIGHTS_REFUSAL)
        bindings: dict = {}
        for entry in old.values():
            if not is_expired(entry):
                bindings.setdefault((key_team(entry), key_user(entry)), []).append(entry)
        if not bindings:
            raise ValueError("tenant has no unexpired key to rotate")
        own_binding = (key_team(own), key_user(own)) if own is not None else None
        if restricted and not single and len(bindings) > 1:
            # Every other binding's new raw key would be handed to this caller.
            raise KeyRightsRefused("Refused: the tenant has keys of other bindings (teams or "
                                   "users); only an unbound admin key may rotate those.")
        if single and len(bindings) > 1:
            raise ValueError(
                f"tenant has keys for {len(bindings)} bindings (teams / users / unbound); "
                "rotating them would issue one new key each - use "
                "rotate_tenant_keys_per_binding")
        issued = []
        def order(binding):
            team, user = binding
            return (team is not None, team or "", user is not None, user or "")

        def template(entry):
            # What the new key of a binding copies: never less than the binding had (not a
            # suspension unless every key had one) and never a short-lived key's expiry
            # while a lasting one exists; of expiring keys, the last to expire.
            expiry = entry.get("expires_at")
            return (not entry.get("key_suspended"), expiry is None, str(expiry or ""),
                    entry.get("created_at") or "")

        for binding in sorted(bindings, key=order):
            keys = bindings[binding]
            # The caller's binding copies the caller's own key, never another of its keys.
            raw, key_hash, metadata = _rotated_key(
                own if binding == own_binding else max(keys, key=template), old, tenant_id)
            # No usable key to lose: the new key is a suspended one (the template was), and
            # stays locked if any key it replaces was. With a usable key the template is
            # unsuspended, and the suspended secrets are just revoked.
            none_usable = all(e.get("key_suspended") for e in keys)
            if none_usable and any(e.get("key_suspend_locked") for e in keys):
                metadata["key_suspend_locked"] = True
            issued.append((raw, key_hash, metadata))
        for h in old:
            del store[h]
        for _raw, key_hash, metadata in issued:
            store[key_hash] = metadata
        return True, (issued, len(old))

    issued, revoked = _mutate_store(rotate, tenant_id)
    logger.info("Rotated proxy keys tenant=%s (issued %d, revoked %d)",
                tenant_id, len(issued), revoked)
    return issued, revoked


def rotate_tenant_keys(tenant_id: str, *,
                       caller: Optional[RotationCaller] = None) -> Tuple[str, str, dict, int]:
    """Atomically issue a fresh key and revoke ALL existing keys for a tenant (WS24).

    One atomic store write (``_mutate_store``), so there is never a window with
    zero valid keys nor one where both old and new coexist across a crash. The new key
    inherits tier/admin/gateway/team from the newest existing key, or from the ``caller``'s own
    key when one is given (TL-179: see :func:`_rotate` for what such a caller is refused); a
    suspended tenant stays suspended (rotation must not be a self-unsuspend loophole).
    Returns ``(raw_key, key_hash, metadata, revoked_count)``. Raises ValueError when
    the tenant has no unexpired key, and — writing nothing — when its unexpired keys span
    more than one binding (unbound and team-bound keys, or several teams): one new key per
    binding is
    needed, and this signature can return only one. Use
    :func:`rotate_tenant_keys_per_binding` for such a tenant.
    """
    issued, revoked = _rotate(tenant_id, single=True, caller=caller)
    raw, key_hash, metadata = issued[0]
    return raw, key_hash, metadata, revoked


def rotate_tenant_keys_per_binding(
        tenant_id: str, *,
        caller: Optional[RotationCaller] = None) -> Tuple[List[Tuple[str, str, dict]], int]:
    """Atomically issue one fresh key per binding of a tenant — its unbound keys, and each
    team; within either, each bound user (ST-9) — and revoke ALL its existing keys (ST-1).
    Each new key takes the tier, extra metadata, trust flags, team and user of the newest old
    unexpired key of its binding; the tenant's IP allowlist and any tenant-wide suspension
    carry to every new key. A per-key suspension carries to its binding's new key only when the
    binding has no usable key (:func:`_rotate`).

    Returns ``([(raw_key, key_hash, metadata), ...], revoked_count)``, unbound first, then
    teams by name (keys with no user before users by name). Each raw key is returned exactly
    once. Raises ValueError when the tenant has no unexpired key. A caller acting for a key
    must refuse an expiring one: the keys issued here may outlast and outrank it, and should
    pass it as ``caller`` (TL-179). A caller that is not an unbound admin key is then refused
    (KeyRightsRefused) unless every unexpired key is of its own binding: it would otherwise
    receive the other bindings' raw keys.
    """
    return _rotate(tenant_id, single=False, caller=caller)


def list_tenants() -> List[dict]:
    """Aggregate the key store by tenant for the management console.

    Returns ``[{tenant_id, tier, admin, suspended, contract_inactive, key_count,
    created_at, ip_allowlist, ip_allowlist_mixed}]`` sorted by tenant_id — NEVER any raw
    key or hash. Legacy string-format entries group under their user_id with tier
    ``"legacy"``. ``contract_inactive`` is the metadata-derived enforcement copy; the admin
    router joins the authoritative per-tenant contract status on top for display.
    ``ip_allowlist`` is what the keys enforce (:func:`_tenant_allowlist`), and
    ``ip_allowlist_mixed`` says the tenant's keys do not all carry the same list.
    """
    store = _load_full_store()
    tenants: dict = {}
    key_lists: dict = {}
    for entry in store.values():
        if isinstance(entry, dict):
            tid = entry.get("tenant_id", "default")
            agg = tenants.setdefault(tid, {
                "tenant_id": tid, "tier": entry.get("tier", "free"),
                "admin": False, "suspended": False, "contract_inactive": False,
                "key_count": 0, "created_at": entry.get("created_at"),
            })
            cidrs = entry.get("ip_allowlist")
            cidrs = [str(c) for c in cidrs] if isinstance(cidrs, list) else []
            key_lists.setdefault(tid, set()).add(tuple(cidrs))
            if cidrs and (entry.get("created_at") or "") >= agg.get("_cidrs_at", ""):
                agg["_cidrs_at"], agg["ip_allowlist"] = entry.get("created_at") or "", cidrs
            agg["key_count"] += 1
            agg["admin"] = agg["admin"] or bool(entry.get("admin"))
            agg["suspended"] = agg["suspended"] or bool(entry.get("suspended"))
            agg["contract_inactive"] = agg["contract_inactive"] or bool(entry.get("contract_inactive"))
            ca = entry.get("created_at")
            if ca and (agg["created_at"] is None or ca < agg["created_at"]):
                agg["created_at"] = ca
        else:
            tid = str(entry)
            agg = tenants.setdefault(tid, {
                "tenant_id": tid, "tier": "legacy", "admin": False,
                "suspended": False, "contract_inactive": False,
                "key_count": 0, "created_at": None,
            })
            agg["key_count"] += 1
    for tid, agg in tenants.items():
        agg.pop("_cidrs_at", None)
        agg.setdefault("ip_allowlist", [])            # as _tenant_allowlist chooses it
        agg["ip_allowlist_mixed"] = len(key_lists.get(tid, ())) > 1
    return sorted(tenants.values(), key=lambda t: t["tenant_id"])


# ─── One key at a time (ST-9: the /admin/keys API) ────────────────────────────
# A key is named by its key_id: the first KEY_ID_LENGTH hex characters of its sha256, the
# store's own key. The raw key is never stored, so it can never be listed; the full hash is
# not handed out either. A longer hex prefix (up to the whole hash) names a key too.
# revoke_key / rotate_key take a scope (tenant, team) and check it INSIDE the store write,
# against the current store, so a key outside the scope is "not found" and nothing is
# written.

KEY_ID_LENGTH = 16


class KeyScopeError(PermissionError):
    """A key change outside the caller's scope (a user bound outside the caller's team)."""


class KeySuspensionLocked(KeyScopeError):
    """A team scope resuming a key that was suspended without one."""


_KEY_ID = re.compile(r"[0-9a-f]{16,64}")


class AmbiguousKeyId(ValueError):
    """A key id that names more than one stored key (pass a longer prefix)."""


def key_id(key_hash: str) -> str:
    """The public id of a stored key: its hash's first KEY_ID_LENGTH hex characters."""
    return str(key_hash)[:KEY_ID_LENGTH]


def valid_key_id(value) -> bool:
    """Whether ``value`` is shaped like a key id: 16-64 lowercase hex characters."""
    return isinstance(value, str) and bool(_KEY_ID.fullmatch(value))


def key_view(key_hash: str, entry) -> dict:
    """What the admin API shows of a stored key: never the raw key, never the full hash."""
    if not isinstance(entry, dict):  # legacy string-format entry: its user id
        return {"key_id": key_id(key_hash), "tenant_id": str(entry), "team": None,
                "user": None, "tier": "legacy", "admin": False, "gateway": False,
                "suspended": False, "key_suspended": False, "label": None,
                "created_at": None, "expires_at": None}
    label = entry.get("label")
    return {
        "key_id": key_id(key_hash),
        "tenant_id": entry.get("tenant_id", "default"),
        "team": key_team(entry),
        "user": key_user(entry),
        "tier": entry.get("tier", "free"),
        "admin": is_admin_key(entry),
        "gateway": is_gateway_key(entry),
        "suspended": is_suspended(entry),
        "key_suspended": bool(entry.get("key_suspended")),
        "label": label if isinstance(label, str) else None,
        "created_at": entry.get("created_at") or entry.get("created"),
        "expires_at": entry.get("expires_at"),
    }


def _in_scope(entry, tenant_id: Optional[str], team: Optional[str]) -> bool:
    view_tenant = entry.get("tenant_id", "default") if isinstance(entry, dict) else str(entry)
    if tenant_id is not None and view_tenant != tenant_id:
        return False
    if team is not None and (not isinstance(entry, dict) or key_team(entry) != team):
        return False
    return True


def _find_key(store: dict, wanted: str, tenant_id: Optional[str],
              team: Optional[str]) -> Optional[str]:
    """The hash ``wanted`` names within the scope, or None. Raises AmbiguousKeyId when the
    prefix names more than one key of the whole store; a 16-character id practically never
    does (two keys would need the same first 64 bits of their hashes)."""
    if not valid_key_id(wanted):
        return None
    hits = [h for h in store if h.startswith(wanted)]
    if len(hits) > 1:
        raise AmbiguousKeyId("key id names more than one key: pass a longer prefix")
    if not hits or not _in_scope(store[hits[0]], tenant_id, team):
        return None
    return hits[0]


def list_keys(tenant_id: Optional[str] = None, team: Optional[str] = None,
              user: Optional[str] = None) -> List[dict]:
    """Every stored key as :func:`key_view` shows it, filtered by tenant, team and user
    (``None``: any), oldest first. A fresh read of the store: run it on a worker thread."""
    store = _load_full_store()
    views = [key_view(h, e) for h, e in store.items() if _in_scope(e, tenant_id, team)]
    if user is not None:
        views = [v for v in views if v["user"] == user]
    return sorted(views, key=lambda v: (v["tenant_id"], v["created_at"] or "", v["key_id"]))


def revoke_key(wanted: str, *, tenant_id: Optional[str] = None,
               team: Optional[str] = None) -> Optional[dict]:
    """Remove the one key ``wanted`` names, if it is in the scope. Returns its view, or None
    (not found, or outside the scope: nothing written). With the Postgres backend the hash
    is recorded as revoked, so no later write can bring it back."""
    found: dict = {}

    def remove(store):
        key_hash = _find_key(store, wanted, tenant_id, team)
        if key_hash is None:
            return False, None
        view = key_view(key_hash, store.pop(key_hash))
        found["tenant"] = view["tenant_id"]
        return True, view

    view = _mutate_store(remove, "", announce=False)
    if view is not None:
        _announce_change(found["tenant"])
        logger.info("Revoked proxy key %s tenant=%s", view["key_id"], view["tenant_id"])
    return view


def set_key_suspended(wanted: str, suspended: bool, *, tenant_id: Optional[str] = None,
                      team: Optional[str] = None, tenant_bound: bool = False) -> Optional[dict]:
    """Suspend or resume the one key ``wanted`` names, if it is in the scope. Returns its
    view, or None (not found, outside the scope, or a legacy string-format entry: nothing
    written). Reversible, and independent of the tenant-wide ``suspended`` flag.

    A suspension set with no ``team`` scope is locked: a team scope cannot lift it
    (:class:`KeySuspensionLocked`), and suspending the key again does not unlock it.
    ``tenant_bound`` (a portal sign-in: one tenant, no team filter) is treated as a team scope
    for that lock only: it neither sets the lock nor lifts one."""
    found: dict = {}

    def apply(store):
        key_hash = _find_key(store, wanted, tenant_id, team)
        if key_hash is None or not isinstance(store[key_hash], dict):
            return False, None
        entry = store[key_hash]
        found["tenant"] = entry.get("tenant_id", "default")
        before = dict(entry)
        if suspended:
            entry["key_suspended"] = True
            if team is None and not tenant_bound:
                entry["key_suspend_locked"] = True
        else:
            if (team is not None or tenant_bound) and entry.get("key_suspend_locked"):
                raise KeySuspensionLocked("the key was suspended outside a team scope")
            entry.pop("key_suspended", None)
            entry.pop("key_suspend_locked", None)
        return entry != before, key_view(key_hash, entry)

    view = _mutate_store(apply, "", announce=False)
    if view is not None:
        _announce_change(found["tenant"])
        logger.info("%s proxy key %s tenant=%s", "Suspended" if suspended else "Resumed",
                    view["key_id"], view["tenant_id"])
    return view


def rotate_key(wanted: str, *, tenant_id: Optional[str] = None,
               team: Optional[str] = None,
               caller: Optional[RotationCaller] = None) -> Optional[Tuple[str, str, dict, dict]]:
    """Replace the one key ``wanted`` names, if it is in the scope, in ONE store write: a new
    key with the same binding (tenant, team, user), tier, trust flags and extra metadata, the
    tenant's IP allowlist, and the key's suspension; the old key is revoked. Returns
    ``(raw_key, key_hash, metadata, old_view)``, the raw key exactly once, or None (not found
    or outside the scope: nothing written). A ``caller`` that is not an unbound admin key may
    rotate another key only if it could have created it (``_could_not_create``: no admin or
    gateway key, its own tier, no user it may not bind, no field it cannot set), and any caller's
    key must still be live (KeyRightsRefused, TL-179)."""
    found: dict = {}

    def rotate(store):
        key_hash = _find_key(store, wanted, tenant_id, team)
        if key_hash is None or not isinstance(store[key_hash], dict):
            return False, None
        entry = store[key_hash]
        restricted, own = _caller_rights(store, caller)
        if restricted and key_hash != caller.key_hash:
            reason = _could_not_create(store, entry, own, caller)
            if reason:
                raise KeyRightsRefused(reason)
        if is_expired(entry):
            raise ValueError("this key has expired and cannot be rotated: create a new one")
        tenant = entry.get("tenant_id", "default")
        raw, new_hash, metadata = _rotated_key(entry, {key_hash: entry}, tenant)
        cidrs = _tenant_allowlist(store, tenant)
        if cidrs:
            metadata["ip_allowlist"] = cidrs
        found["tenant"] = tenant
        old_view = key_view(key_hash, store.pop(key_hash))
        store[new_hash] = metadata
        return True, (raw, new_hash, metadata, old_view)

    result = _mutate_store(rotate, "", announce=False)
    if result is not None:
        _announce_change(found["tenant"])
        logger.info("Rotated proxy key %s -> %s tenant=%s", result[3]["key_id"],
                    key_id(result[1]), found["tenant"])
    return result
