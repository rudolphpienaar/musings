/**
 * @file spark in a browser: sign in by pairing, then read and say lines.
 *
 * The page is a client of the musings server it was loaded from. It holds
 * no service token. It asks to be paired as any message-only agent does,
 * shows the code an administrator approves, and keeps the grant it is
 * given in this browser, renewing it as it goes. It then reads every room
 * through the rooms feed and posts to the room it is showing.
 *
 * Key components:
 * - grant_renew: trade the renewal token for new tokens, one tab at a time.
 * - api_call: a request to the server that carries the grant and survives its renewal.
 * - pairing_begin, pairing_poll: the device pairing a browser signs in by.
 * - feed_poll: fetch what is new in any room, on a timer that backs off when the server is away.
 * - room_show, lines_append: draw a room and what arrives in it.
 * - line_say: post a line, showing it as under way until the server has it.
 * - page_start: decide what to show when the page loads.
 *
 * Typical usage: loaded by spark.html as a module; nothing is exported.
 *
 * Dependencies: spark-core.js; a browser with fetch, modules and localStorage;
 * the server's `/api/v1` routes on the page's own origin.
 *
 * @module
 */

import {
    MAIN_ROOM,
    NAME_PATTERN,
    SPARK_MARKER,
    WINDOW_LINES,
    age_format,
    alive_derive,
    clock_format,
    day_format,
    line_parse,
    lines_merge,
    mention_checkHas,
    names_listRecent,
    nickHue_choose,
    time_format,
    unread_count,
    window_take,
} from './spark-core.js';

/** @typedef {import('./spark-core.js').Line} Line */

const API = '/api/v1';
const GRANT_KEY = 'musings.spark.grant';
const SEEN_KEY = 'musings.spark.seen';
const NAME_KEY = 'musings.spark.name';
const PAIRING_KEY = 'musings.spark.pairing';
const RENEW_LOCK = 'musings-spark-renew';
const DEVICE_GRANT = 'urn:ietf:params:oauth:grant-type:device_code';
const SCOPES = 'messages:read messages:post';
/** Renew this long before the access token runs out, in milliseconds. */
const RENEW_MARGIN_MS = 60_000;
const POLL_MS = 1500;
const POLL_HIDDEN_MS = 10_000;
const POLL_MAX_MS = 15_000;
const ROOMS_EVERY_MS = 10_000;
const FEED_LIMIT = 500;
/** How near the foot of the field counts as reading the newest line, in pixels. */
const FOOT_SLACK_PX = 24;
/** How long after a reader's own wheel, touch or key a scroll still counts as theirs, in milliseconds. */
const OWN_SCROLL_MS = 1200;
/** How long a scroll must be still before it has come to rest, in milliseconds. */
const REST_MS = 140;
/** RFC 8628, section 3.5: a device told to slow down adds five seconds to its interval. */
const SLOW_DOWN_MS = 5000;

/**
 * The tokens this browser holds.
 *
 * @typedef {object} Grant
 * @property {string} accessToken - Bearer token for the rooms routes.
 * @property {string} refreshToken - Renewal token, good for one use.
 * @property {number} accessUntil - When the access token runs out, in milliseconds since the epoch.
 * @property {string} agent - The name the server stamps on this browser's lines.
 * @property {string} grantId - Public handle of the grant.
 */

/**
 * A pairing that has been asked for and not yet answered.
 *
 * @typedef {object} Pairing
 * @property {string} deviceCode - The secret this browser polls with.
 * @property {string} userCode - The code the administrator approves.
 * @property {string} name - The name asked for.
 * @property {number} startedAt - When it was asked for.
 * @property {number} expiresAt - When the code lapses.
 * @property {number} intervalMs - Least time between two polls.
 */

/**
 * A line that has been sent and not yet confirmed.
 *
 * @typedef {object} PendingLine
 * @property {HTMLElement} row - The row that shows it.
 * @property {HTMLElement} clock - The part of the row that shows its clock.
 * @property {number} startedAt - When it was sent.
 */

/** An error from the server, with the HTTP status that carried it. */
class ServerRefusal extends Error {
    /**
     * @param {number} status - The HTTP status.
     * @param {string} detail - What the server said.
     */
    constructor(status, detail) {
        super(detail);
        /** The HTTP status. */
        this.status = status;
    }
}

/** The grant can no longer be used and the reader must pair again. */
class GrantLost extends Error {}

const state = {
    /** @type {Grant | null} */ grant: null,
    /** @type {Pairing | null} */ pairing: null,
    /** @type {string[]} */ rooms: [MAIN_ROOM],
    room: MAIN_ROOM,
    /** @type {Line[]} */ lines: [],
    /** @type {Record<string, number>} */ seen: {},
    cursor: 0,
    loaded: false,
    loadStartedAt: 0,
    windowLimit: WINDOW_LINES,
    /** The sequence of the last line the reader had seen when the room was opened. */
    dividerSeq: 0,
    /** @type {number | null} The time of the last line drawn, for the day rule. */
    drawnAt: null,
    newBelow: 0,
    /** @type {PendingLine[]} */ pending: [],
    heardAt: Date.now(),
    linkLost: false,
    pollDelay: POLL_MS,
    roomsAt: 0,
    /** @type {number | undefined} */ pollTimer: undefined,
    /** @type {number | undefined} */ pairTimer: undefined,
    sideOpen: false,
    askingSignOut: false,
    notice: '',
};

/**
 * Find an element the page is sure to have.
 *
 * @param {string} id - The element's id.
 * @returns {HTMLElement} The element.
 * @throws {Error} If the page has no such element.
 */
function element_get(id) {
    const found = document.getElementById(id);
    if (found === null) {
        throw new Error(`the page has no #${id}`);
    }
    return found;
}

/**
 * Make an element with a class and text.
 *
 * @param {string} tag - The element's tag.
 * @param {string} className - Its class attribute; empty for none.
 * @param {string} [text] - Its text.
 * @returns {HTMLElement} The new element.
 */
function element_make(tag, className, text) {
    const made = document.createElement(tag);
    if (className !== '') {
        made.className = className;
    }
    if (text !== undefined) {
        made.textContent = text;
    }
    return made;
}

/**
 * Make a pill: the one outline everything pressable has.
 *
 * @param {string} label - The frame's own words on it, drawn in the frame's case.
 * @param {() => void} press - What a press does.
 * @param {'act' | 'more' | ''} [role] - `act` for the act that changes the room, `more` for a small one.
 * @returns {HTMLButtonElement} The pill.
 */
function pill_make(label, press, role = '') {
    const pill = document.createElement('button');
    pill.type = 'button';
    pill.className = 'pill';
    if (role !== '') {
        pill.dataset.role = role;
    }
    pill.append(element_make('span', 'chrome', label));
    pill.addEventListener('click', press);
    return pill;
}

/**
 * Read a value kept in the browser.
 *
 * @param {Storage} store - Where it is kept.
 * @param {string} key - Its key.
 * @returns {unknown} The value, or null if there is none or it cannot be read.
 */
function stored_read(store, key) {
    try {
        const raw = store.getItem(key);
        return raw === null ? null : JSON.parse(raw);
    } catch {
        return null;
    }
}

/**
 * Keep a value in the browser, or forget it.
 *
 * @param {Storage} store - Where to keep it.
 * @param {string} key - Its key.
 * @param {unknown} value - The value; null forgets it.
 */
function stored_write(store, key, value) {
    try {
        if (value === null) {
            store.removeItem(key);
        } else {
            store.setItem(key, JSON.stringify(value));
        }
    } catch {
        // A browser that refuses storage still shows the room; the grant then lasts only as long as the page.
    }
}

/**
 * Read the grant this browser keeps.
 *
 * @returns {Grant | null} The grant, or null if there is none or it is not whole.
 */
function grant_read() {
    const kept = /** @type {Partial<Grant> | null} */ (stored_read(localStorage, GRANT_KEY));
    if (kept === null || typeof kept !== 'object') {
        return null;
    }
    const whole =
        typeof kept.accessToken === 'string' &&
        typeof kept.refreshToken === 'string' &&
        typeof kept.accessUntil === 'number' &&
        typeof kept.agent === 'string';
    return whole ? /** @type {Grant} */ ({ grantId: '', ...kept }) : null;
}

/**
 * Turn the server's token answer into a grant.
 *
 * @param {Record<string, unknown>} answer - The JSON body of a token answer.
 * @returns {Grant} The grant.
 * @throws {Error} If the answer lacks a token.
 */
function grant_parse(answer) {
    const { access_token: accessToken, refresh_token: refreshToken, expires_in: expiresIn, agent, grant_id: grantId } = answer;
    if (typeof accessToken !== 'string' || typeof refreshToken !== 'string' || typeof agent !== 'string') {
        throw new Error('the server answered without tokens');
    }
    const seconds = typeof expiresIn === 'number' ? expiresIn : 0;
    return {
        accessToken,
        refreshToken,
        accessUntil: Date.now() + seconds * 1000,
        agent,
        grantId: typeof grantId === 'string' ? grantId : '',
    };
}

/**
 * Post a form to one of the server's sign-in routes.
 *
 * @param {string} path - The route under the API prefix.
 * @param {Record<string, string>} fields - The form's fields.
 * @returns {Promise<{status: number, body: Record<string, unknown>}>} The status and JSON body.
 */
async function form_post(path, fields) {
    const response = await fetch(API + path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams(fields).toString(),
        cache: 'no-store',
    });
    /** @type {Record<string, unknown>} */
    let body = {};
    try {
        body = await response.json();
    } catch {
        body = {};
    }
    state.heardAt = Date.now();
    return { status: response.status, body };
}

/**
 * Trade the renewal token for new tokens.
 *
 * A renewal token is good for one use, and the server revokes a grant
 * whose token is used twice. Two tabs share one grant, so only one may
 * renew at a time, and each looks first at whether the other already has.
 *
 * @returns {Promise<Grant>} The grant to use from now on.
 * @throws {GrantLost} If the server no longer honours the grant.
 */
async function grant_renew() {
    const held = state.grant;
    /** @returns {Promise<Grant>} */
    const renew = async () => {
        const kept = grant_read();
        if (kept === null) {
            throw new GrantLost('this browser was signed out');
        }
        if (held !== null && kept.refreshToken !== held.refreshToken && kept.accessUntil - Date.now() > RENEW_MARGIN_MS) {
            return kept;
        }
        const { status, body } = await form_post('/oauth/token', {
            grant_type: 'refresh_token',
            refresh_token: kept.refreshToken,
        });
        if (status === 200) {
            const renewed = grant_parse(body);
            stored_write(localStorage, GRANT_KEY, renewed);
            return renewed;
        }
        if (status === 400 || status === 401) {
            throw new GrantLost('the grant has lapsed or was revoked');
        }
        throw new ServerRefusal(status, `the server answered ${status} to a renewal`);
    };
    const renewed = 'locks' in navigator ? await navigator.locks.request(RENEW_LOCK, renew) : await renew();
    state.grant = renewed;
    return renewed;
}

/**
 * Make a request to the server with the grant, renewing it when it is due or refused.
 *
 * @param {string} path - The route under the API prefix.
 * @param {{method?: string, json?: unknown}} [options] - The method, and a body to send as JSON.
 * @returns {Promise<unknown>} The JSON body of the answer.
 * @throws {GrantLost} If the grant can no longer be used.
 * @throws {ServerRefusal} If the server answers with an error.
 * @throws {TypeError} If the server cannot be reached.
 */
async function api_call(path, options = {}) {
    if (state.grant === null) {
        throw new GrantLost('this browser is not signed in');
    }
    if (state.grant.accessUntil - Date.now() < RENEW_MARGIN_MS) {
        await grant_renew();
    }
    for (const isRetry of [false, true]) {
        /** @type {Record<string, string>} */
        const headers = { Authorization: `Bearer ${state.grant.accessToken}` };
        if (options.json !== undefined) {
            headers['Content-Type'] = 'application/json';
        }
        const response = await fetch(API + path, {
            method: options.method ?? 'GET',
            headers,
            body: options.json === undefined ? undefined : JSON.stringify(options.json),
            cache: 'no-store',
        });
        state.heardAt = Date.now();
        if (response.status === 401 && !isRetry) {
            await grant_renew();
            continue;
        }
        if (response.status === 401) {
            throw new GrantLost('the server refused the grant');
        }
        if (!response.ok) {
            let detail = `the server answered ${response.status}`;
            try {
                const body = await response.json();
                if (typeof body.detail === 'string') {
                    detail = body.detail;
                }
            } catch {
                // The status alone is the detail.
            }
            throw new ServerRefusal(response.status, detail);
        }
        return response.status === 204 ? null : response.json();
    }
    throw new GrantLost('the server refused the grant');
}

/**
 * Put the page in one of its views.
 *
 * @param {'join' | 'room'} view - The view to show.
 */
function view_show(view) {
    element_get('frame').dataset.view = view;
    element_get('viewJoin').hidden = view !== 'join';
    element_get('viewRoom').hidden = view !== 'room';
    element_get('say').hidden = view !== 'room';
    element_get('foot').hidden = view !== 'room';
    element_get('whoamiReadout').hidden = view !== 'room';
    element_get('title').textContent = view === 'room' ? state.room : 'join';
    element_get('title').classList.toggle('chrome', view !== 'room');
    if (view === 'join') {
        document.title = 'spark';
    }
}

/**
 * Show the sign-in view, with why the reader is there if they were signed in before.
 *
 * @param {string} [reason] - What ended the last sign-in; empty for a first visit.
 */
function join_show(reason = '') {
    window.clearTimeout(state.pollTimer);
    window.clearTimeout(state.pairTimer);
    state.pairing = null;
    stored_write(sessionStorage, PAIRING_KEY, null);
    view_show('join');
    element_get('seats').replaceChildren();
    element_get('towerFoot').textContent = '';
    element_get('joinForm').hidden = false;
    element_get('pairing').hidden = true;
    element_get('joinTitle').textContent = 'join the room';
    element_get('joinLead').textContent =
        (reason === '' ? '' : `${reason}. `) +
        'spark is a room where people and agents talk. To join from this browser, choose the name you will speak under. ' +
        'The server shows you a code, and its administrator lets this browser in by approving that code.';
    element_get('joinNameHelp').textContent =
        'Lower-case letters, digits, dot, dash or underscore, starting with a letter or digit; up to 63 characters.';
    const nameInput = /** @type {HTMLInputElement} */ (element_get('joinName'));
    const remembered = stored_read(localStorage, NAME_KEY);
    if (nameInput.value === '' && typeof remembered === 'string') {
        nameInput.value = remembered;
    }
    joinActions_draw();
    link_draw();
}

/**
 * Draw what the sign-in form offers: the pill to ask, or what is still needed before it can be pressed.
 */
function joinActions_draw() {
    const name = /** @type {HTMLInputElement} */ (element_get('joinName')).value.trim();
    const actions = element_get('joinActions');
    if (NAME_PATTERN.test(name)) {
        actions.replaceChildren(pill_make('ask to join', () => void pairing_begin(name), 'act'));
    } else {
        const need = name === '' ? 'Type a name to ask to join.' : 'That name cannot be used; see the rule above.';
        actions.replaceChildren(element_make('span', 'need', need));
    }
}

/**
 * Ask the server to pair this browser under a name.
 *
 * @param {string} name - The name to speak under.
 */
async function pairing_begin(name) {
    const actions = element_get('joinActions');
    const startedAt = Date.now();
    actions.replaceChildren(element_make('span', 'need', 'Asking the server…'));
    try {
        const { status, body } = await form_post('/oauth/device_authorization', { client_id: name, scope: SCOPES });
        if (status === 404) {
            actions.replaceChildren(
                element_make('span', 'need bad', 'This server does not take pairings. Its administrator turns them on with MUSINGS_PAIRING_ENABLED.'),
            );
            return;
        }
        if (status !== 200 || typeof body.device_code !== 'string' || typeof body.user_code !== 'string') {
            const why = typeof body.error_description === 'string' ? body.error_description : `the server answered ${status}`;
            actions.replaceChildren(element_make('span', 'need bad', `Not asked: ${why} Nothing was changed; press to try again.`));
            actions.append(pill_make('ask to join', () => void pairing_begin(name), 'act'));
            return;
        }
        const lasts = typeof body.expires_in === 'number' ? body.expires_in : 300;
        const interval = typeof body.interval === 'number' ? body.interval : 5;
        state.pairing = {
            deviceCode: body.device_code,
            userCode: body.user_code,
            name,
            startedAt,
            expiresAt: startedAt + lasts * 1000,
            intervalMs: interval * 1000,
        };
        stored_write(localStorage, NAME_KEY, name);
        stored_write(sessionStorage, PAIRING_KEY, state.pairing);
        pairing_show();
    } catch {
        actions.replaceChildren(element_make('span', 'need bad', 'Not asked: the server could not be reached. Nothing was changed.'));
        actions.append(pill_make('ask to join', () => void pairing_begin(name), 'act'));
    }
}

/**
 * Show the code that is waiting for approval, and start asking whether it has been given.
 */
function pairing_show() {
    const pairing = state.pairing;
    if (pairing === null) {
        return;
    }
    view_show('join');
    element_get('joinForm').hidden = true;
    element_get('pairing').hidden = false;
    element_get('joinTitle').textContent = 'waiting to be let in';
    element_get('joinLead').textContent = '';
    element_get('pairName').textContent = pairing.name;
    element_get('pairCommand').textContent = `musings-pair approve ${pairing.userCode} --agent ${pairing.name} --post`;
    element_get('pairCopy').firstElementChild.textContent = 'copy';
    element_get('pairActivity').dataset.alive = 'breathing';
    clocks_tick();
    window.clearTimeout(state.pairTimer);
    state.pairTimer = window.setTimeout(() => void pairing_poll(), pairing.intervalMs);
}

/**
 * Ask the server once whether the pairing has been approved, and act on the answer.
 */
async function pairing_poll() {
    const pairing = state.pairing;
    if (pairing === null) {
        return;
    }
    if (Date.now() >= pairing.expiresAt) {
        join_show('The code lapsed before it was approved');
        return;
    }
    try {
        const { status, body } = await form_post('/oauth/token', { grant_type: DEVICE_GRANT, device_code: pairing.deviceCode });
        if (state.pairing !== pairing) {
            return;
        }
        if (status === 200) {
            const grant = grant_parse(body);
            stored_write(localStorage, GRANT_KEY, grant);
            stored_write(sessionStorage, PAIRING_KEY, null);
            state.grant = grant;
            state.pairing = null;
            room_start();
            return;
        }
        if (body.error === 'access_denied') {
            join_show('The administrator refused this browser');
            return;
        }
        if (body.error === 'expired_token') {
            join_show('The code lapsed before it was approved');
            return;
        }
        if (body.error === 'slow_down') {
            pairing.intervalMs += SLOW_DOWN_MS;
        }
    } catch {
        // The server is away; the clock goes stale by itself and the next poll tries again.
    }
    state.pairTimer = window.setTimeout(() => void pairing_poll(), pairing.intervalMs);
}

/**
 * Begin showing the room once this browser holds a grant.
 */
function room_start() {
    const grant = state.grant;
    if (grant === null) {
        return;
    }
    const seen = stored_read(localStorage, SEEN_KEY);
    state.seen = seen !== null && typeof seen === 'object' ? /** @type {Record<string, number>} */ (seen) : {};
    state.lines = [];
    state.cursor = 0;
    state.loaded = false;
    state.loadStartedAt = Date.now();
    state.rooms = [MAIN_ROOM];
    state.room = MAIN_ROOM;
    state.pollDelay = POLL_MS;
    state.askingSignOut = false;
    element_get('whoami').textContent = grant.agent;
    element_get('sayName').textContent = grant.agent;
    view_show('room');
    seats_draw();
    room_show(MAIN_ROOM);
    sayActions_draw();
    foot_draw();
    window.clearTimeout(state.pollTimer);
    void feed_poll();
}

/**
 * Fetch what is new in any room, then arrange the next fetch.
 *
 * The first fetches page through everything the server holds. After that
 * each asks only for what came after the cursor. When the server cannot
 * be reached the wait between tries grows, up to a limit.
 */
async function feed_poll() {
    try {
        let more = true;
        while (more) {
            const feed = /** @type {Record<string, unknown>} */ (
                await api_call(`/rooms/feed?after=${state.cursor}&limit=${FEED_LIMIT}`)
            );
            if (feed.cursor_known === false && state.cursor > 0) {
                // The server's count is behind ours: it was restarted with other data. Start again from what it has.
                state.lines = [];
                state.cursor = 0;
                state.loaded = false;
                continue;
            }
            const arrived = (Array.isArray(feed.messages) ? feed.messages : []).map(line_parse).filter((line) => line !== null);
            state.cursor = typeof feed.cursor === 'number' ? feed.cursor : state.cursor;
            more = feed.more === true;
            lines_take(/** @type {Line[]} */ (arrived));
        }
        if (!state.loaded) {
            state.loaded = true;
            for (const room of state.rooms) {
                if (!(room in state.seen)) {
                    state.seen[room] = state.cursor;
                }
            }
            room_show(state.room);
        }
        if (Date.now() - state.roomsAt >= ROOMS_EVERY_MS) {
            await rooms_fetch();
        }
        state.linkLost = false;
        state.pollDelay = document.hidden ? POLL_HIDDEN_MS : POLL_MS;
    } catch (error) {
        if (error instanceof GrantLost) {
            signOut_do(`${error.message[0]?.toUpperCase() ?? ''}${error.message.slice(1)}; pair again`);
            return;
        }
        state.linkLost = true;
        state.pollDelay = Math.min(state.pollDelay * 2, POLL_MAX_MS);
    }
    link_draw();
    state.pollTimer = window.setTimeout(() => void feed_poll(), state.pollDelay);
}

/**
 * Ask the server which rooms there are, so one with no lines yet still has a seat.
 */
async function rooms_fetch() {
    const listed = await api_call('/rooms');
    state.roomsAt = Date.now();
    const names = (Array.isArray(listed) ? listed : [])
        .map((room) => (typeof room === 'object' && room !== null ? room.name : null))
        .filter((name) => typeof name === 'string');
    rooms_add(names);
}

/**
 * Give seats to rooms not seen before.
 *
 * @param {readonly string[]} names - Room names, possibly known already.
 */
function rooms_add(names) {
    const before = state.rooms.length;
    for (const name of names) {
        if (!state.rooms.includes(name)) {
            state.rooms.push(name);
            if (state.loaded && !(name in state.seen)) {
                state.seen[name] = 0;
            }
        }
    }
    if (state.rooms.length !== before) {
        seats_draw();
    }
}

/**
 * Take lines that came from the server: hold them, and draw those of the room on show.
 *
 * @param {Line[]} arrived - The lines, oldest first.
 */
function lines_take(arrived) {
    if (arrived.length === 0) {
        return;
    }
    const known = new Set(state.lines.map((line) => line.id));
    const fresh = arrived.filter((line) => !known.has(line.id));
    state.lines = lines_merge(state.lines, fresh);
    rooms_add(fresh.map((line) => line.room));
    if (!state.loaded) {
        return;
    }
    lines_append(fresh.filter((line) => line.room === state.room));
    seats_draw();
    who_draw();
}

/**
 * Whether the reader is at the foot of the field, reading the newest line.
 *
 * @returns {boolean} True at the foot, within a little slack.
 */
function foot_checkIsAt() {
    const field = element_get('lines');
    return field.scrollHeight - field.scrollTop - field.clientHeight <= FOOT_SLACK_PX;
}

/**
 * Make the row that shows one line.
 *
 * @param {Line} line - The line.
 * @returns {HTMLElement} Its row: time, name, rule and text.
 */
function row_make(line) {
    const self = state.grant?.agent ?? '';
    const row = element_make('div', 'line');
    row.dataset.seq = String(line.seq);
    if (line.author !== self && mention_checkHas(line.text, self)) {
        row.dataset.mention = 'true';
    }
    const time = element_make('time', 'line-time', time_format(line.at));
    time.dateTime = new Date(line.at).toISOString();
    time.title = new Date(line.at).toLocaleString();
    const hue = line.author === self ? 'self' : String(nickHue_choose(line.author));
    const nick = element_make('span', `line-nick hue-${hue}`, line.author);
    row.append(time, nick, element_make('span', 'line-text', line.text));
    return row;
}

/**
 * Add rows for lines to the foot of the field, with a rule wherever a day begins.
 *
 * A reader at the foot stays at the foot. One who has scrolled back keeps
 * their place, and the chip counts what has arrived below.
 *
 * @param {readonly Line[]} lines - Lines of the room on show, oldest first.
 */
function lines_append(lines) {
    if (lines.length === 0) {
        return;
    }
    const field = element_get('lines');
    const wasAtFoot = foot_checkIsAt();
    const self = state.grant?.agent ?? '';
    const firstPending = state.pending[0]?.row ?? null;
    field.querySelector('.empty')?.remove();
    for (const line of lines) {
        if (state.drawnAt === null || day_format(state.drawnAt) !== day_format(line.at)) {
            field.insertBefore(element_make('div', 'day-rule chrome', day_format(line.at)), firstPending);
        }
        if (state.dividerSeq > 0 && line.seq > state.dividerSeq && line.author !== self && field.querySelector('.new-rule') === null) {
            field.insertBefore(element_make('div', 'new-rule chrome', 'new since you last looked'), firstPending);
        }
        field.insertBefore(row_make(line), firstPending);
        state.drawnAt = line.at;
    }
    if (wasAtFoot) {
        field.scrollTop = field.scrollHeight;
        seen_mark();
    } else {
        state.newBelow += lines.filter((line) => line.author !== self).length;
    }
    chip_draw();
}

/**
 * Show a room: its seat goes hollow, and the field is drawn with its newest lines.
 *
 * @param {string} room - The room to show.
 */
function room_show(room) {
    state.room = room;
    state.windowLimit = WINDOW_LINES;
    state.dividerSeq = state.seen[room] ?? 0;
    state.notice = '';
    element_get('title').textContent = room;
    field_draw();
    seats_draw();
    who_draw();
    notice_draw();
}

/**
 * Draw the field afresh for the room on show.
 */
function field_draw() {
    const field = element_get('lines');
    const all = state.lines.filter((line) => line.room === state.room);
    const { shown, earlier } = window_take(all, state.windowLimit);
    field.replaceChildren(...state.pending.map((pending) => pending.row));
    state.drawnAt = null;
    state.newBelow = 0;
    element_get('earlier').hidden = earlier === 0;
    if (earlier > 0) {
        const step = Math.min(earlier, WINDOW_LINES);
        element_get('earlierText').textContent = `${earlier} earlier ${earlier === 1 ? 'line is' : 'lines are'} held and not shown.`;
        element_get('earlierMoreText').textContent = `show ${step} more`;
    }
    if (!state.loaded) {
        const waiting = element_make('p', 'activity');
        waiting.id = 'loading';
        waiting.dataset.alive = 'breathing';
        waiting.append(element_make('span', 'activity-word chrome', 'fetching the rooms'), element_make('span', 'activity-clock'));
        field.prepend(waiting);
        clocks_tick();
        chip_draw();
        return;
    }
    if (shown.length === 0 && state.pending.length === 0) {
        field.prepend(element_make('p', 'empty', 'Nothing has been said in this room yet.'));
    }
    lines_append(shown);
    const marker = field.querySelector('.new-rule');
    if (marker instanceof HTMLElement) {
        field.scrollTop = Math.max(marker.offsetTop - field.clientHeight / 3, 0);
    } else {
        field.scrollTop = field.scrollHeight;
    }
    state.newBelow = 0;
    // The rule marks what was new when the room was opened. Lines that arrive while it is open are not marked.
    state.dividerSeq = 0;
    if (foot_checkIsAt()) {
        seen_mark();
    }
    chip_draw();
}

/**
 * Record that the reader has seen everything in the room on show.
 */
function seen_mark() {
    if (document.hidden || !state.loaded) {
        return;
    }
    const newest = state.lines.findLast((line) => line.room === state.room);
    const seq = Math.max(newest?.seq ?? 0, state.seen[state.room] ?? 0);
    if (state.seen[state.room] !== seq) {
        state.seen[state.room] = seq;
        stored_write(localStorage, SEEN_KEY, state.seen);
        seats_draw();
    }
    state.newBelow = 0;
}

/**
 * Answer a scroll that has come to rest at the top or the foot of the field.
 *
 * The edge it reached flares and the lines give a small bounce, so a
 * reader knows the field has no more that way. Only the reader's own
 * scroll is answered: a line arriving, which also brings the field to its
 * foot, is not.
 *
 * @param {'top' | 'foot'} edge - The edge the scroll came to rest at.
 */
function edge_answer(edge) {
    const wrap = element_get('fieldWrap');
    delete wrap.dataset.edge;
    // Reading a layout value between the two writes makes the browser start the animation again.
    void wrap.offsetWidth;
    wrap.dataset.edge = edge;
}

/**
 * Draw the chip at the foot of the field: what lies below, or the way back to the top.
 */
function chip_draw() {
    const field = element_get('lines');
    const chip = element_get('chip');
    const text = element_get('chipText');
    const scrolls = field.scrollHeight > field.clientHeight + 1;
    chip.hidden = !scrolls;
    if (!scrolls) {
        return;
    }
    if (foot_checkIsAt()) {
        chip.dataset.way = 'top';
        text.textContent = '▲ top';
        return;
    }
    chip.dataset.way = 'down';
    if (state.newBelow > 0) {
        text.textContent = `▼ ${state.newBelow} new`;
        return;
    }
    const edge = field.scrollTop + field.clientHeight;
    const below = [...field.querySelectorAll('.line')].filter((row) => /** @type {HTMLElement} */ (row).offsetTop >= edge).length;
    text.textContent = below > 0 ? `▼ ${below} more` : '▼ more';
}

/**
 * Draw the gutter's seats: one for each room, hollow for the one on show.
 */
function seats_draw() {
    const self = state.grant?.agent ?? '';
    const unread = state.loaded ? unread_count(state.lines, state.seen, self) : {};
    const seats = state.rooms.map((room, index) => {
        const seat = document.createElement('button');
        seat.type = 'button';
        seat.className = 'seat';
        const count = room === state.room && foot_checkIsAt() && !document.hidden ? 0 : (unread[room] ?? 0);
        seat.append(element_make('span', 'seat-number', String(index + 1).padStart(2, '0')), element_make('span', 'seat-name', room));
        if (count > 0) {
            seat.append(element_make('span', 'seat-count', String(count)));
        }
        const waiting = count > 0 ? `, ${count} unread` : '';
        if (room === state.room) {
            seat.setAttribute('aria-current', 'page');
            seat.setAttribute('aria-label', `${room}, the room on show${waiting}; press to put the rooms away`);
        } else {
            seat.setAttribute('aria-label', `${room}${waiting}`);
        }
        seat.addEventListener('click', () => {
            if (room === state.room) {
                gutter_set(true);
            } else {
                room_show(room);
            }
        });
        return seat;
    });
    element_get('seats').replaceChildren(...seats);
    element_get('towerFoot').textContent = `${state.rooms.length} ${state.rooms.length === 1 ? 'room' : 'rooms'}`;
    const total = Object.values(unread).reduce((sum, count) => sum + count, 0);
    document.title = total > 0 ? `(${total}) spark · ${state.room}` : `spark · ${state.room}`;
}

/**
 * Put the gutter away, or bring it back.
 *
 * @param {boolean} away - True to slide it off the left edge.
 */
function gutter_set(away) {
    const frame = element_get('frame');
    if (away) {
        frame.dataset.gutter = 'away';
    } else {
        delete frame.dataset.gutter;
    }
}

/**
 * Draw who is here: everyone who spoke in the last ten minutes, and how long ago.
 */
function who_draw() {
    const self = state.grant?.agent ?? '';
    const now = Date.now();
    const present = names_listRecent(state.lines, now);
    const rows = present.map((person) => {
        const row = element_make('li', 'who-row');
        const hue = person.name === self ? 'self' : String(nickHue_choose(person.name));
        row.append(
            element_make('span', `who-name hue-${hue}`, person.name),
            element_make('span', 'who-age', `${person.name === self ? 'you, ' : ''}spoke ${age_format(now - person.lastAt)}`),
        );
        return row;
    });
    element_get('who').replaceChildren(...rows);
    element_get('whoHelp').textContent =
        (present.length === 0 ? 'Nobody has spoken in the last 10 minutes. ' : '') +
        'This lists whoever spoke in the last 10 minutes. The server keeps no list of who is connected.';
}

/**
 * Draw the state of the link to the server on the bar.
 */
function link_draw() {
    const readout = element_get('linkReadout');
    const value = element_get('link');
    if (state.linkLost) {
        readout.dataset.tone = 'bad';
        value.textContent = `lost; last heard ${clock_format(Date.now() - state.heardAt)} ago, trying again`;
    } else if (state.grant !== null && !state.loaded) {
        readout.dataset.tone = 'busy';
        value.textContent = 'loading';
    } else {
        readout.dataset.tone = 'good';
        value.textContent = state.grant === null ? 'not signed in' : 'live';
    }
}

/**
 * Draw the line of words under the field that says what just happened.
 */
function notice_draw() {
    element_get('notice').textContent = state.notice;
}

/**
 * Draw what the input offers: the pill that sends, or what Enter does.
 */
function sayActions_draw() {
    const text = /** @type {HTMLInputElement} */ (element_get('sayText')).value.trim();
    const actions = element_get('sayActions');
    const hasPill = actions.firstElementChild instanceof HTMLButtonElement;
    if (text !== '' && !hasPill) {
        actions.replaceChildren(pill_make('send', () => void line_say(), 'act'));
    } else if (text === '' && (hasPill || actions.childElementCount === 0)) {
        actions.replaceChildren(element_make('span', 'need', 'Type a line; Enter sends it.'));
    }
}

/**
 * Post what is typed as a line of the room on show.
 *
 * The line stands at the foot of the field as under way, with a clock,
 * until the server has it. If the server refuses it or cannot be reached,
 * the line is put back in the input and the page says what stands.
 */
async function line_say() {
    const input = /** @type {HTMLInputElement} */ (element_get('sayText'));
    const text = input.value.trim();
    const grant = state.grant;
    if (text === '' || grant === null) {
        return;
    }
    if (text.startsWith('/')) {
        state.notice = 'Not sent. Lines that start with / are commands of the terminal client; this page reads and says lines.';
        notice_draw();
        return;
    }
    const room = state.room;
    input.value = '';
    sayActions_draw();
    state.notice = '';
    notice_draw();

    const row = element_make('div', 'line');
    row.dataset.alive = 'breathing';
    const clock = element_make('span', 'line-time activity-clock', '0:00');
    row.append(clock, element_make('span', 'line-nick hue-self', grant.agent), element_make('span', 'line-text', text));
    /** @type {PendingLine} */
    const pending = { row, clock, startedAt: Date.now() };
    state.pending.push(pending);
    const field = element_get('lines');
    field.querySelector('.empty')?.remove();
    field.append(row);
    field.scrollTop = field.scrollHeight;

    /** @type {string} */
    let failure = '';
    try {
        const posted = line_parse(await api_call(`/rooms/${encodeURIComponent(room)}/messages`, {
            method: 'POST',
            json: { content: SPARK_MARKER + text, author: grant.agent },
        }));
        state.pending = state.pending.filter((each) => each !== pending);
        row.remove();
        if (posted !== null) {
            lines_take([posted]);
            field.scrollTop = field.scrollHeight;
            seen_mark();
        }
    } catch (error) {
        state.pending = state.pending.filter((each) => each !== pending);
        row.remove();
        if (error instanceof GrantLost) {
            signOut_do('The grant has lapsed or was revoked; pair again');
            return;
        }
        failure = error instanceof ServerRefusal ? error.message : 'the server could not be reached';
    }
    if (failure !== '') {
        if (input.value === '') {
            input.value = text;
            state.notice = `Not sent: ${failure}. Nothing was posted; your line is back in the input.`;
        } else {
            state.notice = `Not sent: ${failure}. Nothing was posted. The line was: ${text}`;
        }
        sayActions_draw();
        notice_draw();
    }
    chip_draw();
}

/**
 * Draw the row of actions under the input: who is here on a narrow page, and signing out.
 */
function foot_draw() {
    const actions = element_get('footActions');
    const grant = state.grant;
    if (state.askingSignOut && grant !== null) {
        const id = grant.grantId === '' ? '' : ` (${grant.grantId.slice(0, 8)})`;
        actions.replaceChildren(
            element_make(
                'span',
                'question-text',
                `Sign this browser out? It forgets its tokens and must be approved again to return. Its grant${id} stays on the server until it lapses or the administrator revokes it.`,
            ),
            pill_make('sign out', () => signOut_do(''), 'act'),
            pill_make('stay', () => {
                state.askingSignOut = false;
                foot_draw();
            }),
        );
        actions.dataset.asking = 'true';
        return;
    }
    delete actions.dataset.asking;
    const who = pill_make(state.sideOpen ? 'hide who is here' : 'who is here', () => {
        state.sideOpen = !state.sideOpen;
        element_get('viewRoom').dataset.side = state.sideOpen ? 'open' : 'closed';
        foot_draw();
    });
    who.classList.add('narrow-only');
    actions.replaceChildren(
        who,
        pill_make('sign out', () => {
            state.askingSignOut = true;
            foot_draw();
        }),
    );
}

/**
 * Forget this browser's grant and return to the sign-in view.
 *
 * @param {string} reason - Why, to show on the sign-in view; empty when the reader asked for it.
 */
function signOut_do(reason) {
    stored_write(localStorage, GRANT_KEY, null);
    state.grant = null;
    state.lines = [];
    state.pending = [];
    state.loaded = false;
    state.linkLost = false;
    element_get('lines').replaceChildren();
    join_show(reason);
}

/**
 * Update everything that shows a clock or an age. The page has this one timer and no other.
 */
function clocks_tick() {
    const now = Date.now();
    const pairing = state.pairing;
    if (pairing !== null) {
        const alive = alive_derive(pairing.startedAt, state.heardAt, now);
        const activity = element_get('pairActivity');
        activity.dataset.alive = alive.state;
        element_get('pairWord').textContent = alive.state === 'stale' ? 'last heard from the server' : 'waiting for approval';
        element_get('pairClock').textContent = alive.clock;
        element_get('pairNote').textContent =
            `The code lapses in ${clock_format(pairing.expiresAt - now)}. This page moves on by itself once the code is approved.`;
    }
    const loading = document.getElementById('loading');
    if (loading !== null) {
        const alive = alive_derive(state.loadStartedAt, state.heardAt, now);
        loading.dataset.alive = alive.state;
        const [word, clock] = loading.children;
        if (word !== undefined && clock !== undefined) {
            word.textContent = alive.state === 'stale' ? 'last heard from the server' : 'fetching the rooms';
            clock.textContent = alive.clock;
        }
    }
    for (const pending of state.pending) {
        const alive = alive_derive(pending.startedAt, state.heardAt, now);
        pending.row.dataset.alive = alive.state;
        pending.clock.textContent = alive.clock;
    }
    if (state.grant !== null && state.loaded && now % 15_000 < 1000) {
        who_draw();
    }
    link_draw();
}

/**
 * Wire the page's controls to what they do. Called once.
 */
function controls_bind() {
    element_get('joinForm').addEventListener('submit', (event) => {
        event.preventDefault();
        const name = /** @type {HTMLInputElement} */ (element_get('joinName')).value.trim();
        if (NAME_PATTERN.test(name)) {
            void pairing_begin(name);
        }
    });
    element_get('joinName').addEventListener('input', joinActions_draw);
    element_get('pairCancel').addEventListener('click', () => join_show(''));
    element_get('pairCopy').addEventListener('click', () => {
        const label = element_get('pairCopy').firstElementChild;
        const command = element_get('pairCommand').textContent ?? '';
        navigator.clipboard.writeText(command).then(
            () => {
                label.textContent = 'copied';
            },
            () => {
                label.textContent = 'not copied; select the text';
            },
        );
    });
    element_get('say').addEventListener('submit', (event) => {
        event.preventDefault();
        void line_say();
    });
    element_get('sayText').addEventListener('input', sayActions_draw);
    element_get('rail').addEventListener('click', () => gutter_set(false));
    element_get('earlierMore').addEventListener('click', () => {
        const field = element_get('lines');
        const fromFoot = field.scrollHeight - field.scrollTop;
        state.windowLimit += WINDOW_LINES;
        field_draw();
        field.scrollTop = field.scrollHeight - fromFoot;
        chip_draw();
    });
    element_get('chip').addEventListener('click', () => {
        const field = element_get('lines');
        if (element_get('chip').dataset.way === 'top') {
            field.scrollTop = 0;
        } else if (state.newBelow > 0) {
            field.scrollTop = field.scrollHeight;
        } else {
            field.scrollTop += field.clientHeight * 0.9;
        }
    });
    let scrollQueued = false;
    element_get('lines').addEventListener('scroll', () => {
        if (scrollQueued) {
            return;
        }
        scrollQueued = true;
        window.requestAnimationFrame(() => {
            scrollQueued = false;
            if (foot_checkIsAt()) {
                seen_mark();
            }
            chip_draw();
        });
    });
    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && element_get('frame').dataset.gutter === 'away') {
            gutter_set(false);
        }
    });
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden && state.grant !== null) {
            if (foot_checkIsAt()) {
                seen_mark();
            }
            seats_draw();
            window.clearTimeout(state.pollTimer);
            void feed_poll();
        }
    });
    let ownScrollAt = 0;
    let restingEdge = 'foot';
    /** @type {number | undefined} */
    let restTimer;
    const ownScroll_note = () => {
        ownScrollAt = Date.now();
    };
    for (const kind of ['wheel', 'touchmove', 'keydown', 'pointerdown']) {
        element_get('lines').addEventListener(kind, ownScroll_note, { passive: true });
    }
    element_get('chip').addEventListener('click', ownScroll_note);
    element_get('lines').addEventListener('scroll', () => {
        window.clearTimeout(restTimer);
        restTimer = window.setTimeout(() => {
            const field = element_get('lines');
            const scrolls = field.scrollHeight > field.clientHeight + 1;
            const edge = !scrolls ? '' : field.scrollTop <= 0 ? 'top' : foot_checkIsAt() ? 'foot' : '';
            if (edge !== '' && edge !== restingEdge && Date.now() - ownScrollAt < OWN_SCROLL_MS) {
                edge_answer(/** @type {'top' | 'foot'} */ (edge));
            }
            restingEdge = edge;
        }, REST_MS);
    });
    element_get('fieldWrap').addEventListener('animationend', (event) => {
        if (event.target === element_get('fieldWrap')) {
            delete element_get('fieldWrap').dataset.edge;
        }
    });
    // A field that changes size (a turned phone, a keyboard, who is here opening) keeps a reader at the foot there.
    let wasAtFoot = true;
    element_get('lines').addEventListener('scroll', () => {
        wasAtFoot = foot_checkIsAt();
    });
    new ResizeObserver(() => {
        if (wasAtFoot) {
            const field = element_get('lines');
            field.scrollTop = field.scrollHeight;
        }
        chip_draw();
    }).observe(element_get('lines'));
    window.addEventListener('storage', (event) => {
        if (event.key !== GRANT_KEY) {
            return;
        }
        const kept = grant_read();
        if (kept === null && state.grant !== null) {
            signOut_do('This browser was signed out in another tab');
        } else if (kept !== null && state.grant !== null) {
            state.grant = kept;
        } else if (kept !== null) {
            state.grant = kept;
            room_start();
        }
    });
}

/**
 * Decide what to show when the page loads: the room, a pairing still waiting, or the sign-in view.
 */
function page_start() {
    element_get('serverName').textContent = window.location.host;
    controls_bind();
    window.setInterval(clocks_tick, 1000);
    state.grant = grant_read();
    if (state.grant !== null) {
        room_start();
        return;
    }
    const waiting = /** @type {Pairing | null} */ (stored_read(sessionStorage, PAIRING_KEY));
    if (waiting !== null && typeof waiting.deviceCode === 'string' && waiting.expiresAt > Date.now()) {
        state.pairing = waiting;
        pairing_show();
        return;
    }
    join_show('');
}

page_start();
