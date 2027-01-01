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
 * - status_fetch, status_draw: the server's own status, as readouts at the foot of the page.
 * - look_apply, look_build: the reader's own choice of how the room looks, kept in this browser.
 * - controls_set: fold the room's commands out from behind its title, or away.
 * - panel_toggle: fold what a command answered in from the page's right, or away.
 * - ghost_leave: keep a picture of what the panel held in view while it swings shut.
 * - scale_draw: how much of the room's lines is in view, for the ruled edge of the page.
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
    address_build,
    address_checkIsValid,
    address_find,
    address_parse,
    admit_parse,
    age_format,
    alive_derive,
    answers_derive,
    bytes_format,
    clock_format,
    command_parse,
    COMMANDS,
    crumbs_build,
    day_format,
    file_classify,
    filePath_encode,
    FILES_SCOPE,
    home_parse,
    HOUSE_ORG,
    hue_assign,
    line_parse,
    LINE_THUMBS_MOST,
    lines_merge,
    link_parse,
    LOOK_CHOICES,
    look_parse,
    MAIN_ROOM,
    MANAGE_SCOPE,
    markup_classify,
    media_classify,
    mention_checkHas,
    mentions_split,
    NAME_PATTERN,
    names_listRecent,
    nickWidth_derive,
    parts_join,
    parts_split,
    path_clean,
    path_part,
    paths_split,
    pills_choose,
    place_parse,
    ring_parse,
    ROOM_NAME_PATTERN,
    roomPath_build,
    rooms_group,
    roomsPath_build,
    SAY_CHARS_MOST,
    sayLength_judge,
    scope_checkManages,
    scope_checkReadsFiles,
    SPARK_MARKER,
    status_format,
    status_parse,
    target_resolve,
    THUMB_FETCH_BYTES,
    time_format,
    timer_describe,
    timer_parse,
    TIMER_SECONDS_MAXIMUM,
    TIMER_SECONDS_MINIMUM,
    took_format,
    TOPIC_AUTHOR,
    TOPIC_MAXIMUM,
    unread_count,
    WINDOW_LINES,
    window_take,
} from './spark-core.js';

/** @typedef {import('./spark-core.js').Line} Line */

const API = '/api/v1';
/** The user this page is for, from its address; empty on the server owner's page. */
const HOME = home_parse(window.location.pathname);
/** The room the page opens on: the user's own, or the main one. */
const HOME_ROOM = HOME === '' ? MAIN_ROOM : HOME;
// A user's page keeps its own grant, so that one browser can hold the owner's page and a user's side by side.
const KEY_SUFFIX = HOME === '' ? '' : `.${HOME}`;
const GRANT_KEY = `musings.spark.grant${KEY_SUFFIX}`;
const SEEN_KEY = `musings.spark.seen${KEY_SUFFIX}`;
const NAME_KEY = 'musings.spark.name';
const PAIRING_KEY = `musings.spark.pairing${KEY_SUFFIX}`;
const RENEW_LOCK = 'musings-spark-renew';
const DEVICE_GRANT = 'urn:ietf:params:oauth:grant-type:device_code';
const SCOPES = 'messages:read messages:post';
const MANAGE_KEY = `musings.spark.manage${KEY_SUFFIX}`;
const FILES_KEY = `musings.spark.files${KEY_SUFFIX}`;
/** Where the color given to each speaker is kept, so a speaker looks the same in every room and on every visit. */
const HUES_KEY = `musings.spark.hues${KEY_SUFFIX}`;
/** Where the look this reader chose is kept. It is the reader's and not a page's, so every page in this browser shares it. */
const LOOK_KEY = 'musings.spark.look';
/** Where it is kept that the room's controls were left out. */
const CONTROLS_KEY = 'musings.spark.controls';
/** Renew this long before the access token runs out, in milliseconds. */
const RENEW_MARGIN_MS = 60_000;
const POLL_MS = 1500;
const POLL_HIDDEN_MS = 10_000;
const POLL_MAX_MS = 15_000;
const ROOMS_EVERY_MS = 10_000;
/** How often the server is asked which version it runs, so a restart on a new release shows. */
const VERSION_EVERY_MS = 300_000;
const STATUS_EVERY_MS = 30_000;
const FEED_LIMIT = 500;
/** How near the foot of the field counts as reading the newest line, in pixels. */
const FOOT_SLACK_PX = 24;
/** How long after a reader's own wheel, touch or key a scroll still counts as theirs, in milliseconds. */
const OWN_SCROLL_MS = 1200;
/** How long a scroll must be still before it has come to rest, in milliseconds. */
const REST_MS = 140;
/** RFC 8628, section 3.5: a device told to slow down adds five seconds to its interval. */
const SLOW_DOWN_MS = 5000;
/** How long a folder's listing is trusted when a line names a file in it. Agents save files as they speak. */
const REFS_FRESH_MS = 20_000;
/** How old a line may be for a file it names, and that is not there, to be looked for once more. */
const REFS_RETRY_AGE_MS = 5 * 60_000;
/** How long after a miss the file is looked for once more: an agent often names a file just before saving it. */
const REFS_RETRY_MS = 30_000;
/** The height, in pixels, a picture is drawn at to be shown small; twice the height it is shown at, for sharp screens. */
const THUMB_PIXELS = 192;

/**
 * The tokens this browser holds.
 *
 * @typedef {object} Grant
 * @property {string} accessToken - Bearer token for the rooms routes.
 * @property {string} refreshToken - Renewal token, good for one use.
 * @property {number} accessUntil - When the access token runs out, in milliseconds since the epoch.
 * @property {string} agent - The name the server stamps on this browser's lines.
 * @property {string} grantId - Public handle of the grant.
 * @property {string} scope - The scopes the server granted, space separated.
 */

/**
 * A pairing that has been asked for and not yet answered.
 *
 * @typedef {object} Pairing
 * @property {string} deviceCode - The secret this browser polls with.
 * @property {string} userCode - The code the administrator approves.
 * @property {string} name - The name asked for.
 * @property {boolean} manages - Whether managing rooms was asked for as well.
 * @property {boolean} files - Whether reading files was asked for as well.
 * @property {boolean} [home] - Whether it asked to be a user, confined to a room and folder of its name.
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
/** How long a request to a sign-in route may take before it is given up, in milliseconds. */
const FORM_TIMEOUT_MS = 15_000;

class GrantLost extends Error {}

const state = {
    /** @type {Grant | null} */ grant: null,
    /** @type {Pairing | null} */ pairing: null,
    /** @type {string[]} */ rooms: [HOME_ROOM],
    /** The organisation of each room the server has listed, by the room's word. @type {Record<string, string>} */ orgs: {},
    /** Whether the server has said this grant owns an organisation, and so may make rooms in it. */
    owns: false,
    /** The agents admitted to an organisation, once asked for. @type {{ org: string, list: Record<string, unknown>[] | null, failed: boolean } | null} */
    agents: null,
    /** The rings of an organisation, once asked for. @type {{ org: string, list: Record<string, unknown>[] | null, failed: boolean } | null} */
    rings: null,
    /** @type {Record<string, string>} */ topics: {},
    room: HOME_ROOM,
    /** @type {Line[]} */ lines: [],
    /** @type {Record<string, number>} */ hues: {},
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
    versionAt: 0,
    statusAt: 0,
    /** @type {import('./spark-core.js').StatusItem[]} The server's status, as last heard. */
    status: [],
    /** @type {number | undefined} */ pollTimer: undefined,
    /** @type {number | undefined} */ pairTimer: undefined,
    /** Whether a question about the pairing is on its way, and when the last one was put. */
    pairAsking: false,
    pairAskedAt: 0,
    /** Whether the room's commands are out from behind its title. */
    sideOpen: false,
    askingSignOut: false,
    notice: '',
    /** Whether the sign-in form asks for managing rooms as well. */
    joinManages: false,
    /** Whether the sign-in form asks for reading files as well. */
    joinFiles: false,
    /** @type {Browser} The file browser, and what it has learned of the tree. */
    browser: { open: false, expanded: new Set(), listings: new Map(), selected: '', selectedKind: 'dir', narrowPane: 'tree', asSource: false, note: '' },
    /** @type {Viewed | null} The file on show beside the tree. */
    viewing: null,
    /** @type {Refs} What is known of the saved files that lines name. */
    refs: { folders: new Map(), thumbs: new Map(), queue: Promise.resolve() },
    /** @type {string | null} The command whose result is open in the panel. */
    bay: 'who',
    /** @type {BayNote | null} What the panel says about the last thing asked of it. */
    /** The command the panel last held, which the corner it is folded behind brings back. */
    bayLast: 'who',
    bayNote: null,
    /** @type {string | null} The copy a restore is asking about. */
    bayAsk: null,
    /** @type {{ room: string, records: Record<string, unknown>[], failed: boolean } | null} The copies last fetched, and of which room. */
    copies: null,
    copiesBusy: '',
    /** @type {{ room: string, info: Record<string, unknown>, failed: boolean } | null} The timer last heard of, and of which room. */
    timer: null,
    timerBusy: '',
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
    return whole ? /** @type {Grant} */ ({ grantId: '', scope: '', ...kept }) : null;
}

/**
 * Turn the server's token answer into a grant.
 *
 * @param {Record<string, unknown>} answer - The JSON body of a token answer.
 * @returns {Grant} The grant.
 * @throws {Error} If the answer lacks a token.
 */
function grant_parse(answer) {
    const { access_token: accessToken, refresh_token: refreshToken, expires_in: expiresIn, agent, grant_id: grantId, scope } = answer;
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
        scope: typeof scope === 'string' ? scope : '',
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
        // A request that hangs would otherwise stop whatever waits on it, for good.
        signal: AbortSignal.timeout(FORM_TIMEOUT_MS),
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
 * @param {{method?: string, json?: unknown, raw?: boolean}} [options] - The method, a body to send as JSON, and `raw` to be given the answer itself and not its JSON.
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
        if (options.raw === true) {
            return response;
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
    topic_draw();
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
    if (HOME !== '') {
        // The address says who this page is for; the name is not a choice here.
        nameInput.value = HOME;
        nameInput.readOnly = true;
        element_get('joinTitle').textContent = `join as ${HOME}`;
        element_get('joinNameHelp').textContent = 'This page is for one user, named in its address.';
        void home_greet(reason);
    } else if (nameInput.value === '' && typeof remembered === 'string') {
        nameInput.value = remembered;
    }
    state.joinManages = stored_read(localStorage, MANAGE_KEY) === true;
    // A user's page asks to see the user's files unless told not to: they are what the agents make for that user.
    const filesKept = stored_read(localStorage, FILES_KEY);
    state.joinFiles = filesKept === true || (HOME !== '' && filesKept === null);
    joinMay_draw();
    joinActions_draw();
    link_draw();
}

/**
 * On a user's page, say whether the user is new to the server or coming back, once the server has said.
 *
 * @param {string} reason - Why the form is on show again, to lead with; empty at first.
 */
async function home_greet(reason) {
    const lead = reason === '' ? '' : `${reason}. `;
    const how = "The server shows you a code, and its owner lets this browser in by approving that code.";
    const rest = `It has one room, ${HOME}, where the owner's agents answer you, and a folder of its own for the files they make for you.`;
    element_get('joinLead').textContent = `${lead}This is the page of the user ${HOME}. ${rest} ${how}`;
    try {
        const answer = await fetch(`${API}/users/${encodeURIComponent(HOME)}`, { signal: AbortSignal.timeout(FORM_TIMEOUT_MS) });
        const body = /** @type {Record<string, unknown>} */ (answer.ok ? await answer.json() : {});
        if (!element_get('joinForm').hidden && typeof body.exists === 'boolean') {
            const who = body.exists
                ? `${HOME} is a user of this server: asking again lets this browser in to the same room and folder.`
                : `There is no user ${HOME} yet: asking makes one, once the owner approves.`;
            element_get('joinLead').textContent = `${lead}${who} ${rest} ${how}`;
        }
    } catch {
        // The plain account above stands; whether the user is new is a courtesy, and asking to join does not need it.
    }
}

/**
 * Draw what this browser asks to be allowed beyond reading and saying lines. Each is a press that sets it or
 * unsets it; the ones set are bright and the others dim, so none is ever a dead control.
 */
function joinMay_draw() {
    const choices = [
        { key: MANAGE_KEY, label: 'manage rooms', isSet: state.joinManages, set: (/** @type {boolean} */ on) => { state.joinManages = on; } },
        { key: FILES_KEY, label: 'browse files', isSet: state.joinFiles, set: (/** @type {boolean} */ on) => { state.joinFiles = on; } },
    ].map((choice) => {
        const pill = pill_make(choice.label, () => {
            choice.set(!choice.isSet);
            stored_write(localStorage, choice.key, !choice.isSet);
            joinMay_draw();
        });
        pill.setAttribute('aria-pressed', String(choice.isSet));
        return pill;
    });
    element_get('joinMay').replaceChildren(...choices);
    const asked = [
        state.joinManages ? 'Managing rooms is making a new room, and saving, clearing and restoring one, and setting its timer.' : '',
        state.joinFiles ? 'Browsing files is looking through what agents have saved on the server and opening it; nothing can be changed.' : '',
    ].filter((each) => each !== '');
    element_get('joinMayHelp').textContent =
        asked.length === 0
            ? 'Reading and saying lines, in any room, needs neither. Press one to ask for more.'
            : `${asked.join(' ')} Ask on a browser that is yours alone; the administrator must also grant it, as the command will show.`;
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
        const manages = state.joinManages;
        const files = state.joinFiles;
        const { status, body } = await form_post('/oauth/device_authorization', {
            client_id: name,
            scope: [SCOPES, manages ? MANAGE_SCOPE : '', files ? FILES_SCOPE : ''].filter((each) => each !== '').join(' '),
            ...(HOME === '' ? {} : { home: 'true' }),
        });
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
            manages,
            files,
            home: HOME !== '',
            startedAt,
            expiresAt: startedAt + lasts * 1000,
            intervalMs: interval * 1000,
        };
        if (HOME === '') {
            stored_write(localStorage, NAME_KEY, name);
        }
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
    element_get('pairCommand').textContent =
        `musings-pair approve ${pairing.userCode} --agent ${pairing.name} --post${pairing.manages ? ' --manage' : ''}${pairing.files ? ' --files' : ''}${pairing.home === true ? ' --user' : ''}`;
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
    if (state.pairAsking) {
        return;
    }
    if (Date.now() >= pairing.expiresAt) {
        join_show('The code lapsed before it was approved');
        return;
    }
    window.clearTimeout(state.pairTimer);
    state.pairAsking = true;
    state.pairAskedAt = Date.now();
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
            // A code is collected once. If this page was reloaded as the answer came, the page before it
            // may have been the one to collect it, and left the grant where this one can find it.
            const kept = grant_read();
            if (kept !== null) {
                stored_write(sessionStorage, PAIRING_KEY, null);
                state.grant = kept;
                state.pairing = null;
                room_start();
                return;
            }
            join_show('The code lapsed, or was already collected; ask again');
            return;
        }
        if (body.error === 'slow_down') {
            pairing.intervalMs += SLOW_DOWN_MS;
        }
    } catch {
        // The server is away; the clock goes stale by itself and the next poll tries again.
    } finally {
        state.pairAsking = false;
    }
    state.pairTimer = window.setTimeout(() => void pairing_poll(), pairing.intervalMs);
}

/**
 * Ask about the pairing at once when the page is looked at again.
 *
 * A browser slows or stops the timers of a page that is not on show, so the approval is often given while
 * this page is not asking. Asking sooner than the server's interval would be answered with a longer one, so
 * a page that asked a moment ago is left to its timer.
 */
function pairing_wake() {
    const pairing = state.pairing;
    if (pairing === null || document.visibilityState !== 'visible') {
        return;
    }
    if (Date.now() - state.pairAskedAt >= pairing.intervalMs) {
        void pairing_poll();
    }
}

/**
 * Begin showing the room once this browser holds a grant.
 */
function room_start() {
    const grant = state.grant;
    if (grant === null) {
        return;
    }
    const hues = stored_read(localStorage, HUES_KEY);
    state.hues = {};
    if (typeof hues === 'object' && hues !== null) {
        for (const [name, hue] of Object.entries(hues)) {
            if (typeof hue === 'number') {
                state.hues[name] = hue;
            }
        }
    }
    const seen = stored_read(localStorage, SEEN_KEY);
    state.seen = seen !== null && typeof seen === 'object' ? /** @type {Record<string, number>} */ (seen) : {};
    state.lines = [];
    state.cursor = 0;
    state.loaded = false;
    state.loadStartedAt = Date.now();
    state.rooms = [HOME_ROOM];
    state.room = HOME_ROOM;
    state.pollDelay = POLL_MS;
    state.askingSignOut = false;
    element_get('whoami').textContent = grant.agent;
    element_get('sayName').textContent = grant.agent;
    view_show('room');
    seats_draw();
    room_show(HOME_ROOM);
    sayActions_draw();
    foot_draw();
    state.bay = 'who';
    state.bayNote = null;
    deck_draw();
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
            if (arrived.some((line) => line?.author === TOPIC_AUTHOR)) {
                // A topic was set or cleared: ask now, without waiting for the next look at the rooms.
                state.roomsAt = 0;
            }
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
        if (Date.now() - state.versionAt >= VERSION_EVERY_MS) {
            void server_draw();
        }
        // A user's own page signs in with a grant held to one room, which the server does not show its status.
        if (HOME === '' && Date.now() - state.statusAt >= STATUS_EVERY_MS) {
            void status_fetch();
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
    const rooms = (Array.isArray(listed) ? listed : [])
        .filter((room) => typeof room === 'object' && room !== null && typeof room.name === 'string')
        // A server from before organisations says nothing of them: every room is then its own.
        .map((room) => ({ ...room, org: typeof room.org === 'string' ? room.org : HOUSE_ORG }))
        .map((room) => ({ ...room, address: address_build(room.org, room.name) }));
    state.orgs = Object.fromEntries(rooms.map((room) => [room.address, room.org]));
    rooms_add(rooms.map((room) => room.address));
    await owns_fetch();
    const before = topic_get();
    state.topics = Object.fromEntries(rooms.filter((room) => typeof room.topic === 'string').map((room) => [room.address, room.topic]));
    topic_draw();
    // A form being filled in is not redrawn under the hand unless the topic it shows has changed.
    if (topic_get() !== before && (state.bay === 'topic' || state.bay === 'timer')) {
        deck_draw();
    }
    // A room that holds fewer messages than this page holds lines of it was cleared, or replaced, somewhere else.
    for (const room of rooms) {
        const held = state.lines.filter((line) => line.room === room.address).length;
        if (state.loaded && typeof room.message_count === 'number' && room.message_count < held) {
            await room_reload(room.address);
        }
    }
}

/**
 * Ask the server whether this grant owns an organisation, in which it may then make rooms.
 *
 * A server from before organisations has no such route; nothing is owned there.
 */
async function owns_fetch() {
    try {
        const listed = await api_call('/orgs');
        state.owns = (Array.isArray(listed) ? listed : []).some((org) => typeof org === 'object' && org !== null && org.mine === true);
    } catch (error) {
        if (error instanceof GrantLost) {
            throw error;
        }
        state.owns = false;
    }
}

/**
 * Read a room afresh from the server, in place of what is held of it.
 *
 * The feed carries only what is new, so it says nothing when a room is
 * cleared, and nothing of lines a restore brings back under their old numbers.
 *
 * @param {string} room - The room to read again.
 */
async function room_reload(room) {
    const listed = await api_call(`${roomPath_build(room)}/messages`);
    const fresh = (Array.isArray(listed) ? listed : []).map(line_parse).filter((line) => line !== null);
    state.lines = lines_merge(state.lines.filter((line) => line.room !== room), /** @type {Line[]} */ (fresh));
    if (room === state.room) {
        state.dividerSeq = 0;
        field_draw();
    }
    seats_draw();
    who_draw();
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
    const hue = hue_get(line.author);
    row.dataset.author = line.author;
    row.classList.add(`by-${hue}`);
    const nick = element_make('span', `line-nick hue-${hue}`, line.author);
    const text = element_make('span', 'line-text');
    for (const part of mentions_split(line.text)) {
        // Only one who has spoken has a color to be called in; "@all" and a stranger's name stay as text.
        if (part.called !== '' && (part.called === self || Object.hasOwn(state.hues, part.called))) {
            text.append(element_make('span', `called hue-${hue_get(part.called)}`, part.text));
        } else {
            text.append(...refs_make(part.text));
        }
    }
    row.append(time, nick, text);
    if (text.querySelector('.file-ref') !== null) {
        void refs_settle(row, line.at, true);
    }
    return row;
}

/**
 * @typedef {object} Refs
 * @property {Map<string, { at: number, files: Promise<Map<string, number>> }>} folders - Each folder asked about: when, and its files by name with their sizes.
 * @property {Map<string, string>} thumbs - The address of each picture already drawn small, by path.
 * @property {Promise<void>} queue - The pictures being fetched to be drawn small, one at a time.
 */

/**
 * Make the nodes for a plain stretch of a line, marking whatever reads as the path of a saved file.
 *
 * A marked path looks like the text around it until `refs_settle` has found that the file is there.
 *
 * @param {string} text - The stretch as written.
 * @returns {(string | HTMLElement)[]} Text, and a span for each path.
 */
function refs_make(text) {
    if (!scope_checkReadsFiles(state.grant?.scope ?? '')) {
        return [text];
    }
    return paths_split(text).map((part) => {
        if (part.path === '') {
            return part.text;
        }
        const ref = element_make('span', 'file-ref', part.text);
        ref.dataset.path = part.path;
        return ref;
    });
}

/**
 * Learn which files a folder holds, asking the server unless it was asked a moment ago.
 *
 * @param {string} folder - The folder, relative to the base; empty for the base.
 * @returns {Promise<Map<string, number>>} The folder's files by name, each with its size in bytes. Empty if
 *   there is no such folder or it could not be listed.
 */
function folder_learn(folder) {
    const known = state.refs.folders.get(folder);
    if (known !== undefined && Date.now() - known.at < REFS_FRESH_MS) {
        return known.files;
    }
    const files = (async () => {
        /** @type {Map<string, number>} */
        const found = new Map();
        try {
            const listing = /** @type {Record<string, unknown>} */ (await api_call(filePath_encode(folder)));
            for (const entry of entries_sort(listing.entries)) {
                if (entry.kind !== 'dir' && typeof entry.name === 'string') {
                    found.set(entry.name, typeof entry.bytes === 'number' ? entry.bytes : 0);
                }
            }
        } catch {
            // No such folder, no link, or a grant that has lapsed: the path stays text, and the poll says the rest.
        }
        return found;
    })();
    state.refs.folders.set(folder, { at: Date.now(), files });
    return files;
}

/**
 * Turn the paths a row names into ways to open the files, for those that are saved, and show its pictures small.
 *
 * A path whose file is not there stays as text. If the line is new, the file is looked for once more a little
 * later, since an agent often names a file just before saving it.
 *
 * @param {HTMLElement} row - The row of a line.
 * @param {number} at - When the line was said, in milliseconds.
 * @param {boolean} again - Whether a miss may be looked for once more.
 */
async function refs_settle(row, at, again) {
    const text = row.querySelector('.line-text');
    let missed = false;
    for (const ref of row.querySelectorAll('.file-ref')) {
        const path = /** @type {HTMLElement} */ (ref).dataset.path ?? '';
        const { folder, name } = path_part(path);
        const bytes = (await folder_learn(folder)).get(name);
        if (bytes === undefined) {
            missed = true;
            continue;
        }
        if (!ref.isConnected && row.isConnected) {
            continue;
        }
        const wasAtFoot = row.isConnected && foot_checkIsAt();
        const chip = element_make('button', 'file-chip', path);
        chip.setAttribute('type', 'button');
        chip.title = `Open ${path} (${bytes_format(bytes)})`;
        chip.dataset.path = path;
        chip.addEventListener('click', () => void path_open(path));
        ref.replaceWith(chip);
        if (text !== null && file_classify(path, bytes) === 'image' && bytes <= THUMB_FETCH_BYTES) {
            thumb_add(/** @type {HTMLElement} */ (text), path);
        }
        if (wasAtFoot) {
            const field = element_get('lines');
            field.scrollTop = field.scrollHeight;
        }
    }
    if (missed && again && Date.now() - at < REFS_RETRY_AGE_MS) {
        window.setTimeout(() => {
            if (row.isConnected) {
                void refs_settle(row, at, false);
            }
        }, REFS_RETRY_MS);
    }
}

/**
 * Add a small picture under a line's text, fetched when the line comes into view.
 *
 * @param {HTMLElement} text - The line's text.
 * @param {string} path - The picture, relative to the base.
 */
function thumb_add(text, path) {
    let strip = text.querySelector('.line-thumbs');
    if (strip === null) {
        strip = element_make('span', 'line-thumbs');
        text.append(strip);
    }
    if (strip.children.length >= LINE_THUMBS_MOST || strip.querySelector(`[data-path="${CSS.escape(path)}"]`) !== null) {
        return;
    }
    const thumb = element_make('button', 'line-thumb');
    thumb.setAttribute('type', 'button');
    thumb.setAttribute('aria-label', `Open ${path}`);
    thumb.title = path;
    thumb.dataset.path = path;
    thumb.addEventListener('click', () => void path_open(path));
    strip.append(thumb);
    THUMB_WATCH.observe(thumb);
}

/** Watches for the small pictures that come into view, so that a picture nobody scrolls to is never fetched. */
const THUMB_WATCH = new IntersectionObserver((sightings) => {
    for (const sighting of sightings) {
        if (sighting.isIntersecting) {
            THUMB_WATCH.unobserve(sighting.target);
            thumb_fill(/** @type {HTMLElement} */ (sighting.target));
        }
    }
}, { rootMargin: '200px' });

/**
 * Fetch a picture, draw it small, and put it in its place under a line.
 *
 * The picture as saved is let go once the small one is drawn: a plate is megabytes, and a room names dozens.
 * Pictures are fetched one at a time, so a long history does not tie up the link.
 *
 * @param {HTMLElement} thumb - The place under the line, which carries the picture's path.
 */
function thumb_fill(thumb) {
    const path = thumb.dataset.path ?? '';
    const show = (/** @type {string} */ url) => {
        const picture = /** @type {HTMLImageElement} */ (element_make('img', 'line-thumb-picture'));
        picture.alt = '';
        picture.src = url;
        thumb.replaceChildren(picture);
        thumb.dataset.shown = 'true';
    };
    const held = state.refs.thumbs.get(path);
    if (held !== undefined) {
        show(held);
        return;
    }
    state.refs.queue = state.refs.queue.then(async () => {
        const again = state.refs.thumbs.get(path);
        if (again !== undefined) {
            show(again);
            return;
        }
        try {
            const response = /** @type {Response} */ (await api_call(filePath_encode(path), { raw: true }));
            const whole = await createImageBitmap(await response.blob());
            const width = Math.max(1, Math.round((whole.width * THUMB_PIXELS) / whole.height));
            const canvas = /** @type {HTMLCanvasElement} */ (element_make('canvas', ''));
            canvas.width = width;
            canvas.height = THUMB_PIXELS;
            canvas.getContext('2d')?.drawImage(whole, 0, 0, width, THUMB_PIXELS);
            whole.close();
            const small = await new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', 0.82));
            if (small instanceof Blob) {
                const url = URL.createObjectURL(small);
                state.refs.thumbs.set(path, url);
                show(url);
            }
        } catch {
            // The path still opens the file; only the small picture is missing.
            thumb.dataset.shown = 'failed';
        }
    });
}

/**
 * Find the color a speaker is drawn in, giving one the first time the speaker is met.
 *
 * @param {string} name - The speaker.
 * @returns {string} The suffix of the color's class: a number, or `self` for the one signed in.
 */
function hue_get(name) {
    if (name === (state.grant?.agent ?? '')) {
        return 'self';
    }
    if (!Object.hasOwn(state.hues, name)) {
        state.hues[name] = hue_assign(name, state.hues);
        stored_write(localStorage, HUES_KEY, state.hues);
    }
    return String(state.hues[name]);
}

/**
 * Mark each row as leading its speaker's run or following in it, so a run reads as one block.
 *
 * A rule across the field (a new day, the mark of what is new) ends a run.
 */
function runs_mark() {
    /** @type {string | null} */
    let before = null;
    for (const row of element_get('lines').children) {
        if (!(row instanceof HTMLElement) || !row.classList.contains('line')) {
            before = null;
            continue;
        }
        const author = row.dataset.author ?? '';
        row.dataset.run = author === before ? 'follows' : 'leads';
        before = author;
    }
    // The column of names is as wide as the longest name on show, so a name like "claude-musings" is not broken in two.
    const field = element_get('lines');
    const names = [...field.querySelectorAll('.line')].map((row) => /** @type {HTMLElement} */ (row).dataset.author ?? '');
    field.style.setProperty('--nick-width', `${nickWidth_derive(names)}ch`);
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
    runs_mark();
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
    browser_close();
    state.room = room;
    state.windowLimit = WINDOW_LINES;
    state.dividerSeq = state.seen[room] ?? 0;
    state.notice = '';
    element_get('title').textContent = room;
    topic_draw();
    state.bayAsk = null;
    state.bayNote = null;
    state.timer = null;
    field_draw();
    deck_draw();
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
    scale_draw();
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
    const groups = rooms_group(state.rooms, state.orgs);
    const ordered = groups.flatMap((group) => group.rooms);
    /** @type {HTMLElement[]} */
    const seats = [];
    for (const room of ordered) {
        const group = groups.find((each) => each.rooms[0] === room);
        if (group !== undefined && groups.length > 1) {
            // With more than one organisation, each one's rooms stand under its name.
            seats.push(element_make('div', 'seat-org', `+${group.org}`));
        }
        const index = ordered.indexOf(room);
        const seat = document.createElement('button');
        seat.type = 'button';
        seat.className = 'seat';
        const count = room === state.room && foot_checkIsAt() && !document.hidden ? 0 : (unread[room] ?? 0);
        seat.append(
            element_make('span', 'seat-number', String(index + 1).padStart(2, '0')),
            element_make('span', 'seat-name', address_parse(room).name),
        );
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
        seats.push(seat);
    }
    element_get('seats').replaceChildren(...seats);
    element_get('towerFoot').textContent = `${state.rooms.length} ${state.rooms.length === 1 ? 'room' : 'rooms'}`;
    const total = Object.values(unread).reduce((sum, count) => sum + count, 0);
    document.title = total > 0 ? `(${total}) spark · ${state.room}` : `spark · ${state.room}`;
    if (state.bay === 'rooms') {
        // The list of rooms in the panel carries the same counts as the seats.
        deck_draw();
    }
}

/**
 * Fold the room's controls out from behind its title, or away again.
 *
 * The commands are what can be done to the room, so they are folded behind
 * its page and come out when asked for: by a press on the title, or by a
 * command typed. What a command answered stands beside the lines while they
 * are out. The choice is kept in this browser.
 *
 * @param {boolean} out - True to bring them out.
 * @param {boolean} [isChosen] - Whether the reader asked for this by a press on the title, and so it is kept; a command that brings them out is not.
 */
function controls_set(out, isChosen = false) {
    state.sideOpen = out;
    element_get('page').dataset.controls = out ? 'out' : 'in';
    element_get('viewRoom').dataset.side = out ? 'open' : 'closed';
    element_get('pageFold').setAttribute('aria-expanded', String(out));
    if (isChosen) {
        stored_write(localStorage, CONTROLS_KEY, out);
    }
    ear_draw();
    scale_draw();
}

/**
 * Say on the corner the panel is folded behind whether the panel is out.
 */
function ear_draw() {
    const out = state.sideOpen && state.bay !== null;
    element_get('sideEar').setAttribute('aria-expanded', String(out));
    element_get('viewRoom').dataset.panel = out ? 'out' : 'in';
    if (out) {
        ghost_drop();
    }
}

/**
 * Leave a picture of what the panel holds, for the panel to show while it swings shut.
 *
 * The panel is emptied the moment its command is closed, and an empty panel
 * would swing shut blank. The picture takes no press and is not read out.
 */
function ghost_leave() {
    const seconds = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--look-t'));
    if (element_get('viewRoom').dataset.panel !== 'out' || !(seconds > 0)) {
        return;
    }
    ghost_drop();
    const ghost = /** @type {HTMLElement} */ (element_get('bay').cloneNode(true));
    ghost.removeAttribute('id');
    ghost.removeAttribute('aria-live');
    ghost.className = 'bay bay-ghost';
    ghost.setAttribute('aria-hidden', 'true');
    ghost.inert = true;
    for (const each of ghost.querySelectorAll('[id]')) {
        each.removeAttribute('id');
    }
    element_get('side').append(ghost);
    setTimeout(() => {
        ghost.remove();
    }, seconds * 1000);
}

/**
 * Take away the picture the panel showed while it swung shut.
 */
function ghost_drop() {
    for (const each of element_get('side').querySelectorAll('.bay-ghost')) {
        each.remove();
    }
}

/**
 * Press the corner the panel is folded behind: fold the panel away, or bring it back with what it last held.
 *
 * The commands choose what the panel holds, so the corner needs no choice of its own.
 */
function panel_toggle() {
    if (state.sideOpen && state.bay !== null) {
        state.bay = null;
        state.bayNote = null;
        state.bayAsk = null;
        deck_draw();
        return;
    }
    bay_open(state.bay ?? state.bayLast);
}

/**
 * Write on the page how much of the room's lines is in view, for the ruled edge of its title.
 *
 * A ruler is drawn only where it measures something: a room whose lines all fit has a plain edge.
 */
function scale_draw() {
    const page = element_get('page');
    const field = element_get('lines');
    const held = field.scrollHeight;
    if (state.browser.open || element_get('viewRoom').hidden || held <= field.clientHeight + 1) {
        delete page.dataset.scale;
        return;
    }
    page.dataset.scale = 'lines';
    page.style.setProperty('--scale-from', `${((100 * field.scrollTop) / held).toFixed(2)}%`);
    page.style.setProperty('--scale-to', `${((100 * (field.scrollTop + field.clientHeight)) / held).toFixed(2)}%`);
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
    const answers = answers_derive(
        state.lines.filter((line) => line.room === state.room),
        self,
        now,
    );
    // One still awaited is listed though it has not spoken lately: its silence is the thing to see.
    const absent = answers.filter((answer) => !present.some((person) => person.name === answer.name));
    const listed = [...present, ...absent.map((answer) => ({ name: answer.name, lastAt: null }))];
    const rows = listed
        .sort((first, second) => first.name.localeCompare(second.name))
        .map((person) => {
            const row = element_make('li', 'who-row');
            const hue = hue_get(person.name);
            const spoke = person.lastAt === null ? 'quiet' : `spoke ${age_format(now - person.lastAt)}`;
            row.append(
                element_make('span', `who-name hue-${hue}`, person.name),
                element_make('span', 'who-age', `${person.name === self ? 'you, ' : ''}${spoke}`),
            );
            const answer = answers.find((each) => each.name === person.name);
            if (answer !== undefined) {
                row.append(answer_make(answer));
            }
            return row;
        });
    const list = document.getElementById('who');
    const help = document.getElementById('whoHelp');
    if (list === null || help === null) {
        // The list is drawn only while its command is the one open in the panel.
        return;
    }
    list.replaceChildren(...rows);
    help.textContent =
        (present.length === 0 ? 'Nobody has spoken in the last 10 minutes. ' : '') +
        'This lists whoever spoke in the last 10 minutes, and how each stands against your last line in this room: ' +
        'still awaited, or how long the answer took. The server keeps no list of who is connected.';
}

/**
 * Make the words that say how a speaker stands against the reader's last line.
 *
 * @param {import('./spark-core.js').Answer} answer - The speaker's standing.
 * @returns {HTMLElement} The words, toned by the standing, with the speaker's usual time when there is one.
 */
function answer_make(answer) {
    const usual = answer.usualMs === null ? '' : `, usually ~${took_format(answer.usualMs)}`;
    const words = {
        waiting: `waiting ${clock_format(answer.tookMs)}`,
        answered: `answered in ${took_format(answer.tookMs)}`,
        none: 'no answer',
    }[answer.state];
    const made = element_make('span', 'who-answer', words + usual);
    made.dataset.state = answer.state;
    return made;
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
    const input = /** @type {HTMLTextAreaElement} */ (element_get('sayText'));
    const text = input.value.trim();
    // The field is as tall as what is typed, up to the limit its style sets, and one line when empty.
    input.style.height = 'auto';
    input.style.height = `${input.scrollHeight}px`;
    const actions = element_get('sayActions');
    const partCount = text.length > SAY_CHARS_MOST ? parts_split(text).length : 1;
    const note = sayLength_judge(text.length, partCount);
    // What is shown depends only on these; the row is rebuilt when one of them changes, and not on every key.
    const shown = `${text === '' ? 'empty' : 'send'}|${partCount}|${note}`;
    if (actions.dataset.shown === shown && actions.childElementCount > 0) {
        return;
    }
    actions.dataset.shown = shown;
    if (text === '') {
        actions.replaceChildren(element_make('span', 'need', 'Type a line; Enter sends it, Shift+Enter starts a new line.'));
    } else if (partCount > 1) {
        // Sending a text as several lines is offered and takes a press; Enter alone does not do it.
        actions.replaceChildren(pill_make(`send in ${partCount} parts`, () => void line_say(true), 'act'), element_make('span', 'need say-length', note));
    } else if (note === '') {
        actions.replaceChildren(pill_make('send', () => void line_say(), 'act'));
    } else {
        actions.replaceChildren(pill_make('send', () => void line_say(), 'act'), element_make('span', 'need say-length', note));
    }
}

/**
 * Post one line to a room, shown as waiting until the server has it.
 *
 * @param {string} room - The room to post to.
 * @param {string} text - The line.
 * @param {string} agent - The name the line is said under.
 * @returns {Promise<string>} Empty when the server took the line, otherwise why it did not.
 * @throws {GrantLost} If the grant has lapsed or was revoked.
 */
async function line_post(room, text, agent) {
    const row = element_make('div', 'line by-self');
    row.dataset.alive = 'breathing';
    row.dataset.author = agent;
    const clock = element_make('span', 'line-time activity-clock', '0:00');
    row.append(clock, element_make('span', 'line-nick hue-self', agent), element_make('span', 'line-text', text));
    /** @type {PendingLine} */
    const pending = { row, clock, startedAt: Date.now() };
    state.pending.push(pending);
    const field = element_get('lines');
    field.querySelector('.empty')?.remove();
    field.append(row);
    field.scrollTop = field.scrollHeight;
    try {
        const posted = line_parse(await api_call(`${roomPath_build(room)}/messages`, {
            method: 'POST',
            json: { content: SPARK_MARKER + text, author: agent },
        }));
        // The waiting row goes before the line is taken, so the room never counts the one line twice.
        state.pending = state.pending.filter((each) => each !== pending);
        row.remove();
        if (posted !== null) {
            lines_take([posted]);
            field.scrollTop = field.scrollHeight;
            seen_mark();
        }
        return '';
    } catch (error) {
        if (error instanceof GrantLost) {
            throw error;
        }
        return error instanceof ServerRefusal ? error.message : 'the server could not be reached';
    } finally {
        state.pending = state.pending.filter((each) => each !== pending);
        row.remove();
    }
}

/**
 * Post what is typed to the room on show, as one line or, when too long for one, in parts.
 *
 * A text longer than a line may hold is sent only when asked for in parts, which the page offers beside the
 * field. The parts go in order and stop at the first the server does not take, and what was not sent goes
 * back in the field, so parts never arrive with a gap and nothing typed is lost.
 *
 * @param {boolean} [inParts] - Whether a text too long for one line may be sent as several.
 * @returns {Promise<void>} Settles when the server has answered for every line posted.
 */
async function line_say(inParts = false) {
    const input = /** @type {HTMLTextAreaElement} */ (element_get('sayText'));
    const text = input.value.trim();
    const grant = state.grant;
    if (text === '' || grant === null) {
        return;
    }
    const parts = parts_split(text);
    if (parts.length > 1 && !inParts) {
        // Enter alone does not turn one text into several lines; the text stays in the field, whole.
        return;
    }
    const command = parts.length === 1 ? command_parse(text) : null;
    if (command !== null) {
        input.value = '';
        sayActions_draw();
        state.notice = '';
        notice_draw();
        await command_run(command);
        return;
    }
    const room = state.room;
    input.value = '';
    sayActions_draw();
    state.notice = '';
    notice_draw();

    let failure = '';
    let sent = 0;
    try {
        for (const part of parts) {
            failure = await line_post(room, part, grant.agent);
            if (failure !== '') {
                break;
            }
            sent += 1;
        }
    } catch (error) {
        if (error instanceof GrantLost) {
            signOut_do('The grant has lapsed or was revoked; pair again');
            return;
        }
        throw error;
    }
    if (failure !== '' && parts.length > 1) {
        // What was typed meanwhile is kept after the unsent rest, so neither is lost.
        const unsent = parts_join(parts.slice(sent));
        input.value = input.value === '' ? unsent : `${unsent}\n\n${input.value}`;
        const before = sent === 0 ? 'Nothing was posted' : `The ${sent} before it ${sent === 1 ? 'was' : 'were'} posted`;
        state.notice = `Part ${sent + 1} of ${parts.length} was not sent: ${failure}. ${before}; the rest is back in the input.`;
    } else if (failure !== '' && input.value === '') {
        input.value = text;
        state.notice = `Not sent: ${failure}. Nothing was posted; your line is back in the input.`;
    } else if (failure !== '') {
        state.notice = `Not sent: ${failure}. Nothing was posted. The line was: ${text}`;
    }
    if (failure !== '') {
        sayActions_draw();
        notice_draw();
    }
    chip_draw();
}

/**
 * What the commands panel has to say about the last thing asked of it.
 *
 * @typedef {object} BayNote
 * @property {string} text - The words.
 * @property {'' | 'bad'} tone - `bad` for a refusal or a failure.
 */

/**
 * Open one command's result in the panel, with something to say about it if there is anything.
 *
 * On a narrow page the panel is folded away, so opening a command unfolds it.
 *
 * @param {string} name - The command, as in `COMMANDS`.
 * @param {string} [text] - What to say above its result.
 * @param {'' | 'bad'} [tone] - `bad` for a refusal or a failure.
 */
function bay_open(name, text = '', tone = '') {
    state.bay = name;
    state.bayNote = text === '' ? null : { text, tone };
    state.bayAsk = null;
    controls_set(true);
    if (name === 'files') {
        browser_open();
    }
    deck_draw();
    element_get('bay').querySelector('input')?.focus();
}

/**
 * Press a command among the controls: open its result, or close it if it is the one open.
 *
 * @param {string} name - The command pressed.
 */
function bay_press(name) {
    if (name === 'files' && state.browser.open) {
        // The files command stands for the browser in the middle: pressing it again closes both.
        browser_close();
        state.bay = state.bay === 'files' ? 'who' : state.bay;
        state.bayNote = null;
        deck_draw();
        return;
    }
    if (state.bay === name) {
        state.bay = null;
        state.bayNote = null;
        state.bayAsk = null;
        deck_draw();
        return;
    }
    // A press asks the server afresh; what was fetched before may be out of date.
    state.copies = null;
    state.timer = null;
    bay_open(name);
}

/**
 * Draw the commands panel: every command this grant may use, and under them the result of the one that is open.
 *
 * The open command is drawn hollow, as the room on show is among the rooms.
 */
function deck_draw() {
    const manages = scope_checkManages(state.grant?.scope ?? '');
    const reads = scope_checkReadsFiles(state.grant?.scope ?? '');
    const pills = pills_choose(manages, reads).map((info) => {
        const pill = pill_make(`/${info.name}`, () => bay_press(info.name), 'more');
        pill.classList.add('said');
        pill.setAttribute('aria-expanded', String(state.bay === info.name || (info.name === 'files' && state.browser.open)));
        pill.title = info.help;
        return pill;
    });
    element_get('deckPills').replaceChildren(...pills);
    // The files stand in the middle of the page and not in the panel, so the corner does not bring them back.
    if (state.bay !== null && state.bay !== 'files') {
        state.bayLast = state.bay;
    }
    const body = element_get('bay');
    const name = state.bay;
    if (name === null && !body.hidden) {
        ghost_leave();
    }
    ear_draw();
    body.hidden = name === null;
    body.dataset.command = name ?? '';
    if (name === null) {
        body.replaceChildren();
        return;
    }
    /** @type {Node[]} */
    const parts = [element_make('h2', 'bay-title said', `/${name}`)];
    if (state.bayNote !== null) {
        const note = element_make('p', 'bay-note', state.bayNote.text);
        note.dataset.tone = state.bayNote.tone;
        note.setAttribute('role', 'status');
        parts.push(note);
    }
    body.replaceChildren(...parts, ...bay_build(name, manages));
    if (name === 'who') {
        who_draw();
    }
}

/**
 * Build the result of one command.
 *
 * @param {string} name - The command that is open.
 * @param {boolean} manages - Whether the grant may manage rooms.
 * @returns {Node[]} What goes under the command's name.
 */
function bay_build(name, manages) {
    switch (name) {
        case 'who': {
            const list = element_make('ul', 'who');
            list.id = 'who';
            const help = element_make('p', 'field-help');
            help.id = 'whoHelp';
            return [list, help];
        }
        case 'rooms':
            return [rooms_build()];
        case 'agents':
            return agents_build();
        case 'ring':
            return rings_build();
        case 'room': {
            // One who owns an organisation makes rooms in it, with or without the leave to manage rooms.
            const makes = manages || state.owns;
            return name_build({
                lead: makes ? 'Go to a room. A name that is new makes the room, and everyone who reads the rooms will see it.' : 'Go to a room.',
                label: 'name of the room',
                valid: address_checkIsValid,
                press: (typed) => (address_find(state.rooms, typed) !== null ? { label: 'go', role: '' } : makes ? { label: 'make the room', role: 'act' } : null),
                need: (typed) => (typed !== '' && !makes && address_checkIsValid(typed) ? 'There is no room of that name.' : ''),
                act: (typed) => void room_go(typed),
            });
        }
        case 'save':
            return name_build({
                lead: `Keep a copy of ${state.room} under a name. The room itself is left as it is.`,
                label: 'name of the copy',
                press: () => ({ label: 'save the copy', role: 'act' }),
                need: () => '',
                act: (typed) => void manage_do('save', typed),
            });
        case 'history':
            return history_build();
        case 'clear':
            return ask_build(
                `Empty the room ${state.room}? Everyone sees it empty. What it holds is archived first and can be restored.`,
                'clear the room',
                () => void manage_do('clear', ''),
            );
        case 'topic':
            return topic_build(manages);
        case 'timer':
            return timer_build(manages);
        case 'files':
            return files_build();
        case 'look':
            return look_build();
        case 'help':
            return [help_build(manages)];
        default:
            return [];
    }
}

/**
 * Tell the style sheet the look this reader chose, as one attribute per choice on the page's root.
 *
 * @param {import('./spark-core.js').Look} look - The look to show.
 */
function look_apply(look) {
    for (const choice of LOOK_CHOICES) {
        document.documentElement.dataset[`look${choice.key[0]?.toUpperCase() ?? ''}${choice.key.slice(1)}`] = look[choice.key];
    }
}

/**
 * Build the choices of look: each a row of presses, the one in force drawn hollow as a place and not an act.
 *
 * A press takes effect at once and is kept in this browser. Nothing here reaches the server or another reader.
 *
 * @returns {Node[]} A lead and one labelled row per choice.
 */
function look_build() {
    const look = look_parse(stored_read(localStorage, LOOK_KEY));
    /** @type {Node[]} */
    const parts = [element_make('p', 'bay-text', 'How the room looks to you. Only this browser changes; nobody else sees a difference.')];
    for (const choice of LOOK_CHOICES) {
        const row = element_make('div', 'bay-field look-choice');
        row.dataset.choice = choice.key;
        const pills = element_make('div', 'bay-actions');
        pills.setAttribute('role', 'group');
        pills.setAttribute('aria-label', choice.label);
        for (const option of choice.options) {
            const pill = pill_make(
                option.label,
                () => {
                    const next = { ...look_parse(stored_read(localStorage, LOOK_KEY)), [choice.key]: option.value };
                    stored_write(localStorage, LOOK_KEY, next);
                    look_apply(next);
                    deck_draw();
                },
                'more',
            );
            pill.setAttribute('aria-pressed', String(look[choice.key] === option.value));
            pills.append(pill);
        }
        row.append(element_make('span', 'field-label chrome', choice.label), pills);
        parts.push(row);
    }
    return parts;
}

/**
 * Build a question before an act that changes the room for everyone: the question, the act in amber, and the way out.
 *
 * @param {string} question - What is asked.
 * @param {string} label - The act's name.
 * @param {() => void} act - What pressing it does.
 * @returns {Node[]} The question and its two answers.
 */
function ask_build(question, label, act) {
    const actions = element_make('div', 'bay-actions');
    actions.append(pill_make(label, act, 'act'), pill_make('keep the room as it is', () => bay_open('who')));
    const text = element_make('p', 'bay-text', question);
    text.dataset.asking = 'true';
    return [text, actions];
}

/**
 * What a form that takes one name is made of.
 *
 * @typedef {object} NameForm
 * @property {string} lead - What the form is for.
 * @property {string} label - The input's name, read out.
 * @property {(typed: string) => { label: string, role: string } | null} press - The pill to offer for a good name, or null to offer none.
 * @property {(typed: string) => string} need - A reason no pill is offered, or empty for the usual one.
 * @property {(typed: string) => boolean} [valid] - Whether what is typed could be the name; a plain name if not given.
 * @property {(typed: string) => void} act - What pressing the pill does.
 */

/**
 * Build a form that takes one name. Its pill is there only while the name is one the server would take.
 *
 * @param {NameForm} form - The form's words and its act.
 * @returns {Node[]} The lead, the input and the row its pill appears in.
 */
function name_build(form) {
    const input = document.createElement('input');
    input.className = 'field-control';
    input.type = 'text';
    input.maxLength = 64;
    input.autocapitalize = 'none';
    input.spellcheck = false;
    input.setAttribute('aria-label', form.label);
    const actions = element_make('div', 'bay-actions');
    const draw = () => {
        const typed = input.value.trim();
        const isName = form.valid === undefined ? ROOM_NAME_PATTERN.test(typed) : form.valid(typed);
        const offer = isName ? form.press(typed) : null;
        if (offer !== null) {
            actions.replaceChildren(pill_make(offer.label, () => form.act(typed), offer.role));
            return;
        }
        const usual = typed === '' ? 'Type a name.' : 'Letters, digits, dot, dash or underscore, starting with a letter or digit.';
        actions.replaceChildren(element_make('span', 'need', form.need(typed) || usual));
    };
    input.addEventListener('input', draw);
    input.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
            event.preventDefault();
            actions.querySelector('.pill')?.dispatchEvent(new MouseEvent('click'));
        }
    });
    draw();
    return [element_make('p', 'bay-text', form.lead), input, actions];
}

/**
 * Build the list of rooms: each a press that goes there, with what is unread in it.
 *
 * @returns {Node} The list.
 */
function rooms_build() {
    const unread = unread_count(state.lines, state.seen, state.grant?.agent ?? '');
    const list = element_make('ul', 'bay-list');
    const groups = rooms_group(state.rooms, state.orgs);
    for (const room of groups.flatMap((group) => group.rooms)) {
        const group = groups.find((each) => each.rooms[0] === room);
        if (group !== undefined && groups.length > 1) {
            list.append(element_make('li', 'bay-org chrome', `+${group.org}`));
        }
        const row = element_make('li', 'bay-row');
        const count = unread[room] ?? 0;
        const where = room === state.room ? 'on show' : count === 0 ? 'nothing unread' : `${count} unread`;
        row.append(element_make('span', 'bay-name said', room), element_make('span', 'bay-meta', where));
        if (room !== state.room) {
            row.append(pill_make('go', () => void room_go(room), 'more'));
        }
        list.append(row);
    }
    return list;
}

/**
 * Build the list of commands, each with what it does, and for those this grant may not use, a word saying so.
 *
 * @param {boolean} manages - Whether the grant may manage rooms.
 * @returns {Node} The list.
 */
function help_build(manages) {
    const list = element_make('dl', 'bay-help');
    for (const info of COMMANDS) {
        const barred = (info.manages && !manages) || (info.files && !scope_checkReadsFiles(state.grant?.scope ?? ''));
        const usage = element_make('dt', 'said', `/${info.name}${info.argument === '' ? '' : ` ${info.argument}`}`);
        const what = element_make('dd', '', barred ? `${info.help}. Not for this browser: its grant may not ${info.files ? 'read files' : 'manage rooms'}.` : info.help);
        usage.dataset.barred = String(barred);
        list.append(usage, what);
    }
    return list;
}

/**
 * Build the copies of the room on show, or the question before one of them replaces it.
 *
 * The list is fetched when the command opens; until it arrives the panel says so.
 *
 * @returns {Node[]} The question, the list, or a line saying it is being fetched.
 */
function history_build() {
    if (state.bayAsk !== null) {
        const copy = state.bayAsk;
        return ask_build(
            `Replace the room ${state.room} with the copy ${copy}? Everyone sees the copy. What the room holds now is archived first.`,
            'restore the copy',
            () => void manage_do('restore', copy),
        );
    }
    const copies = state.copies;
    if (copies !== null && copies.room === state.room && copies.failed) {
        return [retry_build(() => {
            state.copies = null;
            bay_open('history');
        })];
    }
    if (copies === null || copies.room !== state.room) {
        void copies_fetch();
        return [element_make('p', 'bay-text', `Fetching the copies of ${state.room}…`)];
    }
    if (copies.records.length === 0) {
        return [element_make('p', 'bay-text', `Nothing of ${state.room} is saved or archived yet.`)];
    }
    const list = element_make('ul', 'bay-list');
    for (const each of copies.records) {
        const row = element_make('li', 'bay-row');
        const name = String(each.name ?? '');
        const when = String(each.saved_at ?? '').slice(0, 16).replace('T', ' ');
        row.append(
            element_make('span', 'bay-name said', name),
            element_make('span', 'bay-meta', `${each.kind}, ${each.message_count ?? 0} messages, ${when}Z`),
            pill_make('restore', () => {
                state.bayAsk = name;
                state.bayNote = null;
                deck_draw();
            }, 'more'),
        );
        list.append(row);
    }
    return [element_make('p', 'bay-text', 'Saved copies you named; archives were kept when the room was cleared or replaced.'), list];
}

/**
 * Fetch the copies of the room on show, and draw them if their command is still the one open.
 */
async function copies_fetch() {
    const room = state.room;
    if (state.copiesBusy === room) {
        return;
    }
    state.copiesBusy = room;
    try {
        const listed = await api_call(`${roomPath_build(room)}/saved`);
        const records = (Array.isArray(listed) ? listed : []).filter((each) => typeof each === 'object' && each !== null);
        state.copies = { room, records, failed: false };
    } catch (error) {
        state.copies = { room, records: [], failed: true };
        refusal_show('history', error, 'Not fetched');
        return;
    } finally {
        state.copiesBusy = '';
    }
    if (state.bay === 'history' && state.room === room) {
        deck_draw();
    }
}

/**
 * Build what the timer command shows: the room's timer, and for a manager the form that sets it and the press that stops it.
 *
 * @param {boolean} manages - Whether the grant may manage rooms.
 * @returns {Node[]} The account of the timer and its controls.
 */
function timer_build(manages) {
    const known = state.timer;
    if (known !== null && known.room === state.room && known.failed) {
        return [retry_build(() => {
            state.timer = null;
            bay_open('timer');
        })];
    }
    if (known === null || known.room !== state.room) {
        void timer_fetch();
        return [element_make('p', 'bay-text', `Asking after the timer of ${state.room}…`)];
    }
    /** @type {Node[]} */
    const parts = [element_make('p', 'bay-text', timer_describe(known.info))];
    if (!manages) {
        parts.push(element_make('p', 'field-help', 'A timer says a line when the room has gone quiet, to get it talking again. Setting one needs a grant that may manage rooms.'));
        return parts;
    }
    if (known.info.active === true) {
        const stop = element_make('div', 'bay-actions');
        stop.append(pill_make('stop the timer', () => void timer_do(null)));
        parts.push(stop);
    }
    const seconds = document.createElement('input');
    seconds.className = 'field-control bay-seconds';
    seconds.type = 'text';
    seconds.inputMode = 'numeric';
    seconds.maxLength = 6;
    seconds.value = '300';
    seconds.setAttribute('aria-label', 'seconds of quiet');
    const text = document.createElement('input');
    text.className = 'field-control';
    text.type = 'text';
    text.maxLength = 500;
    text.setAttribute('aria-label', 'the line to say');
    const actions = element_make('div', 'bay-actions');
    const draw = () => {
        const request = timer_parse(`${seconds.value.trim()} ${text.value}`);
        if (request === null) {
            actions.replaceChildren(element_make('span', 'need', 'Give the seconds of quiet.'));
        } else if (request.text === '' && topic_get() === '') {
            actions.replaceChildren(element_make('span', 'need', 'Give the line to say, or set a topic for the timer to speak of.'));
        } else if (request.seconds < TIMER_SECONDS_MINIMUM || request.seconds > TIMER_SECONDS_MAXIMUM) {
            actions.replaceChildren(element_make('span', 'need', 'The wait is 60 seconds at least and a day at most.'));
        } else {
            actions.replaceChildren(pill_make('set the timer', () => void timer_do(request), 'act'));
        }
    };
    for (const input of [seconds, text]) {
        input.addEventListener('input', draw);
        input.addEventListener('keydown', (event) => {
            if (event.key === 'Enter') {
                event.preventDefault();
                actions.querySelector('.pill')?.dispatchEvent(new MouseEvent('click'));
            }
        });
    }
    draw();
    const wait = element_make('label', 'bay-field');
    wait.append(element_make('span', 'field-label chrome', 'quiet for, seconds'), seconds);
    const line = element_make('label', 'bay-field');
    text.placeholder = topic_get() === '' ? '' : 'left empty, it speaks of the topic';
    line.append(element_make('span', 'field-label chrome', 'then say'), text);
    parts.push(
        wait,
        line,
        actions,
        element_make('p', 'field-help', 'The line is said under the name timer, and wakes every agent that listens to this room. It stops after 5 nudges in a row that nobody answers, or when the server restarts.'),
    );
    return parts;
}

/**
 * Ask the server after the timer of the room on show, and draw it if its command is still the one open.
 */
async function timer_fetch() {
    const room = state.room;
    if (state.timerBusy === room) {
        return;
    }
    state.timerBusy = room;
    try {
        const info = await api_call(`${roomPath_build(room)}/timer`);
        state.timer = { room, info: /** @type {Record<string, unknown>} */ (typeof info === 'object' && info !== null ? info : {}), failed: false };
    } catch (error) {
        state.timer = { room, info: {}, failed: true };
        refusal_show('timer', error, 'Not fetched');
        return;
    } finally {
        state.timerBusy = '';
    }
    if (state.bay === 'timer' && state.room === room) {
        deck_draw();
    }
}

/**
 * Set the timer of the room on show, or stop it, and say what the server then says of it.
 *
 * @param {import('./spark-core.js').TimerRequest | null} request - The timer to set, or null to stop the one there is.
 */
async function timer_do(request) {
    const room = state.room;
    const path = `${roomPath_build(room)}/timer`;
    try {
        const info =
            request === null
                ? await api_call(path, { method: 'DELETE' })
                : await api_call(path, { method: 'PUT', json: { seconds: request.seconds, text: request.text } });
        state.timer = { room, info: /** @type {Record<string, unknown>} */ (typeof info === 'object' && info !== null ? info : {}), failed: false };
        bay_open('timer', request === null ? 'The timer is off.' : 'The timer is set.');
    } catch (error) {
        refusal_show('timer', error, 'Not done');
    }
}

/**
 * Show a refusal or a failure in a command's result, or sign out if the grant is gone.
 *
 * @param {string} name - The command it belongs to.
 * @param {unknown} error - What was thrown.
 * @param {string} lead - How to begin: `Not done` or `Not fetched`.
 */
function refusal_show(name, error, lead) {
    if (error instanceof GrantLost) {
        signOut_do('The grant has lapsed or was revoked; pair again');
        return;
    }
    const why = error instanceof ServerRefusal ? error.message : 'the server could not be reached.';
    const shown = name === 'restore' || name === 'clear' ? 'history' : name;
    bay_open(shown, `${lead}: ${why} Nothing was changed.`, 'bad');
}

/**
 * Build the press that asks the server again after a fetch failed.
 *
 * @param {() => void} again - What pressing it does.
 * @returns {Node} The row holding the press.
 */
function retry_build(again) {
    const actions = element_make('div', 'bay-actions');
    actions.append(pill_make('ask again', again, 'more'));
    return actions;
}

/**
 * Go to a room, making it first if it is not there.
 *
 * @param {string} name - The room, as `name` or `org/name`.
 */
async function room_go(name) {
    const known = address_find(state.rooms, name);
    if (known !== null) {
        room_show(known);
        bay_open('rooms');
        return;
    }
    let made;
    try {
        made = await api_call(roomsPath_build(name), { method: 'POST', json: { name: address_parse(name).name } });
    } catch (error) {
        refusal_show('room', error, 'Not made');
        return;
    }
    // The server says which organisation the room is in: the reader's own, for one who owns one.
    const org = typeof made?.org === 'string' ? made.org : (address_parse(name).org ?? HOUSE_ORG);
    const address = address_build(org, address_parse(name).name);
    state.orgs[address] = org;
    rooms_add([address]);
    room_show(address);
    bay_open('rooms', `Made the room ${address}.`);
}

/**
 * Save, clear or restore the room on show, and say in the panel what happened.
 *
 * @param {'save' | 'restore' | 'clear'} act - The act.
 * @param {string} name - The copy to save as or restore from; empty for clear.
 */
async function manage_do(act, name) {
    const room = state.room;
    const path = roomPath_build(room);
    try {
        if (act === 'save') {
            const saved = /** @type {Record<string, unknown>} */ (await api_call(`${path}/save`, { method: 'POST', json: { name } }));
            state.copies = null;
            bay_open('history', `Saved ${saved.message_count} messages as ${saved.name}.`);
            return;
        }
        const done = /** @type {Record<string, unknown>} */ (
            act === 'clear' ? await api_call(`${path}/clear`, { method: 'POST' }) : await api_call(`${path}/restore`, { method: 'POST', json: { name } })
        );
        await room_reload(room);
        state.copies = null;
        const archived = done.archive === null || done.archive === undefined ? '' : String(done.archive);
        if (act === 'clear') {
            bay_open('history', archived === '' ? 'The room was already empty.' : `Cleared ${done.cleared} messages; archived as ${archived}.`);
        } else {
            bay_open('history', `Restored ${done.restored} messages from ${name}${archived === '' ? '' : `; the room it replaced is archived as ${archived}`}.`);
        }
    } catch (error) {
        refusal_show(act, error, 'Not done');
    }
}

/**
 * Run a typed command. Its answer appears in the commands panel, never among the lines.
 *
 * @param {import('./spark-core.js').Command} command - The command, taken apart.
 */
async function command_run(command) {
    const manages = scope_checkManages(state.grant?.scope ?? '');
    const info = command.info;
    const argument = command.argument;
    if (info === null) {
        bay_open('help', `There is no command /${command.name}.`, 'bad');
        return;
    }
    if (info.manages && !manages) {
        bay_open('help', `/${info.name} is not for this browser: its grant may not manage rooms. Sign out and join again asking to manage rooms.`, 'bad');
        return;
    }
    if (info.files && !scope_checkReadsFiles(state.grant?.scope ?? '')) {
        bay_open('help', `/${info.name} is not for this browser: its grant may not read files. Sign out and join again asking to browse files.`, 'bad');
        return;
    }
    const named = ROOM_NAME_PATTERN.test(argument);
    const badName = 'A name is letters, digits, dot, dash or underscore, up to 64, starting with a letter or digit.';
    switch (info.name) {
        case 'quit':
            state.askingSignOut = true;
            foot_draw();
            return;
        case 'room':
            if (argument === '') {
                bay_open('room');
            } else if (!address_checkIsValid(argument)) {
                bay_open('room', badName, 'bad');
            } else if (address_find(state.rooms, argument) !== null || manages || state.owns) {
                await room_go(argument);
            } else {
                bay_open('rooms', `There is no room ${argument}, and this browser's grant may not make one.`, 'bad');
            }
            return;
        case 'save':
            if (argument === '') {
                bay_open('save');
            } else if (!named) {
                bay_open('save', badName, 'bad');
            } else {
                await manage_do('save', argument);
            }
            return;
        case 'restore':
            if (!named) {
                bay_open('history', argument === '' ? 'Press restore beside the copy to put back.' : badName, argument === '' ? '' : 'bad');
            } else {
                bay_open('history');
                state.bayAsk = argument;
                deck_draw();
            }
            return;
        case 'topic':
            await topicCommand_run(argument, manages);
            return;
        case 'timer':
            await timerCommand_run(argument, manages);
            return;
        case 'files':
            if (argument === '') {
                bay_open('files');
            } else {
                await path_open(path_clean(argument));
            }
            return;
        case 'agents':
            state.agents = null;
            bay_open('agents');
            return;
        case 'admit':
            await admit_run(argument);
            return;
        case 'place':
            await place_run(argument);
            return;
        case 'ring':
            await ring_run(argument);
            return;
        case 'dismiss':
            await dismiss_run(argument);
            return;
        case 'org':
            await org_make(argument);
            return;
        case 'move':
            await room_move(argument);
            return;
        default:
            bay_open(info.name);
    }
}

/**
 * Name the organisation of the room on show.
 *
 * @returns {string} The organisation.
 */
function org_get() {
    return state.orgs[state.room] ?? address_parse(state.room).org ?? HOUSE_ORG;
}

/**
 * Build the result of `/agents`: who the owner has admitted, each with the means to dismiss it.
 *
 * @returns {Node[]} What to show.
 */
function agents_build() {
    const org = org_get();
    const help = element_make(
        'p',
        'field-help',
        `An agent of yours pairs with "musings-pair device --agent NAME" and shows a code. Type /admit CODE NAME to let it into every room of +${org}, or /admit CODE NAME ROOM to hold it to a room. Add the word files to let it read and write your files. It reads and posts, and can do nothing else. To change its rooms later, with no new code, type /place NAME for every room or /place NAME ROOM for the rooms named.`,
    );
    const known = state.agents;
    if (known !== null && known.org === org && known.failed) {
        return [element_make('p', 'bay-text', `The agents of +${org} could not be fetched. Only its owner may list them.`), retry_build(() => void agents_fetch())];
    }
    if (known === null || known.org !== org || known.list === null) {
        void agents_fetch();
        return [element_make('p', 'bay-text', `Asking after the agents of +${org}…`)];
    }
    if (known.list.length === 0) {
        return [element_make('p', 'bay-text', `No agent has been admitted to +${org}.`), help];
    }
    const list = element_make('ul', 'bay-list');
    for (const agent of known.list) {
        const row = element_make('li', 'bay-row');
        const rooms = Array.isArray(agent.rooms) ? agent.rooms.join(', ') : 'every room';
        const scopes = Array.isArray(agent.scopes) && agent.scopes.includes('files:write') ? ', and files' : '';
        row.append(element_make('span', 'bay-name said', String(agent.agent)), element_make('span', 'bay-meta', `${rooms}${scopes}`));
        const presses = element_make('span', 'bay-presses');
        if (Array.isArray(agent.rooms)) {
            presses.append(pill_make('every room', () => void place_run(String(agent.agent)), 'more'));
        }
        presses.append(pill_make('dismiss', () => void dismiss_run(String(agent.agent)), 'act'));
        row.append(presses);
        list.append(row);
    }
    return [list, help];
}

/**
 * Ask the server for the agents of the organisation of the room on show.
 */
async function agents_fetch() {
    const org = org_get();
    state.agents = { org, list: null, failed: false };
    try {
        const listed = await api_call(`/orgs/${encodeURIComponent(org)}/agents`);
        state.agents = { org, list: Array.isArray(listed) ? listed : [], failed: false };
    } catch (error) {
        if (error instanceof GrantLost) {
            signOut_do('The grant has lapsed or was revoked; pair again');
            return;
        }
        state.agents = { org, list: null, failed: true };
    }
    if (state.bay === 'agents') {
        deck_draw();
    }
}

/** What `/ring` says of itself, under its list. */
const RING_HELP =
    'The server cannot start an agent that is not listening. A ring reaches out when the agent is named in a room of yours, or when a line names @all. Type /ring NAME ADDRESS with an email address, or with an https address that the server will POST the line to. /ring NAME test sends it now, and /ring NAME off takes it away. A timer whose line names the agent rings it too.';

/**
 * Build the result of `/ring`: the rings of the organisation, each with the means to try it and to take it away.
 *
 * @returns {Node[]} What to show.
 */
function rings_build() {
    const org = org_get();
    const help = element_make('p', 'field-help', RING_HELP);
    const known = state.rings;
    if (known !== null && known.org === org && known.failed) {
        return [element_make('p', 'bay-text', `The rings of +${org} could not be fetched. Only its owner may list them.`), retry_build(() => void rings_fetch())];
    }
    if (known === null || known.org !== org || known.list === null) {
        void rings_fetch();
        return [element_make('p', 'bay-text', `Asking after the rings of +${org}…`)];
    }
    if (known.list.length === 0) {
        return [element_make('p', 'bay-text', `No ring is set in +${org}.`), help];
    }
    const list = element_make('ul', 'bay-list');
    for (const ring of known.list) {
        const row = element_make('li', 'bay-row');
        const agent = String(ring.agent);
        const went = typeof ring.last_at !== 'string' ? 'not sent yet' : typeof ring.last_failure === 'string' ? `last try failed: ${ring.last_failure}` : 'last sent well';
        row.append(element_make('span', 'bay-name said', agent), element_make('span', 'bay-meta', `${String(ring.kind)} to ${String(ring.target)}, ${went}`));
        const presses = element_make('span', 'bay-presses');
        presses.append(pill_make('test', () => void ring_run(`${agent} test`), 'more'), pill_make('off', () => void ring_run(`${agent} off`), 'act'));
        row.append(presses);
        list.append(row);
    }
    return [list, help];
}

/**
 * Ask the server for the rings of the organisation of the room on show.
 */
async function rings_fetch() {
    const org = org_get();
    state.rings = { org, list: null, failed: false };
    try {
        const listed = await api_call(`/orgs/${encodeURIComponent(org)}/rings`);
        state.rings = { org, list: Array.isArray(listed) ? listed : [], failed: false };
    } catch (error) {
        if (error instanceof GrantLost) {
            signOut_do('The grant has lapsed or was revoked; pair again');
            return;
        }
        state.rings = { org, list: null, failed: true };
    }
    if (state.bay === 'ring') {
        deck_draw();
    }
}

/**
 * Run `/ring`: list the rings of the organisation, or set, try or take away an agent's.
 *
 * @param {string} argument - What followed the command; nothing lists the rings.
 */
async function ring_run(argument) {
    state.rings = null;
    if (argument.trim() === '') {
        bay_open('ring');
        return;
    }
    const asked = ring_parse(argument);
    if (asked === null) {
        bay_open('ring', 'Type /ring NAME ADDRESS, with an email address or an https address; or /ring NAME test, or /ring NAME off.', 'bad');
        return;
    }
    const path = `/orgs/${encodeURIComponent(org_get())}/rings/${encodeURIComponent(asked.agent)}`;
    try {
        if (asked.action === 'set') {
            await api_call(path, { method: 'PUT', json: { kind: asked.kind, target: asked.target } });
            bay_open('ring', `${asked.agent} is now rung by ${asked.kind} when it is named. Type /ring ${asked.agent} test to try it.`);
        } else if (asked.action === 'off') {
            await api_call(path, { method: 'DELETE' });
            bay_open('ring', `${asked.agent} is no longer rung.`);
        } else {
            const tried = await api_call(`${path}/test`, { method: 'POST' });
            const failed = (Array.isArray(tried) ? tried : []).filter((each) => typeof each.last_failure === 'string');
            if (failed.length === 0) {
                bay_open('ring', `Sent to ${asked.agent}. Whether it woke is for the agent to say.`);
            } else {
                bay_open('ring', `Not sent to ${asked.agent}: ${failed.map((each) => `${String(each.kind)} failed with ${String(each.last_failure)}`).join('; ')}.`, 'bad');
            }
        }
    } catch (error) {
        refusal_show('ring', error, 'Not done');
    }
}

/**
 * Run `/admit`: let one of the owner's own agents into the organisation of the room on show.
 *
 * @param {string} argument - What followed the command.
 */
async function admit_run(argument) {
    const asked = admit_parse(argument);
    if (asked === null) {
        bay_open('agents', 'Type /admit CODE NAME, with the ten-character code the agent shows and the name it paired under; rooms may follow.', 'bad');
        return;
    }
    const org = org_get();
    try {
        await api_call(`/orgs/${encodeURIComponent(org)}/admit`, {
            method: 'POST',
            json: { user_code: asked.code, agent: asked.agent, files: asked.files, ...(asked.rooms === null ? {} : { rooms: asked.rooms }) },
        });
    } catch (error) {
        refusal_show('agents', error, 'Not admitted');
        return;
    }
    state.agents = null;
    const where = asked.rooms === null ? `every room of +${org}` : asked.rooms.join(', ');
    bay_open('agents', `Admitted ${asked.agent} to ${where}. It is listed once its device has collected its grant.`);
}

/**
 * Run `/place`: say again which rooms an agent of the owner's may be in, without a new code.
 *
 * @param {string} argument - What followed the command: the agent, then the rooms if it is to be held to some.
 */
async function place_run(argument) {
    const asked = place_parse(argument);
    if (asked === null) {
        bay_open('agents', 'Type /place NAME to let an agent of yours into every room, or /place NAME ROOM to hold it to the rooms named.', 'bad');
        return;
    }
    const org = org_get();
    try {
        await api_call(`/orgs/${encodeURIComponent(org)}/agents/${encodeURIComponent(asked.agent)}/rooms`, {
            method: 'PUT',
            json: asked.rooms === null ? {} : { rooms: asked.rooms },
        });
    } catch (error) {
        refusal_show('agents', error, 'Not changed');
        return;
    }
    state.agents = null;
    const where = asked.rooms === null ? `every room of +${org}, those made later too` : asked.rooms.join(', ');
    bay_open('agents', `${asked.agent} may now be in ${where}. It needs no new code.`);
}

/**
 * Run `/dismiss`: end every grant an agent holds in the organisation of the room on show.
 *
 * @param {string} name - The agent.
 */
async function dismiss_run(name) {
    const org = org_get();
    try {
        const listed = await api_call(`/orgs/${encodeURIComponent(org)}/agents`);
        const held = (Array.isArray(listed) ? listed : []).filter((each) => each.agent === name && typeof each.grant_id === 'string');
        if (held.length === 0) {
            state.agents = null;
            bay_open('agents', `No agent of +${org} is named ${name}.`, 'bad');
            return;
        }
        for (const each of held) {
            await api_call(`/orgs/${encodeURIComponent(org)}/agents/${encodeURIComponent(each.grant_id)}`, { method: 'DELETE' });
        }
    } catch (error) {
        refusal_show('agents', error, 'Not dismissed');
        return;
    }
    state.agents = null;
    bay_open('agents', `Dismissed ${name}. Its grant no longer works.`);
}

/**
 * Run `/org`: make an organisation, as an administrator.
 *
 * @param {string} name - The organisation.
 */
async function org_make(name) {
    try {
        await api_call('/orgs', { method: 'POST', json: { name } });
    } catch (error) {
        refusal_show('rooms', error, 'Not made');
        return;
    }
    bay_open('rooms', `There is an organisation +${name}. /room ${name}/NAME makes a room in it; /move ${name} moves this room there.`);
}

/**
 * Run `/move`: move the room on show to another organisation, as an administrator.
 *
 * @param {string} org - The organisation to move it to.
 */
async function room_move(org) {
    const from = state.room;
    let moved;
    try {
        moved = await api_call(`/orgs/${encodeURIComponent(org_get())}/rooms/${encodeURIComponent(address_parse(from).name)}/move`, {
            method: 'POST',
            json: { to: org },
        });
    } catch (error) {
        refusal_show('rooms', error, 'Not moved');
        return;
    }
    const to = address_build(String(moved?.org ?? org), address_parse(from).name);
    // The room is known by a new word: what was held under the old one is read again under the new.
    state.rooms = state.rooms.map((room) => (room === from ? to : room));
    state.lines = state.lines.filter((line) => line.room !== from);
    state.seen[to] = state.seen[from] ?? 0;
    state.orgs[to] = String(moved?.org ?? org);
    room_show(to);
    await room_reload(to);
    bay_open('rooms', `Moved ${from} to +${org}. It is now ${to}.`);
}

/**
 * What is known of one directory's contents.
 *
 * @typedef {object} Listing
 * @property {'fetching' | 'ready' | 'failed'} status - Whether its entries are on their way, here, or did not come.
 * @property {Record<string, unknown>[]} entries - What it holds, folders first; empty until ready.
 * @property {string} why - For a failure, the reason; else empty.
 */

/**
 * The file browser in the middle of the page.
 *
 * @typedef {object} Browser
 * @property {boolean} open - Whether it is on show, in place of the room's lines.
 * @property {Set<string>} expanded - The folders whose branches are open in the tree.
 * @property {Map<string, Listing>} listings - What is known of each folder looked into, by path.
 * @property {string} selected - The folder or file on show beside the tree; empty for the top.
 * @property {'dir' | 'file'} selectedKind - Which of the two the selection is.
 * @property {'tree' | 'item'} narrowPane - On a narrow page, which of the tree and the selection is on show.
 * @property {string} note - What was last said about a download of the selection; empty when nothing was.
 */

/**
 * A file on show beside the tree.
 *
 * @typedef {object} Viewed
 * @property {string} path - The file, relative to the base.
 * @property {number} bytes - Its size.
 * @property {'fetching' | 'image' | 'text' | 'video' | 'audio' | 'other' | 'failed'} kind - How it is shown.
 * @property {string} url - For an image, the address of the bytes held by this page; for film or sound, the link it is played through; else empty.
 * @property {HTMLMediaElement} [player] - For film or sound, the one player, kept so that drawing the page again does not start it over.
 * @property {string} text - For text, the text; for a failure, the reason; else empty.
 * @property {'markdown' | 'asciidoc' | 'none'} [markup] - For text, the markup it is written in.
 * @property {DocumentFragment | null} [laidOut] - For text in a markup, the document laid out; `null` if that failed.
 * @property {string[]} [pictures] - Addresses of the bytes this page holds for the document's pictures.
 */

/**
 * Build what the files command says in the panel. The files themselves are in the middle, where there is room.
 *
 * @returns {Node[]} A line saying where the browser is and how to leave it.
 */
function files_build() {
    const where = state.browser.selected === '' ? 'the top' : state.browser.selected;
    return [
        element_make('p', 'bay-text', `The files are open in the middle, at ${where}.`),
        element_make('p', 'field-help', `Press /files again, or Esc, to go back to ${state.room}. A path can be typed, as /files harbor/out.`),
    ];
}

/**
 * Open the file browser in the middle of the page, at the place it was last left.
 */
function browser_open() {
    state.browser.open = true;
    if (state.sideOpen && state.bayNote === null && window.matchMedia('(max-width: 960px)').matches) {
        // On a narrow page the commands and the files share one column, and the files are what was asked for.
        controls_set(false);
    }
    listings_refresh();
    browser_draw();
}

/**
 * Ask the server again for every folder on show: the top, each open branch, and the selected folder.
 *
 * Agents save files while the page is open, so what was listed a while ago is not what is there now.
 * What was listed stays on show until the new answer comes.
 */
function listings_refresh() {
    const shown = new Set(['', ...state.browser.expanded]);
    if (state.browser.selectedKind === 'dir') {
        shown.add(state.browser.selected);
    }
    for (const path of shown) {
        listing_fetch(path, true);
    }
}

/**
 * Close the file browser and put the room's lines back. Does nothing if it is not open.
 */
function browser_close() {
    if (!state.browser.open) {
        return;
    }
    state.browser.open = false;
    viewed_drop();
    if (state.browser.selectedKind === 'file') {
        // A file is fetched afresh when it is next asked for, so the place kept is its folder.
        state.browser.selected = crumbs_build(state.browser.selected).at(-2)?.path ?? '';
        state.browser.selectedKind = 'dir';
    }
    browser_draw();
    element_get('lines').scrollTop = element_get('lines').scrollHeight;
}

/**
 * Let go of the file on show, and of the bytes this page holds for it.
 */
function viewed_drop() {
    if (state.viewing !== null) {
        viewed_release(state.viewing);
    }
    state.viewing = null;
}

/**
 * Give back the bytes this page holds for a file: its picture, or the pictures of its document.
 *
 * @param {Viewed} viewed - The file.
 */
function viewed_release(viewed) {
    if (viewed.player !== undefined) {
        // Stop what is playing and let go of what it has fetched; a player left with a source keeps the connection.
        viewed.player.pause();
        viewed.player.removeAttribute('src');
        viewed.player.load();
    }
    for (const url of [viewed.url, ...(viewed.pictures ?? [])]) {
        if (url !== '') {
            URL.revokeObjectURL(url);
        }
    }
}

/** What a laid-out document may not hold: anything that styles the page, takes input, or embeds another. */
const DOC_FORBIDDEN_TAGS = ['style', 'form', 'input', 'button', 'textarea', 'select', 'option', 'iframe', 'frame', 'object', 'embed', 'video', 'audio', 'source', 'svg', 'math', 'link', 'meta', 'base'];
/** Attributes a laid-out document may not carry: its own styling, and names that could shadow the page's. */
const DOC_FORBIDDEN_ATTRIBUTES = ['style', 'id', 'name', 'srcset', 'sizes'];
/** The schemes a link in a document may lead to; any other link is shown as plain text. */
const DOC_LINK_SCHEMES = ['http:', 'https:', 'mailto:'];

/**
 * Lay a text file out as the document its markup describes.
 *
 * The markup is converted by a library and the result is passed through a sanitiser before it is ever part
 * of the page, so nothing an agent saved can run as script here. The libraries are fetched from this server
 * the first time a document is opened, not with the page.
 *
 * @param {string} text - The file's text.
 * @param {'markdown' | 'asciidoc'} markup - The markup it is written in.
 * @returns {Promise<DocumentFragment>} The document, not yet on the page.
 * @throws {Error} If a library cannot be fetched, or cannot convert the text.
 */
async function doc_render(text, markup) {
    const { default: purify } = await import('./vendor/purify.es.js');
    /** @type {string} */
    let html;
    if (markup === 'markdown') {
        const { marked } = await import('./vendor/marked.esm.js');
        html = /** @type {string} */ (marked.parse(text, { async: false, gfm: true }));
    } else {
        const { convert } = await import('./vendor/asciidoctor.js');
        html = await convert(text, { safe: 'secure', standalone: false, attributes: { showtitle: true } });
    }
    return /** @type {DocumentFragment} */ (
        purify.sanitize(html, { RETURN_DOM_FRAGMENT: true, FORBID_TAGS: DOC_FORBIDDEN_TAGS, FORBID_ATTR: DOC_FORBIDDEN_ATTRIBUTES })
    );
}

/**
 * Make a laid-out document safe to follow and complete: its links open elsewhere, and its pictures are fetched.
 *
 * A link to another site opens in a new tab and tells that site nothing of this one. Any other link is left
 * as text. A picture the document names by a relative address is one of the saved files, and is fetched with
 * the reader's grant; a picture from anywhere else is not loaded, and its description stands in for it.
 *
 * @param {DocumentFragment} doc - The document, as `doc_render` made it.
 * @param {string} path - Path of the file it came from, which relative addresses are read from.
 * @returns {Promise<string[]>} Addresses of the bytes this page now holds for the pictures.
 */
async function doc_finish(doc, path) {
    for (const link of doc.querySelectorAll('a')) {
        let scheme = '';
        try {
            scheme = new URL(link.getAttribute('href') ?? '', 'relative:/').protocol;
        } catch {
            scheme = '';
        }
        if (DOC_LINK_SCHEMES.includes(scheme)) {
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
        } else {
            link.replaceWith(...link.childNodes);
        }
    }
    /** @type {string[]} */
    const held = [];
    await Promise.all([...doc.querySelectorAll('img')].map(async (image) => {
        const target = target_resolve(path, image.getAttribute('src') ?? '');
        const named = image.getAttribute('alt') || image.getAttribute('src') || 'picture';
        const isPicture = target !== null && file_classify(target, 0) === 'image';
        try {
            if (!isPicture) {
                throw new Error('not a saved picture');
            }
            const response = /** @type {Response} */ (await api_call(filePath_encode(/** @type {string} */ (target)), { raw: true }));
            const url = URL.createObjectURL(await response.blob());
            held.push(url);
            image.src = url;
            image.alt = named;
            image.className = 'viewer-image';
        } catch (error) {
            if (error instanceof GrantLost) {
                throw error;
            }
            image.replaceWith(element_make('span', 'doc-missing', `[picture: ${named}]`));
        }
    }));
    return held;
}

/**
 * Fetch a folder's contents, unless they are here or on their way, and draw the browser when they arrive.
 *
 * @param {string} path - The folder, relative to the base; empty for the top.
 * @param {boolean} [afresh] - Fetch even if its contents are already here.
 */
function listing_fetch(path, afresh = false) {
    const known = state.browser.listings.get(path);
    if (known !== undefined && (known.status === 'fetching' || (known.status === 'ready' && !afresh))) {
        return;
    }
    state.browser.listings.set(path, { status: 'fetching', entries: known?.entries ?? [], why: '' });
    void (async () => {
        try {
            const listing = /** @type {Record<string, unknown>} */ (await api_call(filePath_encode(path)));
            state.browser.listings.set(path, { status: 'ready', entries: entries_sort(listing.entries), why: '' });
        } catch (error) {
            if (error instanceof GrantLost) {
                signOut_do('The grant has lapsed or was revoked; pair again');
                return;
            }
            const why = error instanceof ServerRefusal ? error.message : 'The server could not be reached.';
            state.browser.listings.set(path, { status: 'failed', entries: [], why });
        }
        browser_draw();
    })();
}

/**
 * Put a listing's entries in the order they are shown: folders first, each kind by name.
 *
 * @param {unknown} entries - The entries as the server gave them.
 * @returns {Record<string, unknown>[]} The entries, ordered; empty if they are not a list.
 */
function entries_sort(entries) {
    const listed = (Array.isArray(entries) ? entries : []).filter((each) => typeof each === 'object' && each !== null);
    return [...listed.filter((each) => each.kind === 'dir'), ...listed.filter((each) => each.kind !== 'dir')];
}

/**
 * Open or close a folder's branch in the tree.
 *
 * @param {string} path - The folder.
 */
function branch_toggle(path) {
    if (state.browser.expanded.has(path)) {
        state.browser.expanded.delete(path);
    } else {
        state.browser.expanded.add(path);
        listing_fetch(path, true);
    }
    browser_draw();
}

/**
 * Select a folder or a file: a folder's contents are listed beside the tree, and a file is shown there.
 *
 * @param {string} path - What was chosen, relative to the base; empty for the top.
 * @param {'dir' | 'file'} kind - Which it is.
 * @param {number} [bytes] - For a file, its size as its folder's listing gave it.
 */
function item_select(path, kind, bytes = 0) {
    viewed_drop();
    state.browser.note = '';
    state.browser.selected = path;
    state.browser.selectedKind = kind;
    for (const crumb of crumbs_build(path).slice(0, kind === 'dir' ? undefined : -1)) {
        state.browser.expanded.add(crumb.path);
        listing_fetch(crumb.path);
    }
    if (kind === 'dir') {
        listing_fetch(path, true);
        browser_draw();
    } else {
        state.browser.narrowPane = 'item';
        void file_load(path, bytes);
    }
    if (state.bay === 'files') {
        deck_draw();
    }
}

/**
 * Go to a typed path among the files: select it as a folder or as a file, whichever the server says it is.
 *
 * The server says which in a header of its answer, since a listing and a JSON file are otherwise alike.
 *
 * @param {string} path - The path, relative to the base; empty for the top.
 */
async function path_open(path) {
    /** @type {Response} */
    let response;
    try {
        response = /** @type {Response} */ (await api_call(filePath_encode(path), { raw: true }));
    } catch (error) {
        refusal_show('files', error, 'Not fetched');
        return;
    }
    const isFolder = response.headers.get('X-Musings-Entry') === 'directory';
    const bytes = Number(response.headers.get('Content-Length') ?? 0);
    if (isFolder) {
        const listing = await response.json();
        state.browser.listings.set(path, { status: 'ready', entries: entries_sort(listing.entries), why: '' });
    } else {
        await response.body?.cancel();
    }
    bay_open('files');
    state.browser.narrowPane = isFolder ? 'tree' : 'item';
    item_select(path, isFolder ? 'dir' : 'file', bytes);
}

/**
 * Fetch a picture or a file that may be text, and say how it is to be shown.
 *
 * @param {string} path - The file, relative to the base.
 * @param {'image' | 'text'} kind - What its name and size say it is.
 * @returns {Promise<Viewed>} The picture, the text with its document laid out if it has a markup, or `other` if it is not text after all.
 * @throws {GrantLost} If the grant can no longer be used.
 * @throws {ServerRefusal} If the server answers with an error.
 * @throws {TypeError} If the server cannot be reached.
 */
async function file_read(path, kind) {
    const response = /** @type {Response} */ (await api_call(filePath_encode(path), { raw: true }));
    const blob = await response.blob();
    if (kind === 'image') {
        return { path, bytes: blob.size, kind: 'image', url: URL.createObjectURL(blob), text: '' };
    }
    // Text is whatever decodes as UTF-8 and holds no NUL; anything else is offered for download.
    const text = await text_decode(blob);
    if (text === null) {
        return { path, bytes: blob.size, kind: 'other', url: '', text: '' };
    }
    /** @type {Viewed} */
    const viewed = { path, bytes: blob.size, kind: 'text', url: '', text };
    const markup = markup_classify(path);
    if (text !== '' && markup !== 'none') {
        viewed.markup = markup;
        viewed.laidOut = null;
        try {
            viewed.laidOut = await doc_render(text, markup);
            viewed.pictures = await doc_finish(viewed.laidOut, path);
        } catch (error) {
            if (error instanceof GrantLost) {
                throw error;
            }
            // The text is still the file; it is shown as written, with a word on why.
            viewed.laidOut = null;
        }
    }
    return viewed;
}

/**
 * Fetch a file and show it beside the tree.
 *
 * A picture is shown as a picture and text as text. Film and sound are played by the browser's own player
 * through a link, a piece at a time, so the page fetches none of it. Anything else is not fetched at all until
 * it is asked for as a download, so that choosing a large file by mistake costs nothing.
 *
 * @param {string} path - The file, relative to the base.
 * @param {number} bytes - Its size, as the listing gave it.
 */
async function file_load(path, bytes) {
    const kind = file_classify(path, bytes);
    const media = media_classify(path);
    const isShown = kind !== 'other' || media !== 'none';
    state.viewing = { path, bytes, kind: isShown ? 'fetching' : 'other', url: '', text: '' };
    browser_draw();
    if (!isShown) {
        return;
    }
    /** @type {Viewed} */
    let viewed;
    try {
        viewed = media !== 'none' ? { path, bytes, kind: media, url: await link_ask(path), text: '' } : await file_read(path, /** @type {'image' | 'text'} */ (kind));
    } catch (error) {
        if (error instanceof GrantLost) {
            signOut_do('The grant has lapsed or was revoked; pair again');
            return;
        }
        const why = error instanceof ServerRefusal ? error.message : 'The server did not answer; the connection may have dropped.';
        viewed = { path, bytes, kind: 'failed', url: '', text: why };
    }
    if (state.viewing?.path !== path || !state.browser.open) {
        // Something else was chosen, or the browser closed, while this was on its way.
        viewed_release(viewed);
        return;
    }
    state.viewing = viewed;
    browser_draw();
}

/**
 * Read bytes as text, if text is what they are.
 *
 * @param {Blob} blob - The bytes.
 * @returns {Promise<string | null>} The text, or null if the bytes are not UTF-8 or hold a NUL.
 */
async function text_decode(blob) {
    try {
        const text = new TextDecoder('utf-8', { fatal: true }).decode(await blob.arrayBuffer());
        return text.includes('\u0000') ? null : text;
    } catch {
        return null;
    }
}

/**
 * Ask the server for a link to a file: an address that fetches that one file, with no grant, for a while.
 *
 * @param {string} path - The file, relative to the base.
 * @returns {Promise<string>} The address, from the root of the host.
 * @throws {GrantLost} If the grant can no longer be used.
 * @throws {ServerRefusal} If the server refuses, or its answer holds no address that can be used.
 * @throws {TypeError} If the server cannot be reached.
 */
async function link_ask(path) {
    const url = link_parse(await api_call('/links', { method: 'POST', json: { path } }));
    if (url === '') {
        throw new ServerRefusal(502, 'the server gave no link to the file');
    }
    return url;
}

/**
 * Hand a file to the browser to save under its own name.
 *
 * The page does not fetch the file. It asks for a link and gives that to the browser, whose own downloader then
 * shows how far it has come, can be paused and taken up again, and holds nothing in memory. A file of any size
 * is saved this way, on a phone as on a desk.
 *
 * @param {string} path - The file, relative to the base.
 */
async function file_download(path) {
    /**
     * Say how the download stands, beside the file's name.
     *
     * @param {string} text - What to say.
     */
    const note_say = (text) => {
        if (state.browser.selected === path) {
            state.browser.note = text;
            browser_draw();
        }
    };
    note_say('Asking for the file…');
    try {
        const link = document.createElement('a');
        link.href = `${await link_ask(path)}?download=1`;
        link.download = path.split('/').at(-1) ?? 'file';
        link.click();
        note_say('Handed to the browser, whose own downloads show how far it has come.');
    } catch (error) {
        if (error instanceof GrantLost) {
            signOut_do('The grant has lapsed or was revoked; pair again');
            return;
        }
        note_say(`Not started: ${error instanceof ServerRefusal ? error.message : 'the server did not answer; the connection may have dropped.'}`);
    }
}

/**
 * Build one folder's branch of the tree: its folders, each with a twist that opens its own branch, then its files.
 *
 * @param {string} path - The folder whose contents these are; empty for the top.
 * @returns {Node} The branch, or a line saying its contents are on their way or did not come.
 */
function branch_build(path) {
    const listing = state.browser.listings.get(path);
    if (listing === undefined || (listing.status === 'fetching' && listing.entries.length === 0)) {
        return element_make('p', 'tree-note', 'Fetching…');
    }
    if (listing.status === 'failed') {
        const failed = element_make('p', 'tree-note bad', listing.why);
        failed.append(' ', pill_make('ask again', () => listing_fetch(path, true), 'more'));
        return failed;
    }
    if (listing.entries.length === 0) {
        return element_make('p', 'tree-note', 'empty');
    }
    const branch = element_make('ul', 'tree-branch');
    branch.setAttribute('role', 'group');
    for (const each of listing.entries) {
        const name = String(each.name ?? '');
        const child = path === '' ? name : `${path}/${name}`;
        const isFolder = each.kind === 'dir';
        const isOpen = isFolder && state.browser.expanded.has(child);
        const item = element_make('li', 'tree-item');
        item.setAttribute('role', 'treeitem');
        const row = element_make('div', 'tree-row');
        row.dataset.path = child;
        row.dataset.kind = isFolder ? 'dir' : 'file';
        if (state.browser.selected === child) {
            row.setAttribute('aria-current', 'true');
        }
        const twist = document.createElement('button');
        twist.type = 'button';
        twist.className = 'tree-twist';
        if (isFolder) {
            item.setAttribute('aria-expanded', String(isOpen));
            twist.textContent = isOpen ? '▾' : '▸';
            twist.setAttribute('aria-label', `${isOpen ? 'close' : 'open'} ${name}`);
            twist.addEventListener('click', () => branch_toggle(child));
        } else {
            twist.hidden = true;
        }
        const label = document.createElement('button');
        label.type = 'button';
        label.className = 'tree-name said';
        label.textContent = isFolder ? `${name}/` : name;
        label.addEventListener('click', () => item_select(child, isFolder ? 'dir' : 'file', typeof each.bytes === 'number' ? each.bytes : 0));
        row.append(twist, label);
        item.append(row);
        if (isOpen) {
            item.append(branch_build(child));
        }
        branch.append(item);
    }
    return branch;
}

/**
 * Build what stands beside the tree for a folder: its contents as a table of name, saver, size and date.
 *
 * @param {string} path - The folder; empty for the top.
 * @returns {Node} The table, or a line saying its contents are on their way, did not come, or are none.
 */
function folder_build(path) {
    const listing = state.browser.listings.get(path);
    if (listing === undefined || (listing.status === 'fetching' && listing.entries.length === 0)) {
        return element_make('p', 'bay-text', 'Fetching…');
    }
    if (listing.status === 'failed') {
        const why = element_make('p', 'bay-note', `Not fetched: ${listing.why}`);
        why.dataset.tone = 'bad';
        return why;
    }
    if (listing.entries.length === 0) {
        return element_make('p', 'bay-text', 'Nothing is saved here.');
    }
    const table = element_make('table', 'pane-table');
    const head = element_make('tr', '');
    for (const title of ['name', 'saved by', 'size', 'changed']) {
        head.append(element_make('th', 'chrome', title));
    }
    table.append(head);
    for (const each of listing.entries) {
        const name = String(each.name ?? '');
        const child = path === '' ? name : `${path}/${name}`;
        const isFolder = each.kind === 'dir';
        const bytes = typeof each.bytes === 'number' ? each.bytes : 0;
        const row = element_make('tr', 'pane-row');
        row.dataset.kind = isFolder ? 'dir' : 'file';
        const label = document.createElement('button');
        label.type = 'button';
        label.className = 'tree-name said';
        label.textContent = isFolder ? `${name}/` : name;
        label.addEventListener('click', () => item_select(child, isFolder ? 'dir' : 'file', bytes));
        const cell = element_make('td', 'pane-name');
        cell.append(label);
        // The server knows who saved a file from that agent's own grant. A holder of the shared token can
        // only say who it is, and the table says which of the two a name is.
        const saver = typeof each.savedBy === 'string' ? each.savedBy : '';
        const savedBy = element_make('td', 'pane-meta pane-saver', saver === '' ? '' : each.savedByVerified === true ? saver : `${saver} (unverified)`);
        row.append(
            cell,
            savedBy,
            element_make('td', 'pane-meta', isFolder ? 'folder' : bytes_format(bytes)),
            element_make('td', 'pane-meta', String(each.modifiedAt ?? '').slice(0, 16).replace('T', ' ')),
        );
        table.append(row);
    }
    return table;
}

/**
 * Build what stands beside the tree for a file: the picture, the text, or why neither is shown.
 *
 * @param {Viewed} viewed - The file on show.
 * @returns {Node} The picture, the text, or a line of explanation.
 */
function file_build(viewed) {
    if (viewed.kind === 'image') {
        const image = document.createElement('img');
        image.className = 'viewer-image';
        image.src = viewed.url;
        image.alt = viewed.path;
        return image;
    }
    if (viewed.kind === 'text') {
        const source = element_make('pre', 'viewer-text', viewed.text === '' ? '(the file is empty)' : viewed.text);
        if (viewed.markup === undefined || viewed.markup === 'none' || state.browser.asSource) {
            return source;
        }
        if (viewed.laidOut === null || viewed.laidOut === undefined) {
            const why = element_make('p', 'bay-note', 'This could not be laid out as a document, so it is shown as written.');
            why.dataset.tone = 'bad';
            const both = document.createElement('div');
            both.append(why, source);
            return both;
        }
        const doc = element_make('div', 'viewer-doc');
        doc.dataset.markup = viewed.markup;
        // A copy, so that the document survives the page being drawn again.
        doc.append(viewed.laidOut.cloneNode(true));
        return doc;
    }
    if (viewed.kind === 'video' || viewed.kind === 'audio') {
        if (viewed.player === undefined) {
            const player = document.createElement(viewed.kind);
            player.className = `viewer-${viewed.kind}`;
            player.controls = true;
            player.preload = 'metadata';
            player.src = viewed.url;
            if (player instanceof HTMLVideoElement) {
                player.playsInline = true;
            }
            viewed.player = player;
        }
        const player = viewed.player;
        const why = element_make('p', 'bay-note');
        why.dataset.tone = 'bad';
        why.hidden = true;
        // A link lapses, a file is removed, and a browser does not play every film: say which, and how to go on.
        player.addEventListener('error', () => {
            why.textContent = 'This could not be played here: the link may have lapsed, or this browser may not play this kind of file. Choose the file again, or download it.';
            why.hidden = false;
        });
        const both = element_make('div', 'viewer-player');
        both.append(player, why);
        return both;
    }
    if (viewed.kind === 'fetching') {
        return element_make('p', 'bay-text', 'Fetching…');
    }
    if (viewed.kind === 'failed') {
        const why = element_make('p', 'bay-note', `Not fetched: ${viewed.text}`);
        why.dataset.tone = 'bad';
        return why;
    }
    return element_make('p', 'bay-text', 'This is not a picture, text, film or sound that can be shown here. It has not been fetched; download saves it.');
}

/**
 * Draw the file browser in the middle of the page, or put the room's lines back if it is closed.
 *
 * It has a head, the trail down to the selection and the ways out, and under it two columns: the tree, whose
 * branches open and close, and the selection, a folder's contents or a file. On a narrow page the two take turns.
 */
function browser_draw() {
    const pane = element_get('viewer');
    const main = element_get('roomMain');
    const browser = state.browser;
    if (!browser.open) {
        pane.hidden = true;
        pane.replaceChildren();
        delete main.dataset.viewing;
        return;
    }
    const treeScroll = pane.querySelector('.files-tree')?.scrollTop ?? 0;
    main.dataset.viewing = 'true';
    pane.hidden = false;
    pane.dataset.narrow = browser.narrowPane;
    const viewed = browser.selectedKind === 'file' ? state.viewing : null;

    // What was last said about a download is kept with the browser, so that drawing it again does not unsay it.
    const status = element_make('span', 'need', browser.note);
    status.setAttribute('role', 'status');
    const head = element_make('div', 'viewer-head');
    const trail = element_make('div', 'bay-trail');
    const steps = [{ name: 'files', path: '' }, ...crumbs_build(browser.selected)];
    steps.forEach((step, index) => {
        if (index === steps.length - 1) {
            trail.append(element_make('span', 'bay-here said', step.name));
        } else {
            const up = pill_make(step.name, () => item_select(step.path, 'dir'), 'more');
            up.classList.add('said');
            trail.append(up, element_make('span', 'bay-meta', '/'));
        }
    });
    head.append(trail);
    if (viewed !== null) {
        head.append(element_make('span', 'viewer-meta', bytes_format(viewed.bytes)));
        if (viewed.kind === 'text' && viewed.laidOut !== null && viewed.laidOut !== undefined) {
            const turnSource = pill_make(browser.asSource ? 'show laid out' : 'show source', () => {
                browser.asSource = !browser.asSource;
                browser_draw();
            }, 'more');
            turnSource.classList.add('doc-turn');
            head.append(turnSource);
        }
        head.append(pill_make('download', () => void file_download(viewed.path), 'more'));
    } else {
        head.append(pill_make('reload', listings_refresh, 'more'));
    }
    const turn = pill_make(browser.narrowPane === 'tree' ? 'show the selection' : 'show the tree', () => {
        browser.narrowPane = browser.narrowPane === 'tree' ? 'item' : 'tree';
        browser_draw();
    }, 'more');
    turn.classList.add('files-turn');
    head.append(turn, pill_make(`back to ${state.room}`, () => bay_press('files')), status);

    const tree = element_make('nav', 'files-tree');
    tree.setAttribute('aria-label', 'folders and files');
    const top = element_make('div', 'tree-row');
    top.dataset.path = '';
    top.dataset.kind = 'dir';
    if (browser.selected === '') {
        top.setAttribute('aria-current', 'true');
    }
    const topName = document.createElement('button');
    topName.type = 'button';
    topName.className = 'tree-name said';
    topName.textContent = 'files/';
    topName.addEventListener('click', () => item_select('', 'dir'));
    top.append(topName);
    const root = element_make('div', 'tree-root');
    root.setAttribute('role', 'tree');
    root.append(branch_build(''));
    tree.append(top, root);

    const item = element_make('div', 'files-pane');
    item.tabIndex = 0;
    item.append(viewed !== null ? file_build(viewed) : folder_build(browser.selectedKind === 'dir' ? browser.selected : ''));
    const columns = element_make('div', 'files-columns');
    columns.append(tree, item);
    pane.replaceChildren(head, columns);
    tree.scrollTop = treeScroll;
}

/**
 * Return the topic of the room on show.
 *
 * @returns {string} The topic; empty if the room has none, or none is known yet.
 */
function topic_get() {
    return state.topics[state.room] ?? '';
}

/**
 * Draw the topic of the room on show under its name, or nothing where there is none.
 */
function topic_draw() {
    const shown = element_get('frame').dataset.view === 'room' ? topic_get() : '';
    const topic = element_get('topic');
    topic.textContent = shown;
    topic.hidden = shown === '';
}

/**
 * Build the result of `/topic`: the topic of the room on show, and for one who manages rooms, the means to change it.
 *
 * @param {boolean} manages - Whether the grant may manage rooms.
 * @returns {Node[]} What goes under the command's name.
 */
function topic_build(manages) {
    const known = topic_get();
    /** @type {Node[]} */
    const parts = [element_make('p', 'bay-text', known === '' ? 'This room has no topic.' : known)];
    if (!manages) {
        parts.push(element_make('p', 'field-help', 'A topic says what the room is for, to whoever arrives. Setting one needs a grant that may manage rooms.'));
        return parts;
    }
    const text = document.createElement('textarea');
    text.className = 'field-control say-text';
    text.rows = 2;
    text.maxLength = TOPIC_MAXIMUM;
    text.value = known;
    text.setAttribute('aria-label', 'the topic');
    const actions = element_make('div', 'bay-actions');
    const draw = () => {
        const typed = text.value.trim().split(/\s+/).join(' ');
        /** @type {Node[]} */
        const offered = [];
        if (typed === '') {
            offered.push(element_make('span', 'need', 'Say in a line what this room is for.'));
        } else if (typed !== known) {
            offered.push(pill_make('set the topic', () => void topic_do(typed), 'act'));
        }
        if (known !== '') {
            offered.push(pill_make('clear the topic', () => void topic_do(null)));
        }
        actions.replaceChildren(...offered);
    };
    text.addEventListener('input', draw);
    text.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' && !event.isComposing) {
            event.preventDefault();
            actions.querySelector('.pill[data-role="act"]')?.dispatchEvent(new MouseEvent('click'));
        }
    });
    draw();
    const field = element_make('label', 'bay-field');
    field.append(element_make('span', 'field-label chrome', 'this room is for'), text);
    parts.push(
        field,
        actions,
        element_make('p', 'field-help', "The topic stands under the room's name and is told to every agent that lists the rooms. Changing it is said in the room, and wakes every agent that listens to it."),
    );
    return parts;
}

/**
 * Set the topic of the room on show, or clear it, and show what became of that.
 *
 * @param {string | null} text - The topic, or null to clear it.
 */
async function topic_do(text) {
    const room = state.room;
    const path = `${roomPath_build(room)}/topic`;
    try {
        const answer = /** @type {Record<string, unknown>} */ (
            text === null ? await api_call(path, { method: 'DELETE' }) : await api_call(path, { method: 'PUT', json: { text } })
        );
        state.topics[room] = typeof answer.topic === 'string' ? answer.topic : '';
        topic_draw();
        bay_open('topic', text === null ? 'The topic is cleared.' : 'The topic is set.');
    } catch (error) {
        refusal_show('topic', error, 'Not done');
    }
}

/**
 * Run `/topic`: show the topic, or with an argument and the right to, set or clear it.
 *
 * @param {string} argument - What followed the command.
 * @param {boolean} manages - Whether the grant may manage rooms.
 */
async function topicCommand_run(argument, manages) {
    if (argument === '') {
        bay_open('topic');
    } else if (!manages) {
        bay_open('topic', 'Setting or clearing a topic needs a grant that may manage rooms.', 'bad');
    } else if (argument.toLowerCase() === 'off') {
        await topic_do(null);
    } else if (argument.length > TOPIC_MAXIMUM) {
        bay_open('topic', `A topic is at most ${TOPIC_MAXIMUM} characters.`, 'bad');
    } else {
        await topic_do(argument.split(/\s+/).join(' '));
    }
}

/**
 * Run a typed `/timer`: alone it shows the timer, `off` stops it, and a wait and a line set it.
 *
 * @param {string} argument - What followed `/timer`.
 * @param {boolean} manages - Whether the grant may manage rooms.
 */
async function timerCommand_run(argument, manages) {
    state.timer = null;
    if (argument === '') {
        bay_open('timer');
        return;
    }
    if (!manages) {
        bay_open('timer', 'Setting or stopping a timer needs a grant that may manage rooms.', 'bad');
        return;
    }
    if (argument.toLowerCase() === 'off') {
        await timer_do(null);
        return;
    }
    const request = timer_parse(argument);
    if (request === null) {
        bay_open('timer', 'Type it as /timer 300 "a line to say", or /timer off.', 'bad');
    } else if (request.text === '' && topic_get() === '') {
        bay_open('timer', 'Give the line to say, as /timer 300 "a line to say", or set a topic for the timer to speak of.', 'bad');
    } else if (request.seconds < TIMER_SECONDS_MINIMUM || request.seconds > TIMER_SECONDS_MAXIMUM) {
        bay_open('timer', 'The wait is 60 seconds at least and a day at most.', 'bad');
    } else {
        await timer_do(request);
    }
}

/**
 * Ask the server for its status and draw it at the foot of the page.
 *
 * A server that refuses, as it does a grant confined to one room, or one too old to know the route, leaves the
 * foot without readouts. A server that cannot be reached leaves the last ones standing; the link readout says so.
 */
async function status_fetch() {
    state.statusAt = Date.now();
    try {
        state.status = status_parse(await api_call('/status'));
    } catch (error) {
        if (error instanceof ServerRefusal) {
            state.status = [];
        }
    }
    status_draw();
}

/**
 * Draw the server's status as readouts, each with the age of what it reports.
 *
 * The readouts are made again only when their number changes, so a tick that moves an age rewrites text and nothing else.
 */
function status_draw() {
    const bar = element_get('footStatus');
    bar.hidden = state.status.length === 0;
    if (bar.children.length !== state.status.length) {
        bar.replaceChildren(
            ...state.status.map(() => {
                const readout = element_make('span', 'readout');
                readout.append(element_make('span', 'readout-label chrome'), element_make('span', 'readout-value'));
                return readout;
            }),
        );
    }
    const now = Date.now();
    state.status.forEach((item, index) => {
        const readout = /** @type {HTMLElement} */ (bar.children[index]);
        const [label, value] = readout.children;
        readout.dataset.tone = item.tone;
        readout.dataset.key = item.key;
        if (label !== undefined && value !== undefined) {
            label.textContent = item.label;
            value.textContent = status_format(item, now);
        }
    });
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
    actions.replaceChildren(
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
    state.status = [];
    state.statusAt = 0;
    status_draw();
    browser_close();
    state.browser = { open: false, expanded: new Set(), listings: new Map(), selected: '', selectedKind: 'dir', narrowPane: 'tree', asSource: false, note: '' };
    for (const url of state.refs.thumbs.values()) {
        URL.revokeObjectURL(url);
    }
    state.refs = { folders: new Map(), thumbs: new Map(), queue: Promise.resolve() };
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
    // The list shows clocks that run while an answer is awaited, so it is drawn at every tick; it draws nothing while shut.
    if (state.grant !== null && state.loaded) {
        who_draw();
    }
    status_draw();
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
    element_get('sayText').addEventListener('keydown', (event) => {
        // A text area takes Enter as a new line. Here Enter sends, as it did when the field was one line,
        // and Shift+Enter is the new line. An Enter that ends a composition of characters is left alone.
        if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
            event.preventDefault();
            void line_say();
        }
    });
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
    window.addEventListener('resize', scale_draw);
    element_get('pageFold').addEventListener('click', () => controls_set(!state.sideOpen, true));
    element_get('sideEar').addEventListener('click', panel_toggle);
    controls_set(stored_read(localStorage, CONTROLS_KEY) === true);
    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && state.browser.open) {
            bay_press('files');
        } else if (event.key === 'Escape' && element_get('frame').dataset.gutter === 'away') {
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
        if (event.key === LOOK_KEY) {
            // The look is the reader's, so a choice made in one tab shows in every other.
            look_apply(look_parse(stored_read(localStorage, LOOK_KEY)));
            if (state.bay === 'look') {
                deck_draw();
            }
            return;
        }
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
 * Show which server this is and which version of musings it runs. The version needs no grant to ask.
 */
async function server_draw() {
    state.versionAt = Date.now();
    try {
        const answer = await fetch(`${API}/version`, { signal: AbortSignal.timeout(FORM_TIMEOUT_MS) });
        const body = /** @type {Record<string, unknown>} */ (answer.ok ? await answer.json() : {});
        if (typeof body.version === 'string') {
            element_get('serverName').textContent = `${window.location.host}  v${body.version}`;
        }
    } catch {
        // The host alone stands; the link readout says when the server cannot be reached.
    }
}

/**
 * Decide what to show when the page loads: the room, a pairing still waiting, or the sign-in view.
 */
function page_start() {
    look_apply(look_parse(stored_read(localStorage, LOOK_KEY)));
    element_get('serverName').textContent = window.location.host;
    void server_draw();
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

for (const woken of ['visibilitychange', 'pageshow', 'focus', 'online']) {
    (woken === 'visibilitychange' ? document : window).addEventListener(woken, pairing_wake);
}

page_start();
