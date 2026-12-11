# Configuration Reference — `config/config.yaml.template`

All parameters are externalised in `config.yaml`, hot-reloaded every 60 seconds with no restart.
A reload that cannot be read, or that has no top-level section the running config has (as a
partly written file would), is not applied: the running config stays, the proxy logs an error
and counts it in `token_opt_config_reload_failures_total`. Removing a whole section takes a
restart.

- **Local Docker:** edit `config/config.yaml` directly (mounted into the proxy container).
- **GCP:** the proxy reads `config.yaml` from GCS — modify and re-upload:
  `gsutil cp config/config.yaml gs://<bucket>/config/config.yaml`

Per-group parameter files under `config/params/` are merged into this config alphabetically at
startup (`params_dir`), so a group's tuning can live in its own file. Put group settings under
`groups:`, naming only the keys you change (for example `groups: {g22_deduplication: {enabled:
false}}`); the group's other keys keep this file's values. A group key set at the top level of a
params file is read by nothing, and the proxy logs a warning. This reference covers the
optimisation groups **G0–G28** (27 implemented; G27 is reserved); the tables below show the most
commonly tuned keys per group, not every field.

**Profile overlays (`CONFIG_OVERLAYS`).** An environment variable naming YAML files,
comma-separated, that are deep-merged over the loaded config in order, after the params files and
before `${VAR}` expansion, on every load and hot reload. An overlay states only what it changes,
at any depth: mappings merge key by key, a list or scalar replaces, and a null (a key with
nothing under it, as in a half-edited file) changes nothing — it never wipes a section. Paths
cannot contain commas. Unset, nothing changes. A missing, unreadable or non-mapping overlay fails the load — startup refuses
to start and a hot reload keeps the running config — because an overlay that exists to switch
features off must never be dropped quietly. Such an error is not retried: it is the operator's
to fix, not a storage blip. Shipped profiles live in `config/profiles/` (e.g.
`agentic.yaml`, the gateway-only LITE profile used by `deploy/lite/`: behaviour-changing
optimisations off; teams on, with `rate_limit.spend_cap.enabled` so each team's cap is
enforced, the usage tags recorded, and `key_store.backend: postgres`, so it needs
`DATABASE_URL`).

## Top-level sections

| Section | Purpose |
|---|---|
| `proxy` | Port, log level, CORS, default model |
| `providers` | LLM provider endpoints (keys in Secret Manager — not here) |
| `rate_limit` | G0 request throttling + per-tier/per-tenant limits + optional monthly quota gate |
| `key_store` | Where proxy keys are validated: the blob (file / Secret Manager, default) or Postgres |
| `admin_api` | The admin HTTP APIs (`/admin/keys`, `/admin/routing`): audit requirement, routing overlay polling |
| `retention` | Optional periodic purge of aged `audit_events` / `usage_events` / expired `cache_l2` (default OFF) |
| `groups` | Per-group enable/disable + tuning parameters |
| `savings` | Token-savings **estimate** tuning (reporting only — never billed) |
| `delegation` | Worker presets a caller names with `X-Preset` (see [delegation](#delegation--worker-presets-for-delegated-calls--engine-oss-console-enterprise)) |
| `observability` | Operator-only diagnostics — what a response may disclose about the proxy's own internals |
| `tracing` | OpenTelemetry spans: export, sampling, `X-Trace-ID`, joining a caller's W3C `traceparent` |

### `observability` — the prompt the proxy actually sent

Operator-only, and **not** portal knobs: these govern disclosure, which is a deployment
decision rather than a per-tenant preference.

| Key | Default | Meaning |
|---|---|---|
| `observability.echo_sent_prompt` | `false` | Allow a caller to receive the prompt the proxy actually sent to the provider, echoed under `_token_opt.sent` as `{model, messages, params}` |
| `observability.max_echo_chars` | `200000` | Ceiling on one echo's serialised size; over it the message content is clipped and `truncated: true` is set |

Two gates are required, and neither works alone: the operator sets
`observability.echo_sent_prompt: true`, **and** the caller sends `x_echo_prompt: true` in
the request body (an `x_`-prefixed parameter, stripped before the provider call exactly like
`x_no_cache`). The response then carries:

```json
"_token_opt": {
  "sent": {
    "model": "gpt-4o-mini",
    "messages": [ ... the messages the provider received ... ],
    "params": { "temperature": 0, "max_tokens": 256, "tools": [ ... ] },
    "truncated": false
  }
}
```

**Why it is off by default.** The echoed prompt is what the *provider* received, not what
the caller sent — so it can contain retrieved document chunks (G07), conversation memories
(G10), registry templates (G02) and compression-resolved blocks (G28). Within one tenant
that is that tenant's own data, but on a shared deployment an end user is not necessarily
entitled to everything the retriever pulled, so a tenant must not be able to switch
disclosure on with a request parameter alone. The provider credential is never included:
the echo is built from the outgoing parameter set, never from the adapter's connection
kwargs.

**What it is for.** Every optimisation acts on the prompt, so the prompt is the only place
its defects are visible — and it was the one thing no artefact kept. Turn it on when
diagnosing "the model answered as if it had not been told X".

**Limitations, both deliberate:** streamed responses carry no `_token_opt` at all, so they
carry no echo; and the native Anthropic (`/v1/messages`) and Gemini
(`:generateContent`) ingress routes drop `_token_opt` when re-serialising, so the echo is
available on the OpenAI route only. A request served from cache, bypassed, or refused by the
guardrails never reached a provider — those echo `"sent": null` with a
`sent_skipped_reason`, rather than implying a prompt was sent.

### `observability.stream_cost_event` — the actual cost of a streamed call

| Key | Default | Meaning |
|---|---|---|
| `observability.stream_cost_event` | `false` | End each completed stream with its actual cost as an SSE comment frame |

A served (2xx) non-streamed completion carries its actual cost in the `x-tokenlean-cost-usd`
header (USD, 6 dp; `0.000000` when no provider was paid — a cache hit, bypass or block). It is
not on the `202` of a deferred batch request, the batch-results poll, or error responses. A
stream cannot: headers go out before the first chunk. With this key `true`, a stream that completes
ends with one extra frame, just before its terminator (`data: [DONE]` on the OpenAI route;
after `message_stop` on Anthropic, after the last chunk on Gemini, after `response.completed`
on Responses):

```
: x-tokenlean-cost {"request_id":"6f0c…","cost_usd":"0.000412","usage":"reported"}
```

`usage` is `reported` when the provider sent a usage chunk and `estimated` when it did not.
It is an SSE **comment**, which SSE parsers (the OpenAI, Anthropic and Google SDKs, browser
`EventSource`) skip, so SDK callers see exactly the events they saw before; a client reading
the raw stream reads the cost. A cached or short-circuited answer sent as a stream carries the
frame too (without `usage`). A stream that fails, or that the client abandons, carries none.
The value must be the boolean `true` — a string does not switch it on.

### Per-tenant configuration precedence

At request time the effective config for a tenant resolves in this order (most specific wins):

1. **`tenants.<id>` YAML block** — operator-only escape hatch in the main config. Merged
   after the portal's overrides, so the operator's value wins where both set a key.
2. **`tenant_configs` (Postgres)** — per-tenant overrides written by the customer portal
   (G-group knobs, default model, cascade tiers). Deep-merged into the base config;
   propagates within ~60 s (in-process TTL cache).
3. **Base config** — this file (+ `params_dir` files), the platform defaults.

A tenant's default-model override sets both `proxy.default_model` and
`proxy.fallback_request_model`; cascade-tier overrides set the head model of
`groups.G6_routing.tiers.<simple|medium|complex>` and win over `tiers_by_provider` for
that tenant's requests. Provider **keys** are never part of
config — per-tenant keys (BYOK, commercial layer) live encrypted in `tenant_provider_keys`
and resolve per (provider, tenant) through `providers/key_resolver.py`. The OSS default
resolver uses the global `LLM_KEY_<PROVIDER>` env / Secret Manager keys, so self-host
behaviour is unchanged. `LLM_KEY_<PROVIDER>` is read on every lookup; a key read from Secret
Manager is reused for `LLM_KEY_CACHE_SECONDS` (env var, default `60`), as is a secret that
does not exist or cannot be read, and a lookup that misses the cache runs off the event loop.
If Secret Manager cannot be reached, the read is retried within seconds and the last key it
gave is still served. So a rotated or newly added platform key takes up to that long to apply.

### teams — a team level under the tenant

A proxy key can be bound to a **team** of its tenant at issuance (`create_key(team=...)`,
`scripts/issue-key.sh issue --team NAME`; 1–64 characters of `A-Z a-z 0-9 . _ -`, not
`default`). A request's team is, in order: the key's team binding; else, for a key issued
with `gateway: true`, its `X-Team` header; else `default` (no team). The binding wins over
any header. The team is written to `usage_events.team` and returned by `/admin/usage-export`
(whose records also carry `user_id` and `cost_actual_usd`, a config-priced estimate),
used as the `team` metric label (bounded by `G18_observability.label_values.team`), and
selects `rate_limit.per_team` limits. A team-bound key's `/admin/usage-export` returns **only
its own team's rows** of its own tenant, whatever the body or query string asks for, and with no
user identity in them (the `billing.metering.tags.tenant_only_keys` tags — default `user` — are
removed and any `user_id` is blanked); a key with
no team binding keeps the whole-tenant view (an admin key, its cross-tenant view).
A team-bound key is **refused (403)** on every route that covers the whole tenant or more: the
portal, billing, GDPR, webhooks and document upload routes, the operator console,
`/admin/tool-governance` and `/admin/alert-webhook`. A team-bound **admin** key is not a platform
admin: `X-Tenant-ID` and `x_rag_collection` are ignored and another tenant's batch results are
"not found". It still manages its own team's keys and routing (see "/admin/keys").

Rotating keys: `rotate_tenant_keys_per_binding(tenant)` issues **one new key per binding** — the
tenant's unbound keys and each team, and within either each bound user (see "/admin/keys") — each keeping its team, user, tier, trust flags and extra metadata
(the tenant's IP allowlist and any tenant-wide suspension carry to all), and revokes every old key
in one store write. Of per-key suspensions: a binding with a usable key (unexpired, not suspended)
gets a usable one, and its suspended keys are only revoked, so those secrets are dead for good; a
binding with no usable key gets a suspended key, resumable only by an unbound admin if any of its
unexpired keys was.
Expired keys are revoked and not replaced; a tenant with no unexpired key is refused, changing
nothing. `rotate_tenant_keys(tenant)` keeps its single-key result for a tenant whose unexpired keys
share one binding, and refuses, changing nothing, for a tenant with several.
Both take an optional `caller` (`RotationCaller(key_hash)`; `None` as the hash is a portal
session). Without one (the operator) each binding copies its newest usable key, as above. With one,
the caller's binding copies the caller's **own** key, and a caller that is not an unbound admin key
is refused (`KeyRightsRefused`, changing nothing) when the rotation would replace an unexpired admin
or gateway key other than its own; `rotate_tenant_keys_per_binding` also refuses such a caller
when the tenant's keys span more than one binding (it would receive every binding's raw key). The
portal's `POST /portal/proxy-key/rotate` always passes its caller, so a plain key or a session gets
**403** there instead of an admin or gateway key. `rotate_key(key_id, caller=...)` refuses such a
caller a key it could not have created (a trust flag, another tier, a user in
`RotationCaller.reserved_users`, a user who holds a key of the tenant outside the key's team, a
field outside what create sets), its own key excepted.

A team's settings live under `teams.<team>` (in this file, or in the tenant's own
`tenant_configs` overrides), with the operator's `tenants.<id>.teams.<team>` merged over them.
**Quote team names in YAML**: an unquoted `4421` is read as a number (still matched by its text),
but an unquoted `no`, `on`, `yes` or `off` is a boolean and never matches a team; every team key
that is not text is named in a warning.

```yaml
teams:
  payments:
    monthly_spend_cap_usd: 50      # the team's own monthly USD ceiling
    config:                        # merged over the tenant's config for this team's requests
      groups:
        G5_cache: {cache_scope: tenant+model}
      proxy:
        default_model: gpt-4o-mini
```

| Key | Description |
|---|---|
| `monthly_spend_cap_usd` | The team's monthly USD cap, checked by G00 while `rate_limit.spend_cap.enabled` is on (same `grace_pct` and `exempt_tenants` as the tenant cap) against the team's own counter `t:<tenant>:team:<team>:spend:<YYYYMM>`. Over it: **429 `team_spend_cap_exceeded`** (`Retry-After: 86400`) before any provider call, and a `team_spend_cap.reached` event; `warn_pct` fires a one-shot `team_budget.threshold`. The tenant cap still applies to the team's requests. Absent or `0` = no team cap. **Negative, NaN, infinite or not a number = invalid**: the team's requests are refused (429 `team_spend_cap_exceeded`, message "misconfigured", `Retry-After: 3600`) with a warning, never treated as no cap. |
| `config` | An overlay deep-merged over the tenant's config for the team's requests, with the `CONFIG_OVERLAYS` rules (mappings merge, a null changes nothing). It is applied after the tenant's `tenant_configs` overrides and **before** the operator's `tenants.<id>.groups` overlay, so an operator pin always wins. Limits, each dropped entry named in a warning: only the **`groups`** and **`proxy`** sections may change (so a team cannot lift a cap, switch off a gate, change metering or add a provider); **never** the groups G00 (rate limiting), G17 (loop and budget control) or G29–G32 (trust & safety), under any spelling of their key; and never a mapping replaced by a scalar or list (`G5_cache: false` is dropped — every group block must be a mapping). A team's setting is treated as the tenant's own choice. G05 folds a fingerprint of the applied overlay into its cache keys, so an answer produced under one team's overlay is never served to a request under another overlay or none; teams without an overlay share the tenant's cache as before. |

The `default` team never has settings, a cap or an overlay: a deployment that binds no key to a
team and has no `teams:` block behaves exactly as before.

### users — a monthly spend cap per person

A **person** is the user a proxy key is bound to (`user` on `POST /admin/keys`; see "/admin/keys").
Their cap is `users.<user>.monthly_spend_cap_usd`, and `tenants.<tenant>.users.<user>` wins over
it for that tenant. `<user>` is matched exactly as it is bound to the key (case included). Both are
also settable over HTTP (see "/admin/routing").

```yaml
users:
  alice@example.com: {monthly_spend_cap_usd: 25}
tenants:
  ACME-PRD-01:
    users:
      bob@example.com: {monthly_spend_cap_usd: 100}
```

The cap is checked by G00 while `rate_limit.spend_cap.enabled` is on (same `grace_pct` and
`exempt_tenants` as the tenant cap) against the person's own counter
`t:<tenant>:user:<tag>:spend:<YYYYMM>` (an e-mail address, or a name shaped like a digest, is stored
there as its digest), after the
tenant's cap and the team's, which still apply. Over it: **429 `user_spend_cap_exceeded`**
(`Retry-After: 86400`) before any provider call. Absent or `0` = no cap for that person.

It **fails closed**, unlike the tenant and team caps, which admit a request when their counter cannot
be read: with a cap set for a person, an unreadable counter refuses their request (429, "could not
be checked", `Retry-After: 60`), and so does a negative, NaN, infinite or non-numeric cap
("misconfigured", `Retry-After: 3600`). So does an entry that is not a block (`alice: 25`). A person
with no cap is not affected. **Quote user ids in YAML**: an unquoted number is still matched by its
text, with a warning.

Like the tenant's and the team's, the cap is **soft**: a call's cost is added to the counter after
the answer, so calls in flight are not counted yet, and a counter write the store refuses is logged
as a warning (`spend counter bump failed`) and that call's cost is never counted.

It follows the key's binding, never a request header: `X-User-ID` cannot change it, and a key bound
to nobody (including one an admin issues without `user`) has no person cap, though the team's and
the tenant's still apply. Every user-bound key of one person shares one counter, and spend is counted
whether or not a cap is set, so a cap added mid-month counts the month so far. The portal's docs
chat called with a user's key counts as that user (over a cap it answers the same 429); asked from
a signed-in portal session it has no key and no person cap. The counter holds
only spend recorded since this release was deployed. It sends no `spend_cap.reached` or warning
event.

### key_store — where proxy keys are validated

```yaml
key_store:
  backend: blob            # blob (default) | postgres
  refresh_seconds: 5       # postgres: each replica re-reads every key this often (min 5)
  max_stale_seconds: 300   # postgres: refuse every key (503) after this long unrefreshed; 0 = never
```

| Key | Default | Description |
|---|---|---|
| `backend` | `blob` | `blob`: the local JSON file (`LOCAL_PROXY_KEYS_FILE` / `STORAGE_BACKEND=local`) or the Secret Manager secret, exactly as before; an absent section means it. `postgres`: the `proxy_keys` table (needs `DATABASE_URL`), which has no size limit and serialises writers across replicas. On first wiring the blob's keys are copied in once, into an empty table only and never a revoked hash. Chosen at startup; changing it takes a restart. A value the proxy cannot use (a typo) refuses to start. |
| `refresh_seconds` | `5` | `postgres`: how often each replica re-reads every key. A key revoked or rotated through one replica is refused **within `refresh_seconds`** by every replica — in the common case immediately by the replica that made the change (a full re-read already in flight there can briefly bring it back until the next one). |
| `max_stale_seconds` | `300` | `postgres`: a replica that has not managed to re-read the table for this long answers **503** to every key until it does, so a revocation is never honoured later than this, even while the database is unreachable. `0` keeps serving the last snapshot (the blob backends' behaviour). Must be `0` or at least twice `refresh_seconds`. |

With `postgres`, the proxy refuses to start when `DATABASE_URL` is not set; no key validates until
the database is wired (requests get 503; the blob is not consulted, since a key revoked in Postgres
may still be in it), and `/health` lists `key_store` under `not_wired` meanwhile. **The blob
backends do not serialise writers across processes**: with more than one replica or worker, two key
writes at the same moment (through `/admin/keys` on different replicas) can lose one of them; use
`postgres` there. The blob backends are unchanged: a revocation reaches other replicas
within `KEY_FILE_CHECK_SECONDS` (local file, default 1 s) or `KEY_SECRET_CHECK_SECONDS` (Secret
Manager, default 5 s), and each replica reloads at least every `KEY_CACHE_TTL_SECONDS` (300 s). That
is not a bound on staleness: while the store cannot be read, a replica keeps serving the last copy
it read, for as long as that lasts. A host that installs
its own Postgres store (`PROXY_KEYS_BACKEND=postgres`, the commercial deploy) keeps `backend: blob`
here. Tables: `infra/migrations/proxy_keys.sql` (down: `infra/migrations/down/proxy_keys.sql`,
destructive).

### /admin/keys — proxy keys over HTTP

Admin proxy keys only (the `/admin/tool-governance` rule). An admin key **with no team binding**
manages every tenant's keys; an admin key **bound to a team** manages only its own team's keys of
its own tenant (owner decision 82's scoping): its listing is that team's whatever the query says,
a create naming another tenant or team, asking for `admin` / `gateway` or a `tier` other than its
own (it defaults to its own: the tier selects the rate card, quota and limits), binding a `user`
who already holds a key of the tenant outside that team (another team's or a tenant-level key), or
binding a `user` listed in `rate_limit.per_user` (a global map: the binding would select that limit;
an unbound admin key may) is refused (403), and another team's key is "not found" (404). Keys are named by their **`key_id`**, the first 16 hex
characters of the key's sha256 (a longer prefix up to the whole hash also works). The raw key is in
the response **exactly once** — on create and on rotate, with `Cache-Control: no-store` — and the
store keeps only its hash; a listing shows neither.

| Method and path | Request | Success |
|---|---|---|
| `POST /admin/keys` | `{tenant_id, team?, user?, tier?, label?, admin?, gateway?, expires_at?}` — `tenant_id` required for an unbound admin key (a team-bound one defaults to its own tenant and team); `team` 1–64 of `A-Z a-z 0-9 . _ -`, not `default`; `user` 1–128 of `A-Z a-z 0-9 . _ @ + -`; `tier` `free` (default) or `enterprise`; `label` 1–128 printable ASCII; `expires_at` an ISO 8601 time with an offset, in the future (see below); unknown fields refused | **201** `{key, key_id, tenant_id, team, user, tier, admin, gateway, suspended, key_suspended, label, created_at, expires_at, notice}` |
| `GET /admin/keys?tenant_id=&team=&user=` | optional filters | **200** `{keys: [{key_id, tenant_id, team, user, tier, admin, gateway, suspended, key_suspended, label, created_at, expires_at}], count}` |
| `DELETE /admin/keys/{key_id}` | — | **200** `{revoked: true, key_id, ...}` |
| `POST /admin/keys/{key_id}/rotate` | — | **200** `{key, key_id, replaced_key_id, ...}`: a new key with the same tenant, team, user, tier, trust flags, label and extra metadata (and the tenant's IP allowlist and the key's suspension); the old key is revoked in the same store write |
| `POST /admin/keys/{key_id}/suspend` | — | **200** `{key_id, ..., suspended: true, key_suspended: true, ...}` (the key's listing view). The key is refused with **403** `API key suspended` until resumed; nothing is revoked. An admin key cannot suspend itself (**403**) |
| `POST /admin/keys/{key_id}/resume` | — | **200** the key's view with `key_suspended: false` (`suspended` stays `true` while the whole tenant is suspended) |

Errors: **401** no or invalid key; **403** not an admin key, a team-bound admin key reaching
outside its team, or one rotating a key of its team it could not have created (an admin or gateway
key, another tier, a user listed in `rate_limit.per_user`, a user who holds a key of the tenant
outside the team, a field it cannot set), its own key excepted; **404** no key with that id in the caller's scope (also a malformed id);
**409** an id prefix that names more than one key; **413** a body over 1 MiB; **422** an invalid body,
`{"detail": {"error": "invalid_request", "errors": [{"field", "message"}]}}`; **503** the key
store is unavailable, or the audit log is not wired (below).

**Expiring keys.** `expires_at` is optional; without it a key never expires. It is stored and
shown in UTC (`null` when none). From that instant the key is refused with **401** `API key
expired`: each replica compares it with its own clock on every request, so there is no refresh or
cache delay (keep the replicas' clocks synchronised). A request already admitted, and a request
already queued for batch, still complete. It cannot be changed afterwards: issue another key.
Rotating one key keeps its expiry and an expired key cannot be rotated (**422**); a tenant-wide
rotation ignores expired keys and takes an expiry only where every unexpired key of that binding
has one. **An expiring key cannot rotate keys**: `POST /admin/keys/{key_id}/rotate` and
`POST /portal/proxy-key/rotate` answer **403**, since the new key could outlast or outrank it (a
portal session is not affected). An expiring *admin* key can still issue keys with
`POST /admin/keys`, ones that do not expire included. An expired key stays
listed until it is revoked, so revoke short-lived keys (and prefer `key_store: postgres` when
issuing many). **A replica running an older release does not know `expires_at` and accepts the key
after it**: finish upgrading every replica before relying on it, and revoke expiring keys before a
rollback.

**Suspending one key** is reversible and separate from the tenant-wide suspension:
`suspended` in a view is true when either applies, `key_suspended` only for this one, and neither
lifts the other. A suspension set by an unbound admin can be resumed only by an unbound admin (a
team-bound one gets **403**); rotating a suspended key gives a suspended key. A tenant-wide
rotation keeps a per-key suspension only where the binding has no usable key (see "Rotating keys"
under "teams"). It suspends a key,
not a person: an admin who may issue keys can issue another one. The replica that took the call
refuses the key at once; the others within the key store's refresh time (`key_store:
postgres`: `refresh_seconds`, 5 s by default; a local key file: 1 s; Secret Manager: 5 s). While a
replica cannot read the store, `postgres` bounds the delay at `max_stale_seconds` (then 503); the
blob backends have **no bound**: it keeps serving the last copy it read until a read succeeds. A
replica still running an older release ignores `key_suspended`: finish the upgrade before
relying on it. Suspending and resuming write `proxy_key.suspended` / `proxy_key.resumed`.

A key bound to a **user** is that user: the request's `user_id` and G00 rate-limit principal
(`rate_limit.per_user`), and an `X-User-ID` override does not apply to it, as no `X-Team` applies
to a team-bound key. Every change writes one `audit_events` row (`proxy_key.created`,
`proxy_key.revoked`, `proxy_key.rotated`) for the key's tenant, `user_id` = the actor
`admin-key:<tenant>[:team=<team>]:key=<key_id>`, `details` = the key's ids and binding — never
the key or its hash. `scripts/issue-key.sh --api URL` drives this API (the admin key from
`TOKENLEAN_ADMIN_KEY`, never the command line: set it with `read -rs TOKENLEAN_ADMIN_KEY`; a
plain-http URL to another host needs `--insecure`). Without `--api` the script writes only the
Secret Manager blob, and `issue` / `revoke` then need an explicit `--backend blob`: the script cannot
see `key_store.backend: postgres` in the proxy's config.

| Key | Default | Description |
|---|---|---|
| `admin_api.require_audit` | `true` | Refuse admin changes (`/admin/keys`, `/admin/routing`) with **503** while the audit log is not wired (`DATABASE_URL` unset or the database not reached yet), so no change goes unrecorded. `false` allows them; the would-be audit row is then logged as a warning. A row that fails to write after the change is logged at ERROR with its content. |

### /admin/routing — routing rules and team and person limits over HTTP

An admin-managed **fragment** of this config — routing rules and team and person limits — set over HTTP,
validated, versioned and applied without a restart. It is an overlay: deep-merged over the
loaded config (this file, the params files and `CONFIG_OVERLAYS`) with the `CONFIG_OVERLAYS`
rules (mappings merge key by key, a list or scalar replaces). It may hold only these paths, which
are where the proxy already reads routing and team limits:

```yaml
groups:
  G6_routing: {...}                    # routing for every tenant
rate_limit:
  per_team: {<team>: {requests_per_minute, requests_per_hour}}
teams:
  <team>: {monthly_spend_cap_usd, config: {groups: {G6_routing: {...}},
                                           proxy: {default_model, fallback_request_model}}}
users:
  <user>: {monthly_spend_cap_usd}      # a person's cap (see "users")
tenants:
  <tenant>:
    groups: {G6_routing: {...}}        # one tenant's routing (tier -> model map, rules)
    teams:  {<team>: {...}}            # one team of one tenant: same block as teams.<team>
    users:  {<user>: {...}}            # one person of one tenant: same block as users.<user>
```

An older release does not know `users`: it refuses the whole stored version, team caps and routing
included. Upgrade every replica before putting `users` in a fragment, and take it out before rolling
back.

`G6_routing` here may set `enabled`, `tiers`, `tiers_by_provider`, `rules`, `strategy`,
`strategy_weights`, `canary_pct`, `on_unreachable_tier`, `on_unconfigured_model`,
`allow_escalation_above_requested`, `max_escalation_cost_usd`, `cascade_confidence_threshold` and
`expected_output_tokens_estimate`, with the meanings in "G6_routing" below. A tier -> model map per
tenant is `tenants.<id>.groups.G6_routing.tiers`, per team
`tenants.<id>.teams.<team>.config.groups.G6_routing.tiers`; a route chosen by a request header (for
example a data classification an agent framework sends as `X-Agentic-Classification`) is a G6 rule
matching `params: {x_agentic_classification: [...]}`. Team limits are `monthly_spend_cap_usd` (see
"teams") and `rate_limit.per_team`.

**Validation.** A fragment is checked whole before anything is stored: types and ranges, models
offered by a configured provider (`providers[].models` or `model_prefixes`), provider names, rule
ids unique, regex patterns compiled and free of nested repeats, team names and tenant ids, no
nulls, no NUL character or lone surrogate in any key or string, every number within ±10^15, at most
256 KiB. **Refused at any depth**: the protected groups a team overlay can never
change either — G00 (rate limiting), G17 (loop and budget control), G29–G32 (trust & safety) —
under any spelling of their key; every other group; any section or key not listed above (so
`rate_limit` beyond `per_team`, `providers`, `billing`, the judge / RouteLLM / Jev URLs, which decide
where prompt text is sent). An invalid fragment gets **422** listing every problem with its path —
`{"detail": {"error": "invalid_fragment", "errors": [{"path": "groups.G6_routing.tiers.simple[0]",
"message": "model 'x' is not offered by any configured provider"}]}}` — and nothing is stored or
applied. Strings are taken literally: no `${VAR}` expansion.

**Versions and hot apply.** Every apply and rollback is a new row of `routing_overlay_versions` in
Postgres (`DATABASE_URL`), with who (`admin-key:<tenant>:key=<key_id>`), when and an optional
comment; nothing is overwritten. A write holds a transaction advisory lock, and may name the version
it expects to replace (`expected_version`; otherwise **409** with `current_version`), so two admins
on different replicas cannot overwrite each other unseen. **A control plane should always send
`expected_version`** (the `version` it last read): without it, a PUT replaces whatever is current. The replica that stored a version applies
it at once; every other replica checks the latest version (number and fragment sha256) every
`admin_api.routing.poll_seconds` (default `5`) and applies a new one when it sees it — so a change
is live everywhere within that interval. Applying swaps the process config object: a request
already in flight finishes with the config it started with. Each replica re-checks a stored
fragment's shape before applying it and refuses (keeping its current version, with an error log)
one that reaches a protected group (logged once). A replica that could not read or apply the latest
version (the database down at startup, or a refused row) lists `routing_overlay` under `/health`'s
`not_wired` until it can, since until then it serves without the admin-set routing and team limits.
With no version stored, or the empty fragment, the config is
the loaded config object itself — exactly as without this feature. Table:
`infra/migrations/routing_overlay.sql` (down: `infra/migrations/down/routing_overlay.sql`).

| Method and path | Request | Success |
|---|---|---|
| `GET /admin/routing` | — | **200** `{version, fragment, action, applied_by, applied_at, comment, source_version, fragment_sha256, replica_version}` (`version: 0`, `fragment: {}` when none; `replica_version` is the version this replica runs) |
| `PUT /admin/routing` | `{fragment, expected_version?, comment?}` | **200** the new version, as above |
| `GET /admin/routing/history?limit=50&before=<version>` | `limit` 1–200 | **200** `{versions: [...newest first], next_before}` |
| `GET /admin/routing/versions/{version}` | — | **200** that version; **404** none |
| `POST /admin/routing/rollback` | `{version, expected_version?, comment?}` — `version: 0` means no overlay | **200** a new version with that version's fragment (`action: rolled_back`, `source_version`), re-validated against today's config (**422** if it no longer is valid); **404** no such version |

Admin keys **without a team binding** only: the fragment is one document for every tenant, so a
team-bound admin key gets **403** (as does a non-admin key; **401** without a key). **503** when
the database is not wired, the store does not answer, or (`admin_api.require_audit`) the audit log
is not wired. Every change writes one `audit_events` row (`routing_overlay.applied` /
`routing_overlay.rolled_back`) for the caller's tenant, with the version, the previous version, the
rolled-back-to version, the fragment's sha256, the comment and what it reaches (sections, tenants,
teams) — never its values.

| Key | Default | Description |
|---|---|---|
| `admin_api.routing.poll_seconds` | `5` | How often each replica checks for a newer overlay version (minimum 1). Read at every check, so a hot reload changes it. |

### /v1/responses — the OpenAI Responses API

`POST /v1/responses` serves clients that speak only the OpenAI Responses API — the Codex CLI
(`wire_api = "responses"`), the OpenAI SDK's `client.responses` — through the same pipeline as
`/v1/chat/completions`: every provider, every G-group, the same usage row (`protocol` is
`responses`), `X-Agentic-*` tags, team binding, `x-tokenlean-*` headers and stream cost frame.
The proxy key goes in `Authorization: Bearer`. The request is translated to the chat shape on the
way in; the answer goes back as a Response object (`stream: false`) or as Responses SSE events
(`stream: true`). The route is always on; its settings are under [`ingress`](#ingress).

**Stateless.** No response is stored. `previous_response_id`, `conversation`, `background: true`
and a stored `prompt` get a 400 that names the field: send the whole conversation in `input` each
turn, as Codex does. `store` is accepted, and the answer always says `store: false`. Every other
path under `/v1/responses/` (retrieve, delete, cancel, `input_items`, `compact`, `input_tokens`)
answers 404.

| Request field | Becomes |
|---|---|
| `instructions` | a system message, first |
| `input` as a string | one user message. Input with nothing to answer (an empty or blank string, only reasoning items, only system or developer messages, no content parts) gets a 400 `input contains no content` |
| `message` items (`developer` becomes system; `user`, `assistant`, `system`) with `input_text` / `output_text` / `refusal` / `input_image` (URL or data URL) parts | chat messages; all-text parts join into one string, a blank line between parts. A developer message in mid-conversation becomes a mid-conversation system message, which some OpenAI-compatible backends with a strict chat template reject |
| `function_call` / `function_call_output` | the assistant's `tool_calls` (`call_id` kept as the id; consecutive calls in one assistant message) / a `tool` message. An image in a tool output becomes the text `[image omitted: images in tool output are not supported by this gateway]` (the count is logged, never the image), so a session that used Codex's `view_image` stays servable |
| `custom_tool_call` / `custom_tool_call_output` | the same, the free-form `input` wrapped as `{"input": "..."}` |
| `reasoning` items | dropped: their encrypted content is readable only by the model that wrote it |
| `tools` of type `function` | a function tool (`strict` kept) |
| `tools` of type `custom` (Codex's `apply_patch`, with a lark grammar) | a function with one string parameter, `input`, whose description carries the grammar; the call comes back as a `custom_tool_call` item |
| `tool_choice` (`auto`, `none`, `required`, a function or custom tool by name), `parallel_tool_calls` | as they are, when the request has tools (without tools both are left out: a chat provider rejects them alone) |
| `text.format` (`text`, `json_object`, `json_schema`) | `response_format` |
| `text.verbosity` | `verbosity` (dropped for a provider without it) |
| `reasoning.effort` | `reasoning_effort` (G12 and G25 read it; stripped for a model that does not reason) |
| `max_output_tokens` | `max_tokens` (a positive integer, else a 400) |
| `temperature`, `top_p`, `prompt_cache_retention`, `safety_identifier`, `user`, `service_tier` | the chat parameter of the same name |
| `prompt_cache_key` | the provider's cache key, as `sha256("responses|<tenant>|<key>")` cut to 32 hex characters: the same key gives the same digest, so caching works, but the client's id (Codex: its thread id) is not sent. G21 may still set its own, as on the chat route. `ingress.forward_prompt_cache_key: true` sends the value as it is |
| `stream` | `true` or `false`; anything else is a 400 |
| `store`, `include`, `stream_options`, `max_tool_calls`, `metadata`, `client_metadata` | accepted, never sent upstream (`metadata` is echoed in the Response) |
| `previous_response_id`, `conversation`, `background`, `prompt`, `truncation: auto`, `top_logprobs` | a 400 naming the field |
| any other field | dropped, its name logged, unless listed in [`ingress.extra_allowed_params`](#ingress) |

Also refused with a 400 that names the field: a tool other than `function` or `custom` (`namespace`,
`web_search`, `file_search` and the other hosted tools), an `item_reference` or any item type it
cannot carry, an `input_file` part (in a message or a tool output), and an `input_image` given by
`file_id`.

**Privacy.** These request headers, which identify the client, its user, machine, session or
thread, are kept from the pipeline entirely: `originator`, `user-agent`, `session-id`, `thread-id`,
`conversation-id`, `x-client-request-id`, `chatgpt-account-id`, `openai-organization`,
`openai-project`, and every `x-codex-*`, `x-openai-*` and `x-stainless-*` header. `client_metadata`
never becomes a parameter. So none of them reaches a provider, a routing rule or a log. No
request header reaches a provider in any case (the provider call carries none of them), so for
`user-agent`, `originator`, `session-id` and `thread-id` this is defence in depth. Operators add
their own with `ingress.private_headers`. Codex's thread id also arrives as `prompt_cache_key`,
which goes to the provider only as a tenant-scoped digest (above). `traceparent` and the
`X-Agentic-*` headers are read as on every route.

**Output.** One item per thing the model produced, in order: a `reasoning` item (when the provider
streams reasoning text), the assistant `message` (`output_text`), then a `function_call` per tool
call, or a `custom_tool_call` (with the unwrapped `input`) for a tool the request declared
`custom`. The Response `id` is `resp_` followed by the proxy's request id without its dashes. A
stream is these SSE events, each an `event:` line and a `data:` line with a `sequence_number`.
`response.created` and `response.in_progress` carry a skeleton Response (`instructions` null,
`tools` empty); the terminal event carries the whole one. A stream silent for
`ingress.responses.keepalive_seconds` gets a `: keepalive` comment between events.

| Event | When |
|---|---|
| `response.created`, `response.in_progress` | first |
| `response.output_item.added` | an item starts; a tool call as soon as its name arrives |
| `response.reasoning_text.delta`, `.done` | reasoning text, live |
| `response.content_part.added`, `response.output_text.delta`, `response.output_text.done`, `response.content_part.done` | the message's text, live |
| `response.function_call_arguments.delta`, `.done` | a function call's arguments, live; `.done` when the stream ends |
| `response.custom_tool_call_input.delta`, `.done` | a custom tool call's input, whole, when the stream ends (on the wire it is JSON-wrapped; the keepalive covers a long one) |
| `response.output_item.done` | an item ends: every item gets one |
| `response.completed` | last, with the whole Response and its `usage` |
| `response.incomplete` | last instead, when the answer hit `max_output_tokens` (`incomplete_details.reason`). A content-filter finish, such as a G29/G30/G31 block served as a refusal, ends with `response.completed`: a client like Codex retries an incomplete response, and each retry would be another billed block |
| `response.failed` | last instead, when the provider failed (`error.code` `server_error` or `rate_limit_exceeded`): never a stream that just closes. The text or reasoning so far is closed first (`response.output_item.done`, status `incomplete`); a half-streamed tool call is never closed, so a client cannot run it |

`usage` carries `input_tokens`, `input_tokens_details.cached_tokens` (cache reads),
`input_tokens_details.cache_write_tokens` (cache writes, when the provider reports them),
`output_tokens`, `output_tokens_details.reasoning_tokens` and `total_tokens`; it is null when the
provider reported none. A refusal before the stream starts uses the OpenAI error envelope
(`error.type` `invalid_request_error`, `authentication_error`, `permission_error`,
`rate_limit_error` or `server_error`), with `Retry-After` kept on a 429. G13 never defers a
Responses request: the route admits no `batch_topic` (unless an operator lists it in
`ingress.extra_allowed_params`).

Lost in translation to a chat provider: encrypted reasoning carried between turns, and
grammar-constrained output for custom tools (the grammar is only described to the model). A
native pass-through to providers that speak the Responses API, which would keep both, is a planned
follow-up.

### rate_limit extras

| Parameter | Default | Description |
|---|---|---|
| `tiers.<tier>` | `{}` | Per-pricing-tier rps/rph defaults (`requests_per_minute`, `requests_per_hour`) |
| `per_tenant.<id>` | `{}` | Per-tenant overrides (most specific after `per_user`/`per_team`). Every override (`per_user`, `per_team`, `per_tenant`, `tiers`) is merged over `default`, so one that sets only `requests_per_minute` keeps the default `requests_per_hour` |
| `quota.enabled` | `false` | Monthly request-quota gate from `billing.rate_card.<tier>.included_requests` — 429 `quota_exceeded` past the cap. OSS default OFF |
| `quota.grace_pct` | `10` | Allowance past `included_requests` before rejecting |
| `quota.exempt_tenants` | `[admin, default]` | Never quota-gated |
| `trial.enabled` | `false` | Per-tenant free-trial gate (N days AND M served-2xx requests, whichever first; a batched request counts when it is queued). Expiry → **402 `trial_expired`**. OSS default OFF; per-tenant state (`status`/`started_at`/`days`/`max_requests`/`generation`) lives in `tenant_configs.config_overrides.trial`, set at runtime by the admin console. Trial requests are flagged on `usage_events` and excluded from invoices |
| `trial.exempt_tenants` | `[admin, default]` | Never trial-gated |
| `trial.sweep_interval_seconds` | `3600` | **[Enterprise]** How often the managed service checks every trial for a warning or expiry that is due while the tenant is not calling (a trial whose days run out). Same events and send-once keys as on a request, so nothing is sent twice. `0` = warnings only on requests. Operator-only |
| `trial.warn_pcts` | `[80, 90]` | %% of the driving dimension at which a one-shot `trial.threshold` webhook fires (per trial generation); exhaustion fires one `trial.expired` |

### retention

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `false` | Master switch for the background purge loop |
| `interval_hours` | `24` | How often the purge pass runs |
| `audit_days` | `0` | Purge `audit_events` older than N days (0 = keep forever; under the restricted database role below, never fewer than 90) |
| `usage_days` | `0` | Purge `usage_events` older than N days (0 = keep forever; clamped to a 400-day billing floor) |
| `cache_l2_expired_cleanup` | `true` | Delete `cache_l2` rows past `expires_at` |

**What the audit log records.** `audit_events` holds configuration changes (admin console,
portal, tenant keys, webhooks) and the G29-G32 security events (entity types and counts,
never content). It does not hold a row per request: the per-request record is
`usage_events`, one row per served request for billing and usage reporting, kept for
`usage_days`. The `audit.enabled` switch (`config/params/audit.yaml.template`) is not read:
it gated a per-request audit row that was never written, and that branch was removed
(2026-10-01).

**Audit-log protection (optional).** By default the proxy's database role owns
`audit_events` and could rewrite it. To have the database stop that, run
`python -m audit.enforcement` from `src/proxy` as the tables' owner (`DATABASE_URL`), with
`RUNTIME_DB_PASSWORD` set: it creates a restricted role (`--role`, default
`tokenlean_runtime`) that can read and insert audit rows but change them only through two
database functions, right-to-erasure pseudonymisation and retention (never a row younger than
90 days). Then point the proxy's `DATABASE_URL` at that role. That role cannot change the
owner's tables, so its startup schema steps skip them: after an upgrade, start the proxy
once with the owner's `DATABASE_URL` (its schema steps then run), re-run the command so
the grants cover any new table, and switch back.

**A read-only login for dashboards.** Grafana (or any reporting tool) should not log in as the
tables' owner. `python -m readonly_role --role tokenlean_grafana --grant tokenlean:usage_events`
from `src/proxy`, as the owner (`DATABASE_URL`) with `READONLY_ROLE_PASSWORD` set, creates or
re-aligns a LOGIN role that reads exactly the tables named (`--grant DATABASE:TABLE,...`,
repeatable) and nothing else: no write, no CREATE, no superuser or role-creation rights, no
role membership, and read-only transactions by default, with a `statement_timeout`
(`--statement-timeout`, 60s) and a connection limit (`--connection-limit`, 20).
`--revoke DATABASE` takes back what it held in a database it should no longer read, and
`--lock-large-objects DATABASE` revokes the large-object write functions from PUBLIC there
(it needs their owner, a superuser; TokenLean uses no large objects). It is idempotent and
waits up to `--wait-seconds` (300) for a database or table that does not exist yet; a wrong
owner password fails at once. Before changing anything it refuses an existing role of that
name with more rights (superuser, CREATEDB, CREATEROLE, REPLICATION, BYPASSRLS, an owner of
any object, CREATE on the database, tables in another schema, a grant option). It means no
table writes, not protection against resource abuse: PUBLIC's defaults (TEMP on the
database; on PostgreSQL 14 and earlier CREATE on schema `public`, which it reports) still
apply. On PostgreSQL 16+ a CREATEROLE owner can only alter roles it administers. The LITE
local stack runs it at every `up --grafana`; the LITE chart's migration hook runs it with
`dashboards.reader.enabled`.

### ip_allowlist

App-level source-IP allowlist (CIDR) for the proxy request path, enforced in core `_authenticate` for the `/v1/*` routes (`net/ip_allowlist.py`). The global list is **off by default** — OSS/self-host is open — and no deploy script turns it on. A tenant's own list is enforced either way.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `false` | Switches on `global_cidrs`. A tenant's own list is enforced whether this is on or off |
| `global_cidrs` | `[]` | CIDRs applied to **all** tenants (e.g. an office / VPN egress) while `enabled` is on. Unioned with each tenant's own list |

A request is allowed iff its source IP is in `global_cidrs ∪ tenant_cidrs`. **Empty global + empty per-tenant ⇒ the tenant is unrestricted.** Per-tenant CIDRs are set from the admin console (`PUT /api/v1/admin/tenants/{id}/ip-allowlist`) and stored in the metadata of every key of that tenant; a key issued to the tenant later, or by rotation, carries the same list. `global_cidrs` is edited here in `config.yaml` (hot-reloaded; the admin console exposes it read-only at `GET /api/v1/admin/ip-allowlist`). The source IP is resolved as [`network`](#network) describes. The old `trust_x_forwarded_for` key is deprecated: while `network.trusted_proxy_hops` is unset it still counts (`true` = 1, `false` = 0) and a warning is logged.

### network

How the caller's address is found, for the IP allowlist and the portal login limits (`net/client_ip.py`). `X-Forwarded-For` is written left to right: a client may put anything in it, and each proxy in front of TokenLean appends the address its connection came from. So the caller is the entry `trusted_proxy_hops` places from the **right**; the left-most entry is never trusted.

| Parameter | Default | Description |
|---|---|---|
| `trusted_proxy_hops` | `auto` | Proxies in front of TokenLean that append to `X-Forwarded-For`. `auto` = 1 on Cloud Run (its front end appends one entry), else 0 (no proxy in front: the socket peer is used). Set 1 behind nginx or a load balancer that appends the peer, and 2 behind Google's external Application Load Balancer, which appends two entries |
| `client_ip_mode` | `enforce` | `observe` keeps the old first-entry address and logs where the new one differs (a rollout step). The `CLIENT_IP_MODE` environment variable overrides it |

The header is ignored (the socket peer is used) when it has fewer entries than `trusted_proxy_hops`, or arrives on more than one line. An entry at that position that is not an IP address is treated as invalid (denied by the allowlist) rather than skipped. The forwarding headers (`X-Forwarded-For`, `X-Real-IP`, `Forwarded`) are removed once the address is resolved, so no handler reads them again and they never reach the request parameters. A trusted forwarder may vouch for the address it saw: when `TRUSTED_FORWARDER_AUDIENCE` and `TRUSTED_FORWARDER_SA_EMAIL` are both set, a request carrying `TokenLean-Client-IP` and a Google-signed ID token for that service account in `TokenLean-Forwarder-Token` uses the vouched address. The managed portal does this; without both variables nothing is vouched.

### ingress

Which request-body fields the OpenAI-compatible endpoint (`/v1/chat/completions`) accepts. It admits the documented Chat Completions parameters, TokenLean's own client parameters (every `x_*` field, plus `workflow_id`, `template_id`, `rag_query`, `session_id`, `user_id` and the rest), and any names listed here. Every other field is dropped, and its **name** is logged (never its value), so you can see if a client relies on one. The Anthropic and Gemini endpoints build their parameters from fixed fields and are unaffected. The Responses endpoint (`/v1/responses`) translates the fields it knows ([/v1/responses](#v1responses--the-openai-responses-api)), drops any other field the same way, and admits the names listed here as the chat parameter of the same name.

| Parameter | Default | Description |
|---|---|---|
| `extra_allowed_params` | `[]` | Extra body-field names to admit, e.g. `["metadata"]`. Global config only — a tenant override cannot extend it |
| `forward_prompt_cache_key` | `false` | `/v1/responses` only. Off, a client's `prompt_cache_key` (Codex sets its thread id) reaches the provider as an opaque digest scoped to the tenant, which keeps caching working; only the boolean `true` sends the client's value as it is |
| `private_headers` | `[]` | `/v1/responses` only. More request headers kept from the pipeline, added to the built-in list: names, or prefixes ending in `*`, e.g. `["x-device-id", "x-corp-*"]`. Case does not matter |
| `responses.keepalive_seconds` | `15` | `/v1/responses` only. A stream that has sent the client nothing for this long sends an SSE comment (`: keepalive`), which clients skip, so an idle timeout does not cut it while the provider writes a long tool call. `0` sends none |

Two limits hold whatever you list: a field starting with `_` (the proxy's internal flags) is never admitted, and litellm call arguments — `api_base`, `base_url`, `api_key`, `extra_headers`, `extra_body`, `fallbacks`, `timeout`, `mock_*` and similar — are stripped again before the upstream call, on every provider path.

### tracing — OpenTelemetry spans and W3C trace context

Set in `config/params/tracing.yaml` (template `tracing.yaml.template`) and read once at startup.

| Key | Default | Meaning |
|---|---|---|
| `enabled` | unset: on when `OTEL_EXPORTER_OTLP_ENDPOINT` is set | Export spans over OTLP gRPC. Off, every span is a no-op and nothing below applies |
| `otlp_endpoint` | `http://jaeger:4317` | The collector; `OTEL_EXPORTER_OTLP_ENDPOINT` wins. TLS unless it starts with `http://` |
| `service_name` | `token-opt-proxy` | The `service.name` resource attribute |
| `sample_rate` | `1.0` | Share of the requests that start a new trace that are recorded; a caller's own sampling decision wins |
| `propagate_trace_id_header` | `true` | Name each request's trace on its response as `X-Trace-ID` |
| `forward_traceparent` | `false` | Send the request span's `traceparent` and `tracestate` to the provider on every call. Only the boolean `true` turns it on |

A request on a model route (`/v1/chat/completions`, `/v1/messages`, Gemini `generateContent`,
`/v1/responses`) is one trace: a request span named `chat <model>` (kind server) that covers the
whole request, the `proxy-pipeline` span under it, and one span per pipeline stage under that.

**Joining the caller's trace.** When the request carries a valid W3C `traceparent` header (and
optionally `tracestate`), the request span is a child of the caller's span: the same trace id, the
caller's span as parent, the `tracestate` carried along. The caller's sampled flag is honoured: with
`-00` the proxy records nothing either, and the response still names the trace in `X-Trace-ID`. A
malformed header (wrong version, length or case, an all-zero id) is ignored and the request starts
a new trace; it is never an error, and neither is a request with more than one `traceparent` header,
which is malformed too (several `tracestate` headers combine). Without the header the request span
is the root of a new trace. `X-Trace-ID` names the caller's trace when the request joined one.
Because an authenticated caller's sampled flag wins over `sample_rate`, callers that sample
everything raise the proxy's export volume accordingly.

**Without a collector.** The trace id of a `traceparent` the propagator would accept is kept even when spans are not
exported (`enabled` off): `usage_events.otel_trace_id` and, with
`G18_observability.langfuse_usage_tags`, the Langfuse trace's `otel_trace_id` metadata record it,
so a caller can join its own trace to its usage rows and Langfuse traces. With export on they
record the exported trace's id (the same id when the request joined the caller's trace).
`X-Trace-ID` is unchanged: it is sent only while spans are exported.

**Attributes.** The request span carries the OpenTelemetry GenAI semantic-convention attributes:

| Attribute | Value |
|---|---|
| `gen_ai.operation.name` | `chat` |
| `gen_ai.provider.name`, `gen_ai.system` | the provider that served, by its OpenTelemetry well-known name: `openai`, `anthropic`, `azure.ai.openai`, `aws.bedrock`, `gcp.gemini`, `x_ai`, `mistral_ai`, `groq`, `deepseek`, `cohere`; a config-only provider reports its own name, or `providers[].semconv_provider_name`. `gen_ai.system` is the older attribute, kept for backends that still read it. TokenLean's own provider name (as `usage_events.provider` records it) is `proxy.provider` |
| `gen_ai.request.model` | the model requested (after a tenant default is applied) |
| `gen_ai.response.model` | the model the provider reported, else the routed model |
| `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens` | summed over every provider call the request paid for; absent when none was made (a cache hit, a bypass, a refusal) |

It also carries `http.response.status_code`, `proxy.request_id`, `proxy.tenant_id` and
`proxy.ingress_protocol`; a 5xx marks it as an error. No prompt or answer text goes on a span.

**Forwarding.** By default no trace id is sent to a provider. With `forward_traceparent: true`,
every model call that serves the request (the primary, a failover target, a cascade tier) carries
`traceparent` (and `tracestate`) naming the proxy's request span as the parent, added to any
headers the provider adapter sets itself. The helper calls some groups make on their own do not
carry it: the G06 judge, the G11 repair call, G09's schema call, the G10 history summary
and an F2 dispatch to a downstream agent.

### proxy
| Parameter | Default | Description |
|---|---|---|
| `port` | `4000` | Proxy server port |
| `api_key_header` | `Authorization` | HTTP header for proxy API key authentication |
| `log_level` | `INFO` | Logging level |
| `cors_origins` | `["*"]` | CORS allowed origins |
| `default_model` | `gpt-4o` | Fallback model when G6 routing is disabled or no tiers configured |
| `default_provider` | `openai` | Provider used when a model matches no `providers[].model_prefixes` (replaces the old hardcoded OpenAI fallback) |

### providers

A list; each entry maps model name prefixes to a provider adapter. 10 first-class providers ship
configured; add more here. See [extensibility.md](extensibility.md) for the full guide.

| Key | Description |
|---|---|
| `name` | Provider name; selects the adapter and the key var (`LLM_KEY_<NAME>` / `llm-key-<name>`) |
| `model_prefixes` | List of model-name prefixes routed to this provider (first match wins). **A model matching no prefix is UNKNOWN**, and G06's disabled/no-ladder path then serves `proxy.default_model` instead — silently swapping the model the caller asked for. Keep every family you send listed here; `o4` was missing until 2026-09-08 and o4-mini requests were served by gpt-4o-mini with the reasoning params stripped. |
| `api_base` | Endpoint override (required for Azure and for `openai_compatible` providers) |
| `adapter: generic` | Use the config-only `GenericLiteLLMAdapter` (no dedicated adapter class) |
| `litellm_prefix` | Generic mode A: route the model as `<prefix>/<model>` via LiteLLM |
| `openai_compatible: true` | Generic mode B: route via LiteLLM's OpenAI path using `api_base` |
| `api_version` | Azure only — API version |
| `aws_region` | Bedrock only — AWS region (auth via SigV4 env creds, no API key) |
| `supports_reasoning` | Generic: opt in to reasoning-param injection (default off) |
| `reasoning_models` | Optional list narrowing which of this provider's models actually reason. Every Claude model reports reasoning-capable by default, so this is the only way to say "my simple tier must not think" on a provider where reasoning is a request parameter rather than a separate model. Never widens: a model the adapter rejects stays rejected. |
| `can_disable_reasoning` | Generic only: assert that omitting the reasoning param genuinely stops this endpoint reasoning. Default `false` so the proxy under-claims rather than reporting a saving it cannot demonstrate. |
| `no_reasoning_params` | Params the proxy's own summary calls (G10 history compaction, G26 context budget) add to ask this provider not to reason, merged into the call as written, e.g. OpenRouter `{extra_body: {reasoning: {enabled: false}}}` (shipped in the template). Without it the adapter's own `off` mapping is used (Gemini `thinking_budget: 0`; nothing for Anthropic and OpenAI). Never applied to the caller's own requests. |
| `min_cacheable_tokens` | Smallest prompt this provider will cache a prefix for; `0` (the default for a provider that omits it) leaves every dependent feature inert. Consulted only when `groups.G1_compression.preserve_cacheable_prefix` is on. |
| `min_cacheable_tokens_by_model` | Per-model override of the above. **Every key is a prefix match, with or without a trailing `*`** — `gpt-4o` also matches `gpt-4o-mini`, so list the more specific model too when the two differ. The longest matching key wins. Needed because at least one provider's minimum is model-dependent, so a single per-provider number is wrong for part of its catalog. |

The shipped values for both come **from provider documentation, 2026-09** — not from a
measurement of ours. Verify them against your provider's current docs before turning
`preserve_cacheable_prefix` on. Providers also differ in *what* the minimum is measured
over: some measure the entire serialized prompt prefix, while a marker-based provider
measures only the block up to its last cache-control marker (its tools and system
prompt). That distinction is owned by the provider adapter, not by configuration.
A marker-based provider caches **nothing** until its marker is enabled
(`groups.G21_cache_alignment.providers.<name>.marker`, default off), so with the marker
off it reports no cacheable span at all and the guard stands down — it will not hold
tokens back for a discount that cannot arrive.

`pricing:` is a flat map of `model-fragment → {input, output}` (USD per 1k tokens, reporting only —
billing is per-request); add a row per new provider model.

Optional per-provider `resilience:` sub-block overrides the top-level `resilience:` defaults
(see below) for that provider — e.g. trip a flakier provider's breaker sooner.

### resilience  *(#1 provider failover — top-level section)*

Wraps the two live request paths (non-streaming and streaming `/v1/chat/completions`) with a
circuit breaker, transient-error retry, a per-tenant connection cooldown, and failover to
configured fallback models. Signal scoping keeps tenants isolated: **429s** (rate limits — a
property of the tenant's key) set only that tenant's cooldown and never feed the breaker;
**5xx/timeouts** (true provider health) feed the global per-provider breaker only. Gates
**fail open** — the last viable target is always attempted, so a request is never rejected
without a real provider attempt. Disabled (or omitted) → one attempt, provider error surfaced
(behaviour-preserving). Breaker/cooldown state is per worker (in-process); hot-reloaded values
apply immediately. The G06 tier-cascade, G13 batch, and G10 summary provider calls keep their
own fallback behaviour and are never gated, but their outcomes **feed the breaker** so it sees
all provider traffic.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `false` in code (`true` in the template) | Master switch. When off, exactly one attempt is made and the original provider error is returned unchanged. |
| `num_retries` | `1` | Transient-error (429/5xx/timeout) retries on the **same** model before failing over. The whole ≥500 family (incl. Cloudflare-style 520–524) is retryable. |
| `failure_threshold` | `5` | Consecutive 5xx/timeout failures that trip a provider's circuit breaker (skipped in favour of fallbacks until cooldown elapses, then one half-open probe). |
| `cooldown_seconds` | `30` | Breaker-open duration **and** per-tenant 429-cooldown TTL. |
| `retry_base_delay` | `0.2` | Exponential-backoff base (seconds) between same-model retries. |
| `request_timeout_seconds` | `300` | How long every provider call waits for the provider to send anything: the whole answer, or for a stream each next chunk. A call that runs out is a timeout: retried, then failed over, and counted by the breaker. Applies to the main call and its failover, and to the G06 tier cascade, G11 repair, G13 batch and summariser calls. A provider's own `resilience:` block can override it. While this layer is on, the main call and its failover turn the client library's own retries off, so only `num_retries` applies. Not a positive number → the default. |
| `model_lockout` | `false` | **Per-model lockout** — finer than the provider breaker: quarantine ONE degraded/deprecated model while the provider's other models keep serving. When on, a model that racks up `model_failure_threshold` model-scoped 5xx/timeout failures is skipped on subsequent requests for `model_lockout_seconds` (then one probe re-tests). Off → provider-breaker-only behaviour is unchanged. Gauge: `token_opt_model_lockout_state{provider,model}` (1=locked). |
| `model_failure_threshold` | `3` | Model-scoped failures that lock one model. Deliberately **lower** than `failure_threshold` so a bad model is isolated before it can open the whole-provider breaker; a fallback model's success then resets the provider breaker, keeping the provider live. |
| `model_lockout_seconds` | `cooldown_seconds` | Lock duration before a single probe re-tests the model (defaults to `cooldown_seconds` when unset). |
| `fallbacks` | `{}` | Map of routed model → ordered list of fallback models, resolved **lazily** (zero per-request cost while the primary is healthy). A fallback whose provider is gated or whose key the tenant lacks is skipped; a fallback's own auth/config error moves on to the next fallback. Empty = retry-only. On failover the winning provider is pinned to the request so cost/provider attribution stays correct; provider-scoped cache params/markers from the primary are scrubbed before a cross-provider fallback call. |

Per-tenant override: set a top-level `resilience:` block in the tenant's config (portal /
`tenant_configs`), which deep-merges over this one. The managed-tier availability SLA
(`billing.rate_card.<tier>.sla_target_pct`, surfaced at `GET /portal/sla`) is backed by this layer.

### savings

Token-savings **estimate** tuning. Reporting only — none of this affects the request-count bill.

| Parameter | Default | Description |
|---|---|---|
| `non_gpt_tiktoken_fallback` | `true` in the template (`false` when the key is unset) | Non-GPT models (Claude/Gemini/Mistral/…) use `cl100k_base` tiktoken locally for a closer-than-`chars/4` ingress baseline. Approximate, no provider API call; affects the savings-% **estimate** only. Env override: `NON_GPT_TIKTOKEN_FALLBACK`. |

**Persisted savings columns** — the metering engine writes these to Postgres `usage_events` (the value/confidence layer, never billed):

- `proxy_optimised_tokens` — the proxy's post-optimisation token estimate (`y`).
- `provider_prompt_tokens` — provider-reported prompt tokens from the response `usage` (`z`), when the provider returns them.
- `group_savings` — per-G-group realised token savings as JSONB (`{"G05": 3400, ...}`), non-zero steps only. Powers the portal's "savings by optimisation" view without querying the Langfuse traces blob.
- `status_code`, `total_duration_ms`, `llm_duration_ms`, `billable` — reliability/latency observability. A non-2xx outcome is persisted as a `billable=false` row so the in-dashboard latency-percentile + error-rate panels have data; **`billable=false` rows are excluded from the request-count invoice** (invoice/quota SQL filters `COALESCE(billable, true)`).
- `team` — the request's authenticated team (see [teams](#teams--a-team-level-under-the-tenant)): `default` for no team, `''` on rows written before the column existed.
- `tags` — the request's **usage tags** as JSONB (`{"run_id": "…", "step": "…", "agent": "…"}`), `NULL` when the request carried none (see `billing.metering.tags` below). Query a key with `tags->>'run_id'`.

Both columns are additive (`ADD COLUMN IF NOT EXISTS`, applied by the app at startup and by `infra/migrations/billing.sql`); an older release keeps inserting rows unchanged. To remove them after rolling back, run `infra/migrations/down/usage_events_team_tags.sql` by hand.

(`x` = `baseline_tokens`. Billing is the request **count**, not tokens — see the two-track model in [request-flow-diagram.md](request-flow-diagram.md).)

**Metering toggles** (`billing.metering.*`):

| Parameter | Default | Description |
|---|---|---|
| `group_savings_enabled` | `true` | Persist the per-group `group_savings` JSONB on each row (C1). Set `false` to drop the extra write. |
| `persist_all_outcomes` | `true` | Persist an observability-only row for non-2xx outcomes (C2). Set `false` to restore the pre-C2 2xx-only write. Never affects billed request counts either way. |
| `tags.enabled` | `true` | Record **usage tags**: each request header on the `tags.headers` allow-list becomes one key of `usage_events.tags`; every other header is ignored. |
| `tags.headers` | the eleven `X-Agentic-*` identity headers | Allow-list, `header name: tag key` (header names match in any case; tag keys `[a-z][a-z0-9_]*`, at most 64 entries). Default: `X-Agentic-Team: team`, `X-Agentic-User: user`, `X-Agentic-Repo: repo`, `X-Agentic-Pipeline: pipeline`, `X-Agentic-Run-Id: run_id`, `X-Agentic-Step: step`, `X-Agentic-Agent: agent`, `X-Agentic-Parent-Agent: parent_agent`, `X-Agentic-Tier: tier`, `X-Agentic-Policy-Version: policy_version`, `X-Agentic-Tool: tool` (the client tool the request came from; a list written before it existed does not include it: add the line, or the tool is not recorded). A value set here **replaces** the default list; `{}` records nothing. |
| `tags.max_value_chars` | `256` | Longer values are cut to this length (at most `1024`). |
| `tags.tenant_only_keys` | `[user]` | Tag keys only tenant-level keys may read back: they are stored for every request (per-user cost and chargeback), but a **team-bound** key's `/admin/usage-export` has them removed, and any `user_id` blanked. Unbound and admin keys see them. An unreadable value hides the default. |

Tag values are trimmed and must be printable ASCII; a value that looks like a credential (a provider or proxy key in any case, a bearer token — also URL-encoded as `Bearer%20…` — or a `Basic` value that decodes to `user:password`, a JWT, `user:password@` or a token as the user in a URL, a `password=…` pair, another secret-named key with a credential-shaped value, a private-key header) is **dropped, never stored**; the whole value is checked before it is cut to `max_value_chars`, so no prefix of a credential is kept. Detection looks for a credential-shaped body, not a keyword: `Basic analysis`, `token: refresh` and `ssh://git@github.com/org/repo` are kept. Also dropped: registry and platform tokens (Hugging Face `hf_…`, npm `npm_…`, PyPI `pypi-AgE…`, Stripe live and test keys), Slack webhook URLs and a signed URL's `sig=` (Azure SAS). Bare hex or base64 strings are kept: commit SHAs and run ids look the same. When a tag key arrives more than once (a header sent twice, or two allow-listed headers mapped to one key), the first value in the request decides, stored or dropped; later ones are ignored. Dropped values are counted in `token_opt_usage_tags_dropped_total{reason="secret"}` (`reason="invalid"` for non-printable values, `reason="duplicate"` for a repeated key). The settings are read from the global config only — a tenant's or team's overrides cannot change what is recorded — and an unreadable `tags` section records nothing. Tags are what the caller asserts: they never select a team, a limit, a route or a config (`usage_events.team` is the authenticated team, so the two may differ).

**Observability / FinOps** (`portal.finops.*`) — tunes the Observability tab's spend forecast + anomaly detector:

| Parameter | Default | Description |
|---|---|---|
| `forecast_method` | `linear` | Month-end spend projection method (burn-rate × days in month). |
| `anomaly_ratio` | `2.0` | Flag a day when its cost ≥ ratio × the trailing-median daily cost. Shared by `/portal/finops/anomalies` and the operator `/admin/finops/anomalies`. |
| `anomaly_baseline_days` | `28` | Trailing window the anomaly baseline median is computed over. |

**Invoice history** (`portal.invoices.*`):

| Parameter | Default | Description |
|---|---|---|
| `history_months` | `12` | Max trailing months `GET /portal/invoices/history` recomputes (read-only, no persistence). Caps the `?months=` query param. |

### rate_limit  *(G0 — top-level section)*

Request throttling at the gate (token bucket). Lives at the top level, not under `groups`.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable rate limiting |
| `default.requests_per_minute` | `60` | Per-minute limit applied to all callers without an override |
| `default.requests_per_hour` | `1000` | Per-hour limit applied to all callers without an override |
| `spend_cap.*` | *(off)* | The switch, grace and exemptions the tenant, [team](#teams--a-team-level-under-the-tenant) and [person](#users--a-monthly-spend-cap-per-person) spend caps share |
| `per_user.<id>.requests_per_minute` / `.requests_per_hour` | *(per user)* | Override limits for a specific proxy key (matched on the key-bound principal, never an `X-User-ID` override) |
| `per_team.<id>.requests_per_minute` / `.requests_per_hour` | *(per team)* | Override limits for a team. Matches only an **authenticated** team: the team a key is bound to (see [teams](#teams--a-team-level-under-the-tenant)), or a gateway key's `X-Team` — `X-Team` is trusted only from a key issued with `gateway: true`; every other key is team `default` |

> **Bucket identity.** A rate-limit bucket is keyed on the authenticated identity — tenant + key-bound principal + team — never on a client-chosen header. Sending a different `X-Team` or `X-User-ID` per request cannot open a fresh bucket, claim another team's limit, or split your own. A customer's API gateway that legitimately stamps a team per request is issued a `gateway` key, which gets one bucket per team.

## Group parameters

> **Quality-impact legend.** ⚠ = tightening this knob for more savings can degrade output
> quality (the description gives the direction); — = no quality trade-off (safety/ops/cost-reporting
> only). Every knob ships at a quality-safe default. See the
> [Tuning Knobs table in the README](../README.md#tuning-knobs--savings-vs-quality) for the
> per-group savings↔quality summary. Tables show the commonly-tuned keys, not every field.

### G1_compression
| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable LLMLingua-2 prompt compression |
| `min_tokens_to_compress` | `200` | Skip compression below this token count |
| `compression_ratio_target` | `0.5` | Target ratio (0.5 = 50% compression) |
| `sidecar_url` | `http://llmlingua-svc:8080/compress` | LLMLingua-2 sidecar URL. On GCP a Cloud Run URL: the service requires IAM, and the proxy sends its identity token to `https://*.run.app` hosts only. Empty turns LLMLingua off. The GCP deploy sets it to the sidecar's `/compress` route only with `LLMLINGUA_ON_GCP=true` (it changes tenants' compressed prompts) and empties it otherwise |
| `compress_user_messages` | `false` | ⚠ Opt-in: also apply compression to `role="user"` messages (default only compresses `system`/`assistant`) |
| `compress_system_prompt` | `false` | ⚠ Opt-in: compress the system prompt (keep off — losing system policy/facts degrades answers) |
| `layered_composition_enabled` | `false` | Compose a system prompt from `layers` (`base`, `role`, `task`, `dynamic`), for system messages that ask for it. A message asks by carrying a `layer_context` object, whose keys fill the layers' `{placeholders}`, and its content is **replaced** by the composed prompt. No other message is changed, and G01 removes the `layer_context` field before the provider call. |
| `result_cache.enabled` | `true` | Remember what the sidecar made of each message, in Redis under the tenant's key prefix, so a chat that resends its history sends the sidecar only what is new. While the sidecar answers, the text sent to the model is the same with it on or off. See "Reusing compression results" below. Tenant portal switch |
| `result_cache.ttl_seconds` | `3600` | How long an unused entry is kept; renewed each time it is used. `0` turns the cache off. Operator only |
| `max_compressed_messages` | `0` | Compress only the oldest N eligible messages of a conversation (`0` = all). Tenant portal setting. It bounds the time a long history takes the first time it is seen and **lowers** the tokens saved on it. N counts from the start of the history as the caller sends it, including turns history compaction drops, so while the settings that decide which messages are eligible (the limit, `min_chars_to_compress`, the compressed roles, `x_compress_user`) stay the same, the limit never changes history already sent; with compaction on, later messages in the kept window may go uncompressed |
| `sidecar_concurrency` | `1` | Messages of one request that are with the sidecar at once (`1` = one at a time). The text sent is the same at any value while every call answers within the 10 s timeout; one that does not is sent as written. Raise it only for a sidecar with spare cores, after measuring: on a sidecar limited to 2 CPUs, `2` was slower than `1` and, with four long chats together, timed out 109 of 120 calls against 18. The sidecar works on `LLMLINGUA_CONCURRENCY` (2) texts at once and refuses (HTTP 503) a call that has not started within `LLMLINGUA_MAX_WAIT_SECONDS` (6), without computing it; the message is then handled like any failed call. Keep it well under 10, the time the proxy waits. Both are environment variables of the sidecar service (the shipped compose file and GCP deploy use the defaults). Operator only |
| `max_qualifier_words` | `2` | A message holding more than this many **different** negation or scope words is sent as written, without a sidecar call, because its compression is nearly always refused (`0` = call for every message). It gives up a little of the saving: on five long chats, 1.4% of it for 25% fewer calls. Operator only |

Also in the template: `min_chars_to_compress` (100), `reduction_threshold` (0.95), `selective_context_enabled` (false) / `selective_context_max_tokens` (4000), `force_reserve_digit` (true, protects IDs/dates), and `deterministic_fallback` (false — a zero-LLM regex prose compressor that engages only when LLMLingua reduced nothing, e.g. sidecar down; protects code/paths/identifiers byte-for-byte).

**What compression never changes.** A message containing a fenced code block (a line opening with ```` ``` ```` or `~~~`) is not sent to LLMLingua or Selective Context; the deterministic fallback, which keeps code byte-for-byte, may still shorten the prose around it. Any compression is refused, and the original message sent, if it drops a negation or a scope word (`not`, `never`, `only`, `up to`, `except`, …, and contracted negations such as `don't` or `can't` with any apostrophe) or if it changes or moves inline code, a URL, a file path, an identifier (`snake_case`, `camelCase`, `name(args)`, `a.b.c`) or a version number. Each refusal is logged as a warning naming the reason; one the result cache remembers is not logged again.

#### Reusing compression results

G01 makes one sidecar call for each message it compresses, `sidecar_concurrency` (one) at a time. A chat resends its history on every turn, so without reuse each turn compresses the whole history again. With `result_cache` on, a message already compressed with the same settings is not sent to the sidecar again.

- **What is held:** the compressed text, only when it was usable (shorter and faithful). When the sidecar's answer was refused as unfaithful, or was no shorter, the entry is a marker with no text. A failed call is never stored.
- **What is not held:** nothing for a request in which PII was found and left in the text (G29 `flag`), or for system messages (by default no PII scan covers them). A request sent with `x_no_cache` neither reads nor writes. If `G29_pii_redaction.scan_roles` is narrowed so that a compressed role is not scanned, PII in that role is not detected and its compressed text can be held.
- **Isolation and erase:** keys sit under the tenant's prefix, so tenant erase and offboarding remove them. There is no per-end-user erase; the expiry is the bound.
- **When the sidecar times out:** a remembered result is still used, where without the cache the sidecar step would be skipped (leaving the message uncompressed, or shortened only by `deterministic_fallback` if that is on).
- **If Redis is unavailable:** the sidecar is called as before. A request never fails because of this cache.
- **Redis size:** entries grow with the number of active conversations. Size Redis for them, since a full instance may evict any key that has an expiry.
- **After changing the sidecar model:** older entries are used until they expire.
- **Metric:** `token_opt_g01_result_cache_total{tenant_id,result}` with `result` = `hit`, `miss`, `sidecar_failed` or `error`.

The first time a long history is seen there is nothing to reuse; `max_compressed_messages` is the bound for that case.

#### Prefix-cache floor (operator-only, default off)

Providers only cache a prompt prefix once it is large enough, and they decline in
**silence** — no cache read, no cache write, no error. A prompt compressed below that
minimum therefore sends fewer tokens and can still cost more, because the discount on a
repeated prefix is forfeited with nothing to notice. These settings let the proxy weigh
the two bills instead. They live on `G1_compression` but are honoured by **G08 and G19
as well**, since tool-description trimming and structured pruning shrink the same span.

| Parameter | Default | Description |
|---|---|---|
| `preserve_cacheable_prefix` | `false` | Stop shrinking the span your provider measures against its minimum cacheable size once doing so would cross that minimum. **Not** a blanket "stop compressing": the decision is arithmetic over the provider's own cache rates and the reuse actually observed, and G01 aims the span just *above* the minimum rather than abandoning the compression. Content outside the span is never cached, so it stays fully compressed either way. **Aiming at the minimum requires the LLMLingua compression sidecar** (`sidecar_url`) — it is the only engine here with a rate dial. Without it (not deployed, unreachable, or unable to land above the minimum) the choice is between compressing the span anyway and **preserving it whole**, and the same arithmetic picks the cheaper: with a small cache discount, keeping the whole span can cost more than compressing it. G08 and G19 can only trim or not, so they always make that comparison. |
| `cacheable_prefix_margin` | `0.05` | Headroom above the minimum when aiming at it. Token counts are estimates and undershooting forfeits the entire discount. |
| `assumed_prefix_reuse` | `1` | Reuse to assume before any has been observed. `1` means "assume none", which keeps the feature standing down until repeats are actually seen. Raising it on traffic whose prefixes do not repeat **costs money**. |
| `prefix_reuse_window_seconds` | `300` | How long a prefix sighting counts toward the reuse total, as a **fixed** window: the first sighting starts the clock, and the count restarts once it expires (it is not renewed by later sightings, which would turn the reuse total into a lifetime count). Track your provider's prompt-cache TTL; too long over-counts reuse that has already expired. |

**Why it ships off.** At the first sighting of a prefix there is no reuse to bank on, and
the first request pays a cache *write* on a bigger span — so a floor applied there costs
1.6–3.5x what compressing costs. A provider can also evict a cached block before the
reuse arrives. Turn it on for workloads with a genuinely repeated prefix (a long stable
system prompt, RAG with a fixed preamble, an agent loop), and measure.

Reuse is counted in Redis under your tenant prefix, so it is correct across workers and
instances. If Redis is unavailable the reuse is unknown and the feature stays inert —
unknown reuse must never buy a cache write.

### G2_template_registry
Versioned prompt templates with per-template token budgets. **Read-only: G02 reports, it never
rewrites the request.** A request whose `template_id` (or `X-Template-ID` header) matches a
registered template is looked up, its token count recorded against that template version, and a
warning logged if it exceeds `total_input_max` — then it is forwarded **unchanged**.

> **Removed 2026-09-08 — `budget.truncate_enabled` / `budget.truncate_strategy` /
> `budget.min_keep_user_turns`.** That opt-in path cut the tail off the caller's system prompt until
> the request fit the budget, with no faithfulness contract; measured on a real support workload it
> deleted policy text and changed the answers on billed responses. Enforce template budgets at build
> time with `scripts/ci/validate-templates.sh`. For runtime protection against a prompt that outgrows
> the model window, enable **G26** (`G26_context_budget`) — it never touches `system` messages and
> snaps every cut to a tool-safe boundary. `budgets.<id>.output_max` went with them: nothing read it.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable template registry (lookup + budget reporting; never edits messages) |
| `budgets.<id>.total_input_max` | *(per template)* | Max total input tokens — **exceeding it logs a warning, nothing is trimmed** |
| `budgets.<id>.system_prompt_max` | *(per template)* | **Build-time only** — `scripts/ci/validate-templates.sh` and `scripts/ci/pr-diff-token-check.py` block a template whose system prompt outgrew it. The proxy never reads it. Removing the key does not raise the limit: `validate-templates.sh` skips the check entirely, and `pr-diff-token-check.py` falls back to its own hard default of 500 |
| `budgets.<id>.{version, author, description}` | *(per template)* | Metadata for tracking/stale detection |
| `deprecation_warn_days` / `template_history_ttl_days` / `max_history_per_version` | `30` / `90` / `1000` | Registry housekeeping — **config-first, `TEMPLATE_*` env fallback**; see [appendix](#appendix--knob-coverage-caveats) |

### G3_doc_pipeline
Knowledge ingestion — hybrid RAG chunking + fine-tuning trigger.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable doc pipeline |
| `chunk_size_tokens` | `400` | ⚠ Chunk size for retrieval (smaller = fewer tokens, less context per chunk) |
| `chunk_overlap_tokens` | `50` | Overlap between chunks |
| `rag_fallback.enabled` | `true` | When G07's primary search finds nothing, try the fallback chain below (`false`: one strict search) |
| `rag_fallback.top_k` | `5` | ⚠ Chunks retrieved in fallback (fewer = cheaper, lower recall) |
| `rag_fallback.similarity_threshold` | `0.85` | ⚠ Min score for the strict strategy; `relaxed_hybrid` takes 0.15 less (and twice the chunks), `dense_only` 0.10 less (higher = stricter, may drop relevant context) |
| `rag_fallback.strategies` | `[strict_hybrid, relaxed_hybrid, dense_only, sparse_only]` | Fallback retrieval order; the first that finds anything wins. `sparse_only` searches nothing yet (it needs a sparse query vector this path does not build) |
| `fine_tuning.{enabled, min_docs, stability_days, auto_trigger}` | `true / 100 / 30 / false` | Fine-tuning break-even trigger. The job it starts cannot train on OpenAI for an organization that had not fine-tuned before 2026-05-07 (OpenAI refuses the job), and OpenAI ends new jobs for everyone on 2027-01-06; Vertex AI is the path that remains |
| `sparse_model` / `dense_model` | `Qdrant/bm25` / `all-MiniLM-L6-v2` | Retrieval models |

**Tika.** The doc-pipeline job reads each file with Unstructured first. When Unstructured
cannot read it or finds no text, the job asks the Tika sidecar at `TIKA_SIDECAR_URL` (the GCP
deploy sets it to the `tika-svc` it deploys), which covers Excel, PowerPoint and many more
formats. A file neither can read is refused, unless it is a plain-text file that really is
UTF-8: the job stores nothing rather than its bytes. A `tika_sidecar.{enabled, url}` row was
listed here until 2026-10-01; nothing read it.

### G4_bypass
| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable rules-based bypass |
| `default_confidence_threshold` | `0.7` | ⚠ Min confidence to bypass (lower = bypass more, higher = only high-confidence) |
| `keyword_weight` / `pattern_weight` | `0.4` / `0.6` | ⚠ Weights blended into the confidence score |
| `db_cache_ttl_seconds` | `60` | How long the database's answer is kept before asking again: its rules, or that it has none (an empty or missing `bypass_rules` table), in which case the `rules` from config apply |
| `rules` | `[]` | List of bypass rules — see `config/bypass-rules.yaml` |

### G5_cache
| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable L1+L2 caching |
| `cache_scope` | `tenant` | `tenant` = key cache by tenant + request content (an answer is reused across providers within a tenant — max savings). `tenant+model` = also key on the **requested** model, so a tenant using several providers never gets one model's cached answer served to another. `tenant+system` = also key on a fingerprint of the **system prompt** — the semantic (L2) key embeds user turns only, so without this the same user question under a *restrictive* system prompt can be served an answer cached under a *laxer* one, bypassing the scope/persona/format constraint it encodes; enable when one tenant runs several personas, apps, or agents through one key (costs some hit-rate). `tenant+model+system` = both. Unrecognised values fail closed to `tenant` with a logged warning. Per-tenant override: `tenants.<id>.groups.G5_cache.cache_scope`. Default keeps keys byte-identical to prior behaviour (no cache invalidation). |
| `l1_ttl_seconds` | `3600` | Redis exact-match TTL |
| `l2_similarity_threshold` | `0.95` | Semantic similarity threshold. **0.95 since 2026-10-16 (it was 0.90)**: questions that differ only in an entity ("Gold"/"Silver" tier, "Windows"/"Linux") reached 0.90 in 6 of 30 test pairs and never reached 0.95, while genuine paraphrases reached 0.90 in only 2 of 20, so little legitimate reuse is lost. An embedding cannot separate opposite meanings at any threshold ("available" / "not available" scored 0.97): this narrows the risk, it does not remove it, and `x_cache_semantic: false` turns semantic reuse off per request. Lower = more cache hits and more wrong-answer risk. The lookup takes the tenant's nearest stored question through an HNSW index on `cache_l2.embedding`, which the proxy builds in the background (`CONCURRENTLY`) on first use, and serves it only within this threshold. pgvector 0.8 or later keeps the index scan going past other tenants' rows; on an older pgvector a tenant with few rows among many can miss (`ALTER EXTENSION vector UPDATE`) |
| `l2_literal_guard` | `true` | Serve a semantic (L2) match only when both questions carry the same numbers, in the same order (every digit run in the user turns, folded into the L2 scope). An embedding barely separates two requests that differ only in their numbers — 50 order batches with different ids and amounts matched each other at 0.90–0.92 — so without this one request's answer is served for another's figures. Questions without digits keep their scope and existing rows unchanged. Questions that differ only in words (names, places) are still separated by the embedding alone. Operator-only |
| `l2_enabled` | `true` | The semantic (L2) tier on/off. `false` = exact-match (L1) caching only: no embedding, no `cache_l2` lookup or store, no embedding-model warm-up at start. For deployments where a near-match answer is never acceptable (agent pipelines, code generation). `x_cache_semantic: false` does the same per request |
| `l2_ttl_seconds` | `86400` | pgvector semantic cache TTL. Enforced on every read: a row past its expiry is never served. The store also deletes expired rows (one bounded batch per tenant every 5 minutes, more while a backlog remains), whether or not `retention` is enabled |
| `auto_ttl_enabled` | `true` | Adapt both TTLs to the tenant's recent hit rate per tier, counted in hourly windows (the current and previous one): above 80% a new entry is stored for 25% longer, below 20% for 25% shorter, and with fewer than 10 lookups as configured. `false` = the configured TTLs, and no hit/miss counting |
| `auto_ttl_min_multiplier` | `0.25` | Floor on an adapted TTL, as a multiple of the configured one. The adaptation is 25% either way, so only a value above `0.75` changes anything |
| `auto_ttl_max_multiplier` | `2.0` | Ceiling on an adapted TTL, as a multiple of the configured one; only a value below `1.25` changes anything (`1.0` = never extend) |

**What a cache entry is keyed on.** Besides the tenant, the messages and `cache_scope`, both
tiers key on the request parameters that change the answer:
- `tools`, `tool_choice`, `parallel_tool_calls`, `functions` and `function_call`;
- `response_format`, `n`, `max_tokens` and `max_completion_tokens`;
- the sampling parameters: `temperature`, `top_p`, `top_k`, `seed`, `stop`, the penalties,
  `logit_bias`, `logprobs` and `top_logprobs`;
- `reasoning_effort`, `thinking`, `modalities`, `audio`, `verbosity` and `web_search_options`;
- TokenLean's own fields that change the prompt later in the pipeline: `json_schema` and
  `x_json_output` (G11), `rag_query`, `x_rag_collection`, `x_rag_top_k` and
  `x_jit_retrieval` (G07), and `session_id` and `x_session_id` (G10 session context).

The exact-match tier (L1) also keys on each turn's tool calls (arguments verbatim), the call
a tool result answers, and a message's `name`. Delivery and label fields (`stream`, `user`,
`workflow_id`, …) do not split the cache.

The semantic tier (L2) is skipped for a request whose user turns carry an image, audio or a
file, and for one with no user text. L1 still applies to those requests.

After upgrading, requests that set any of these parameters get new keys, so their cache
entries are rebuilt once.

### G6_routing
| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable model routing |
| `classifier` | `cascade` | Complexity classifier: `cascade` (default), `heuristic`, `llm_judge`, `routellm`, or `jev` (TypeSafe's Jev rates each request on your own levels; see *Jev configuration notes* below). Any other name falls back to `cascade`, and `routing_mode` says `<name>+fallback:unknown_classifier` |
| `cascade_execution` | `false` | When `classifier: cascade`, run the true tier1→tier2→tier3 execution cascade (call cheap model, escalate only if its answer is inadequate) instead of classify-then-route |
| `strategy` | `priority` | Which model of a chosen tier's list to use (the classifier picks the tier; this picks *within* it). `priority` = the tier's first model (**default — byte-identical to historical behaviour; the savings baseline is unchanged**). `round_robin` = rotate across the tier's models (per worker). `weighted` = deterministic split by `strategy_weights`. `least_latency` = the tier model with the lowest observed served-latency EWMA (fed from real calls; falls back to the first model until measured; a model whose call failed on the provider's side — 5xx, timeout, connection — is passed over for 5 minutes, then tried again). `canary` = `canary_pct`% to the tier's **second** model, the rest to the first. All strategies are deterministic (request-id hash / counter / EWMA), never random |
| `strategy_weights` | `{}` | For `strategy: weighted` — `{model: weight}` map; models absent from the map default to weight 1 |
| `canary_pct` | `0` | For `strategy: canary` — percentage of traffic routed to the tier's second (candidate) model |
| `least_latency_alpha` | `0.3` | For `strategy: least_latency` — EWMA smoothing factor (0–1) for the per-model latency estimate; higher reacts faster to recent calls, lower is smoother/slower to react. Hot-reloadable — no redeploy needed to tune it |
| `on_unreachable_tier` | `fallback` | When a routed tier model's provider has **no usable credential** (key or ambient creds): `fallback` serves the caller's own requested model (cost-routing no-ops); `error` returns a clean 503 |
| `on_unconfigured_model` | `substitute` | A requested model matching no `providers[].models` / `model_prefixes`, on a path that does not route (G6 off or no tiers): `substitute` serves `proxy.default_model` and discloses it in `x-tokenlean-model-substituted`; `reject` answers 400 (`code: model_not_configured`) without calling any provider. Read even while G6 is off. Any other value behaves as `substitute` and logs a warning |
| `cascade_confidence_threshold` | `0.70` | Escalate to the next tier when the current tier's confidence is below this (see *Tuning the cascade threshold* below) |
| `judge_model` | `""` (empty) | Optional model that scores each tier's response for confidence. Empty → a cheap no-LLM response-adequacy heuristic (`response_confidence.*`) is used instead |
| `judge_timeout_ms` | `2000` | Max wait for a `judge_model` confidence score before falling back |
| `max_escalation_cost_usd` | `0.01` | Max cost **delta** (input + expected output, vs the **previous** tier) a single escalation may add. Blocks small requests from jumping into a pricey tier |
| `cascade_cap_to_classified_tier` | `true` | Cap the execution cascade at the tier the request itself classifies as — a plain "medium" query is never pushed to the expensive complex tier. An `x_complexity` request override bypasses the cascade (and this cap) entirely. Set `false` for unbounded confidence-driven escalation |
| `allow_escalation_above_requested` | `false` | When `false`, the cascade never routes to a model costlier than the one the caller requested — escalation only ever saves cost. Set `true` to allow escalating above the requested model |
| `response_confidence.ok` / `.truncated` / `.refusal` / `.empty` | `0.85` / `0.30` / `0.40` / `0.0` | No-judge response-adequacy scores (used when `judge_model` is empty), compared against `cascade_confidence_threshold`: `ok` = clean stop, `truncated` = hit `max_tokens`, `refusal` = content-filter / "I can't help" opening, `empty` = blank content |
| `cascade_tier1_max_tokens` | `512` | Output cap injected on the tier-1 probe call **only when the caller set no output budget under either `max_tokens` or `max_completion_tokens`** (a caller-supplied value always wins). Injected under whichever key the call already speaks, never both — sending both is a provider 400. Bounds the probe's cost. `0` = never inject; the provider default applies |
| `cascade_retry_uncapped_on_truncation` | `true` | If the cascade settles on the tier-1 probe as the final answer but that answer was truncated by the injected cap (`finish_reason: length`), retry tier-1 once without the cap before serving — a self-inflicted truncation is never the customer's answer. No-op when the caller set `max_tokens` |
| `expected_output_tokens_estimate` | `512` | Expected output tokens used **only for cost estimates** (escalation guards + cost-floor) when the request carries no output budget under `max_tokens` or `max_completion_tokens` |
| `routellm.url` | `http://routellm-svc:8081` | RouteLLM sidecar URL (the GCP deploy rewrites the default to the service's own URL) |
| `routellm.router` | `bert` | RouteLLM router: `bert` (local classifier, Apache-2.0 checkpoint), `sw_ranking` (needs an OpenAI key), `causal_llm` (16 GB Meta Llama 3 derivative), or `random`. RouteLLM's `mf` router is not offered since 2026-10-18: its checkpoint was published with no licence; a config that still names it gets `bert` at bert's threshold, with a warning, and the sidecar refuses it (400) |
| `routellm.threshold` | `0.4066` | Cost threshold. Each router has its own scale; unset, G06 uses the router's RouteLLM calibration for ~50% strong-model calls: `bert` 0.4066, `mf` 0.11593, `sw_ranking` 0.21647, `causal_llm` 0.0962 |
| `routellm.strong_model` | `gpt-4o` | Strong/expensive model for RouteLLM |
| `routellm.weak_model` | `gpt-4o-mini` | Weak/cheap model for RouteLLM |
| `routellm.timeout_ms` | `500` | Max wait for routing decision before fallback |
| `routellm.warn_every_s` | `3600` | How often a tenant whose `sw_ranking` runs as `bert` (no OpenAI key of its own), or that names the removed `mf` router, is warned in the log |
| `jev.url` | `https://api.typesafe.ai/v1/systemone` | Jev endpoint (any TypeSafe-compatible one) |
| `jev.model` | `jev-1.13.0` | Jev model, pinned: `jev-latest` moves without notice |
| `jev.key_provider` | `typesafe` | The name each tenant stores its TypeSafe key under in the portal; a self-hosted proxy reads `LLM_KEY_<KEY_PROVIDER>`. 2–40 lowercase letters, digits or underscores, and never a configured LLM provider's name (that provider's keys would be sent to Jev) |
| `jev.levels` | `low`, `medium`, `high`, `complex` | Ordered levels, lowest first (2–10), each `{name, tier, describe}`. Jev rates the request against the `describe` texts; the chosen level's `tier` (`simple`/`medium`/`complex`) picks the models. Several levels may share a tier; tiers never step down |
| `jev.instructions` | `How hard is this request for an AI model to answer well?` | The question Jev is asked |
| `jev.enough_probability` | `0.5` | G6 takes the lowest level whose probability, plus that of every level below it, reaches this. `0.5` is Jev's middle estimate; raising it only ever routes up, for when Jev is unsure. Uncalibrated until measured on your traffic |
| `jev.timeout_ms` | `1000` | Max wait for Jev before the default classifier decides |
| `jev.max_state_chars` | `4000` | How much of the request's text Jev sees: the newest part, never the system prompt |
| `jev.key_cache_s` | `60` | A tenant's key lookup, found or missing, is reused this long |
| `jev.warn_every_s` | `3600` | One fallback warning per tenant and reason per this many seconds |
| `tiers.simple` | `[gemini-flash-lite, ...]` | Simple task models (heuristic mode). The flat, single-provider ladder — used when `tiers_by_provider` is absent |
| `tiers.medium` | `[gemini-flash, ...]` | Medium task models (heuristic mode) |
| `tiers.complex` | `[gemini-pro, ...]` | Complex task models (heuristic mode) |
| `tiers_by_provider.<provider>.<simple\|medium\|complex>` | *(ships for all 10 native providers)* | **Per-provider routing ladders** (see below). When present, **takes precedence** over the flat `tiers` and routes each request within the **requested model's own provider family** |
| `rules` | `[]` | Declarative per-tenant routing rules (see below). Default empty = no-op → the classifier decides as usual (byte-identical, protects the savings baseline) |

**Per-provider routing ladders (`tiers_by_provider`)**

The flat `tiers` map is a single ladder, so with routing enabled a request for a model
outside that ladder's provider (e.g. `claude-haiku-4-5` against OpenAI-only tiers) is
rerouted to a tier model of the **wrong** provider (`gpt-4o-mini`). `tiers_by_provider`
fixes that: keyed by provider `name` (from the `providers:` list), each entry is its own
`simple`/`medium`/`complex` ladder, and G06 routes a request **within the requested model's
provider family** — a model is matched to its provider by that provider's `model_prefixes`.

- **Precedence:** when `tiers_by_provider` is present it is used instead of the flat `tiers`.
  The template's `openai` ladder mirrors the flat tiers, so OpenAI routing (and the published
  savings baseline) is **byte-identical** whether or not this block is present.
- **A tenant's own tier picks win:** a tier a tenant set, in its portal model preferences or
  in the operator's `tenants.<id>.groups.G6_routing.tiers`, replaces that tier of the ladder
  for every request from that tenant, including a request for another provider's model (the
  tenant chose that model). Tiers the tenant did not set keep the ladder.
- **No ladder → pass-through:** a request whose provider family has no ladder here (you deleted
  it, or never added it) is served on its **requested** model, untouched — G06 never
  cross-provider misroutes.
- **Legacy configs:** omit `tiers_by_provider` entirely and behaviour is exactly the flat-`tiers`
  path (unchanged).

The template ships ladders for all 10 native providers (`openai`, `anthropic`, `gemini`,
`azure`, `bedrock`, `mistral`, `groq`, `cohere`, `deepseek`, `xai`); trim or extend freely. A
single-model provider (its ladder repeats one model across tiers) still routes on-provider — add
a stronger id to `medium`/`complex` to turn on a real cheap→strong cascade.

**Cross-provider routing (the alternative).** Within-provider is the shipped default, but G06 also
supports routing by **complexity across providers** — the cheapest capable model *anywhere*,
ignoring which model the caller asked for. That's the flat `tiers` map with a **mixed-provider**
ladder:

```yaml
tiers:
  simple:  [gpt-4o-mini]        # openai   — cheap
  medium:  [gemini-2.5-flash]   # gemini   — mid
  complex: [claude-sonnet-4-5]  # anthropic — strong
```

To use it, **delete `tiers_by_provider`** (it takes precedence) and set the flat `tiers` as above.
Notes: (1) it needs a key for **every** provider in the ladder — an unkeyed tier falls back per
`on_unreachable_tier`; (2) down-routing (`simple`→a cheaper provider) works as-is, but routing **up**
to a provider costlier than the caller's requested model is blocked by the cost floor unless you also
set `allow_escalation_above_requested: true`; (3) a caller who deliberately picked a provider (e.g.
Claude) may be served another provider's model on a lower-complexity turn — that's the intended
cost-cascade behaviour, and the reason within-provider is the default.

**Declarative routing rules (`rules`)**

Deterministic, in-proxy policy for routing a matched traffic segment to a chosen
tier or model — evaluated **below** the caller's `x_complexity` override and
**above** the classifier. No LLM calls; adds no latency. **Precedence:**
`x_complexity` caller override → **rules** → classifier. Rules are ordered by
`priority` descending (stable on ties = authoring order) and the **first match
wins**. A rule-selected model still passes G6's **reachability** and **cost-floor**
guards (never routes above the caller's requested model) unless the rule opts out
with `allow_escalation: true`. Per-tenant overrides **replace** this list wholesale
(they never append); authorable from the [Enterprise] portal "Routing" tab.

Each rule: `{id, description?, enabled?, priority?, match, action}`.

| Rule field | Description |
|---|---|
| `id` | Required, unique; `^[A-Za-z0-9._-]{1,64}$`. Surfaces in `routing_mode` as `rules:<id>` |
| `enabled` | Default `true`. `false` skips the rule |
| `priority` | Integer, higher first (ties keep list order) |
| `match.keywords` | Any-of, case-insensitive substring over the non-system prompt text |
| `match.patterns` | Any-of regex (`re.search`, IGNORECASE, ≤512 chars each; invalid/over-long patterns are skipped, never match-all) |
| `match.min_prompt_tokens` / `max_prompt_tokens` | Prompt-token bounds; `0`/absent = no bound |
| `match.models` | Exact any-of vs the **requested** model |
| `match.has_tools` | `true`/`false` vs whether the request carries tools |
| `match.params` | `{param: [values]}` — AND across keys, any-of within. `X-*` headers arrive as `x_*` params (e.g. `X-Team` → `x_team`); a rule sees every `X-*` header, though only TokenLean's own are kept with the request (the batch lane stores them). These are raw, caller-supplied routing hints — a G06 rule may match them, but rate limiting (G00) and metric labels (G18) do **not** trust `x_team`; they use the gateway-verified team instead |
| `match.user_ids` | Any-of vs `ctx.user_id` (the `X-User-ID` header — **not** a `params` entry; only allow-listed user ids populate it) |
| `action.tier` | Pin `simple`/`medium`/`complex` — the tier list + `strategy` layer then pick the model |
| `action.model` | Pin an exact configured model (wins over `tier` if both are set) |
| `action.allow_escalation` | `true` opts this rule out of the cost-floor (audit-visible: `rules:<id>` without a `+cost_floor` revert) |
| `action.overrides` | Whitelisted per-rule knob overrides for the matched traffic: `strategy`, `strategy_weights`, `canary_pct`, `max_escalation_cost_usd`, `cascade_confidence_threshold`, `expected_output_tokens_estimate`. (Unknown keys are dropped. `least_latency_alpha` is **not** overridable — it is a latency-feed default, not a routing-time read.) |

Matchers are AND-ed: **every present** `match` key must pass. A rule with only
`action.overrides` (no `tier`/`model`) does **not** pin — the classifier still runs,
but under the overridden knobs. `routing_mode` reflects a hit as `rules:<id>`, with
`+cost_floor` or `+tier_unreachable_fallback` appended if a guard fired. (`rules`
matches the normalized OpenAI-shaped messages, so it applies identically to
Anthropic and Gemini ingress traffic. If a G24 rule skips G06 for a request,
routing rules are skipped with it.)

**RouteLLM Configuration Notes:**
- The `sw_ranking` router embeds each routed turn with OpenAI, with **each tenant's own OpenAI key** (a self-hosted proxy: its `LLM_KEY_OPENAI`). G06 sends the key to the sidecar with the request, in a header; the sidecar holds none of its own. The embedding is priced as a side call of the request (the `text-embedding-3-small` pricing row)
- **No OpenAI key?** A tenant without one (an Anthropic/Gemini-only account, or strict BYOK refusing the platform's) gets the `bert` router (a local classifier, no embeddings) at bert's own threshold, so routing still works; it is warned in the log once per `warn_every_s`, `routellm_router_used` says `bert`, and the portal tells the tenant. If `bert` cannot run either, the heuristic decides
- **The old platform key.** The GCP secret `routellm-openai-key` is no longer read, seeded or declared in Terraform: the next `terraform apply` (a full deploy runs one) deletes it, with the key it holds. Copy the key first if you still want it, and revoke it at OpenAI if nothing else uses it
- **Tier models must be reachable.** The default tiers/`weak_model`/`strong_model` are OpenAI models — an OpenAI-free deployment should point them at its own provider's models (e.g. `weak_model: claude-haiku-4-5`, `strong_model: claude-sonnet-4-5`). If a routed tier's provider has no credential, G6 logs the unreachable tier(s) once at first use and, per `on_unreachable_tier`, either falls back to the requested model (default) or returns a clean 503
- `bert` is the default because its checkpoint is Apache-2.0 (on MIT `xlm-roberta-base`); `causal_llm`'s is a Meta Llama 3 derivative (and `mf`'s, which carried no licence, is no longer offered), so read [THIRD_PARTY_LICENSES.md](../THIRD_PARTY_LICENSES.md) before choosing either
- The sidecar only *decides*: RouteLLM's `route()` scores the last turn and the answer is `weak_model` or `strong_model` as configured here. No model is called, so nothing is billed (`sw_ranking` still embeds that turn with OpenAI). Each router loads on first use; `causal_llm` is a large local model (an 8B-parameter checkpoint in RouteLLM's release), so give the sidecar the memory it needs before choosing it (`bert`'s 1.1 GB fits the default 2 GB)
- Calibrate the threshold using: `python -m routellm.calibrate_threshold --routers bert --strong-model-pct 0.5`
- If RouteLLM cannot decide, the keyword rules (the heuristic) route the request and `routing_mode` says `routellm+fallback:<reason>`: `no_config` (no `url`, `weak_model` or `strong_model`), `timeout`, `http_error`, `bad_answer` (the sidecar named neither model) or `error`. When RouteLLM decides, `_token_opt` carries `routellm_router_used` (after any switch to `bert`) and `routellm_threshold`; readiness checks it when a tenant is routed by RouteLLM
- Switch between classifiers by changing `classifier` in config and re-uploading to GCS (no code deploy needed, once the running build knows the classifier: a build without `jev` runs the cascade and labels it `jev`)

**Jev configuration notes:**
- **What it is.** TypeSafe's Jev answers typed questions with probabilities, not text, at about $0.042 per million input tokens (output free). G6 asks it one `score` question per request.
- **What Jev sees.** The request's own text: every turn except system and developer messages, the text parts of multi-part content, the newest `jev.max_state_chars`. It goes to TypeSafe under the tenant's own account. G29 masking (`mode: mask`), if on, runs before G6.
- **Keys.** Each tenant's own, stored in the portal under `jev.key_provider`; where own-key enforcement is on, never a platform key. A self-hosted proxy without the portal reads `LLM_KEY_TYPESAFE` (`.env`; on GCP the `llm-key-typesafe` secret, filled from the `typesafe` slot in `config/keys.yaml`).
- **Fallbacks.** No key, no text, a bad `jev` block, an open breaker, a timeout, an HTTP error, or an answer that fails the check (not a score over exactly the levels sent, probabilities out of range or not summing to 1, a legend that doesn't match): the default classifier (`cascade`: the keyword rules, plus `judge_model` when set) decides. `routing_mode` then reads `jev+fallback:<reason>`, `token_opt_g06_jev_fallbacks_total{tenant_id,reason}` counts it, and a warning is logged once per tenant and reason per `jev.warn_every_s` (a bad block once per distinct config). When Jev decides, `_token_opt.routing_level` names the level.
- **Breaker.** The shared `resilience` breaker, under the `jev.key_provider` name: timeouts, connection failures and 5xx count; a tenant's 401, 403 or 429 never do, so one tenant's key can't switch Jev off for everyone.
- **Cost.** Each call is a side call recorded as `<key_provider>/<model>` and priced by the `typesafe/jev` pricing row. Without that row it is priced at `default`, about 119 times too high, and the pricing warning names the label.
- **Where to set it.** In config.yaml, or under `tenants.<id>.groups.G6_routing` (a partial per-tenant `jev:` keeps the rest of the block). Never in a params file: those merge one level deep and would drop the rest of `G6_routing`.
- **Interactions.** `cascade_execution` applies only to `classifier: cascade`, so it does nothing under `jev`. The worst-case added latency is `jev.timeout_ms`, plus `judge_timeout_ms` when the fallback asks the judge. Streamed responses carry no `_token_opt`, so there the decision shows only in traces. Calls made for batched (G13) requests are not priced, as for the judge.
- **Limits.** TypeSafe's published limit is 1,200 requests a minute per account; above it calls fail and fall back, counted as `http_error`.
- **Calibration.** Jev's probabilities are relative, not calibrated: measure `jev.enough_probability` on your own traffic before relying on the savings.

> **Over-escalation guards (execution cascade).** With `cascade_execution: true` and no `judge_model`, the cascade judges each tier's *response* (via `response_confidence.*`) — not the request text — so an adequately-answered cheap-tier query is no longer escalated. Two guards bound the blast radius: `cascade_cap_to_classified_tier` (never climb past the request's own complexity tier) and `allow_escalation_above_requested` (never route costlier than the caller's model). These ship safe (`cascade_execution: false`) so default OSS deployments are unaffected; turning the cascade on inherits the guards.
>
> **What the execution cascade does with no `judge_model`.** The cheap tier's answer is scored `response_confidence.ok` (0.85) unless it is empty, truncated (`finish_reason: length`) or a refusal, and 0.85 is above the default `cascade_confidence_threshold` (0.70). So in practice the cheapest tier answers almost every request, whatever its complexity class: measured 2026-10-21, 40 of 40 cascaded requests on a reasoning dataset were served by tier 1 (answer quality passed on the graded sample). That is the cost lever. If you need harder requests to reach a stronger model, set `judge_model` (one extra judge call per cascaded request) or raise `cascade_confidence_threshold`, and measure first with `scripts/validate-cascade.py` (below). Without `cascade_execution`, G06 sends each request straight to the tier its complexity class names, cost-floored to the requested model.

**Tuning the cascade threshold (offline).** This is for `cascade_confidence_threshold` (the cascade escalation dial) — **not** the same as `routellm.threshold`, which is calibrated separately via `routellm.calibrate_threshold` above.

`scripts/validate-cascade.py` measures the accuracy/cost trade-off of the cascade against a ground-truth dataset so you can set `cascade_confidence_threshold` with evidence instead of guessing:

```bash
cp config/cascade-test.yaml.template config/cascade-test.yaml   # edit tiers/judge_model to match your config
python scripts/validate-cascade.py \
  --dataset tests/data/cascade-validation-sample.jsonl \
  --config config/cascade-test.yaml \
  --output reports/cascade-validation-report.json
# proxy must be running; pass the key via --proxy-key or the PROXY_API_KEY env var
```

It runs each case tier-1 → LLM judge → optional tier-3 escalation, sweeps thresholds `[0.5 … 0.95]`, and reports accuracy, cost-saving %, and escalation rate per threshold — plus an optimal threshold (best accuracy keeping >50% cost saving) and per-`workload_tag` recommendations. Set the recommended value back into `cascade_confidence_threshold`. Run it before enabling the cascade, after changing tier models, when onboarding a new workload, or on suspected drift. It makes real (paid) LLM calls — keep validation sets small.

### G7_retrieval
Retrieved documents go into a `[Retrieved context]` system message just before the latest
user turn. Not first: they change with every query, and ahead of the caller's own system
prompt they stopped the provider caching it. As a system message, G31 still scans them as
untrusted context.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable RAG retrieval optimisation |
| `chunk_size_tokens` | `256` | Chunk size for RAG documents |
| `top_k` | `3` | ⚠ Retrieve top-K before reranking (fewer = cheaper, lower recall) |
| `max_top_k` | `50` | The most a caller's `X-Rag-Top-K` header (`x_rag_top_k`) may ask for; it replaces `top_k` for that request. A value that is not a whole number of at least 1 is ignored and `top_k` used |
| `top_k_after_rerank` | `1` | ⚠ Inject only top-N after reranking |
| `similarity_threshold` | `0.85` | ⚠ Minimum score to include a chunk (higher = stricter) |
| `max_total_context_tokens` | `4000` | ⚠ Hard cap on total injected context |
| `max_chunk_tokens` | `1000` | ⚠ Per-chunk token guard |
| `rrf_alpha` | `0.5` | Dense-vs-sparse fusion weight (Reciprocal Rank Fusion) |
| `max_age_days` | `null` | ⚠ Freshness soft-filter — drop retrieved chunks older than N days (by the document's `source_date`, else its `ingested_at` stamp). `null`/`0` = off. Chunks with no timestamp (ingested before freshness stamping) are always kept. |
| `jit_require_rag_intent` | `false` | When `true`, JIT retrieval only runs if the caller signalled RAG intent (`rag_query` param or `X-Rag-Collection` header); non-RAG chat requests skip the embed + Qdrant search + rerank. Default `false` auto-extracts a query from the last user message on every request. |

Also present: `dense_model`, `sparse_model`, `reranker_model`, `rrf_k` (60), `jit_retrieval_enabled` (true), `use_pgvector_fallback` (false).

### G8_tools
Lazy tool-definition loading + MCP manifest fetch, and a daily check for registry tools the model has stopped calling (see `pruning` below).

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable tool loading |
| `max_tools_per_agent` | `20` | ⚠ Prune tools beyond this count (too low → the model loses a tool it needs) |
| `registry_path` | `gs://<bucket>/config/tool-registry.yaml` | Tool registry location. **Intent pruning only acts on tools listed here.** A requested tool with no registry entry is treated as intent `default` and is always KEPT — so until you add your own tools to this file, G08's pruning is a no-op, and with `compress_descriptions` off (its default since 2026-10-15) G08 does nothing at all. The file ships seeded with example entries, not yours |
| `compress_descriptions` | `false` | Compress tool/function `description` prose (deterministic regex, zero-LLM). **Off by default since 2026-10-15**: dropping one article from a tool's description ("for a batch" → "for batch", about one token) made the model call the tool in 14 of 20 requests instead of answering from the data in the prompt (0 of 20 before), 156k tokens against 9.9k; a description is the instruction the model reads to decide when to call. Turn it on only after measuring it on your own tools. When on: code/paths/identifiers preserved byte-for-byte; "make sure", modal hedges such as "might", a degree word after a negation ("not just") and hyphenated compounds are kept; a description whose compression would drop a negation or a bound is sent as written (G01's faithfulness check). |
| `compress_description_fields` | `[description]` | Which string fields to compress when `compress_descriptions` is on |
| `mcp_servers` | `null` | MCP servers — **list of `{url, filter_tools}` dicts** (not URL strings) |
| `pruning.{enabled, inactivity_threshold_days, dry_run_first, schedule}` | `true / 30 / true / 0 2 * * *` | A daily pass, per tenant, over the registry tools the model has stopped calling. See **Tool pruning** below. `schedule` is the daily time in UTC, as `M H * * *`; any other form runs every 24 h (`TOOL_PRUNING_INTERVAL_HOURS`). `dry_run_first: true` = report only. |
| `registry_cache_ttl_seconds`, `mcp_manifest_cache_ttl_seconds`, `mcp_http_timeout_seconds`, `tool_usage_ttl_days` | `300 / 300 / 10 / 90` | **Config-first, `TOOL_*` env fallback** (`TOOL_REGISTRY_CACHE_TTL_SECONDS` etc.) — see [appendix](#appendix--knob-coverage-caveats) |

**Usage records.** For each tool in the request that the registry or an MCP manifest
names, G08 keeps when it was first and last offered and a count, and the response side adds
when the model last called it (streamed or not). They are written in one pipelined Redis
call per request, and each expires after `tool_usage_ttl_days`. A tool the registry does
not name is never recorded, so a caller's own tool names never become Redis keys. The
pruned status is looked up in one call per request too.

**Tool pruning.** Once a day (`pruning.schedule`, UTC), for every tenant with usage
records and against that tenant's own registry (an operator `tenants.<id>` override
applies), G08 finds the registry tools that were offered for the whole
`inactivity_threshold_days` window, are still being offered, and that the model did not
call in it. A tool with no record is never one, since it may not have been sent yet. While
`dry_run_first` is true (the default) the pass only reports them: an INFO log line per
tenant and the `token_opt_tool_pruning_candidates{tenant_id}` gauge. Set it to `false` and
it marks them pruned, and G08 drops them from that tenant's requests. A mark lapses after
the same window, and the tool's record starts again, so it is offered and judged afresh. A
request that names the tool (`tool_choice`, or a call earlier in the conversation) lifts
the mark at once. One pass a day runs across all replicas.

### G9_context_schema
Prose→schema compaction (Instructor library) with heuristic fallback. **Off by default.**

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `false` | ⚠ Enable prose→schema compaction (lossy — extracts fields, drops surrounding prose) |
| `prose_min_length_chars` | `80` | ⚠ Min prose length before compaction fires |
| `use_instructor` | `true` | Use Instructor LLM vs heuristic extraction |
| `instructor_model` | `gpt-4o-mini` | Model for compaction |
| `instructor_timeout_ms` | `3000` | Compaction call timeout |
| `instructor_fallback_to_heuristic` | `true` | Fall back to heuristic on failure/timeout |
| `schema_fields` | `null` | Fields to extract (e.g. `{cust: "customer name"}`) |

### G10_memory
| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable conversation memory management |
| `compact_pct` | `0` | ⚠ How much of a conversation's history may be replaced by a summary: a percentage of the history's tokens, oldest first. `0` sends it as written; `100` replaces everything older than the newest `sliding_window_turns` exchanges. See **History compaction** below. Per-tenant override; portal slider |
| `sliding_window_turns` | `6` | The newest exchanges, always sent as written whatever `compact_pct` says (so `6` protects 12 messages) |
| `summary_max_input_tokens` | `8000` | How much of the replaced span the summariser reads, newest part kept; the rest is dropped without being read. `0` = no limit (the summariser then reads the whole span on every request). Operator-only |
| `memory_query_max_chars` | `400` | How much of the last user message a Mem0 or skills lookup sends. Unset = `MEMORY_QUERY_MAX_CHARS` (default `400`) |
| `skills_top_k` | `2` | ⚠ Skills retrieved per task |
| `skills_similarity_threshold` | `0.7` | ⚠ Min score to inject a skill. Unset = `SKILLS_SIMILARITY_THRESHOLD` (default `0.70`) |
| `skills_qdrant_enabled` | `true` | How skills are looked up in the tenant's skills collection: `true` = a vector search; `false` = G7's hybrid search and reranker |
| `summary_model` | `gpt-4o-mini` | Cheap model for history summarisation |
| `summary_retry_max_tokens` | `2048` | If the summary stops at its length cap (empty because a reasoning model spent the budget thinking, or cut off part way through its notes), retry once with this budget (`0` = no retry). If it is still empty or cut off, the history is kept as sent and nothing is saved. Operator-only |
| `mem0_enabled` | `false` | Mem0 long-term memory, through the Mem0 platform API. Needs `MEM0_API_URL` (`https://api.mem0.ai` for Mem0's hosted service) and `MEM0_API_KEY`; the first request logs a warning if either is missing or the mem0ai library did not import. See **Mem0 long-term memory** below |

**History compaction.** On a long conversation G10 can replace the oldest part of the history
with one summary message of at most 150 tokens. `compact_pct` says how much: the share of the
history's tokens, counted from the oldest turn, that may be replaced. Never replaced at any
setting: system messages and the newest `sliding_window_turns` exchanges, and a tool result is
never separated from the call that produced it (the cut moves back instead). Whatever is
replaced is no longer sent to the model, and a short summary cannot carry every fact in it. It
ships at `0`. Raising it saves input tokens on long
conversations and raises that risk. With `0`, a conversation that outgrows the model's window is
refused by the provider, as it would be without the proxy, unless budget compaction
(`G26_context_budget`, off by default) is switched on. **This is not G26's `compact_at_pct` /
`target_pct`:** those are percentages of the *model window* and act only when a prompt is close to
overflowing; `compact_pct` is a percentage of the *conversation* and applies to any request long
enough to have something to replace. Before this setting (2026-11-30) the behaviour was the equivalent of `100`,
with a summary written from the 20 oldest replaced turns only.

**Sessions:** a request carrying `session_id` or `x_session_id` (or the `X-Session-ID`
header) keeps a session summary in Redis. A request that resends the conversation (more
turns than the session's last request) gets nothing from it and costs no summary call; the
sliding window still shortens a long history. A request with no more turns than last time (a
client relying on the proxy to remember) gets the stored summary as a `[Session context]`
system message, and the update summarises it with the new turns, so the memory builds up.
Each session's first request is summarised once.

**Mem0 long-term memory** (`mem0_enabled`) is kept per user of a tenant, and the user is the
authenticated one: a legacy key's user, or an `X-User-ID` the tenant's allowlist accepted
(`proxy.allow_user_id_header_override` on). A user id named in the request body is never
used. A tenant key authenticates the tenant, not a user, so a request on one without an
accepted `X-User-ID` gets no long-term memory (the first such request logs a warning): one
memory for the whole tenant would mix what its users said. A request waits at most 2 s for
its memories and goes on without them after that. The last assistant turn and the last user
turn (500 characters each, plain text only) are then sent to Mem0 in the background. The
mem0ai library's own usage analytics stay off unless you set `MEM0_TELEMETRY=true`.

### G11_output
| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable output format control |
| `enforce_max_tokens` | `true` | Auto-set max_tokens if not provided — from completion-size evidence only |
| `fallback_max_tokens` | `null` | Optional static cap used ONLY while no completion-size evidence exists; `null` = leave uncapped until evidence (output length is not derivable from input length) |
| `model_max_tokens` | per-model table | The ceiling on any cap G11 sets, looked up for the model the request will call (after G06 routing): exact name first, then the first entry the model name starts with |
| `default_model_max_tokens` | `4096` | The ceiling for a model not in `model_max_tokens` |
| `max_tokens_auto_tighten` | `false` | **Ships OFF (2026-09-08).** On, G11 derives a `max_tokens` cap from the observed sizes of past **completed** answers in this request's `(tenant, workflow_id, template_id)` bucket. A request that sets **neither** `workflow_id` nor `template_id` is **never** capped: with no way to tell workloads apart, the only evidence available is other workloads' answers, and capping a long-form answer from short-form ones cut 4 of 54 answers on the DS1 ablation and 6 of 27 probes on a live readiness sweep, on billed 200s. Enable it only for traffic that identifies its workload. |
| `truncation_backoff_multiplier` | `2.0` | An answer cut off by a G11-set cap re-enters the evidence at cap×this **and raises a sticky per-bucket floor** (Redis, tenant-prefixed, same TTL as the history) that no later percentile may undercut. The floor is what makes the loop converge: the escalated history entry alone is one sample among many and ages out, so the cap fell back and re-cut the same request. |
| `tighten_quantile` / `tighten_multiplier` | `0.95` / `2.0` | ⚠ Auto-tightening from the p95 of observed **completed** answer sizes (tenant + workload-scoped history; truncated/tool-call answers are never evidence). `tighten_multiplier` was `1.2` until 2026-09-08 — below the model's own same-prompt spread (measured up to 2.03× at temperature 0), so it truncated answers the model had already been observed to produce. |
| `history_min_entries` / `history_max_entries` | `5` / `200` | Completions required in a bucket before any cap is derived from it, and the newest-N retained. The percentile is taken over **all** retained entries; until 2026-09-08 it read only the 10 most recent, which is not a percentile and let a long answer age out after ten requests. |
| `verbosity_steering.enabled` | `false` | Append a terseness suffix to steer shorter output (biggest uncovered savings axis; folded into the G05 cache key so terse/verbose answers never mix) |
| `verbosity_steering.level` | `''` | Bundled preset: `lite` \| `full` \| `ultra` (adapted from caveman-shrink, MIT). Safety carve-outs keep security/destructive-action text in normal prose. ⚠ SAVINGS feature — prove with a pitch-test-plan quality-gate run before enabling by default |
| `verbosity_steering.default_suffix` / `per_tenant_suffix` | `''` / `{}` | Explicit suffix overrides (per-tenant wins > default_suffix > preset) |
| `output_holdout.enabled` | `false` | A3 holdout: route a % of traffic to a control cohort that **skips** G11 shaping, so the real output-token reduction can be measured (treatment vs holdout) via the `g11_output_holdout_completion_tokens` metric. Opt-in — control traffic is intentionally un-optimised. |
| `output_holdout.fraction` | `0.05` | Share of requests in the control cohort (0.0–1.0) |
| `output_holdout.sticky_key` | `workflow_id` | Stable cohort key (sticky per conversation); falls back to `user_id` then `request_id` |
| `validate_output` | `off` | Validate a **structured-output** answer (only when the request set `response_format` `json_object`/`json_schema`, or a `json_schema` param). `off` (no-op) / `flag` (record + annotate `_token_opt.output_validation`, non-mutating) / `repair` (one bounded corrective re-ask) / `block` (withhold with a content-filter 200, not cached; the call is still recorded at the provider's billed usage). Emits `token_opt_output_schema_failures_total`. |
| `repair_fallback` | `flag` | When `repair`'s single re-ask is still invalid: `flag` (annotate + return) or `block` (withhold). Exactly one re-ask — never loops. |
| `repair_max_tokens` | `null` | Cap on the corrective re-ask (`null` → reuse the request's `max_tokens`). |
| `validate_block_message` | *(default text)* | Message returned when a malformed answer is withheld in `block` mode. |

### G12_reasoning
Injects the provider's reasoning parameter for the effort tier the request or G25 set, or
else `default_effort` (see its row).

**The `off` tier** means *"do not opt this request into optional reasoning"* — deliberately
not *"guarantee zero reasoning tokens"*, because that promise cannot be kept on every
provider. It is realised differently by each:

| Provider | How `off` is sent | Genuinely off? |
|---|---|---|
| **Anthropic** | `thinking` omitted — which is Anthropic's own default | **Yes** |
| **Gemini** | explicit `thinking_config.thinking_budget: 0` | **Yes** |
| **OpenAI o-series** | `reasoning_effort` omitted → the model's default applies | **No** — these models reason intrinsically |

Because of that last row, G12 records the real outcome on the request rather than the
request itself, and exports it as `token_opt_reasoning_mode_total{mode}`: `off_honoured`,
`off_unsupported`, or the applied tier. A reasoning saving must never be claimed for
`off_unsupported`.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable reasoning budget injection |
| `default_effort` | `medium` | `off` \| `low` \| `medium` \| `high` — validate per workload. Only consulted when neither the request nor G25 set an effort. The platform's value is capped at the provider's own default, as G25 caps its choice: Anthropic requests get no thinking (it is opt-in there), and the o-series never goes above `medium`. Raise a provider's default with `providers[].default_reasoning_effort`. A value the tenant set in the portal, or in the operator's `tenants.<id>` block, is used as it is. |
| `effort_map.<tier>` | see template | Per-provider budgets. The `off` row is intentionally empty — `off` is the *absence* of a budget. **Quote the key** (`'off'`): bare `off` is the boolean `false` in YAML. |
| `reasoning_suppression_prompts.<tier>` | low/medium set | Prompt text appended for that tier, only when the routed model reasons (on any other model there is no reasoning to bound, so the text would only add input tokens). No `off` entry: with reasoning already off there is nothing to suppress, so paying input tokens for it would be waste. **These bound verbosity, never completeness** — the pre-2026-09-08 medium text ("One brief step max, then final answer") dropped the named subject of the question on 4 of 30 graded DS18 requests while saving 49% of reasoning tokens. If you re-word them, keep "do not skip a step the correct answer requires". |

An **unrecognised** tier now emits no reasoning parameter at all. Previously it fell through
to a 1024-token Anthropic thinking budget, so a config typo silently turned reasoning **on**.

#### `reasoning_headroom` — room for thinking inside the output budget

On the OpenAI o-series the hidden reasoning tokens are billed **inside** the caller's
output budget (`max_completion_tokens`). A caller who sizes that budget for the *answer*
therefore gets the whole allowance spent on thinking and an **empty reply, billed in
full**. Measured 2026-09-07: 18 of 54 `o4-mini` requests sent with the caller's own
`max_completion_tokens: 1024` returned `finish_reason: "length"` with no content —
**44.8% of that run's spend for zero characters**.

When the proxy calls a reasoning-capable model with a budget that cannot hold thinking
plus an answer, it now raises that budget to `answer_floor_tokens + allowance_tokens[effort]`
(capped by `max_output_tokens`) and **discloses the raise** in `_token_opt.output_budget_raised`
and the `x-tokenlean-output-budget-raised` response header. This **increases** what an
affected request can be billed for output; the alternative is paying nearly the same for
nothing. Every other request is byte-identical.

| Parameter | Default | Description |
|---|---|---|
| `reasoning_headroom.enabled` | `true` | `false` forwards the caller's budget unchanged |
| `reasoning_headroom.answer_floor_tokens` | `512` | Room reserved for the ANSWER, after thinking |
| `reasoning_headroom.allowance_tokens.<tier>` | `off`/`low` 1024, `medium` 4096, `high` 16384 | Room reserved for hidden reasoning. **`off` is not zero**: the o-series cannot disable reasoning (see `off_unsupported` above), so an `off` request still needs room — just the smallest amount. Setting it to `0` re-creates the defect for exactly the callers who asked for the cheapest request. **Quote the key** (`'off'`). |
| `reasoning_headroom.assumed_effort` | `medium` | Tier assumed when the caller sends no `reasoning_effort`. The middle tier, not the cheapest — an absent effort means the *model's* default, and assuming `low` would under-provision exactly the unlabelled requests. |
| `reasoning_headroom.max_output_tokens` | `32768` | Never raise a budget above this. A ceiling **below** what the tier needs leaves the caller's budget untouched rather than raising it to a number that still cannot work. |
| `reasoning_headroom.max_output_tokens_by_model` | `{}` | Optional per-model ceiling, e.g. `{o4-mini: 100000}` |

**Operator-only, deliberately not a tenant portal knob:** it governs what a request can be
billed for output, and a tenant setting an allowance to `0` would silently re-create the
defect. Two further layers back it up and are **not** configurable at all — G06 refuses to
*route* into a reasoning model whose thinking cannot fit **even after the reservation above
raises the caller's budget** (`routing_mode` gains `+reasoning_budget_floor`) — a caller's
current budget being merely low is not this guard's concern, since the reservation fixes
that for free; it fires only when this `max_output_tokens` ceiling itself sits below what
the effort needs (backlog #58, corrected 2026-09-16). Any response that still comes back
empty is counted on `token_opt_empty_completion_total{reason}`, disclosed via
`x-tokenlean-empty-completion` and `_token_opt.empty_completion`, and **never cached** —
refused both when it would be stored and when an entry stored earlier would be served.

> **Limitation — non-streaming only.** The empty-completion *detector* runs in the
> response pipeline, and a streamed response (`stream: true`) skips that pipeline
> entirely, so a streamed empty answer is not counted, not disclosed and produces no
> audit row. The budget *reservation* above happens at the provider seam and does apply
> to streams, so the harm is prevented on that path — only the observation is missing.
> Same shape as the documented G29/G30 response-scan and G32 tool-policy limitations.

### G13_batch
Batch accumulation (Redis Streams) plus TOON compact notation — converts JSON arrays of uniform objects into pipe-delimited rows. The `toon_*` knobs gate when TOON fires so it never inflates tokens. All `toon_*` knobs honour per-tenant overrides (`tenants.<id>.groups.G13_batch`). Unless `toon_auto_detect` is on, TOON runs only when a system message carries a line written in the notation itself (`schema:name|age`); mentioning "schema" next to a markdown table does not turn it on. A block with a `|` or a line break in any value or key stays JSON, and `null`, an empty string and a key a row lacks are written `null`, `""` and an empty cell.

**Provider-native batch lane (optional, default off):** when `provider_native: true`, a flushed batch is grouped by provider and tenant and submitted to a native Batch API with **that tenant's own key** (**50% discount** on latency-tolerant traffic) instead of looping `litellm.acompletion` per item at sync price; the poller reads each job back with its tenant's key (a job recorded before jobs carried their tenant, with the platform key it was submitted with). A tenant without its own key takes the per-item loop. **OpenAI** uses the OpenAI SDK directly; **Anthropic/Gemini** route through litellm's unified batch API (`custom_llm_provider`), which normalises results to OpenAI shape. A background poller (`poll_batch_jobs` / `start_batch_poller`) maps completed results back to each `request_id`, served by the existing `/v1/batch/results/{id}` endpoint. A missing key, an unsupported provider, or a submit error → graceful fallback to the per-item loop (a failed submit is memoised for that provider and tenant for the process, so it isn't re-attempted every flush). The calls a request already made before it was queued (the G06 judge or Jev, G09, G10/G26) are priced when it is queued, onto its billing row and the spend counter; its answer's cost is added when the answer arrives. Applies only to requests tagged with `batch_topic`; quality-neutral (same model/inputs). *Anthropic/Gemini batch depends on the installed litellm's batch support for that provider and needs live verification.*

**Flex / `service_tier`:** a request may set `service_tier` (e.g. `"flex"` — ~50% off, latency-tolerant) in its params. It is forwarded only to providers that accept it (OpenAI) and stripped for others (Anthropic/Gemini reject it), via `adapter.supports_service_tier()` in the outgoing-params build.

**Which requests are batched:** one with a `batch_topic` listed in `batch_topics`, queued
successfully, and none of these: tools in the request (G32 must see the tool calls), G29 in
`mask` mode, or G30 `scan_response` on. A batched result skips the response pipeline, so those
requests are answered normally. In G29's default `flag` mode a batched output is not scanned
for PII, as with streaming.

**Who can read a batched result:** the sending tenant is recorded as the request's owner
before it is queued (a request whose owner cannot be recorded is answered normally), and the
record lasts longer than any batch can wait. `GET /v1/batch/results/{id}` answers only that
tenant or an admin key; any other caller, and every caller for an id with no owner on record,
gets 404.

**Limits:** a batched request is billed, and counts against the tenant's monthly quota and
free trial, when it is queued. Its cost is known only when its answer arrives. The consumer
then prices it from the usage the provider reported, as G18 prices a served call (at
`batch_discount_multiplier` on the native lane), and adds it to the tenant's spend counter,
which the spend cap reads. A request an admin key sends as the tenant counts against none
of them.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable batch processing + TOON |
| `batch_topics` | `[]` | The topics a consumer reads. A request's `batch_topic` is batched only if it is listed here; any other topic is answered at once |
| `max_backlog` | `10000` | Requests one tenant may have queued on a topic; beyond it that tenant's new requests are answered at once. Each tenant has its own stream per topic (`<tenant prefix>tok_opt:batch:<topic>`), so one tenant's backlog never fills a topic for the others (processed entries are deleted, so a stream holds only the backlog) |
| `consumer_group` | `proxy-batch-consumers` | The Redis consumer group every instance's consumer joins |
| `consumer_name` | *(unset)* | Unset (recommended) gives each process its own name. Instances sharing one name are a single consumer to Redis, which then cannot tell whose work an entry is |
| `max_pending_ack_ms` | `30000` | A consumer keeps re-claiming the entries it is flushing, so an entry goes this long unclaimed only once its process has stopped; another consumer then retries it |
| `max_attempts` | `3` | Deliveries of one queued request, the first included, before it is marked failed. A failure never replaces an answer already stored |
| `provider_native` | `false` | Submit grouped items to the provider Batch API (OpenAI) for the 50% discount; off = per-item sync loop |
| `completion_window` | `"24h"` | OpenAI Batch completion window |
| `poll_interval_seconds` | `30` | How often the background poller checks outstanding native-batch jobs |
| `toon_auto_detect` | `false` | Compress eligible arrays without a manual `schema:` system marker |
| `toon_skip_when_tools` | `true` | Leave the data as JSON when the request offers tools (`tools` or `functions`). Measured on a batch-order dataset with a fetch tool on offer: with the array rewritten as pipe rows the model called the tool in 10 of 20 requests (0 of 20 without the rewrite), a second turn carrying the tool result, about 11x the tokens. `false` = rewrite regardless. Operator-only |
| `toon_min_rows` | `2` | Minimum array length to consider for TOON |
| `toon_uniform_threshold` | `1.0` | 0.0–1.0; min fraction of rows sharing the modal key-set (`1.0` = strictly uniform) |
| `toon_allow_nested` | `false` | Allow nested object/array values (usually inflates — keep `false`) |
| `toon_require_net_savings` | `true` | Revert to JSON unless the TOON form is strictly smaller (never inflate) |
| `toon_max_block_chars` | `20000` | Max JSON array-block size to scan (raised from the legacy 2000) |

### G14_tool_output
Minimises tool-result payloads before they re-enter context.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable tool-output minimisation |
| `field_whitelist.<tool>` | `{}` | ⚠ Keep only these fields per tool (all others dropped — whitelist everything the model needs downstream) |
| `spreadsheet_compression` | `true` | ⚠ Compact CSV/JSON arrays with the built-in structural compactor (a third-party compactor was used until 2026-09-06; it replaced long JSON string leaves with an unresolvable reference) |
| `max_field_tokens` | `200` | ⚠ Truncate any single tool-result text field above this |
| `max_result_tokens` | `500` | ⚠ Truncate/compact an entire tool result above this |

### G15_server_compute
Server-side compute dispatch + `headroom_*` MCP tool hosting (a G28 tool-name prefix, not a third-party package).

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable server-side compute hooks |
| `headroom_mcp_server` | `true` | Host the `headroom_compress`/`retrieve`/`stats` MCP tools — the proxy executes these **server-side** rather than returning them to the caller. Only tools **G28 itself injected** are ever executed: a same-named tool you declare, or a name the model produces unprompted, is passed back to you untouched. Each execution is also re-checked against the G32 tool policy at the moment of acting. Honours the per-tenant overlay. |
| `hooks` | `[]` | ⚠ Config-driven transforms (filter/sort/project) applied to tool results before they return |

### G16_agent_arch
Agent-architecture enforcement — bounds system-prompt size and tool count.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable agent-architecture enforcement |
| `max_system_prompt_tokens` | `4096` | Budget above which an oversized system prompt is reported (and, in `compact` mode, enforced). Code fallback when the key is absent is also 4096 |
| `system_prompt_overflow` | `warn` | `warn` — leave the prompt byte-identical and record a warning. `compact` — enforce the cap by dropping the **middle**, keeping the opening role and the closing policy, with an explicit elision marker. Before 2026-09-06 this was an unconditional blind **tail** cut, which deleted the end of the prompt — where closure rules, escalation rules and "never include credentials" instructions live. `compact` is still lossy in the middle, which is why `warn` is the default |
| `max_tools_per_agent` | `20` | ⚠ Prune tools above this count |
| `tool_selection_strategy` | `relevance` | When over the cap: `relevance` (keep most-relevant) vs `order` (first N). Relevance matches the request's words against each tool's name, description and parameters; names are split at `_` and at camelCase boundaries, so `startEngine` matches "start the engine". Scored against the conversation, not the system prompt; a tool is cut only when at least `max_tools_per_agent` tools score higher, so a request that matches no tool's words keeps them all |

### G17_loop
| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable loop control |
| `max_iterations` | `10` | ⚠ Hard iteration limit per workflow (too low → workflow stops before completing) |
| `starting_budget_tokens` | `10000` | Token budget for a request that carries a `workflow_id`, measured against that conversation's own prompt: remaining = budget − prompt tokens, reported in the `x-token-opt-state` header. (It used to be a running total per workflow id that re-charged the whole history every turn and was shared by every conversation sending that id.) |
| `compact_output_enabled` | `false` | Opt-in. When remaining < `compact_output_below_tokens`, append "Keep your answer brief: the token budget for this workflow is nearly used up." to the end of the system prompt. The start of the prompt, which the provider caches, is left unchanged. |
| `compact_output_below_tokens` | `500` | Threshold for `compact_output_enabled` |
| `confidence_stop_threshold` | `0.95` | ⚠ Stop early when confidence ≥ this (needs `x_confidence_score`) |
| `wall_clock_timeout_seconds` | `300` | Hard wall-clock stop for a workflow |

### G18_observability
| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable G18 observability (Prometheus counters + savings metrics, export, tracing). Off, every answer is still priced: the spend counter, the spend cap and billing read that cost |
| `langfuse_enabled` | `false` | Emit Langfuse traces. Requires `enabled` **and** Langfuse keys. Gates only trace emission (Prometheus/savings metrics run regardless). OSS default off; the commercial deploy sets it true. Grafana's savings dashboards read `usage_events` and do not need it; only the per-call dashboard's "Langfuse detail" row does. Locally it also decides whether Langfuse runs: the deploys start compose's `tracing` profile when it is on in the base config, a params file or one tenant's overlay (or with `--with-tracing`). |
| `langfuse_host` | `http://langfuse-svc` | **Not read by the proxy.** The Langfuse endpoint comes from the `LANGFUSE_HOST` environment variable (the local compose stack sets `http://langfuse:3000`); keys from `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`. Setting this key changes nothing |
| `prometheus_enabled` | `true` | Expose `/metrics` Prometheus counters |
| `capture_trace_content` | `false` | Store the raw prompt and response in Langfuse traces (all tenants share one Langfuse project). A tenant's override wins. Even when on, a request whose PII G29 or G31 found and left in place (`flag`, or a `block`) is traced without its text, and with it off spans keep only their counts |
| `langfuse_usage_tags` | `true` | Put the request's usage tags (`billing.metering.tags`, under [savings](#savings)) and its trace id on its Langfuse trace. The trace metadata gains `usage_tags` (the object of `usage_events.tags`: allow-listed headers only, credential-shaped values already dropped; the tenant-only tag keys of `billing.metering.tags.tenant_only_keys`, default `user`, are left out of the trace; that list is operator-only here too, so a tenant's override of it is ignored) and `otel_trace_id` (the exported trace's id, else the id of the caller's W3C `traceparent`, kept even when no span is exported; the same value as `usage_events.otel_trace_id`). A request with neither is traced exactly as before, and every existing metadata key is unchanged. A tenant's override wins |
| `langfuse_tag_keys` | `[]` | Usage-tag keys that also become a Langfuse tag `<key>:<value>`, in this order, after `token-optimisation`; only keys the request sent, each cut to Langfuse's 200 characters. Makes traces filterable by, say, run or step in the Langfuse UI. A tenant-only tag key never becomes a tag, even when listed. Needs `langfuse_usage_tags`. The LITE profile sets `[run_id, step, agent, pipeline]` |
| `langfuse_session_tag` | `''` | The usage-tag key whose value becomes the trace's Langfuse session when the request names no workflow or session id (`X-Workflow-ID` / `X-Session-ID` still win), so one run is one session. A tenant-only tag key is never the session. Needs `langfuse_usage_tags`. The LITE profile sets `run_id` |
| `langfuse_session_tenant_scope` | `true` | Make the session id taken from `langfuse_session_tag` `<tenant>::<value>` (cut to 200 characters as a whole). Every tenant shares one Langfuse project and the tag value is the caller's to choose, so unscoped one tenant could add its traces to another tenant's session. `false` uses the value itself: for a single-organisation gateway whose dashboards link to the session by run id (the LITE profile sets `false`). A workflow or session id the request names itself is used as sent either way. **Operator-only**: read from the global config, so a tenant's override is ignored (a tenant may still choose its own `langfuse_session_tag`; the session stays under its tenant id) |
| `label_values.team` / `label_values.feature` | *(unset)* | Allowlist for the `team` / `feature` metric label values. A list bounds cardinality: only `default` and the listed values keep their own label; anything else is folded to `other`. `"*"` keeps every value as-is. Unset, `feature` (any caller's `X-Feature`) keeps only `default`, and `team`, already the authenticated team (the key's team binding or a gateway's `X-Team`), keeps its value. |
| `openllmetry_enabled` | `false` | Enable OTLP auto-instrumentation (set OTLP endpoint first). Needs the `traceloop-sdk` package, which the default image does not include — install it in your image, or the proxy logs a warning and leaves the feature off. Separate from Langfuse tracing (`langfuse_enabled`) |
| `et_weights.input` | `1.0` | ET metric input weight |
| `et_weights.cache_read` | `0.1` | ET metric cache-read weight |
| `et_weights.output` | `4.0` | ET metric output weight (output costs ~4× input) |
| `reasoning_rate_multiplier` | `1.0` | Reporting-only price-book refinement: `>1.0` models a reasoning-token surcharge on the `cost_actual` estimate; `1.0` = none. |
| `batch_discount_multiplier` | `0.5` | Reporting-only: multiplier applied to `cost_actual` **only** for requests served via the native async batch lane (`_native_batch`); `1.0` elsewhere. |

### G19_headroom
Structured pruning of code/JSON/logs/text (line- and structure-based, not a syntax-tree parse). Runs on both request and response paths. Additive to G1's natural-language compression.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable structured context pruning |
| `request_side_enabled` | `true` | Compress structured content in request messages |
| `response_side_enabled` | `true` | Compress structured content in responses / tool outputs |
| `response_side_compress_answers` | `false` | Also rewrite the model's user-visible **answer** content (prose, code, logs, JSON alike — e.g. stripping code comments or deduping sentences). Off by default: the answer is what the caller reads, and rewriting it saves nothing on that call (the provider already generated and billed those output tokens). Response-side **tool results** are compressed regardless; request-side compression is unaffected. |
| `detect_dominance_ratio` | `0.5` | Fraction of non-blank lines that must be code-shaped (or log-shaped) before a payload is pruned as code/logs rather than prose — guards against a single code fence or quoted log line reclassifying a whole prose message |
| `skip_user_json_when_tools` | `true` | Leave a JSON payload the **user** pasted as written when the request offers tools (`tools` or `functions`). Measured on a batch-order dataset with a fetch tool on offer: with the array rewritten into schema+rows the model called the tool in 9 of 20 requests (0 of 20 before), a second turn carrying a ~10k-token tool result, about 6.5x the tokens. Tool results, logs, code and prose are still compressed. `false` = rewrite regardless. Operator-only |
| `min_length_to_compress` | `50` | Skip content shorter than this (chars) |
| *(request header)* `X-Preserve-Content: true` | absent | Per request, not configuration: the caller asks for its messages to reach the model verbatim, and G19 (request side) and G1 leave them alone. It only removes that request's own compression savings; trust and safety (G29–G32) run as usual. Absent, every request is byte-identical. The delegate plugin sends it because a line-numbered file corpus must arrive exact: the `text` strategy still drops a sentence repeated on a line, and G1 rewrites prose. Also accepted as the body field `x_preserve_content`. |
| `compression_strategies.json` | `{remove_empty, dedupe_keys}` | Drop fields holding an empty list or object, dedupe repeated array structures. `null` and `""` are kept: a field that is null or empty is not the same as one that is absent. |
| `compression_strategies.code` | `{strip_comments, strip_whitespace}` | Remove blank lines, and remove comments from a fenced block that names its language (every other line, imports included, is kept as written; a `compress_imports` key is no longer read): `#` for Python, shell, Ruby, YAML, TOML and similar; `//` for C, C++, C#, Java, JS/TS, Go, Rust, Swift, Kotlin and similar. Unlabelled code and other languages keep their comments, since `#` also starts `#include`, `#[derive]`, a shebang or a CSS colour. |
| `compression_strategies.logs` | `{dedupe_lines, truncate_long_lines: 200, always_keep_severities: [ERROR, FATAL, CRITICAL, PANIC]}` | Dedupe repeated log lines, truncate long lines. Lines matching an `always_keep_severities` entry (whole-word, case-insensitive) are never folded into the dedup count — every occurrence survives verbatim (a recurring error is diagnostic signal, not noise); empty list reverts to timestamp-blind dedup of every line |
| `compression_strategies.text` | `{dedupe_sentences, max_sentence_len: 0}` | Drop a sentence repeated on the same line; line breaks and spacing are kept (`0` = no truncation) |

G19 rewrites **every** role, including `system`, so it can shrink the span a provider
measures against its minimum cacheable size. When
`groups.G1_compression.preserve_cacheable_prefix` is on, G19 leaves the in-span messages
whole rather than pruning them under that minimum, when keeping them whole is the cheaper
bill; everything outside the span is pruned as usual. No new knob — see the prefix-cache floor under `G1_compression`.

### g20_prompt_optimizer
Inline application of prompts tuned by the offline optimiser (`scripts/run_prompt_optimization.py`). The heavy optimisation runs out-of-band; the middleware applies the learned templates.

> **Key note (fixed 2026-09-06):** the block is read at `groups.g20_prompt_optimizer` (lowercase) and the template now ships it under that key with `enabled: false`. It previously shipped as `G20_prompt_optimization` — a key the middleware never read — so its `enabled: true` was a no-op and every template-based deployment ran with G20 off. The shipped default is now explicitly what deployments were already getting. Turning G20 on by default is a savings-affecting change that needs a pitch-test-plan quality proof first; to enable it now, set `groups.g20_prompt_optimizer.enabled: true`.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `false` | Apply optimised prompts/templates inline (off by default — see key note) |
| `optimizer` | `builtin` | `builtin` \| `MIPROv2` \| `HRPO` \| `MetaPrompt` \| `dspy` (offline pipeline) |
| `model` | `gpt-4o-mini` | LLM used for optimisation trials |
| `max_prompt_tokens` | `4000` | Upper bound on an optimised prompt |
| `quality_threshold` | `0.95` | Minimum quality score to accept a new prompt |
| `schedule` | `weekly` | How often the offline optimiser re-runs |

### G21_cache_alignment
Reorders messages so shared prefixes are contiguous for provider auto-caching, **and applies a provider cache policy v2**: it emits a deterministic, tenant-scoped OpenAI `prompt_cache_key` (so identical prefixes from a tenant route to the same cache shard, raising the hit rate) and supplies a per-provider `cache_read_multiplier` that lets G18 credit the **real** `cached_tokens` discount from the response into `cost_actual_usd` — replacing the old static `discount_pct` estimate. Final pre-send stage; zero latency / zero quality risk (request content unchanged); cost saving only. Skipped on `bypassed`/`cache_hit`. (See `config/params/` for the full per-provider block.)

Retrieved documents (G07) stay out of the cached prefix and the `prompt_cache_key`: G21 keeps
them just before the latest user turn, wherever an earlier group left them, and an Anthropic
`cache_control` marker goes on the caller's own system prompt, never on them.

The same multipliers price the savings baseline, which is the caller's own request sent
straight to the model it asked for. When that request would have been cached without the
proxy (its provider caches repeated prompts on its own, as OpenAI and Gemini do, or the caller
marked the prompt with its own `cache_control`), the baseline gets the same discount, so
`cost_saving_usd` does not count it. An Anthropic or Bedrock discount the caller did not ask
for, earned by G21's marker or by routing to a provider that caches, stays in the saving.

Markers, the caller's or G21's, are sent only to a provider that caches by marker (Anthropic,
Bedrock). A request routed, cascaded or failed over to any other provider goes without them:
litellm would turn them into a separately billed Gemini cache, or pass them to an
OpenAI-compatible endpoint that may reject them.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable prefix-cache alignment + cache policy |
| `providers.openai.auto` | `true` | Reorder for OpenAI prefix caching |
| `stabilise.enabled` | `false` | Relocate volatile spans out of the cached prefix so it stays byte-stable across turns. Needs `patterns` to do anything |
| `stabilise.patterns` | `[]` | Operator-supplied regexes matching volatile content (timestamps, session ids). **Operator-only on purpose** — a wrong pattern silently relocates the wrong span, and it looks identical to a stabiliser that never fires |
| `stabilise.relocate_to` | `trailing_system` | The only supported target. Never the first user turn: G05's L2 store recomputes its semantic key from post-G21 user turns, so writing there would desynchronise store from lookup |
| `stabilise.max_relocated_chars` | `2000` | Budget for relocated content. An over-budget span is left in place rather than truncated — a partial identifier reaching the model is worse than an unstable prefix |
| `prefix_profile` | `""` | Pin the provider cache-shard key so several artefacts sharing a system prompt land on ONE cached copy instead of each building their own. Per-request override: `X-Prefix-Profile` header |

**Alignment cannot pay out below the provider's minimum cacheable size.** G21 now logs a
line (`cacheable span is N tokens, under <provider>'s M-token minimum`) whenever the span
it is about to mark is too small to be cached — the provider declines in silence, so a
cost that quietly fails to fall was previously the only evidence. It is reported whether
or not `groups.G1_compression.preserve_cacheable_prefix` is enabled, because the default
is off and this is exactly the observation an operator needs before turning it on.
| `providers.openai.prompt_cache_key` | `true` | Emit a deterministic, tenant-scoped `prompt_cache_key` (pure upside; set `false` to disable) |
| `providers.openai.prompt_cache_key_len` | `32` | Hex chars of the sha256 cache key |
| `providers.openai.prompt_cache_retention` | *(unset)* | Optional OpenAI cache retention (`"24h"` \| `"in-memory"`); unset = provider default |
| `providers.openai.cache_read_multiplier` | `0.5` | Cost weight for provider-reported cached input tokens (OpenAI bills cache reads at ~50%) |
| `providers.openai.discount_pct` | `50` | **Legacy, inert.** A modelled discount that was never checked against the provider response; G21 no longer publishes it. Cost now uses the measured `cache_read_multiplier` / `cache_write_multiplier` |
| `providers.openai.cache_write_multiplier` | `1.0` | Cost weight for provider-reported cache-WRITE (creation) tokens. OpenAI does not surcharge writes |
| `providers.anthropic.marker` | `false` | Inject `cache_control` markers (requires Anthropic adapter). Placed only on a request that carries none of the caller's own: Anthropic accepts at most four, and the caller chose where its go. Tenant-overridable — set `true` per Claude-heavy tenant to capture the 90% discount. |
| `providers.anthropic.cache_read_multiplier` | `0.1` | Anthropic bills cache reads at ~10% |
| `providers.anthropic.discount_pct` | `90` | **Legacy, inert** (see above). Notably it claimed a 90% discount even with `marker: false`, i.e. when nothing was cached |
| `providers.anthropic.cache_write_multiplier` | `1.25` | Anthropic bills 5-minute cache creation at ~1.25x the input rate |
| `providers.anthropic.cache_write_multiplier_1h` | `2.0` | 1-hour cache creation is dearer (~2x); applied to the split litellm reports |
| `providers.gemini.cache_read_multiplier` | `0.25` | Gemini implicit-cache hits bill at ~25% |
| `providers.gemini.cache_write_multiplier` | `1.0` | No per-write token charge: implicit caching is free to populate, explicit caching bills storage per token-hour |

### context_editing
Anthropic-native context editing — clears stale tool results / thinking blocks server-side as context fills. Per-tenant opt-in; the OpenAI/Gemini adapters treat it as a no-op, so it is safe to leave enabled cluster-wide and switch on per Claude-routed tenant (`tenants.<id>.groups.context_editing`).

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `false` | Inject the Anthropic context-editing beta (`context-management-2025-06-27`) |
| `strategy` | `clear_tool_uses_20250919` | `clear_tool_uses_20250919` (clears tool results) \| `clear_thinking_20251015` (clears thinking blocks) |
| `clear_tool_inputs` | `false` | Also clear `tool_use` params, not just results (`clear_tool_uses` only) |

### g22_deduplication
Drops near-duplicate consecutive turns of the same role (user or assistant), keeping the last of each run word for word, so the model always sees the latest phrasing of a repeated question. Falls back to character n-gram similarity when sentence-transformers is unavailable. *(Config key is lowercase `g22_deduplication`.)*

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable semantic deduplication |
| `dedup_threshold` | `0.92` | Cosine similarity threshold (0.90–0.97 recommended) |
| `embedding_model` | `BAAI/bge-small-en-v1.5` | Embedding model when `use_embeddings: true` |
| `use_embeddings` | `false` | `false` = n-gram fallback (no extra dependency) |
| `tenant_thresholds` | `{}` | Per-tenant threshold overrides |

### G23_streaming_compression
A measurement, not a saving: counts the output tokens that collapsing repeated n-gram patterns in each answer (served or streamed) would remove, as `token_opt_g23_compressible_output_tokens_total{tenant_id}`. The answer reaches the client unchanged and nothing reuses a shorter copy, so G23 records no savings step. (It used to add the compressed copy to the response as `x_compressed_content`, cached with it, and book it as savings.)

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable the measurement |
| `min_repeat` | `3` | Repetitions before a phrase counts as repeated |
| `ngram_size` | `5` | Words per n-gram |

### G24_adaptive_bypass
Runs first in the pipeline. Loads learned rules and populates `ctx.skip_groups` so groups that historically show negative savings for a request pattern are skipped.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable adaptive bypass |
| `rules_file` | `config/adaptive_bypass_rules.yaml` | YAML of learned skip rules (generated + reviewed offline) |

**Tuning the rules (offline).** The `rules_file` is produced by a two-step, human-in-the-loop workflow — nothing is auto-applied:

1. **Analyse** — `scripts/analyse_savings_patterns.py` scans live Prometheus metrics (`--prometheus http://localhost:9090`) — or a directory of ROI run outputs (`--run-dir`) — and writes `analysis/pattern_report.json`, flagging G-groups that consistently *add* tokens for a given request pattern, with a confidence score per candidate.
2. **Review & approve** — `scripts/review_bypass_candidates.py --input analysis/pattern_report.json --tenants <ids>` (or `--global`, said explicitly; one of the two is required) presents each candidate for approve / reject / modify and writes the approved skip rules to `config/adaptive_bypass_rules.yaml`, stamping confidence, approver, timestamp and the tenant scope on each. A rule that names `datasets` applies only to requests tagged with one of them (`X-Dataset` / `dataset_id`); untagged traffic never matches it. Use `--auto-approve 0.8 --non-interactive` to promote only candidates above a confidence threshold.

G24 picks up the rules file on the normal config-reload cycle (local) or after the deploy uploads it to the config bucket (GCP). With an empty or missing `rules_file`, G24 is a no-op.

### G25_adaptive_reasoning
Selects the reasoning effort before G12 applies it. Only fires on reasoning-capable models
(o1/o3/o4, Claude, Gemini). Setting `reasoning_effort` explicitly in the request bypasses
classification entirely.

**It prefers G06's decision.** G06 has already classified this request's complexity in
order to pick a model tier, so when that classifier ran, G25 reuses its answer instead of
running a second, differently tuned keyword classifier over the same text. The two
disagreed materially — `explain` / `compare` / `analyse` are *complex* to G06 and *medium*
to G25, and G06 also weighs word count while G25 has no size signal. When G06 said
`simple`, G25 selects `off`. Anything else falls through to the keyword classifier.

G06's tier is deliberately **not** used when the caller sent `x_complexity`, a routing rule
pinned the model, a cascade planned it, or G06 is disabled: those express *routing* intent,
and treating them as a reasoning decision would mean `x_complexity: simple` silently
disabled extended thinking — a coupling no caller asked for.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Enable adaptive reasoning classification |
| `use_routing_complexity` | `true` | Reuse G06's complexity tier. `false` = keyword classifier only (the pre-2026-09-04 behaviour). |
| `routing_complexity_map` | `{simple: 'off'}` | G06 tier → effort. `{}` disables the mapping without disabling the feature. Quote `'off'` — bare `off` is YAML boolean `false`. |
| `default_effort` | `medium` | Effort when no keyword matches. This is a keyword classifier, so "no match" is the **common** case — this value is the behaviour for most traffic, not an edge case. |
| `scan_roles` | `["user"]` | Which roles are scored. A system prompt is static across a workload, so scoring it pins every request under that prompt to one tier. |
| `effort_floor` | `'off'` | Lowest effort G25 may select, applied literally. `off` is a rung **below** `low`, so a floor of `low` genuinely blocks it — set `low` to guarantee every request gets at least minimal reasoning. **Upgrade note:** a config predating the `off` rung that says `effort_floor: low` keeps its current behaviour until changed. Quote the value: bare `off` is YAML `false`. |
| `effort_ceiling` | `medium` | Highest effort G25 may select. The default is the o-series **provider default**, which makes G25 **non-increasing**: it may lower reasoning effort but never raise it above what the caller would have been served anyway. Measured on DS18 (2026-09-07) a `high` ceiling spent **2.7x** the reasoning tokens (+37.8% output tokens) while the arm's own facts gate passed 30/30 — the escalation bought no checked fact. Raise it to `high` deliberately if you have measured a benefit for your workload. An unrecognised value (a typo, a null, or a bare `off`, which YAML reads as the boolean false) falls back to the code default `medium` with a WARNING; before 2026-09-09 it fell back to `high`, so a malformed ceiling failed OPEN to the most expensive tier the group can select. Raising this to `high` also requires `escalate_above_provider_default: true` wherever `high` is above the provider's own default. |
| `escalate_above_provider_default` | `false` | G25 never selects an effort above the routed **provider's own default**, which is asked of the provider adapter rather than assumed (`medium` on the OpenAI o-series and on Gemini; `off` on a provider where extended thinking is opt-in). `effort_ceiling` alone made the group non-increasing only on OpenAI: where reasoning is opt-in, a `medium` ceiling turned thinking ON for a caller who never asked, raising the bill under a knob documented as lowering it. Set `true` to let the configured ceiling apply on its own. `effort_floor` still wins over both. |
| `extra_reasoning_prefixes` | `[]` | Additional reasoning-model name prefixes |

### G26_context_budget
Budget-aware context management. Treats the model's context window as a budget assessed **before** the call: when the assembled prompt (messages + tool definitions) exceeds `compact_at_pct` of the **usable window**, G26 compacts the older span of the conversation back down toward `target_pct`.

**Usable window** = the model's total context window (from `model_context_window`, exact key → longest matching prefix → `default_context_window`) **minus the output reservation** — the caller's own `max_tokens` when set, otherwise `reserve_output_tokens`. Providers reject a call when `prompt + max_tokens > context_window`, so this is the budget that actually matters.

**The ladder.** Rungs run cheapest-first, and each one only runs if the prompt is *still* above `target_pct` after the previous one:

1. **prune** — drops byte-exact duplicate turns and truncates stale tool results to `tool_result_max_chars`. Free; never drops a message carrying `tool_calls`/`tool_call_id`.
2. **compress** — deterministic prose compression (the shared `prose_compress` engine, also used by G01/G08/G11). Idempotent and code/URL-safe; a compressed result is kept only when it is genuinely shorter.
3. **summarize** — ⚠ **lossy** — one cheap-model (`summary_model`) summary replaces the whole old span as a single `system` message. Summaries are cached per conversation prefix for `summary_ttl_seconds`, so later turns of the same conversation reuse them instead of paying for a second summarisation. **A summary keeps the gist, not every detail:** a specific value buried in the compacted span (an id, a code, a time window) can be summarised away, and the model will then answer *without* it — confidently, on a normal HTTP 200. Measured 2026-09-03: on a compacted ~12k-char policy document, rungs `compress+summarize` alone (with `rungs.drop` **off**, the shipped default) cut 2,588 → 259 tokens and the model could no longer answer a question about a detail that existed only in that span. Rung 4 is not the only lossy rung — it is only the *most* lossy. If a conversation's older turns contain details that must survive, raise `keep_recent_turns` or `target_pct`, or park the content with **G28** instead, whose reference is fetched back verbatim.
4. **drop** — **opt-in and lossy**: drops the oldest turns outright as a hard-fit guarantee. Only reach for it when fitting the window matters more than recall; it is mainly useful when rung 3 is disabled or its summariser is unavailable.

**What is never touched:** every `system` message, and the most recent `keep_recent_turns` exchanges (a "turn" is a user+assistant pair, so `6` protects the last 12 messages). Rung 2 also never rewrites `role:"tool"` results or JSON-shaped content — those are data, not prose. Rung 3 replaces the old span only when the summary is genuinely smaller than what it replaces. Every cut is snapped to a tool-safe boundary, so a `role:"tool"` result is never separated from the assistant turn that declared it (an orphaned `tool_call_id` is a provider 400). If no safe boundary exists, G26 passes the request through unchanged — as it does on any internal error.

`target_pct` must be below `compact_at_pct`; the gap is deliberate hysteresis that stops every subsequent turn re-triggering compaction. A configuration with `target_pct >= compact_at_pct` is clamped (with a one-time warning) rather than rejected.

Related: **`context_editing`** (above) delegates the same job to Anthropic's native server-side context management for Claude-routed traffic. The two are complementary — `context_editing` is Claude-only and provider-side; G26 is provider-agnostic and runs in the proxy — and can be enabled together.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `false` | Enable budget-aware compaction. Off = byte-identical passthrough |
| `compact_at_pct` | `85` | ⚠ Fire when the prompt exceeds this % of the usable window |
| `target_pct` | `60` | ⚠ Compact down toward this % (must be < `compact_at_pct`; clamped if not) |
| `keep_recent_turns` | `6` | Newest **exchanges** (user+assistant) kept verbatim, never compacted — same meaning as G10's sliding window |
| `reserve_output_tokens` | `1024` | Output headroom assumed when the caller sets no `max_tokens` |
| `rungs.prune` | `true` | Rung 1 — duplicate drop + tool-result truncation |
| `rungs.compress` | `true` | Rung 2 — deterministic prose compression |
| `rungs.summarize` | `true` | ⚠ Rung 3 — **lossy** — cheap-model summary of the old span (cached). Keeps the gist; a specific value inside the compacted span can be summarised away |
| `rungs.drop` | `false` | ⚠ Rung 4 — **lossy** drop-oldest hard-fit guarantee. Opt-in |
| `tool_result_max_chars` | `4000` | Rung 1 — truncate old tool results longer than this |
| `prune_min_chars` | `200` | Rung 1 — only drop repeats at least this long. Shorter repeats ("yes", "ok") are real conversation, not boilerplate |
| `summary_model` | `gpt-4o-mini` | Rung 3 summariser (BYOK-resolved like any other model) |
| `summary_ttl_seconds` | `3600` | Summary cache TTL, keyed per conversation prefix |
| `summary_max_turns` | `80` | ⚠ How much of the old span the summariser actually reads. Too low and the *middle* of a long thread never reaches it |
| `summary_max_tokens` | `400` | Length cap on the summary written back |
| `summary_retry_max_tokens` | `2048` | One retry with this budget when the summary stops at its cap, empty or cut off part way (`0` = no retry); still empty or cut off → the span is kept, not replaced |
| `summary_max_input_tokens` | `24000` | ⚠ Hard **size** cap on what is sent to the summariser. A message count alone cannot stop an oversized span from exceeding the summariser model's own window (a failed summariser means no compaction at all) |
| `summary_prefix_lookback` | `12` | How far back to look for a cached summary of an earlier prefix of the same conversation. On a hit only the newer turns are summarised, so a live conversation reuses its summary instead of regenerating it every turn |
| `metrics_enabled` | `true` | Emit `token_opt_context_budget_compactions_total{tenant_id,rung}` |
| `default_context_window` | `128000` | Window used when the model matches no `model_context_window` entry |
| `model_context_window` | *(see template)* | Map of model (or model prefix) → total context window |

All keys are per-tenant overridable under `tenants.<id>.groups.G26_context_budget`. `model_context_window` is deliberately operator-level only in the portal — a wrong value there forces premature compaction for every request.

### G27_multimodal
> **Reserved slot — no image transform ships, and it is off by default.** This proxy's token accounting does not measure image content: `count_messages_tokens` sums only `text` content parts, no pricing entry prices an image, and no provider adapter models one. A byte-level image optimisation therefore cannot reduce a token this proxy measures or bills, while re-encoding would silently alter your payload. The previous implementation delegated to a third-party image compressor and recorded `bytes // 4` as a token saving — a unit that appears nowhere else in the ledger, which nonetheless reached `usage_events.group_savings`. Both were removed on 2026-09-07, along with the `min_bytes`, `quality` and `provider` knobs. Enabling this group is harmless: the request passes through unchanged and no savings step is recorded. A real multimodal optimisation needs an image-token model, image-aware pricing and a vision quality gate first.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `false` | Reserved. `true` changes nothing today. |

### G28_ccr
> **Available since 2026-09-03, still off by default.** The earlier availability guard is lifted: the content store is now Redis-backed and content-addressed (key = sha256 of the block), so a `[CCR:ref]` survives a restart and resolves across instances, and `ttl_seconds` is honoured. Measured savings are **regime-dependent and published two-sided**: **−63% tokens at a 17% expansion rate, +30% at 100%** (break-even around 75–80%) — CCR pays only when parked content is rarely read back. It substitutes only for a client that has **proven** it can resolve a reference (`require_proven_resolver`), refuses to substitute at all when the store is unreachable, and revokes that proof the moment a client answers without resolving one. For plain long conversations prefer **G26 Budget-Aware Context Management**.

Contextual Content Reuse. Replaces a large content block (≥ `min_tokens`) with a compact `[CCR:sha256]` reference token before the call, then exposes MCP tools (`headroom_compress`/`retrieve`/`stats`) so the model can fetch the full text on demand. Runs on both request and response paths. The `headroom_*` tool names are a shipped API surface; no third-party package is involved. Without Redis it refuses to substitute a reference rather than storing one nothing can resolve.

**Off by default.** A `[CCR:ref]` is only resolvable by a client that runs the `headroom_retrieve` agent loop (calls the tool, re-sends the result). In a plain pass-through chat completion the model can't resolve the reference and answers from a gutted context, so enable G28 only for cooperating agent clients. The **system instruction is never replaced** unless `compress_system_prompt` is explicitly set true — losing it silently strips the policy/facts the answer depends on.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `false` | Enable context compression & reuse (agent clients only) |
| `min_tokens` | `300` | Minimum block size eligible for CCR |
| `ttl_seconds` | `86400` | Redis TTL for stored content (24h) |
| `expose_mcp_tools` | `true` | Inject `headroom_*` tools into the request (only for callers that already send tools) |
| `require_proven_resolver` | `true` | Send full content until this client has demonstrated it can fetch a block back |
| `resolver_proof_ttl_seconds` | `3600` | How long that proof stays valid. Kept in Redis, so proof **and revocation** are shared by every worker and instance — a client that stops resolving is demoted everywhere at once. Operator-only (not a portal knob) |
| `max_store_chars` | `200000` | Cap on model-supplied text accepted into the shared store |
| `compress_system_prompt` | `false` | Allow CCR to replace the system instruction (keep false for pass-through) |

### G30_guardrails
**Trust & Safety.** Prompt-injection / jailbreak scanner over the user prompt, using a precision-biased heuristic ruleset (`guardrails/injection.py`). Runs **unconditionally right after G24** — before the G04-bypass / G05-cache stage and outside the `skip_groups` loops — so it can't be disabled by adaptive bypass, still guards bypass/cache traffic, and refuses malicious prompts before optimisation spends tokens. A `block` match short-circuits the whole pipeline with an OpenAI content-filter response (HTTP 200, `finish_reason: "content_filter"`), billed once like a bypass. Metrics: `token_opt_guardrail_events_total{category,action}`; PII-free audit rows (`guardrail.flagged` / `guardrail.blocked`). Per-tenant via `tenants.<id>.groups.G30_guardrails`.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Run the guardrail scanner |
| `mode` | `flag` | `allow` (passthrough, no scan) · `flag` (detect + record, pass) · `block` (refuse on match) |
| `threshold` | `0.5` | Minimum rule severity to fire; raise to require higher confidence. Never above the strongest active rule (that would be `mode: allow`), and a tenant's own (portal) value never above the weakest built-in rule (0.8) |
| `scan_roles` | `[user]` | Message roles scanned (untrusted content only by default) |
| `metrics_enabled` | `true` | Emit the Prometheus counter |
| `extra_rules` | `[]` | `[[id, category, severity, regex], …]` operator/managed additions (Enterprise ships a managed red-team ruleset feed) |
| `block_message` | *(built-in)* | Optional custom refusal text |
| `scan_response` | `false` | Opt-in: also scan the **model's output** for injection/jailbreak content (a model echoing an attack payload or emitting unsafe instructions). Default off = shipped behaviour unchanged. Non-streaming responses only. |
| `response_mode` | `flag` | When `scan_response`: `flag` (detect + record) · `block` (withhold the unsafe answer with a content-filter 200; the LLM already ran, but the caller never sees the flagged output, and it is not cached; the call is still recorded at the provider's billed usage, for cost, tokens and the spend cap). |
| `response_block_message` | *(built-in)* | Optional custom text for a withheld response. |

### G31_context_trust
**Trust & Safety (Context Quality).** Indirect / RAG prompt-injection defence. G30 scans the untrusted **user** prompt, but retrieval (G07) and memory (G10) then append retrieved documents and stored memories into the prompt as `system` / `tool` messages **after** G30 has already run — so a poisoned document in the vector store or a poisoned stored memory would otherwise reach the model un-inspected. G31 re-runs the same `guardrails/injection.py` scanner over the **assembled** context (the `system` / `tool` roles), right after the G07/G10/G22 stages and **outside the `skip_groups` loops** (non-bypassable). A `block` match short-circuits with an OpenAI content-filter response (HTTP 200, `finish_reason: "content_filter"`) exactly like G30; `strip` mode drops only the offending injected message (or multimodal text part) and continues. Optionally (`pii_mode`) it also runs the **same G29 `PiiDetector`** over that retrieved content, so a PII-laden retrieved document can't reach the model or cache either — G29 runs *before* retrieval so it never sees it. Retrieved-context masking is **irreversible** (`[EMAIL]`, no vault): retrieved PII is not the caller's data to restore, and adding it to the reversible vault would let the model echo it back and have G29's response path rehydrate it. Metrics: `token_opt_context_trust_events_total{category,action}` (PII events use `category=pii:<ENTITY>`); the PII pass records on the dedicated `context_trust_pii_*` context fields + a `source:"retrieved"` audit row, separate from G29's request-side redaction. Per-tenant via `tenants.<id>.groups.G31_context_trust`.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Run the context-trust scanner |
| `mode` | `flag` | Injection: `allow` (passthrough) · `flag` (detect + record, pass) · `block` (refuse on match) · `strip` (drop the poisoned injected content, continue) |
| `threshold` | `0.5` | Minimum rule severity to fire; capped as for G30 |
| `scan_roles` | `[system, tool]` | Roles that retrieval/memory inject into (`user` is G30's job) — shared by the injection and PII passes |
| `metrics_enabled` | `true` | Emit the Prometheus counter |
| `extra_rules` | `[]` | `[[id, category, severity, regex], …]` your own additions |
| `managed_rules` | `record` | What the managed rules (in `managed_extra_rules`, written by the Enterprise ruleset feed) do. `record`: a match is counted (`token_opt_context_trust_managed_recorded_total{rule_id}`, on the Trust & Safety dashboard) and audited (`context_trust.managed_recorded`), and the request is left alone. `enforce`: they act under `mode` like any other rule. Operator-only; per tenant via `tenants.<id>.groups.G31_context_trust` |
| `managed_rules_enforce` | `false` | A tenant's own opt-in to enforcement (portal knob). It can only add enforcement: `false` does not undo an operator's `managed_rules: enforce` |
| `block_message` | *(built-in)* | Optional custom injection-refusal text |
| `pii_mode` | `off` | PII pass over retrieved content: `off` · `flag` (detect + record) · `mask` (irreversible `[EMAIL]` placeholders) · `block` (refuse). Uses the G29 engine. |
| `pii_entities` | `[]` (unset) | Subset of `EMAIL/US_SSN/CREDIT_CARD/PHONE/IP_ADDRESS` (+ `phi`); unset = the PII default set. A `phi` token expands to the PHI set. |
| `pii_phi` | `false` | Also scan health identifiers (DEA/NPI/MRN/ICD10) in retrieved content (same precision-biased detectors as G29) |
| `pii_use_presidio` | `false` | Augment the regex tier with Presidio recognisers when installed |
| `pii_block_message` | *(built-in)* | Optional custom refusal text for a `pii_mode: block` |


### G32_tool_eligibility
**Trust & Safety (Action Eligibility).** Checks every tool call the model *requests* against a
per-tenant allow/deny policy, on the response path and **ahead of every stage that could execute
one** (G14 → G28 → G15). This closes a real gap: `g15_server_compute.py` dispatches server-side
handlers by bare name match against a hardcoded set with no authorization of its own, so a
prompt-injected model could otherwise trigger a tool it should never reach.

| Key | Type | Default | Meaning |
|-----|------|---------|---------|
| `enabled` | bool | `true` | Master switch. |
| `mode` | enum | `flag` | `off` = policy not evaluated; `flag` = record ineligible calls, serve unchanged; `block` = strip the call. **`off`, not `allow`** — this group's own config already uses "allow" twice below, so `mode: allow` would be ambiguous (G29 uses `off` for the same reason). YAML resolves an unquoted `off` to the boolean `false`; the proxy maps it back, so `off` and `"off"` both work. |

> **`mode` also governs server-side execution.** `flag` leaves the *response* untouched, but it does **not** mean the proxy will act on a call the policy denies: the auto-execution sites (`G15_server_compute`, `G28_ccr`) refuse a denied tool in every mode except `off`. Recording a call as denied and then executing it is the failure this closes. A refused call is still returned to the caller, unexecuted, and is counted on `token_opt_tool_dispatch_blocked_total{reason}` (`not_injected` / `policy_denied` / `evaluation_error`) with a `tool_dispatch.blocked` audit row — deliberately separate from `token_opt_tool_eligibility_denied_total`, which counts what the *response* gate denied.

> **`off` and YAML booleans.** YAML 1.1 resolves an unquoted `off` / `no` to `false` (and `on` / `yes` to `true`) before the proxy sees it. For the groups that have an `off` mode — G29 `mode`, G31 `pii_mode`, G32 `mode` — the proxy maps the boolean back to `off`, so both spellings work. Quoting (`mode: "off"`) is still the clearer habit. G30 and G31's `mode` spell passthrough `allow`, which is not a YAML boolean and needs no quoting.
| `policy.allow` | list | `[]` | fnmatch globs, **case-sensitive** (e.g. `db_read_*`). |
| `policy.deny` | list | `[]` | Globs that are always ineligible. **Deny wins over allow**, so adding a tool to `allow` can never re-open something denied. |
| `policy.default` | enum | `allow` | What an unmatched tool gets. `deny` turns the policy into an **allowlist**. |
| `block_message` | str | *(built-in)* | Assistant text used when `block` strips EVERY call from a response (a message with neither content nor `tool_calls` is invalid for most clients). |
| `metrics_enabled` | bool | `true` | Emit `token_opt_tool_eligibility_denied_total{tenant_id,mode}`. |

Shipped `enabled: true, mode: flag` with empty lists and `default: allow` — that combination can
never deny anything, so the default install is byte-identical until you write a policy.

**Malformed globs are rejected, not ignored.** `fnmatch` never raises on a bad pattern, it
silently matches nothing — fail-safe in `allow` but fail-*dangerous* in `deny`, where a typo would
quietly stop denying. Patterns are validated at write time (the portal returns 422 naming the
offending pattern) and at load time (WARNING + the last-good policy is retained).

**Limitation — streamed responses are NOT gated.** `_stream_response` relays provider chunks
unchanged and skips the response pipeline, so a streaming client's tool calls bypass this group.
Same limitation the G29/G30 response scans carry. Keep tool-capable calls non-streaming if you
need the gate.

Stripping a call sets `ctx.no_cache`, so G05 never stores a policy-specific answer that would
outlive a policy change. Per-tenant via `tenants.<id>.groups.G32_tool_eligibility`; the
**[Enterprise]** portal ships a Tool Policy tab with a dry-run tester.

### G29_pii_redaction
**Trust & Safety.** PII detection + redaction (`guardrails/pii.py`): email, US SSN (separated forms only), Luhn-validated credit card, North-American phone, IPv4 — plus an optional Microsoft Presidio backend for higher recall. Runs **right after G30, before G04/G05** so cache keys/embeddings, RAG, memory, and CCR only ever see redacted content; in `mask` mode it also scrubs the raw `rag_query` snapshot and the `original_messages` copy. Reversible masking (default) shows the model numbered placeholders (`[PII:EMAIL:1]`) and the **non-streaming** response restores them for the data owner (response-side redaction is non-streaming-only in this version). Metrics: `token_opt_pii_redactions_total{entity_type,action}`; PII-free audit rows (`redaction.flagged` / `redaction.applied` — entity types + counts only, never the matched value). Per-tenant via `tenants.<id>.groups.G29_pii_redaction`.

| Parameter | Default | Description |
|---|---|---|
| `enabled` | `true` | Run the detector |
| `mode` | `flag` | `off` · `flag` (detect + record) · `mask` (replace in place) · `block` (refuse a request containing PII) |
| `reversible` | `true` | Mask mode: numbered placeholders + response-side restore for the caller |
| `scan_roles` | `[user, assistant, tool]` | Roles scanned (the developer's system prompt is left untouched) |
| `entities` | `[]` | Empty = all built-in **PII**; or narrow, e.g. `[EMAIL, CREDIT_CARD]`. **PHI is opt-in** — add health entities explicitly (`[DEA, NPI, MRN, ICD10]`) or the `phi` shortcut token. |
| `phi` | `false` | `true` = **also** scan health identifiers (DEA & NPI checksum-gated; MRN & ICD-10 require a medical context cue, so a bare number / dotted code isn't flagged). Precision-biased, opt-in — default off keeps PII-only behaviour. Flows through the same `flag`/`mask`/`block` modes. |
| `use_presidio` | `false` | Optional higher-recall backend (needs `presidio-analyzer`; regex tier is the default) |
| `metrics_enabled` | `true` | Emit the Prometheus counter |
| `block_message` | *(built-in)* | Optional custom refusal text |

### webhooks  *(#4 outbound events — [Enterprise])*

Core signal sites emit **PII-free** events through the OSS `events.py` seam; the **[Enterprise]**
delivery product delivers them to a tenant's registered HTTPS endpoints (portal `/portal/webhooks`).
On an OSS/self-host deploy no dispatcher is installed, so emission is a no-op. Event types:
`spend_cap.reached`, `budget.threshold`, `guardrail.block`, `pii.detected`, `trial.threshold`,
`trial.expired`, `team_spend_cap.reached`, `team_budget.threshold` (the last two carry the
`team`; see [teams](#teams--a-team-level-under-the-tenant)). Delivery is
HMAC-SHA256 signed (`X-TokenLean-Signature: sha256=<hex>` over the raw body, per-endpoint secret
shown once at registration, stored Fernet-encrypted) with bounded exponential-backoff retry and a
Redis dead-letter on final failure.

The `budget.threshold` event is triggered by an **OSS** knob — `rate_limit.spend_cap.warn_pct`
(default `0` = off): when >0, a one-shot event fires the first time monthly spend crosses that
percentage of the cap (de-duped per tenant per month). The delivery-tuning block is read by the
commercial dispatcher:

| Parameter | Default | Description |
|---|---|---|
| `webhooks.timeout_seconds` | `5` | Per-attempt HTTP timeout for a delivery POST |
| `webhooks.max_attempts` | `3` | Total delivery attempts before dead-lettering (bounded exponential backoff) |
| `webhooks.retry_base_delay` | `0.5` | Backoff base (seconds); attempt *n* waits `base × 2ⁿ` |
| `rate_limit.spend_cap.warn_pct` | `0` | **(OSS)** >0 → emit a one-shot `budget.threshold` when spend first crosses this %% of the cap |

### orchestration  *(F2 intent-based multi-agent orchestration — engine OSS, console [Enterprise])*

Routes a request to a registered **downstream agent** (any OpenAI-compatible endpoint) by intent,
instead of the normal LLM. Default **off / no-op** (no agents → byte-identical path). Runs after G06,
before the Stage 3 optimisations; a match short-circuits the LLM call (the agent's answer still runs
response-side groups + billing). Per-tenant override `tenants.<id>.orchestration.*` — a tenant's
`agents` list **replaces** the global one (never merges) so agents never leak across tenants.

| Parameter | Default | Description |
|---|---|---|
| `orchestration.enabled` | `false` | Master switch; `false` → no-op |
| `orchestration.confidence_threshold` | `1` | Min matched `match` keywords to dispatch (else fall back to the LLM) |
| `orchestration.agents` | `[]` | List of `{id, url, match:[keywords], description?, model?, api_key_env?, max_tokens?, timeout_seconds?}`. `url` = the agent's OpenAI-compatible endpoint; `match` = heuristic intent keywords; `max_tokens` = optional per-agent output budget. `api_key_env` names the server environment variable holding the agent's API key and is **operator-only**: it is honoured only when an agent with the same `id`, `url` and `api_key_env` is defined in this config (globally or under a static `tenants.<id>.orchestration`). Agents saved from the portal are called without a key, and the portal does not store `api_key_env`. **`url` reach:** an agent defined in this config (same `id` and `url`) may name a host on your own network, e.g. a compose service; any other agent must name a public host: no single-label name, no `.internal` / `.local` / `.svc` name, no address that is not public (in any spelling, such as `2852039166`), and its name is resolved before each call and refused if it points inside. The metadata service and loopback are refused for every agent |

The managed registry console (declare/govern agents in the portal), routing-decision audit, and a
managed ML intent classifier are the **[Enterprise]** layer — <https://tokenlean.cbeyond.cloud/>.

### delegation  *(worker presets for delegated calls — engine OSS, console [Enterprise])*

A caller sends `X-Preset: <name>`; the proxy prepends that preset's instructions as a `system`
message (also counted in the savings baseline) and uses its model and, when set, its temperature.
Resolved once at pipeline entry, after the tenant, team and operator overlays and before rate
limiting, guardrails, caching and routing, so every stage sees the final request. No header →
byte-identical. Lookup: a preset for the caller's authenticated team, then one with no team. An
unknown name → **400 `preset_not_found`**, never a request without the instructions. A tenant's
`presets` list **replaces** the global one. Edits reach every instance within the 60s tenant-config
cache.

| Parameter | Default | Description |
|---|---|---|
| `delegation.presets` | `[]` | List of `{name, team?, model, temperature?, instructions}`. `name`: 1-64 letters, digits, `.`, `_`, `-`. `model`: a model this proxy serves (otherwise the usual `model_not_configured` 400). `temperature`: 0-2. `instructions`: required, ≤ 8,000 characters. Invalid entries are skipped with a WARNING; at most 50 are read |
| `delegation.reference_model` | `""` | **[Enterprise]** delegation summary only: prices the worker's input tokens at this model to show an **estimated** counterfactual beside the measured worker cost. Display only, never billed; `""` hides it |

The request also carries usage tag `preset=<name>`. The presets console, its audit trail and the
delegation summary are **[Enterprise]** — <https://tokenlean.cbeyond.cloud/>.

### learning  *(F1 agentic learning loop — [Enterprise] managed)*

A managed background job that mines the OSS-core `usage_events` ledger and emits per-tenant G24
adaptive-bypass rules for optimisation groups that run but realise ≈no tokens. No-op in OSS (the miner
ships only in the commercial image). Default **off**. Per-tenant override under
`tenants.<id>.learning.signal_miner.*`.

| Parameter | Default | Description |
|---|---|---|
| `learning.signal_miner.enabled` | `false` | Master switch; `false` → total no-op |
| `learning.signal_miner.interval_seconds` | `900` | Minutes between mining passes (min 60; hot-reloadable) |
| `learning.signal_miner.window_hours` | `168` | Lookback window over `usage_events` |
| `learning.signal_miner.min_samples` | `200` | Ignore cohorts thinner than this (noise floor) |
| `learning.signal_miner.max_avg_saving_per_run` | `5.0` | Tokens/run at/below which a group is "unproductive" |
| `learning.signal_miner.skippable_groups` | `[G01, G20, G22]` | Groups the loop may auto-skip (a hard code denylist protects cache/routing/safety/observability) |

## Appendix — knob coverage caveats

A source audit (2026-07-03) found four classes of knob where the template surface and the code
don't fully line up. Documented here so the reference stays honest; the first group is safe to use
today, the rest are follow-up work.

### A. Surfaced into the template on 2026-07-04
These knobs are read by **wired** middleware via `cfg.get(...)` and were previously code-only defaults;
they were added to `config.yaml.template` on 2026-07-04 so they are visible and tunable. Listed here
for reference (all now appear in their group's section above):

| Group | Key | Default | Effect |
|---|---|---|---|
| `G4_bypass` | `db_cache_ttl_seconds` | `60` | DB-rule cache TTL (was a hardcoded constant) |
| `G10_memory` | `skills_qdrant_enabled` | `true` | `false` → non-Qdrant skill-injection fallback |
| `G11_output` | `fallback_max_tokens` | `null` | Optional static `max_tokens` cap while no completion-size evidence exists (replaces the removed input-derived heuristic + `absolute_default_max_tokens`) |
| `G14_tool_output` | `max_field_tokens` / `max_result_tokens` | `200` / `500` | ⚠ Per-field / whole-result truncation caps (were module constants) |
| `G16_agent_arch` | *(fallback alignment)* | — | `_MAX_SYSTEM_PROMPT_TOKENS`/`_MAX_TOOLS_COUNT` absent-key fallbacks realigned 800→4096 / 10→20 to match the template |

### B. Config-first knobs — config wins, env is the fallback (item 83a)
These read from `groups.<GROUP>.*` in the hot-reloaded proxy config **first**; if a key is absent
they fall back to the matching env var (or its built-in default). Setting them in `config.yaml` now
takes effect, and existing env-var deployments keep working unchanged. Resolution is global
(`config_loader.get_proxy_config()`) — these are infra knobs (cache TTLs / timeouts / pruning), not
per-tenant quality knobs.

| Group | Config key(s) | Env fallback | Default |
|---|---|---|---|
| `G8_tools` | `registry_cache_ttl_seconds`, `mcp_manifest_cache_ttl_seconds`, `mcp_http_timeout_seconds`, `tool_usage_ttl_days`, `pruning.inactivity_threshold_days` | `TOOL_REGISTRY_CACHE_TTL_SECONDS`, `MCP_MANIFEST_CACHE_TTL_SECONDS`, `MCP_HTTP_TIMEOUT_SECONDS`, `TOOL_USAGE_TTL_DAYS`, `TOOL_INACTIVITY_THRESHOLD_DAYS` | `300 / 300 / 10.0 / 90 / 30` |
| `G2_template_registry` | `deprecation_warn_days`, `template_history_ttl_days`, `max_history_per_version` | `TEMPLATE_DEPRECATION_WARN_DAYS`, `TEMPLATE_HISTORY_TTL_DAYS`, `TEMPLATE_MAX_HISTORY_PER_VERSION` | `30 / 90 / 1000` |

> `G5_cache.temporal_replay_enabled` was **removed** (2026-07-04) — it had no reader (a knob for the
> unwired `G05TemporalActivity` alternate runtime), so it silently did nothing; the key was deleted
> from the template rather than left as a phantom.

### C. Env-only knobs (by design)
| Group | Env var | Default | Purpose |
|---|---|---|---|
| `G7_retrieval` | `QDRANT_LOCAL_NOAUTH` | `0` | Skip GCP token fetch on local/non-GCP |

### D. Pending wiring (source-audit finding — verify before relying)
The following knobs are read by classes that the audit reports are **not registered in
`pipeline.py`**, so they are inert until the class is wired: `G5` `temporal_activity_cache` /
`idempotent_activities` / `activity_cache_ttl_seconds` (`G05TemporalActivity`).

> **Removed 2026-10-01.** `G4` `fuzzy_similarity_threshold` (`G04DBResolution`, a database
> answer cache with no tenant column, so one tenant's stored answer would have served
> another's question), `G8` `mcp_enabled` (`G08MCPLoader`) and `G16` `langgraph_enabled`
> (`G16LangGraphRuntime`, which priced runs from a hardcoded table and counted cost at a
> flat rate per token) were on the list above. The G03 middleware class `G03DocPipeline` and
> its out-of-distribution fallback (the `OOD_SIMILARITY_THRESHOLD` / `OOD_MAX_RETRIES` env
> knobs, and a shared `broad-domain-index` collection) were never called either, and the
> same was true of the Mem0 adapter middleware (`G10Mem0Adapter`, which looked memories up
> by bare `user_id` in one collection shared by every tenant), the TOON legend module
> (`g13_toon.py`), G10's skill writers, and G18's usage-meter and per-request audit
> branches (billing is the `usage_events` row `main.py` writes). None was wired; the
> modules, their tests and these rows were deleted together.

> **Removed 2026-09-06.** `G14` `combine_tool_calls` (`G14ToolCombining`) was on the list above,
> and a `G13_batch` row here documented a **Kafka batch backend** (`G13_USE_KAFKA`,
> `KAFKA_BROKERS`, `KAFKA_BATCH_TOPIC`, `KAFKA_CONSUMER_GROUP`). Neither was reachable: the
> classes were never registered in `pipeline.py`, and in Kafka's case `aiokafka` was not even
> a dependency, so the backend could not have started had anyone set the flags. Documenting
> configuration that cannot take effect is worse than documenting none — the modules and these
> rows were deleted together. Batching runs on Redis Streams, which is not "the fallback"; it
> is the implementation.
