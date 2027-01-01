/**
 * @file The parts of the web client that need no browser: what a message
 * means, who is here, how a clock reads, and what a busy thing shows.
 *
 * spark in a browser is a second view of the room the terminal client
 * shows. Everything that decides what a line is, or what a count reads,
 * is here as a function of plain values, so it can be tested with Node
 * and no page; spark.js draws what these functions return.
 *
 * Key components:
 * - line_parse: turn a message from the server into a line of the room.
 * - address_build, address_parse, address_find: a room as one word, `name` or `org/name`.
 * - roomPath_build, roomsPath_build: the routes of a room, and of the rooms beside it.
 * - rooms_group: the rooms gathered by organisation.
 * - admit_parse: what a typed `/admit` asks for.
 * - mention_checkHas: whether a line calls on a participant.
 * - mentions_split: a line's text, split at the names it calls out.
 * - paths_split: split a line's text at the paths of saved files it names.
 * - hue_assign: a color for a speaker that no other speaker holds.
 * - nickWidth_derive: how wide the column of names must be for the names on show.
 * - names_listRecent: who has spoken lately, and when.
 * - answers_derive: who has answered the reader's last line, how fast, and who is still awaited.
 * - alive_derive: what a thing under way shows: breathing or stale, and its clock.
 * - lines_merge: add lines from the server to those already held.
 * - status_parse, status_format: the server's own status, as readouts to draw.
 * - window_take: the newest lines to draw, and how many are held back.
 * - media_classify, link_parse: whether a file is film or sound to play in place, and the link it is played through.
 * - markup_classify, target_resolve: whether a text file is a document to lay out, and which saved file an
 *   address in it means.
 *
 * Typical usage:
 * ```js
 * const line = line_parse(message);
 * if (line !== null) { held = lines_merge(held, [line]); }
 * ```
 *
 * Dependencies: none. Times are milliseconds since the epoch.
 *
 * @module
 */

/** What spark puts before every line it posts, so the room is told apart from other mail. */
export const SPARK_MARKER = '[spark] ';
/** The room every server has. */
export const MAIN_ROOM = 'main';
/** The server's own organisation, whose rooms are written by name alone. */
export const HOUSE_ORG = 'musings';

/** What a user's name looks like: an agent's name with no dot in it. The server's own rule. */
export const USER_NAME_PATTERN = /^[a-z0-9][a-z0-9_-]{0,62}$/;

/**
 * Read the user a page is for from its address: `/spark/reza` is the page of the user `reza`.
 *
 * @param {string} pathname - The path of the page's address.
 * @returns {string} The user's name, or empty for the page at `/spark`, which is the server owner's.
 *
 * @example
 * ```js
 * home_parse('/spark/reza'); // 'reza'
 * home_parse('/spark'); // ''
 * ```
 */
export function home_parse(pathname) {
    const found = /\/spark\/([^/]+)\/?$/.exec(pathname);
    const name = found === null ? '' : (found[1] ?? '');
    return USER_NAME_PATTERN.test(name) ? name : '';
}
/** How long after speaking a participant still counts as here, in milliseconds. */
export const WHO_WINDOW_MS = 10 * 60 * 1000;

/** How long, in milliseconds, an answer is awaited before it is called none; an answer later than this is not an answer to that line. */
export const ANSWER_WAIT_MS = 10 * 60 * 1000;

/** How far back, in milliseconds, someone must have spoken in the room to be expected to answer in it. */
export const ANSWER_KNOWN_MS = 24 * 60 * 60 * 1000;

/** The most past answers a speaker's usual time is taken from. */
export const ANSWER_SAMPLES = 9;

/** The fewest past answers that make a usual time worth stating. */
export const ANSWER_SAMPLES_FEWEST = 3;
/** How long a thing under way may say nothing before it reads as stale, in milliseconds. */
export const STALE_AFTER_MS = 180_000;
/** How many lines are drawn at first, and how many more each press of "show earlier" adds. */
export const WINDOW_LINES = 300;
/** The names a server accepts for a participant. */
export const NAME_PATTERN = /^[a-z0-9][a-z0-9._-]{0,62}$/;
/** How many colors names are shared among. */
export const NICK_HUES = 8;

/** The narrowest the column of names is drawn, in characters. */
export const NICK_WIDTH_FEWEST = 9;

/**
 * One line of the room.
 *
 * @typedef {object} Line
 * @property {string} id - The server's identifier for the message.
 * @property {number} seq - Its place in the server's order of all messages.
 * @property {string} room - The room it was said in, as `name` or `org/name`.
 * @property {string} author - Who said it.
 * @property {string} text - What was said, without spark's marker.
 * @property {number} at - When, in milliseconds since the epoch.
 */

/**
 * A room as it is written: its name, with or without its organisation.
 *
 * @typedef {object} RoomAddress
 * @property {string | null} org - The organisation, or null when only the name was written.
 * @property {string} name - The room's name.
 */

/**
 * Write a room as one word, as short as cannot mislead.
 *
 * The name alone is a room of the server's own organisation, and a user's
 * own room, which is named as its organisation is. Those are the rooms
 * there were before organisations, and they are written as they always were.
 *
 * @param {string} org - The organisation the room is in.
 * @param {string} name - The room's name.
 * @returns {string} The name alone, or `org/name` for any other room.
 *
 * @example
 * ```js
 * address_build('musings', 'main'); // 'main'
 * address_build('reza', 'reza'); // 'reza'
 * address_build('reza', 'studio'); // 'reza/studio'
 * ```
 */
export function address_build(org, name) {
    return org === HOUSE_ORG || org === name ? name : `${org}/${name}`;
}

/**
 * Take a room written as one word apart.
 *
 * @param {string} address - `name`, or `org/name`.
 * @returns {RoomAddress} The organisation, or null when none was written, and the name.
 *
 * @example
 * ```js
 * address_parse('reza/studio'); // { org: 'reza', name: 'studio' }
 * address_parse('main'); // { org: null, name: 'main' }
 * ```
 */
export function address_parse(address) {
    const cut = address.indexOf('/');
    return cut < 0 ? { org: null, name: address } : { org: address.slice(0, cut), name: address.slice(cut + 1) };
}

/**
 * Decide whether a word could name a room.
 *
 * @param {string} address - What was typed.
 * @returns {boolean} True for a room's name, and for an organisation's and a room's with one stroke between.
 *
 * @example
 * ```js
 * address_checkIsValid('reza/studio'); // true
 * address_checkIsValid('a/b/c'); // false
 * ```
 */
export function address_checkIsValid(address) {
    const { org, name } = address_parse(address);
    return ROOM_NAME_PATTERN.test(name) && (org === null || USER_NAME_PATTERN.test(org));
}

/**
 * Give the path of the routes where rooms are listed and made beside a room.
 *
 * @param {string} address - The room, as `name` or `org/name`.
 * @returns {string} `/rooms`, or `/orgs/ORG/rooms` when the organisation was written.
 *
 * @example
 * ```js
 * roomsPath_build('reza/studio'); // '/orgs/reza/rooms'
 * ```
 */
export function roomsPath_build(address) {
    const { org } = address_parse(address);
    return org === null ? '/rooms' : `/orgs/${encodeURIComponent(org)}/rooms`;
}

/**
 * Give the path of one room's routes.
 *
 * A name alone keeps the path it has always had, which every server
 * answers; the server finds the room in the reader's own organisation,
 * then in its own.
 *
 * @param {string} address - The room, as `name` or `org/name`.
 * @returns {string} `/rooms/NAME`, or `/orgs/ORG/rooms/NAME`.
 *
 * @example
 * ```js
 * roomPath_build('sketches'); // '/rooms/sketches'
 * roomPath_build('reza/studio'); // '/orgs/reza/rooms/studio'
 * ```
 */
export function roomPath_build(address) {
    return `${roomsPath_build(address)}/${encodeURIComponent(address_parse(address).name)}`;
}

/**
 * Find the room a typed word means among those known.
 *
 * @param {readonly string[]} rooms - The rooms known, each as `name` or `org/name`.
 * @param {string} typed - What was typed.
 * @returns {string | null} The room of exactly that word; failing that, the
 *   one room whose name it is; null when there is none, or more than one.
 *
 * @example
 * ```js
 * address_find(['main', 'reza/studio'], 'studio'); // 'reza/studio'
 * ```
 */
export function address_find(rooms, typed) {
    if (rooms.includes(typed)) {
        return typed;
    }
    const named = rooms.filter((room) => address_parse(room).name === typed);
    return named.length === 1 ? (named[0] ?? null) : null;
}

/**
 * One organisation's rooms, as the list of rooms shows them together.
 *
 * @typedef {object} RoomGroup
 * @property {string} org - The organisation.
 * @property {string[]} rooms - Its rooms, each as `name` or `org/name`, in the order given.
 */

/**
 * Gather rooms by organisation, keeping the order they came in.
 *
 * @param {readonly string[]} rooms - The rooms, each as `name` or `org/name`.
 * @param {Readonly<Record<string, string>>} orgs - The organisation of each room the server has listed.
 * @returns {RoomGroup[]} One group for each organisation, in the order its first room came.
 *
 * @example
 * ```js
 * rooms_group(['main', 'reza', 'reza/studio'], { main: 'musings', reza: 'reza' });
 * // [{ org: 'musings', rooms: ['main'] }, { org: 'reza', rooms: ['reza', 'reza/studio'] }]
 * ```
 */
export function rooms_group(rooms, orgs) {
    /** @type {RoomGroup[]} */
    const groups = [];
    for (const room of rooms) {
        const org = orgs[room] ?? address_parse(room).org ?? HOUSE_ORG;
        const group = groups.find((each) => each.org === org);
        if (group === undefined) {
            groups.push({ org, rooms: [room] });
        } else {
            group.rooms.push(room);
        }
    }
    return groups;
}

/**
 * Turn a message from the server into a line of the room.
 *
 * @param {unknown} message - One message as the server sent it.
 * @returns {Line | null} The line, or null for a message that is not a
 *   line of the room: other mail in the mailbox, or a record that cannot
 *   be read.
 *
 * @example
 * ```js
 * line_parse({ messageId: 'm1', seq: 4, room: 'main', author: 'muse',
 *     content: '[spark] hi', createdAt: '2026-12-27T21:16:23Z' }).text; // 'hi'
 * ```
 */
export function line_parse(message) {
    if (typeof message !== 'object' || message === null) {
        return null;
    }
    const { messageId, seq, room, org, author, content, createdAt } = /** @type {Record<string, unknown>} */ (message);
    if (typeof messageId !== 'string' || typeof author !== 'string' || typeof content !== 'string') {
        return null;
    }
    if (!content.startsWith(SPARK_MARKER)) {
        return null;
    }
    const at = typeof createdAt === 'string' ? Date.parse(createdAt) : Number.NaN;
    return {
        id: messageId,
        seq: typeof seq === 'number' ? seq : 0,
        // A server from before organisations says nothing of them: every room is then its own.
        room: address_build(typeof org === 'string' ? org : HOUSE_ORG, typeof room === 'string' ? room : MAIN_ROOM),
        author,
        text: content.slice(SPARK_MARKER.length),
        at: Number.isNaN(at) ? 0 : at,
    };
}

/**
 * Decide whether a line calls on a participant.
 *
 * @param {string} text - What was said.
 * @param {string} name - The participant's name.
 * @returns {boolean} True if the text has `@name` or `@all` as a whole word, in any letter case.
 *
 * @example
 * ```js
 * mention_checkHas('hey @Rudolph.', 'rudolph'); // true
 * mention_checkHas('mail rudolph@example.org', 'rudolph'); // false
 * ```
 */
export function mention_checkHas(text, name) {
    const wanted = new Set([name.toLowerCase(), 'all']);
    for (const match of text.matchAll(/(^|[^A-Za-z0-9._-])@([A-Za-z0-9][A-Za-z0-9._-]*)/g)) {
        const called = (match[2] ?? '').toLowerCase().replace(/[._-]+$/, '');
        if (wanted.has(called)) {
            return true;
        }
    }
    return false;
}

/**
 * Add lines from the server to those already held.
 *
 * @param {readonly Line[]} held - Lines held, in order.
 * @param {readonly Line[]} arrived - Lines that came, in any order, possibly held already.
 * @returns {Line[]} All of them, each once, ordered by the server's sequence and then by time.
 *
 * @example
 * ```js
 * lines_merge([a], [a, b]).length; // 2
 * ```
 */
export function lines_merge(held, arrived) {
    /** @type {Map<string, Line>} */
    const byId = new Map();
    for (const line of [...held, ...arrived]) {
        byId.set(line.id, line);
    }
    return [...byId.values()].sort((first, second) => first.seq - second.seq || first.at - second.at);
}

/**
 * The newest lines to draw, and how many are held back.
 *
 * @typedef {object} LineWindow
 * @property {Line[]} shown - The lines to draw, oldest first.
 * @property {number} earlier - How many older lines are held and not drawn.
 */

/**
 * Take the newest lines of a room for drawing.
 *
 * @param {readonly Line[]} lines - Every line held for the room, oldest first.
 * @param {number} limit - The most to draw.
 * @returns {LineWindow} The lines to draw and the count held back, which the page must say.
 *
 * @example
 * ```js
 * window_take(fiveHundredLines, 300).earlier; // 200
 * ```
 */
export function window_take(lines, limit) {
    const earlier = Math.max(lines.length - Math.max(limit, 0), 0);
    return { shown: lines.slice(earlier), earlier };
}

/**
 * Someone who has spoken lately.
 *
 * @typedef {object} Presence
 * @property {string} name - The participant.
 * @property {number} lastAt - When they last spoke, in milliseconds since the epoch.
 */

/**
 * List who has spoken lately, in any room.
 *
 * The server keeps no list of who is connected, so presence is what the
 * terminal client's `/who` reports: whoever spoke within the last ten minutes.
 *
 * @param {readonly Line[]} lines - Lines of every room held.
 * @param {number} now - The present, in milliseconds since the epoch.
 * @returns {Presence[]} Each participant once with the time of their latest line, by name.
 *
 * @example
 * ```js
 * names_listRecent([{ author: 'muse', at: now - 60_000 }], now); // [{ name: 'muse', lastAt: ... }]
 * ```
 */
export function names_listRecent(lines, now) {
    /** @type {Map<string, number>} */
    const latest = new Map();
    for (const line of lines) {
        if (now - line.at <= WHO_WINDOW_MS && line.at > (latest.get(line.author) ?? 0)) {
            latest.set(line.author, line.at);
        }
    }
    return [...latest.entries()]
        .map(([name, lastAt]) => ({ name, lastAt }))
        .sort((first, second) => first.name.localeCompare(second.name));
}

/**
 * How one speaker stands against the reader's last line.
 *
 * @typedef {object} Answer
 * @property {string} name - The speaker.
 * @property {'waiting' | 'answered' | 'none'} state - Still awaited, answered, or the wait ran out.
 * @property {number} tookMs - How long the answer took, or how long the wait has run, in milliseconds.
 * @property {number | null} usualMs - The median of the speaker's recent answers to the reader; null with too few to say.
 */

/**
 * Find whom a line asks: those it names, or everyone when it names nobody or names all.
 *
 * @param {string} text - The line.
 * @returns {Set<string> | null} The names called, in lower case; null when the line is for everyone.
 */
function asked_find(text) {
    const called = mentions_split(text)
        .map((part) => part.called)
        .filter((name) => name !== '');
    return called.length === 0 || called.includes('all') ? null : new Set(called);
}

/**
 * Work out who has answered the reader's last line in a room, how fast, and who is still awaited.
 *
 * Only the reader's own lines start a wait, so speakers answering one
 * another never do. A line that names speakers awaits only those; one that
 * names nobody, or all, awaits everyone who spoke in the room in the last
 * day. The first line a speaker says after it, within `ANSWER_WAIT_MS`, is
 * the answer. A speaker's usual time is the median over the reader's
 * earlier lines, each wait ended by the reader's next line.
 *
 * @param {readonly Line[]} lines - The lines held for one room, oldest first.
 * @param {string} reader - The name of the one signed in.
 * @param {number} now - The present time, in milliseconds since the epoch.
 * @returns {Answer[]} One entry per speaker awaited, by name. Empty when the reader has said nothing held.
 *
 * @example
 * ```js
 * answers_derive([{ author: 'rudolph', text: 'roll call', at: now - 9000 }, { author: 'dot', text: 'here', at: now - 1000 }], 'rudolph', now);
 * // [{ name: 'dot', state: 'answered', tookMs: 8000, usualMs: null }]
 * ```
 */
export function answers_derive(lines, reader, now) {
    const asks = lines.filter((line) => line.author === reader);
    const last = asks.at(-1);
    if (last === undefined) {
        return [];
    }
    /** @type {Map<string, number[]>} */
    const past = new Map();
    /** @type {Map<string, number>} */
    const latest = new Map();
    asks.forEach((ask, index) => {
        const asked = asked_find(ask.text);
        const until = Math.min(asks[index + 1]?.at ?? Infinity, ask.at + ANSWER_WAIT_MS);
        /** @type {Set<string>} */
        const heard = new Set();
        for (const line of lines) {
            const isAnswer = line.at >= ask.at && line.at <= until && line.seq > ask.seq && line.author !== reader;
            if (!isAnswer || heard.has(line.author) || (asked !== null && !asked.has(line.author.toLowerCase()))) {
                continue;
            }
            heard.add(line.author);
            if (ask === last) {
                latest.set(line.author, line.at - ask.at);
            } else {
                past.set(line.author, [...(past.get(line.author) ?? []), line.at - ask.at]);
            }
        }
    });
    const asked = asked_find(last.text);
    const known = new Set(
        lines.filter((line) => line.author !== reader && now - line.at <= ANSWER_KNOWN_MS).map((line) => line.author),
    );
    const awaited = [...known].filter((name) => asked === null || asked.has(name.toLowerCase()));
    return awaited.sort((first, second) => first.localeCompare(second)).map((name) => {
        const samples = (past.get(name) ?? []).slice(-ANSWER_SAMPLES).sort((first, second) => first - second);
        const usualMs = samples.length < ANSWER_SAMPLES_FEWEST ? null : (samples[Math.floor(samples.length / 2)] ?? null);
        const took = latest.get(name);
        if (took !== undefined) {
            return { name, state: /** @type {const} */ ('answered'), tookMs: took, usualMs };
        }
        const waited = now - last.at;
        return { name, state: /** @type {const} */ (waited > ANSWER_WAIT_MS ? 'none' : 'waiting'), tookMs: waited, usualMs };
    });
}

/**
 * Write how long an answer took, in the fewest words.
 *
 * @param {number} milliseconds - The length of time; a negative one reads as zero.
 * @returns {string} `8 s` under a minute, then `1:12`.
 *
 * @example
 * ```js
 * took_format(8400); // '8 s'
 * took_format(72_000); // '1:12'
 * ```
 */
export function took_format(milliseconds) {
    const seconds = Math.max(0, Math.round(milliseconds / 1000));
    return seconds < 60 ? `${seconds} s` : clock_format(seconds * 1000);
}

/**
 * Write a length of time as a clock.
 *
 * @param {number} milliseconds - The length of time; a negative one reads as zero.
 * @returns {string} `0:42`, `3:12`, or `1:02:05` once it passes an hour.
 *
 * @example
 * ```js
 * clock_format(42_000); // '0:42'
 * clock_format(3_725_000); // '1:02:05'
 * ```
 */
export function clock_format(milliseconds) {
    const total = Math.max(Math.floor(milliseconds / 1000), 0);
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const seconds = String(total % 60).padStart(2, '0');
    return hours > 0 ? `${hours}:${String(minutes).padStart(2, '0')}:${seconds}` : `${minutes}:${seconds}`;
}

/**
 * Say how long ago something happened, in words.
 *
 * @param {number} milliseconds - How long ago.
 * @returns {string} `just now` under a minute, then `3 min ago`, `2 h ago`, `4 days ago`.
 *
 * @example
 * ```js
 * age_format(12 * 60_000); // '12 min ago'
 * ```
 */
export function age_format(milliseconds) {
    const minutes = Math.floor(Math.max(milliseconds, 0) / 60_000);
    if (minutes < 1) {
        return 'just now';
    }
    if (minutes < 60) {
        return `${minutes} min ago`;
    }
    const hours = Math.floor(minutes / 60);
    if (hours < 24) {
        return `${hours} h ago`;
    }
    const days = Math.floor(hours / 24);
    return `${days} ${days === 1 ? 'day' : 'days'} ago`;
}

/**
 * What a thing under way shows.
 *
 * @typedef {object} Alive
 * @property {'breathing' | 'stale'} state - Breathing while heard from; stale after three silent minutes.
 * @property {string} clock - Time since it started while breathing; how long since last heard once stale.
 *   Empty when the start is unknown, since a clock is never made up.
 */

/**
 * Derive what a thing under way shows, from when it started and when it was last heard.
 *
 * The reader decides that something has gone stale; the thing itself never says so.
 *
 * @param {number | null} startedAt - When it began, or null if that is unknown.
 * @param {number} heardAt - When anything was last heard about it.
 * @param {number} now - The present.
 * @returns {Alive} Its state and what its clock reads.
 *
 * @example
 * ```js
 * alive_derive(now - 42_000, now, now); // { state: 'breathing', clock: '0:42' }
 * alive_derive(now - 600_000, now - 240_000, now); // { state: 'stale', clock: '4 min ago' }
 * ```
 */
export function alive_derive(startedAt, heardAt, now) {
    if (now - heardAt >= STALE_AFTER_MS) {
        return { state: 'stale', clock: age_format(now - heardAt) };
    }
    return { state: 'breathing', clock: startedAt === null ? '' : clock_format(now - startedAt) };
}

/**
 * Pick which of the page's colors a name is drawn in: always the same one for the same name.
 *
 * @param {string} name - The participant's name.
 * @returns {number} An index from 0 to `NICK_HUES - 1`.
 *
 * @example
 * ```js
 * nickHue_choose('muse') === nickHue_choose('muse'); // true
 * ```
 */
export function nickHue_choose(name) {
    let sum = 2166136261;
    for (const unit of new TextEncoder().encode(name)) {
        sum = Math.imul(sum ^ unit, 16777619) >>> 0;
    }
    return (sum >>> 5) % NICK_HUES;
}

/**
 * Count the lines of each room that came after the reader last looked there.
 *
 * @param {readonly Line[]} lines - Lines of every room held.
 * @param {Readonly<Record<string, number>>} seenSeq - For each room, the sequence of the last line the reader saw.
 * @param {string} self - The reader's name; their own lines are never unread.
 * @returns {Record<string, number>} For each room with unread lines, how many. A room with none is absent.
 *
 * @example
 * ```js
 * unread_count(lines, { main: 12 }, 'rudolph'); // { sketches: 3 }
 * ```
 */
export function unread_count(lines, seenSeq, self) {
    /** @type {Record<string, number>} */
    const counts = {};
    for (const line of lines) {
        if (line.author !== self && line.seq > (seenSeq[line.room] ?? 0)) {
            counts[line.room] = (counts[line.room] ?? 0) + 1;
        }
    }
    return counts;
}

/**
 * Write the time of day a line was said.
 *
 * @param {number} at - When, in milliseconds since the epoch.
 * @returns {string} `HH:MM` in the reader's own time zone.
 *
 * @example
 * ```js
 * time_format(Date.now()); // '16:20'
 * ```
 */
export function time_format(at) {
    const when = new Date(at);
    return `${String(when.getHours()).padStart(2, '0')}:${String(when.getMinutes()).padStart(2, '0')}`;
}

/**
 * Name the day a line was said on, for the rule that marks where a day begins.
 *
 * @param {number} at - When, in milliseconds since the epoch.
 * @returns {string} The day in the reader's own time zone, as `Sun 27 Dec 2026`.
 *
 * @example
 * ```js
 * day_format(Date.now()); // 'Sun 27 Dec 2026'
 * ```
 */
export function day_format(at) {
    const when = new Date(at);
    const weekday = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'][when.getDay()];
    const month = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][when.getMonth()];
    return `${weekday} ${when.getDate()} ${month} ${when.getFullYear()}`;
}

/** The names a server accepts for a room, and for a saved copy of one. */
export const ROOM_NAME_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
/** The scope a grant must carry to make rooms and to save, clear and restore them. */
export const MANAGE_SCOPE = 'rooms:manage';
/** The shortest silence a timer may wait for, in seconds; the server's own floor. */
export const TIMER_SECONDS_MINIMUM = 60;

/** The most characters a room's topic may have; the server's own limit. */
export const TOPIC_MAXIMUM = 300;

/** The name under which the server says in a room that its topic changed. */
export const TOPIC_AUTHOR = 'topic';
/** The longest silence a timer may wait for, in seconds; the server's own ceiling. */
export const TIMER_SECONDS_MAXIMUM = 86_400;
/** Seconds in each unit a timer's wait may be typed in. */
const TIMER_UNIT_SECONDS = { '': 1, s: 1, m: 60, h: 3600 };

/**
 * One command a reader may type.
 *
 * @typedef {object} CommandInfo
 * @property {string} name - The word after the slash.
 * @property {string} argument - What follows it, as shown in help; empty for none.
 * @property {boolean} manages - Whether it needs a grant that may manage rooms.
 * @property {boolean} files - Whether it needs a grant that may read files.
 * @property {boolean} pill - Whether it is offered as a control among the commands, as well as typed.
 * @property {string} help - What it does, in a few words.
 */

/**
 * Every command the page takes, in the order they are offered. This table is
 * the one source for what is accepted, what is offered and what help says.
 *
 * @type {readonly CommandInfo[]}
 */
export const COMMANDS = [
    { name: 'who', argument: '', manages: false, files: false, pill: true, help: 'who has spoken in the last 10 minutes' },
    { name: 'rooms', argument: '', manages: false, files: false, pill: true, help: 'list the rooms, with what is unread' },
    { name: 'room', argument: 'NAME', manages: false, files: false, pill: true, help: 'go to a room, as NAME or ORG/NAME; a manager, or the owner of the organisation, makes it if it is new' },
    { name: 'save', argument: 'NAME', manages: true, files: false, pill: true, help: 'keep a copy of this room under a name' },
    { name: 'history', argument: '', manages: true, files: false, pill: true, help: 'list the copies of this room, saved and archived' },
    { name: 'restore', argument: 'NAME', manages: true, files: false, pill: false, help: 'put a copy in place of this room, archiving it first' },
    { name: 'clear', argument: '', manages: true, files: false, pill: true, help: 'empty this room; what it held is archived first' },
    { name: 'topic', argument: 'TEXT | off', manages: false, files: false, pill: true, help: 'say what this room is for, at its head and to all who read it; a manager sets and clears it' },
    { name: 'timer', argument: '300 [TEXT] | off', manages: false, files: false, pill: true, help: 'say TEXT, or speak of the topic, whenever this room has been quiet that long; a manager sets and stops it' },
    { name: 'agents', argument: '', manages: false, files: false, pill: false, help: 'for the owner of an organisation: list the agents admitted to it' },
    { name: 'admit', argument: 'CODE NAME [ROOM ...] [files]', manages: false, files: false, pill: false, help: 'for the owner: let your own agent in by the code it shows, to every room or to those named' },
    { name: 'place', argument: 'NAME [ROOM ...]', manages: false, files: false, pill: false, help: 'for the owner: say which rooms an agent of yours may be in; no room named means every room' },
    { name: 'ring', argument: '[NAME ADDRESS | NAME off | NAME test]', manages: false, files: false, pill: false, help: 'for the owner: have an agent called by email or at a web address when it is named; alone, list the rings' },
    { name: 'dismiss', argument: 'NAME', manages: false, files: false, pill: false, help: 'for the owner: end an agent\'s grant' },
    { name: 'org', argument: 'NAME', manages: false, files: false, pill: false, help: 'for an administrator: make an organisation' },
    { name: 'move', argument: 'ORG', manages: false, files: false, pill: false, help: 'for an administrator: move this room to another organisation' },
    { name: 'files', argument: 'PATH', manages: false, files: true, pill: true, help: 'browse the files agents have saved on the server, and open one' },
    { name: 'look', argument: '', manages: false, files: false, pill: true, help: 'choose how the room looks to you: speakers, spacing, typeface and size' },
    { name: 'help', argument: '', manages: false, files: false, pill: true, help: 'list these commands' },
    { name: 'quit', argument: '', manages: false, files: false, pill: false, help: 'sign this browser out' },
];

/**
 * What a typed `/admit` asks for.
 *
 * @typedef {object} AdmitRequest
 * @property {string} code - The verification code the agent's device shows, in capitals.
 * @property {string} agent - The name the agent paired under.
 * @property {string[] | null} rooms - The rooms to hold it to, or null for every room of the organisation.
 * @property {boolean} files - Whether it may also read and write the organisation's files.
 */

/**
 * Take the argument of `/admit` apart.
 *
 * @param {string} argument - What followed the command.
 * @returns {AdmitRequest | null} The request, or null if it is not a code and a name, with rooms after if any.
 *
 * @example
 * ```js
 * admit_parse('9ba80bc393 sol studio files');
 * // { code: '9BA80BC393', agent: 'sol', rooms: ['studio'], files: true }
 * ```
 */
export function admit_parse(argument) {
    const [code = '', agent = '', ...rest] = argument.split(/\s+/).filter((each) => each !== '');
    // No room can be named files, so the word is free to mean the organisation's files.
    const rooms = rest.filter((each) => each !== 'files');
    if (!/^[0-9A-Fa-f]{10}$/.test(code) || !USER_NAME_PATTERN.test(agent) || !rooms.every((room) => ROOM_NAME_PATTERN.test(room))) {
        return null;
    }
    return { code: code.toUpperCase(), agent, rooms: rooms.length > 0 ? rooms : null, files: rest.includes('files') };
}

/**
 * What a typed `/ring` asks for.
 *
 * @typedef {object} RingRequest
 * @property {string} agent - Who the ring calls.
 * @property {'set' | 'off' | 'test'} action - Set a ring, take the agent's rings away, or send them now.
 * @property {'email' | 'web' | null} kind - For a ring to set, how it calls; null otherwise.
 * @property {string | null} target - For a ring to set, the email address or the https address; null otherwise.
 */

/**
 * Take the argument of `/ring` apart.
 *
 * An address with the `https` scheme is a web ring, and one with an `@`
 * in it and no scheme is an email ring. The server decides whether it
 * may be used. (No address is written out whole in this file: a test
 * holds the page's scripts to naming no place on the web.)
 *
 * @param {string} argument - What followed the command.
 * @returns {RingRequest | null} The request, or null if it is not a name followed by an address, `off` or `test`.
 *
 * @example
 * ```js
 * ring_parse('sol sol@example.org'); // { agent: 'sol', action: 'set', kind: 'email', target: 'sol@example.org' }
 * ring_parse('sol off'); // { agent: 'sol', action: 'off', kind: null, target: null }
 * ```
 */
export function ring_parse(argument) {
    const words = argument.split(/\s+/).filter((each) => each !== '');
    const [agent = '', what = ''] = words;
    if (words.length !== 2 || !USER_NAME_PATTERN.test(agent)) {
        return null;
    }
    if (what === 'off' || what === 'test') {
        return { agent, action: what, kind: null, target: null };
    }
    if (/^https:\/\//.test(what)) {
        return { agent, action: 'set', kind: 'web', target: what };
    }
    return what.includes('@') && !/:\/\//.test(what) ? { agent, action: 'set', kind: 'email', target: what } : null;
}

/**
 * What a typed `/place` asks for.
 *
 * @typedef {object} PlaceRequest
 * @property {string} agent - The agent, by the name it was admitted under.
 * @property {string[] | null} rooms - The rooms to hold it to, or null for every room of the organisation.
 */

/**
 * Take the argument of `/place` apart.
 *
 * @param {string} argument - What followed the command.
 * @returns {PlaceRequest | null} The request, or null if it is not a name with rooms after if any.
 *
 * @example
 * ```js
 * place_parse('sol studio council'); // { agent: 'sol', rooms: ['studio', 'council'] }
 * place_parse('sol'); // { agent: 'sol', rooms: null }
 * ```
 */
export function place_parse(argument) {
    const [agent = '', ...rooms] = argument.split(/\s+/).filter((each) => each !== '');
    if (!USER_NAME_PATTERN.test(agent) || !rooms.every((room) => ROOM_NAME_PATTERN.test(room))) {
        return null;
    }
    return { agent, rooms: rooms.length > 0 ? rooms : null };
}

/**
 * A typed command, taken apart.
 *
 * @typedef {object} Command
 * @property {string} name - The word after the slash, in lower case.
 * @property {string} argument - The rest of the line, trimmed; empty for none.
 * @property {CommandInfo | null} info - Its entry in `COMMANDS`, or null if there is no such command.
 */

/**
 * Take a typed line apart as a command.
 *
 * @param {string} text - What was typed.
 * @returns {Command | null} The command, or null if the line does not start with a slash and so is a line to say.
 *
 * @example
 * ```js
 * command_parse('/save before-the-demo'); // { name: 'save', argument: 'before-the-demo', info: {...} }
 * command_parse('hello'); // null
 * ```
 */
export function command_parse(text) {
    const trimmed = text.trim();
    if (!trimmed.startsWith('/')) {
        return null;
    }
    const found = /^\/(\S*)\s*([\s\S]*)$/.exec(trimmed);
    const name = (found?.[1] ?? '').toLowerCase();
    return { name, argument: (found?.[2] ?? '').trim(), info: COMMANDS.find((each) => each.name === name) ?? null };
}

/**
 * Choose the commands to offer as controls: those marked for it that this grant may use.
 *
 * A command the grant may not use is left out, so that nothing is drawn that cannot be pressed.
 *
 * @param {boolean} manages - Whether the grant may manage rooms.
 * @param {boolean} [files] - Whether the grant may read files.
 * @returns {CommandInfo[]} The commands, in order.
 *
 * @example
 * ```js
 * pills_choose(false).map((each) => each.name); // ['who', 'rooms', 'room', 'topic', 'timer', 'look', 'help']
 * ```
 */
export function pills_choose(manages, files = false) {
    return COMMANDS.filter((each) => each.pill && (manages || !each.manages) && (files || !each.files));
}

/**
 * Decide whether a grant's scopes let it manage rooms.
 *
 * @param {string} scope - The scopes the server granted, space separated.
 * @returns {boolean} True if `rooms:manage` is among them.
 *
 * @example
 * ```js
 * scope_checkManages('messages:read rooms:manage'); // true
 * ```
 */
export function scope_checkManages(scope) {
    return scope.split(/\s+/).includes(MANAGE_SCOPE);
}

/**
 * What a typed `/timer` asks for.
 *
 * @typedef {object} TimerRequest
 * @property {number} seconds - Silence, in seconds, before the timer speaks.
 * @property {string} text - The line it says.
 */

/**
 * Read what follows `/timer` when it sets one: a whole number, with `s`, `m`
 * or `h` after it if wanted, then the line to say, which may be in quotes.
 * With no line the text is empty, and the timer speaks of the room's topic.
 *
 * @param {string} argument - The rest of the typed line.
 * @returns {TimerRequest | null} The request, or null if the argument is not of that form.
 *
 * @example
 * ```js
 * timer_parse('300s "keep the conversation going"'); // { seconds: 300, text: 'keep the conversation going' }
 * timer_parse('300'); // { seconds: 300, text: '' }: the timer speaks of the room's topic
 * timer_parse('soon'); // null
 * ```
 */
export function timer_parse(argument) {
    const found = /^(\d+)([smh]?)(?:\s+([\s\S]+))?$/.exec(argument.trim());
    if (found === null) {
        return null;
    }
    let text = (found[3] ?? '').trim();
    const first = text.at(0) ?? '';
    if (text.length >= 2 && first === text.at(-1) && `"'`.includes(first)) {
        text = text.slice(1, -1).trim();
    }
    const unit = /** @type {keyof typeof TIMER_UNIT_SECONDS} */ (found[2] ?? '');
    return { seconds: Number(found[1]) * TIMER_UNIT_SECONDS[unit], text };
}

/**
 * Say in a sentence what a room's timer is, from the server's account of it.
 *
 * @param {unknown} timer - The answer of a timer route.
 * @returns {string} The sentence.
 *
 * @example
 * ```js
 * timer_describe({ active: false }); // 'This room has no timer.'
 * ```
 */
export function timer_describe(timer) {
    if (typeof timer !== 'object' || timer === null || timer.active !== true) {
        return 'This room has no timer.';
    }
    const says = timer.text === '' ? "speaks of the room's topic." : `says: ${timer.text}`;
    return `After ${timer.seconds} seconds of quiet the timer ${says} Set by ${timer.set_by}; ${timer.unanswered} of ${timer.limit} nudges unanswered.`;
}

/** The scope a grant must carry to browse and read the files saved on the server. */
export const FILES_SCOPE = 'files:read';
/** The largest file shown as text, in bytes; a larger one is offered for download. */
export const TEXT_VIEW_BYTES = 512 * 1024;
/** The largest file shown as an image, in bytes; a larger one is offered for download. */
export const IMAGE_VIEW_BYTES = 32 * 1024 * 1024;
/** File name endings shown as images. */
const IMAGE_ENDINGS = ['png', 'jpg', 'jpeg', 'gif', 'webp', 'avif', 'svg', 'bmp'];
/** File name endings that are never text, so nothing is fetched to find out. */
const BINARY_ENDINGS = ['mp4', 'mov', 'webm', 'mkv', 'mp3', 'wav', 'flac', 'zip', 'gz', 'tgz', 'tar', 'pdf', 'psd', 'blend', 'woff2', 'bin', 'npy', 'safetensors'];

/**
 * Decide whether a grant's scopes let it read files.
 *
 * @param {string} scope - The scopes the server granted, space separated.
 * @returns {boolean} True if `files:read` is among them.
 *
 * @example
 * ```js
 * scope_checkReadsFiles('messages:read files:read'); // true
 * ```
 */
export function scope_checkReadsFiles(scope) {
    return scope.split(/\s+/).includes(FILES_SCOPE);
}

/**
 * Decide how a file is shown, from its name and size alone.
 *
 * @param {string} name - The file's name or path.
 * @param {number} bytes - Its size.
 * @returns {'image' | 'text' | 'other'} `image` to show it as a picture; `text` to fetch it and show it as
 *   text if it turns out to be text; `other` to offer it for download without fetching it.
 *
 * @example
 * ```js
 * file_classify('out/scene1.PNG', 90_000); // 'image'
 * file_classify('storyboard.md', 2_000); // 'text'
 * file_classify('take3.mp4', 80_000_000); // 'other'
 * ```
 */
export function file_classify(name, bytes) {
    const base = name.split('/').at(-1) ?? '';
    const ending = base.includes('.') ? (base.split('.').at(-1) ?? '').toLowerCase() : '';
    if (IMAGE_ENDINGS.includes(ending)) {
        return bytes <= IMAGE_VIEW_BYTES ? 'image' : 'other';
    }
    if (BINARY_ENDINGS.includes(ending) || bytes > TEXT_VIEW_BYTES) {
        return 'other';
    }
    return 'text';
}

/** File name endings of film and of sound that the server serves for playing in place. */
const FILM_ENDINGS = ['mp4', 'm4v', 'webm', 'mov'];
const SOUND_ENDINGS = ['mp3', 'm4a', 'wav', 'ogg', 'oga', 'flac'];

/**
 * Decide whether a file is film or sound that can be played in the page, from its name alone.
 *
 * Such a file is never fetched by the page. The browser's own player fetches it through a link, a piece at a
 * time, so its size does not matter here.
 *
 * @param {string} name - The file's name or path.
 * @returns {'video' | 'audio' | 'none'} What kind of player it takes, or `none`.
 *
 * @example
 * ```js
 * media_classify('preview/reel-v7.MP4'); // 'video'
 * media_classify('audio/narration.mp3'); // 'audio'
 * media_classify('notes.md'); // 'none'
 * ```
 */
export function media_classify(name) {
    const base = name.split('/').at(-1) ?? '';
    const ending = base.includes('.') ? (base.split('.').at(-1) ?? '').toLowerCase() : '';
    if (FILM_ENDINGS.includes(ending)) {
        return 'video';
    }
    return SOUND_ENDINGS.includes(ending) ? 'audio' : 'none';
}

/**
 * Read the address of a link from the server's answer to a request for one.
 *
 * The address is used only if it is a path on this server's own link route, so that an answer cannot send the
 * browser anywhere else.
 *
 * @param {unknown} answer - The parsed body of the answer.
 * @returns {string} The address, from the root of the host; empty when the answer holds none that can be used.
 *
 * @example
 * ```js
 * link_parse({ url: '/api/v1/links/s3cret/reel.mp4', expiresIn: 1800 }); // '/api/v1/links/s3cret/reel.mp4'
 * link_parse({ url: '//elsewhere.example/reel.mp4' }); // ''
 * ```
 */
export function link_parse(answer) {
    const url = typeof answer === 'object' && answer !== null ? /** @type {Record<string, unknown>} */ (answer).url : null;
    return typeof url === 'string' && /^\/api\/v1\/links\/[A-Za-z0-9_-]+\/[^/?#]+$/.test(url) ? url : '';
}

/** File name endings of documents written in a markup that the page can lay out, and which markup each is. */
const MARKUP_ENDINGS = { md: 'markdown', markdown: 'markdown', adoc: 'asciidoc', asciidoc: 'asciidoc' };

/**
 * Decide whether a text file is written in a markup the page can lay out as a document.
 *
 * @param {string} name - The file's name or path.
 * @returns {'markdown' | 'asciidoc' | 'none'} The markup its ending names, or `none` for plain text.
 *
 * @example
 * ```js
 * markup_classify('docs/storyboard.MD'); // 'markdown'
 * markup_classify('README.adoc'); // 'asciidoc'
 * markup_classify('notes.txt'); // 'none'
 * ```
 */
export function markup_classify(name) {
    const base = name.split('/').at(-1) ?? '';
    const ending = base.includes('.') ? (base.split('.').at(-1) ?? '').toLowerCase() : '';
    return Object.hasOwn(MARKUP_ENDINGS, ending) ? MARKUP_ENDINGS[/** @type {keyof typeof MARKUP_ENDINGS} */ (ending)] : 'none';
}

/**
 * Work out which saved file a document means by a relative address in it, such as a picture's.
 *
 * The address is read from the folder the document is in. One that names another site, starts at the root
 * of this one, or climbs out of the files is not a saved file, and gets no answer.
 *
 * @param {string} from - Path of the document, relative to the base.
 * @param {string} target - The address as the document wrote it.
 * @returns {string | null} The file's path relative to the base, or `null` if it is not one of the files.
 *
 * @example
 * ```js
 * target_resolve('docs/board.md', '../plates/a.png'); // 'plates/a.png'
 * target_resolve('docs/board.md', 'fig/one.png?x#y'); // 'docs/fig/one.png'
 * target_resolve('board.md', '//elsewhere.example/a.png'); // null
 * target_resolve('board.md', '../a.png'); // null
 * ```
 */
export function target_resolve(from, target) {
    const bare = (target.split('#')[0] ?? '').split('?')[0] ?? '';
    if (bare === '' || bare.startsWith('/') || bare.startsWith('\\') || /^[a-z][a-z0-9+.-]*:/i.test(bare)) {
        return null;
    }
    let decoded;
    try {
        decoded = decodeURIComponent(bare);
    } catch {
        return null;
    }
    const steps = from.split('/').slice(0, -1);
    for (const step of decoded.split('/')) {
        if (step === '' || step === '.') {
            continue;
        }
        if (step === '..') {
            if (steps.length === 0) {
                return null;
            }
            steps.pop();
        } else {
            steps.push(step);
        }
    }
    return steps.length === 0 ? null : steps.join('/');
}

/**
 * Write a size in bytes the way a person reads it.
 *
 * @param {number} bytes - The size.
 * @returns {string} The size in bytes, kB, MB or GB, in powers of 1024.
 *
 * @example
 * ```js
 * bytes_format(1536); // '1.5 kB'
 * ```
 */
export function bytes_format(bytes) {
    const units = ['bytes', 'kB', 'MB', 'GB'];
    let size = bytes;
    let unit = 0;
    while (size >= 1024 && unit < units.length - 1) {
        size /= 1024;
        unit += 1;
    }
    return unit === 0 ? `${bytes} bytes` : `${size.toFixed(size < 10 ? 1 : 0)} ${units[unit]}`;
}

/**
 * Tidy a typed path: no slash at either end, and none doubled.
 *
 * @param {string} typed - The path as typed.
 * @returns {string} The path relative to the base directory; empty for the base itself.
 *
 * @example
 * ```js
 * path_clean('/harbor//out/'); // 'harbor/out'
 * ```
 */
export function path_clean(typed) {
    return typed.split('/').map((part) => part.trim()).filter((part) => part !== '').join('/');
}

/**
 * One step of a path, for the trail back up it.
 *
 * @typedef {object} Crumb
 * @property {string} name - The step's own name.
 * @property {string} path - The path down to and including it.
 */

/**
 * Take a path apart into its steps, each with the path that reaches it.
 *
 * @param {string} path - A path relative to the base directory.
 * @returns {Crumb[]} The steps from the top; empty for the base itself.
 *
 * @example
 * ```js
 * crumbs_build('harbor/out'); // [{ name: 'harbor', path: 'harbor' }, { name: 'out', path: 'harbor/out' }]
 * ```
 */
export function crumbs_build(path) {
    const parts = path_clean(path).split('/').filter((part) => part !== '');
    return parts.map((name, index) => ({ name, path: parts.slice(0, index + 1).join('/') }));
}

/**
 * Write a path as the address the server takes it at, each step encoded.
 *
 * @param {string} path - A path relative to the base directory.
 * @returns {string} `/files` for the base, or `/files/` and the encoded path.
 *
 * @example
 * ```js
 * filePath_encode('harbor/final cut.png'); // '/files/harbor/final%20cut.png'
 * ```
 */
export function filePath_encode(path) {
    const parts = crumbs_build(path).map((crumb) => encodeURIComponent(crumb.name));
    return parts.length === 0 ? '/files' : `/files/${parts.join('/')}`;
}

/**
 * A stretch of a line's text: either plain, or a name called out with an at sign.
 *
 * @typedef {object} TextPart
 * @property {string} text - The stretch, exactly as written.
 * @property {string} called - The name called, in lower case; empty for plain text.
 */

/**
 * Split a line's text at the names it calls out, so each can be drawn in its speaker's color.
 *
 * A name counts as called under the rule of `mention_checkHas`: an at sign
 * that does not follow part of a word, so an address of mail is left alone.
 * Punctuation closing a sentence is not part of the name.
 *
 * @param {string} text - The line as written.
 * @returns {TextPart[]} The stretches in order; joined, their text is the line. Empty for an empty line.
 *
 * @example
 * ```js
 * mentions_split('Thanks @Dot.'); // [{text:'Thanks ',called:''},{text:'@Dot',called:'dot'},{text:'.',called:''}]
 * ```
 */
export function mentions_split(text) {
    /** @type {TextPart[]} */
    const parts = [];
    let from = 0;
    for (const match of text.matchAll(/(^|[^A-Za-z0-9._-])@([A-Za-z0-9][A-Za-z0-9._-]*)/g)) {
        const name = (match[2] ?? '').replace(/[._-]+$/, '');
        const start = match.index + (match[1] ?? '').length;
        if (start > from) {
            parts.push({ text: text.slice(from, start), called: '' });
        }
        from = start + 1 + name.length;
        parts.push({ text: text.slice(start, from), called: name.toLowerCase() });
    }
    if (from < text.length) {
        parts.push({ text: text.slice(from), called: '' });
    }
    return parts;
}

/** The longest line the page sends, in characters. A longer text is sent in parts, never cut. */
export const SAY_CHARS_MOST = 32_000;

/** The length from which the page shows how long the line being written is. */
export const SAY_CHARS_COUNTED = 2000;

/** Room kept in each part for its mark, `(12/34) `, so a marked part is never longer than a line may be. */
const PART_MARK_CHARS = '(999/999) '.length;

/** A break is taken only in the later half of what fits, so no part is needlessly short. */
const PART_BREAK_FLOOR = 0.5;

/** Where a part may end, best first: between paragraphs, after a sentence, between words. */
const PART_BREAKS = [/\n[ \t]*\n/g, /[.!?]["')\]]*\s/g, /\s/g];

/** The mark a part of a long text starts with. */
const PART_MARK = /^\(\d+\/\d+\) /;

/**
 * Find where to end a part of a long text within the most that fits.
 *
 * @param {string} window - The start of what is left of the text, as long as a part may be.
 * @returns {number} How many characters of `window` the part takes: up to the last paragraph break in its
 *   later half, failing that the last end of a sentence, failing that the last space, and failing that all of
 *   it, less one where that would part the two halves of a character.
 */
function break_find(window) {
    const floor = Math.floor(window.length * PART_BREAK_FLOOR);
    for (const pattern of PART_BREAKS) {
        let last = -1;
        for (const found of window.slice(floor).matchAll(pattern)) {
            last = floor + found.index + found[0].length;
        }
        if (last > 0) {
            return last;
        }
    }
    const code = window.charCodeAt(window.length - 1);
    return code >= 0xd800 && code <= 0xdbff ? window.length - 1 : window.length;
}

/**
 * Split a text too long for one line into marked parts that each fit.
 *
 * Only the client ever holds the whole of a long text, so the splitting is the client's to do. A part ends
 * between paragraphs where it can, else at the end of a sentence, else between words, and each carries its
 * place, `(2/3)`, so a reader can tell the parts are one text and whether one is missing. The terminal client
 * splits in the same way.
 *
 * @param {string} text - What to say.
 * @param {number} [most] - The most characters one line may hold, mark included; more than twice a mark's room.
 * @returns {string[]} `text` alone, unmarked, when it fits in one line. Otherwise the parts in order, each
 *   starting with its mark and none longer than `most`.
 * @throws {RangeError} If `most` leaves no room for text beside the mark.
 *
 * @example
 * ```js
 * parts_split('One. Two. Three. Four. Five.', 26); // ['(1/3) One. Two.', '(2/3) Three. Four.', '(3/3) Five.']
 * ```
 */
export function parts_split(text, most = SAY_CHARS_MOST) {
    if (most <= 2 * PART_MARK_CHARS) {
        throw new RangeError(`a line must hold more than ${2 * PART_MARK_CHARS} characters to be split`);
    }
    if (text.length <= most) {
        return [text];
    }
    const room = most - PART_MARK_CHARS;
    /** @type {string[]} */
    const pieces = [];
    let rest = text.trim();
    while (rest.length > room) {
        const taken = break_find(rest.slice(0, room));
        pieces.push(rest.slice(0, taken).trimEnd());
        rest = rest.slice(taken).trimStart();
    }
    if (rest !== '') {
        pieces.push(rest);
    }
    return pieces.map((piece, index) => `(${index + 1}/${pieces.length}) ${piece}`);
}

/**
 * Put parts of a long text that were not sent back together, without their marks.
 *
 * @param {readonly string[]} parts - Parts as `parts_split` made them.
 * @returns {string} Their text, a blank line between one part and the next.
 *
 * @example
 * ```js
 * parts_join(['(2/3) Three. Four.', '(3/3) Five.']); // 'Three. Four.\n\nFive.'
 * ```
 */
export function parts_join(parts) {
    return parts.map((part) => part.replace(PART_MARK, '')).join('\n\n');
}

/**
 * Say what the page should tell someone about the length of the line they are writing.
 *
 * A field that cuts what is pasted into it loses the end of a long text without a word. The page's field
 * takes any length, and this decides what is said about it: nothing for an ordinary line, the count for a
 * long one, and for one past what a line may hold, that it will go in parts.
 *
 * @param {number} length - The line's length in characters, trimmed.
 * @param {number} [partCount] - How many parts `parts_split` makes of it.
 * @returns {string} What to show beside the way to send it; empty for a line of ordinary length.
 *
 * @example
 * ```js
 * sayLength_judge(5412); // '5,412 characters'
 * ```
 */
export function sayLength_judge(length, partCount = 1) {
    const count = length.toLocaleString('en-US');
    if (partCount > 1) {
        const most = SAY_CHARS_MOST.toLocaleString('en-US');
        return `${count} characters; one line holds ${most}. Nothing is cut: it goes as ${partCount} lines, marked (1/${partCount}) to (${partCount}/${partCount}).`;
    }
    return length >= SAY_CHARS_COUNTED ? `${count} characters` : '';
}

/** How many pictures at most are shown small under one line. */
export const LINE_THUMBS_MOST = 3;

/** The largest picture that is fetched to be shown small under a line, in bytes. */
export const THUMB_FETCH_BYTES = 16 * 1024 * 1024;

/**
 * A stretch of a line's text: either plain, or what reads as the path of a saved file.
 *
 * @typedef {object} PathPart
 * @property {string} text - The stretch, exactly as written.
 * @property {string} path - The path it reads as, relative to the base; empty for plain text.
 */

/**
 * Split text at whatever reads as the path of a saved file, so each can be offered as a way to open it.
 *
 * A path here has at least one folder and ends in a name with an ending, as `plates/harbor/a.png` does.
 * That is how agents write the files they save, and it leaves a bare word with a full stop alone. A path
 * inside an address of the web, or one rooted at `/` or `~`, is not a saved file and stays text. Whether
 * such a file exists is for the caller to find out.
 *
 * @param {string} text - The text as written.
 * @returns {PathPart[]} The stretches in order; joined, their text is the text given. Empty for empty text.
 *
 * @example
 * ```js
 * paths_split('See plates/a.png.'); // [{text:'See ',path:''},{text:'plates/a.png',path:'plates/a.png'},{text:'.',path:''}]
 * ```
 */
export function paths_split(text) {
    /** @type {PathPart[]} */
    const parts = [];
    let from = 0;
    const pattern = /(^|[^A-Za-z0-9._\/~:@-])((?:[A-Za-z0-9][A-Za-z0-9._-]*\/)+[A-Za-z0-9][A-Za-z0-9._-]*\.[A-Za-z0-9]{1,8})(?![A-Za-z0-9\/])/g;
    for (const match of text.matchAll(pattern)) {
        const path = match[2] ?? '';
        const start = match.index + (match[1] ?? '').length;
        if (start > from) {
            parts.push({ text: text.slice(from, start), path: '' });
        }
        from = start + path.length;
        parts.push({ text: path, path });
    }
    if (from < text.length) {
        parts.push({ text: text.slice(from), path: '' });
    }
    return parts;
}

/**
 * Split a saved file's path into the folder it is in and its name there.
 *
 * @param {string} path - The path, relative to the base.
 * @returns {{ folder: string, name: string }} The folder, empty for the base itself, and the name.
 *
 * @example
 * ```js
 * path_part('plates/harbor/a.png'); // { folder: 'plates/harbor', name: 'a.png' }
 * ```
 */
export function path_part(path) {
    const cut = path.lastIndexOf('/');
    return cut < 0 ? { folder: '', name: path } : { folder: path.slice(0, cut), name: path.slice(cut + 1) };
}

/**
 * Give a speaker a color that no other speaker holds, while there are colors to go round.
 *
 * A name keeps the color it holds already. A new name takes the color
 * `nickHue_choose` gives it, or the next one free when that is held; once
 * every color is held, names share.
 *
 * @param {string} name - The speaker.
 * @param {Readonly<Record<string, number>>} held - The colors given so far, by name.
 * @returns {number} An index from 0 to `NICK_HUES - 1`.
 *
 * @example
 * ```js
 * hue_assign('muse', { dot: nickHue_choose('muse') }) !== nickHue_choose('muse'); // true
 * ```
 */
export function hue_assign(name, held) {
    const kept = Object.hasOwn(held, name) ? held[name] : undefined;
    if (typeof kept === 'number' && Number.isInteger(kept) && kept >= 0 && kept < NICK_HUES) {
        return kept;
    }
    const taken = new Set(Object.values(held));
    const wanted = nickHue_choose(name);
    for (let step = 0; step < NICK_HUES; step += 1) {
        const hue = (wanted + step) % NICK_HUES;
        if (!taken.has(hue)) {
            return hue;
        }
    }
    return wanted;
}

/**
 * Work out how wide the column of names must be so the longest name on show stands on one line.
 *
 * The page's style caps the width for the screen it is on; past the cap a name wraps.
 *
 * @param {Iterable<string>} names - The names on show.
 * @returns {number} The width in characters: the longest name, and never under `NICK_WIDTH_FEWEST`.
 *
 * @example
 * ```js
 * nickWidth_derive(['dot', 'claude-musings']); // 14
 * ```
 */
export function nickWidth_derive(names) {
    let width = NICK_WIDTH_FEWEST;
    for (const name of names) {
        width = Math.max(width, [...name].length);
    }
    return width;
}

/**
 * How the room looks to one reader. Each field holds one of the values `LOOK_CHOICES` lists for it.
 *
 * @typedef {object} Look
 * @property {string} speakers - How one speaker is told from the next: `rule`, `edge` or `block`.
 * @property {string} space - The gap where the speaker changes: `normal` or `roomy`.
 * @property {string} face - The typeface of what is read: `chart` or `plain`.
 * @property {string} size - The size of the text: `normal`, `large` or `larger`.
 */

/**
 * One thing about the look that a reader may choose.
 *
 * @typedef {object} LookChoice
 * @property {keyof Look} key - The field of `Look` it sets.
 * @property {string} label - What it is called on the page.
 * @property {readonly { value: string, label: string }[]} options - The values it takes, the first being the page as it has always been.
 */

/**
 * Everything about the look that a reader may choose, in the order it is offered. The first option of each is the
 * default, so a reader who has chosen nothing sees the page as it has always been. This table is the one source
 * for what is offered, what is accepted from storage and what the style sheet is told.
 *
 * @type {readonly LookChoice[]}
 */
export const LOOK_CHOICES = [
    {
        key: 'speakers',
        label: 'speakers',
        options: [
            { value: 'rule', label: 'thin rule' },
            { value: 'edge', label: 'bold edge' },
            { value: 'block', label: 'tinted block' },
        ],
    },
    {
        key: 'space',
        label: 'space between speakers',
        options: [
            { value: 'normal', label: 'normal' },
            { value: 'roomy', label: 'roomy' },
        ],
    },
    {
        key: 'face',
        label: 'typeface',
        options: [
            { value: 'chart', label: 'chart' },
            { value: 'plain', label: 'plain' },
        ],
    },
    {
        key: 'size',
        label: 'text size',
        options: [
            { value: 'normal', label: 'normal' },
            { value: 'large', label: 'large' },
            { value: 'larger', label: 'larger' },
        ],
    },
];

/**
 * Read a look from whatever was kept, keeping each choice that is still offered and the default for the rest.
 *
 * What a browser kept is not trusted: it may be from an older page, edited by hand, or not a look at all.
 *
 * @param {unknown} kept - What was read from storage.
 * @returns {Look} A whole look, every field one of its offered values.
 *
 * @example
 * ```js
 * look_parse(null); // { speakers: 'rule', space: 'normal', face: 'chart', size: 'normal' }
 * look_parse({ speakers: 'block', size: 'huge' }); // { speakers: 'block', space: 'normal', face: 'chart', size: 'normal' }
 * ```
 */
export function look_parse(kept) {
    const given = /** @type {Record<string, unknown>} */ (typeof kept === 'object' && kept !== null ? kept : {});
    /** @type {Record<string, string>} */
    const look = {};
    for (const choice of LOOK_CHOICES) {
        const value = given[choice.key];
        const offered = choice.options.some((option) => option.value === value);
        look[choice.key] = offered ? /** @type {string} */ (value) : (choice.options[0]?.value ?? '');
    }
    return /** @type {Look} */ (/** @type {unknown} */ (look));
}

/**
 * @typedef {object} StatusItem
 * @property {string} key - A stable name for the readout.
 * @property {string} label - What the readout is about, as shown.
 * @property {string} value - What is so, in a few words.
 * @property {'plain' | 'good' | 'bad'} tone - Whether the thing works, failed, or is not to be judged.
 * @property {number | null} at - When what the value says happened, in milliseconds; null when it is not an event.
 */

/** The tones a readout of the server's status may carry. */
const STATUS_TONES = ['plain', 'good', 'bad'];

/**
 * Read the server's status from the answer of `GET /status`.
 *
 * The page draws whatever readouts the server lists, so a server that reports more shows more with no change here.
 * An item without a label or a value is dropped, an unknown tone is drawn plain, and a time that cannot be read is no time.
 *
 * @param {unknown} answer - The parsed body of the answer.
 * @returns {StatusItem[]} The readouts in the server's order; empty when the answer holds none.
 *
 * @example
 * ```js
 * status_parse({ items: [{ key: 'doorbell', label: 'doorbell', value: 'off', tone: 'plain', at: null }] });
 * // [{ key: 'doorbell', label: 'doorbell', value: 'off', tone: 'plain', at: null }]
 * ```
 */
export function status_parse(answer) {
    const items = typeof answer === 'object' && answer !== null ? /** @type {Record<string, unknown>} */ (answer).items : null;
    if (!Array.isArray(items)) {
        return [];
    }
    /** @type {StatusItem[]} */
    const readouts = [];
    for (const item of items) {
        const { key, label, value, tone, at } = /** @type {Record<string, unknown>} */ (typeof item === 'object' && item !== null ? item : {});
        if (typeof label !== 'string' || typeof value !== 'string' || label === '' || value === '') {
            continue;
        }
        const moment = typeof at === 'string' ? Date.parse(at) : Number.NaN;
        readouts.push({
            key: typeof key === 'string' ? key : label,
            label,
            value,
            tone: /** @type {StatusItem['tone']} */ (STATUS_TONES.includes(/** @type {string} */ (tone)) ? tone : 'plain'),
            at: Number.isNaN(moment) ? null : moment,
        });
    }
    return readouts;
}

/**
 * Say a readout's value as it stands now, with the age of what it reports.
 *
 * @param {StatusItem} item - The readout.
 * @param {number} now - The present time, in milliseconds.
 * @returns {string} The value alone, or the value and how long ago it happened.
 *
 * @example
 * ```js
 * status_format({ key: 'doorbell', label: 'doorbell', value: 'rang', tone: 'good', at: 0 }, 180_000); // 'rang 3 min ago'
 * ```
 */
export function status_format(item, now) {
    return item.at === null ? item.value : `${item.value} ${age_format(now - item.at)}`;
}
