"""What the plugin's OPEN status reads may say (R7-JELLYFIN-4).

``GET /v1/plugins/jellyfin/state`` (core) and ``GET
/api/plugins/jellyfin/overview`` (dashboard) answer anyone who can reach
the house, so the error line they carry is one of a fixed set of plain
reasons, never Docker's own words (which name host folders and the
account they sit under), and an external server address loses any
``user:password@`` written into it. Docker's full message goes to the
core's log.

Stdlib only: the web process imports this module too.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

NO_DOCKER = "docker CLI not found on PATH — cannot manage the Jellyfin container"
PORT_IN_USE = "The port is already in use by something else on this machine."
IMAGE_UNAVAILABLE = "The server image couldn't be found or downloaded."
INTERNET_OFF = "The server image isn't on this machine and the internet is turned off."
MOUNT_FAILED = "A media folder couldn't be mounted. Check the Media folders setting."
DOCKER_DOWN = "Docker isn't answering."
DISK_FULL = "The disk is full."
OTHER = "The container couldn't be created or started. The core's log has Docker's message."
BAD_NAME = (
    "The container name setting isn't a valid Docker container name (letters, "
    "digits, - _ and ., at most 104 characters)."
)
RESERVED_NAME = "The container name setting names one of Domovoi's own containers."
BAD_IMAGE = "The Docker image setting isn't a valid image reference."
FOREIGN_CONTAINER = (
    "A container with this name already exists and isn't Domovoi's. Remove or "
    "rename it, or change the Container name setting."
)
ENGINE_UNKNOWN = (
    "Docker's version couldn't be read, so the server isn't started for setup "
    "(it has to be sure the server stays on this machine until then)."
)
OLD_ENGINE = (
    "This Docker Engine is older than version 28, which can let other devices "
    "reach a server meant for this machine only. Update Docker to set the "
    "server up."
)
NAMES_WAITING = (
    "Waiting until this house's name for the Jellyfin container is settled "
    "(Domovoi is still starting, or Docker isn't answering)."
)



def claimed_elsewhere(name: str) -> str:
    """The bare-named container this house adopted is claimed in Docker by
    another house (names.claim): this house leaves it alone."""
    return (
        f"The Jellyfin container '{name}' on this machine belongs to another "
        "Domovoi house, so this house leaves it alone. To run this house's own "
        "Jellyfin, change the Container name setting."
    )


def old_holds_port(name: str, port: int | str) -> str:
    """This house's new container can't take its port because the older
    bare-named one still holds it, and that one is not treated as this
    house's (a doubt is a no)."""
    return (
        f"The Jellyfin container '{name}' from before is still using port {port}, "
        "and this house doesn't treat it as its own. If it is this house's, "
        f"remove it by hand (docker rm -f {name}); otherwise change the Jellyfin "
        "port setting."
    )


# The two messages above carry a container name, so they are matched by shape.
_DYNAMIC = re.compile(
    r"The Jellyfin container '[A-Za-z0-9_.\-]{1,128}' "
    r"(on this machine belongs to another Domovoi house[^\n]{0,200}"
    r"|from before is still using port \d{1,5}[^\n]{0,500})\Z"
)


def is_claimed_elsewhere(message: str | None) -> bool:
    return bool(message) and "belongs to another Domovoi house" in message \
        and bool(_DYNAMIC.match(message))


# Messages the plugin writes itself: shown as they are.
KNOWN = frozenset({
    NO_DOCKER, PORT_IN_USE, IMAGE_UNAVAILABLE, INTERNET_OFF, MOUNT_FAILED,
    DOCKER_DOWN, DISK_FULL, OTHER, BAD_NAME, RESERVED_NAME, BAD_IMAGE,
    FOREIGN_CONTAINER, OLD_ENGINE, ENGINE_UNKNOWN, NAMES_WAITING,
})

# (fixed reason, lower-case fragments of Docker's wording that mean it).
# Order matters: the first match wins.
_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (INTERNET_OFF, ("internet is turned off", "internetturnedoff", "internet access is off")),
    (DOCKER_DOWN, ("cannot connect to the docker daemon", "error during connect",
                   "is the docker daemon running", "docker daemon is not running")),
    (PORT_IN_USE, ("port is already allocated", "address already in use",
                   "ports are not available")),
    (DISK_FULL, ("no space left",)),
    (MOUNT_FAILED, ("mount", "bind source path", "invalid volume", "invalid spec",
                    "volume specification", "permission denied")),
    (IMAGE_UNAVAILABLE, ("no such image", "pull access denied", "manifest unknown",
                         "not found: manifest", "repository does not exist",
                         "unable to find image", "error pulling image",
                         "toomanyrequests", "unauthorized")),
)


def classify(message: str | None) -> str:
    """A fixed, plain reason for a reconcile failure."""
    text = (message or "").lower()
    for reason, fragments in _RULES:
        if any(f in text for f in fragments):
            return reason
    return OTHER


def public_error(message: str | None) -> str | None:
    """The error line an open read may carry: the plugin's own messages as
    they are, anything else (Docker's words, a row an older build wrote)
    as a fixed reason."""
    if not message:
        return None
    if message in KNOWN or _DYNAMIC.match(message):
        return message
    return classify(message)


def public_url(url: str | None) -> str | None:
    """``url`` without any ``user:password@`` part."""
    if not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if "@" not in parts.netloc:
        return url
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))
