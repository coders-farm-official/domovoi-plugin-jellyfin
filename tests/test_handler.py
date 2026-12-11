"""Handler tests on the stub tier: fast-path anchoring (both what
matches and what must NOT), status sentences, and action flows with the
server module's row functions monkeypatched (no DB, no docker)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from domovoi_plugin_jellyfin import server
from domovoi_plugin_jellyfin.handlers import jellyfin as handler_mod
from domovoi_plugin_jellyfin.handlers.jellyfin import (
    JellyfinHandler,
    _status_sentence,
)

from tests.conftest import make_settings

CTX = SimpleNamespace(session_id=None, room_id="kitchen", answerable=True)
SESSION = object()   # stands in for the router's AsyncSession


def _match(handler, phrase):
    """(pattern, method) for the first fast path matching phrase."""
    for fp in handler.fast_paths:
        pattern, method = fp          # FastPath supports 2-tuple unpacking
        m = pattern.match(phrase)
        if m:
            return m, method
    return None, None


# ─── anchoring matrix ────────────────────────────────────────────────────

MATCHES = [
    "start the video server",
    "start jellyfin",
    "launch the movie server",
    "fire up the media server",
    "spin up jellyfin",
    "stop the video server",
    "shut down the movie server",
    "shutdown jellyfin",
    "is the video server running",
    "is jellyfin up",
    "is the media server online",
    "video server status",
    "the movie server status",
]

# Phrasings that belong to OTHER handlers (music, devices) or are too
# ambiguous to claim — they must not match any jellyfin fast path.
NON_MATCHES = [
    "play the movie",
    "start the music",
    "stop",
    "stop the music",
    "turn off the video server",     # device-control verb — deliberately unclaimed
    "is the server running",         # no media noun — too ambiguous
    "start the video",
    "restart the video server",
]


@pytest.mark.parametrize("phrase", MATCHES)
def test_fast_paths_match(stub_sdk, phrase):
    m, _ = _match(JellyfinHandler(stub_sdk), phrase)
    assert m is not None, f"expected a fast path to claim {phrase!r}"


@pytest.mark.parametrize("phrase", NON_MATCHES)
def test_fast_paths_leave_foreign_phrasings_alone(stub_sdk, phrase):
    m, _ = _match(JellyfinHandler(stub_sdk), phrase)
    assert m is None, f"no fast path should claim {phrase!r}"


# ─── status sentences ────────────────────────────────────────────────────

def _row(**over):
    base = dict(
        status="unknown", version=None, movie_count=None,
        series_count=None, last_error=None,
        # A server that was set up (the household's usual case).
        setup_complete=True, setup_requested=True,
    )
    base.update(over)
    return base


def test_status_sentence_online_with_counts():
    s = _status_sentence(
        _row(status="online", version="10.10.3", movie_count=12, series_count=3)
    )
    assert "up" in s and "10.10.3" in s and "12 movies" in s and "3 shows" in s


def test_status_sentence_online_without_counts():
    s = _status_sentence(_row(status="online"))
    assert "up" in s and "library" not in s


@pytest.mark.parametrize(
    "status,needle",
    [
        ("starting", "starting"),
        ("stopped", "stopped"),
        ("missing", "hasn't been set up"),
        ("error", "problem"),
        ("offline", "isn't answering"),
        ("unknown", "Jellyfin tab"),
    ],
)
def test_status_sentence_other_states(status, needle):
    assert needle in _status_sentence(_row(status=status))


# ─── action flows (server module monkeypatched) ──────────────────────────

class _ServerRecorder:
    def __init__(self, monkeypatch, row):
        self.desired: list[str] = []
        self.refreshes: list[str] = []
        self.setups: int = 0

        async def read_row(sdk):
            return row

        async def set_desired_state(sdk, state):
            self.desired.append(state)

        async def request_setup(sdk):
            self.setups += 1

        def refresh_soon(sdk, *, reason):
            self.refreshes.append(reason)

        monkeypatch.setattr(server, "read_row", read_row)
        monkeypatch.setattr(server, "set_desired_state", set_desired_state)
        monkeypatch.setattr(server, "request_setup", request_setup)
        monkeypatch.setattr(server, "refresh_soon", refresh_soon)
        # handler module imported `server` itself; same object, but be
        # explicit in case that ever changes.
        monkeypatch.setattr(handler_mod, "server", server)

    def acted(self) -> bool:
        return bool(self.desired or self.refreshes or self.setups)


class _Sessions:
    """sdk.sessions double: a parked question would land here."""

    def __init__(self) -> None:
        self.parked: list = []

    async def request_confirmation(self, *args, **kwargs):
        self.parked.append((args, kwargs))


# ─── start / stop are admin only: voice and chat never act ───────────────
#
# Owner decision on R7-JELLYFIN-2. The handler cannot know the speaker is an
# admin (Context has no admin credential on a voice turn; proven_admin is
# words-only by the core's own contract), so it never starts or stops.

_ROWS = {
    "stopped": dict(status="stopped"),
    "online": dict(status="online"),
    "fresh": dict(status="missing", setup_complete=None, setup_requested=False),
    "set-up-pending": dict(status="stopped", setup_complete=False, setup_requested=True),
}


@pytest.mark.parametrize("row", list(_ROWS))
@pytest.mark.parametrize("phrase,verb", [
    ("start the video server", "start"),
    ("spin up jellyfin", "start"),
    ("stop the video server", "stop"),
    ("shut down the media server", "stop"),
])
async def test_voice_start_and_stop_refuse_plainly(monkeypatch, stub_sdk, row, phrase, verb):
    rec = _ServerRecorder(monkeypatch, _row(**_ROWS[row]))
    stub_sdk.sessions = _Sessions()
    handler = JellyfinHandler(stub_sdk)
    resp = await _route(handler, phrase, CTX)
    assert not rec.acted(), "nothing is started or stopped from a turn"
    assert stub_sdk.sessions.parked == [], "no yes/no question for something not done"
    assert resp.text == f"An admin can {verb} that from the Jellyfin tab."
    assert not getattr(resp, "expect_followup", False)


@pytest.mark.parametrize("verb", ["start", "stop"])
async def test_typed_chat_and_tool_path_refuse_too(monkeypatch, stub_sdk, verb):
    """The tool model (typed chat) asking for start/stop gets the same
    answer and nothing happens; the schema no longer offers them."""
    rec = _ServerRecorder(monkeypatch, _row(status="stopped" if verb == "start" else "online"))
    handler = JellyfinHandler(stub_sdk)
    assert handler.tool_schema["parameters"]["properties"]["action"]["enum"] == ["status"]
    typed = SimpleNamespace(session_id=None, room_id=None, answerable=False)
    resp = await handler.execute_from_tool({"action": verb}, typed, SESSION)
    assert not rec.acted()
    assert resp.text == f"An admin can {verb} that from the Jellyfin tab."


@pytest.mark.parametrize("verb", ["start", "stop"])
async def test_a_proven_admin_gets_the_words_not_the_action(monkeypatch, stub_sdk, verb):
    """proven_admin (the dashboard play box) is words-only by the core's
    contract: it changes the sentence, never whether anything is done."""
    rec = _ServerRecorder(monkeypatch, _row(status="online"))
    admin = SimpleNamespace(session_id=None, room_id=None, answerable=False, proven_admin=True)
    method = JellyfinHandler(stub_sdk)._start if verb == "start" else JellyfinHandler(stub_sdk)._stop
    resp = await method(admin)
    assert not rec.acted()
    assert resp.text == f"You can {verb} the video server from the Jellyfin tab on the dashboard."


def test_no_confirmation_flow_is_declared(stub_sdk):
    assert tuple(JellyfinHandler(stub_sdk).confirmation_kinds) == ()


async def test_unmanaged_refuses_start_and_stop(monkeypatch, stub_sdk):
    stub_sdk.config = make_settings(manage_server=False)
    rec = _ServerRecorder(monkeypatch, _row(status="online"))
    handler = JellyfinHandler(stub_sdk)
    start = await handler._start(CTX)
    stop = await handler._stop(CTX)
    assert not rec.acted()
    assert "managed outside Domovoi" in start.text
    assert "managed outside Domovoi" in stop.text


# ─── status stays a household question ───────────────────────────────────

@pytest.mark.parametrize("phrase", ["is the video server running", "video server status"])
async def test_status_is_answered_for_anyone(monkeypatch, stub_sdk, phrase):
    rec = _ServerRecorder(
        monkeypatch, _row(status="online", version="10.10.3", movie_count=12, series_count=3)
    )
    resp = await _route(JellyfinHandler(stub_sdk), phrase, CTX)
    assert not rec.acted()
    assert resp.text == (
        "Yes — the video server is up. It's running Jellyfin 10.10.3. "
        "The library has 12 movies and 3 shows."
    )


async def test_status_by_tool_is_unchanged(monkeypatch, stub_sdk):
    rec = _ServerRecorder(monkeypatch, _row(status="stopped"))
    resp = await JellyfinHandler(stub_sdk).execute_from_tool({"action": "status"}, CTX, SESSION)
    assert not rec.acted()
    assert resp.text.startswith("No — the video server is stopped.")
    # It no longer tells anyone to say "start the video server".
    assert "start the video server" not in resp.text.lower()


async def _route(handler, phrase, ctx):
    """Run the fast path that matches ``phrase``, as the router would."""
    m, method = _match(handler, phrase)
    assert m is not None, f"no fast path matched {phrase!r}"
    return await method(handler, m, ctx, SESSION)


async def test_execute_defaults_to_status(monkeypatch, stub_sdk):
    """LLM-routed execute without a fast-path match must never
    start/stop on a fuzzy transcript."""
    rec = _ServerRecorder(monkeypatch, _row(status="online"))
    intent = SimpleNamespace(transcript="something about the video server")
    resp = await JellyfinHandler(stub_sdk).execute(intent, CTX, None)
    assert rec.desired == []
    assert "up" in resp.text
