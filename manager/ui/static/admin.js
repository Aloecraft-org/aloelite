// ./manager/static/admin.js
// License: Apache-2.0
//
// The Alpine component behind templates/admin.html. Extracted from an
// inline <script> in that template: it carried no Jinja, so it moves out
// verbatim and the template stays markup. Plain script, no build step --
// see the vendoring note in admin.html's <head>.

// Kept outside the component, where Alpine does not wrap them in proxies:
// FormData takes a File only as itself, and a wake lock's release() needs
// its own object.
const uploadFiles = new Map();  // a tray row's id -> the File objects it sends
let uploadWake = null;          // the screen wake lock while an upload runs

function app() {
  return {
    apiBase: '',   // empty = same origin; set to 'http://localhost:8080' for cross-origin dev
    fss: [],       // drives (the API's "filesystems"), each with .volumes
    log: [],
    loading: false,
    apiOk: false,

    // Where the page is, which the tree and the breadcrumb both follow:
    // every drive ('all'), inside one drive, or inside one volume (`scope`).
    // driveId is the drive looked into; an open volume (expVol) sets it to
    // its own drive, so closing the volume lands in that drive.
    driveId: '',
    // the open volume's top-level folders, which the tree lists; _treeFor
    // is the volume they were read from
    treeDirs: [], _treeFor: '',
    // This person's pinned and recent items (GET /shortcuts), and which of
    // the two lists in the rail is unfolded, remembered per browser.
    pinned: [], recent: [],
    railOpen: { pinned: true, recent: true },
    // The two lists, in the order the rail shows them. A list is an entry
    // here and a key the server answers with.
    _SHORTCUT_GROUPS: [
      { key: 'pinned', label: 'Pinned', icon: '📌' },
      { key: 'recent', label: 'Recent', icon: '🕔' },
    ],
    // a file to open once its folder has loaded: {vol, dir, name, shortcut}
    _openAfterLoad: null,
    // A warning of the host's start (GET /health) in the words of a Mount
    // dialog, by the warning's name. One not listed shows under its name.
    _MOUNT_NOTES: {
      'allow_other permitted': { label: 'Other users', value: 'May not see the mount' },
    },

    // The status bar at the foot of the rail: the drive manager's running
    // state (GET /health/status), asked again every _STATUS_EVERY ms. null
    // until it has answered. statusDown is since when it has not answered;
    // statusRestarted, that it answered with another start than the one
    // this page was loaded from, so the page is older than what serves it.
    status: null, statusOpen: false, statusDown: null, statusRestarted: false,
    _statusStarted: null, _statusTimer: null,
    _STATUS_EVERY: 15000,
    // What a row says for a switch of the host's.
    _STATUS_ON: { true: { value: 'On', cls: 'on' }, false: { value: 'Off', cls: 'off' } },
    // How the address row describes the connection, by GET /health/status's
    // address.tls; without TLS it is `local` that decides.
    _STATUS_TLS: { 'certificate': 'HTTPS', 'self-signed': 'HTTPS, self-signed' },

    // The New drive dialog: the drive's name and the volumes it starts
    // with, each {key, name, enc, pin, pin2}.
    ndName: '', ndVols: [], ndChunk: 0, ndAdv: false, ndErr: '', ndBusy: false,
    _ndKey: 0,
    // The name a drive's first volume is offered under.
    _FIRST_VOLUME: 'main',
    // the Mount dialog of a drive: which drive, and the directory's name
    dmTarget: null, dmName: '', dmErr: '', dmBusy: false,

    newName: '', newEnc: false, newPin: '', newPin2: '', newFsId: '',
    // the chunk size chosen for a new volume, in bytes; 0 until the dialog
    // opens, and then the host's usual one
    newChunk: 0,
    createErr: '', creating: false,
    // The sizes the New volume dialog offers, of which the host's range
    // (GET /policy) keeps some. The host's usual size is always among them.
    _CHUNK_SIZES: [4096, 16384, 65536, 262144, 1048576, 4194304, 16777216, 67108864, 268435456],

    // A volume's Info card. infoVol is the volume it is about and info what
    // the server says of it (GET /volumes/<id>/info), or null while that is
    // on its way. The four below it are the form: 'all' | 'n' for earlier
    // versions, 'all' | 'n' | 'none' for a deleted file, each with its count.
    infoVol: null, info: null, infoErr: '', infoBusy: false,
    infoVerMode: 'all', infoVerN: 1, infoDelMode: 'n', infoDelN: 1,
    infoFreeAsk: false, infoFreed: '',
    infoPinOpen: false, infoPinCur: '', infoPinNew: '', infoPinNew2: '', infoPinErr: '',
    // the Info card's WebDAV setting as its control spells it: drive, on, off
    infoDavMode: 'drive',
    // What the S3 frontend says of itself (GET /s3), asked each time an Info
    // card opens; null until then, and {enabled: false} on a host without it.
    s3: null,
    // Why a volume is not served as a bucket, as the card words the server's
    // `reason` (manager/s3.py: NOT_SERVED).
    _S3_NOT_SERVED: {
      reserved: 'Name reserved by the drive manager',
      shadowed: 'Name taken by an earlier volume',
      scope: 'Outside the access key scope',
      host_mount: 'Mounted on the host',
      locked: 'Encrypted, not attached',
    },

    mountTarget: null,
    mountPin: '', mountPath: '', mountErr: '', mounting: false,

    // The PIN prompt lives in the page, where the files will be: expNeedPin
    // says the open volume (expVol) is waiting for its PIN.
    attachPin: '', attachErr: '', attaching: false,

    delTarget: null,

    expVol: null, expPath: '/', expEntries: [], expErr: '', expBusy: false,
    expNeedPin: false,
    expDropHover: false,
    // selection: entry names in the open folder. Exactly one selected entry
    // is what the details column shows.
    expSel: [],
    // 'list' | 'grid', remembered per browser
    expView: 'list',
    // grid/details thumbnails for volumes that need the session header:
    // path -> blob: URL ('' while loading or when not worth fetching)
    _thumbs: {},
    _THUMB_CAP: 4 * 1024 * 1024,
    // listing view state: filter text, sort column, sort direction (1 | -1)
    expQuery: '', expSort: 'name', expDir: 1,
    expUploads: [],
    toasts: [],
    pvName: '', pvUrl: '', pvKind: '', pvDoc: '', pvErr: '',
    // the entry being previewed, and whether its media already fell back
    // from streaming to a blob (pvMediaError)
    _pvEntry: null, _pvFellBack: false,
    preflightWarnings: [],
    _reopened: false,
    askTitle: '', askValue: '', askBtn: 'OK', askHint: '', _askResolve: null,
    cfTitle: '', cfBody: '', cfYes: 'OK', cfNo: 'Cancel', cfDanger: false, _cfResolve: null,

    // editor: path is the file's FULL path; dir is where a save uploads to
    edName: '', edDir: '/', edText: '', edLoaded: '', edBusy: false, edErr: '',
    // editor view: 'edit' | 'split' | 'preview' (markdown only), and the
    // Prism language id for the open file ('' = highlighting off)
    edView: 'edit', edLang: '',
    // paste bin: newest-first entries of the volume's /pastes folder
    pbText: '', pbEntries: [], pbBusy: false, pbErr: '',
    // sign-in. usersOn: the host turned it on. me: who this browser is signed
    // in as. needSignIn: it is on and nobody is, so only the sign-in pane shows.
    usersOn: false, me: null, needSignIn: false, _started: false,
    // What the host lets this person do (GET /policy), or null before it
    // has answered. Asked through can() and maxUpload, never read directly.
    policy: null,
    siName: '', siPass: '', siErr: '', siBusy: false,
    // which page fills the main area: 'files' (the explorer), 'users' or
    // 'events'. A page is a name here, a <section> in admin.html, and a place
    // in _applyHash's pattern.
    page: 'files',
    users: [], usersErr: '', usersBusy: false,
    // events: one page of the server's history, newest first. evBefore is
    // the cursor this page was asked with (null: the newest page) and
    // evTrail the cursors of the pages before it, which is how "Newer" goes
    // back without the server counting rows. evNext asks for the next page.
    events: [], evKinds: {}, evKind: '', evVolume: '',
    evBefore: null, evTrail: [], evNext: null, evBusy: false, evErr: '',
    nuName: '', nuPass: '', nuAdmin: false,
    pwName: '', pwOwn: false, pwCur: '', pwNew: '', pwErr: '', pwBusy: false,
    // utility bar (header): which mode its one input is in. A mode is an
    // entry here plus a menu item and an input in admin.html.
    utilMode: 'filter',
    utilModes: {
      filter: { label: 'Filter this folder', icon: '&#128269;' },
      paste: { label: 'Paste bin', icon: '&#128203;' },
    },
    // sketch pad
    skDir: '/', skBusy: false, skErr: '', skBg: 'grid', skSize: 3,
    skColor: '#212529',
    skColors: ['#212529', '#0d6efd', '#dc3545', '#198754', '#fd7e14', '#6f42c1'],
    _pad: null, _padRatio: 1,

    _modal(id) { return bootstrap.Modal.getOrCreateInstance(document.getElementById(id)); },

    // Per-volume session token, held EXPLICITLY (localStorage + header)
    // instead of relying on browser cookie policy, which proved
    // unpredictable (ENCRYPTION.md: the client holds only T).
    _tok(vid) { try { return localStorage.getItem('aloe_t_' + vid); } catch { return null; } },
    _setTok(vid, t) { try { localStorage.setItem('aloe_t_' + vid, t); } catch {} },
    _clearTok(vid) { try { localStorage.removeItem('aloe_t_' + vid); } catch {} },

    // Is the volume usable by THIS client as-is? Plain: mounted is enough.
    // Encrypted: we must hold its session token (server 'attached' covers
    // cookie-jar clients; a stale local token surfaces as 401 -> PIN modal).
    // Styled replacement for window.prompt(): resolves the entered string,
    // or null on cancel/dismiss. Calls are SERIALIZED through a promise
    // chain -- a second ask() while the modal is mid-hide used to overwrite
    // the pending resolver, losing the first caller's flow entirely.
    ask(title, initial = '', btn = 'OK', hint = '') {
      const run = () => new Promise(res => {
        this.askTitle = title; this.askValue = initial; this.askBtn = btn;
        this.askHint = hint;
        this._askResolve = res;
        this._modal('askModal').show();
      });
      this._askChain = (this._askChain || Promise.resolve()).then(run, run);
      return this._askChain;
    },
    // Resolution happens in the hidden.bs.modal listener (init), AFTER the
    // modal has fully hidden -- resolving mid-transition let callers open
    // the next modal against bootstrap's hide animation, which swallowed it.
    askOk() {
      this._askOut = this.askValue.trim() || null;
      this._modal('askModal').hide();
    },
    askCancel() {
      this._askOut = null;
      this._modal('askModal').hide();
    },

    // Styled replacement for window.confirm(), resolving true/false. Shares
    // ask()'s promise chain deliberately: a confirm raised while an ask is
    // mid-hide must QUEUE, not stack -- stacking is what silently ate
    // operations before. Shadowing the global name is intentional, so a stray
    // bare confirm() left in an Alpine expression lands here, not on the OS
    // dialog. Inside these methods it must always be called as this.confirm().
    confirm(title, body = '', yes = 'OK', danger = false, no = 'Cancel') {
      const run = () => new Promise(res => {
        this.cfTitle = title; this.cfBody = body;
        this.cfYes = yes; this.cfNo = no; this.cfDanger = danger;
        this._cfResolve = res;
        this._modal('confirmModal').show();
      });
      this._askChain = (this._askChain || Promise.resolve()).then(run, run);
      return this._askChain;
    },
    cfOk() { this._cfOut = true; this._modal('confirmModal').hide(); },
    cfCancel() { this._cfOut = false; this._modal('confirmModal').hide(); },

    attachedFor(v) {
      if (!v.mounted) return false;
      if (v.frontend === 'fuse' || !v.encrypted) return true;
      return v.attached === true || !!this._tok(v.id);
    },

    async init() {
      document.getElementById('askModal').addEventListener('shown.bs.modal', () => {
        const i = document.querySelector('#askModal input');
        if (i) { i.focus(); if (i.select) i.select(); }
      });
      document.getElementById('askModal').addEventListener('hidden.bs.modal', () => {
        const r = this._askResolve; this._askResolve = null;
        const v = this._askOut ?? null; this._askOut = null;
        if (r) r(v);  // Esc/backdrop dismissal never set _askOut -> null
      });
      // Same handoff for confirm: resolve only once fully hidden, so the
      // caller's next modal does not open against bootstrap's hide animation.
      document.getElementById('confirmModal').addEventListener('hidden.bs.modal', () => {
        const r = this._cfResolve; this._cfResolve = null;
        const v = this._cfOut ?? false; this._cfOut = null;
        if (r) r(v);  // Esc/backdrop dismissal reads as "no"
      });
      // Preview blobs were never revoked; closing by Esc or backdrop also left
      // the last one wired to the <img>/<iframe>. One listener covers every
      // close path.
      document.getElementById('pvModal').addEventListener('hidden.bs.modal', () => {
        if (this.pvUrl.startsWith('blob:')) URL.revokeObjectURL(this.pvUrl);
        // pvDoc holds a whole rendered document, and a media blob can be tens
        // of MB -- clearing both is what actually lets the memory go.
        this.pvUrl = ''; this.pvKind = ''; this.pvDoc = ''; this.pvErr = '';
      });
      // The sketch canvas can only be measured once the modal has finished
      // animating in; see skOpen.
      document.getElementById('skModal').addEventListener('shown.bs.modal',
        () => this._skInit());
      try { this.expView = localStorage.getItem('aloe_view') === 'grid' ? 'grid' : 'list'; } catch {}
      try {
        const open = JSON.parse(localStorage.getItem('aloe_rail') || '{}');
        for (const k of Object.keys(this.railOpen)) if (open[k] === false) this.railOpen[k] = false;
      } catch {}
      try { if (localStorage.getItem('aloe_util') === 'paste') this.utilMode = 'paste'; } catch {}
      try { this.statusOpen = localStorage.getItem('aloe_status') === 'open'; } catch {}
      await this.loadSession();
      if (!this.needSignIn) await this._start();
      this.statusWatch();
    },

    // Everything that needs the API to answer: run at load, and again after
    // a sign-in.
    async _start() {
      await this.loadPolicy();
      await this.refresh();
      if (!this._started) {
        this._started = true;
        // The open folder is in the URL, so reload, back/forward and
        // bookmarks all land where the user was.
        window.addEventListener('hashchange', () => { if (!this.needSignIn) this._applyHash(); });
      }
      this._applyHash();
      if (!this.expVol && this.page === 'files') this._railShowIfPhone();
      try {
        const h = await this.api('GET', '/health');
        if (h.ok) this.preflightWarnings = h.data.warnings || [];
      } catch {}
    },

    // -- status bar ----------------------------------------------------------
    // Started with the page and kept going through a sign-in: a tab left in
    // the background does not ask.
    statusWatch() {
      if (this._statusTimer) return;
      this.loadStatus();
      this._statusTimer = setInterval(
        () => { if (!document.hidden) this.loadStatus(); }, this._STATUS_EVERY);
    },
    async loadStatus() {
      if (this.needSignIn) return;
      let r = null;
      try { r = await this.api('GET', '/health/status'); } catch {}
      if (!r || !r.ok || !r.data) {
        // signed out is not down: the sign-in pane says so
        if (!(r && r.status === 401) && !this.statusDown) this.statusDown = new Date();
        return;
      }
      this.statusDown = null;
      if (this._statusStarted === null) this._statusStarted = r.data.started;
      else if (r.data.started !== this._statusStarted) this.statusRestarted = true;
      this.status = r.data;
    },
    statusToggle() {
      this.statusOpen = !this.statusOpen;
      try { localStorage.setItem('aloe_status', this.statusOpen ? 'open' : ''); } catch {}
    },
    // "main 1a2b3c4" for a drive manager run from a checkout, else ''.
    get statusCheckout() {
      const c = this.status?.checkout;
      return c ? `${c.branch} ${c.commit}` : '';
    },
    // The line that is always there: a dot, a state and what follows it.
    get statusLine() {
      const s = this.status;
      if (this.statusDown) {
        const at = this.statusDown.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
        return { dot: 'down', state: 'Not reachable', parts: ['since ' + at] };
      }
      if (!s) return { dot: '', state: 'Connecting', parts: [] };
      if (this.statusRestarted) {
        // the commit alone: a branch's name can take the whole line
        return { dot: 'warn', state: 'Restarted', parts: [s.checkout?.commit || s.version] };
      }
      return { dot: 'ok', state: 'Running',
               parts: [s.version, s.mounts.on ? 'Mounts on' : 'Mounts off'] };
    },
    // The rows a click opens: {label, value, cls, notes: [{text, cls}]}. A
    // row is an entry here. One the server keeps for an admin (the address,
    // the data folder) is absent for anyone else.
    get statusRows() {
      const s = this.status;
      if (!s) return [];
      const note = (text, cls = '') => ({ text, cls });
      const sw = (label, on, notes = []) => ({ label, ...this._STATUS_ON[!!on], notes });
      const rows = [
        { label: 'Version', value: s.version, cls: '',
          notes: this.statusCheckout ? [note(this.statusCheckout)] : [] },
        sw('Mounts', s.mounts.on, s.mounts.on
          ? [...(s.mounts.dir ? [note(s.mounts.dir, 'mono')] : []),
             // what the host said at its start that bears on a mount
             ...this.mountNotes.map(n => note(`${n.label}: ${n.value}`, 'warn'))]
          // the reason, without the part the row's label already says
          : [note((s.mounts.missing || '').replace(/^.*: /, ''))]),
        sw('WebDAV', s.webdav.on, s.webdav.on ? [note('/dav', 'mono')] : []),
        sw('S3', s.s3.on),
        sw('Sign-in', s.sign_in.on,
          this.me ? [note(this.me.name + (this.me.admin ? ', admin' : ''))] : []),
      ];
      if (s.address) {
        const a = s.address;
        const how = this._STATUS_TLS[a.tls] || (a.local ? 'This computer only' : 'HTTP');
        rows.push({ label: 'Address', value: `${a.host}:${a.port}`, cls: '',
                    notes: [note(how, a.tls || a.local ? '' : 'warn')] });
      }
      if (s.data_dir) {
        rows.push({ label: 'Data folder', value: s.data_dir, cls: 'mono', notes: [] });
      }
      return rows;
    },

    // -- host policy --------------------------------------------------------
    // The server refuses what the host does not allow. The page's part is
    // not to offer it: an entry the policy rules out is hidden, never shown
    // and refused. Asked again after a sign-in, because the answer is for
    // whoever is asking.
    async loadPolicy() {
      try {
        const r = await this.api('GET', '/policy');
        this.policy = r.ok ? r.data : null;
      } catch { this.policy = null; }
    },
    // `what` is a key of GET /policy: create_drive, import_drive,
    // download_drive, volume_settings, webdav, and host_mount (not a
    // setting: whether the host has FUSE). Unknown (no answer yet, or an
    // older server) counts as allowed: the server still has the last word.
    can(what) { return this.policy?.[what]?.allowed !== false; },
    // A volume is made in a drive, so there has to be one.
    get canNewVolume() { return this.fss.length > 0; },
    // The tray's heading: the files on the way, else a plain label over failed rows.
    get uploadHeading() {
      const going = this.expUploads.filter(u => !u.failed)
        .reduce((n, u) => n + (uploadFiles.get(u.id)?.length || 0), 0);
      if (going) return `Uploading ${going} ${going === 1 ? 'file' : 'files'}`;
      return 'Uploads';
    },
    // The largest upload the host takes, in bytes; 0 when it sets no limit.
    get maxUpload() { return this.policy?.max_upload_size || 0; },
    // The largest the host lets a drive grow, in bytes; 0 when it sets no
    // limit. The server holds it: a write the drive has no room for comes
    // back refused, with the reason the page shows.
    get maxDrive() { return this.policy?.max_drive_size || 0; },
    // The chunk size a new volume gets unless another is chosen, and the
    // sizes there are to choose from: the usual ones inside the host's
    // range. With one size, or none known, the dialog does not ask.
    get chunkDefault() { return this.policy?.chunk_size?.default || 0; },
    get chunkSizes() {
      const r = this.policy?.chunk_size;
      if (!r) return [];
      const sizes = new Set(this._CHUNK_SIZES.filter(n => n >= r.min && n <= r.max));
      sizes.add(r.default);
      return [...sizes].sort((a, b) => a - b);
    },
    // True, with a toast, when `file` is more than the host takes at once.
    _tooLarge(file) {
      if (!this.maxUpload || file.size <= this.maxUpload) return false;
      this.toast(`${file.name} is ${this.fmtBytes(file.size)}. This host takes ` +
        `${this.fmtBytes(this.maxUpload)} at most in one upload.`, false);
      return true;
    },

    // -- sign-in ------------------------------------------------------------
    async loadSession() {
      try {
        const r = await this.api('GET', '/session');
        if (r.ok) {
          this.usersOn = !!r.data.users; this.me = r.data.user;
          this.needSignIn = this.usersOn && !this.me;
        }
      } catch { /* refresh() reports an unreachable API */ }
    },

    async signIn() {
      this.siBusy = true; this.siErr = '';
      try {
        const r = await this.api('POST', '/session', { username: this.siName, password: this.siPass });
        if (r.ok) {
          this.me = r.data.user; this.usersOn = true; this.needSignIn = false;
          this.siPass = '';
          await this._start();
          this.loadStatus();
        } else {
          this.siErr = r.data?.error || `Could not sign in (${r.status}).`;
        }
      } catch { this.siErr = 'Could not reach API.'; }
      this.siBusy = false;
    },

    async signOut() {
      try { await this.api('DELETE', '/session'); } catch {}
      this._signedOut();
    },

    // Nobody is signed in any more (signed out here, or the session ended):
    // forget what was on the page and show the sign-in pane.
    _signedOut() {
      if (!this.usersOn) return;
      this.me = null; this.needSignIn = true; this.policy = null;
      this.fss = []; this.users = []; this.events = []; this.page = 'files';
      this.pinned = []; this.recent = []; this.driveId = '';
      this.treeDirs = []; this._treeFor = '';
      this.expVol = null; this.expEntries = []; this.expSel = []; this.expNeedPin = false;
      this._railHide();
      this.$nextTick(() => document.querySelector('#signInPane input')?.focus());
    },

    // -- pages other than the explorer --------------------------------------
    showPage(page) {
      if (page === 'users' && !this.me?.admin) page = 'files';
      this.page = page;
      this._railHide();
      this._syncHash();
      if (page === 'users') this.loadUsers();
      if (page === 'events') this.loadEvents();
    },

    // -- events -------------------------------------------------------------
    // where: 'first' (the newest page; also after a filter change), 'older',
    // 'newer', or 'same' (ask for this page again).
    async loadEvents(where = 'first') {
      let before = null, trail = [];
      if (where === 'older') { before = this.evNext; trail = [...this.evTrail, this.evBefore]; }
      else if (where === 'newer') {
        before = this.evTrail[this.evTrail.length - 1] ?? null;
        trail = this.evTrail.slice(0, -1);
      } else if (where === 'same') { before = this.evBefore; trail = this.evTrail; }
      const q = new URLSearchParams();
      if (before != null) q.set('before', before);
      if (this.evKind) q.set('kind', this.evKind);
      if (this.evVolume) q.set('volume', this.evVolume);
      const qs = q.toString();
      this.evBusy = true; this.evErr = '';
      try {
        const r = await this.api('GET', '/events' + (qs ? '?' + qs : ''));
        if (r.ok) {
          this.events = r.data.events; this.evNext = r.data.next;
          this.evKinds = r.data.kinds; this.evBefore = before; this.evTrail = trail;
        } else this.evErr = r.data?.error || `Could not load events (${r.status}).`;
      } catch { this.evErr = 'Could not reach API.'; }
      this.evBusy = false;
    },

    // every volume, for the Events filter: "drive / volume" when the names differ
    get evVolumes() {
      return this.fss.flatMap(f => f.volumes.map(v => ({
        id: v.id,
        label: f.display_name === v.name ? v.name : `${f.display_name} / ${v.name}`,
      })));
    },

    // a volume's own history, from its menu
    eventsFor(v) {
      this.evVolume = v.id; this.evKind = '';
      if (this.page === 'events') this.loadEvents(); else this.showPage('events');
    },

    async loadUsers() {
      this.usersErr = '';
      const r = await this.api('GET', '/users');
      if (r.ok) this.users = r.data;
      else this.usersErr = r.data?.error || `Could not load users (${r.status}).`;
    },

    async userAdd() {
      this.usersBusy = true; this.usersErr = '';
      const r = await this.api('POST', '/users',
        { username: this.nuName, password: this.nuPass, admin: this.nuAdmin });
      this.usersBusy = false;
      if (r.ok) {
        this.toast(`Added ${r.data.name}`);
        this.nuName = ''; this.nuPass = ''; this.nuAdmin = false;
        await this.loadUsers();
      } else this.usersErr = r.data?.error || `Could not add the user (${r.status}).`;
    },

    async userSetAdmin(u, admin) {
      const r = await this.api('PATCH', `/users/${encodeURIComponent(u.name)}`, { admin });
      if (!r.ok) this.toast(r.data?.error || 'Could not change the role', false);
      await this.loadUsers();
    },

    async userRemove(u) {
      if (!await this.confirm(`Remove ${u.name}?`,
        'Signs out everywhere. Cannot be undone.', 'Remove', true)) return;
      const r = await this.api('DELETE', `/users/${encodeURIComponent(u.name)}`);
      if (!r.ok) this.toast(r.data?.error || 'Could not remove the user', false);
      else this.toast(`Removed ${u.name}`);
      await this.loadUsers();
    },

    pwOpen(name) {
      this.pwName = name; this.pwOwn = name === this.me?.name;
      this.pwCur = ''; this.pwNew = ''; this.pwErr = '';
      this._modal('pwModal').show();
    },

    async pwSave() {
      this.pwBusy = true; this.pwErr = '';
      const body = { password: this.pwNew };
      if (this.pwOwn) body.current_password = this.pwCur;
      const r = await this.api('PATCH', `/users/${encodeURIComponent(this.pwName)}`, body);
      this.pwBusy = false;
      if (r.ok) {
        this._modal('pwModal').hide();
        this.toast(this.pwOwn ? 'Password changed' : `Password set for ${this.pwName}`);
        this.pwCur = ''; this.pwNew = '';
      } else this.pwErr = r.data?.error || `Could not save (${r.status}).`;
    },

    addLog(msg) {
      const t = new Date().toLocaleTimeString();
      this.log.unshift(`[${t}]  ${msg}`);
      if (this.log.length > 60) this.log.pop();
    },

    toast(msg, ok = true) {
      const t = { id: Date.now() + Math.random(), msg, ok };
      this.toasts.push(t);
      setTimeout(() => { this.toasts = this.toasts.filter(x => x.id !== t.id); }, 3500);
    },

    async api(method, path, body) {
      const opts = { method, headers: { 'Content-Type': 'application/json', 'X-Aloelite': '1' } };
      const tv = path.match(/^\/volumes\/([^\/?]+)/);
      if (tv) { const t = this._tok(tv[1]); if (t) opts.headers['X-Aloelite-Token'] = t; }
      if (body !== undefined) opts.body = JSON.stringify(body);
      const r = await fetch(this.apiBase + path, opts);
      const ct = r.headers.get('content-type') || '';
      const data = ct.includes('application/json') ? await r.json() : null;
      // the session ended under us (expired, or signed out in another tab)
      if (r.status === 401 && data?.error === 'sign in required') this._signedOut();
      return { ok: r.ok, status: r.status, data };
    },

    _vol(id) {
      for (const f of this.fss) for (const v of f.volumes) if (v.id === id) return v;
      return null;
    },

    async refresh() {
      this.loading = true;
      try {
        const r = await this.api('GET', '/filesystems');
        this.apiOk = r.ok;
        if (r.ok) {
          const prev = {};
          for (const f of this.fss) for (const v of f.volumes) prev[v.id] = v;
          this.fss = (r.data || []).map(f => ({
            ...f,
            volumes: (f.volumes || []).map(v => ({
              ...v,
              _stat: prev[v.id]?._stat ?? null,
              _mounts: prev[v.id]?._mounts ?? null,
              _log:  prev[v.id]?._log  ?? null,
              _busy: false,
            })),
          }));
          // the records above are new objects: re-point the open volume at
          // its fresh one, or close the explorer if the volume is gone
          if (this.expVol) {
            this.expVol = this._vol(this.expVol.id);
            if (!this.expVol) this.closeExplorer();
          }
          // the drive that was looked into is gone: back to every drive
          if (this.driveId && !this.fss.some(f => f.id === this.driveId)) {
            this.driveId = '';
            if (this.page === 'files' && this._started) this._syncHash();
          }
          // which items the lists may show depends on what is attached
          this.loadShortcuts();
        }
      } catch { this.apiOk = false; }
      this.loading = false;
    },

    // -- where the page is ----------------------------------------------------
    // 'volume' while one is open (or waits for its PIN), 'drive' inside a
    // drive, else 'all'. The tree and the breadcrumb are drawn from it.
    get scope() {
      if (this.expVol) return 'volume';
      return this.curDrive ? 'drive' : 'all';
    },
    get curDrive() {
      const id = this.expVol ? this.expVol.fs_id : this.driveId;
      return (id && this.fss.find(f => f.id === id)) || null;
    },
    // What the tree lists: every drive, or the one the page is inside; and
    // of a drive every volume, or the one that is open.
    get treeDrives() {
      if (this.scope === 'all') return this.fss;
      return this.curDrive ? [this.curDrive] : [];
    },
    treeVols(f) {
      return this.scope === 'volume' ? f.volumes.filter(v => v.id === this.expVol.id) : f.volumes;
    },
    goAll() {
      this.page = 'files'; this.driveId = '';
      this._closeVol();
      this._syncHash();
    },
    goDrive(f) {
      if (!f) { this.goAll(); return; }
      this.page = 'files'; this.driveId = f.id;
      this._closeVol();
      this._syncHash();
    },
    // The open volume's top-level folders, for the tree. The listing of the
    // root is the same answer, so loadFiles hands it over when it has it.
    async loadTree() {
      if (!this.expReady) return;
      const vid = this.expVol.id;
      try {
        const r = await this.api('GET', `/volumes/${vid}/files?path=%2F`);
        if (r.ok && this.expVol?.id === vid) this._setTree(vid, r.data);
      } catch {}
    },
    _setTree(vid, entries) {
      this._treeFor = vid;
      this.treeDirs = entries.filter(e => e.type === 'dir')
        .sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: 'base' }));
    },
    treeActive(d) {
      return this.expPath === '/' + d.name || this.expPath.startsWith('/' + d.name + '/');
    },

    // -- pinned and recent ----------------------------------------------------
    // Two lists of this person's own (GET /shortcuts), fixed at the top of
    // the tree (_SHORTCUT_GROUPS).
    get shortcutGroups() {
      return this._SHORTCUT_GROUPS.map(g => ({ ...g, items: this[g.key] }));
    },
    _setShortcuts(d) { this.pinned = d?.pinned || []; this.recent = d?.recent || []; },
    async loadShortcuts() {
      try {
        const r = await this.api('GET', '/shortcuts');
        if (r.ok) this._setShortcuts(r.data);
      } catch {}
    },
    railToggle(key) {
      this.railOpen[key] = !this.railOpen[key];
      try { localStorage.setItem('aloe_rail', JSON.stringify(this.railOpen)); } catch {}
    },
    // The shortcut API is not under /volumes, so the volume's session token
    // is sent by hand: an encrypted volume's items need it.
    async _shortcutCall(method, path, body, vid) {
      const opts = { method, headers: this._authHeaders(vid) };
      if (body) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
      try {
        const r = await fetch(this.apiBase + path, opts);
        const d = await r.json().catch(() => null);
        if (r.ok) this._setShortcuts(d);
        return { ok: r.ok, data: d };
      } catch { return { ok: false, data: null }; }
    },
    isPinned(path) {
      const vid = this.expVol?.id;
      return this.pinned.some(s => s.volume === vid && s.path === path);
    },
    async pinToggle(e) {
      const path = this.expJoin(e.name), vid = this.expVol.id;
      const r = this.isPinned(path)
        ? await this._shortcutCall('DELETE',
            `/shortcuts/pinned?volume=${vid}&path=${encodeURIComponent(path)}`, null, vid)
        : await this._shortcutCall('PUT', '/shortcuts/pinned',
            { volume: vid, path, type: e.type }, vid);
      if (!r.ok) this.toast(r.data?.error || 'Could not change the pin', false);
    },
    async unpin(s) {
      await this._shortcutCall('DELETE',
        `/shortcuts/pinned?volume=${s.volume}&path=${encodeURIComponent(s.path)}`, null, s.volume);
    },
    // A file was opened here: it becomes the newest recent item.
    _noteRecent(dir, name) {
      if (!this.expVol) return;
      const path = (dir === '/' ? '' : dir) + '/' + name;
      this._shortcutCall('POST', '/shortcuts/recent',
        { volume: this.expVol.id, path, type: 'file' }, this.expVol.id);
    },
    // Go to a pinned or recent item: into a folder, or to a file's folder
    // and then into the file, once the folder has loaded.
    openShortcut(s) {
      const v = this._vol(s.volume);
      if (!v) return;
      this.page = 'files';
      if (s.type === 'dir') { this._openAt(v, s.path); return; }
      const cut = s.path.lastIndexOf('/');
      const dir = s.path.slice(0, cut) || '/';
      this._openAfterLoad = { vol: v.id, dir, name: s.path.slice(cut + 1), shortcut: s };
      this._openAt(v, dir);
    },
    _openAt(v, path) {
      if (this.expVol?.id === v.id && this.expReady) {
        this._railHide();
        if (this.expPath === path) this.loadFiles(); else this.navTo(path);
      } else this.openVol(v, path);
    },
    // loadFiles calls this with the folder it just listed.
    _openPending() {
      const want = this._openAfterLoad;
      if (!want || want.vol !== this.expVol?.id || want.dir !== this.expPath) return;
      this._openAfterLoad = null;
      const e = this.expEntries.find(x => x.name === want.name && x.type === 'file');
      if (!e) {
        this.toast(`${want.name}: no longer there`, false);
        if (this.pinned.includes(want.shortcut)) this.unpin(want.shortcut);
        return;
      }
      this.expSel = [e.name];
      if (this.canPreview(e.name)) this.expPreview(e);
    },

    // -- New drive ------------------------------------------------------------
    // A drive is made with the volumes it starts with (POST /filesystems).
    newDrive() {
      this.ndName = ''; this.ndVols = [this._ndRow(this._FIRST_VOLUME)];
      this.ndChunk = this.chunkDefault; this.ndAdv = false; this.ndErr = '';
      this._modal('driveModal').show();
    },
    _ndRow(name = '') { return { key: ++this._ndKey, name, enc: false, pin: '', pin2: '' }; },
    ndAdd() {
      this.ndVols.push(this._ndRow());
      this.$nextTick(() => {
        const names = document.querySelectorAll('#driveModal .vt-name');
        names[names.length - 1]?.focus();
      });
    },
    ndRemove(row) { this.ndVols = this.ndVols.filter(r => r.key !== row.key); },
    // What stops the drive from being made, or '' when nothing does.
    _ndProblem() {
      if (!this.ndName.trim()) return 'Drive name is required.';
      const names = this.ndVols.map(r => r.name.trim());
      if (names.some(n => !n)) return 'Volume name is required.';
      if (new Set(names).size !== names.length) return 'Volume names must differ.';
      for (const r of this.ndVols) {
        if (r.enc && !r.pin) return `PIN is required for ${r.name.trim()}.`;
        if (r.enc && r.pin !== r.pin2) return `PINs do not match for ${r.name.trim()}.`;
      }
      return '';
    },
    async ndCreate() {
      this.ndErr = this._ndProblem();
      if (this.ndErr || !this.ndVols.length) return;
      this.ndBusy = true;
      try {
        const body = {
          display_name: this.ndName.trim(),
          volumes: this.ndVols.map(r => ({
            name: r.name.trim(), encrypted: r.enc, ...(r.enc ? { pin: r.pin } : {}),
          })),
        };
        // the usual size is the server's to give: only a choice is sent
        if (this.ndChunk && this.ndChunk !== this.chunkDefault) body.chunk_size = this.ndChunk;
        const r = await this.api('POST', '/filesystems', body);
        if (!r.ok) { this.ndErr = r.data?.error || 'Failed to create the drive.'; this.ndBusy = false; return; }
        this.addLog(`Created drive "${body.display_name}"`);
        const made = r.data.volumes, pins = this.ndVols.map(r => r.pin);
        this._modal('driveModal').hide();
        this.ndVols = [];
        // One volume: attach it and open it. Several: the drive, to pick from.
        let token = null;
        if (made.length === 1) {
          const m = await this.api('POST', `/volumes/${made[0].id}/mount`,
            made[0].encrypted ? { mode: 'direct', pin: pins[0] } : { mode: 'direct' });
          if (m.ok) token = m.data?.token || null;
          if (token) this._setTok(made[0].id, token);
        }
        await this.refresh();
        const v = made.length === 1 ? this._vol(made[0].id) : null;
        if (v) this.openVol(v);
        else this.goDrive(this.fss.find(f => f.id === r.data.id));
      } catch { this.ndErr = 'Could not reach API.'; }
      this.ndBusy = false;
    },

    async doCreate() {
      if (!this.newName.trim()) { this.createErr = 'Name is required.'; return; }
      if (!this.newFsId) { this.createErr = 'Drive is required.'; return; }
      if (this.newEnc && !this.newPin) { this.createErr = 'PIN is required for encrypted volumes.'; return; }
      if (this.newEnc && this.newPin !== this.newPin2) { this.createErr = 'PINs do not match.'; return; }
      this.creating = true; this.createErr = '';
      try {
        const body = { name: this.newName.trim(), encrypted: this.newEnc };
        if (this.newEnc) body.pin = this.newPin;
        body.fs_id = this.newFsId;
        // the usual size is the server's to give: only a choice is sent
        if (this.newChunk && this.newChunk !== this.chunkDefault) body.chunk_size = this.newChunk;
        const r = await this.api('POST', '/volumes', body);
        if (!r.ok) { this.createErr = r.data?.error || 'Failed to create volume.'; this.creating = false; return; }
        const vid = r.data.id;
        // one action: create -> unlock (direct) -> open the explorer
        const m = await this.api('POST', `/volumes/${vid}/mount`,
          this.newEnc ? { mode: 'direct', pin: this.newPin } : { mode: 'direct' });
        this.addLog(`Created "${this.newName.trim()}"`);
        this._modal('createModal').hide();
        this.newName = ''; this.newEnc = false; this.newPin = ''; this.newPin2 = '';
        this.newFsId = '';
        await this.refresh();
        if (m.ok) {
          const v = this._vol(vid);
          if (v) this.openExplorer(v);
        } else if (this.newEnc) {
          const v = this._vol(vid);
          if (v) this._askPin(v);
        } else {
          this.addLog(`Attach after create failed: ${m.data?.error}`);
        }
      } catch { this.createErr = 'Could not reach API.'; }
      this.creating = false;
    },

    // -- Attach / Detach (the simple path) ----------------------------------
    // Attach is this browser's connection to a volume: an engine mount of its
    // own. Opening a volume attaches it; an encrypted one asks for the PIN.
    // `path` is where to land inside the volume (the URL hash supplies it on
    // a reload or a bookmark).
    async openVol(v, path = '/') {
      this._reopened = false;  // a user-initiated open gets one fresh retry
      // Encrypted and not attached by THIS browser (nobody has it, or it is
      // "in use" elsewhere): the way in is the PIN, asked for in the page.
      if (v.encrypted && !this.attachedFor(v)) { this._askPin(v, path); return; }
      if (v.mounted) { this.openExplorer(v, path); return; }
      v._busy = true;
      const r = await this.api('POST', `/volumes/${v.id}/mount`, { mode: 'direct' });
      v._busy = false;
      if (r.ok) { await this.refresh(); const nv = this._vol(v.id); if (nv) this.openExplorer(nv, path); }
      else {
        this.addLog(`Attach "${v.name}" failed: ${r.data?.error}`);
        this.toast(`Could not attach ${v.name}: ${r.data?.error || r.status}`, false);
      }
    },

    _askPin(v, path = '/') {
      this.expVol = v; this.driveId = v.fs_id; this.expPath = path || '/'; this.expEntries = [];
      this.expSel = []; this.expErr = '';
      this.expNeedPin = true; this.attachPin = ''; this.attachErr = '';
      this._railHide();
      this._syncHash();
      this.$nextTick(() => document.querySelector('#attachPane input')?.focus());
    },

    async doAttach() {
      const v = this.expVol;
      if (!v || !this.attachPin) return;
      this.attaching = true; this.attachErr = '';
      const r = await this.api('POST', `/volumes/${v.id}/mount`,
        { mode: 'direct', pin: this.attachPin });
      this.attaching = false;
      if (r.ok) {
        if (r.data?.token) this._setTok(v.id, r.data.token);
        this.attachPin = '';
        const path = this.expPath;
        await this.refresh();
        const nv = this._vol(v.id);
        if (nv) this.openExplorer(nv, path);
      } else {
        this.attachErr = r.data?.error || 'Could not attach.';
      }
    },

    async detachVol(v) {
      v._busy = true;
      const r = await this.api('DELETE', `/volumes/${v.id}/mount`);
      v._busy = false;
      if (r.ok) {
        this._clearTok(v.id); this.addLog(`${v.frontend === 'fuse' ? 'Unmounted' : 'Detached'} "${v.name}"`);
        if (this.expVol?.id === v.id) this.closeExplorer();
        await this.refresh();
      }
      else this.addLog(`Detach "${v.name}" failed: ${r.data?.error}`);
    },

    // -- drive actions ------------------------------------------------------
    // A drive is one aloelite file; the API calls it a filesystem.
    // The dialog is shown directly. It used to follow a flag that nothing
    // set back, so it opened once per page load and never again.
    addVolume(f) {
      if (!f) return;
      this.newFsId = f.id; this.newChunk = this.chunkDefault;
      this._modal('createModal').show();
    },

    // "+ New > New volume": into the drive the page is inside, else the
    // first one. A drive is made by "New drive", with its volumes.
    newVolume() {
      this.newFsId = (this.curDrive || this.fss[0])?.id || '';
      this.newChunk = this.chunkDefault;
      this._modal('createModal').show();
    },

    // -- a volume's Info card -------------------------------------------------
    // What the volume is, which is fixed; its retention, which can be
    // changed where the host lets this person; freeing up space, the one
    // act here that removes anything; and an encrypted volume's PIN.
    // What the card says is labels and values ("wording" in ui-spec.yaml).
    async infoOpen(v) {
      this.infoVol = v; this.info = null; this.infoErr = '';
      this.infoFreeAsk = false; this.infoFreed = '';
      this.infoPinOpen = false; this.infoPinErr = '';
      this.infoPinCur = ''; this.infoPinNew = ''; this.infoPinNew2 = '';
      this._infoDavSync();
      this._modal('infoModal').show();
      this.loadS3();  // beside the card's own request, not before it
      try {
        const r = await this.api('GET', `/volumes/${v.id}/info`);
        if (r.ok) this._infoSet(r.data);
        else this.infoErr = r.data?.error || `Could not read the volume (${r.status}).`;
      } catch { this.infoErr = 'Could not reach API.'; }
    },
    // Take the server's answer, and set the form to say the same.
    _infoSet(d) {
      this.info = d;
      this.infoVerMode = d.retention == null ? 'all' : 'n';
      this.infoVerN = d.retention ?? 1;
      const gone = d.retention_on_delete;
      this.infoDelMode = gone < 0 ? 'all' : (gone === 0 ? 'none' : 'n');
      this.infoDelN = gone > 0 ? gone : 1;
    },
    _count(n) { return Math.max(1, Math.floor(Number(n) || 1)); },
    // What the form says, as the API spells it: null keeps every earlier
    // version; -1 keeps every version of a deleted file and 0 nothing.
    get infoWants() {
      return {
        retention: this.infoVerMode === 'all' ? null : this._count(this.infoVerN),
        retention_on_delete: this.infoDelMode === 'all' ? -1
          : (this.infoDelMode === 'none' ? 0 : this._count(this.infoDelN)),
      };
    },
    get infoChanged() {
      if (!this.info) return false;
      const w = this.infoWants;
      return w.retention !== this.info.retention ||
        w.retention_on_delete !== this.info.retention_on_delete;
    },
    // An encrypted volume's settings and its space need this browser to be
    // attached to it; anything else needs nothing.
    get infoUsable() {
      return !!this.infoVol && (!this.infoVol.encrypted || this.attachedFor(this.infoVol));
    },
    get infoCanChange() { return this.can('volume_settings') && this.infoUsable; },
    get infoEncryption() {
      const mode = this.info?.encryption;
      // the engine's own name for the mode: doc/ENCRYPTION.md explains it
      return !mode || mode === 'none' ? 'Not encrypted' : `Encrypted (${mode})`;
    },
    // The two values the form holds, in the words of its options, for
    // someone who may not change them: versions per file, then per deleted
    // file.
    get infoKeeps() {
      if (!this.info) return ['', ''];
      const n = this.info.retention, gone = this.info.retention_on_delete;
      return [
        n == null ? 'All' : `Latest ${n}`,
        gone < 0 ? 'All' : (gone === 0 ? 'None' : `Latest ${gone}`),
      ];
    },
    async infoSave() {
      this.infoBusy = true; this.infoErr = '';
      try {
        const r = await this.api('PATCH', `/volumes/${this.infoVol.id}/info`, this.infoWants);
        if (r.ok) {
          this._infoSet(r.data);
          this.toast('Retention saved');
        } else this.infoErr = r.data?.error || `Could not save (${r.status}).`;
      } catch { this.infoErr = 'Could not reach API.'; }
      this.infoBusy = false;
    },
    async infoFree() {
      this.infoBusy = true; this.infoErr = ''; this.infoFreed = '';
      try {
        const r = await this.api('POST', `/volumes/${this.infoVol.id}/prune`);
        if (r.ok) {
          const d = r.data;
          // Something can be removed without a whole page coming free (an
          // empty file, or content another file still holds): say so, since
          // it is gone for good, and do not call that "nothing".
          this.infoFreed = d.freed_bytes ? `Freed ${this.fmtBytes(d.freed_bytes)}.`
            : (d.entries || d.versions || d.chunks ? 'No space freed.' : 'Nothing to free.');
          this.addLog(`Freed up space in "${this.infoVol.name}": ${this.infoFreed}`);
        } else this.infoErr = r.data?.error || `Could not free up space (${r.status}).`;
      } catch { this.infoErr = 'Could not reach API.'; }
      this.infoBusy = false; this.infoFreeAsk = false;
    },
    async infoPinSave() {
      if (this.infoPinNew !== this.infoPinNew2) { this.infoPinErr = 'PINs do not match.'; return; }
      this.infoBusy = true; this.infoPinErr = '';
      try {
        const r = await this.api('POST', `/volumes/${this.infoVol.id}/pin`,
          { pin: this.infoPinCur, new_pin: this.infoPinNew });
        if (r.ok) {
          this.infoPinOpen = false;
          this.infoPinCur = ''; this.infoPinNew = ''; this.infoPinNew2 = '';
          this.toast('PIN changed');
          this.addLog(`Changed the PIN of "${this.infoVol.name}"`);
        } else this.infoPinErr = r.data?.error || `Could not change the PIN (${r.status}).`;
      } catch { this.infoPinErr = 'Could not reach API.'; }
      this.infoBusy = false;
    },

    // -- WebDAV ---------------------------------------------------------------
    // Offered only where the host serves WebDAV: a drive and a volume then
    // carry `webdav` (GET /filesystems). A volume's own setting wins, else
    // its drive's, else off. Who may change one is the host's (GET /policy).
    async setDriveDav(f, on) {
      if (f._busy) return;
      f._busy = true;
      const r = await this.api('PUT', `/filesystems/${f.id}/webdav`, { enabled: on });
      if (r.ok) this.addLog(`WebDAV ${on ? 'on' : 'off'} for "${f.display_name}"`);
      else this.toast(`Could not change WebDAV for ${f.display_name}: ${r.data?.error || r.status}`, false);
      await this.refresh();
    },
    // The Info card's volume as the rail has it now, which a refresh renews.
    get infoDav() {
      const id = this.infoVol?.id;
      for (const f of this.fss) for (const v of f.volumes) if (v.id === id) return v.webdav || null;
      return null;
    },
    get infoDavCan() { return this.can('webdav') && this.infoUsable; },
    get infoDavDrive() {
      const f = this.fss.find(f => f.id === this.infoVol?.fs_id);
      return `Same as the drive (${f?.webdav?.on ? 'On' : 'Off'})`;
    },
    // The page's own origin is the address a client can reach: the server
    // only knows the path.
    get infoDavUrl() { return this.infoDav ? location.origin + this.infoDav.path : ''; },
    // An encrypted volume's WebDAV password is its PIN. Asked of the rail's
    // volume, which is there for as long as the card is: `info` is not
    // while the card loads.
    get infoDavPin() { return !!(this.infoDav?.on && this.infoVol?.encrypted); },
    // A plain volume's WebDAV takes a drive manager user's name and password
    // while sign-in is on, and no credential while it is off.
    get infoDavUser() {
      return !!(this.infoDav?.on && this.infoVol && !this.infoVol.encrypted && this.usersOn);
    },
    // -- S3 on the Info card: display only. The frontend is set up where
    // the drive manager is started, and counts what it did since then.
    async loadS3() {
      try {
        const r = await this.api('GET', '/s3');
        this.s3 = r.ok ? r.data : null;
      } catch { this.s3 = null; }
    },
    get infoS3() {
      return (this.s3?.enabled && this.s3.volumes?.[this.infoVol?.id]) || null;
    },
    get infoS3Status() {
      const v = this.infoS3;
      if (!v) return '';
      return v.served ? 'Served' : `Not served: ${this._S3_NOT_SERVED[v.reason] || v.reason}`;
    },
    // A client is told the endpoint and, unless the host set a suffix for
    // virtual hosts, to use path-style addresses.
    get infoS3Addressing() {
      const suffix = this.s3?.virtual_host_suffix;
      return suffix ? `Virtual host (${this.infoS3?.bucket}.${suffix})` : 'Path-style';
    },
    infoS3Moved(count, bytes) { return count ? `${count} · ${this.fmtBytes(bytes)}` : '0'; },
    get infoS3Errors() {
      const v = this.infoS3;
      if (!v?.errors) return '0';
      return `${v.errors} · last ${v.last_error.code}, ${this.fmtWhen(v.last_error.at)}`;
    },
    async infoS3Copy() {
      try {
        await this.copyText(location.origin);
        this.toast('Endpoint copied');
      } catch { this.toast('Copy failed', false); }
    },
    _infoDavSync() {
      const set = this.infoDav?.setting;
      this.infoDavMode = set == null ? 'drive' : (set ? 'on' : 'off');
    },
    async infoDavSave() {
      const enabled = { drive: null, on: true, off: false }[this.infoDavMode];
      this.infoBusy = true; this.infoErr = '';
      try {
        const r = await this.api('PUT', `/volumes/${this.infoVol.id}/webdav`, { enabled });
        if (r.ok) this.addLog(`WebDAV ${r.data.webdav.on ? 'on' : 'off'} for "${this.infoVol.name}"`);
        else this.infoErr = r.data?.error || `Could not change WebDAV (${r.status}).`;
      } catch { this.infoErr = 'Could not reach API.'; }
      await this.refresh();
      this._infoDavSync();  // what the server has, also after a refusal
      this.infoBusy = false;
    },
    async infoDavCopy() {
      try {
        await this.copyText(this.infoDavUrl);
        this.toast('Address copied');
      } catch { this.toast('Copy failed', false); }
    },

    // -- the rail as a drawer (phone) ---------------------------------------
    // The rail is AdminLTE's sidebar. Below 768px (sidebar-expand-md) it is a
    // drawer, open while <body> has .sidebar-open; AdminLTE's push menu sets
    // the same two classes from the header's toggle and its overlay. From md
    // up the rail is a plain column and these do nothing.
    _railPhone() { return window.matchMedia('(max-width: 767.98px)').matches; },
    _railHide() {
      if (!this._railPhone()) return;
      document.body.classList.remove('sidebar-open');
      document.body.classList.add('sidebar-collapse');
    },
    _railShowIfPhone() {
      if (!this._railPhone()) return;
      document.body.classList.remove('sidebar-collapse');
      document.body.classList.add('sidebar-open');
    },

    async renameFs(f) {
      const name = await this.ask('Rename drive', f.display_name, 'Rename');
      if (!name || name === f.display_name) return;
      const r = await this.api('PATCH', `/filesystems/${f.id}`, { display_name: name });
      if (!r.ok) this.addLog(`Rename failed: ${r.data?.error}`);
      await this.refresh();
    },

    downloadFs(f) {
      this.addLog(`Exporting "${f.display_name}"…`);
      const a = document.createElement('a');
      a.href = `${this.apiBase}/filesystems/${f.id}/export`;
      a.download = f.display_name;
      a.click();
    },

    async importFs(ev) {
      const file = ev.target.files[0];
      ev.target.value = '';
      if (!file) return;
      await this._importFile(file);
    },

    async _importFile(file) {
      if (this._tooLarge(file)) return;
      const fd = new FormData();
      fd.append('file', file);
      try {
        const r = await fetch(`${this.apiBase}/filesystems/import`, { method: 'POST', body: fd, headers: { 'X-Aloelite': '1' } });
        const d = await r.json().catch(() => null);
        if (r.ok) this.addLog(`Imported "${d.display_name}" (${d.volumes.length} volume(s))`);
        else {
          this.addLog(`Import failed: ${d?.error || r.status}`);
          this.toast(`Could not import ${file.name}: ${d?.error || r.status}`, false);
        }
      } catch { this.addLog('Could not reach API.'); }
      await this.refresh();
    },

    // A drive's mount: one directory on the host, its volumes under it.
    driveMount(v) {
      const f = v && this.fss.find(f => f.id === v.fs_id);
      return (f && f.mount) || null;
    },

    // What the host said at its start that bears on a mount (GET /health:
    // warnings), as a label, a value and one line of hint. The dialogs that
    // mount show them; nothing else on the page does.
    get mountNotes() {
      return this.preflightWarnings.map(w => ({
        label: this._MOUNT_NOTES[w.name]?.label || w.name,
        value: this._MOUNT_NOTES[w.name]?.value || '',
        // the reason, without the aside the value already gives
        hint: (w.detail || '').replace(/\s*\(.*\)\s*$/, ''),
      }));
    },

    // "Mount the drive": the dialog first, which says where and what to know.
    mountAsk(f) {
      this.dmTarget = f; this.dmName = ''; this.dmErr = '';
      this._modal('driveMountModal').show();
    },
    async dmMount() {
      if (!this.dmTarget) return;
      this.dmBusy = true; this.dmErr = '';
      await this.mountFs(this.dmTarget);
      this.dmBusy = false;
    },

    async mountFs(f) {
      if (f._busy) return;  // a second click while the volumes come up
      f._busy = true;
      const name = this.dmTarget?.id === f.id ? this.dmName.trim() : '';
      const r = await this.api('POST', `/filesystems/${f.id}/mount`, name ? { name } : {});
      if (r.ok) {
        this._modal('driveMountModal').hide();
        this.addLog(`Mounted "${f.display_name}" → ${r.data.mount.host_path}`);
        // a volume left out says why: an encrypted one waits for its PIN
        for (const v of r.data.volumes.filter(v => !v.mounted)) {
          this.addLog(`Not mounted "${v.name}": ${v.reason}`);
          this.toast(`${v.name}: ${v.reason}`, false);
        }
      } else {
        this.addLog(`Error mounting "${f.display_name}": ${r.data?.error || r.status}`);
        this.dmErr = r.data?.error || `Could not mount (${r.status}).`;
      }
      await this.refresh();
    },

    // A drive goes only when it is asked to: deleting its last volume
    // leaves it, empty.
    async deleteFs(f) {
      const n = f.volumes.length;
      const ok = await this.confirm(`Delete ${f.display_name}?`,
        `The drive${n ? `, with ${n} volume${n === 1 ? '' : 's'} and their files` : ''}. ` +
        'Cannot be undone.', 'Delete', true);
      if (!ok) return;
      try {
        const r = await this.api('DELETE', `/filesystems/${f.id}`);
        if (r.ok) {
          this.addLog(`Deleted drive "${f.display_name}"`);
          for (const v of f.volumes) this._clearTok(v.id);
        } else this.toast(`Could not delete ${f.display_name}: ${r.data?.error || r.status}`, false);
      } catch { this.toast('Could not reach API.', false); }
      await this.refresh();
    },

    async unmountFs(f) {
      if (f._busy) return;
      f._busy = true;
      const r = await this.api('DELETE', `/filesystems/${f.id}/mount`);
      if (r.ok) this.addLog(`Unmounted "${f.display_name}"`);
      else this.toast(`Could not unmount ${f.display_name}: ${r.data?.error || r.status}`, false);
      await this.refresh();
    },

    mountVol(v) {
      this.mountTarget = v; this.mountPin = ''; this.mountPath = ''; this.mountErr = '';
      this._modal('mountModal').show();
    },

    async doMount() {
      if (!this.mountTarget) return;
      this.mounting = true; this.mountErr = '';
      await this._doMountRequest(this.mountTarget, this.mountPin || null, this.mountPath || null);
      this.mounting = false;
    },

    async _doMountRequest(v, pin, mountPath) {
      v._busy = true;
      try {
        const body = {};
        if (pin) body.pin = pin;
        if (mountPath) body.mount_name = mountPath;
        const r = await this.api('POST', `/volumes/${v.id}/mount`, body);
        if (r.ok) {
          this.addLog(`Mounted "${v.name}" → ${r.data.mountpoint}`);
          this._modal('mountModal').hide();
          this.mountPin = ''; this.mountPath = ''; this.mountErr = '';
          await this.refresh();
        } else {
          const msg = r.data?.error || 'Mount failed.';
          if (this.mountTarget?.id === v.id) this.mountErr = msg;
          else this.addLog(`Error mounting "${v.name}": ${msg}`);
        }
      } catch {
        const msg = 'Could not reach API.';
        if (this.mountTarget?.id === v.id) this.mountErr = msg;
        else this.addLog(msg);
      }
      v._busy = false;
    },

    confirmDelete(v) {
      this.delTarget = v;
      this._modal('delModal').show();
    },

    async doDelete() {
      if (!this.delTarget) return;
      const v = this.delTarget;
      this._modal('delModal').hide();
      try {
        const r = await this.api('DELETE', `/volumes/${v.id}`);
        if (r.ok) { this.addLog(`Deleted "${v.name}"`); await this.refresh(); }
        else { this.addLog(`Error deleting "${v.name}": ${r.data?.error}`); }
      } catch { this.addLog('Could not reach API.'); }
    },

    async doCheckpoint(v) {
      v._busy = true;
      try {
        const r = await this.api('POST', `/volumes/${v.id}/checkpoint`);
        if (r.ok) {
          const d = r.data;
          v._log = `Checkpoint: ${d.wal_frames_checkpointed} frames written, ${d.wal_frames_remaining} remaining.`;
          this.addLog(`Checkpoint "${v.name}": ${d.wal_frames_checkpointed} frames, ${d.wal_frames_remaining} remaining`);
        } else {
          v._log = `Checkpoint error: ${r.data?.error}`;
        }
      } catch { v._log = 'Could not reach API.'; }
      v._busy = false;
    },

    async doStat(v) {
      try {
        const r = await this.api('GET', `/volumes/${v.id}/stat`);
        if (r.ok) { v._stat = r.data; }
        else { this.addLog(`Stat error for "${v.name}": ${r.data?.error}`); }
      } catch { this.addLog('Could not reach API.'); }
    },

    async doMounts(v) {
      try {
        const r = await this.api('GET', `/volumes/${v.id}/mounts`);
        if (r.ok) { v._mounts = r.data; }
        else { this.addLog(`Mounts error for "${v.name}": ${r.data?.error}`); }
      } catch { this.addLog('Could not reach API.'); }
    },

    // -- file explorer ------------------------------------------------------
    openExplorer(v, path = '/') {
      this.expVol = v; this.driveId = v.fs_id;
      this.expPath = path || '/'; this.expEntries = []; this.expErr = '';
      this.expQuery = ''; this.expSel = []; this.expNeedPin = false;
      if (this._treeFor !== v.id) { this.treeDirs = []; this._treeFor = ''; }
      this._dropThumbs();
      this._railHide();
      this._syncHash();
      this.loadFiles();
    },

    // No volume is open any more. driveId is left as it is.
    _closeVol() {
      this.expVol = null; this.expPath = '/'; this.expEntries = []; this.expErr = '';
      this.expQuery = ''; this.expSel = []; this.expNeedPin = false;
      this.treeDirs = []; this._treeFor = ''; this._openAfterLoad = null;
      this._dropThumbs();
    },

    // The open volume went away (detached, deleted): the page is then
    // inside its drive.
    closeExplorer() {
      this._closeVol();
      this._syncHash();
      this._railShowIfPhone();  // nothing open: the drawer is the way forward
    },

    // A volume is open AND this browser may use it: the file actions are live.
    get expReady() { return !!this.expVol && !this.expNeedPin; },
    // ...and its folder is what the page shows: the utility bar acts on that
    // folder, so it rests while Users or Events is in its place.
    get utilReady() { return this.expReady && this.page === 'files'; },

    // -- where the page is, in the URL: #/v/<volume id>/<path> for an open
    // folder, #/d/<drive id> inside a drive, nothing for every drive ----------
    _hash() {
      if (this.page !== 'files') return '#/' + this.page;
      if (!this.expVol) return this.curDrive ? '#/d/' + this.curDrive.id : '';
      const segs = this.expPath.split('/').filter(Boolean).map(encodeURIComponent);
      return '#/v/' + this.expVol.id + (segs.length ? '/' + segs.join('/') : '');
    },

    _syncHash() {
      const h = this._hash();
      if ((location.hash || '') === h) return;
      if (h) location.hash = h;
      // clearing: drop the fragment without leaving a bare '#' behind
      else history.pushState(null, '', location.pathname + location.search);
    },

    // The hash changed under us (back/forward, a pasted link, first load):
    // make the page agree with it. Our own _syncHash writes land here too and
    // fall through as "already there".
    _applyHash() {
      const pg = (location.hash || '').match(/^#\/(users|events)$/);
      if (pg) { if (this.page !== pg[1]) this.showPage(pg[1]); return; }
      this.page = 'files';
      const d = (location.hash || '').match(/^#\/d\/([^/]+)$/);
      if (d) {
        const f = this.fss.find(f => f.id === d[1]);
        this.driveId = f ? f.id : '';
        if (this.expVol) this._closeVol();
        if (!f) this._syncHash();  // no such drive: every drive, and say so
        return;
      }
      const m = (location.hash || '').match(/^#\/v\/([^/]+)(\/.*)?$/);
      if (!m) { this.driveId = ''; if (this.expVol) this._closeVol(); return; }
      let path = '/';
      try {
        path = '/' + (m[2] || '').split('/').filter(Boolean).map(decodeURIComponent).join('/');
      } catch { /* malformed escape: land at the root */ }
      const v = this._vol(m[1]);
      if (!v) { this.driveId = ''; this._closeVol(); this._syncHash(); return; }
      if (this.expVol?.id === v.id) {
        if (this.expPath !== path) { this.expPath = path; this.expQuery = ''; this.expSel = [];
                                     if (this.expReady) this.loadFiles(); }
        return;
      }
      this.openVol(v, path);
    },

    expJoin(name) {
      return (this.expPath === '/' ? '' : this.expPath) + '/' + name;
    },

    // The open folder's path as breadcrumb parts, after the drive and the
    // volume, which the breadcrumb draws itself.
    expCrumbs() {
      const out = [];
      let p = '';
      for (const s of this.expPath.split('/').filter(Boolean)) {
        p += '/' + s; out.push({ name: s, path: p });
      }
      return out;
    },

    navTo(p) {
      this.expPath = p || '/'; this.expQuery = ''; this.expSel = [];
      this._dropThumbs();
      this._syncHash();
      this.loadFiles();
    },

    setView(m) {
      this.expView = m;
      try { localStorage.setItem('aloe_view', m); } catch {}
    },

    // Open an entry the way its name link does: into a folder, or a preview.
    expOpen(e) {
      if (e.type === 'dir') this.navTo(this.expJoin(e.name));
      else if (this.canPreview(e.name)) this.expPreview(e);
    },

    // -- selection -----------------------------------------------------------
    isSel(e) { return this.expSel.includes(e.name); },
    selToggle(e) {
      this.expSel = this.isSel(e) ? this.expSel.filter(n => n !== e.name)
                                  : [...this.expSel, e.name];
    },
    selEntries() { return this.expEntries.filter(e => this.expSel.includes(e.name)); },
    selAll() {
      const rows = this.expRows();
      return rows.length > 0 && rows.every(e => this.expSel.includes(e.name));
    },
    selToggleAll(on) { this.expSel = on ? this.expRows().map(e => e.name) : []; },
    // Escape clears the selection -- unless a modal is up, whose Escape it is.
    // Escape closes the phone's drawer first (as bootstrap's offcanvas did
    // before the rail was AdminLTE's sidebar), then clears the selection.
    selEscape() {
      if (document.querySelector('.modal.show')) return;
      if (this._railPhone() && document.body.classList.contains('sidebar-open')) {
        this._railHide();
        return;
      }
      if (this.expSel.length) this.expSel = [];
    },
    // A click on the row itself (not on a link, button, menu or checkbox)
    // selects just that entry; clicking the only selected entry clears it.
    rowClick(ev, e) {
      if (ev.target.closest('a, button, input, label, .dropdown-menu')) return;
      this.expSel = (this.expSel.length === 1 && this.isSel(e)) ? [] : [e.name];
    },
    get expDetail() {
      if (this.expSel.length !== 1) return null;
      return this.expEntries.find(e => e.name === this.expSel[0]) || null;
    },

    async selDelete() {
      const sel = this.selEntries();
      if (!sel.length) return;
      const what = sel.length === 1 ? sel[0].name : `${sel.length} items`;
      const ok = await this.confirm('Delete?',
        `${what}${sel.some(e => e.type === 'dir') ? ', with folder contents' : ''}. ` +
        'Cannot be undone.', 'Delete', true);
      if (!ok) return;
      let failed = 0;
      for (const e of sel) {
        const r = await this.api('DELETE',
          `/volumes/${this.expVol.id}/files?path=${encodeURIComponent(this.expJoin(e.name))}`);
        if (!r.ok) failed++;
      }
      if (failed) this.toast(`${failed} of ${sel.length} could not be deleted`, false);
      else this.toast(`Deleted ${what}`);
      this.expSel = [];
      this.loadFiles();
    },

    // One request per file: there is no route that bundles several.
    async selDownload() {
      for (const e of this.selEntries()) if (e.type === 'file') await this.expDownload(e);
    },

    async selMove() {
      const sel = this.selEntries();
      if (!sel.length) return;
      const dir = await this.ask(`Move ${sel.length === 1 ? sel[0].name : sel.length + ' items'} to folder`,
        this.expPath, 'Move',
        'Existing folder, e.g. /reports/2026');
      if (!dir) return;
      const base = dir === '/' ? '' : dir.replace(/\/+$/, '');
      if ((base || '/') === this.expPath) return;
      let failed = 0;
      for (const e of sel) {
        const r = await this.api('POST', `/volumes/${this.expVol.id}/files/transfer`,
          { op: 'move', src: this.expJoin(e.name), dst: base + '/' + e.name });
        if (!r.ok) failed++;
      }
      if (failed) this.toast(`${failed} of ${sel.length} could not be moved`, false);
      else this.toast(`Moved to ${base || '/'}`);
      this.expSel = [];
      this.loadFiles();
    },

    // -- thumbnails ----------------------------------------------------------
    // An <img> cannot send the session header. Without a token the inline
    // download URL is the thumbnail; with one, the image is fetched once and
    // shown from a blob: URL, and only below _THUMB_CAP so a folder of large
    // photos does not pull itself into memory.
    thumbUrl(e) {
      if (!e || e.type !== 'file' || !this._RE_IMG.test(e.name) || !this.expVol) return '';
      if (!this._tok(this.expVol.id)) return this._fileUrl(this.expPath, e.name, true);
      const key = this.expJoin(e.name);
      if (key in this._thumbs) return this._thumbs[key];
      this._thumbs[key] = '';
      if ((e.size || 0) <= this._THUMB_CAP) {
        const vid = this.expVol.id;
        fetch(this._fileUrl(this.expPath, e.name, true), { headers: this._authHeaders(vid) })
          .then(r => r.ok ? r.blob() : null)
          .then(b => {
            if (!b) return;
            const url = URL.createObjectURL(b);
            // the folder may have changed while this was in flight
            if (this.expVol?.id === vid && key in this._thumbs) this._thumbs[key] = url;
            else URL.revokeObjectURL(url);
          })
          .catch(() => {});
      }
      return '';
    },

    _dropThumbs() {
      for (const u of Object.values(this._thumbs)) if (u) URL.revokeObjectURL(u);
      this._thumbs = {};
    },

    // -- listing view: filter + sort applied over the loaded folder ----------
    expSortBy(k) {
      if (this.expSort === k) this.expDir = -this.expDir;
      else { this.expSort = k; this.expDir = 1; }
    },
    expCaret(k) { return this.expSort === k ? (this.expDir > 0 ? ' ▴' : ' ▾') : ''; },

    expRows() {
      const q = this.expQuery.trim().toLowerCase();
      const rows = q ? this.expEntries.filter(e => e.name.toLowerCase().includes(q))
                     : this.expEntries.slice();
      const k = this.expSort, d = this.expDir;
      rows.sort((a, b) => {
        // folders first is a filesystem convention, not a sort key: it holds
        // whichever column the user sorts by
        if (a.type !== b.type) return a.type === 'dir' ? -1 : 1;
        let r;
        if (k === 'size') r = (a.size || 0) - (b.size || 0);
        else if (k === 'mtime') r = (a.mtime || 0) - (b.mtime || 0);
        // numeric: 'report-2' must sort before 'report-10', not after it
        else r = a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: 'base' });
        return r * d;
      });
      return rows;
    },

    // The listing in its two parts: folders in the bar on top, files below.
    expDirs() { return this.expRows().filter(e => e.type === 'dir'); },
    expFiles() { return this.expRows().filter(e => e.type === 'file'); },
    // What the files part says when it has nothing to list.
    expNone() {
      if (this.expQuery && !this.expRows().length) return `No matches for “${this.expQuery}”`;
      return this.expDirs().length ? 'No files' : 'Empty folder';
    },

    expSummary() {
      const shown = this.expRows(), total = this.expEntries.length;
      const dirs = shown.filter(e => e.type === 'dir').length;
      const files = shown.length - dirs;
      const bytes = shown.reduce((n, e) => n + (e.type === 'file' ? (e.size || 0) : 0), 0);
      const parts = [];
      if (dirs) parts.push(`${dirs} folder${dirs === 1 ? '' : 's'}`);
      if (files) parts.push(`${files} file${files === 1 ? '' : 's'}`);
      let s = parts.join(', ') || 'empty';
      if (files) s += ` · ${this.fmtBytes(bytes)}`;
      if (shown.length !== total) s += ` (of ${total})`;
      return s;
    },

    // what the hidden Size/Modified columns become on a phone
    expSub(e) {
      return e.type === 'file'
        ? `${this.fmtBytes(e.size)} · ${this.fmtTime(e.mtime)}`
        : this.fmtTime(e.mtime);
    },

    async loadFiles() {
      if (!this.expVol) return;
      this.expBusy = true; this.expErr = '';
      try {
        const r = await this.api('GET',
          `/volumes/${this.expVol.id}/files?path=${encodeURIComponent(this.expPath)}`);
        if (r.ok) {
          this.expEntries = r.data.slice();  // expRows() filters + sorts
          // keep the selection across a reload, minus anything that is gone
          const have = new Set(this.expEntries.map(e => e.name));
          this.expSel = this.expSel.filter(n => have.has(n));
          if (this.expPath === '/') this._setTree(this.expVol.id, r.data);
          else if (this._treeFor !== this.expVol.id) this.loadTree();
          this._openPending();
        }
        else if (r.status === 401) {
          // Unlocked (encrypted) volume, but this browser holds no session,
          // or the token it holds is stale: ask for the PIN in place.
          this._clearTok(this.expVol.id);
          this.expBusy = false;
          this._askPin(this.expVol, this.expPath);
          return;
        }
        else if (r.status === 409) {
          // Session gone (e.g. manager restarted): route back into Open, once.
          this.expEntries = [];
          if (this._reopened) this.expErr = r.data?.error || 'Volume is not mounted.';
          else {
            const id = this.expVol.id, path = this.expPath;
            await this.refresh();
            const v = this._vol(id);
            if (v) { await this.openVol(v, path); this._reopened = true; }
            return;
          }
        }
        else { this.expEntries = []; this.expErr = r.data?.error || 'Failed to list files.'; }
      } catch { this.expErr = 'Could not reach API.'; }
      finally { this.expBusy = false; }
    },

    async expMkdir() {
      const name = await this.ask('New folder', '', 'Create');
      if (!name) return;
      const r = await this.api('POST',
        `/volumes/${this.expVol.id}/files/mkdir?path=${encodeURIComponent(this.expJoin(name))}`);
      if (!r.ok) this.expErr = r.data?.error || 'mkdir failed.';
      this.loadFiles();
    },

    async expDelete(e) {
      const ok = await this.confirm(
        'Delete?', `${e.name}${e.type === 'dir' ? ', with its contents' : ''}. ` +
        'Cannot be undone.', 'Delete', true);
      if (!ok) return;
      const r = await this.api('DELETE',
        `/volumes/${this.expVol.id}/files?path=${encodeURIComponent(this.expJoin(e.name))}`);
      if (!r.ok) { this.expErr = r.data?.error || 'delete failed.'; this.toast(this.expErr, false); }
      else this.toast(`Deleted ${e.name}`);
      this.loadFiles();
    },

    async expDownload(e) {
      const a = document.createElement('a');
      const url = `${this.apiBase}/volumes/${this.expVol.id}/files/download?path=${encodeURIComponent(this.expJoin(e.name))}`;
      if (this._tok(this.expVol.id)) {
        const r = await fetch(url, { headers: this._authHeaders(this.expVol.id) });
        if (!r.ok) { this.toast('Download failed', false); return; }
        a.href = URL.createObjectURL(await r.blob());
        a.download = e.name;
        a.click();
        setTimeout(() => URL.revokeObjectURL(a.href), 60000);
        return;
      }
      a.href = url;
      a.download = e.name;
      a.click();
    },

    async expRename(e) {
      const name = await this.ask(`Rename ${e.name}`, e.name, 'Rename');
      if (!name || name === e.name) return;
      await this._transfer('move', this.expJoin(e.name), this.expJoin(name), 'Renamed');
    },

    // Destination is an absolute path inside the volume, which the prefilled
    // value demonstrates — the hint says so for anyone who clears the field.
    _pathHint: 'Path in an existing folder, e.g. /reports/2026/name.txt',

    async expMove(e) {
      const src = this.expJoin(e.name);
      const dst = await this.ask(`Move ${e.name}`, src, 'Move', this._pathHint);
      if (!dst || dst === src) return;
      await this._transfer('move', src, dst, 'Moved');
    },

    async expCopy(e) {
      const src = this.expJoin(e.name);
      const dst = await this.ask(`Copy ${e.name}`, src + '.copy', 'Copy', this._pathHint);
      if (!dst || dst === src) return;
      await this._transfer('copy', src, dst, 'Copied');
    },

    async _transfer(op, src, dst, verb) {
      const r = await this.api('POST', `/volumes/${this.expVol.id}/files/transfer`, { op, src, dst });
      if (r.ok) this.toast(`${verb} to ${dst}`);
      else { this.expErr = r.data?.error || `${op} failed.`; this.toast(this.expErr, false); }
      this.loadFiles();
    },

    // Formats the browser can actually display. Deliberately narrow on media:
    // an extension listed here promises a working player, and mkv/avi/mov/wmv
    // do not decode in most browsers -- offering them would just render a
    // broken control strip. Same for tiff/psd/heic on the image side.
    _RE_IMG: /\.(png|jpe?g|gif|webp|avif|svg|bmp|ico)$/i,
    _RE_AUDIO: /\.(mp3|m4a|aac|wav|flac|ogg|oga|opus|weba)$/i,
    _RE_VIDEO: /\.(mp4|m4v|webm|ogv)$/i,
    _RE_MD: /\.(md|markdown)$/i,

    canPreview(name) {
      return this._RE_IMG.test(name) || this._RE_AUDIO.test(name)
        || this._RE_VIDEO.test(name) || /\.pdf$/i.test(name)
        || this.canEdit(name);
    },

    // Anything the editor will open as text is previewable as text too: the
    // download endpoint serves those inline as text/plain (see
    // _inline_mimetype in manager/api.py), so the frame renders rather than
    // prompting a download. Keeping the two lists in step is the point --
    // they used to disagree, and .rs / Makefile / .toml had an Edit button
    // but no preview.
    canEdit(name) {
      // text-ish extensions, or none at all (Makefile, LICENSE, dotfiles)
      return /\.(txt|text|md|markdown|rst|log|out|err|json|jsonl|csv|tsv|ya?ml|py|pyi|js|mjs|cjs|ts|tsx|jsx|html?|css|scss|sass|less|sh|bash|zsh|fish|ps1|bat|toml|ini|cfg|conf|config|env|properties|xml|plist|rs|go|c|h|cc|cpp|hpp|cs|java|kt|kts|swift|rb|php|pl|pm|lua|r|jl|sql|graphql|proto|tf|hcl|diff|patch|srt|vtt|gitignore|gitattributes|dockerignore|editorconfig)$/i.test(name)
        || !/\./.test(name.replace(/^\./, ''));
    },

    _pvKindFor(name) {
      if (this._RE_MD.test(name)) return 'md';
      if (this._RE_IMG.test(name)) return 'img';
      if (this._RE_AUDIO.test(name)) return 'audio';
      if (this._RE_VIDEO.test(name)) return 'video';
      if (/\.pdf$/i.test(name)) return 'pdf';
      return 'frame';
    },

    async expPreview(e) {
      this._noteRecent(this.expPath, e.name);
      this.pvName = e.name;
      this.pvErr = '';
      this.pvDoc = '';
      const kind = this._pvKindFor(e.name);

      // Markdown is rendered here and handed to the iframe as srcdoc, so it
      // never travels as a volume URL at all.
      if (kind === 'md') {
        try {
          this.pvDoc = this._mdDoc(await this._fetchText(this.expPath, e.name));
        } catch (err) { this.toast(`Preview failed: ${err.message}`, false); return; }
        this.pvKind = 'md';
        this._modal('pvModal').show();
        return;
      }

      const url = this._fileUrl(this.expPath, e.name, true);
      const media = kind === 'audio' || kind === 'video';
      // Media plays straight from the download route: it answers byte
      // ranges, so the browser fetches what it plays and seeks without the
      // file ever being held in memory. A media element cannot send the
      // session header, so on an encrypted volume it rides the session
      // cookie; pvMediaError falls back to a blob if that cookie is gone.
      // Everything else on an encrypted volume is fetched with the header
      // and shown from a blob.
      this._pvEntry = e; this._pvFellBack = false;
      if (!media && this._tok(this.expVol.id)) {
        if (!await this._pvBlob(e, kind, url)) return;
      } else {
        this.pvUrl = url;
      }
      this.pvKind = kind;
      this._modal('pvModal').show();
    },

    // Load a file whole and point the preview at it. False when the person
    // declined a large file or the fetch failed.
    async _pvBlob(e, kind, url) {
      if (!await this._pvSizeOk(e, kind)) return false;
      try {
        const r = await fetch(url, { headers: this._authHeaders(this.expVol.id) });
        if (!r.ok) { this.toast('Preview failed', false); return false; }
        this.pvUrl = URL.createObjectURL(await r.blob());
        return true;
      } catch { this.toast('Preview failed', false); return false; }
    },

    // Previewing pulls the whole file into memory; warn before doing that to
    // something large. Mirrors the editor's confirm at edOpen.
    async _pvSizeOk(e, kind) {
      const cap = (kind === 'audio' || kind === 'video') ? 64 * 1024 * 1024 : 16 * 1024 * 1024;
      if ((e.size || 0) <= cap) return true;
      return await this.confirm('Large file',
        `${e.name}: ${this.fmtBytes(e.size)}, loaded whole into the browser.`, 'Preview anyway');
    },

    async pvMediaError() {
      // Streaming failed before a blob was tried. On an encrypted volume the
      // likeliest cause is a missing session cookie (this browser still holds
      // the token, which only a fetch can send), so load the file whole, once.
      const e = this._pvEntry;
      if (e && !this._pvFellBack && this.pvUrl && !this.pvUrl.startsWith('blob:')
          && this.expVol && this._tok(this.expVol.id)) {
        this._pvFellBack = true;
        if (await this._pvBlob(e, this.pvKind, this._fileUrl(this.expPath, e.name, true))) return;
      }
      this.pvErr = `${this.pvName} could not be decoded by this browser. ` +
        'Download it to play locally.';
    },

    // Wrap marked's output in a document the sandbox can render.
    //
    // The iframe is sandbox="" (no allow-scripts), so nothing in here
    // executes. The CSP closes the remaining gap: sandboxing does NOT stop
    // subresource loads, so a markdown file carrying ![](http://tracker/x)
    // would otherwise phone home the moment someone previewed it. default-src
    // 'none' with img-src data: keeps inline data images working and blocks
    // every off-box fetch. This is why the manager ships no HTML sanitiser --
    // the sandbox plus this CSP is the stronger of the two options.
    _mdDoc(md) {
      let body;
      try {
        body = marked.parse(md, { gfm: true, breaks: false });
      } catch (err) {
        body = '<p>Could not render markdown.</p>';
      }
      return '<!doctype html><html><head><meta charset="utf-8">'
        + '<meta http-equiv="Content-Security-Policy" content="'
        + "default-src 'none'; style-src 'unsafe-inline'; img-src data:\">"
        + '<style>'
        + 'body{font:14px/1.6 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;'
        + 'color:#212529;margin:0;padding:1rem 1.25rem;text-align:left;}'
        + 'h1,h2,h3{margin:1.2em 0 .5em;line-height:1.25;}'
        + 'h1{font-size:1.6rem;}h2{font-size:1.3rem;}h3{font-size:1.1rem;}'
        + 'h1,h2{border-bottom:1px solid #dee2e6;padding-bottom:.25em;}'
        + 'code{background:#f1f3f5;padding:.15em .35em;border-radius:3px;'
        + 'font-size:.875em;}'
        + 'pre{background:#f8f9fa;border:1px solid #e9ecef;border-radius:6px;'
        + 'padding:.75rem;overflow:auto;}pre code{background:none;padding:0;}'
        + 'blockquote{margin:0 0 1em;padding:.1em 1em;border-left:4px solid #dee2e6;'
        + 'color:#6c757d;}'
        + 'table{border-collapse:collapse;margin:1em 0;}'
        + 'th,td{border:1px solid #dee2e6;padding:.35rem .6rem;}'
        + 'th{background:#f8f9fa;}img{max-width:100%;}'
        + 'a{color:#0d6efd;}hr{border:0;border-top:1px solid #dee2e6;}'
        + '</style></head><body>' + body + '</body></html>';
    },

    // -- text editor --------------------------------------------------------
    _authHeaders(vid) {
      const t = this._tok(vid);
      const h = { 'X-Aloelite': '1' };
      if (t) h['X-Aloelite-Token'] = t;
      return h;
    },

    _fileUrl(dir, name, inline) {
      const p = (dir === '/' ? '' : dir) + '/' + name;
      return `${this.apiBase}/volumes/${this.expVol.id}/files/download` +
        `?path=${encodeURIComponent(p)}${inline ? '&inline=1' : ''}`;
    },

    async _fetchText(dir, name) {
      const r = await fetch(this._fileUrl(dir, name, true),
        { headers: this._authHeaders(this.expVol.id) });
      if (!r.ok) throw new Error(`load failed (${r.status})`);
      return await r.text();
    },

    // Extension -> Prism language id, for the languages bundled in
    // static/prism.js. An extension absent from here simply gets no
    // highlighting; it is never an error.
    _LANGS: {
      js: 'javascript', mjs: 'javascript', cjs: 'javascript', jsx: 'javascript',
      ts: 'typescript', tsx: 'typescript', json: 'json', jsonl: 'json',
      py: 'python', pyi: 'python', rb: 'ruby', php: 'php', pl: 'perl', pm: 'perl',
      lua: 'lua', rs: 'rust', go: 'go', c: 'c', h: 'c', cc: 'c', cpp: 'c', hpp: 'c',
      java: 'java', sql: 'sql', sh: 'bash', bash: 'bash', zsh: 'bash', fish: 'bash',
      yaml: 'yaml', yml: 'yaml', toml: 'toml', ini: 'ini', cfg: 'ini', conf: 'ini',
      properties: 'properties', env: 'bash', css: 'css', scss: 'css', less: 'css',
      html: 'markup', htm: 'markup', xml: 'markup', svg: 'markup', plist: 'markup',
      md: 'markdown', markdown: 'markdown', diff: 'diff', patch: 'diff',
      dockerfile: 'docker', gitignore: 'git', gitattributes: 'git',
    },

    // Above this, re-highlighting the whole buffer on every keystroke stops
    // being free -- the overlay re-parses the entire file each time. Past the
    // cap the editor degrades to the plain textarea it has always been.
    _HL_CAP: 100 * 1024,

    _langFor(name) {
      const base = name.toLowerCase();
      const ext = /\./.test(base.replace(/^\./, '')) ? base.split('.').pop() : base;
      const lang = this._LANGS[ext];
      return (lang && window.Prism && Prism.languages[lang]) ? lang : '';
    },

    get edIsMd() { return this._RE_MD.test(this.edName); },

    // Highlight only when we know the language AND the file is small enough.
    get edHl() {
      return !!this.edLang && this.edText.length <= this._HL_CAP;
    },

    get edHtml() {
      if (!this.edHl) return '';
      let html;
      try {
        html = Prism.highlight(this.edText, Prism.languages[this.edLang], this.edLang);
      } catch (err) {
        // Highlighting is a nicety; the file still has to be editable. Drop to
        // the plain layer for the rest of this session rather than leaving the
        // overlay showing nothing.
        this.edLang = '';
        return '';
      }
      // A <pre> gives its final newline no height, so a buffer ending in one
      // leaves the highlight layer a line shorter than the textarea and the
      // two scroll out of step. Pad it back.
      if (this.edText.endsWith('\n')) html += '\n';
      return html;
    },

    get edMdDoc() { return this.edIsMd ? this._mdDoc(this.edText) : ''; },

    edMdButtons: [
      { title: 'Bold', label: '<b>B</b>', op: 'bold' },
      { title: 'Italic', label: '<i>I</i>', op: 'italic' },
      { title: 'Heading', label: 'H', op: 'head' },
      { title: 'Link', label: '&#128279;', op: 'link' },
      { title: 'Bullet list', label: '&bull;&nbsp;', op: 'ul' },
      { title: 'Numbered list', label: '1.', op: 'ol' },
      { title: 'Quote', label: '&rdquo;', op: 'quote' },
      { title: 'Inline code', label: '&lt;/&gt;', op: 'code' },
      { title: 'Code block', label: '&#9744;', op: 'fence' },
      { title: 'Checklist', label: '&#9745;', op: 'task' },
    ],

    edSetView(m) {
      this.edView = m;
      if (m !== 'preview') this.$nextTick(() => this.$refs.edTa?.focus());
    },

    // The highlight layer scrolls with the textarea. Both wrap identically
    // (see the shared rule in admin.html), so only the vertical offset moves.
    edSyncScroll() {
      const ta = this.$refs.edTa, pre = this.$refs.edPre;
      if (ta && pre) { pre.scrollTop = ta.scrollTop; pre.scrollLeft = ta.scrollLeft; }
    },

    async edOpen(e) {
      if (e.size > 2 * 1024 * 1024) {
        const ok = await this.confirm('Large file',
          `${e.name}: ${this.fmtBytes(e.size)}, loaded whole into the browser.`, 'Open anyway');
        if (!ok) return;
      }
      this.edOpenPath(this.expPath, e.name);
    },

    async edOpenPath(dir, name) {
      this.edErr = ''; this.edBusy = true;
      this.edName = name; this.edDir = dir;
      this.edLang = this._langFor(name);
      this.edView = 'edit';
      try {
        this.edText = this.edLoaded = await this._fetchText(dir, name);
        this._noteRecent(dir, name);
        this._modal('edModal').show();
        this.$nextTick(() => this.edSyncScroll());
      } catch (err) { this.toast(`Could not open ${name}: ${err.message}`, false); }
      this.edBusy = false;
    },

    // -- markdown editing: selection surgery on the textarea ----------------
    // Deliberately not an editor library. Everything below is setRangeText
    // plus cursor bookkeeping, which is the whole cost of the Keep-tier
    // feature set; a real rich editor would be two orders of magnitude more
    // code and a second engine to vendor.
    _edSel() {
      const ta = this.$refs.edTa;
      return { ta, s: ta.selectionStart, e: ta.selectionEnd,
               sel: this.edText.slice(ta.selectionStart, ta.selectionEnd) };
    },

    _edApply(text, selStart, selEnd) {
      const ta = this.$refs.edTa;
      this.edText = text;
      this.$nextTick(() => {
        ta.focus();
        ta.selectionStart = selStart;
        ta.selectionEnd = selEnd === undefined ? selStart : selEnd;
        this.edSyncScroll();
      });
    },

    // Wrap the selection, or drop the markers at the caret ready to type in.
    _edWrap(before, after) {
      const { s, e, sel } = this._edSel();
      const text = this.edText.slice(0, s) + before + sel + after + this.edText.slice(e);
      if (sel) this._edApply(text, s + before.length, s + before.length + sel.length);
      else this._edApply(text, s + before.length);
    },

    // Prefix every line the selection touches. `fn` receives the 0-based
    // index so ordered lists can count.
    _edLines(fn) {
      const { s, e } = this._edSel();
      const start = this.edText.lastIndexOf('\n', s - 1) + 1;
      let end = this.edText.indexOf('\n', e);
      if (end === -1) end = this.edText.length;
      const block = this.edText.slice(start, end).split('\n').map(fn).join('\n');
      this._edApply(this.edText.slice(0, start) + block + this.edText.slice(end),
        start, start + block.length);
    },

    edMd(op) {
      switch (op) {
        case 'bold': return this._edWrap('**', '**');
        case 'italic': return this._edWrap('*', '*');
        case 'code': return this._edWrap('`', '`');
        case 'fence': return this._edWrap('```\n', '\n```');
        case 'link': {
          const { sel } = this._edSel();
          return sel ? this._edWrap('[', '](url)') : this._edWrap('[', '](url)');
        }
        // Toggling: a second press on an already-prefixed block strips it,
        // so the buttons behave like the toggles they look like.
        case 'head': return this._edLines(l =>
          l.startsWith('#') ? l.replace(/^#+\s*/, '') : '## ' + l);
        case 'ul': return this._edLines(l =>
          l.startsWith('- ') ? l.slice(2) : '- ' + l);
        case 'ol': return this._edLines((l, i) =>
          /^\d+\.\s/.test(l) ? l.replace(/^\d+\.\s*/, '') : `${i + 1}. ` + l);
        case 'quote': return this._edLines(l =>
          l.startsWith('> ') ? l.slice(2) : '> ' + l);
        case 'task': return this._edLines(l =>
          /^- \[[ x]\]\s/.test(l) ? l.replace(/^- \[[ x]\]\s*/, '') : '- [ ] ' + l);
      }
    },

    // Tab indents rather than leaving the field. Escape still exits the
    // textarea, so this does not trap keyboard users in the editor.
    edTab(ev) {
      const { s, e, sel } = this._edSel();
      if (sel.includes('\n')) {
        return this._edLines(l => ev.shiftKey ? l.replace(/^ {1,2}/, '') : '  ' + l);
      }
      if (ev.shiftKey) {
        const start = this.edText.lastIndexOf('\n', s - 1) + 1;
        if (/^ {1,2}/.test(this.edText.slice(start))) {
          const cut = this.edText.slice(start).match(/^ {1,2}/)[0].length;
          return this._edApply(
            this.edText.slice(0, start) + this.edText.slice(start + cut),
            Math.max(start, s - cut));
        }
        return;
      }
      this._edApply(this.edText.slice(0, s) + '  ' + this.edText.slice(e), s + 2);
    },

    // Enter continues a list. An empty item ends the list instead, which is
    // the behaviour every notes app has trained people to expect.
    edEnter(ev) {
      if (!this.edIsMd || ev.shiftKey) return;
      const { s, e } = this._edSel();
      if (s !== e) return;
      const start = this.edText.lastIndexOf('\n', s - 1) + 1;
      const line = this.edText.slice(start, s);
      const m = line.match(/^(\s*)(-\s\[[ x]\]\s|[-*+]\s|(\d+)\.\s)/);
      if (!m) return;
      ev.preventDefault();
      // "- " and nothing after it: the user is done with the list.
      if (line.slice(m[0].length).trim() === '') {
        return this._edApply(
          this.edText.slice(0, start) + this.edText.slice(s), start);
      }
      const next = m[3]
        ? `${m[1]}${parseInt(m[3], 10) + 1}. `
        : m[1] + m[2].replace('[x]', '[ ]');
      this._edApply(this.edText.slice(0, s) + '\n' + next + this.edText.slice(s),
        s + 1 + next.length);
    },

    async edNew() {
      const name = await this.ask('New file', '', 'Create');
      if (!name) return;
      this.edErr = ''; this.edName = name; this.edDir = this.expPath;
      this.edText = ''; this.edLoaded = null;  // null: Save enabled even when empty
      this.edLang = this._langFor(name);
      this.edView = 'edit';
      this._modal('edModal').show();
    },

    async edSave() {
      if (this.edBusy || this.edText === this.edLoaded) return;
      this.edBusy = true; this.edErr = '';
      try {
        const fd = new FormData();
        fd.append('file', new File([this.edText], this.edName, { type: 'text/plain' }));
        const r = await fetch(
          `${this.apiBase}/volumes/${this.expVol.id}/files/upload?path=${encodeURIComponent(this.edDir)}`,
          { method: 'POST', body: fd, headers: this._authHeaders(this.expVol.id) });
        if (!r.ok) {
          const d = await r.json().catch(() => null);
          this.edErr = d?.error || `save failed (${r.status})`;
        } else {
          this.edLoaded = this.edText;
          this._noteRecent(this.edDir, this.edName);
          this.toast(`Saved ${this.edName}`);
          this.loadFiles();
        }
      } catch { this.edErr = 'Could not reach API.'; }
      this.edBusy = false;
    },

    async edClose() {
      if (this.edText !== this.edLoaded) {
        const ok = await this.confirm('Discard changes?',
          `${this.edName} has unsaved edits.`, 'Discard', true, 'Keep editing');
        if (!ok) return;
      }
      this._modal('edModal').hide();
    },

    // -- sketch pad ---------------------------------------------------------
    // signature_pad does the part that is genuinely fiddly: pointer capture,
    // stylus pressure -> stroke width, and bezier smoothing between samples.
    // Everything here is the shell around it. Output is SVG because
    // canPreview() already renders .svg through the image path, so a saved
    // sketch is viewable immediately and stays scalable; SVG in an <img>
    // cannot execute script, so it needs no special handling.
    skOpen() {
      this.skErr = '';
      this.skDir = this.expPath;
      // Sizing happens on shown.bs.modal (wired in init), NOT here and not in
      // $nextTick: the modal fades in, so for the length of that transition
      // the canvas still measures 0 wide and the backing store would be
      // allocated at 0x0 -- strokes register but nothing rasterises and the
      // saved SVG comes out empty.
      this._modal('skModal').show();
    },

    _skInit() {
      const canvas = this.$refs.skCanvas;
      if (!canvas) return;
      this._skResize(canvas);
      if (!this._pad) {
        this._pad = new SignaturePad(canvas, {
          backgroundColor: 'rgba(0,0,0,0)',   // transparent: the grid shows through
          penColor: this.skColor,
        });
        // Re-measure on rotate/resize. Sizing a canvas clears it, so the
        // strokes are lifted out and put back around the change.
        window.addEventListener('resize', () => {
          if (!document.getElementById('skModal').classList.contains('show')) return;
          const data = this._pad.toData();
          this._skResize(canvas);
          this._pad.clear();
          if (data.length) this._pad.fromData(data);
        });
      }
      this.skSetSize();
      this._pad.clear();
    },

    // Back the canvas with devicePixelRatio pixels so strokes are not soft on
    // a HiDPI screen, then scale the context so drawing stays in CSS units.
    _skResize(canvas) {
      const ratio = Math.max(window.devicePixelRatio || 1, 1);
      this._padRatio = ratio;
      canvas.width = canvas.offsetWidth * ratio;
      canvas.height = canvas.offsetHeight * ratio;
      canvas.getContext('2d').scale(ratio, ratio);
    },

    skSetColor(c) {
      this.skColor = c;
      if (this._pad) this._pad.penColor = c;
    },

    skSetSize() {
      if (!this._pad) return;
      // A pen reports pressure, so keep a min/max spread for it; the ratio
      // holds across sizes so thin stays expressive and thick stays smooth.
      this._pad.minWidth = this.skSize * 0.5;
      this._pad.maxWidth = this.skSize * 1.2;
    },

    skUndo() {
      if (!this._pad) return;
      const data = this._pad.toData();
      if (!data.length) return;
      data.pop();
      this._pad.clear();
      if (data.length) this._pad.fromData(data);
    },

    skClear() { this._pad?.clear(); },

    async skSave() {
      if (!this._pad || this.skBusy) return;
      if (this._pad.isEmpty()) { this.skErr = 'Nothing drawn yet.'; return; }
      const stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
      const name = await this.ask('Save sketch', `sketch-${stamp}.svg`, 'Save');
      if (!name) return;
      this.skBusy = true; this.skErr = '';
      try {
        // toDataURL hands back a base64 data: URL; fetch is the shortest
        // correct way back to bytes (no manual atob/charCode loop).
        const url = this._pad.toDataURL('image/svg+xml');
        const blob = await (await fetch(url)).blob();
        const fd = new FormData();
        fd.append('file', new File([blob], name, { type: 'image/svg+xml' }));
        const r = await fetch(
          `${this.apiBase}/volumes/${this.expVol.id}/files/upload?path=${encodeURIComponent(this.skDir)}`,
          { method: 'POST', body: fd, headers: this._authHeaders(this.expVol.id) });
        if (!r.ok) {
          const d = await r.json().catch(() => null);
          this.skErr = d?.error || `save failed (${r.status})`;
        } else {
          this.toast(`Saved ${name}`);
          this._pad.clear();
          this._modal('skModal').hide();
          this.loadFiles();
        }
      } catch { this.skErr = 'Could not reach API.'; }
      this.skBusy = false;
    },

    async skClose() {
      if (this._pad && !this._pad.isEmpty()) {
        const ok = await this.confirm('Discard sketch?',
          'This sketch has not been saved.', 'Discard', true, 'Keep drawing');
        if (!ok) return;
        this._pad.clear();
      }
      this._modal('skModal').hide();
    },

    // -- utility bar ---------------------------------------------------------
    setUtil(mode) {
      this.utilMode = mode;
      try { localStorage.setItem('aloe_util', mode); } catch {}
      const id = mode === 'paste' ? 'utilPaste' : 'expFilter';
      this.$nextTick(() => document.getElementById(id)?.focus());
    },

    // -- paste bin (phone <-> desktop text drop; lives in /pastes) ----------
    // keepText: opened from the utility bar, whose input shares pbText.
    async openPastes(keepText = false) {
      this.pbErr = ''; if (!keepText) this.pbText = '';
      this._modal('pbModal').show();
      await this.pbRefresh();
    },

    async pbRefresh() {
      this.pbBusy = true; this.pbEntries = [];
      try {
        const r = await this.api('GET',
          `/volumes/${this.expVol.id}/files?path=${encodeURIComponent('/pastes')}`);
        if (r.ok) {
          const files = r.data.filter(e => e.type === 'file')
            .sort((a, b) => b.mtime - a.mtime).slice(0, 50);
          // inline previews for the newest few small ones
          for (const e of files.slice(0, 10)) {
            if (e.size <= 16384) {
              try {
                const t = await this._fetchText('/pastes', e.name);
                e.preview = t.slice(0, 120).replace(/\s+/g, ' ');
              } catch { /* name-only row */ }
            }
          }
          this.pbEntries = files;
        }
        // 404/409: no /pastes folder yet — an empty list is the right answer
      } catch { this.pbErr = 'Could not reach API.'; }
      this.pbBusy = false;
    },

    async pbSave() {
      if (!this.pbText.trim()) return;
      this.pbBusy = true; this.pbErr = '';
      try {
        // best-effort mkdir; 409/500 "exists" is fine
        await this.api('POST',
          `/volumes/${this.expVol.id}/files/mkdir?path=${encodeURIComponent('/pastes')}`);
        const ts = new Date().toISOString().replace(/[:T]/g, '-').slice(0, 19);
        const fd = new FormData();
        fd.append('file', new File([this.pbText], `paste-${ts}.txt`, { type: 'text/plain' }));
        const r = await fetch(
          `${this.apiBase}/volumes/${this.expVol.id}/files/upload?path=${encodeURIComponent('/pastes')}`,
          { method: 'POST', body: fd, headers: this._authHeaders(this.expVol.id) });
        if (!r.ok) {
          const d = await r.json().catch(() => null);
          this.pbErr = d?.error || `save failed (${r.status})`;
          // saved from the utility bar, the dialog that shows pbErr is closed
          if (!document.getElementById('pbModal').classList.contains('show')) this.toast(this.pbErr, false);
        } else {
          this.pbText = '';
          this.toast('Paste saved to /pastes');
          if (document.getElementById('pbModal').classList.contains('show')) await this.pbRefresh();
          if (this.expPath === '/pastes') await this.loadFiles();
        }
      } catch { this.pbErr = 'Could not reach API.'; }
      this.pbBusy = false;
    },

    async pbCopy(e) {
      try {
        const t = await this._fetchText('/pastes', e.name);
        await this.copyText(t);
        this.toast('Copied to clipboard');
      } catch { this.toast('Copy failed', false); }
    },

    async pbDelete(e) {
      const r = await this.api('DELETE',
        `/volumes/${this.expVol.id}/files?path=${encodeURIComponent('/pastes/' + e.name)}`);
      if (!r.ok) this.toast(r.data?.error || 'delete failed', false);
      await this.pbRefresh();
    },

    async copyText(t) {
      // navigator.clipboard needs a secure context; a VPN'd http:// origin
      // isn't one, so fall back to the selection-based path
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(t);
        return;
      }
      const ta = document.createElement('textarea');
      ta.value = t;
      ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.focus(); ta.select();
      try { document.execCommand('copy'); } finally { ta.remove(); }
    },

    async expUpload(ev) {
      const files = [...ev.target.files];
      ev.target.value = '';
      if (!files.length) return;
      this.expBusy = true; this.expErr = '';
      await this._uploadBatch(files, this.expPath);
      this.expBusy = false;
      this.loadFiles();
    },

    // One selection or drop into one folder goes up as one upload, so the
    // history has one event for it. The host's max_upload_size can split
    // it: a group is kept under the limit, with room for the form's own
    // bytes around each file.
    async _uploadBatch(files, dirPath) {
      const send = [];
      for (const f of files) if (await this._uploadable(f)) send.push(f);
      const groups = [];
      let cur = [], size = 0;
      for (const f of send) {
        const cost = f.size + 1024;
        if (cur.length && this.maxUpload && size + cost > this.maxUpload) {
          groups.push(cur); cur = []; size = 0;
        }
        cur.push(f); size += cost;
      }
      if (cur.length) groups.push(cur);
      for (const g of groups) await this._uploadXhr(g, dirPath);
    },

    // false for a file that is not sent: too large, or imported instead
    async _uploadable(file) {
      if (this._tooLarge(file)) return false;
      // Courtesy guard: an aloelite file dropped into a volume is usually an
      // import aimed at the wrong zone — but storing it as content is legal.
      // Not offered where the host does not let this person import a drive.
      if (this.can('import_drive') && /\.(sqlite|fs|aloe)$/i.test(file.name)) {
        const head = new Uint8Array(await file.slice(0, 16).arrayBuffer());
        const magic = 'SQLite format 3\u0000';
        if (String.fromCharCode(...head) === magic) {
          // both outcomes are legitimate, so name them on the buttons rather
          // than making the user decode OK/Cancel
          const imp = await this.confirm('That looks like a drive',
            `"${file.name}" is an aloelite drive. Import it as its own ` +
            'drive, or store it as an ordinary file inside this volume?',
            'Import it', false, 'Store as a file');
          if (imp) { await this._importFile(file); return false; }
        }
      }
      return true;
    },

    // The tray's row for an upload: its files, where they go, its progress.
    // A failed row stays, with Retry, until it is dismissed: a toast is gone
    // before a phone's owner looks back at the page.
    _uploadXhr(files, dirPath) {
      const vol = this.expVol;
      const label = files.length === 1 ? files[0].name : `${files.length} files`;
      return new Promise(res => {
        const id = Date.now() + Math.random();
        uploadFiles.set(id, files);
        this.expUploads.push({ id, name: label, pct: 0,
          dir: dirPath, vol: vol.id, failed: false, err: '' });
        const item = this.expUploads[this.expUploads.length - 1]; // proxied ref
        this._uploadAwake();
        const fail = msg => {
          item.failed = true; item.err = msg;
          this.expErr = msg; this.toast(msg, false);
          this._uploadAwake(); res(false);
        };
        const xhr = new XMLHttpRequest();
        xhr.open('POST',
          `${this.apiBase}/volumes/${vol.id}/files/upload?path=${encodeURIComponent(dirPath)}`);
        xhr.setRequestHeader('X-Aloelite', '1');
        const xt = this._tok(vol.id);
        if (xt) xhr.setRequestHeader('X-Aloelite-Token', xt);
        xhr.upload.onprogress = e => {
          if (e.lengthComputable) item.pct = Math.round(e.loaded / e.total * 100);
        };
        xhr.onload = () => {
          if (xhr.status >= 200 && xhr.status < 300) {
            this._uploadDrop(item.id);
            this.toast(files.length === 1 ? `Uploaded ${label}` : `${label} uploaded`);
            res(true);
          } else {
            let d = null; try { d = JSON.parse(xhr.responseText); } catch {}
            fail(d?.error || `upload of ${label} failed`);
          }
        };
        xhr.onerror = () => fail('Could not reach API.');
        const fd = new FormData();
        for (const f of files) fd.append('file', f);
        xhr.send(fd);
      });
    },

    // Send a failed upload again, whole. Files of it that had arrived are
    // stored again as the same bytes, which the volume keeps once (chunks
    // are stored by their hash).
    async expRetry(u) {
      const files = uploadFiles.get(u.id);
      this._uploadDrop(u.id);
      // the tray offers Retry only while the row's volume is open
      if (!files || this.expVol?.id !== u.vol) return;
      const ok = await this._uploadXhr(files, u.dir);
      if (ok && this.expPath === u.dir) this.loadFiles();
    },

    expDismiss(u) { this._uploadDrop(u.id); },

    _uploadDrop(id) {
      uploadFiles.delete(id);
      this.expUploads = this.expUploads.filter(x => x.id !== id);
      this._uploadAwake();
    },

    // A phone that locks its screen stops the page's uploads. While one is
    // under way the page asks to keep the screen on, where the browser can.
    async _uploadAwake() {
      const busy = this.expUploads.some(u => !u.failed);
      if (busy && !uploadWake && navigator.wakeLock) {
        try { uploadWake = await navigator.wakeLock.request('screen'); }
        catch { uploadWake = null; }
        uploadWake?.addEventListener('release', () => { uploadWake = null; });
      } else if (!busy && uploadWake) {
        const w = uploadWake; uploadWake = null;
        try { await w.release(); } catch {}
      }
    },

    async expDrop(ev) {
      this.expBusy = true; this.expErr = '';
      const items = [...(ev.dataTransfer.items || [])];
      const entries = items.map(i => i.webkitGetAsEntry && i.webkitGetAsEntry()).filter(Boolean);
      const plain = [...ev.dataTransfer.files];
      // folder -> its files; each folder's files are one upload
      const byDir = new Map();
      if (entries.length) {
        for (const e of entries) await this._dropEntry(e, this.expPath, byDir);
      } else if (plain.length) {
        byDir.set(this.expPath, plain);
      }
      for (const [dir, files] of byDir) await this._uploadBatch(files, dir);
      this.expBusy = false;
      this.loadFiles();
    },

    async _dropEntry(entry, dirPath, byDir) {
      if (entry.isFile) {
        const file = await new Promise((res, rej) => entry.file(res, rej));
        if (!byDir.has(dirPath)) byDir.set(dirPath, []);
        byDir.get(dirPath).push(file);
        return;
      }
      const sub = (dirPath === '/' ? '' : dirPath) + '/' + entry.name;
      await this.api('POST',
        `/volumes/${this.expVol.id}/files/mkdir?path=${encodeURIComponent(sub)}`);
      const reader = entry.createReader();
      // readEntries returns batches; loop until empty
      for (;;) {
        const batch = await new Promise((res, rej) => reader.readEntries(res, rej));
        if (!batch.length) break;
        for (const child of batch) await this._dropEntry(child, sub, byDir);
      }
    },

    fmtBytes(n) {
      if (n < 1024) return `${n} B`;
      if (n < 1048576) return `${(n / 1024).toFixed(1)} KB`;
      if (n < 1073741824) return `${(n / 1048576).toFixed(1)} MB`;
      if (n < 1099511627776) return `${(n / 1073741824).toFixed(2)} GB`;
      return `${(n / 1099511627776).toFixed(2)} TB`;
    },

    // Compact by default — the full toLocaleString ate three lines per row on
    // a phone, and the year is noise for a file touched this year. The exact
    // stamp stays available as the cell's title / in stat.
    fmtTime(ts) {
      if (!ts) return '';
      const d = new Date(ts * 1000), now = new Date();
      if (d.toDateString() === now.toDateString()) {
        return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
      }
      return d.toLocaleDateString([], d.getFullYear() === now.getFullYear()
        ? { month: 'short', day: 'numeric' }
        : { year: 'numeric', month: 'short', day: 'numeric' });
    },

    fmtTimeFull(ts) { return ts ? new Date(ts * 1000).toLocaleString() : ''; },

    // For a history: the time of day always, and the date unless it is today.
    fmtWhen(ts) {
      if (!ts) return '';
      const d = new Date(ts * 1000), now = new Date();
      const time = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
      if (d.toDateString() === now.toDateString()) return time;
      const date = d.toLocaleDateString([], d.getFullYear() === now.getFullYear()
        ? { month: 'short', day: 'numeric' }
        : { year: 'numeric', month: 'short', day: 'numeric' });
      return `${date}, ${time}`;
    },
  };
}
