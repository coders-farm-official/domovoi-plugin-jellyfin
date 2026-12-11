# Changelog

Newest first. Earlier versions are described in the git history.

## 1.2.0

- The plugin is now public at https://github.com/coders-farm-official/domovoi-plugin-jellyfin,
  with a security policy (SECURITY.md) and a licence note: the Jellyfin
  server image (GPL-2.0) is pulled at runtime, never bundled.
- On Domovoi 1.6.0 and later (SDK 1.27), the Jellyfin container, its
  volumes and its network get this house's own names
  (`domovoi-jellyfin-<house suffix>`) and label, so a second Domovoi on the
  same machine runs its own Jellyfin.
- Uninstalling removes only this house's container, volumes and network.
  Before, it removed every container carrying the plugin's label, another
  house's on the same machine too.
- An existing Jellyfin is kept exactly as it is: when the container under
  the old name is this house's (the plugin's label, and this house's own
  record of creating it on that port), its name is kept for good and it is
  not recreated. A container that isn't this house's is left alone.
- While the house's identity isn't known yet, or Docker doesn't answer,
  Jellyfin waits: nothing is started, stopped or removed until it can tell.
- Known limits. A Jellyfin whose containers were already removed by an
  uninstall that kept its data, before this version, is not taken over
  on reinstall: it starts as a fresh Jellyfin (your media folders are untouched), and the old `-config`/`-cache` volumes stay until removed by
  hand. Two Domovoi houses running as the same user on one Docker
  share the folders this check looks at, so both could take over one
  existing set; separate WSL distros (the Windows installer) are not
  affected.
- Older Domovoi versions keep the old names, as before.

## 1.1.3

- Number settings now have limits on Domovoi 1.5.1 and later, which
  refuses a save outside them, so no interval or timeout can be set to
  0 and keep a worker busy without a pause. Watchdog interval 5-3600 seconds, probe timeout 0.5-60 seconds and
  start wait 5-1800 seconds.
  Older Domovoi versions load the plugin as before.

