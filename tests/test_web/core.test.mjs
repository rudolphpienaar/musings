/**
 * @file Tests for the web client's logic, run by Node's own test runner.
 */

import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
    NICK_HUES,
    hue_assign,
    STALE_AFTER_MS,
    age_format,
    ANSWER_WAIT_MS,
    alive_derive,
    answers_derive,
    clock_format,
    day_format,
    address_build,
    address_checkIsValid,
    address_find,
    address_parse,
    admit_parse,
    place_parse,
    ring_parse,
    line_parse,
    roomPath_build,
    roomsPath_build,
    rooms_group,
    lines_merge,
    mention_checkHas,
    mentions_split,
    names_listRecent,
    nickWidth_derive,
    nickHue_choose,
    time_format,
    took_format,
    unread_count,
    window_take,
} from '../../app/web/spark-core.js';

const NOW = Date.parse('2026-12-27T21:30:00Z');

/** Build a line of the room. */
function line(seq, author, text, room = 'main', at = NOW) {
    return { id: `m${seq}`, seq, room, author, text, at };
}

test('a message with the marker is a line, and anything else is not', () => {
    const parsed = line_parse({
        messageId: 'm1', seq: 4, room: 'sketches', author: 'muse', content: '[spark] hi there', createdAt: '2026-12-27T21:16:23Z',
    });
    assert.deepEqual(parsed, { id: 'm1', seq: 4, room: 'sketches', author: 'muse', text: 'hi there', at: Date.parse('2026-12-27T21:16:23Z') });
    assert.equal(line_parse({ messageId: 'm2', author: 'agy', content: 'a job result', createdAt: 'x' }), null);
    assert.equal(line_parse({ messageId: 'm3', author: 'muse', content: '[spark] old server' }).room, 'main');
    assert.equal(line_parse({ messageId: 'm3', author: 'muse', content: '[spark] old server' }).seq, 0);
    for (const broken of [null, 'text', 7, {}, { messageId: 1, author: 'a', content: '[spark] x' }, { messageId: 'm', content: '[spark] x' }]) {
        assert.equal(line_parse(broken), null);
    }
});

test('a room is one word: its name alone where that cannot mislead, and org/name elsewhere', () => {
    assert.equal(address_build('musings', 'main'), 'main');
    assert.equal(address_build('reza', 'reza'), 'reza');
    assert.equal(address_build('reza', 'studio'), 'reza/studio');
    assert.deepEqual(address_parse('reza/studio'), { org: 'reza', name: 'studio' });
    assert.deepEqual(address_parse('sketches'), { org: null, name: 'sketches' });
    assert.deepEqual(['studio', 'reza/studio', 'a/b/c', '/x', 'reza/', 'Re.za/x', ''].map(address_checkIsValid), [true, true, false, false, false, false, false]);
    assert.equal(roomPath_build('sketches'), '/rooms/sketches');
    assert.equal(roomPath_build('reza/studio'), '/orgs/reza/rooms/studio');
    assert.equal(roomsPath_build('studio'), '/rooms');
    assert.equal(roomsPath_build('reza/studio'), '/orgs/reza/rooms');
});

test('a line says which room it is in by that word, and a server without organisations reads as before', () => {
    const said = { messageId: 'm1', author: 'muse', content: '[spark] hi', createdAt: '2026-12-27T21:16:23Z' };
    assert.equal(line_parse({ ...said, room: 'studio', org: 'reza' }).room, 'reza/studio');
    assert.equal(line_parse({ ...said, room: 'reza', org: 'reza' }).room, 'reza');
    assert.equal(line_parse({ ...said, room: 'dharma', org: 'musings' }).room, 'dharma');
    assert.equal(line_parse({ ...said, room: 'reza' }).room, 'reza');
});

test('a typed word finds the room it means, and rooms gather by organisation in the order they came', () => {
    const rooms = ['main', 'dharma', 'films/dharma', 'reza', 'reza/studio'];
    assert.equal(address_find(rooms, 'reza/studio'), 'reza/studio');
    assert.equal(address_find(rooms, 'studio'), 'reza/studio');
    assert.equal(address_find(rooms, 'dharma'), 'dharma');
    assert.equal(address_find(['films/dharma', 'lab/dharma'], 'dharma'), null);
    assert.equal(address_find(rooms, 'nowhere'), null);
    assert.deepEqual(rooms_group(rooms, { main: 'musings', dharma: 'musings', reza: 'reza' }), [
        { org: 'musings', rooms: ['main', 'dharma'] },
        { org: 'films', rooms: ['films/dharma'] },
        { org: 'reza', rooms: ['reza', 'reza/studio'] },
    ]);
    assert.deepEqual(rooms_group(['main', 'reza'], {}), [{ org: 'musings', rooms: ['main', 'reza'] }]);
});

test('a ring is a name and an address, or a name and off or test', () => {
    assert.deepEqual(ring_parse('sol https://example.org/hooks/sol?k=1'), { agent: 'sol', action: 'set', kind: 'web', target: 'https://example.org/hooks/sol?k=1' });
    assert.deepEqual(ring_parse(' sol  sol@example.org '), { agent: 'sol', action: 'set', kind: 'email', target: 'sol@example.org' });
    assert.deepEqual(ring_parse('sol off'), { agent: 'sol', action: 'off', kind: null, target: null });
    assert.deepEqual(ring_parse('sol test'), { agent: 'sol', action: 'test', kind: null, target: null });
    assert.deepEqual(['', 'sol', 'sol http://example.org/x', 'sol ftp://a@b/x', 'sol nowhere', 'So.l a@b.org', 'sol a@b.org more'].map(ring_parse), [null, null, null, null, null, null, null]);
});

test('a place is a name, with rooms after if the agent is to be held to some', () => {
    assert.deepEqual(place_parse('sol'), { agent: 'sol', rooms: null });
    assert.deepEqual(place_parse('  sol  studio council '), { agent: 'sol', rooms: ['studio', 'council'] });
    assert.deepEqual(['', 'So.l', 'sol a/b'].map(place_parse), [null, null, null]);
});

test('an admit is a code and a name, with rooms after if any, and the word files for files', () => {
    assert.deepEqual(admit_parse('9ba80bc393 sol'), { code: '9BA80BC393', agent: 'sol', rooms: null, files: false });
    assert.deepEqual(admit_parse(' 9BA80BC393  sol studio  files  lab '), { code: '9BA80BC393', agent: 'sol', rooms: ['studio', 'lab'], files: true });
    assert.deepEqual(['', '9BA80BC393', 'sol 9BA80BC393', '9BA80BC39 sol', '9BA80BC393 So.l', '9BA80BC393 sol a/b'].map(admit_parse), [null, null, null, null, null, null]);
});

test('a line calls on a participant only by a whole @name, or @all', () => {
    assert.ok(mention_checkHas('hey @RUDOLPH.', 'rudolph'));
    assert.ok(mention_checkHas('@rudolph: look', 'rudolph'));
    assert.ok(mention_checkHas('standup, @all', 'rudolph'));
    assert.ok(mention_checkHas('(@pf-build) and you', 'pf-build'));
    assert.ok(!mention_checkHas('mail rudolph@example.org', 'rudolph'));
    assert.ok(!mention_checkHas('me@rudolph', 'rudolph'));
    assert.ok(!mention_checkHas('@rudolphus', 'rudolph'));
    assert.ok(!mention_checkHas('@dot not for you', 'rudolph'));
    assert.ok(!mention_checkHas('rudolph without the sign', 'rudolph'));
});

test('lines are held once each, in the order the server gave them', () => {
    const merged = lines_merge([line(1, 'a', 'one'), line(3, 'a', 'three')], [line(2, 'b', 'two'), line(3, 'a', 'three')]);
    assert.deepEqual(merged.map((each) => each.seq), [1, 2, 3]);
    assert.deepEqual(lines_merge([], []), []);
});

test('the window draws the newest lines and counts what it holds back', () => {
    const lines = Array.from({ length: 10 }, (_, index) => line(index + 1, 'a', String(index)));
    const drawn = window_take(lines, 4);
    assert.equal(drawn.earlier, 6);
    assert.deepEqual(drawn.shown.map((each) => each.seq), [7, 8, 9, 10]);
    assert.deepEqual(window_take(lines, 50), { shown: lines, earlier: 0 });
    assert.equal(window_take([], 4).earlier, 0);
});

test('who is here is whoever spoke in the last ten minutes, with their latest time', () => {
    const lines = [
        line(1, 'muse', 'old', 'main', NOW - 11 * 60_000),
        line(2, 'dot', 'a', 'main', NOW - 9 * 60_000),
        line(3, 'dot', 'b', 'sketches', NOW - 2 * 60_000),
        line(4, 'agy', 'c', 'main', NOW - 1000),
    ];
    assert.deepEqual(names_listRecent(lines, NOW), [
        { name: 'agy', lastAt: NOW - 1000 },
        { name: 'dot', lastAt: NOW - 2 * 60_000 },
    ]);
    assert.deepEqual(names_listRecent([], NOW), []);
});

test('a clock reads as minutes and seconds, and hours once there are any', () => {
    assert.equal(clock_format(0), '0:00');
    assert.equal(clock_format(42_999), '0:42');
    assert.equal(clock_format(192_000), '3:12');
    assert.equal(clock_format(3_725_000), '1:02:05');
    assert.equal(clock_format(-5), '0:00');
});

test('an age reads in the largest unit that fits', () => {
    assert.equal(age_format(59_000), 'just now');
    assert.equal(age_format(12 * 60_000), '12 min ago');
    assert.equal(age_format(2 * 3_600_000), '2 h ago');
    assert.equal(age_format(24 * 3_600_000), '1 day ago');
    assert.equal(age_format(4 * 24 * 3_600_000), '4 days ago');
});

test('a thing under way breathes with its clock, and goes stale after three silent minutes', () => {
    assert.deepEqual(alive_derive(NOW - 42_000, NOW - 1000, NOW), { state: 'breathing', clock: '0:42' });
    assert.deepEqual(alive_derive(NOW - 600_000, NOW - STALE_AFTER_MS + 1, NOW).state, 'breathing');
    assert.deepEqual(alive_derive(NOW - 600_000, NOW - 240_000, NOW), { state: 'stale', clock: '4 min ago' });
    assert.deepEqual(alive_derive(null, NOW, NOW), { state: 'breathing', clock: '' }, 'no clock is made up when the start is unknown');
});

test('a name always has the same color, and the names in the room today are spread', () => {
    const names = ['rudolph', 'muse', 'instinct', 'dot', 'gemini', 'duet'];
    for (const name of names) {
        const hue = nickHue_choose(name);
        assert.equal(hue, nickHue_choose(name));
        assert.ok(Number.isInteger(hue) && hue >= 0 && hue < NICK_HUES);
    }
    assert.ok(new Set(names.map(nickHue_choose)).size >= 4);
});

test('unread counts what others said after the reader last looked in each room', () => {
    const lines = [
        line(1, 'muse', 'seen'), line(2, 'muse', 'new'), line(3, 'rudolph', 'own'),
        line(4, 'dot', 'new', 'sketches'), line(5, 'dot', 'new', 'sketches'), line(6, 'dot', 'new', 'ops'),
    ];
    assert.deepEqual(unread_count(lines, { main: 1, ops: 6 }, 'rudolph'), { main: 1, sketches: 2 });
    assert.deepEqual(unread_count(lines, { main: 9, sketches: 9, ops: 9 }, 'rudolph'), {});
});

test('times and days are written in the reader\'s own zone', () => {
    const at = new Date(2026, 11, 27, 7, 5).getTime();
    assert.equal(time_format(at), '07:05');
    assert.equal(day_format(at), 'Sun 27 Dec 2026');
});

import { COMMANDS, ROOM_NAME_PATTERN, command_parse, pills_choose, scope_checkManages, timer_describe, timer_parse } from '../../app/web/spark-core.js';

test('a line that starts with a slash is a command, and any other is a line to say', () => {
    assert.equal(command_parse('hello /there'), null);
    assert.deepEqual(command_parse('  /SAVE  before-the-demo '), {
        name: 'save', argument: 'before-the-demo', info: COMMANDS.find((each) => each.name === 'save'),
    });
    assert.equal(command_parse('/clera').info, null);
    assert.equal(command_parse('/room').argument, '');
    assert.equal(command_parse('/').name, '');
    assert.equal(command_parse('/timer 300s  "keep  going"').argument, '300s  "keep  going"');
});

test('the commands offered as controls are those this grant may use', () => {
    assert.deepEqual(pills_choose(false).map((each) => each.name), ['who', 'rooms', 'room', 'topic', 'timer', 'look', 'help']);
    assert.deepEqual(
        pills_choose(true).map((each) => each.name),
        ['who', 'rooms', 'room', 'save', 'history', 'clear', 'topic', 'timer', 'look', 'help'],
    );
    assert.deepEqual(pills_choose(false, true).map((each) => each.name), ['who', 'rooms', 'room', 'topic', 'timer', 'files', 'look', 'help']);
    assert.equal(new Set(COMMANDS.map((each) => each.name)).size, COMMANDS.length);
});

test('a grant manages rooms only if the server said so', () => {
    assert.ok(scope_checkManages('messages:post messages:read rooms:manage'));
    assert.ok(!scope_checkManages('messages:post messages:read'));
    assert.ok(!scope_checkManages(''));
    assert.ok(!scope_checkManages('rooms:managed'));
});

test('room names are checked as the server checks them', () => {
    for (const good of ['sketches', 'Before-the-demo', 'a', 'v0.24_x']) {
        assert.ok(ROOM_NAME_PATTERN.test(good), good);
    }
    for (const bad of ['', '-lead', 'two words', 'a/b', 'x'.repeat(65)]) {
        assert.ok(!ROOM_NAME_PATTERN.test(bad), bad);
    }
});

test('a timer is typed as a wait and a line, in seconds, minutes or hours, quoted or not', () => {
    assert.deepEqual(timer_parse('300s "keep the conversation going"'), { seconds: 300, text: 'keep the conversation going' });
    assert.deepEqual(timer_parse("5m 'anyone?'"), { seconds: 300, text: 'anyone?' });
    assert.deepEqual(timer_parse('2h still here'), { seconds: 7200, text: 'still here' });
    assert.deepEqual(timer_parse('90 say "this" now'), { seconds: 90, text: 'say "this" now' });
    assert.deepEqual(timer_parse('300'), { seconds: 300, text: '' });
    assert.deepEqual(timer_parse('5m ""'), { seconds: 300, text: '' });
    for (const bad of ['', 'soon', 'off', '5x hello', '5x']) {
        assert.equal(timer_parse(bad), null, bad);
    }
});

test('a timer is described from what the server says of it', () => {
    assert.equal(timer_describe({ active: false }), 'This room has no timer.');
    assert.equal(timer_describe(null), 'This room has no timer.');
    assert.equal(
        timer_describe({ active: true, seconds: 300, text: 'anyone?', set_by: 'rudolph', unanswered: 1, limit: 5 }),
        'After 300 seconds of quiet the timer says: anyone? Set by rudolph; 1 of 5 nudges unanswered.',
    );
    assert.equal(
        timer_describe({ active: true, seconds: 60, text: '', set_by: 'rudolph', unanswered: 0, limit: 5 }),
        "After 60 seconds of quiet the timer speaks of the room's topic. Set by rudolph; 0 of 5 nudges unanswered.",
    );
});

import { bytes_format, crumbs_build, filePath_encode, file_classify, markup_classify, path_clean, scope_checkReadsFiles, target_resolve, IMAGE_VIEW_BYTES, TEXT_VIEW_BYTES } from '../../app/web/spark-core.js';

test('a grant reads files only if the server said so', () => {
    assert.ok(scope_checkReadsFiles('messages:read files:read'));
    assert.ok(!scope_checkReadsFiles('messages:read rooms:manage'));
    assert.ok(!scope_checkReadsFiles('files:reading'));
});

test('a file is shown as a picture, as text, or offered for download, by its name and size', () => {
    assert.equal(file_classify('out/scene1.PNG', 90_000), 'image');
    assert.equal(file_classify('logo.svg', 900), 'image');
    assert.equal(file_classify('huge.png', IMAGE_VIEW_BYTES + 1), 'other');
    assert.equal(file_classify('storyboard.md', 2_000), 'text');
    assert.equal(file_classify('Makefile', 300), 'text');
    assert.equal(file_classify('a.b/notes', 300), 'text');
    assert.equal(file_classify('log.txt', TEXT_VIEW_BYTES + 1), 'other');
    assert.equal(file_classify('take3.mp4', 1_000), 'other');
    assert.equal(file_classify('archive.tar.gz', 1_000), 'other');
});

test('a text file is a document to lay out only if its name says which markup it is in', () => {
    assert.equal(markup_classify('docs/storyboard.MD'), 'markdown');
    assert.equal(markup_classify('notes.markdown'), 'markdown');
    assert.equal(markup_classify('README.adoc'), 'asciidoc');
    assert.equal(markup_classify('a/b.asciidoc'), 'asciidoc');
    assert.equal(markup_classify('notes.txt'), 'none');
    assert.equal(markup_classify('md'), 'none');
    assert.equal(markup_classify('a.md/notes'), 'none');
    assert.equal(markup_classify('constructor'), 'none');
});

test('an address in a document names a saved file only if it stays among the files', () => {
    assert.equal(target_resolve('docs/board.md', '../plates/a.png'), 'plates/a.png');
    assert.equal(target_resolve('docs/board.md', './fig/one.png?x=1#top'), 'docs/fig/one.png');
    assert.equal(target_resolve('harbor/storyboard.md', 'out/scene%201.png'), 'harbor/out/scene 1.png');
    assert.equal(target_resolve('board.md', 'a.png'), 'a.png');
    for (const outside of ['https://example.org/a.png', '//example.org/a.png', '/etc/passwd', 'javascript:alert(1)', 'data:image/png;base64,AA', '../a.png', 'x/../../a.png', '%2e%2e/%2e%2e/a.png', '', '#top', '%E0%A4%A']) {
        assert.equal(target_resolve('board.md', outside), null, outside);
    }
});

test('sizes read as a person reads them', () => {
    assert.equal(bytes_format(0), '0 bytes');
    assert.equal(bytes_format(1023), '1023 bytes');
    assert.equal(bytes_format(1536), '1.5 kB');
    assert.equal(bytes_format(20 * 1024 * 1024), '20 MB');
    assert.equal(bytes_format(3 * 1024 ** 3), '3.0 GB');
});

test('a path is tidied, taken into steps, and encoded step by step', () => {
    assert.equal(path_clean('/harbor//out/ '), 'harbor/out');
    assert.equal(path_clean(''), '');
    assert.deepEqual(crumbs_build('harbor/out'), [{ name: 'harbor', path: 'harbor' }, { name: 'out', path: 'harbor/out' }]);
    assert.deepEqual(crumbs_build(''), []);
    assert.equal(filePath_encode(''), '/files');
    assert.equal(filePath_encode('harbor/final cut#2?.png'), '/files/harbor/final%20cut%232%3F.png');
});

import { home_parse } from '../../app/web/spark-core.js';

test('the page of a user is known from its address', () => {
    assert.equal(home_parse('/spark'), '');
    assert.equal(home_parse('/spark/'), '');
    assert.equal(home_parse('/spark/reza'), 'reza');
    assert.equal(home_parse('/spark/reza/'), 'reza');
    for (const other of ['/spark/spark.js', '/spark/Reza', '/spark/a/b', '/', '/spark/-x']) {
        assert.equal(home_parse(other), '', other);
    }
});

test('no two speakers share a color while there are colors to go round, and a color once given is kept', () => {
    /** @type {Record<string, number>} */
    const held = {};
    const names = ['muse', 'instinct', 'dot', 'gemini', 'duet', 'reza', 'ana', 'pf-build'];
    for (const name of names) {
        held[name] = hue_assign(name, held);
    }
    assert.equal(new Set(Object.values(held)).size, NICK_HUES);
    assert.equal(held.muse, nickHue_choose('muse'), 'the first to come takes the color of its name');
    for (const name of names) {
        assert.equal(hue_assign(name, held), held[name]);
    }
    assert.equal(hue_assign('ninth', held), nickHue_choose('ninth'), 'with every color held, names share');
    assert.notEqual(hue_assign('muse', { dot: nickHue_choose('muse') }), nickHue_choose('muse'));
    assert.equal(hue_assign('constructor', {}), nickHue_choose('constructor'), 'a name is never read off the object itself');
    assert.equal(hue_assign('dot', { dot: 99 }), nickHue_choose('dot'), 'a color that is none of the page\'s is given afresh');
});

test('a line is split at the names it calls out, and nowhere else', () => {
    assert.deepEqual(mentions_split('Thanks @Dot. Got it'), [
        { text: 'Thanks ', called: '' },
        { text: '@Dot', called: 'dot' },
        { text: '. Got it', called: '' },
    ]);
    assert.deepEqual(mentions_split('@duet @rudolph hi'), [
        { text: '@duet', called: 'duet' },
        { text: ' ', called: '' },
        { text: '@rudolph', called: 'rudolph' },
        { text: ' hi', called: '' },
    ]);
    assert.deepEqual(mentions_split('mail rudolph@example.org'), [{ text: 'mail rudolph@example.org', called: '' }]);
    assert.deepEqual(mentions_split(''), []);
    for (const text of ['(@pf-build) and you', 'a @ b', '@@x @all!', 'end @dot']) {
        assert.equal(mentions_split(text).map((part) => part.text).join(''), text);
    }
});

test('who has answered the reader\'s last line, how fast, and who is still awaited', () => {
    const S = 1000;
    const start = NOW - 3600 * S;
    /** @type {import('../../app/web/spark-core.js').Line[]} */
    const lines = [];
    let seq = 0;
    const say = (author, text, at) => lines.push(line((seq += 1), author, text, 'main', at));
    say('duet', 'earlier today', start - 3 * 3600 * S);
    say('ghost', 'two days back', start - 48 * 3600 * S);
    lines.sort((first, second) => first.at - second.at);
    for (const [round, dotTook, geminiTook] of [[0, 8, 50], [1, 12, 70], [2, 10, 60]]) {
        const asked = start + round * 300 * S;
        say('rudolph', `question ${round}`, asked);
        say('dot', 'an answer', asked + dotTook * S);
        say('dot', 'and more, which is no second answer', asked + (dotTook + 5) * S);
        say('gemini', 'an answer', asked + geminiTook * S);
        say('muse', 'talking to gemini, yet the first thing said since', asked + 90 * S);
    }
    say('rudolph', 'ok all -- roll call', NOW - 30 * S);
    say('dot', 'here', NOW - 22 * S);
    assert.deepEqual(answers_derive(lines, 'rudolph', NOW), [
        { name: 'dot', state: 'answered', tookMs: 8 * S, usualMs: 10 * S },
        { name: 'duet', state: 'waiting', tookMs: 30 * S, usualMs: null },
        { name: 'gemini', state: 'waiting', tookMs: 30 * S, usualMs: 60 * S },
        { name: 'muse', state: 'waiting', tookMs: 30 * S, usualMs: 90 * S },
    ], 'one silent for two days is not awaited; one silent for hours is');
    const late = NOW + ANSWER_WAIT_MS;
    assert.deepEqual(answers_derive(lines, 'rudolph', late).map((each) => each.state), ['answered', 'none', 'none', 'none']);

    say('rudolph', '@Gemini. and @dot: just you two', NOW);
    say('muse', 'not asked, so not counted', NOW + S);
    say('gemini', 'yes', NOW + 4 * S);
    assert.deepEqual(answers_derive(lines, 'rudolph', NOW + 5 * S).map((each) => [each.name, each.state, each.tookMs]), [
        ['dot', 'waiting', 5 * S],
        ['gemini', 'answered', 4 * S],
    ]);
    say('rudolph', 'a line for @all', NOW + 6 * S);
    assert.equal(answers_derive(lines, 'rudolph', NOW + 7 * S).length, 4);
    assert.deepEqual(answers_derive(lines, 'reza', NOW), [], 'one who has said nothing awaits nobody');
    assert.deepEqual(answers_derive([], 'rudolph', NOW), []);
});

test('the time an answer took reads in seconds, then as a clock', () => {
    assert.equal(took_format(8400), '8 s');
    assert.equal(took_format(59_400), '59 s');
    assert.equal(took_format(72_000), '1:12');
    assert.equal(took_format(-5), '0 s');
});

test('the column of names is as wide as the longest name on show, and never narrower than it was', () => {
    assert.equal(nickWidth_derive([]), 9);
    assert.equal(nickWidth_derive(['dot', 'muse']), 9);
    assert.equal(nickWidth_derive(['dot', 'claude-musings', 'agy-mac']), 14);
});

test('a line is split at the paths of saved files it names, and at nothing else', async () => {
    const { paths_split, path_part } = await import('../../app/web/spark-core.js');
    const paths = (/** @type {string} */ text) => paths_split(text).filter((part) => part.path !== '').map((part) => part.path);
    assert.deepEqual(paths_split('See plates/a.png.'), [
        { text: 'See ', path: '' },
        { text: 'plates/a.png', path: 'plates/a.png' },
        { text: '.', path: '' },
    ]);
    assert.deepEqual(paths('UP: preview/dharma-01-proof-v2.mp4 (14.5s) + docs/board-v4.1.md, and (shot6/s06.mp4)'), [
        'preview/dharma-01-proof-v2.mp4',
        'docs/board-v4.1.md',
        'shot6/s06.mp4',
    ]);
    assert.deepEqual(paths('at https://elsewhere.example/plates/a.png or /etc/a.conf or ~/notes/a.md or ../up/a.md'), []);
    assert.deepEqual(paths('a.png alone, a version v0.34.0, and/or a word, 1920x1080/30fps'), []);
    assert.deepEqual(paths('mail someone@place.example/a.png'), []);
    const line = 'both plates/dharma-01/r4-1.png and plates/dharma-01/r4-2.png';
    assert.equal(paths_split(line).map((part) => part.text).join(''), line);
    assert.deepEqual(paths_split(''), []);
    assert.deepEqual(path_part('plates/harbor/a.png'), { folder: 'plates/harbor', name: 'a.png' });
    assert.deepEqual(path_part('a.png'), { folder: '', name: 'a.png' });
});

test('a long line is counted, and one past what a line holds is said to go in parts', async () => {
    const { sayLength_judge, SAY_CHARS_COUNTED } = await import('../../app/web/spark-core.js');
    assert.equal(sayLength_judge(0), '');
    assert.equal(sayLength_judge(SAY_CHARS_COUNTED - 1), '');
    assert.equal(sayLength_judge(5412), '5,412 characters');
    assert.equal(
        sayLength_judge(40_000, 2),
        '40,000 characters; one line holds 32,000. Nothing is cut: it goes as 2 lines, marked (1/2) to (2/2).',
    );
});

test('a text too long for one line is split where a reader would pause, into marked parts that fit', async () => {
    const { parts_split, parts_join, SAY_CHARS_MOST } = await import('../../app/web/spark-core.js');
    assert.deepEqual(parts_split('short'), ['short']);
    assert.deepEqual(parts_split('x'.repeat(SAY_CHARS_MOST)), ['x'.repeat(SAY_CHARS_MOST)]);
    assert.deepEqual(parts_split('One. Two. Three. Four. Five.', 26), ['(1/3) One. Two.', '(2/3) Three. Four.', '(3/3) Five.']);
    // A paragraph break is preferred to the end of a sentence nearer the limit.
    assert.deepEqual(parts_split('First para here.\n\nSecond. Third one.', 30), ['(1/2) First para here.', '(2/2) Second. Third one.']);
    // With nowhere to pause, a part is cut at the limit, and never between the halves of a character.
    const unbroken = parts_split('😀'.repeat(40), 31);
    assert.ok(unbroken.every((part) => part.length <= 31));
    assert.equal(parts_join(unbroken).replaceAll('\n\n', ''), '😀'.repeat(40));
    const long = 'A sentence of some words. '.repeat(3000).trim();
    const parts = parts_split(long);
    assert.equal(parts.length, 3);
    assert.ok(parts.every((part, index) => part.length <= SAY_CHARS_MOST && part.startsWith(`(${index + 1}/3) `) && part.endsWith('.')));
    assert.equal(parts_join(parts).replaceAll('\n\n', ' '), long);
    assert.throws(() => parts_split('anything', 20), RangeError);
});

import { LOOK_CHOICES, look_parse } from '../../app/web/spark-core.js';

test('a look that was never chosen is the page as it has always been', () => {
    const plain = { speakers: 'rule', space: 'normal', face: 'chart', size: 'normal' };
    for (const kept of [null, undefined, 'block', 7, [], {}]) {
        assert.deepEqual(look_parse(kept), plain);
    }
    assert.deepEqual(Object.keys(plain), LOOK_CHOICES.map((choice) => choice.key));
    for (const choice of LOOK_CHOICES) {
        assert.equal(plain[choice.key], choice.options[0].value, `${choice.key} defaults to its first option`);
    }
});

test('a kept look keeps each choice still offered and nothing else', () => {
    assert.deepEqual(
        look_parse({ speakers: 'block', space: 'roomy', face: 'plain', size: 'larger' }),
        { speakers: 'block', space: 'roomy', face: 'plain', size: 'larger' },
    );
    assert.deepEqual(
        look_parse({ speakers: 'neon', space: 3, face: 'plain', size: 'huge', extra: 'x', __proto__: { speakers: 'block' } }),
        { speakers: 'rule', space: 'normal', face: 'plain', size: 'normal' },
    );
});


import { status_format, status_parse } from '../../app/web/spark-core.js';

test('status_parse keeps what the server lists and drops what cannot be drawn', () => {
    const answer = {
        items: [
            { key: 'doorbell', label: 'doorbell', value: 'rang', tone: 'good', at: '2026-12-30T22:04:07Z' },
            { key: 'mailbox', label: 'mailbox', value: 'not cleared (IMAP4.error)', tone: 'bad', at: null },
            { key: 'later', label: 'executors', value: '2 attached', tone: 'glowing' },
            { key: 'nameless', value: 'no label' },
            { label: 'empty', value: '' },
            'not an item',
            null,
        ],
    };
    assert.deepEqual(status_parse(answer), [
        { key: 'doorbell', label: 'doorbell', value: 'rang', tone: 'good', at: Date.parse('2026-12-30T22:04:07Z') },
        { key: 'mailbox', label: 'mailbox', value: 'not cleared (IMAP4.error)', tone: 'bad', at: null },
        { key: 'later', label: 'executors', value: '2 attached', tone: 'plain', at: null },
    ]);
});

test('status_parse reads anything that is not a status as none', () => {
    for (const answer of [null, undefined, 'off', 7, [], {}, { items: 'many' }, { items: null }]) {
        assert.deepEqual(status_parse(answer), []);
    }
    assert.equal(status_parse({ items: [{ label: 'doorbell', value: 'rang', at: 'yesterday-ish' }] })[0].at, null);
});

test('status_format adds the age of an event and leaves a standing fact alone', () => {
    const rang = { key: 'doorbell', label: 'doorbell', value: 'rang', tone: /** @type {const} */ ('good'), at: 1_000_000 };
    assert.equal(status_format(rang, 1_000_000 + 20_000), 'rang just now');
    assert.equal(status_format(rang, 1_000_000 + 3 * 60_000), 'rang 3 min ago');
    assert.equal(status_format({ ...rang, value: 'off', at: null }, 5_000_000), 'off');
});

import { link_parse, media_classify } from '../../app/web/spark-core.js';

test('media_classify knows film and sound by their endings, whatever the case or the folder', () => {
    assert.equal(media_classify('preview/reel-v7.MP4'), 'video');
    assert.equal(media_classify('a.webm'), 'video');
    assert.equal(media_classify('audio/narration.mp3'), 'audio');
    assert.equal(media_classify('take.wav'), 'audio');
    for (const name of ['notes.md', 'film.mp4.html', 'mp4', 'folder.mp4/readme', 'reel.mkv', '']) {
        assert.equal(media_classify(name), 'none', name);
    }
});

test('link_parse takes an address on this server and its link route, and nothing else', () => {
    assert.equal(link_parse({ url: '/api/v1/links/aB3_-x/reel%20v7.mp4', expiresIn: 1800 }), '/api/v1/links/aB3_-x/reel%20v7.mp4');
    for (const url of [
        'https://elsewhere.example/api/v1/links/s/reel.mp4',
        '//elsewhere.example/api/v1/links/s/reel.mp4',
        '/api/v1/files/reel.mp4',
        '/api/v1/links/s/reel.mp4?download=1',
        '/api/v1/links/s/a/b.mp4',
        '/api/v1/links//reel.mp4',
        'javascript:alert(1)',
        '',
        7,
        null,
    ]) {
        assert.equal(link_parse({ url }), '', String(url));
    }
    assert.equal(link_parse(null), '');
    assert.equal(link_parse('a link'), '');
});
