/**
 * @file Tests for the web client's logic, run by Node's own test runner.
 */

import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
    NICK_HUES,
    STALE_AFTER_MS,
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
    assert.deepEqual(pills_choose(false).map((each) => each.name), ['who', 'rooms', 'room', 'topic', 'timer', 'help']);
    assert.deepEqual(
        pills_choose(true).map((each) => each.name),
        ['who', 'rooms', 'room', 'save', 'history', 'clear', 'topic', 'timer', 'help'],
    );
    assert.deepEqual(pills_choose(false, true).map((each) => each.name), ['who', 'rooms', 'room', 'topic', 'timer', 'files', 'help']);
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

import { bytes_format, crumbs_build, filePath_encode, file_classify, path_clean, scope_checkReadsFiles, IMAGE_VIEW_BYTES, TEXT_VIEW_BYTES } from '../../app/web/spark-core.js';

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
