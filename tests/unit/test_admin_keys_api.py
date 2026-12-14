"""/admin/keys (ST-9): create, list, revoke and rotate proxy keys over HTTP.

Admin keys only, as the other /admin endpoints. An admin key bound to a team manages only
its own team's keys of its own tenant (owner decision 82's scoping, applied to keys): its
listing is that team's whatever the query says, and a write naming another tenant or team,
or asking for a trust flag, is refused with nothing written. The raw key is in the response
exactly once (create, rotate); the store holds only its hash, and a listing shows neither.
Every change is an audit_events row; with no audit log wired, changes are refused.
"""
import hashlib
import json
from datetime import datetime
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

import main
from auth import api_key_manager as akm

ROOT, SRE, PLAIN, SRE_FREE = "k-root", "k-sre", "k-plain", "k-sre-free"
_SEED = {
    hashlib.sha256(SRE_FREE.encode()).hexdigest(): {"tenant_id": "acme", "tier": "free",
                                                    "admin": True, "team": "search"},
    hashlib.sha256(ROOT.encode()).hexdigest(): {"tenant_id": "ops", "tier": "enterprise",
                                                "admin": True},
    hashlib.sha256(SRE.encode()).hexdigest(): {"tenant_id": "acme", "tier": "enterprise",
                                               "admin": True, "team": "payments"},
    hashlib.sha256(PLAIN.encode()).hexdigest(): {"tenant_id": "acme", "tier": "free"},
}


class _Audit:
    def __init__(self, ok=True):
        self.rows, self.ok = [], ok

    async def log_config_change(self, **row):
        self.rows.append(row)
        return self.ok


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = tmp_path / "local-keys.json"
    store.write_text(json.dumps(_SEED), encoding="utf-8")
    monkeypatch.setenv("STORAGE_BACKEND", "local")
    monkeypatch.setattr(akm, "_LOCAL_PROXY_KEYS_FILE", str(store))
    akm.reset_key_store_backend()
    audit = _Audit()
    monkeypatch.setattr(main, "_audit_logger", audit)
    cfg = {}
    monkeypatch.setattr(main, "get_config", lambda: cfg)
    yield store, audit, cfg
    akm.reset_key_store_backend()


async def _call(method, path, key=ROOT, body=None):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url="http://test") as client:
        return await client.request(method, path, headers=headers,
                                    content=None if body is None else json.dumps(body))


def _stored(store):
    return json.loads(store.read_text(encoding="utf-8"))


async def _create(body, key=ROOT):
    return await _call("POST", "/admin/keys", key, body)


# ── auth ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("method,path", [
    ("POST", "/admin/keys"), ("GET", "/admin/keys"),
    ("DELETE", "/admin/keys/0123456789abcdef"), ("POST", "/admin/keys/0123456789abcdef/rotate"),
    ("POST", "/admin/keys/0123456789abcdef/suspend"),
    ("POST", "/admin/keys/0123456789abcdef/resume"),
])
async def test_only_admin_keys_may_call_it(env, method, path):
    store, audit, _ = env
    assert (await _call(method, path, PLAIN, {"tenant_id": "acme"})).status_code == 403
    assert (await _call(method, path, None, {"tenant_id": "acme"})).status_code == 401
    assert _stored(store) == _SEED and audit.rows == []


# ── create ──────────────────────────────────────────────────────────────────

async def test_create_shows_the_raw_key_once_and_stores_only_its_hash(env):
    store, audit, _ = env
    r = await _create({"tenant_id": "acme", "team": "payments", "user": "alice@acme.test",
                       "tier": "enterprise", "label": "laptop"})
    assert r.status_code == 201, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    raw = body["key"]
    key_hash = hashlib.sha256(raw.encode()).hexdigest()
    assert body["key_id"] == key_hash[:16]
    assert (body["tenant_id"], body["team"], body["user"], body["tier"], body["label"]) == (
        "acme", "payments", "alice@acme.test", "enterprise", "laptop")
    assert raw not in store.read_text(encoding="utf-8")
    assert _stored(store)[key_hash]["user"] == "alice@acme.test"
    ok, tenant, meta = akm.validate_proxy_key(raw)
    assert ok and tenant == "acme"
    assert akm.key_team(meta) == "payments" and akm.key_user(meta) == "alice@acme.test"
    [row] = audit.rows
    assert row["action"] == "proxy_key.created" and row["tenant_id"] == "acme"
    assert row["actor"].startswith("admin-key:ops:key=")
    assert raw not in json.dumps(row) and key_hash not in json.dumps(row)
    assert row["details"]["key_id"] == key_hash[:16]


@pytest.mark.parametrize("body,field", [
    ({}, "tenant_id"),
    ({"tenant_id": "acme", "team": "has space"}, "team"),
    ({"tenant_id": "acme", "team": "default"}, "team"),
    ({"tenant_id": "acme", "user": "a b"}, "user"),
    ({"tenant_id": "acme", "tier": "gold"}, "tier"),
    ({"tenant_id": "acme", "label": "x" * 129}, "label"),
    ({"tenant_id": "acme", "admin": "yes"}, "admin"),
    ({"tenant_id": "acme", "colour": "blue"}, "colour"),
    ({"tenant_id": "bad tenant"}, "tenant_id"),
])
async def test_an_invalid_create_is_refused_naming_the_field(env, body, field):
    store, audit, _ = env
    r = await _create(body)
    assert r.status_code == 422, r.text
    assert field in json.dumps(r.json()["detail"])
    assert _stored(store) == _SEED and audit.rows == []


async def test_a_body_that_is_not_an_object_is_refused(env):
    r = await _call("POST", "/admin/keys", ROOT, ["tenant_id", "acme"])
    assert r.status_code == 422


async def test_a_team_admin_creates_keys_for_its_own_team_only(env):
    store, audit, _ = env
    r = await _create({"user": "bob@acme.test"}, key=SRE)
    assert r.status_code == 201, r.text
    assert (r.json()["tenant_id"], r.json()["team"]) == ("acme", "payments")
    assert audit.rows[0]["actor"].startswith("admin-key:acme:team=payments:key=")
    before = _stored(store)
    for body in ({"tenant_id": "other"}, {"team": "search"}, {"admin": True},
                 {"gateway": True}):
        assert (await _create(body, key=SRE)).status_code == 403, body
    assert _stored(store) == before and len(audit.rows) == 1


# ── list ────────────────────────────────────────────────────────────────────

async def test_list_never_shows_a_raw_key_or_a_hash(env):
    store, _audit, _ = env
    raw = (await _create({"tenant_id": "acme", "team": "payments"})).json()["key"]
    r = await _call("GET", "/admin/keys")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == len(body["keys"]) == 5
    text = r.text
    assert raw not in text
    for key_hash in _stored(store):
        assert key_hash not in text


async def test_list_filters_and_a_team_admin_sees_only_its_team(env):
    await _create({"tenant_id": "acme", "team": "payments", "user": "alice@acme.test"})
    await _create({"tenant_id": "acme", "team": "search"})
    await _create({"tenant_id": "other", "team": "payments"})
    r = await _call("GET", "/admin/keys?tenant_id=acme&team=payments")
    assert {(k["tenant_id"], k["team"]) for k in r.json()["keys"]} == {("acme", "payments")}
    assert len(r.json()["keys"]) == 2                      # SRE's own key + alice's
    r = await _call("GET", "/admin/keys?user=alice@acme.test")
    assert [k["user"] for k in r.json()["keys"]] == ["alice@acme.test"]
    r = await _call("GET", "/admin/keys?tenant_id=other&team=search", key=SRE)
    assert r.status_code == 200
    assert {(k["tenant_id"], k["team"]) for k in r.json()["keys"]} == {("acme", "payments")}


# ── revoke ──────────────────────────────────────────────────────────────────

async def test_revoke_rejects_the_key_at_once_and_is_audited(env):
    _store, audit, _ = env
    created = (await _create({"tenant_id": "acme", "team": "payments"})).json()
    assert akm.validate_proxy_key(created["key"])[0] is True
    r = await _call("DELETE", f"/admin/keys/{created['key_id']}")
    assert r.status_code == 200, r.text
    assert r.json()["revoked"] is True and r.json()["key_id"] == created["key_id"]
    assert akm.validate_proxy_key(created["key"])[0] is False
    assert audit.rows[-1]["action"] == "proxy_key.revoked"
    assert audit.rows[-1]["tenant_id"] == "acme"
    details = audit.rows[-1]["details"]
    assert (details["key_id"], details["tenant_id"], details["team"]) == (
        created["key_id"], "acme", "payments")
    assert created["key"] not in json.dumps(audit.rows[-1])
    assert (await _call("DELETE", f"/admin/keys/{created['key_id']}")).status_code == 404


async def test_a_team_admin_cannot_revoke_another_team_s_key(env):
    _store, audit, _ = env
    other = (await _create({"tenant_id": "acme", "team": "search"})).json()
    rows = len(audit.rows)
    r = await _call("DELETE", f"/admin/keys/{other['key_id']}", key=SRE)
    assert r.status_code == 404
    assert akm.validate_proxy_key(other["key"])[0] is True
    assert len(audit.rows) == rows


@pytest.mark.parametrize("bad", ["0123", "XYZ0123456789abc", "0123456789abcdef" * 5])
async def test_a_malformed_key_id_is_not_found(env, bad):
    assert (await _call("DELETE", f"/admin/keys/{bad}")).status_code == 404


# ── rotate ──────────────────────────────────────────────────────────────────

async def test_rotate_issues_a_new_key_once_with_the_same_binding(env):
    store, audit, _ = env
    old = (await _create({"tenant_id": "acme", "team": "payments", "tier": "enterprise",
                          "user": "alice@acme.test"})).json()   # SRE's own tier (TL-179)
    r = await _call("POST", f"/admin/keys/{old['key_id']}/rotate", key=SRE)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    new = r.json()
    assert new["replaced_key_id"] == old["key_id"] and new["key"] != old["key"]
    assert (new["tenant_id"], new["team"], new["user"]) == ("acme", "payments",
                                                            "alice@acme.test")
    assert akm.validate_proxy_key(old["key"])[0] is False
    assert akm.validate_proxy_key(new["key"])[0] is True
    assert new["key"] not in store.read_text(encoding="utf-8")
    row = audit.rows[-1]
    assert row["action"] == "proxy_key.rotated"
    assert row["details"]["replaced_key_id"] == old["key_id"]
    assert new["key"] not in json.dumps(row)


async def test_a_team_admin_cannot_rotate_another_team_s_key(env):
    other = (await _create({"tenant_id": "acme", "team": "search"})).json()
    r = await _call("POST", f"/admin/keys/{other['key_id']}/rotate", key=SRE)
    assert r.status_code == 404
    assert akm.validate_proxy_key(other["key"])[0] is True


@pytest.mark.parametrize("flag", ["admin", "gateway"])
async def test_a_team_admin_cannot_rotate_a_trusted_key_of_its_team(env, flag):
    """It may not issue one (create), so it may not take one by rotating it (TL-179)."""
    store, _audit, _cfg = env
    target = (await _create({"tenant_id": "acme", "team": "payments", flag: True})).json()
    before = _stored(store)
    r = await _call("POST", f"/admin/keys/{target['key_id']}/rotate", key=SRE)
    assert r.status_code == 403 and "admin or gateway" in r.json()["detail"], r.text
    assert _stored(store) == before


@pytest.mark.parametrize("body", [
    {"tier": "enterprise"},                       # SRE_FREE is a free-tier team admin
    {"user": "vip"},                              # listed in rate_limit.per_user
])
async def test_a_team_admin_cannot_rotate_a_key_it_could_not_create(env, body):
    store, _audit, cfg = env
    cfg["rate_limit"] = {"per_user": {"vip": {"requests_per_minute": 1000}}}
    target = (await _create({"tenant_id": "acme", "team": "search", **body})).json()
    before = _stored(store)
    r = await _call("POST", f"/admin/keys/{target['key_id']}/rotate", key=SRE_FREE)
    assert r.status_code == 403, r.text
    assert _stored(store) == before


async def test_an_unbound_admin_rotation_names_its_caller(env, monkeypatch):
    """So the store write checks the caller's key is still live, not just a cached copy."""
    seen = {}
    real = akm.rotate_key

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(akm, "rotate_key", spy)
    target = (await _create({"tenant_id": "acme"})).json()
    r = await _call("POST", f"/admin/keys/{target['key_id']}/rotate")
    assert r.status_code == 200, r.text
    assert seen["caller"] == akm.RotationCaller(hashlib.sha256(ROOT.encode()).hexdigest())


async def test_a_team_admin_still_rotates_its_own_key(env):
    sre_id = akm.key_id(hashlib.sha256(SRE.encode()).hexdigest())
    r = await _call("POST", f"/admin/keys/{sre_id}/rotate", key=SRE)
    assert r.status_code == 200, r.text
    assert (r.json()["admin"], r.json()["team"]) == (True, "payments")


async def test_an_unbound_admin_still_rotates_a_team_s_trusted_key(env):
    target = (await _create({"tenant_id": "acme", "team": "payments", "gateway": True})).json()
    r = await _call("POST", f"/admin/keys/{target['key_id']}/rotate")
    assert r.status_code == 200 and r.json()["gateway"] is True, r.text


# ── suspend and resume ──────────────────────────────────────────────────────

async def _suspend(kid, key=ROOT):
    return await _call("POST", f"/admin/keys/{kid}/suspend", key)


async def _resume(kid, key=ROOT):
    return await _call("POST", f"/admin/keys/{kid}/resume", key)


async def test_a_suspended_key_is_refused_until_it_is_resumed_and_both_are_audited(env):
    _store, audit, _ = env
    created = (await _create({"tenant_id": "acme", "user": "alice@acme.test"})).json()
    other = (await _create({"tenant_id": "acme"})).json()
    assert (await _call("GET", "/v1/models", created["key"])).status_code == 200

    r = await _suspend(created["key_id"])
    assert r.status_code == 200, r.text
    assert (r.json()["suspended"], r.json()["key_suspended"]) == (True, True)
    assert "key" not in r.json()
    refused = await _call("GET", "/v1/models", created["key"])
    assert refused.status_code == 403 and "suspended" in refused.text
    assert (await _call("GET", "/v1/models", other["key"])).status_code == 200
    row = audit.rows[-1]
    assert (row["action"], row["tenant_id"]) == ("proxy_key.suspended", "acme")
    assert row["details"]["key_id"] == created["key_id"]
    assert created["key"] not in json.dumps(row)

    r = await _resume(created["key_id"])
    assert r.status_code == 200, r.text
    assert (r.json()["suspended"], r.json()["key_suspended"]) == (False, False)
    assert (await _call("GET", "/v1/models", created["key"])).status_code == 200
    assert audit.rows[-1]["action"] == "proxy_key.resumed"


async def test_suspending_or_resuming_twice_is_not_an_error(env):
    created = (await _create({"tenant_id": "acme"})).json()
    for call, state in ((_suspend, True), (_suspend, True), (_resume, False),
                        (_resume, False)):
        r = await call(created["key_id"])
        assert r.status_code == 200 and r.json()["key_suspended"] is state, r.text


async def test_a_team_admin_suspends_only_its_team_s_keys(env):
    mine = (await _create({"tenant_id": "acme", "team": "payments"})).json()
    other = (await _create({"tenant_id": "acme", "team": "search"})).json()
    assert (await _suspend(other["key_id"], SRE)).status_code == 404
    assert (await _resume(other["key_id"], SRE)).status_code == 404
    assert (await _suspend(mine["key_id"], SRE)).status_code == 200
    assert (await _resume(mine["key_id"], SRE)).status_code == 200


async def test_a_team_admin_cannot_lift_an_unbound_admin_s_suspension(env):
    _store, audit, _ = env
    mine = (await _create({"tenant_id": "acme", "team": "payments"})).json()
    assert (await _suspend(mine["key_id"])).status_code == 200
    rows = len(audit.rows)
    r = await _resume(mine["key_id"], SRE)
    assert r.status_code == 403 and "unbound admin" in r.json()["detail"]
    assert akm.is_suspended(akm.validate_proxy_key(mine["key"])[2])
    assert len(audit.rows) == rows


async def test_an_admin_key_cannot_suspend_itself(env):
    own = hashlib.sha256(ROOT.encode()).hexdigest()
    for named in (own[:16], own):
        r = await _suspend(named)
        assert r.status_code == 403, r.text
    assert (await _call("GET", "/admin/keys")).status_code == 200


@pytest.mark.parametrize("verb", ["suspend", "resume"])
async def test_an_unknown_key_cannot_be_suspended_or_resumed(env, verb):
    for bad in ("0123", "0123456789abcdef"):
        assert (await _call("POST", f"/admin/keys/{bad}/{verb}")).status_code == 404


async def test_a_suspension_needs_the_audit_log(env, monkeypatch):
    created = (await _create({"tenant_id": "acme"})).json()
    monkeypatch.setattr(main, "_audit_logger", None)
    assert (await _suspend(created["key_id"])).status_code == 503
    assert not akm.is_suspended(akm.validate_proxy_key(created["key"])[2])


# ── expiry ──────────────────────────────────────────────────────────────────

async def test_an_expiring_key_serves_until_it_expires(env, monkeypatch):
    r = await _create({"tenant_id": "acme", "expires_at": "2099-01-01T00:00:00Z"})
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["expires_at"] == "2099-01-01T00:00:00+00:00"
    assert (await _call("GET", "/v1/models", created["key"])).status_code == 200
    [listed] = [k for k in (await _call("GET", "/admin/keys?tenant_id=acme")).json()["keys"]
                if k["key_id"] == created["key_id"]]
    assert listed["expires_at"] == created["expires_at"]

    class _After(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2099, 1, 1, 0, 0, 1, tzinfo=tz)

    monkeypatch.setattr(akm, "datetime", _After)
    refused = await _call("GET", "/v1/models", created["key"])
    assert refused.status_code == 401 and "expired" in refused.json()["detail"]


async def test_a_team_admin_may_issue_an_expiring_key(env):
    r = await _create({"expires_at": "2099-01-01T00:00:00Z"}, SRE)
    assert r.status_code == 201 and r.json()["team"] == "payments", r.text


async def test_an_expiring_admin_key_cannot_rotate_a_key(env):
    """Rotating returns the new raw key, which can outlive or outrank the caller's."""
    store, _audit, _cfg = env
    r = await _create({"tenant_id": "ops", "admin": True,
                       "expires_at": "2099-01-01T00:00:00Z"})
    short, short_id = r.json()["key"], r.json()["key_id"]
    lasting = (await _create({"tenant_id": "acme", "admin": True})).json()["key_id"]
    before = _stored(store)
    for wanted in (lasting, short_id):
        r = await _call("POST", f"/admin/keys/{wanted}/rotate", key=short)
        assert r.status_code == 403 and "expir" in r.text, r.text
    assert _stored(store) == before


@pytest.mark.parametrize("value", ["2020-01-01T00:00:00Z", "2099-01-01T00:00:00", "soon", 5, None])
async def test_a_bad_expiry_is_a_422_that_names_the_field(env, value):
    r = await _create({"tenant_id": "acme", "expires_at": value})
    if value is None:                                   # null: no expiry, as absent
        assert r.status_code == 201 and r.json()["expires_at"] is None, r.text
    else:
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["errors"][0]["field"] == "expires_at", r.text


# ── audit and store failures ────────────────────────────────────────────────

async def test_with_no_audit_log_changes_are_refused(env, monkeypatch):
    store, _audit, cfg = env
    monkeypatch.setattr(main, "_audit_logger", None)
    r = await _create({"tenant_id": "acme"})
    assert r.status_code == 503 and "audit" in r.json()["detail"].lower()
    assert _stored(store) == _SEED
    assert (await _call("GET", "/admin/keys")).status_code == 200    # reads still work
    cfg["admin_api"] = {"require_audit": False}
    assert (await _create({"tenant_id": "acme"})).status_code == 201


async def test_an_unavailable_store_answers_503(env):
    with patch.object(akm, "_load_full_store", side_effect=RuntimeError("store down")):
        assert (await _create({"tenant_id": "acme"})).status_code == 503
        assert (await _call("GET", "/admin/keys")).status_code == 503


# ── review fixes ────────────────────────────────────────────────────────────

async def test_a_team_admin_cannot_bind_a_user_who_belongs_elsewhere(env):
    store, audit, _ = env
    await _create({"tenant_id": "acme", "team": "search", "user": "carol@acme.test"})
    await _create({"tenant_id": "acme", "user": "dave@acme.test"})          # tenant-level
    rows, before = len(audit.rows), _stored(store)
    for user in ("carol@acme.test", "dave@acme.test"):
        r = await _create({"user": user}, key=SRE)
        assert r.status_code == 403, (user, r.text)
    assert _stored(store) == before and len(audit.rows) == rows
    assert (await _create({"user": "erin@acme.test"}, key=SRE)).status_code == 201
    assert (await _create({"user": "erin@acme.test"}, key=SRE)).status_code == 201
    # The same user in another tenant is another person: not refused.
    await _create({"tenant_id": "other", "team": "x", "user": "frank@acme.test"})
    assert (await _create({"user": "frank@acme.test"}, key=SRE)).status_code == 201


async def test_a_corrupt_store_is_503_not_422(env):
    store, _audit, _ = env
    assert akm.validate_proxy_key(ROOT)[0] is True       # the caller's key is cached
    store.write_text("{not json", encoding="utf-8")
    assert (await _create({"tenant_id": "acme"})).status_code == 503


async def test_an_oversized_or_too_deep_body_is_refused(env):
    big = {"tenant_id": "acme", "label": "x" * (1024 * 1024 + 10)}
    assert (await _create(big)).status_code == 413
    deep = "[" * 100_000 + "]" * 100_000
    async with AsyncClient(transport=ASGITransport(app=main.app),
                           base_url="http://test") as client:
        r = await client.post("/admin/keys", content=deep,
                              headers={"Authorization": f"Bearer {ROOT}"})
    assert r.status_code == 422



# ── independent review fixes ────────────────────────────────────────────────

async def test_a_team_admin_cannot_raise_the_tier(env):
    store, audit, _ = env
    before = _stored(store)
    r = await _create({"tier": "enterprise"}, key=SRE_FREE)
    assert r.status_code == 403 and "tier" in r.text.lower()
    assert _stored(store) == before and audit.rows == []
    r = await _create({}, key=SRE_FREE)
    assert r.status_code == 201 and r.json()["tier"] == "free"
    r = await _create({}, key=SRE)                         # an enterprise team admin
    assert r.status_code == 201 and r.json()["tier"] == "enterprise"
    assert (await _create({"tier": "free"}, key=SRE)).status_code == 403
    assert (await _create({"tier": "enterprise"}, key=SRE)).status_code == 201


async def test_a_team_admin_cannot_bind_a_user_with_a_global_per_user_limit(env):
    store, audit, cfg = env
    cfg["rate_limit"] = {"per_user": {"vip@acme.test": {"requests_per_minute": 1000}}}
    before = _stored(store)
    r = await _create({"user": "vip@acme.test"}, key=SRE)
    assert r.status_code == 403
    assert "vip@acme.test" not in r.text
    assert _stored(store) == before and audit.rows == []
    r = await _create({"tenant_id": "acme", "team": "payments", "user": "vip@acme.test"})
    assert r.status_code == 201                            # an unbound admin may


# ── tenant_bound: a portal sign-in's scope (one tenant, no team filter) ─────────────────

def _tenant_bound(tenant="acme"):
    from admin_api.common import AdminScope
    return AdminScope(caller_tenant=tenant, team=None, actor="portal:owner@acme.test",
                      tenant_bound=True)


async def test_a_tenant_bound_scope_can_still_revoke_and_rotate_in_its_tenant(env):
    """The flag belongs to suspension only: revoke and rotate take the tenant scope as before."""
    from admin_api import keys
    store, audit, cfg = env
    plain = akm.key_id(hashlib.sha256(PLAIN.encode()).hexdigest())
    from fastapi import HTTPException
    # Rotate reaches the engine with the tenant scope: its own rights rule answers (403), not
    # a TypeError turned into "key store unavailable" (503).
    with pytest.raises(HTTPException) as rot:
        await keys.rotate(plain, _tenant_bound(), audit, cfg)
    assert rot.value.status_code == 403
    assert (await keys.revoke(plain, _tenant_bound(), audit, cfg))["revoked"] is True
    other = akm.key_id(hashlib.sha256(ROOT.encode()).hexdigest())  # another tenant's key
    with pytest.raises(HTTPException) as err:
        await keys.revoke(other, _tenant_bound(), audit, cfg)
    assert err.value.status_code == 404 and ROOT_HASH in _stored(store)


ROOT_HASH = hashlib.sha256(ROOT.encode()).hexdigest()


async def test_a_tenant_bound_suspension_is_not_locked_and_cannot_lift_an_unbound_lock(env):
    from admin_api import keys
    from fastapi import HTTPException
    store, audit, cfg = env
    kid = akm.key_id(hashlib.sha256(PLAIN.encode()).hexdigest())
    plain_hash = hashlib.sha256(PLAIN.encode()).hexdigest()
    # Suspended by the tenant-bound caller: no lock, and the same caller may resume it.
    await keys.set_suspension(kid, True, _tenant_bound(), audit, cfg)
    assert "key_suspend_locked" not in _stored(store)[plain_hash]
    await keys.set_suspension(kid, False, _tenant_bound(), audit, cfg)
    assert "key_suspended" not in _stored(store)[plain_hash]
    # Suspended by an unbound admin: locked, and the tenant-bound caller cannot lift it.
    assert (await _call("POST", f"/admin/keys/{kid}/suspend")).status_code == 200
    assert _stored(store)[plain_hash]["key_suspend_locked"] is True
    with pytest.raises(HTTPException) as err:
        await keys.set_suspension(kid, False, _tenant_bound(), audit, cfg)
    assert err.value.status_code == 403 and "unbound admin" in err.value.detail
    assert _stored(store)[plain_hash]["key_suspended"] is True


async def test_a_tenant_bound_scope_stays_inside_its_tenant(env):
    from admin_api import keys
    store, audit, cfg = env
    other = akm.key_id(ROOT_HASH)
    assert await _engine_none(keys, other, audit, cfg)
    assert "key_suspended" not in _stored(store)[ROOT_HASH]


async def _engine_none(keys, kid, audit, cfg):
    from fastapi import HTTPException
    try:
        await keys.set_suspension(kid, True, _tenant_bound(), audit, cfg)
    except HTTPException as exc:
        return exc.status_code == 404
    return False
