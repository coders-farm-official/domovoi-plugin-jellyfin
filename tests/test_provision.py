"""Pure-unit provisioner tests: mount planning, signatures, docker time
parsing, and the ensure_container convergence matrix (docker CLI calls
monkeypatched — no docker needed)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from domovoi_plugin_jellyfin import provision


# ─── parse_media_dirs ────────────────────────────────────────────────────

def test_parse_media_dirs_semicolons_and_quotes(tmp_path):
    raw = f'{tmp_path / "Movies"}; "{tmp_path / "TV Shows"}" ;; '
    dirs = provision.parse_media_dirs(raw)
    assert [d.name for d in dirs] == ["Movies", "TV Shows"]


def test_parse_media_dirs_empty():
    assert provision.parse_media_dirs("") == []
    assert provision.parse_media_dirs(None) == []


# ─── plan_mounts ─────────────────────────────────────────────────────────

def test_plan_mounts_music_pinned_and_media_named(tmp_path):
    music = tmp_path / "music"
    movies = tmp_path / "Movies"
    music.mkdir()
    movies.mkdir()
    mounts = provision.plan_mounts(
        media_dirs=[movies], music_dir=str(music)
    )
    assert mounts[0] == (music.as_posix(), "/media/music")
    assert mounts[1] == (movies.as_posix(), "/media/movies")


def test_plan_mounts_skips_missing_dirs(tmp_path):
    missing = tmp_path / "nope"
    mounts = provision.plan_mounts(
        media_dirs=[missing], music_dir=str(tmp_path / "also-missing")
    )
    assert mounts == []


def test_plan_mounts_collision_gets_suffix(tmp_path):
    a = tmp_path / "a" / "Movies"
    b = tmp_path / "b" / "Movies"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    mounts = provision.plan_mounts(media_dirs=[a, b], music_dir=None)
    assert [m[1] for m in mounts] == ["/media/movies", "/media/movies-2"]


def test_plan_mounts_sanitizes_odd_names(tmp_path):
    weird = tmp_path / "kid's videos"
    weird.mkdir()
    mounts = provision.plan_mounts(media_dirs=[weird], music_dir=None)
    assert mounts[0][1] == "/media/kid-s-videos"


# ─── signature ───────────────────────────────────────────────────────────

def test_signature_stable_and_shape_sensitive():
    mounts = [("/x/music", "/media/music"), ("/x/movies", "/media/movies")]
    s1 = provision.signature(image="jellyfin/jellyfin:latest", http_port=8096, mounts=mounts)
    s2 = provision.signature(image="jellyfin/jellyfin:latest", http_port=8096, mounts=list(mounts))
    assert s1 == s2
    assert provision.signature(
        image="jellyfin/jellyfin:latest", http_port=9096, mounts=mounts
    ) != s1
    assert provision.signature(
        image="jellyfin/jellyfin:10.9", http_port=8096, mounts=mounts
    ) != s1
    assert provision.signature(
        image="jellyfin/jellyfin:latest", http_port=8096, mounts=mounts[:1]
    ) != s1


# ─── docker time parsing ─────────────────────────────────────────────────

def test_parse_docker_time_nanoseconds():
    dt = provision._parse_docker_time("2026-07-16T10:20:30.123456789Z")
    assert dt == datetime(2026, 7, 16, 10, 20, 30, 123456, tzinfo=timezone.utc)


def test_parse_docker_time_zero_and_garbage():
    assert provision._parse_docker_time("0001-01-01T00:00:00Z") is None
    assert provision._parse_docker_time("") is None
    assert provision._parse_docker_time("not-a-time") is None


# ─── ensure_container convergence matrix ─────────────────────────────────

class _DockerRecorder:
    def __init__(self, monkeypatch, *, state):
        self.calls: list[str] = []
        self._state = state

        async def fake_state(name):
            return self._state

        async def fake_create(**kwargs):
            self.calls.append("create")

        async def fake_start(name):
            self.calls.append("start")

        async def fake_remove(name):
            self.calls.append("remove")

        async def fake_present(image):
            return True

        monkeypatch.setattr(provision, "image_present", fake_present)
        monkeypatch.setattr(provision, "container_state", fake_state)
        monkeypatch.setattr(provision, "create_container", fake_create)
        monkeypatch.setattr(provision, "start_container", fake_start)
        monkeypatch.setattr(provision, "remove_container", fake_remove)


_ARGS = dict(
    name="domovoi-jellyfin",
    image="jellyfin/jellyfin:latest",
    http_port=8096,
    mounts=[("/x/music", "/media/music")],
)
_SIG = provision.signature(
    image=_ARGS["image"], http_port=_ARGS["http_port"], mounts=_ARGS["mounts"]
)


async def test_ensure_creates_when_missing(monkeypatch):
    rec = _DockerRecorder(monkeypatch, state=None)
    action, sig = await provision.ensure_container(**_ARGS, applied_signature=None, lan=False)
    assert action == "created"
    assert sig == provision.signature(image=_ARGS["image"], http_port=8096,
                                      mounts=_ARGS["mounts"], lan=False)
    assert rec.calls == ["create"]


async def test_never_creates_from_nothing_on_the_lan(monkeypatch):
    """Recheck item 3: the container vanished between the caller's look and
    this one; nothing is created on the LAN (the caller starts over on
    loopback)."""
    rec = _DockerRecorder(monkeypatch, state=None)
    action, _ = await provision.ensure_container(**_ARGS, applied_signature=_SIG, lan=True)
    assert action == "vanished"
    assert rec.calls == []


async def test_a_drift_recreate_pulls_before_removing(monkeypatch):
    """Recheck item 10: a missing image that can't be pulled for any
    reason leaves the running server alone."""
    rec = _DockerRecorder(monkeypatch, state=("running", None))

    async def absent(image):
        return False

    async def failing_pull(image):
        raise RuntimeError("docker pull: manifest unknown")

    monkeypatch.setattr(provision, "image_present", absent)
    monkeypatch.setattr(provision, "pull_image", failing_pull)
    with pytest.raises(RuntimeError):
        await provision.ensure_container(**_ARGS, applied_signature="image=old|port=1")
    assert rec.calls == []


async def test_ensure_noop_when_running_and_unchanged(monkeypatch):
    rec = _DockerRecorder(monkeypatch, state=("running", None))
    action, _ = await provision.ensure_container(**_ARGS, applied_signature=_SIG)
    assert action == "ok"
    assert rec.calls == []


async def test_ensure_starts_stopped_container(monkeypatch):
    rec = _DockerRecorder(monkeypatch, state=("exited", None))
    action, _ = await provision.ensure_container(**_ARGS, applied_signature=_SIG)
    assert action == "started"
    assert rec.calls == ["start"]


async def test_ensure_recreates_on_drift(monkeypatch):
    rec = _DockerRecorder(monkeypatch, state=("running", None))
    action, sig = await provision.ensure_container(
        **_ARGS, applied_signature="image=old|port=1234"
    )
    assert action == "recreated"
    assert sig == _SIG
    assert rec.calls == ["remove", "create"]


async def test_ensure_recreates_a_container_it_never_recorded(monkeypatch):
    """A container found with no applied signature (a reinstall finding
    one left behind) is recreated: nothing says where it is published."""
    rec = _DockerRecorder(monkeypatch, state=("running", None))
    action, _ = await provision.ensure_container(**_ARGS, applied_signature=None)
    assert action == "recreated"
    assert rec.calls == ["remove", "create"]


async def test_finishing_setup_is_drift(monkeypatch):
    """Loopback -> LAN changes the signature, so the container is recreated
    on the LAN port once the server has its admin."""
    loop_sig = provision.signature(
        image=_ARGS["image"], http_port=8096, mounts=[], lan=False,
    )
    rec = _DockerRecorder(monkeypatch, state=("running", None))
    action, sig = await provision.ensure_container(**_ARGS, applied_signature=loop_sig, lan=True)
    assert action == "recreated" and sig == _SIG
    assert rec.calls == ["remove", "create"]


async def test_ensure_fresh_create_ignores_drift_label(monkeypatch):
    """No container at all + a stale signature is a plain create, not a
    'recreate' (nothing was removed)."""
    rec = _DockerRecorder(monkeypatch, state=None)
    action, _ = await provision.ensure_container(
        **_ARGS, applied_signature="image=old|port=1234", lan=False
    )
    assert action == "created"
    assert rec.calls == ["create"]


# ─── R7-JELLYFIN-1 / -5: the docker run arguments ────────────────────────

def _pairs(args, flag):
    return [args[i + 1] for i, a in enumerate(args) if a == flag]


def test_before_setup_the_port_is_on_loopback_only():
    args = provision.run_args(
        name="domovoi-jellyfin", image=provision.PINNED_IMAGE, http_port=8096,
        mounts=[], lan=False,
    )
    assert _pairs(args, "-p") == ["127.0.0.1:8096:8096"]
    assert not [v for v in _pairs(args, "-v") if v.startswith("/") or ":/media" in v]
    assert args[-1] == provision.PINNED_IMAGE


def test_after_setup_the_port_is_on_the_lan_with_media_read_only():
    args = provision.run_args(
        name="domovoi-jellyfin", image=provision.PINNED_IMAGE, http_port=8096,
        mounts=[("/srv/music", "/media/music"), ("/srv/films", "/media/films")], lan=True,
    )
    assert _pairs(args, "-p") == ["8096:8096"]
    media = [v for v in _pairs(args, "-v") if ":/media/" in v]
    assert media == ["/srv/music:/media/music:ro", "/srv/films:/media/films:ro"]


def test_the_container_is_hardened():
    args = provision.run_args(
        name="domovoi-jellyfin", image=provision.PINNED_IMAGE, http_port=8096,
        mounts=[], lan=True, memory="3g",
    )
    assert _pairs(args, "--security-opt") == ["no-new-privileges"]
    assert _pairs(args, "--cap-drop") == ["ALL"]
    assert set(_pairs(args, "--cap-add")) == set(provision.KEPT_CAPABILITIES)
    assert "NET_RAW" not in _pairs(args, "--cap-add")
    assert _pairs(args, "--memory") == ["3g"]
    assert _pairs(args, "--pids-limit") == [str(provision.PIDS_LIMIT)]
    assert "--privileged" not in args
    # The image is the last thing, after every option.
    assert args[-1] == provision.PINNED_IMAGE


def test_the_pinned_image_is_a_digest():
    assert "@sha256:" in provision.PINNED_IMAGE
    assert provision.image_problem(provision.PINNED_IMAGE) is None


@pytest.mark.parametrize("raw,want", [
    ("4g", "4g"), ("3072m", "3072m"), (" 2G ", "2g"), ("", "4g"), ("lots", "4g"),
    ("0g", "4g"), ("-1g", "4g"), ("4g --privileged", "4g"),
])
def test_memory_limit_takes_plain_sizes_only(raw, want):
    assert provision.memory_limit(raw) == want


@pytest.mark.parametrize("name", [
    "-v", "--privileged", "", "domovoi-postgres", "domovoi-mpd-kitchen", "a b", "x" * 200,
])
def test_container_names_that_never_reach_docker(name):
    assert provision.container_name_problem(name) is not None


def test_the_default_container_name_is_fine():
    assert provision.container_name_problem("domovoi-jellyfin") is None


@pytest.mark.parametrize("image", ["--privileged", "-e X=1", "", "jellyfin/jellyfin latest"])
def test_images_that_never_reach_docker(image):
    assert provision.image_problem(image) is not None


# ─── R7-JELLYFIN-3: the pull is held to the internet answer ──────────────

class _RunRecorder:
    def __init__(self, monkeypatch, *, present):
        self.runs: list[tuple[str, ...]] = []

        async def fake_run(*args, timeout=60.0):
            if args[:2] == ("image", "inspect"):
                return (0 if present else 1), "", ""
            if args[:1] == ("network",):
                self.networks.append(args)
                return 0, "", ""
            self.runs.append(args)
            return 0, "", ""

        self.networks: list[tuple[str, ...]] = []

        monkeypatch.setattr(provision, "_run_docker", fake_run)


async def test_a_missing_image_is_not_pulled_with_the_internet_off(monkeypatch):
    from domovoi import egress

    rec = _RunRecorder(monkeypatch, present=False)
    monkeypatch.setattr(egress, "internet_turned_off", lambda: True)
    with pytest.raises(egress.InternetTurnedOff):
        await provision.create_container(
            name="domovoi-jellyfin", image=provision.PINNED_IMAGE, http_port=8096,
            mounts=[], lan=False,
        )
    assert rec.runs == []          # no docker run, so no pull


async def test_an_image_already_here_runs_without_pulling(monkeypatch):
    from domovoi import egress

    rec = _RunRecorder(monkeypatch, present=True)
    monkeypatch.setattr(egress, "internet_turned_off", lambda: True)
    await provision.create_container(
        name="domovoi-jellyfin", image=provision.PINNED_IMAGE, http_port=8096,
        mounts=[], lan=False,
    )
    (run,) = rec.runs
    assert _pairs(list(run), "--pull") == ["never"]


async def test_a_missing_image_is_pulled_when_the_internet_is_allowed(monkeypatch):
    from domovoi import egress

    rec = _RunRecorder(monkeypatch, present=False)
    monkeypatch.setattr(egress, "internet_turned_off", lambda: False)
    await provision.create_container(
        name="domovoi-jellyfin", image=provision.PINNED_IMAGE, http_port=8096,
        mounts=[], lan=False,
    )
    (run,) = rec.runs
    assert "--pull" not in run


# ─── delta items 2, 3, 8 ─────────────────────────────────────────────────

def test_the_container_is_labelled_and_on_its_own_network():
    args = provision.run_args(
        name="domovoi-jellyfin", image=provision.PINNED_IMAGE, http_port=8096,
        mounts=[], lan=False,
    )
    assert _pairs(args, "--label") == ["org.domovoi.plugin=jellyfin"]
    assert _pairs(args, "--network") == ["domovoi-jellyfin-net"]


async def test_the_own_network_is_created_before_the_container(monkeypatch):
    calls: list[tuple[str, ...]] = []

    async def fake_run(*args, timeout=60.0):
        calls.append(args)
        if args[:2] in (("image", "inspect"), ("network", "inspect")):
            return 1 if args[0] == "network" else 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(provision, "_run_docker", fake_run)
    await provision.create_container(
        name="domovoi-jellyfin", image=provision.PINNED_IMAGE, http_port=8096, mounts=[], lan=False,
    )
    kinds = [c[:2] for c in calls]
    assert kinds.index(("network", "create")) < kinds.index(("run", "-d"))


@pytest.mark.parametrize("labels,want", [
    ('{"org.domovoi.plugin":"jellyfin"}', True),
    ('{"org.domovoi.plugin":"other"}', False),
    ("null", False),
    ("{}", False),
])
async def test_ownership_reads_the_label(monkeypatch, labels, want):
    async def fake_run(*args, timeout=60.0):
        return 0, labels + "\n", ""

    monkeypatch.setattr(provision, "_run_docker", fake_run)
    assert await provision.container_owned_label("domovoi-jellyfin") is want


async def test_ownership_of_no_container_is_none(monkeypatch):
    async def fake_run(*args, timeout=60.0):
        return 1, "", "No such object"

    monkeypatch.setattr(provision, "_run_docker", fake_run)
    assert await provision.container_owned_label("domovoi-jellyfin") is None


@pytest.mark.parametrize("info,unsafe", [
    (("27.5.1", "linux", "Docker Engine - Community"), True),
    (("26.1.0", "linux", ""), True),
    (("28.0.0", "linux", "Docker Engine - Community"), False),
    (("29.1.2", "linux", "Docker Engine - Community"), False),
    (("27.5.1", "linux", "Docker Desktop 4.37.0 (178610)"), False),
    (("27.5.1", "windows", ""), False),
    # Fails closed (recheck item 4): unreadable or unparseable is refused.
    (("weird", "linux", ""), True),
    (None, True),
])
def test_old_linux_engines_are_flagged(info, unsafe):
    assert provision.loopback_publish_unsafe(info) is unsafe


@pytest.mark.parametrize("raw,want", [("1m", "4g"), ("255m", "4g"), ("256m", "256m"), ("1g", "1g")])
def test_memory_has_a_floor(raw, want):
    assert provision.memory_limit(raw) == want


async def test_a_drift_recreate_keeps_the_server_when_the_image_cant_be_had(monkeypatch):
    from domovoi import egress

    rec = _DockerRecorder(monkeypatch, state=("running", None))

    async def absent(image):
        return False

    monkeypatch.setattr(provision, "image_present", absent)
    monkeypatch.setattr(egress, "internet_turned_off", lambda: True)
    with pytest.raises(egress.InternetTurnedOff):
        await provision.ensure_container(**_ARGS, applied_signature="image=old|port=1")
    assert rec.calls == []          # not removed
