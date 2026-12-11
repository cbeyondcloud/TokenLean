"""Key-store engine for the /admin/keys API (ST-9).

A key is named by its ``key_id`` (the first 16 hex characters of its sha256), never by the
raw key, which the store does not hold. A key may be bound to a user as well as a team, at
issuance only. One key can be listed, revoked or rotated within a scope (tenant, team), and
the scope is checked inside the store write, against the current store.
"""
import sys, os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "src", "proxy")))

import hashlib
import json
import time

import pytest
from datetime import datetime, timedelta, timezone

from auth import api_key_manager as akm


@pytest.fixture
def temp_store(tmp_path, monkeypatch):
    store = tmp_path / "local-keys.json"
    store.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("STORAGE_BACKEND", "local")
    monkeypatch.setattr(akm, "_LOCAL_PROXY_KEYS_FILE", str(store))
    monkeypatch.setattr(akm, "_KEY_CACHE", {})
    monkeypatch.setattr(akm, "_CACHE_LOADED_AT", 0.0)
    akm.reset_key_store_backend()
    yield store
    akm.reset_key_store_backend()


def _store(path):
    return json.loads(path.read_text(encoding="utf-8"))


# ── user binding ────────────────────────────────────────────────────────────

def test_a_key_is_issued_bound_to_a_user(temp_store):
    raw, _h, meta = akm.create_key("acme", team="payments", user="alice@acme.test")
    assert meta["user"] == "alice@acme.test"
    ok, tid, m = akm.validate_proxy_key(raw)
    assert ok and tid == "acme"
    assert akm.key_user(m) == "alice@acme.test" and akm.key_team(m) == "payments"


def test_a_key_without_a_user_has_none(temp_store):
    raw, _h, meta = akm.create_key("acme")
    assert "user" not in meta
    assert akm.key_user(akm.validate_proxy_key(raw)[2]) is None
    assert akm.key_user(None) is None


@pytest.mark.parametrize("bad", ["", " ", "has space", "a\tb", "x" * 129, "é@acme.test", 7])
def test_an_invalid_user_is_refused(temp_store, bad):
    with pytest.raises(ValueError):
        akm.create_key("acme", user=bad)
    assert _store(temp_store) == {}


def test_the_user_cannot_be_set_through_extra(temp_store):
    _raw, _h, meta = akm.create_key("acme", extra={"user": "mallory", "label": "ci"})
    assert "user" not in meta and meta["label"] == "ci"


# ── key ids and listing ─────────────────────────────────────────────────────

def test_the_key_id_is_the_hash_prefix(temp_store):
    raw, key_hash, _m = akm.create_key("acme")
    assert akm.key_id(key_hash) == hashlib.sha256(raw.encode()).hexdigest()[:16]


def test_list_never_returns_a_raw_key_or_a_hash(temp_store):
    raw, key_hash, _m = akm.create_key("acme", team="payments", user="alice@acme.test",
                                       extra={"label": "laptop"})
    [view] = akm.list_keys()
    assert view == {
        "key_id": key_hash[:16], "tenant_id": "acme", "team": "payments",
        "user": "alice@acme.test", "tier": "free", "admin": False, "gateway": False,
        "suspended": False, "key_suspended": False, "label": "laptop",
        "created_at": view["created_at"], "expires_at": None,
    }
    text = json.dumps(view)
    assert raw not in text and key_hash not in text


def test_list_filters_by_tenant_team_and_user(temp_store):
    akm.create_key("acme", team="payments", user="alice@acme.test")
    akm.create_key("acme", team="payments", user="bob@acme.test")
    akm.create_key("acme", team="search")
    akm.create_key("acme")
    akm.create_key("other", team="payments")
    assert len(akm.list_keys()) == 5
    assert len(akm.list_keys(tenant_id="acme")) == 4
    assert {v["user"] for v in akm.list_keys(tenant_id="acme", team="payments")} == {
        "alice@acme.test", "bob@acme.test"}
    assert [v["user"] for v in akm.list_keys(tenant_id="acme", user="bob@acme.test")] == [
        "bob@acme.test"]


def test_a_legacy_string_entry_lists_under_its_user_id(temp_store):
    temp_store.write_text(json.dumps({"ab" * 32: "old-user"}), encoding="utf-8")
    [view] = akm.list_keys()
    assert view["tenant_id"] == "old-user" and view["tier"] == "legacy"
    assert view["key_id"] == ("ab" * 32)[:16]


# ── revoke one key ──────────────────────────────────────────────────────────

def test_revoke_removes_only_that_key(temp_store):
    raw1, h1, _ = akm.create_key("acme", team="payments")
    raw2, _h2, _ = akm.create_key("acme", team="payments")
    view = akm.revoke_key(h1[:16])
    assert view["key_id"] == h1[:16] and view["team"] == "payments"
    assert akm.validate_proxy_key(raw1)[0] is False
    assert akm.validate_proxy_key(raw2)[0] is True
    assert len(_store(temp_store)) == 1


def test_revoke_outside_the_scope_finds_nothing_and_writes_nothing(temp_store):
    _raw, h, _ = akm.create_key("acme", team="payments")
    before = temp_store.read_text(encoding="utf-8")
    assert akm.revoke_key(h[:16], tenant_id="other") is None
    assert akm.revoke_key(h[:16], tenant_id="acme", team="search") is None
    assert akm.revoke_key("0" * 16) is None
    assert temp_store.read_text(encoding="utf-8") == before


def test_a_team_scope_never_reaches_an_unbound_key(temp_store):
    _raw, h, _ = akm.create_key("acme")
    assert akm.revoke_key(h[:16], tenant_id="acme", team="payments") is None


def test_an_ambiguous_key_id_is_refused(temp_store):
    a, b = "abcd" * 4 + "0" * 48, "abcd" * 4 + "1" * 48
    temp_store.write_text(json.dumps({a: {"tenant_id": "acme"}, b: {"tenant_id": "acme"}}),
                          encoding="utf-8")
    with pytest.raises(akm.AmbiguousKeyId):
        akm.revoke_key("abcd" * 4)
    assert len(_store(temp_store)) == 2
    assert akm.revoke_key(a)["tenant_id"] == "acme"        # the full hash is unambiguous


# ── rotate one key ──────────────────────────────────────────────────────────

def test_rotate_replaces_one_key_keeping_its_binding(temp_store):
    raw, h, _ = akm.create_key("acme", "enterprise", team="payments", user="alice@acme.test",
                               extra={"label": "laptop", "owner_domain": "acme.test"})
    other_raw, _oh, _ = akm.create_key("acme", team="payments", user="bob@acme.test")
    new_raw, new_hash, meta, old = akm.rotate_key(h[:16])
    assert new_raw != raw and old["key_id"] == h[:16]
    assert (meta["tenant_id"], meta["tier"], meta["team"], meta["user"]) == (
        "acme", "enterprise", "payments", "alice@acme.test")
    assert meta["label"] == "laptop" and meta["owner_domain"] == "acme.test"
    assert akm.validate_proxy_key(raw)[0] is False
    assert akm.validate_proxy_key(new_raw)[0] is True
    assert akm.validate_proxy_key(other_raw)[0] is True       # bob's key is untouched
    assert set(_store(temp_store)) == {new_hash, _oh}


def test_rotate_keeps_trust_flags_allowlist_and_suspension(temp_store):
    _raw, h, _ = akm.create_key("acme", admin=True, gateway=True)
    akm.set_ip_allowlist("acme", ["10.0.0.0/8"])
    akm.set_suspended("acme", True)
    _new, _nh, meta, _old = akm.rotate_key(h[:16])
    assert meta["admin"] is True and meta["gateway"] is True
    assert meta["ip_allowlist"] == ["10.0.0.0/8"] and meta["suspended"] is True


def test_rotate_outside_the_scope_finds_nothing(temp_store):
    _raw, h, _ = akm.create_key("acme", team="payments")
    before = temp_store.read_text(encoding="utf-8")
    assert akm.rotate_key(h[:16], tenant_id="acme", team="search") is None
    assert akm.rotate_key("f" * 16) is None
    assert temp_store.read_text(encoding="utf-8") == before


# ── a bounded staleness for an installed backend ────────────────────────────

def test_an_installed_backend_past_its_max_staleness_validates_nothing(temp_store):
    store = {hashlib.sha256(b"k-live").hexdigest(): {"tenant_id": "acme"}}
    akm.install_key_store_backend(lambda: None, lambda s: None, name="test",
                                  max_stale_seconds=60)
    akm.replace_cache(dict(store))
    assert akm.key_store_stale() is False
    assert akm.validate_proxy_key("k-live")[0] is True
    akm._CACHE_LOADED_AT = time.monotonic() - 61       # no refresh for over a minute
    assert akm.key_store_stale() is True
    assert akm.validate_proxy_key("k-live")[0] is False


def test_without_a_bound_or_a_backend_nothing_is_stale(temp_store):
    akm.create_key("acme")
    akm._CACHE_LOADED_AT = time.monotonic() - 10_000
    assert akm.key_store_stale() is False                 # blob backends: unchanged
    akm.install_key_store_backend(lambda: None, lambda s: None, name="test")
    assert akm.key_store_stale() is False                 # no bound set: unchanged


def test_a_one_key_change_is_announced_for_the_key_s_tenant(temp_store):
    backing, heard = {}, []

    def persist(store):
        backing.clear()
        backing.update(store)

    akm.install_key_store_backend(lambda: dict(backing), persist, name="test",
                                  on_change=heard.append)
    _raw, h1, _ = akm.create_key("acme", team="payments")
    _raw, h2, _ = akm.create_key("acme")
    heard.clear()
    akm.revoke_key(h1[:16])                         # no scope given: the key's own tenant
    akm.rotate_key(h2[:16], tenant_id="acme")
    akm.revoke_key("0" * 16)                         # nothing found: nothing announced
    assert heard == ["acme", "acme"]


# ── a user is part of a key's binding for tenant-wide rotation ──────────────

def test_rotation_per_binding_keeps_each_user_s_key(temp_store):
    akm.create_key("acme", team="payments", user="alice@acme.test")
    akm.create_key("acme", team="payments", user="bob@acme.test")
    akm.create_key("acme", team="payments")
    akm.create_key("acme")
    issued, revoked = akm.rotate_tenant_keys_per_binding("acme")
    assert revoked == 4
    assert [(m.get("team"), m.get("user")) for _r, _h, m in issued] == [
        (None, None), ("payments", None), ("payments", "alice@acme.test"),
        ("payments", "bob@acme.test")]


def test_single_rotation_refuses_a_tenant_with_two_users(temp_store):
    akm.create_key("acme", user="alice@acme.test")
    akm.create_key("acme", user="bob@acme.test")
    before = temp_store.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        akm.rotate_tenant_keys("acme")
    assert temp_store.read_text(encoding="utf-8") == before


# ── suspending one key ──────────────────────────────────────────────────────

def _suspended(raw):
    ok, _tenant, meta = akm.validate_proxy_key(raw)
    assert ok
    return akm.is_suspended(meta)


def test_one_key_is_suspended_and_resumed_the_tenant_s_others_are_not(temp_store):
    raw, key_hash, _m = akm.create_key("acme")
    other, _h, _m = akm.create_key("acme")
    view = akm.set_key_suspended(akm.key_id(key_hash), True)
    assert (view["suspended"], view["key_suspended"]) == (True, True)
    assert _suspended(raw) and not _suspended(other)
    [tenant] = akm.list_tenants()
    assert tenant["suspended"] is False
    view = akm.set_key_suspended(akm.key_id(key_hash), False)
    assert (view["suspended"], view["key_suspended"]) == (False, False)
    assert not _suspended(raw)
    assert "key_suspended" not in _store(temp_store)[key_hash]


def test_a_key_suspension_and_a_tenant_suspension_do_not_lift_each_other(temp_store):
    raw, key_hash, _m = akm.create_key("acme")
    akm.set_suspended("acme", True)
    akm.set_key_suspended(akm.key_id(key_hash), True)
    view = akm.set_key_suspended(akm.key_id(key_hash), False)
    assert (view["suspended"], view["key_suspended"]) == (True, False)
    assert _suspended(raw)
    akm.set_key_suspended(akm.key_id(key_hash), True)
    akm.set_suspended("acme", False)
    assert _suspended(raw)


def test_an_unknown_or_out_of_scope_key_is_not_suspended(temp_store):
    raw, key_hash, _m = akm.create_key("acme", team="search")
    before = _store(temp_store)
    assert akm.set_key_suspended("0" * 16, True) is None
    assert akm.set_key_suspended("not-an-id", True) is None
    assert akm.set_key_suspended(akm.key_id(key_hash), True, tenant_id="other") is None
    assert akm.set_key_suspended(akm.key_id(key_hash), True, tenant_id="acme",
                                 team="payments") is None
    assert _store(temp_store) == before and not _suspended(raw)


def test_a_team_scope_cannot_lift_a_suspension_set_without_one(temp_store):
    raw, key_hash, _m = akm.create_key("acme", team="payments")
    kid = akm.key_id(key_hash)
    scope = {"tenant_id": "acme", "team": "payments"}
    akm.set_key_suspended(kid, True)
    akm.set_key_suspended(kid, True, **scope)          # suspending again does not unlock it
    with pytest.raises(akm.KeySuspensionLocked):
        akm.set_key_suspended(kid, False, **scope)
    assert _suspended(raw)
    akm.set_key_suspended(kid, False)
    akm.set_key_suspended(kid, True, **scope)
    assert akm.set_key_suspended(kid, False, **scope)["suspended"] is False


def test_rotating_a_suspended_key_keeps_it_suspended_and_locked(temp_store):
    _raw, key_hash, _m = akm.create_key("acme", team="payments")
    akm.set_key_suspended(akm.key_id(key_hash), True)
    raw, new_hash, _meta, _old = akm.rotate_key(akm.key_id(key_hash))
    assert _suspended(raw)
    with pytest.raises(akm.KeySuspensionLocked):
        akm.set_key_suspended(akm.key_id(new_hash), False, tenant_id="acme", team="payments")


def test_the_suspension_cannot_be_set_through_extra(temp_store):
    _raw, _h, meta = akm.create_key("acme", extra={"key_suspended": True,
                                                   "key_suspend_locked": True})
    assert "key_suspended" not in meta and "key_suspend_locked" not in meta


def test_a_key_suspension_round_trips_through_the_postgres_row(temp_store):
    """It lives in `extra`, so the table needs no new column and the tenant-wide
    `suspended` column is left alone."""
    from auth import pg_key_store
    entry = {"tenant_id": "acme", "tier": "free", "created_at": "t",
             "key_suspended": True, "key_suspend_locked": True}
    key_hash, tenant, tier, admin, suspended, created, extra = pg_key_store._row_args("h", entry)
    assert suspended is False
    meta = pg_key_store._row_to_meta({"tenant_id": tenant, "tier": tier, "admin": admin,
                                      "suspended": suspended, "created_at": created,
                                      "extra": extra})
    assert meta == entry and akm.is_suspended(meta)


# ── expiry ──────────────────────────────────────────────────────────────────

_PAST = "2020-01-01T00:00:00+00:00"


def _later(**delta):
    return (datetime.now(timezone.utc) + timedelta(**(delta or {"hours": 1}))).isoformat()


def test_an_expiry_is_stored_in_utc_and_shown(temp_store):
    _raw, key_hash, meta = akm.create_key("acme", expires_at="2099-01-01T12:00:00+02:00")
    assert meta["expires_at"] == "2099-01-01T10:00:00+00:00"
    assert akm.key_view(key_hash, meta)["expires_at"] == meta["expires_at"]
    _raw, _h, zulu = akm.create_key("acme", expires_at="2099-01-01T10:00:00Z")
    assert zulu["expires_at"] == meta["expires_at"]
    _raw, _h, plain = akm.create_key("acme")
    assert "expires_at" not in plain


@pytest.mark.parametrize("value", [_PAST, "2099-01-01T10:00:00", "tomorrow", "", 4102444800,
                                   "9999-12-31T23:59:59-14:00"])
def test_an_expiry_must_be_a_future_time_with_an_offset(temp_store, value):
    before = _store(temp_store)
    with pytest.raises(ValueError, match="expires_at"):
        akm.create_key("acme", expires_at=value)
    assert _store(temp_store) == before


def test_the_expiry_cannot_be_set_through_extra(temp_store):
    _raw, _h, meta = akm.create_key("acme", extra={"expires_at": _PAST})
    assert "expires_at" not in meta


def test_a_key_is_expired_from_its_expiry_on():
    when = datetime(2030, 1, 1, tzinfo=timezone.utc)
    meta = {"expires_at": when.isoformat()}
    assert not akm.is_expired(meta, now=when - timedelta(seconds=1))
    assert akm.is_expired(meta, now=when)
    assert not akm.is_expired({}) and not akm.is_expired(None)
    # set by hand and unreadable: not "never expires"
    assert akm.is_expired({"expires_at": "soon"}) and akm.is_expired({"expires_at": 1})


def test_rotating_one_key_never_extends_it(temp_store):
    expiry = _later()
    _raw, key_hash, meta = akm.create_key("acme", expires_at=expiry)
    _raw, _h, new, _old = akm.rotate_key(akm.key_id(key_hash))
    assert new["expires_at"] == meta["expires_at"]


def test_an_expired_key_cannot_be_rotated(temp_store):
    _raw, key_hash, _m = akm.create_key("acme", expires_at=_later())
    _expire(temp_store, key_hash)     # not a 1 µs expiry: Windows' clock ticks every 15.6 ms
    before = _store(temp_store)
    with pytest.raises(ValueError, match="expired"):
        akm.rotate_key(akm.key_id(key_hash))
    assert _store(temp_store) == before


def test_a_tenant_rotation_does_not_inherit_a_short_lived_key_s_expiry(temp_store):
    akm.create_key("acme", "enterprise")
    akm.create_key("acme", expires_at=_later())                 # newer, short-lived
    _raw, _h, meta, revoked = akm.rotate_tenant_keys("acme")
    assert revoked == 2 and "expires_at" not in meta and meta["tier"] == "enterprise"


def test_a_tenant_rotation_of_only_expiring_keys_keeps_the_latest_expiry(temp_store):
    latest = akm.create_key("acme", expires_at=_later(days=2))[2]["expires_at"]
    akm.create_key("acme", expires_at=_later())
    _raw, _h, meta, _n = akm.rotate_tenant_keys("acme")
    assert meta["expires_at"] == latest


def test_an_expiry_round_trips_through_the_postgres_row(temp_store):
    from auth import pg_key_store
    entry = {"tenant_id": "acme", "tier": "free", "created_at": "t",
             "expires_at": "2099-01-01T00:00:00+00:00"}
    _h, tenant, tier, admin, suspended, created, extra = pg_key_store._row_args("h", entry)
    assert pg_key_store._row_to_meta({"tenant_id": tenant, "tier": tier, "admin": admin,
                                      "suspended": suspended, "created_at": created,
                                      "extra": extra}) == entry


def test_a_team_s_suspension_carries_only_if_every_key_replaced_had_one(temp_store):
    scope = {"tenant_id": "acme", "team": "payments"}     # a team admin: not locked
    akm.create_key("acme", team="payments")
    _raw, newer, _m = akm.create_key("acme", team="payments")
    akm.set_key_suspended(akm.key_id(newer), True, **scope)   # the newest one is switched off
    raw, key_hash, _m, _n = akm.rotate_tenant_keys("acme")
    assert not _suspended(raw)
    akm.set_key_suspended(akm.key_id(key_hash), True, **scope)
    raw, _h, _m, _n = akm.rotate_tenant_keys("acme")
    assert _suspended(raw)


# ── tenant-wide rotation: expired keys and per-key suspensions ───────────────

def _expire(path, key_hash):
    """Move a stored key's expiry into the past."""
    data = _store(path)
    data[key_hash]["expires_at"] = _PAST
    path.write_text(json.dumps(data), encoding="utf-8")
    akm.clear_cache()


def test_an_expired_key_is_revoked_by_a_tenant_rotation_but_gets_no_successor(temp_store):
    akm.create_key("acme")
    _raw, gone, _m = akm.create_key("acme", user="job-1", expires_at=_later())
    _expire(temp_store, gone)
    _raw, new_hash, meta, revoked = akm.rotate_tenant_keys("acme")   # one live binding
    assert revoked == 2 and list(_store(temp_store)) == [new_hash]
    assert "user" not in meta and "expires_at" not in meta


def test_an_expired_key_is_no_template_for_its_binding(temp_store):
    _raw, lasting, _m = akm.create_key("acme", extra={"label": "lasting"})
    _raw, gone, _m = akm.create_key("acme", extra={"label": "gone"}, expires_at=_later())
    _expire(temp_store, gone)
    akm.set_key_suspended(akm.key_id(lasting), True)
    _raw, _h, meta, _n = akm.rotate_tenant_keys("acme")
    assert meta["label"] == "lasting" and meta["key_suspended"] is True
    assert "expires_at" not in meta


def test_a_tenant_whose_keys_have_all_expired_is_not_rotated(temp_store):
    _raw, key_hash, _m = akm.create_key("acme", expires_at=_later())
    _expire(temp_store, key_hash)
    before = _store(temp_store)
    for rotate in (akm.rotate_tenant_keys, akm.rotate_tenant_keys_per_binding):
        with pytest.raises(ValueError, match="no unexpired key"):
            rotate("acme")
    assert _store(temp_store) == before


def test_a_binding_with_a_usable_key_gets_a_usable_one(temp_store):
    leaked_raw, leaked, _m = akm.create_key("acme")
    good_raw, _h, _m = akm.create_key("acme")
    akm.set_key_suspended(akm.key_id(leaked), True)    # no team scope: locked
    raw, _h, meta, revoked = akm.rotate_tenant_keys("acme")
    assert revoked == 2 and not _suspended(raw)
    assert "key_suspended" not in meta and "key_suspend_locked" not in meta
    for dead in (leaked_raw, good_raw):                # the suspended secret is gone for good
        assert not akm.validate_proxy_key(dead)[0]


def test_a_locked_suspension_carries_when_no_key_of_the_binding_is_usable(temp_store):
    _raw, locked, _m = akm.create_key("acme", team="payments")
    time.sleep(0.05)                                   # the unlocked one is the newer
    _raw, unlocked, _m = akm.create_key("acme", team="payments")
    akm.create_key("acme", user="alice")               # another binding
    akm.set_key_suspended(akm.key_id(locked), True)
    akm.set_key_suspended(akm.key_id(unlocked), True, tenant_id="acme", team="payments")
    issued, _n = akm.rotate_tenant_keys_per_binding("acme")
    by_user = {meta.get("user"): meta for _r, _h, meta in issued}
    by_team = {meta.get("team"): meta for _r, _h, meta in issued}
    assert by_team["payments"]["key_suspended"] is True
    assert by_team["payments"]["key_suspend_locked"] is True
    assert "key_suspended" not in by_user["alice"]


def test_an_expired_key_does_not_make_a_binding_usable(temp_store):
    _raw, held, _m = akm.create_key("acme")
    _raw, gone, _m = akm.create_key("acme", expires_at=_later())
    _expire(temp_store, gone)
    akm.set_key_suspended(akm.key_id(held), True)
    _raw, _h, meta, _n = akm.rotate_tenant_keys("acme")
    assert meta["key_suspended"] is True and meta["key_suspend_locked"] is True


# ── a rotation asked for by a key or a portal session: never more than its own (TL-179) ──
# The operator (no caller) rotates as before. A caller that is not an unbound admin gets a copy
# of its OWN key and may neither receive nor revoke an unexpired admin or gateway key that is
# not its own; the refusal writes nothing.

@pytest.mark.parametrize("trusted", [{"admin": True}, {"gateway": True}])
@pytest.mark.parametrize("trusted_is_newer", [True, False])
def test_a_plain_caller_never_rotates_into_or_over_a_trusted_key(temp_store, trusted,
                                                                 trusted_is_newer):
    if not trusted_is_newer:
        akm.create_key("acme", "enterprise", **trusted)
        time.sleep(0.05)
    _raw, mine, _m = akm.create_key("acme")
    if trusted_is_newer:
        time.sleep(0.05)
        akm.create_key("acme", "enterprise", **trusted)
    before = _store(temp_store)
    with pytest.raises(akm.KeyRightsRefused, match="admin or gateway"):
        akm.rotate_tenant_keys("acme", caller=akm.RotationCaller(mine))
    assert _store(temp_store) == before


def test_a_portal_session_never_rotates_over_a_trusted_key(temp_store):
    akm.create_key("acme")
    akm.create_key("acme", admin=True)
    before = _store(temp_store)
    with pytest.raises(akm.KeyRightsRefused):
        akm.rotate_tenant_keys("acme", caller=akm.RotationCaller(None))
    assert _store(temp_store) == before


def test_a_caller_s_rotation_copies_its_own_key_not_the_newest(temp_store):
    _raw, mine, _m = akm.create_key("acme", "free", user="alice", extra={"label": "laptop"})
    time.sleep(0.05)
    newer_raw, _h, _m = akm.create_key("acme", "enterprise", user="alice",
                                       extra={"label": "ci"})
    other_raw, _o, _m = akm.create_key("globex", admin=True)
    raw, _h, meta, revoked = akm.rotate_tenant_keys("acme", caller=akm.RotationCaller(mine))
    assert (meta["tier"], meta["user"], meta["label"]) == ("free", "alice", "laptop")
    assert "admin" not in meta and "gateway" not in meta
    assert revoked == 2 and not akm.validate_proxy_key(newer_raw)[0]
    assert akm.validate_proxy_key(raw)[0]
    assert akm.validate_proxy_key(other_raw)[0]               # another tenant: untouched


def test_a_caller_s_expired_trusted_key_neighbour_is_no_bar(temp_store):
    _raw, mine, _m = akm.create_key("acme")
    _raw, dead, _m = akm.create_key("acme", admin=True, expires_at=_later())
    _expire(temp_store, dead)
    _raw, _h, meta, revoked = akm.rotate_tenant_keys("acme", caller=akm.RotationCaller(mine))
    assert revoked == 2 and "admin" not in meta


def test_a_suspended_trusted_key_is_still_not_the_caller_s_to_revoke(temp_store):
    _raw, mine, _m = akm.create_key("acme")
    _raw, held, _m = akm.create_key("acme", admin=True)
    akm.set_key_suspended(akm.key_id(held), True)
    before = _store(temp_store)
    with pytest.raises(akm.KeyRightsRefused):
        akm.rotate_tenant_keys("acme", caller=akm.RotationCaller(mine))
    assert _store(temp_store) == before


def test_a_gateway_caller_rotates_its_own_gateway_key(temp_store):
    _raw, mine, _m = akm.create_key("acme", gateway=True)
    _raw, _h, meta, _n = akm.rotate_tenant_keys("acme", caller=akm.RotationCaller(mine))
    assert meta["gateway"] is True and "admin" not in meta


def test_an_unbound_admin_caller_keeps_its_own_rights_and_reaches_other_tenants(temp_store):
    _raw, admin, _m = akm.create_key("ops", "enterprise", admin=True)
    time.sleep(0.05)
    akm.create_key("ops")                                     # a newer plain key
    _raw, _h, meta, _n = akm.rotate_tenant_keys("ops", caller=akm.RotationCaller(admin))
    assert meta["admin"] is True                              # its own, not the newest
    _raw, admin, _m = akm.create_key("ops", "enterprise", admin=True)
    akm.create_key("victim", "enterprise", gateway=True)
    _raw, _h, meta, _n = akm.rotate_tenant_keys("victim", caller=akm.RotationCaller(admin))
    assert meta["gateway"] is True and meta["tenant_id"] == "victim"


@pytest.mark.parametrize("state", ["gone", "expired", "suspended", "other tenant"])
def test_a_caller_whose_key_is_not_a_usable_key_of_the_tenant_is_refused(temp_store, state):
    _raw, mine, _m = akm.create_key("globex" if state == "other tenant" else "acme",
                                    expires_at=_later() if state == "expired" else None)
    akm.create_key("acme")
    if state == "gone":
        akm.revoke_key(mine)
    elif state == "expired":
        _expire(temp_store, mine)
    elif state == "suspended":
        akm.set_key_suspended(akm.key_id(mine), True)
    before = _store(temp_store)
    with pytest.raises(akm.KeyRightsRefused):
        akm.rotate_tenant_keys("acme", caller=akm.RotationCaller(mine))
    assert _store(temp_store) == before


def test_the_operator_still_rotates_as_before(temp_store):
    akm.create_key("acme")
    time.sleep(0.05)
    akm.create_key("acme", admin=True)
    _raw, _h, meta, _n = akm.rotate_tenant_keys("acme")
    assert meta["admin"] is True


@pytest.mark.parametrize("trusted", [{"admin": True}, {"gateway": True}])
def test_a_team_admin_cannot_rotate_another_trusted_key_of_its_team(temp_store, trusted):
    _raw, team_admin, _m = akm.create_key("acme", admin=True, team="payments")
    _raw, target, _m = akm.create_key("acme", team="payments", **trusted)
    before = _store(temp_store)
    with pytest.raises(akm.KeyRightsRefused):
        akm.rotate_key(akm.key_id(target), tenant_id="acme", team="payments",
                       caller=akm.RotationCaller(team_admin))
    assert _store(temp_store) == before


def test_a_team_admin_rotates_its_own_key_and_its_team_s_plain_keys(temp_store):
    _raw, team_admin, _m = akm.create_key("acme", admin=True, team="payments")
    _raw, plain, _m = akm.create_key("acme", team="payments")
    caller = akm.RotationCaller(team_admin)
    _r, _h, meta, _old = akm.rotate_key(akm.key_id(plain), tenant_id="acme", team="payments",
                                        caller=caller)
    assert "admin" not in meta
    _r, _h, meta, _old = akm.rotate_key(akm.key_id(team_admin), tenant_id="acme",
                                        team="payments", caller=caller)
    assert meta["admin"] is True and meta["team"] == "payments"


def test_an_unbound_admin_rotates_any_one_key(temp_store):
    _raw, root, _m = akm.create_key("ops", admin=True)
    _raw, target, _m = akm.create_key("acme", team="payments", gateway=True)
    _r, _h, meta, _old = akm.rotate_key(akm.key_id(target), caller=akm.RotationCaller(root))
    assert meta["gateway"] is True


# ── a team admin's rotation takes no more than it could create (TL-179 review) ──

def _team_admin(tier="free"):
    _raw, h, _m = akm.create_key("acme", tier, admin=True, team="payments")
    return akm.RotationCaller(h)


@pytest.mark.parametrize("target", [
    {"tier": "enterprise"},                                  # another tier
    {"user": "vip"},                                         # a user listed in per_user
    {"extra": {"owner_domain": "acme.test"}},                # a field it cannot set
])
def test_a_team_admin_cannot_rotate_a_key_it_could_not_create(temp_store, target):
    caller = akm.RotationCaller(_team_admin().key_hash, reserved_users=frozenset({"vip"}))
    tier = target.pop("tier", "free")
    _raw, h, _m = akm.create_key("acme", tier, team="payments", **target)
    before = _store(temp_store)
    with pytest.raises(akm.KeyRightsRefused):
        akm.rotate_key(akm.key_id(h), tenant_id="acme", team="payments", caller=caller)
    assert _store(temp_store) == before


def test_a_team_admin_cannot_rotate_a_key_of_a_user_who_holds_one_outside_its_team(temp_store):
    caller = _team_admin()
    akm.create_key("acme", user="alice")                     # alice outside the team
    _raw, h, _m = akm.create_key("acme", team="payments", user="alice")
    before = _store(temp_store)
    with pytest.raises(akm.KeyRightsRefused):
        akm.rotate_key(akm.key_id(h), tenant_id="acme", team="payments", caller=caller)
    assert _store(temp_store) == before


def test_a_team_admin_rotates_a_labelled_expiring_key_of_its_own_tier(temp_store):
    caller = _team_admin()
    _raw, h, _m = akm.create_key("acme", team="payments", user="bob",
                                 extra={"label": "ci"}, expires_at=_later())
    _r, _h, meta, _old = akm.rotate_key(akm.key_id(h), tenant_id="acme", team="payments",
                                        caller=caller)
    assert (meta["user"], meta["label"]) == ("bob", "ci")


def test_a_revoked_unbound_admin_key_cannot_rotate(temp_store):
    _raw, root, _m = akm.create_key("ops", admin=True)
    _raw, target, _m = akm.create_key("acme")
    akm.revoke_key(root)
    before = _store(temp_store)
    with pytest.raises(akm.KeyRightsRefused, match="no longer"):
        akm.rotate_key(akm.key_id(target), caller=akm.RotationCaller(root))
    assert _store(temp_store) == before


def test_a_restricted_caller_never_gets_another_binding_s_key(temp_store):
    _raw, mine, _m = akm.create_key("acme", user="alice")
    akm.create_key("acme", user="bob")
    before = _store(temp_store)
    for caller in (akm.RotationCaller(mine), akm.RotationCaller(None)):
        with pytest.raises(akm.KeyRightsRefused, match="binding"):
            akm.rotate_tenant_keys_per_binding("acme", caller=caller)
    assert _store(temp_store) == before


def test_a_restricted_caller_rotates_its_only_binding_per_binding(temp_store):
    _raw, mine, _m = akm.create_key("acme", user="alice")
    akm.create_key("acme", user="alice")
    issued, revoked = akm.rotate_tenant_keys_per_binding("acme",
                                                         caller=akm.RotationCaller(mine))
    assert len(issued) == 1 and revoked == 2


def test_a_legacy_key_caller_is_told_its_key_format_is_the_reason(temp_store):
    akm.create_key("acme")
    legacy = hashlib.sha256(b"legacy").hexdigest()
    data = _store(temp_store)
    data[legacy] = "acme"
    temp_store.write_text(json.dumps(data), encoding="utf-8")
    akm.clear_cache()
    with pytest.raises(akm.KeyRightsRefused, match="legacy"):
        akm.rotate_tenant_keys("acme", caller=akm.RotationCaller(legacy))
