"""Tiny Jellyfin HTTP probe (and the first-run setup step).

Two read endpoints, both stable across Jellyfin 10.x:

* ``GET /System/Info/Public`` — unauthenticated: server name, version,
  id, and ``StartupWizardCompleted`` (whether the server has its admin
  account yet: provisioning keeps the managed container on loopback, with
  no media, until it is true — R7-JELLYFIN-1).
* ``GET /Items/Counts`` — needs an API key (``X-Emby-Token``): movie /
  series / episode counts for the library tiles.

And, for the managed container only, over loopback, the first-run wizard
(``/Startup/...``: open while the wizard is unfinished), so the admin
creates Jellyfin's administrator from the Jellyfin tab instead of the
server waiting on the LAN for whoever opens it first.

What a server answers is checked before anything is stored, shown or
spoken (R7-JELLYFIN-7): at most 64 KiB of body, a version shaped like a
version, a short printable name, a hex id, counts that are numbers.

The httpx client is injected as a factory (``sdk.http.client`` in the
core process) so this module has zero direct dependencies and tests can
hand in a canned double. All read failures return None — the caller
decides what an unanswered probe means (starting vs offline).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Callable
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 64 * 1024
MAX_COUNT = 10_000_000
_VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z.+-]{0,31}\Z")
_SERVER_ID_RE = re.compile(r"^[0-9A-Fa-f]{1,64}\Z")
_SERVER_NAME_MAX = 80

# Jellyfin's own user-name rule (letters, digits, space and - ' . _ @ +,
# no space at either end), bounded.
USERNAME_RE = re.compile(r"^(?!\s)[\w\-'.@+ ]{1,64}(?<!\s)\Z")

# The client identity Jellyfin's API asks callers to send, in the standard
# ``Authorization: MediaBrowser ...`` header. Checked against a real
# Jellyfin 12.1 (2026-11-30): the legacy ``X-Emby-Authorization`` and
# ``X-Emby-Token`` headers are refused there (sign-in answers 400, an API
# key in X-Emby-Token answers 401); ``Authorization`` works, and Jellyfin
# 10.x accepts it too.
_CLIENT_HEADER = (
    'MediaBrowser Client="Domovoi", Device="Domovoi server", '
    'DeviceId="domovoi-plugin-jellyfin", Version="1"'
)


def _auth_header(token: str | None = None) -> dict[str, str]:
    value = _CLIENT_HEADER
    if token:
        # An API key or session token is hex; anything else is dropped from it
        # so it can't end the quoted value.
        value += f', Token="{re.sub(r"[^0-9A-Za-z._-]", "", token)}"'
    return {"Authorization": value}


class SetupRefused(Exception):
    """The setup step could not finish. ``str()`` is a plain sentence that
    never contains the password."""


def _clean_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = "".join(ch for ch in value if ch.isprintable()).strip()
    return cleaned[:_SERVER_NAME_MAX] or None


def _clean_version(value: Any) -> str | None:
    if isinstance(value, str) and _VERSION_RE.match(value):
        return value
    return None


def _clean_id(value: Any) -> str | None:
    if isinstance(value, str) and _SERVER_ID_RE.match(value):
        return value
    return None


def _clean_count(value: Any) -> int | None:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > MAX_COUNT:
        return None
    return value


class JellyfinProbe:
    def __init__(
        self,
        http_factory: Callable[..., Any],
        base_url: str,
        *,
        api_key: str = "",
        timeout: float = 5.0,
    ) -> None:
        self._http_factory = http_factory
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        # A request to this machine never goes through a proxy named in the
        # environment (HTTP_PROXY): the setup password travels on it.
        try:
            host = (urlsplit(self.base_url).hostname or "").lower()
        except ValueError:
            host = ""
        self._client_kwargs: dict[str, Any] = (
            {"trust_env": False} if host in ("127.0.0.1", "localhost", "::1") else {}
        )
        # One read may take at most this long, however slowly bytes arrive.
        self.deadline = max(1.0, self.timeout * 2)

    def _client(self, timeout: float):
        return self._http_factory(timeout=timeout, **self._client_kwargs)

    async def _get_json(self, path: str, *, with_key: bool = False) -> dict | None:
        try:
            return await asyncio.wait_for(self._read_json(path, with_key), self.deadline)
        except TimeoutError:
            log.debug("jellyfin probe %s: no whole answer within %.0fs", path, self.deadline)
            return None

    async def _read_json(self, path: str, with_key: bool) -> dict | None:
        headers = {"Accept-Encoding": "identity"}
        if with_key:
            headers.update(_auth_header(self.api_key))
        try:
            async with self._client(self.timeout) as client:
                async with client.stream(
                    "GET", f"{self.base_url}{path}", headers=headers
                ) as resp:
                    if resp.status_code != 200:
                        log.debug(
                            "jellyfin probe %s returned HTTP %s", path, resp.status_code
                        )
                        return None
                    body = bytearray()
                    async for chunk in resp.aiter_bytes():
                        body += chunk
                        if len(body) > MAX_BODY_BYTES:
                            log.debug("jellyfin probe %s: answer over %d bytes", path, MAX_BODY_BYTES)
                            return None
            data = json.loads(bytes(body))
            return data if isinstance(data, dict) else None
        except Exception as e:  # noqa: BLE001 — any transport failure = unreachable
            log.debug("jellyfin probe %s failed: %s", path, e)
            return None

    async def public_info(self) -> dict[str, Any] | None:
        """Normalized ``/System/Info/Public`` payload, or None if the
        server didn't answer. A field of the wrong shape is dropped (None).
        ``setup_complete`` is True or False only when the server says so;
        None when it doesn't say (the caller keeps what it knew)."""
        data = await self._get_json("/System/Info/Public")
        if data is None or "Version" not in data:
            # A real Jellyfin 12.1, while it is still starting, answers this
            # path with 200 and a placeholder (camelCase, no wizard field):
            # that is "not answering yet", not "online".
            return None
        wizard = data.get("StartupWizardCompleted")
        return {
            "server_name": _clean_name(data.get("ServerName")),
            "version": _clean_version(data.get("Version")),
            "server_id": _clean_id(data.get("Id")),
            "setup_complete": wizard if isinstance(wizard, bool) else None,
        }

    async def item_counts(self) -> dict[str, int] | None:
        """Movie/series/episode counts, or None (no key, the call failed,
        or a count that isn't a sane number). A key rejected by the server
        is a debug-level event, never an error — counts are progressive
        enhancement."""
        if not self.api_key:
            return None
        data = await self._get_json("/Items/Counts", with_key=True)
        if data is None:
            return None
        counts = {
            "movie_count": _clean_count(data.get("MovieCount")),
            "series_count": _clean_count(data.get("SeriesCount")),
            "episode_count": _clean_count(data.get("EpisodeCount")),
        }
        if any(v is None for v in counts.values()):
            return None
        return counts  # type: ignore[return-value]

    async def create_first_admin(self, username: str, password: str) -> None:
        """Finish Jellyfin's first-run wizard: name its first user and give
        it ``password`` (that user is the server's administrator), then
        mark the wizard done. Only ever called on the managed container's
        loopback address while the wizard is unfinished. Raises
        :class:`SetupRefused`; nothing here logs or returns the password.

        The calls are the ones Jellyfin's own wizard page makes:
        ``GET /Startup/User`` (makes sure the first user exists),
        ``POST /Startup/User`` with ``{Name, Password}``, and
        ``POST /Startup/Complete`` (checked against Jellyfin 12.1).

        A try that stopped after the password was set (the server answers a
        second ``POST /Startup/User`` with 403, whatever the password) is
        finished only when the same user name and password sign in: then
        the wizard is completed and that sign-in ended. A different password
        is refused, so nobody but whoever chose the first one can finish it."""
        headers = _auth_header()
        try:
            async with self._client(max(self.timeout, 30.0)) as client:
                await self._step(client, "GET", "/Startup/User", headers)
                resp = await client.post(
                    f"{self.base_url}/Startup/User", headers=headers,
                    json={"Name": username, "Password": password},
                )
                if resp.status_code == 403:
                    await self._resume_earlier_try(client, username, password)
                elif not 200 <= resp.status_code < 300:
                    self._refuse("POST", "/Startup/User", resp.status_code)
                await self._step(client, "POST", "/Startup/Complete", headers)
        except SetupRefused:
            raise
        except Exception as e:  # noqa: BLE001 — transport failure
            log.warning("jellyfin setup: request failed: %s", type(e).__name__)
            raise SetupRefused("The Jellyfin server didn't answer the setup step.") from None

    @staticmethod
    def _refuse(method: str, path: str, status: int) -> None:
        log.warning("jellyfin setup: %s %s returned HTTP %s", method, path, status)
        raise SetupRefused(f"Jellyfin didn't accept the setup (HTTP {status} at {path}).")

    async def _step(self, client: Any, method: str, path: str, headers: dict[str, str]) -> None:
        url = f"{self.base_url}{path}"
        resp = await (client.get(url, headers=headers) if method == "GET"
                      else client.post(url, headers=headers, json=None))
        if not 200 <= resp.status_code < 300:
            self._refuse(method, path, resp.status_code)

    async def _resume_earlier_try(self, client: Any, username: str, password: str) -> None:
        """The first user already has a password from an earlier try."""
        resp = await client.post(
            f"{self.base_url}/Users/AuthenticateByName", headers=_auth_header(),
            json={"Username": username, "Pw": password},
        )
        if resp.status_code != 200:
            log.warning("jellyfin setup: resuming an earlier try: sign-in HTTP %s", resp.status_code)
            raise SetupRefused(
                "Jellyfin already has an admin account from an earlier try. Use the same "
                "user name and password as that try. If that keeps failing, reset the "
                "server (see the plugin's README)."
            )
        try:
            token = resp.json().get("AccessToken")
        except Exception:  # noqa: BLE001
            token = None
        if token:
            # Don't leave a Domovoi session signed in on the server.
            try:
                out = await client.post(f"{self.base_url}/Sessions/Logout", headers=_auth_header(token))
                if not 200 <= out.status_code < 300:
                    log.warning("jellyfin setup: sign-out after resuming: HTTP %s", out.status_code)
            except Exception as e:  # noqa: BLE001
                log.warning("jellyfin setup: sign-out after resuming failed: %s", type(e).__name__)
