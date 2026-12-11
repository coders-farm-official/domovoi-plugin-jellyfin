/* Jellyfin page — the jellyfin plugin's dashboard page, route #jellyfin.
 * (Not #videos: the core dashboard owns that route and resolves core
 * routes before plugin pages, so a plugin page there never renders —
 * F-P002.)
 *
 * Loaded by the app bootstrap per the plugin manifest ([web].scripts),
 * wrapped in an IIFE and Babel-compiled. The page is exported ONLY
 * through the namespaced window registry at the bottom
 * (window.DomovoiPlugins.jellyfin.pages.JellyfinPage) — never a bare
 * window global.
 *
 * Data sources (all under the plugin's own API prefix):
 *   * GET  /api/plugins/jellyfin/overview          — row + core liveness
 *   * POST /api/plugins/jellyfin/server/start|stop|recreate  (admin)
 *   * POST /api/plugins/jellyfin/server/setup      — create Jellyfin's
 *     admin account (admin; the core does it over loopback)
 *   * POST /api/plugins/jellyfin/probe             — immediate re-check
 *
 * First-time setup: until the server has its admin account the container
 * is reachable from the Domovoi server only, with no media mounted, so
 * this page creates that account (SetupCard) instead of linking to
 * Jellyfin's own wizard on the network.
 *   * /ws/state · `jellyfin.server.changed`        — live refetch nudge
 *
 * The "Open Jellyfin" link is built in the BROWSER from
 * window.location.hostname + the server's port: the dashboard is
 * reached over the LAN, so a server-composed 127.0.0.1 URL would be
 * wrong for every device except the Domovoi server itself.
 *
 * Core-bundle globals used (loaded before any plugin script): React,
 * Card, Button, Icon, Pill, Stat, Empty, PageHeader, useToast,
 * apiPost, useApiObject.
 */

const JELLYFIN_API = '/api/plugins/jellyfin';

/* status → pill tone. Lowercase chrome per the design system. */
const STATUS_TONE = {
  online:   { tone: 'ok',   live: true,  label: 'online' },
  starting: { tone: 'warn', live: true,  label: 'starting' },
  stopped:  { tone: 'idle', live: false, label: 'stopped' },
  offline:  { tone: 'err',  live: false, label: 'offline' },
  error:    { tone: 'err',  live: false, label: 'error' },
  missing:  { tone: 'warn', live: false, label: 'not set up' },
  unknown:  { tone: 'idle', live: false, label: 'unknown' },
};

const statusMeta = (s) => STATUS_TONE[s] || STATUS_TONE.unknown;

/* Only a web address becomes a link. */
const isWebUrl = (url) => /^https?:\/\//i.test(url || '');

/* The managed server has its admin account (its own wizard said so). */
const isSetUp = (server) => !!server && server.setup_complete === true;

/* Browser-side Jellyfin URL (see header comment). Nothing to open on the
 * network until the managed server is set up. */
const jellyfinUrl = (server) => {
  if (!server) return null;
  if (!server.managed) return isWebUrl(server.external_url) ? server.external_url : null;
  if (!isSetUp(server)) return null;
  if (server.http_port) {
    return `${window.location.protocol}//${window.location.hostname}:${server.http_port}/`;
  }
  return null;
};

/* ---- Status card ------------------------------------------------ */
const ServerCard = ({ server, overview, busy, onAction }) => {
  const meta = statusMeta(server.status);
  const url = jellyfinUrl(server);
  const canOpen = !!url && server.status !== 'stopped' && server.status !== 'missing';

  return (
    <Card>
      <div style={{ padding: 16, display: 'flex', flexDirection: 'column', gap: 12 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <Pill tone={meta.tone} live={meta.live}>{meta.label}</Pill>
          <div style={{ fontSize: 15, fontWeight: 600 }}>
            {server.server_name || 'Jellyfin'}
          </div>
          {server.version && (
            <span className="mono" style={{ fontSize: 11, color: 'var(--fg-faint)' }}>
              v{server.version}
            </span>
          )}
          <span className="mono" style={{ marginLeft: 'auto', fontSize: 11, color: 'var(--fg-faint)' }}>
            {server.managed
              ? `container ${server.container_name} · port ${server.http_port}`
              : (server.external_url || 'external server')}
          </span>
        </div>

        {server.status === 'error' && server.last_error && (
          <div className="mono" style={{ fontSize: 11, color: 'var(--err)' }}>
            {server.last_error}
          </div>
        )}
        {server.status === 'offline' && (
          <div style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
            the container reports {server.container_state || 'unknown'} but the
            server isn't answering — try refresh, then recreate
          </div>
        )}

        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          {canOpen && (
            <a href={url} target="_blank" rel="noreferrer" style={{ textDecoration: 'none' }}>
              <Button variant="primary" icon="external-link">Open Jellyfin</Button>
            </a>
          )}
          {server.managed && server.status !== 'online' && server.status !== 'starting'
            && (isSetUp(server) || server.setup_requested) && (
            <Button icon="play" disabled={busy} onClick={() => onAction('start')}>
              start
            </Button>
          )}
          {server.managed && (server.status === 'online' || server.status === 'starting') && (
            <Button icon="square" disabled={busy} onClick={() => onAction('stop')}>
              stop
            </Button>
          )}
          {server.managed && (
            <Button icon="rotate-cw" disabled={busy} onClick={() => onAction('recreate')}>
              recreate container
            </Button>
          )}
        </div>

        {(overview.warnings || []).map((w, i) => (
          <div key={i} style={{ fontSize: 12, color: 'var(--warn)' }}>{w}</div>
        ))}

        {server.managed && overview.docker_available === false && (
          <div style={{ fontSize: 12, color: 'var(--warn)' }}>
            docker not found on the Domovoi server — install Docker Desktop, or
            turn off "Manage the server" in Settings and point at an external URL
          </div>
        )}
      </div>
    </Card>
  );
};

/* ---- First-time setup -------------------------------------------- */
const fieldStyle = {
  fontSize: 13, padding: '6px 8px', borderRadius: 6,
  border: '1px solid var(--border)', background: 'var(--bg)', color: 'var(--fg)',
};

const SetupCard = ({ server, busy, onAction, onCreated, fire }) => {
  const [username, setUsername] = React.useState('');
  const [password, setPassword] = React.useState('');
  const [again, setAgain] = React.useState('');
  const [saving, setSaving] = React.useState(false);
  if (!server.managed || isSetUp(server)) return null;

  const ready = server.status === 'online' && server.setup_complete === false;
  const mismatch = again.length > 0 && again !== password;
  const tooShort = password.length > 0 && password.trim().length < 8;

  const create = async (ev) => {
    ev.preventDefault();
    if (!username.trim() || password.trim().length < 8 || mismatch) return;
    setSaving(true);
    try {
      await apiPost(`${JELLYFIN_API}/server/setup`, { username: username.trim(), password });
      setPassword(''); setAgain('');
      fire('admin account created — the server opens to your network in a moment');
      onCreated();
    } catch (e) {
      fire(`setup failed: ${typeof apiErrorText === 'function' ? apiErrorText(e) : e.message}`);
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card>
      <div style={{ padding: '12px 16px', display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
          <Icon name="sparkles" size={16}/>
          <div style={{ fontSize: 13, fontWeight: 600 }}>Set up the video server</div>
        </div>
        <div style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
          A new Jellyfin has no account yet, and whoever creates the first one
          becomes its administrator. So until you create that account here, the
          server can be reached from the Domovoi server only (not from other
          devices on your network), and your media folders aren't added yet.
          Create the account soon after it starts.
        </div>
        {ready ? (
          <form onSubmit={create} style={{ display: 'flex', flexDirection: 'column', gap: 8, maxWidth: 360 }}>
            <input style={fieldStyle} placeholder="Jellyfin admin user name" autoComplete="username" maxLength={64}
                   value={username} onChange={(e) => setUsername(e.target.value)}/>
            <input style={fieldStyle} type="password" placeholder="password (8 characters or more)"
                   autoComplete="new-password" maxLength={256}
                   value={password} onChange={(e) => setPassword(e.target.value)}/>
            <input style={fieldStyle} type="password" placeholder="password again" autoComplete="new-password" maxLength={256}
                   value={again} onChange={(e) => setAgain(e.target.value)}/>
            {tooShort && (
              <div style={{ fontSize: 12, color: 'var(--err)' }}>use 8 characters or more</div>
            )}
            {mismatch && (
              <div style={{ fontSize: 12, color: 'var(--err)' }}>the passwords don't match</div>
            )}
            <div>
              <Button type="submit" variant="primary" icon="user-plus"
                      disabled={saving || !username.trim() || password.trim().length < 8 || again !== password}>
                create admin account
              </Button>
            </div>
            <div style={{ fontSize: 11, color: 'var(--fg-faint)' }}>
              Domovoi passes these to Jellyfin and doesn't keep them. You sign in
              to Jellyfin with them.
            </div>
          </form>
        ) : server.setup_requested ? (
          <div style={{ fontSize: 12, color: 'var(--fg-muted)' }}>
            getting the server ready on this machine — the first start downloads
            it and can take a few minutes; this page updates when it's ready
          </div>
        ) : (
          <div>
            <Button variant="primary" icon="play" disabled={busy} onClick={() => onAction('start')}>
              set up
            </Button>
          </div>
        )}
      </div>
    </Card>
  );
};

/* ---- Library counts ---------------------------------------------- */
const LibraryStats = ({ server }) => {
  if (server.managed && !isSetUp(server)) return null;
  const hasCounts =
    server.movie_count != null || server.series_count != null;
  if (!hasCounts) {
    if (server.status !== 'online') return null;
    return (
      <Card>
        <div style={{ padding: 16, fontSize: 12, color: 'var(--fg-muted)' }}>
          library counts need a Jellyfin API key — create one in Jellyfin
          (Dashboard → API Keys), then paste it into Settings → Plugins →
          Jellyfin
        </div>
      </Card>
    );
  }
  return (
    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 16 }}>
      <Stat label="movies" value={server.movie_count ?? '–'}/>
      <Stat label="shows" value={server.series_count ?? '–'}/>
      <Stat label="episodes" value={server.episode_count ?? '–'}/>
    </div>
  );
};

/* ---- How it works ------------------------------------------------ */
const HowItWorks = ({ server }) => (
  <Card title="how this works">
    <div style={{ padding: '4px 16px 14px', fontSize: 12, color: 'var(--fg-muted)',
                  display: 'flex', flexDirection: 'column', gap: 6 }}>
      <div>
        · media folders come from Settings → Plugins → Jellyfin ("Media
        folders") and are mounted read-only into the container
      </div>
      <div>
        · inside Jellyfin, add each folder as a library (Dashboard →
        Libraries) — they appear under <span className="mono">/media</span>
      </div>
      <div>
        · watch from any device on your Wi-Fi: this page's Open button, or
        the Jellyfin app on a TV / phone pointed at the same address
      </div>
      <div>
        · ask out loud "is the video server running"; starting and
        stopping the server is done here, by an admin
      </div>
    </div>
  </Card>
);

/* ---- Page --------------------------------------------------------- */
const JellyfinPage = () => {
  const [fire, toastNode] = useToast();
  const [busy, setBusy] = React.useState(false);

  const { data: overview, loading, refresh } = useApiObject(
    `${JELLYFIN_API}/overview`,
    { eventTypes: ['jellyfin.server.changed'] },
  );

  const onAction = async (action) => {
    setBusy(true);
    try {
      await apiPost(`${JELLYFIN_API}/server/${action}`);
      fire(
        action === 'start' ? 'starting the video server'
        : action === 'stop' ? 'stopping the video server'
        : 'recreating the container'
      );
      // Nudge an immediate re-observe so the pill flips without waiting
      // for the watchdog tick.
      setTimeout(async () => {
        try { await apiPost(`${JELLYFIN_API}/probe`); await refresh(); } catch {}
      }, 1500);
    } catch (e) {
      fire(`${action} failed: ${e.message}`);
    } finally {
      setBusy(false);
    }
  };

  const onRefresh = async () => {
    try {
      await apiPost(`${JELLYFIN_API}/probe`);
      await refresh();
      fire('status refreshed');
    } catch (e) {
      fire(`refresh failed: ${e.message}`);
    }
  };

  const server = overview?.server || null;
  const meta = server ? statusMeta(server.status) : null;

  return (
    <div className="page">
      <PageHeader
        title="Jellyfin"
        sub={server
          ? `jellyfin media server · ${server.managed ? 'managed by domovoi' : 'external'} · ${meta.label}`
          : 'jellyfin media server'}
        actions={<Button icon="refresh-cw" onClick={onRefresh}>refresh</Button>}
      />

      {overview && overview.core_online === false && (
        <Card>
          <div style={{ padding: '10px 16px', fontSize: 12, color: 'var(--warn)' }}>
            core service unreachable — showing the last known state
          </div>
        </Card>
      )}

      {loading && !overview ? (
        <div style={{ padding: 28, textAlign: 'center', fontSize: 12, color: 'var(--fg-muted)' }}>
          loading…
        </div>
      ) : !server ? (
        <Card>
          <Empty
            title="no video server yet"
            sub="the plugin is provisioning — this page updates live"
          />
        </Card>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          <SetupCard server={server} busy={busy} onAction={onAction} fire={fire}
                     onCreated={() => refresh()}/>
          <ServerCard server={server} overview={overview} busy={busy} onAction={onAction}/>
          <LibraryStats server={server}/>
          <HowItWorks server={server}/>
        </div>
      )}

      {toastNode}
    </div>
  );
};

/* Namespaced window registry — the only global export. */
window.DomovoiPlugins = window.DomovoiPlugins || {};
window.DomovoiPlugins.jellyfin = window.DomovoiPlugins.jellyfin || {};
window.DomovoiPlugins.jellyfin.pages = Object.assign(
  {}, window.DomovoiPlugins.jellyfin.pages, { JellyfinPage },
);
