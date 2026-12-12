# Changelog

Newest first. Earlier versions are described in the git history.

## 1.2.1

- A Jellyfin kept under its old name is now claimed in Docker. When you
  upgrade to 1.6.0 or later, an existing Jellyfin is kept as it is, as
  before; the plugin now also makes a small labelled volume next to it
  (`domovoi-jellyfin-claim`) that says which Domovoi house kept it. Before
  the plugin stops, removes, replaces or recreates that container, its
  volumes or its network, it checks the claim. If the claim is another
  house's (two houses on one machine can look identical after one is
  restored from the other's backup), nothing is changed and the Jellyfin tab
  says the container belongs to another Domovoi house and how to run this
  house's own. A house that kept its Jellyfin under 1.2.0 makes the claim
  the first time it acts. The claim belongs to the set it was made for, so
  changing the Container name afterwards (as the message suggests) never
  frees the old set: uninstalling still leaves it alone while another house
  holds its claim, and says so. Uninstalling with "delete data" removes this
  house's claims last (a keep leaves the volumes, so it leaves the claim).
- On an older Domovoi (before 1.6.0), uninstalling never removes a
  container, volume or network that carries a house label, since that is
  another house's.
- When Docker doesn't answer, nothing is guessed any more. A failed look at
  the container is not read as "no container" (before, the running server
  could be removed and made again), and labels are never left off a new
  container, network or volume.
- When this house's new Jellyfin can't start because an older container
  under the old name still holds the port, the Jellyfin tab now says so
  and gives the two ways out: remove that container by hand if it is this
  house's, or change the port.
- A Container name longer than 104 characters is refused with a plain
  message at the setting (names made from it, with the house suffix and
  "-config", "-cache" or "-claim", would exceed Docker's limit and stop an
  uninstall from finishing).
- Uninstall reads each container's labels from Docker's JSON rather than
  from comma-separated text.
- Uninstalling removes only this house's container, volumes and network on
  Domovoi 1.6.0 and later; on older Domovoi it never touches another
  house's.

## 1.2.0

- The plugin is now public at https://github.com/coders-farm-official/domovoi-plugin-jellyfin,
  with a security policy (SECURITY.md) and a licence note: the Jellyfin
  server image (GPL-2.0) is pulled at runtime, never bundled.
- On Domovoi 1.6.0 and later (SDK 1.27), the Jellyfin container, its
  volumes and its network get this house's own names
  (`domovoi-jellyfin-<house suffix>`) and label, so a second Domovoi on the
  same machine runs its own Jellyfin.
- Uninstalling removes only this house's container, volumes and network
  on Domovoi 1.6.0 and later; on older Domovoi it never touches another
  house's. Before, it removed every container carrying the plugin's label,
  another house's on the same machine too.
- An existing Jellyfin is kept exactly as it is: when the container under
  the old name is this house's (the plugin's label, and this house's own
  record of creating it on that port), its name is kept for good and it is
  not recreated. A container that isn't this house's is left alone.
- While the house's identity isn't known yet, or Docker doesn't answer,
  Jellyfin waits: nothing is started, stopped or removed until it can tell.
- Known limits. A Jellyfin whose containers were already removed by an
  uninstall that kept its data, before this version, is not taken over
  on reinstall: it starts as a fresh Jellyfin (your media folders are untouched), and the old `-config`/`-cache` volumes stay until removed by
  hand. A house restored from another house's backup carries the same
  record of the container, so under 1.2.0 both could take over one existing
  set; from 1.2.1 the claim volume in Docker decides: the house that holds
  it keeps the set, the other house's Jellyfin is left alone and the admin
  is told (the other house runs its own under a new Container name).
  Two houses that both kept the set under 1.2.0 are settled by whichever
  acts first. `docker volume prune -a` removes an unused claim volume; the
  next house to act makes it again. The claim records which house acted first, not which house made the set: while the original house hasn't claimed it yet (it still runs an older Domovoi or an older version of this plugin), a copy restored from its backup that runs this version first takes the set.
- Older Domovoi versions keep the old names, as before.

## 1.1.3

- Number settings now have limits on Domovoi 1.5.1 and later, which
  refuses a save outside them, so no interval or timeout can be set to
  0 and keep a worker busy without a pause. Watchdog interval 5-3600 seconds, probe timeout 0.5-60 seconds and
  start wait 5-1800 seconds.
  Older Domovoi versions load the plugin as before.

