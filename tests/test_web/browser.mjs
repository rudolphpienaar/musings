/**
 * @file Drive the web client in a real browser and report what happened, as JSON on standard output.
 *
 * Usage: node browser.mjs <browser> <profile dir> <origin> <service token>
 *
 * The browser is driven over the Chrome DevTools Protocol with Node's own
 * WebSocket, so the suite needs no browser-automation package.
 */

import { spawn } from 'node:child_process';
import { readFileSync } from 'node:fs';

const [browserPath, profile, origin, token] = process.argv.slice(2);
const API = `${origin}/api/v1`;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const child = spawn(
    browserPath,
    ['--headless=new', '--no-sandbox', '--disable-gpu', '--remote-debugging-port=0', `--user-data-dir=${profile}`, '--window-size=1280,800', 'about:blank'],
    { stdio: 'ignore' },
);
const problems = [];
const report = { problems };
let socket;

/** Call the server as its administrator. */
async function admin(path, body) {
    const answer = await fetch(API + path, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    if (!answer.ok) {
        throw new Error(`${path} answered ${answer.status}: ${await answer.text()}`);
    }
    return answer.json();
}

try {
    let port;
    // A loaded machine can take a long while to bring a browser up, so the wait is generous.
    for (let tries = 0; tries < 600 && port === undefined; tries++) {
        await sleep(100);
        try {
            port = readFileSync(`${profile}/DevToolsActivePort`, 'utf8').split('\n')[0];
        } catch {
            // Not written yet.
        }
    }
    let target;
    for (let tries = 0; tries < 300 && target === undefined; tries++) {
        try {
            target = (await (await fetch(`http://127.0.0.1:${port}/json`)).json()).find((each) => each.type === 'page');
        } catch {
            // Not listening yet.
        }
        if (target === undefined) {
            await sleep(100);
        }
    }
    if (target === undefined) {
        report.unstarted = true;
        throw new Error('the browser did not offer a page to drive');
    }
    socket = new WebSocket(target.webSocketDebuggerUrl);
    await new Promise((resolve, reject) => {
        socket.onopen = resolve;
        socket.onerror = reject;
    });
    let next = 0;
    const waiting = new Map();
    socket.onmessage = (event) => {
        const message = JSON.parse(event.data);
        if (message.id !== undefined && waiting.has(message.id)) {
            waiting.get(message.id)(message);
            waiting.delete(message.id);
        }
        if (message.method === 'Runtime.exceptionThrown') {
            problems.push(`exception: ${message.params.exceptionDetails.exception?.description ?? message.params.exceptionDetails.text}`);
        }
        if (message.method === 'Log.entryAdded' && message.params.entry.level === 'error') {
            problems.push(`${message.params.entry.text} ${message.params.entry.url ?? ''}`);
        }
    };
    const send = (method, params = {}) =>
        new Promise((resolve) => {
            const id = ++next;
            waiting.set(id, resolve);
            socket.send(JSON.stringify({ id, method, params }));
        });
    const js = async (expression) => {
        const answer = await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
        if (answer.result?.exceptionDetails) {
            throw new Error(answer.result.exceptionDetails.exception?.description ?? answer.result.exceptionDetails.text);
        }
        return answer.result?.result?.value;
    };
    const until = async (what, expression, seconds = 15) => {
        const end = Date.now() + seconds * 1000;
        while (Date.now() < end) {
            try {
                if (await js(expression)) {
                    return;
                }
            } catch {
                // The page is between two documents during a reload; look again.
            }
            await sleep(100);
        }
        throw new Error(`never happened: ${what}`);
    };
    const type = async (selector, text) => {
        await js(`document.querySelector(${JSON.stringify(selector)}).focus()`);
        await send('Input.insertText', { text });
    };
    const enter = async () => {
        await send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, text: '\r' });
        await send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
    };
    const click = (selector) => js(`document.querySelector(${JSON.stringify(selector)}).click()`);
    const texts = (selector) => js(`[...document.querySelectorAll(${JSON.stringify(selector)})].map((each) => each.textContent)`);

    await send('Runtime.enable');
    await send('Page.enable');
    await send('Log.enable');
    await send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 800, deviceScaleFactor: 1, mobile: false });
    await send('Page.navigate', { url: `${origin}/spark` });

    await until('the sign-in view', `document.getElementById('viewJoin') && !document.getElementById('viewJoin').hidden`);
    report.pillBeforeName = await js(`document.querySelectorAll('#joinActions .pill').length`);
    await type('#joinName', 'Not A Name');
    report.pillForBadName = await js(`document.querySelectorAll('#joinActions .pill').length`);
    await js(`(() => { const input = document.getElementById('joinName'); input.value = ''; input.dispatchEvent(new Event('input')); })()`);
    await type('#joinName', 'rudolph');
    await click('#joinActions .pill');
    await until('the code', `!document.getElementById('pairing').hidden`);
    report.command = await js(`document.getElementById('pairCommand').textContent`);
    report.waitingMark = await js(`document.getElementById('pairActivity').dataset.alive`);
    const code = report.command.split(' ')[2];

    await send('Page.reload');
    await until('the code again after a reload', `document.getElementById('pairCommand')?.textContent.includes(${JSON.stringify(code)})`);

    await admin('/pairing/approve', { user_code: code, agent: 'rudolph', scopes: ['messages:read', 'messages:post'] });
    await until('the room', `!document.getElementById('viewRoom').hidden && document.querySelectorAll('.line').length >= 1`);
    report.firstLines = await texts('.line-text');
    report.seats = await texts('.seat-name');
    report.currentSeat = await js(`document.querySelector('.seat[aria-current="page"] .seat-name').textContent`);
    report.whoami = await js(`document.getElementById('whoami').textContent`);
    report.unreadAtFirst = await texts('.seat-count');
    report.sendPillWhenEmpty = await js(`document.querySelectorAll('#sayActions .pill').length`);

    await type('#sayText', 'typed in the browser');
    report.sendPillWhenTyped = await js(`document.querySelectorAll('#sayActions .pill').length`);
    await enter();
    await until('the sent line confirmed', `[...document.querySelectorAll('.line:not([data-alive]) .line-text')].some((each) => each.textContent === 'typed in the browser')`);
    report.inputAfterSend = await js(`document.getElementById('sayText').value`);

    await admin('/rooms/main/messages', { author: 'muse', content: '[spark] @rudolph look at this' });
    await until('the line that names the reader', `document.querySelector('.line[data-mention="true"]') !== null`);
    report.mention = await js(`document.querySelector('.line[data-mention="true"] .line-text').textContent`);

    await admin('/rooms/sketches/messages', { author: 'muse', content: '[spark] a second sketch' });
    await until('an unread count on the other room', `document.querySelector('.seat-count') !== null`);
    report.unreadLater = await js(`[...document.querySelectorAll('.seat')].map((seat) => seat.querySelector('.seat-name').textContent + ':' + (seat.querySelector('.seat-count')?.textContent ?? '0'))`);
    report.title = await js('document.title');

    await js(`[...document.querySelectorAll('.seat')].find((seat) => seat.querySelector('.seat-name').textContent === 'sketches').click()`);
    await until('the other room on show', `document.getElementById('title').textContent === 'sketches'`);
    report.sketchLines = await texts('.line-text');
    report.newRule = await js(`document.querySelector('.new-rule') !== null`);
    await until('the count cleared', `document.querySelector('.seat-count') === null`);

    await type('#sayText', '/clear');
    await enter();
    await until('a refusal of the command', `document.querySelector('#bay .bay-note[data-tone="bad"]') !== null`);
    report.commandNotice = await js(`document.querySelector('#bay .bay-note').textContent`);
    report.plainPills = await texts('#deckPills .pill');
    report.plainBarred = await js(`[...document.querySelectorAll('#bay dt[data-barred="true"]')].map((each) => each.textContent)`);
    report.linesAreOnlySpeech = await js(`document.querySelectorAll('.line').length === document.querySelectorAll('.line-text').length && ![...document.querySelectorAll('.line-text')].some((each) => each.textContent.startsWith('/'))`);
    await js(`[...document.querySelectorAll('#deckPills .pill')].find((each) => each.textContent === '/who').click()`);
    report.whoOpen = await js(`document.querySelector('#bay .bay-title').textContent + ':' + document.querySelectorAll('#who .who-row').length`);
    await js(`[...document.querySelectorAll('#deckPills .pill')].find((each) => each.textContent === '/who').click()`);
    report.whoClosedByItsOwnPill = await js(`document.getElementById('bay').hidden`);

    await click('.seat[aria-current="page"]');
    report.gutterAway = await js(`document.getElementById('frame').dataset.gutter`);
    await click('#rail');
    report.gutterBack = await js(`document.getElementById('frame').dataset.gutter ?? 'shown'`);

    await send('Page.reload');
    await until('the room again after a reload, with no new pairing', `!document.getElementById('viewRoom').hidden && document.querySelectorAll('.line').length >= 1`);
    report.roomAfterReload = await js(`document.getElementById('title').textContent`);

    report.overflow = {};
    for (const [width, height] of [[1280, 800], [1024, 768], [882, 790], [412, 900]]) {
        await send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: width < 700 });
        await sleep(250);
        report.overflow[width] = await js('document.documentElement.scrollWidth - window.innerWidth');
    }
    report.phoneSeatShowsNumber = await js(`getComputedStyle(document.querySelector('.seat-number')).display !== 'none' && getComputedStyle(document.querySelector('.seat-name')).display === 'none'`);

    await js(`[...document.querySelectorAll('#footActions .pill')].at(-1).click()`);
    report.signOutAsks = await js(`document.querySelector('#footActions .question-text') !== null`);
    await click('#footActions .pill[data-role="act"]');
    await until('the sign-in view after signing out', `!document.getElementById('viewJoin').hidden`);
    report.grantKept = await js(`localStorage.getItem('musings.spark.grant')`);
    report.nameRemembered = await js(`document.getElementById('joinName').value`);

    // A second sign-in, this time asking to manage rooms as well.
    await send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 800, deviceScaleFactor: 1, mobile: false });
    const note = `(document.querySelector('#bay .bay-note')?.textContent ?? '')`;
    const said = `[...document.querySelectorAll('.line-text')].map((each) => each.textContent)`;
    const pillNamed = (scope, label) => `[...document.querySelectorAll(${JSON.stringify(scope + ' .pill')})].find((each) => each.textContent === ${JSON.stringify(label)})`;
    const command = async (text) => {
        await type('#sayText', text);
        await enter();
    };
    report.mayAtFirst = await js(`[...document.querySelectorAll('#joinMay .pill')].map((each) => each.textContent + ':' + each.getAttribute('aria-pressed'))`);
    await js(`${pillNamed('#joinMay', 'also manage rooms')}.click()`);
    await until('the pill that joins', `document.querySelector('#joinActions .pill') !== null`);
    await click('#joinActions .pill');
    await until('the second code', `!document.getElementById('pairing').hidden && document.getElementById('pairCommand').textContent.includes('--manage')`);
    report.manageCommand = await js(`document.getElementById('pairCommand').textContent`);
    await admin('/pairing/approve', { user_code: report.manageCommand.split(' ')[2], agent: 'rudolph', scopes: ['messages:read', 'messages:post', 'rooms:manage'] });
    await until('the room as a manager', `!document.getElementById('viewRoom').hidden && document.querySelectorAll('#deckPills .pill').length === 8`);
    report.managerPills = await texts('#deckPills .pill');
    report.openAtFirst = await js(`document.querySelector('#deckPills .pill[aria-expanded="true"]').textContent`);
    report.gutterHoldsOnlyRooms = await js(`document.querySelectorAll('#tower .pill').length === 0`);

    await js(`${pillNamed('#deckPills', '/room')}.click()`);
    await until('the form for a room', `document.querySelector('#bay input') !== null`);
    report.roomPillBeforeName = await js(`document.querySelectorAll('#bay .bay-actions .pill').length`);
    await type('#bay input', 'sketches');
    report.roomPillForKnown = await texts('#bay .bay-actions .pill');
    await js(`(() => { const input = document.querySelector('#bay input'); input.value = ''; input.dispatchEvent(new Event('input')); })()`);
    await type('#bay input', 'drafts');
    report.roomPillForNew = await js(`[...document.querySelectorAll('#bay .bay-actions .pill')].map((each) => each.textContent + ':' + (each.dataset.role ?? ''))`);
    await enter();
    await until('the new room on show', `document.getElementById('title').textContent === 'drafts' && ${note} === 'Made the room drafts.'`);
    report.seatsWithNew = await texts('.seat-name');

    await command('a line worth keeping');
    await until('the line confirmed', `${said}.includes('a line worth keeping') && document.querySelector('.line[data-alive]') === null`);
    await command('/save keep');
    await until('the save reported', `${note} === 'Saved 1 messages as keep.' && document.querySelectorAll('#bay .bay-row').length === 1`);

    await js(`${pillNamed('#deckPills', '/clear')}.click()`);
    await until('the question before clearing', `document.querySelector('#bay .pill[data-role="act"]') !== null`);
    report.clearQuestion = await js(`document.querySelector('#bay .bay-text').textContent`);
    await js(`[...document.querySelectorAll('#bay .pill')].at(-1).click()`);
    report.keptAfterCancel = await js(`document.querySelector('#bay .bay-title').textContent === '/who' && ${said}.includes('a line worth keeping')`);
    await command('/clear');
    await until('the question again', `document.querySelector('#bay .pill[data-role="act"]') !== null`);
    report.typedClearAsksFirst = await js(`${said}.includes('a line worth keeping')`);
    await click('#bay .pill[data-role="act"]');
    await until('the room emptied', `${said}.length === 0 && ${note}.startsWith('Cleared 1 messages; archived as ')`);
    await until('both copies listed', `document.querySelectorAll('#bay .bay-row').length === 2`);
    report.copyNames = await texts('#bay .bay-name');

    await send('Emulation.setDeviceMetricsOverride', { width: 412, height: 900, deviceScaleFactor: 1, mobile: true });
    await sleep(250);
    report.overflowWithCopies = await js('document.documentElement.scrollWidth - window.innerWidth');
    report.panelShownOnPhone = await js(`getComputedStyle(document.getElementById('side')).display !== 'none'`);
    await send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 800, deviceScaleFactor: 1, mobile: false });
    await js(`[...document.querySelectorAll('#bay .bay-row')].find((row) => row.querySelector('.bay-name').textContent === 'keep').querySelector('.pill').click()`);
    await until('the question before restoring', `document.querySelector('#bay .pill[data-role="act"]') !== null`);
    report.restoreQuestion = await js(`document.querySelector('#bay .bay-text').textContent`);
    await click('#bay .pill[data-role="act"]');
    await until('the copy restored', `${said}.includes('a line worth keeping') && ${note}.startsWith('Restored 1 messages from keep')`);

    await command('/timer 300s "keep going"');
    await until('the timer set', `${note} === 'The timer is set.'`);
    report.timerSet = await js(`document.querySelector('#bay .bay-text').textContent`);
    await command('/timer 5 too soon');
    await until('a wait too short refused', `${note}.startsWith('The wait is 60 seconds')`);
    await command('/timer off');
    await until('the timer off', `${note} === 'The timer is off.'`);
    report.timerOff = await js(`document.querySelector('#bay .bay-text').textContent`);

    await command('/room main');
    await until('main again', `document.getElementById('title').textContent === 'main'`);
    await js(`${pillNamed('#deckPills', '/timer')}.click()`);
    await until('the timer form', `document.querySelectorAll('#bay input').length === 2`);
    report.timerPillBeforeText = await js(`document.querySelectorAll('#bay .pill[data-role="act"]').length`);
    await js(`(() => { const input = document.querySelector('#bay .bay-seconds'); input.value = '90'; input.dispatchEvent(new Event('input')); })()`);
    await type('#bay input:not(.bay-seconds)', 'still there?');
    await click('#bay .pill[data-role="act"]');
    await until('the timer set from the form', `${note} === 'The timer is set.'`);

    await command('/nonsense');
    await until('an unknown command refused', `${note} === 'There is no command /nonsense.'`);
    await command('/help');
    await until('help with nothing to say about it', `document.querySelector('#bay .bay-title').textContent === '/help' && ${note} === ''`);
    report.managerBarred = await js(`document.querySelectorAll('#bay dt[data-barred="true"]').length`);
    report.helpLists = await js(`document.querySelectorAll('#bay dt').length`);
} catch (error) {
    problems.push(String(error?.stack ?? error));
} finally {
    socket?.close();
    child.kill();
}
console.log(JSON.stringify(report));
