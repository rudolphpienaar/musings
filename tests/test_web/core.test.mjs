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
