-- V001: the jellyfin plugin's schema (runs with search_path = plugin_jellyfin, public).
--
-- One singleton row: the household's Jellyfin server registration and its
-- last-observed state. Three groups of columns:
--   * applied container shape (what the provisioner last created) — compared
--     against live settings to detect drift;
--   * intent (desired_state) — so a deliberate stop sticks and the watchdog
--     doesn't helpfully restart it;
--   * observation (status, identity, counts) — refreshed by the probe.
--
-- No foreign keys into core tables (rule §6.3); no cross-schema anything.
-- desired_state is a closed plugin-owned set -> CHECK. status is an open,
-- already-churning vocabulary (online/starting/offline/stopped/missing/
-- error/unknown) -> app-validated, no CHECK.

CREATE TABLE jellyfin_server (
    id               SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),

    -- applied container shape (written by reconcile)
    managed          BOOLEAN     NOT NULL DEFAULT TRUE,
    container_name   TEXT        NOT NULL DEFAULT 'domovoi-jellyfin',
    image_tag        TEXT        NOT NULL DEFAULT 'jellyfin/jellyfin:latest',
    http_port        INTEGER     NOT NULL DEFAULT 8096,
    external_url     TEXT,
    mounts_signature TEXT,

    -- intent
    desired_state    TEXT        NOT NULL DEFAULT 'running'
                     CHECK (desired_state IN ('running', 'stopped')),

    -- observation
    status           TEXT        NOT NULL DEFAULT 'unknown',
    container_state  TEXT,
    server_name      TEXT,
    version          TEXT,
    server_id        TEXT,
    setup_complete   BOOLEAN,
    movie_count      INTEGER,
    series_count     INTEGER,
    episode_count    INTEGER,
    last_error       TEXT,
    last_checked_at  TIMESTAMPTZ,
    last_online_at   TIMESTAMPTZ,

    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
