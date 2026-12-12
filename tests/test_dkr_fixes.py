"""Jellyfin 1.2.1: the follow-up fixes to the per-house Docker names.

* A claim in Docker for an adopted (bare-named) set: the plugin's row and the
  core's adoption decision are carried by every house restored from one
  backup, so a labelled ``<name>-claim`` volume says which house owns the
  set, and every action that stops, removes or replaces it checks it.
* An older core never touches an object carrying a house label.
* Docker not answering is never "no container", "no labels" or "no".
* A Container name whose derived names would be too long is refused.
* Uninstall reads labels as JSON.

Docker is faked throughout (the Docker double from test_docker_names).
"""

from __future__ import annotations

import json

import pytest

from domovoi_plugin_jellyfin import core as core_mod
from domovoi_plugin_jellyfin import disclosure, names, provision, server, uninstall
from tests.conftest import requires_db
from tests.test_docker_names import (
    BARE, HOME, OTHER, PLUGIN_LABEL, SFX, Docker, FakeCtx, OldCoreCtx, _container,
    _ls, _row, _Sdk, docker_names,
)

CLAIM = f"{BARE}-claim"
MINE = {docker_names.HOUSE_LABEL: SFX}
THEIRS = {docker_names.HOUSE_LABEL: OTHER}


@pytest.fixture(autouse=True)
def _unbound():
    names.bind(None)
    yield
    names.bind(None)
    server.end_uninstall()


def _adopted_ctx() -> FakeCtx:
    ctx = FakeCtx()
    ctx.decisions["jellyfin"] = (True, tuple(names.bases(BARE)))
    return ctx


# ─── 1. the claim ──────────────────────────────────────────────────────────

async def test_adoption_makes_the_claim_with_both_labels(monkeypatch):
    ctx = FakeCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container()})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await names.ensure(_Sdk(), _row()) == BARE
    assert docker.vols[CLAIM] == {provision.OWNER_LABEL: provision.OWNER_VALUE, **MINE}
    assert ctx.legacy_decision("jellyfin") is True


async def test_another_houses_claim_makes_it_not_ours(monkeypatch):
    """Both houses' records match; the one whose claim exists in Docker wins,
    the other is recorded as "not ours" and gets its own suffixed names."""
    ctx = FakeCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container()}, claims={CLAIM: dict(THEIRS)})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await names.ensure(_Sdk(), _row()) == f"{BARE}-{SFX}"
    assert ctx.legacy_decision("jellyfin") is False
    assert docker.vols[CLAIM] == THEIRS                       # left as it was
    assert docker.acting() == []


async def test_a_lost_race_for_the_claim_is_not_a_win(monkeypatch):
    """`docker volume create` on a name another house just made succeeds and
    keeps ITS labels: the second look decides."""
    ctx = FakeCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container()})
    real = docker.__call__

    async def racing(*args, timeout=60.0):
        if args[:2] == ("volume", "create"):
            docker.vols[args[-1]] = dict(THEIRS)              # the other house got there first
        return await real(*args, timeout=timeout)

    monkeypatch.setattr(provision, "_run_docker", racing)
    assert await names.claim(BARE) is False
    assert docker.vols[CLAIM] == THEIRS


async def test_docker_not_answering_leaves_the_claim_unsettled(monkeypatch):
    names.bind(FakeCtx())
    monkeypatch.setattr(provision, "_run_docker", Docker(down=True))
    with pytest.raises(names.NotSettled):
        await names.claim(BARE)

    async def create_fails(*args, timeout=60.0):
        if args[:2] == ("volume", "create"):
            return 1, "", "Cannot connect to the Docker daemon\n"
        return await Docker()(*args, timeout=timeout)

    monkeypatch.setattr(provision, "_run_docker", create_fails)
    with pytest.raises(names.NotSettled):
        await names.claim(BARE)


async def test_a_house_that_adopted_before_makes_the_claim_on_first_use(monkeypatch):
    names.bind(_adopted_ctx())
    docker = Docker({BARE: _container()})
    monkeypatch.setattr(provision, "_run_docker", docker)
    await names.require_claim(BARE)
    assert docker.vols[CLAIM][docker_names.HOUSE_LABEL] == SFX
    n = len(docker.calls)
    await names.require_claim(BARE)                           # now exists: only a look
    assert [c[:2] for c in docker.calls[n:]] == [("volume", "inspect")]


async def test_the_claim_is_refused_when_another_houses(monkeypatch):
    names.bind(_adopted_ctx())
    monkeypatch.setattr(provision, "_run_docker", Docker(claims={CLAIM: dict(THEIRS)}))
    with pytest.raises(names.ClaimRefused) as e:
        await names.require_claim(BARE)
    assert str(e.value) == disclosure.claimed_elsewhere(BARE)
    assert "another Domovoi house" in str(e.value) and OTHER not in str(e.value)


async def test_a_suffixed_set_and_an_older_core_need_no_claim(monkeypatch):
    docker = Docker()
    monkeypatch.setattr(provision, "_run_docker", docker)
    ctx = FakeCtx()
    ctx.decisions["jellyfin"] = (False, tuple(names.bases(BARE)))
    names.bind(ctx)
    await names.require_claim(f"{BARE}-{SFX}")
    names.bind(OldCoreCtx())
    await names.require_claim(BARE)
    assert docker.calls == []


async def _live_adopted(live_sdk, monkeypatch, docker, **row_fields):
    monkeypatch.setattr(provision, "docker_available", lambda: True)

    async def fine():
        return ("29.2.1", "linux", "Docker Desktop 4.63.0")

    monkeypatch.setattr(provision, "engine_info", fine)
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    monkeypatch.setattr(provision, "_run_docker", docker)
    names.bind(_adopted_ctx())


@requires_db
async def test_reconcile_leaves_another_houses_set_alone_and_says_so(live_sdk, monkeypatch):
    docker = Docker({BARE: _container()}, claims={CLAIM: dict(THEIRS)})
    await _live_adopted(live_sdk, monkeypatch, docker)
    assert await server.reconcile(live_sdk) == "foreign"
    assert docker.acting() == []                              # no stop, rm, run, start
    row = await server.read_row(live_sdk)
    assert row["status"] == "error"
    assert row["last_error"] == disclosure.claimed_elsewhere(BARE)
    # The open reads carry that sentence as it is.
    assert disclosure.public_error(row["last_error"]) == row["last_error"]
    assert core_mod._row_payload(row)["last_error"] == row["last_error"]


@requires_db
async def test_reconcile_of_our_own_claim_goes_on(live_sdk, monkeypatch):
    docker = Docker({BARE: _container()}, claims={CLAIM: dict(MINE)})
    await _live_adopted(live_sdk, monkeypatch, docker)
    assert await server.reconcile(live_sdk) != "foreign"


@requires_db
async def test_the_recreate_route_refuses_another_houses_set(live_sdk, monkeypatch):
    from fastapi import HTTPException

    docker = Docker({BARE: _container()}, claims={CLAIM: dict(THEIRS)})
    await _live_adopted(live_sdk, monkeypatch, docker)
    route = next(r for r in core_mod._build_core_router(live_sdk).routes
                 if r.path == "/server/recreate")
    with pytest.raises(HTTPException) as e:
        await route.endpoint()
    assert e.value.status_code == 409
    assert e.value.detail == disclosure.claimed_elsewhere(BARE)
    assert docker.acting() == []


async def test_the_guard_does_not_watch_another_houses_set(stub_sdk, monkeypatch):
    from domovoi_plugin_jellyfin import guard

    names.bind(_adopted_ctx())

    async def row(_sdk):
        return {"container_name": BARE, "image_tag": provision.PINNED_IMAGE,
                "desired_state": "running", "setup_requested": True,
                "mounts_signature": "x", "last_error": disclosure.claimed_elsewhere(BARE)}

    monkeypatch.setattr(server, "read_row", row)
    monkeypatch.setattr(server, "converged_once", lambda: True)
    exp = await guard.expectation(stub_sdk)
    assert "another house" in (exp.reason or "")


async def _uninstall_world(monkeypatch, *, claims, containers=None):
    names.bind(_adopted_ctx())
    docker = Docker(
        containers if containers is not None else {BARE: _container()},
        ps=_ls((BARE, PLUGIN_LABEL)), networks=_ls((f"{BARE}-net", PLUGIN_LABEL)),
        claims=claims)
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    return docker


async def test_uninstall_leaves_another_houses_adopted_set_alone(stub_sdk, monkeypatch):
    docker = await _uninstall_world(monkeypatch, claims={CLAIM: dict(THEIRS)})
    with pytest.raises(uninstall.CleanupError, match="belongs to another Domovoi house"):
        await uninstall.run(stub_sdk, "purge")
    assert docker.acting() == []
    assert docker.vols[CLAIM] == THEIRS                       # theirs, still there


async def test_uninstall_removes_our_claim_last(stub_sdk, monkeypatch):
    docker = await _uninstall_world(monkeypatch, claims={CLAIM: dict(MINE)})
    await uninstall.run(stub_sdk, "purge")
    assert docker.acting()[-1] == ("volume", "rm", CLAIM)
    assert CLAIM not in docker.vols


async def test_uninstall_makes_the_claim_when_there_is_none_and_a_purge_removes_it(stub_sdk, monkeypatch):
    docker = await _uninstall_world(monkeypatch, claims={})
    await uninstall.run(stub_sdk, "purge")
    verbs = [c[:2] for c in docker.acting()]
    assert verbs[0] == ("volume", "create") and verbs[-1] == ("volume", "rm")
    assert ("rm", BARE) in docker.acting() and CLAIM not in docker.vols


async def test_a_keep_uninstall_leaves_the_claim_with_the_kept_volumes(stub_sdk, monkeypatch):
    docker = await _uninstall_world(monkeypatch, claims={CLAIM: dict(MINE)})
    await uninstall.run(stub_sdk, "keep")
    assert ("rm", BARE) in docker.acting()
    assert docker.vols[CLAIM] == MINE and ("volume", "rm", CLAIM) not in docker.acting()


# The setting was changed (as the message says) after another house took the
# old set's claim: the OLD set is still only ours through adoption, and its own
# claim is what counts, not the claim of the new name.
NEW = "my-own-jellyfin"


async def _renamed_world(monkeypatch, stub_sdk, *, old_claim, extra_claims=None):
    from tests.conftest import make_settings

    stub_sdk.config = make_settings(container_name=NEW)
    claims = {} if old_claim is None else {CLAIM: dict(old_claim)}
    claims.update(extra_claims or {})
    return await _uninstall_world(monkeypatch, claims=claims)


@pytest.mark.parametrize("data", ["keep", "purge"])
async def test_a_changed_setting_does_not_free_another_houses_old_set(stub_sdk, monkeypatch, data):
    docker = await _renamed_world(monkeypatch, stub_sdk, old_claim=THEIRS)
    with pytest.raises(uninstall.CleanupError, match="belongs to another Domovoi house"):
        await uninstall.run(stub_sdk, data)
    for call in docker.acting():
        assert BARE not in " ".join(call).replace(f"{NEW}", ""), call
    assert docker.vols[CLAIM] == THEIRS                           # theirs, untouched
    assert not [c for c in docker.acting() if c[:1] in (("stop",), ("rm",))]


@pytest.mark.parametrize("data", ["keep", "purge"])
async def test_a_changed_setting_still_cleans_our_own_old_set(stub_sdk, monkeypatch, data):
    docker = await _renamed_world(monkeypatch, stub_sdk, old_claim=MINE)
    await uninstall.run(stub_sdk, data)
    assert ("rm", BARE) in docker.acting()
    # The old set's claim is released with the data (purge), never left stale.
    assert (CLAIM not in docker.vols) == (data == "purge")
    assert f"{NEW}-claim" not in docker.vols                      # no claim for the new name


@requires_db
async def test_reconcile_after_a_changed_setting_never_touches_the_old_set(live_sdk, monkeypatch):
    from tests.conftest import make_settings

    docker = Docker({BARE: _container()}, claims={CLAIM: dict(THEIRS)})
    await _live_adopted(live_sdk, monkeypatch, docker)
    live_sdk.config = make_settings(container_name=NEW)
    await server.reconcile(live_sdk)
    for call in docker.acting():
        assert BARE not in call and CLAIM not in call, call
    assert docker.vols[CLAIM] == THEIRS


@requires_db
async def test_recreate_after_a_changed_setting_never_touches_the_old_set(live_sdk, monkeypatch):
    from tests.conftest import make_settings

    docker = Docker({BARE: _container()}, claims={CLAIM: dict(THEIRS)})
    await _live_adopted(live_sdk, monkeypatch, docker)
    live_sdk.config = make_settings(container_name=NEW)
    route = next(r for r in core_mod._build_core_router(live_sdk).routes
                 if r.path == "/server/recreate")
    await route.endpoint()
    for call in docker.acting():
        assert BARE not in call and CLAIM not in call, call
    assert docker.vols[CLAIM] == THEIRS


# ─── 2. an older core never touches another house's labelled objects ───────

def test_an_older_core_knows_a_house_label_is_not_its_own():
    names.bind(OldCoreCtx())
    assert names.owned(BARE, {}) is True
    assert names.owned(BARE, PLUGIN_LABEL) is True
    assert names.owned(BARE, {**PLUGIN_LABEL, **THEIRS}) is False
    assert names.foreign({**PLUGIN_LABEL, **THEIRS}) is True
    assert names.foreign(PLUGIN_LABEL) is False


async def test_an_older_cores_uninstall_keeps_a_1_6_0_houses_objects(stub_sdk, monkeypatch):
    names.bind(OldCoreCtx())
    theirs = f"{BARE}-{OTHER}"
    docker = Docker(
        {BARE: _container(), theirs: _container(labels={**PLUGIN_LABEL, **THEIRS})},
        ps=_ls((BARE, PLUGIN_LABEL), (theirs, {**PLUGIN_LABEL, **THEIRS})),
        networks=_ls((f"{BARE}-net", PLUGIN_LABEL), (f"{theirs}-net", {**PLUGIN_LABEL, **THEIRS})))
    docker.containers[theirs]["mounts"] = [
        {"Type": "volume", "Name": f"{theirs}-config", "Destination": "/config"}]
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await uninstall.run(stub_sdk, "purge")
    for call in docker.acting():
        assert theirs not in " ".join(call), call
    assert ("rm", BARE) in docker.acting() and ("network", "rm", f"{BARE}-net") in docker.acting()


async def test_an_older_core_does_not_adopt_or_own_a_house_labelled_container(monkeypatch):
    names.bind(OldCoreCtx())
    monkeypatch.setattr(provision, "_run_docker", Docker({
        BARE: _container(labels={**PLUGIN_LABEL, **THEIRS})}))
    assert await provision.container_owned_label(BARE) is False


# ─── 3. the lows ───────────────────────────────────────────────────────────

class _FlakyIdentityCtx(FakeCtx):
    """The suffix is known, then the identity turns unknown (the copy
    question opens mid-pass)."""

    broken = False

    def docker_labels(self):
        if self.broken:
            raise docker_names.IdentityUnknown("the copy question is open")
        return super().docker_labels()

    def docker_volume_labels(self):
        if self.broken:
            raise docker_names.IdentityUnknown("the copy question is open")
        return super().docker_volume_labels()


def test_labels_are_never_empty_for_a_name_that_should_have_them():
    ctx = _FlakyIdentityCtx()
    names.bind(ctx)
    name = f"{BARE}-{SFX}"
    assert names.labels(name)
    ctx.broken = True
    with pytest.raises(names.NotSettled):
        names.labels(name)
    with pytest.raises(names.NotSettled):
        names.volume_labels(name)
    assert names.labels(BARE) == {}            # a bare name never carries them


async def test_nothing_is_made_when_the_identity_turns_unknown(monkeypatch):
    ctx = _FlakyIdentityCtx()
    names.bind(ctx)
    docker = Docker()
    monkeypatch.setattr(provision, "_run_docker", docker)
    name = f"{BARE}-{SFX}"
    labels = names.labels(name)
    ctx.broken = True
    with pytest.raises(names.NotSettled):
        await provision.create_container(name=name, image=provision.PINNED_IMAGE,
                                         http_port=8096, mounts=[], lan=False, labels=labels)
    assert docker.acting() == []


async def test_a_failed_inspect_is_not_no_container(monkeypatch):
    async def down(*args, timeout=60.0):
        return 1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock\n"

    monkeypatch.setattr(provision, "_run_docker", down)
    with pytest.raises(names.NotSettled):
        await provision.container_state(BARE)

    async def absent(*args, timeout=60.0):
        return 1, "", f"Error: No such object: {BARE}\n"

    monkeypatch.setattr(provision, "_run_docker", absent)
    assert await provision.container_state(BARE) is None


@requires_db
async def test_reconcile_does_nothing_when_docker_didnt_answer_the_look(live_sdk, monkeypatch):
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    calls = []

    async def flaky(*args, timeout=60.0):
        calls.append(args)
        if args[:1] == ("inspect",):
            return 1, "", "error during connect: the daemon is not answering\n"
        return 0, "", ""

    monkeypatch.setattr(provision, "_run_docker", flaky)
    assert await server.reconcile(live_sdk) == "waiting"
    assert not [c for c in calls if c[:1] in (("run",), ("rm",), ("stop",), ("start",))]


async def test_the_container_name_stays_inside_dockers_and_the_cores_limits():
    """The longest setting is the longest whose every derived name (and the
    claim volume's) passes the core's own rule."""
    longest = "a" * 104
    assert provision.container_name_problem(longest) is None
    assert provision.container_name_problem("a" * 105) == disclosure.BAD_NAME
    assert all(docker_names.valid_base(b)
               for b in [*names.bases(longest), names.claim_name(longest)])
    assert not all(docker_names.valid_base(b) for b in names.bases("a" * 105))


async def test_the_core_refusing_names_is_a_plain_wait_not_a_raise(monkeypatch):
    class Refusing(FakeCtx):
        async def adopt_legacy(self, bases, ours, *, group=None):
            raise ValueError("adopt_legacy needs one or more Docker names")

    names.bind(Refusing())
    monkeypatch.setattr(provision, "_run_docker", Docker({BARE: _container()}))
    with pytest.raises(names.NotSettled):
        await names.ensure(_Sdk(), _row())


@requires_db
async def test_a_too_long_container_name_is_refused_not_raised(live_sdk, monkeypatch):
    from tests.conftest import make_settings

    monkeypatch.setattr(provision, "docker_available", lambda: True)
    live_sdk.config = make_settings(container_name="a" * 105)
    await server.ensure_row(live_sdk)
    names.bind(FakeCtx())
    assert await server.reconcile(live_sdk) == "error"
    assert (await server.read_row(live_sdk))["last_error"] == disclosure.BAD_NAME


async def test_an_uninstall_with_a_too_long_name_says_so(stub_sdk, monkeypatch):
    from tests.conftest import make_settings

    names.bind(FakeCtx())
    stub_sdk.config = make_settings(container_name="a" * 105)
    docker = Docker()
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    with pytest.raises(uninstall.CleanupError, match="none was stopped"):
        await uninstall.run(stub_sdk, "keep")
    assert docker.acting() == []


async def test_uninstall_reads_labels_as_json_not_comma_text(stub_sdk, monkeypatch):
    """A label value holding "org.domovoi.house=<ours>" must not make another
    house's container look like ours (it did, split out of the text)."""
    names.bind(FakeCtx())
    theirs = f"{BARE}-{OTHER}"
    crafted = {**PLUGIN_LABEL, docker_names.HOUSE_LABEL: OTHER,
               "note": f"x,{docker_names.HOUSE_LABEL}={SFX}"}
    docker = Docker({theirs: _container(labels=crafted)}, ps=_ls((theirs, PLUGIN_LABEL)))
    # The container's own answer is what counts, not any listing's text.
    docker.ps = f"{theirs}|{','.join(f'{k}={v}' for k, v in crafted.items())}\n"
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await uninstall.run(stub_sdk, "keep")
    assert not [c for c in docker.acting() if c[:1] in (("stop",), ("rm",))]


@requires_db
async def test_a_port_held_by_the_old_container_is_said_plainly(live_sdk, monkeypatch):
    """This house declined the bare-named container (a doubt is a no); its
    own new one can't take the port because the old one holds it."""
    ctx = FakeCtx()
    ctx.decisions["jellyfin"] = (False, tuple(names.bases(BARE)))
    names.bind(ctx)
    monkeypatch.setattr(provision, "docker_available", lambda: True)

    async def fine():
        return ("29.2.1", "linux", "Docker Desktop 4.63.0")

    monkeypatch.setattr(provision, "engine_info", fine)
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    docker = Docker({BARE: _container()})
    real = docker.__call__

    async def run_fails(*args, timeout=60.0):
        if args[:2] == ("run", "-d"):
            return 125, "", "Bind for 0.0.0.0:8096 failed: port is already allocated\n"
        return await real(*args, timeout=timeout)

    monkeypatch.setattr(provision, "_run_docker", run_fails)
    assert await server.reconcile(live_sdk) == "error"
    msg = (await server.read_row(live_sdk))["last_error"]
    assert msg == disclosure.old_holds_port(BARE, 8096)
    assert BARE in msg and "docker rm -f" in msg and "port setting" in msg
    assert disclosure.public_error(msg) == msg


@requires_db
async def test_a_port_in_use_by_something_else_stays_the_plain_message(live_sdk, monkeypatch):
    names.bind(FakeCtx())
    monkeypatch.setattr(provision, "docker_available", lambda: True)

    async def fine():
        return ("29.2.1", "linux", "Docker Desktop 4.63.0")

    monkeypatch.setattr(provision, "engine_info", fine)
    await server.ensure_row(live_sdk)
    await server.request_setup(live_sdk)
    docker = Docker({})
    real = docker.__call__

    async def run_fails(*args, timeout=60.0):
        if args[:2] == ("run", "-d"):
            return 125, "", "Bind for 0.0.0.0:8096 failed: port is already allocated\n"
        return await real(*args, timeout=timeout)

    monkeypatch.setattr(provision, "_run_docker", run_fails)
    assert await server.reconcile(live_sdk) == "error"
    assert (await server.read_row(live_sdk))["last_error"] == disclosure.PORT_IN_USE


def test_the_open_reads_only_pass_the_two_sentences_this_plugin_writes():
    ok = disclosure.claimed_elsewhere("domovoi-jellyfin")
    assert disclosure.public_error(ok) == ok
    forged = "The Jellyfin container 'x\ny' on this machine belongs to another Domovoi house, /home/alex"
    assert disclosure.public_error(forged) == disclosure.OTHER
    assert disclosure.public_error("Error: /home/alex/secret") == disclosure.OTHER
    assert HOME                                      # the home stamp is not in these sentences
    for text in (disclosure.claimed_elsewhere(BARE), disclosure.old_holds_port(BARE, 8096)):
        assert "/home" not in text and SFX not in text and OTHER not in text


# ─── a house the core proved to be a copy: its "yes" is recorded as "no" ───

class _CopyCtx(FakeCtx):
    """The core 1.6.0 rule: in a proven copy adopt_legacy(bases, True) is
    recorded as DECLINED and returns False."""

    async def adopt_legacy(self, bases, ours, *, group=None) -> bool:
        return await super().adopt_legacy(bases, False, group=group)


def _house_claims(docker: Docker, house: str) -> list[str]:
    return [n for n, labels in docker.vols.items()
            if labels.get(docker_names.HOUSE_LABEL) == house]


async def test_a_claim_made_for_a_declined_adoption_is_taken_back(monkeypatch):
    ctx = _CopyCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container()})
    monkeypatch.setattr(provision, "_run_docker", docker)
    # _judge says ours, the claim is made, the core declines anyway.
    assert await names.ensure(_Sdk(), _row()) == f"{BARE}-{SFX}"
    assert ctx.legacy_decision("jellyfin") is False
    assert _house_claims(docker, SFX) == []                # nothing left with our label
    assert ("volume", "rm", CLAIM) in docker.acting()


async def test_the_undo_leaves_another_houses_claim_alone(monkeypatch):
    ctx = _CopyCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container()})
    real = docker.__call__

    async def racing(*args, timeout=60.0):
        if args[:2] == ("volume", "create"):
            docker.vols[args[-1]] = dict(THEIRS)           # lost the race
        return await real(*args, timeout=timeout)

    monkeypatch.setattr(provision, "_run_docker", racing)
    await names.ensure(_Sdk(), _row())
    assert docker.vols[CLAIM] == THEIRS
    assert ("volume", "rm", CLAIM) not in docker.acting()


async def test_docker_silent_during_the_undo_retries_and_records_nothing_new(monkeypatch):
    ctx = _CopyCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container()})
    real = docker.__call__
    silent = {"on": True}

    async def flaky(*args, timeout=60.0):
        if args[:2] == ("volume", "rm") and silent["on"]:
            return 1, "", "Cannot connect to the Docker daemon\n"
        return await real(*args, timeout=timeout)

    monkeypatch.setattr(provision, "_run_docker", flaky)
    with pytest.raises(names.NotSettled):
        await names.ensure(_Sdk(), _row())
    assert _house_claims(docker, SFX) == [CLAIM]           # still there: the next pass
    silent["on"] = False
    assert await names.ensure(_Sdk(), _row()) == f"{BARE}-{SFX}"
    assert _house_claims(docker, SFX) == []                # a later pass cleaned it up


async def test_a_later_pass_cleans_a_claim_left_on_a_declined_set(monkeypatch):
    ctx = FakeCtx()
    ctx.decisions["jellyfin"] = (False, tuple(names.bases(BARE)))
    names.bind(ctx)
    docker = Docker({BARE: _container()}, claims={CLAIM: dict(MINE)})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await names.ensure(_Sdk(), _row()) == f"{BARE}-{SFX}"
    assert CLAIM not in docker.vols


async def test_a_declined_house_never_removes_anothers_claim(monkeypatch):
    ctx = FakeCtx()
    ctx.decisions["jellyfin"] = (False, tuple(names.bases(BARE)))
    names.bind(ctx)
    docker = Docker({BARE: _container()}, claims={CLAIM: dict(THEIRS)})
    monkeypatch.setattr(provision, "_run_docker", docker)
    await names.ensure(_Sdk(), _row())
    assert docker.vols[CLAIM] == THEIRS and docker.acting() == []


async def test_uninstall_of_a_copy_leaves_no_claim_behind(stub_sdk, monkeypatch):
    names.bind(_CopyCtx())
    docker = Docker({BARE: _container()}, ps="", networks="")
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await uninstall.run(stub_sdk, "keep")
    assert _house_claims(docker, SFX) == []


class _NotAdoptableCtx(_CopyCtx):
    def legacy_adoptable(self) -> bool:
        return False


async def test_a_house_the_core_says_cannot_adopt_makes_no_claim_at_all(monkeypatch):
    ctx = _NotAdoptableCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container()})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await names.ensure(_Sdk(), _row()) == f"{BARE}-{SFX}"
    assert [c for c in docker.calls if c[:2] in (("volume", "create"), ("volume", "rm"))] == []
    assert ctx.adopt_calls and ctx.legacy_decision("jellyfin") is False


async def test_a_core_without_legacy_adoptable_behaves_as_before(monkeypatch):
    ctx = FakeCtx()
    assert not hasattr(ctx, "legacy_adoptable")
    names.bind(ctx)
    docker = Docker({BARE: _container()})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await names.ensure(_Sdk(), _row()) == BARE
    assert CLAIM in docker.vols


async def test_an_adoptable_house_still_claims(monkeypatch):
    class Adoptable(FakeCtx):
        def legacy_adoptable(self) -> bool:
            return True

    names.bind(Adoptable())
    docker = Docker({BARE: _container()})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await names.ensure(_Sdk(), _row()) == BARE
    assert CLAIM in docker.vols
