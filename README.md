# domovoi-plugin-jellyfin

A [Domovoi](https://github.com/coders-farm-official/domovoi) plugin that
gives your household a video server. Published by Coders Farm, MIT
licensed.

Once an admin sets it up on the Jellyfin tab, it **runs a
[Jellyfin](https://jellyfin.org) media server on the Domovoi server** —
an official `jellyfin/jellyfin` Docker container, created, started,
supervised, and kept in sync with your settings by a watchdog. The dashboard grows a
**Jellyfin** tab (`#jellyfin`) with live server status, library counts, and a one-click
door into the Jellyfin UI, and the assistant can answer:

> "is the video server running"

Videos are watched on screens (the Jellyfin web UI, or Jellyfin apps on
TVs/phones pointed at the same address) — satellites are speakers, so
voice only reports the server's status. Starting and stopping it is for
an admin, on the Jellyfin tab.

## Install

Dashboard → **Plugins** → install, then either:

* **GitHub URL** — `https://github.com/coders-farm-official/domovoi-plugin-jellyfin`
* **Zip upload** — build one with `domovoi plugin pack .` from this directory

Requirements: the `docker` CLI on the Domovoi server (Docker Desktop on
Windows). No Python dependencies. Without docker the plugin loads
degraded — the Jellyfin tab still works pointed at an external server
(below).

Installing the plugin starts nothing. Open the Jellyfin tab as an admin
and click **Set up**: the first start pulls the Jellyfin image (~700 MB,
unless the internet is turned off) and the tab shows `starting` until the
server answers. Then create Jellyfin's admin account in the form on the
same tab, and add your folders as libraries in Jellyfin.

Why the form, and not Jellyfin's own setup page: a new Jellyfin has no
account, and whoever finishes its setup first becomes its administrator.
So until that account exists the server listens on the Domovoi server
only (`127.0.0.1`, on its own Docker network) with no media folders
mounted, and the tab creates the account over that local connection.
Other devices and other containers can't reach it in that time; programs
running on the Domovoi server itself can, so create the account soon
after it starts. On a Linux Docker Engine older than 28 (where a
loopback-only port could be reached from the network) the plugin refuses
to start the server for setup and says to update Docker; it does the same
when Docker's version can't be read.

The plugin leaves Jellyfin's own network settings as Jellyfin sets them,
including "Allow remote connections to this server", which is on: Jellyfin
accepts clients from outside your home network. That only matters if your
router forwards the port to the Domovoi server; without a port forward the
server isn't reachable from the internet. Turn it off in Jellyfin
(Dashboard → Networking) if you want it to serve only your home network. Domovoi hands the user name and
password to Jellyfin and keeps neither. As soon as Jellyfin says its setup
is finished, the container is recreated on the LAN port with your media
folders.

## Settings (dashboard → Settings → Plugins → Jellyfin)

| Setting | Default | Notes |
|---|---|---|
| Manage the server | on | Off = don't touch docker; just point the tab at "External server URL". |
| HTTP port | `8096` | LAN port for the Jellyfin UI (once set up). |
| Media folders | *(empty)* | Semicolon-separated host folders (movies, shows), mounted **read-only** at `/media/<name>` once set up. |
| Mount the music library | on | Exposes the Domovoi music folder at `/media/music`, read-only, once set up. |
| Jellyfin API key | *(empty)* | Optional — enables movie/show counts on the Jellyfin tab (create in Jellyfin: Dashboard → API Keys). |
| Send the API key over plain http | off | Only for an external `http://` server on another machine; off keeps the key here. |
| Docker image | *(empty)* | Advanced. Empty = the image this plugin version pins by digest; an install that created its container with an earlier version keeps that image. |
| Container name / Memory limit | `domovoi-jellyfin` / `4g` | Advanced. The name must be a Docker name and not one of Domovoi's own containers. |

Container-shape changes (port, image, folders) apply within one
watchdog tick (~60 s): the container is **recreated losslessly** —
Jellyfin's own state lives in the `domovoi-jellyfin-config` /
`domovoi-jellyfin-cache` Docker volumes and survives.

## How it behaves

* `--restart unless-stopped`: the server survives host reboots, but a
  deliberate stop (the Jellyfin tab, `docker stop`) sticks — the
  watchdog tracks *desired state* and won't fight you.
* Media folders are mounted read-only. Jellyfin can never write into
  your library.
* The container runs with no new privileges, a short capability list, a
  memory cap (the **Memory limit** setting) and a process cap.
* Status flow: `missing` ("not set up") `→ starting → online`, with
  `offline` (container up, server not answering), `stopped`, and `error`
  (reconcile failure — the Jellyfin tab shows a plain reason such as "the
  port is already in use" or "a media folder couldn't be mounted"; the
  status read is open to anyone who can open the dashboard, so Docker's
  own message, which names folders, goes to the core's log instead).
* **Disabling leaves the container running** — someone may be
  mid-movie.
* **Uninstalling stops the server (and purge removes its data) from
  Domovoi 1.5.0** (plugin 1.1.2 or later), whether the plugin is enabled
  or disabled. Only a container carrying the plugin's label
  (`org.domovoi.plugin=jellyfin`) is touched. With **keep** it is stopped
  and removed and its volumes (`domovoi-jellyfin-config`,
  `domovoi-jellyfin-cache`: Jellyfin's settings, accounts and library
  database) stay, so a reinstall picks Jellyfin up as it was. With
  **purge** those volumes and the plugin's own network are deleted too.
  Your media folders are never touched.
* **On older Domovoi, uninstall leaves the server running as before**, and
  so does an uninstall whose cleanup failed (Docker not running, say: the
  uninstall still completes and says so). Remove it by hand:
  `docker rm -f domovoi-jellyfin` and, if you also want Jellyfin's data
  gone, `docker volume rm domovoi-jellyfin-config domovoi-jellyfin-cache`.

## Docker names: one machine, more than one house

From 1.2.0, on a Domovoi core with SDK 1.27 (Domovoi 1.6.0) or later, the
container is this house's own: `<Container name>-<house suffix>`
(`domovoi-jellyfin-1a2b3c4d`), with its volumes and network named after it
(`...-config`, `...-cache`, `...-net`), all labelled
`org.domovoi.house=<suffix>`. A second Domovoi on the same machine runs its
own Jellyfin, and uninstalling it removes only its own container, volumes
and network (before, an uninstall removed every container carrying the
plugin's label, the other house's too). On an older Domovoi an uninstall
still removes the labelled containers it finds, but never one that carries a
house label: an older Domovoi doesn't write one, so it is another house's.

**An existing Jellyfin is kept exactly as it is.** Before its first start
on such a core the plugin looks once at the container under the setting's
name (`domovoi-jellyfin`). When it is this house's (it carries the plugin's
label, and this house's own record says it created it there, on the port
it publishes), that name, its volumes and its network are kept for good:
nothing is renamed or recreated. Otherwise (nothing there, or another
house's) this house's Jellyfin gets the new names. A Jellyfin whose
container was already removed by an uninstall that kept its data, before
this version, is not taken over: the new one starts fresh, and the old
volumes stay until removed by hand.

**A kept Jellyfin is claimed in Docker (1.2.1).** The plugin's own record
and the core's adoption note can be the same in two houses (a house restored
from another's backup carries both), so neither proves whose Jellyfin it is.
Docker can: the house that keeps the container also makes a small labelled
volume next to it (`domovoi-jellyfin-claim`) carrying its house label. Before
the plugin stops, removes, replaces or recreates a kept container, its volumes
or its network, it checks that the claim is this house's. If it is another
house's, nothing is changed and the Jellyfin tab says the container belongs to
another Domovoi house (change the Container name setting to run this house's
own). A house that kept its Jellyfin under 1.2.0 makes the claim the first
time it acts. The claim is for the set it was made for, so changing the
Container name later never frees the old set for another house's uninstall.
Uninstalling with "delete data" removes this house's claims last; a keep
leaves the claim with the kept volumes. Known limits: `docker volume prune -a`
removes an unused claim volume (the next house to act makes it again), and two
houses that both kept the set under 1.2.0 are settled by whichever acts first. The claim records which house acted first, not which house made the set: while the original house hasn't claimed it yet (it still runs an older Domovoi or an older version of this plugin), a copy restored from its backup that runs this version first takes the set.

Until the core knows the house's identity (its database not answering at
boot), or while Docker doesn't answer, Jellyfin is not started, stopped or
removed, and the Jellyfin tab says it is waiting. On an older core the old
names stay, as before.

## Watched by the container guard

From 1.1.0, on a Domovoi core with SDK 1.5 or later, the core's container
guard watches `domovoi-jellyfin` (this house's name for it from SDK 1.27;
the manifest's `[[containers]]`, and
`guard.py` for its live name, image and state): if it goes missing, stops
or keeps restarting the dashboard and paired phones are told; if it runs
a different image than the one the plugin created it with, or with
privileged/host settings, that is treated as tampering. A recreate after
a settings change, a deliberate stop and **Manage the server** off never
alert. From 1.1.1 a fresh install runs an image pinned by digest, so the
guard checks the exact image; an install that kept `jellyfin/jellyfin:latest`
from an earlier version is checked by repository and tag, and you can put
a digest in the **Docker image** setting to have it checked too. Before
an admin sets the server up, no container is expected. On an older core
nothing is watched and the plugin works as before.

## Already run a Jellyfin?

Turn **Manage the server** off and set **External server URL** (e.g.
`http://192.168.1.20:8096`). The Jellyfin tab, status probe, and voice
status all point there; start/stop are disabled (Domovoi doesn't manage
that server).

If that URL is plain `http` to another machine, the API key is not sent
(plain `http` would carry it readable across your network) and the
Jellyfin tab says so; library counts stay off unless you turn on **Send
the API key over plain http**. Use `https`, or a server on this machine.

## Who may call what

The Jellyfin tab's status read (`GET /api/plugins/jellyfin/overview`, and the
core's `GET /v1/plugins/jellyfin/state`) is open. Its refresh button
(`POST /api/plugins/jellyfin/probe`, and the core's
`POST /v1/plugins/jellyfin/probe`) is a household action: it takes the
household token every paired browser and phone sends (`X-Device-Token`)
or an admin session, on both hops, and a caller with no credential gets
`401` (a probe runs the docker CLI and an outbound status request); a
burst of refreshes runs one probe. On the dashboard, setting up, starting,
stopping and recreating the server, and creating Jellyfin's admin account
(`POST /api/plugins/jellyfin/server/setup`), need an admin session.
Voice and typed chat never start or stop the server: asked to, they
answer that an admin can do it from the Jellyfin tab. "Is the video server
running" works for everyone.

## Licence

MIT. See [LICENSE](LICENSE).

The plugin bundles no Jellyfin software. Docker pulls the Jellyfin server
image (`jellyfin/jellyfin`, GPL-2.0) when an admin sets the server up, and
runs it as a separate container; the plugin talks to it over HTTP.

## Security

Found a security problem? Please don't open a public issue. Report it
privately as described in [SECURITY.md](SECURITY.md).

## Development

```bash
# from a Domovoi dev checkout's parent directory
domovoi plugin dev ./domovoi-plugin-jellyfin   # register in place
python -m domovoi.main                          # restart core to load

pytest          # unit tier runs anywhere; DB tier needs the dev Postgres
domovoi plugin pack .                           # installable zip
```

The suite covers the provisioner convergence matrix (create / start /
recreate-on-drift / stop, docker mocked), probe classification, the
handler's fast-path anchoring (including phrasings it must *not* claim),
the row/NOTIFY discipline, the web surface, and a full loader
round-trip with the real contract checks.
