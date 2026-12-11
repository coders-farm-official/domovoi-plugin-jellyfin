-- V002: first-run setup waits for an admin (runs with search_path = plugin_jellyfin, public).
--
-- A new Jellyfin has no account: whoever opens its setup wizard first
-- becomes its administrator. From 1.1.1 a fresh install creates no
-- container until an admin sets the server up on the Jellyfin tab, and the
-- container stays on 127.0.0.1 with no media until the server says its
-- wizard is finished. setup_requested records that an admin asked.
--
-- An install that already created its container is marked as asked, so it
-- keeps running after the upgrade. (Not setup_complete: in external mode
-- that flag described somebody else's server.)

ALTER TABLE jellyfin_server
    ADD COLUMN setup_requested BOOLEAN NOT NULL DEFAULT FALSE;

UPDATE jellyfin_server
   SET setup_requested = TRUE
 WHERE mounts_signature IS NOT NULL;
