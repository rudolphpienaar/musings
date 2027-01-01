/**
 * @file Drive the web client in a real browser and report what happened, as JSON on standard output.
 *
 * Usage: node browser.mjs <browser> <profile dir> <origin> <service token>
 *
 * The browser is driven over the Chrome DevTools Protocol with Node's own
 * WebSocket, so the suite needs no browser-automation package.
 */

import { spawn } from 'node:child_process';
import { existsSync, mkdirSync, statSync } from 'node:fs';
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

/**
 * Ask the server something as its administrator and give back only how it answered.
 *
 * @param {string} path - The route, under the API.
 * @param {unknown} body - The JSON to send.
 * @returns {Promise<number>} The status of the answer.
 */
async function adminStatus(path, body) {
    const answer = await fetch(API + path, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    return answer.status;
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
        const logged = message.method === 'Log.entryAdded' ? message.params.entry : null;
        if (logged?.level === 'error' && logged.text.includes('status of 404') && (logged.url ?? '').includes('/api/v1/files/')) {
            // The journey asks for two files it must be refused; the browser logs each refusal.
            report.refusedFiles = [...(report.refusedFiles ?? []), logged.url.split('/api/v1/files/')[1]];
        } else if (logged?.level === 'error' && logged.text.includes('status of 400') && (logged.url ?? '').endsWith('/api/v1/oauth/token')) {
            // "Not approved yet" is a 400 by RFC 8628, and a page that is looked at asks at once.
            report.askedBeforeApproval = (report.askedBeforeApproval ?? 0) + 1;
        } else if (message.method === 'Log.entryAdded' && message.params.entry.level === 'error') {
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
    await until('the version of the server shown', `/  v\\d+\\.\\d+\\.\\d+$/.test(document.getElementById('serverName').textContent)`);
    report.serverShown = await js(`document.getElementById('serverName').textContent`);
    report.ownerStyled = await js(`getComputedStyle(document.body).backgroundColor`);
    report.currentSeat = await js(`document.querySelector('.seat[aria-current="page"] .seat-name').textContent`);
    report.whoami = await js(`document.getElementById('whoami').textContent`);
    await until('the status of the server at the foot', `document.querySelectorAll('#footStatus .readout').length === 2`);
    report.status = await js(`[...document.querySelectorAll('#footStatus .readout')].map((readout) => [readout.children[0].textContent, readout.children[1].textContent, readout.dataset.tone, getComputedStyle(readout.children[1]).color])`);
    report.statusBesideSignOut = await js(`(() => {
        const bar = document.getElementById('footStatus').getBoundingClientRect();
        const actions = document.getElementById('footActions').getBoundingClientRect();
        return bar.right <= actions.left && bar.top < actions.bottom && actions.top < bar.bottom;
    })()`);
    report.unreadAtFirst = await texts('.seat-count');

    // The room is one page, and its commands are folded behind its title until asked for.
    const shown = (id) => `getComputedStyle(document.getElementById('${id}')).display !== 'none'`;
    const folded = `({ controls: document.getElementById('page').dataset.controls, expanded: document.getElementById('pageFold').getAttribute('aria-expanded'), pills: ${shown('deckPills')}, answer: ${shown('side')} })`;
    report.foldedAtRest = await js(folded);
    report.plainEdgeInShortRoom = await js(`document.getElementById('page').dataset.scale === undefined`);
    await click('#pageFold');
    report.foldedOut = await js(folded);
    report.keptOut = await js(`localStorage.getItem('musings.spark.controls')`);
    // A fold swings shut before it is gone: it is still in the page for a moment, and then it is not. The
    // swing is slowed while it is looked at, so a slow machine cannot miss it.
    const pace = (seconds) => js(`document.documentElement.style${seconds === null ? `.removeProperty('--look-t')` : `.setProperty('--look-t', '${seconds}s')`}`);
    await pace(3);
    await click('#pageFold');
    report.rowSwingsShut = await js(shown('deckPills'));
    await pace(null);
    await until('the row and the panel swung shut', `!(${shown('deckPills')}) && !(${shown('side')})`);
    report.foldedAway = await js(folded);
    report.keptAway = await js(`localStorage.getItem('musings.spark.controls')`);
    // A label is a word with a capital first letter; a command and a name keep the case they were written in.
    report.labelCase = await js(`getComputedStyle(document.querySelector('#footActions .pill .chrome'), '::first-letter').textTransform`);
    report.commandCase = await js(`getComputedStyle(document.querySelector('#deckPills .pill .chrome'), '::first-letter').textTransform`);
    report.pillShape = await js(`getComputedStyle(document.querySelector('#footActions .pill')).clipPath.startsWith('polygon')`);
    report.pageOutline = await js(`getComputedStyle(document.getElementById('page')).borderTopWidth`);
    // What a command answered is folded behind the page's bottom right corner: the commands choose what it
    // holds, and the corner folds it away and brings back what it last held.
    const ear = `({ command: document.getElementById('bay').dataset.command, hidden: document.getElementById('bay').hidden, expanded: document.getElementById('sideEar').getAttribute('aria-expanded'), controls: document.getElementById('page').dataset.controls, shown: getComputedStyle(document.getElementById('side')).display !== 'none' })`;
    report.earAtRest = await js(`document.getElementById('sideEar').getAttribute('aria-expanded')`);
    await click('#sideEar');
    report.earOpens = await js(ear);
    report.panelUnfolds = await js(`getComputedStyle(document.getElementById('side')).transitionProperty`);
    await js(`[...document.querySelectorAll('#deckPills .pill')].find((each) => each.textContent === '/look').click()`);
    // The panel is emptied at once, and a picture of what it held swings shut with it.
    await pace(3);
    await click('#sideEar');
    report.ghostWhileShutting = await js(`(() => { const ghost = document.querySelector('#side .bay-ghost'); return ghost === null ? null : { title: ghost.querySelector('.bay-title').textContent, inert: ghost.inert, shown: getComputedStyle(document.getElementById('side')).display !== 'none' }; })()`);
    await pace(null);
    await until('the panel swung shut', `!(${shown('side')}) && document.querySelector('#side .bay-ghost') === null`);
    report.earCloses = await js(ear);
    await click('#sideEar');
    report.earBringsBack = await js(ear);
    report.earClearOfLines = await js(`(() => { const corner = document.getElementById('sideEar').getBoundingClientRect(); const lines = document.getElementById('lines').getBoundingClientRect(); return corner.right - 18 >= lines.right; })()`);
    await click('#sideEar');
    await click('#pageFold');
    // What a command brought out is not what the reader chose: the choice kept is still the last press on the title.
    report.keptAfterCommand = await js(`localStorage.getItem('musings.spark.controls')`);
    // Leave the page as it was found, with who is here as the open command.
    await js(`[...document.querySelectorAll('#deckPills .pill')].find((each) => each.textContent === '/who').click()`);
    report.sendPillWhenEmpty = await js(`document.querySelectorAll('#sayActions .pill').length`);

    await type('#sayText', 'typed in the browser');
    report.sendPillWhenTyped = await js(`document.querySelectorAll('#sayActions .pill').length`);
    await enter();
    await until('the sent line confirmed', `[...document.querySelectorAll('.line:not([data-alive]) .line-text')].some((each) => each.textContent === 'typed in the browser')`);
    report.inputAfterSend = await js(`document.getElementById('sayText').value`);

    // The field is a text area: Shift+Enter starts a new line and the field grows; Enter sends the lot.
    report.sayIsTextArea = await js(`document.getElementById('sayText').tagName`);
    const sayHeight = `document.getElementById('sayText').getBoundingClientRect().height`;
    report.heightEmpty = await js(sayHeight);
    await type('#sayText', 'first of two');
    await send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, text: '\r', modifiers: 8 });
    await send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, modifiers: 8 });
    await type('#sayText', 'second of two');
    report.twoLinesTyped = await js(`document.getElementById('sayText').value`);
    report.heightTwoLines = await js(sayHeight);
    await enter();
    await until('the two-line message confirmed', `[...document.querySelectorAll('.line:not([data-alive]) .line-text')].some((each) => each.textContent === 'first of two\\nsecond of two')`);
    report.heightAfterSend = await js(sayHeight);

    // A long text is neither cut by the field nor sent in silence: its length is shown, and past the most a line
    // holds the page offers to send it in parts. Enter alone does not; the press does, and the parts arrive in order.
    const fill = (count) => js(`(() => { const input = document.getElementById('sayText'); input.value = 'long '.repeat(${count}).trim(); input.dispatchEvent(new Event('input', { bubbles: true })); return input.value.length; })()`);
    report.fieldCutsNothing = await js(`document.getElementById('sayText').maxLength`);
    const tooLong = await fill(6401);
    report.tooLong = { kept: tooLong, pills: await texts('#sayActions .pill'), note: await js(`document.querySelector('#sayActions .say-length')?.textContent ?? ''`) };
    await enter();
    await sleep(300);
    report.tooLongStaysOnEnter = await js(`document.getElementById('sayText').value.length`);
    await js(`document.querySelector('#sayActions .pill').click()`);
    await until('both parts confirmed', `[...document.querySelectorAll('.line:not([data-alive]) .line-text')].filter((each) => /^\\(\\d\\/2\\) /.test(each.textContent)).length === 2`);
    report.inputAfterParts = await js(`document.getElementById('sayText').value`);
    const long = await fill(1000);
    report.longLine = { length: long, pills: await js(`document.querySelectorAll('#sayActions .pill').length`), note: await js(`document.querySelector('#sayActions .say-length')?.textContent ?? ''`) };
    await enter();
    await until('the long line confirmed whole', `[...document.querySelectorAll('.line:not([data-alive]) .line-text')].some((each) => each.textContent.length === ${long})`);
    report.noteGoneAfterSend = await js(`document.querySelector('#sayActions .say-length') === null`);

    await admin('/rooms/main/messages', { author: 'muse', content: '[spark] @rudolph look at this' });
    await until('the line that names the reader', `document.querySelector('.line[data-mention="true"]') !== null`);
    report.mention = await js(`document.querySelector('.line[data-mention="true"] .line-text').textContent`);

    // A speaker's run is one block; each speaker has a color of its own, and a name called out takes that speaker's.
    await admin('/rooms/main/messages', { author: 'muse', content: '[spark] and a second from muse' });
    await admin('/rooms/main/messages', { author: 'dot', content: '[spark] thanks @muse. and @nobody, and @all' });
    await until('the line from dot', `[...document.querySelectorAll('.line')].some((each) => each.dataset.author === 'dot')`);
    report.blocks = await js(`(() => {
        const rows = [...document.querySelectorAll('.line:not([data-alive])')].slice(-3);
        const shade = (element) => getComputedStyle(element).color;
        const called = [...rows[2].querySelectorAll('.called')];
        return {
            authors: rows.map((row) => row.dataset.author),
            runs: rows.map((row) => row.dataset.run),
            nameShown: rows.map((row) => getComputedStyle(row.querySelector('.line-nick')).visibility),
            gapAbove: rows.map((row) => getComputedStyle(row).marginTop !== '0px'),
            edgeIsNameShade: rows.map((row) => getComputedStyle(row.querySelector('.line-text')).boxShadow.startsWith(shade(row.querySelector('.line-nick')))),
            speakersDiffer: shade(rows[0].querySelector('.line-nick')) !== shade(rows[2].querySelector('.line-nick')),
            called: called.map((each) => each.textContent),
            calledIsMuseShade: called.length === 1 && shade(called[0]) === shade(rows[0].querySelector('.line-nick')),
            text: rows[2].querySelector('.line-text').textContent,
            kept: JSON.parse(localStorage.getItem('musings.spark.hues')),
        };
    })()`);

    await admin('/rooms/main/messages', { author: 'claude-musings', content: '[spark] a long name on one line' });
    await until('the line from the long name', `[...document.querySelectorAll('.line')].some((each) => each.dataset.author === 'claude-musings')`);
    report.longName = await js(`(() => {
        const tall = (author) => [...document.querySelectorAll('.line')].find((each) => each.dataset.author === author).querySelector('.line-nick').getBoundingClientRect().height;
        return { sameHeight: tall('claude-musings') === tall('dot'), width: document.getElementById('lines').style.getPropertyValue('--nick-width') };
    })()`);

    // The list of who is here stands open from the start. The reader's last line in this room was answered by muse and
    // by dot; in a room where the reader said nothing, nobody is awaited.
    await until('the list of who is here', `document.querySelectorAll('#who .who-row').length >= 3`);
    report.whoAnswers = await js(`[...document.querySelectorAll('#who .who-row')].map((row) => row.querySelector('.who-name').textContent + ':' + (row.querySelector('.who-answer')?.dataset.state ?? '-') + ':' + (row.querySelector('.who-answer')?.textContent ?? ''))`);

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
    report.whoAnswersElsewhere = await js(`[...document.querySelectorAll('#who .who-row')].map((row) => row.querySelector('.who-name').textContent + ':' + (row.querySelector('.who-answer')?.dataset.state ?? '-') + ':' + (row.querySelector('.who-answer')?.textContent ?? ''))`);
    await js(`[...document.querySelectorAll('#deckPills .pill')].find((each) => each.textContent === '/who').click()`);
    report.whoClosedByItsOwnPill = await js(`document.getElementById('bay').hidden`);

    await click('.seat[aria-current="page"]');
    report.gutterAway = await js(`document.getElementById('frame').dataset.gutter`);
    await click('#rail');
    report.gutterBack = await js(`document.getElementById('frame').dataset.gutter ?? 'shown'`);

    // The look is the reader's own. Nothing changes until a choice is pressed, each press shows at once, and the
    // choice is kept for the next visit. A tinted block is a wash of the speaker's own hue under words left bright.
    const lookOption = (choice, label) =>
        `[...document.querySelectorAll('#bay .look-choice[data-choice="${choice}"] .pill')].find((each) => each.textContent === ${JSON.stringify(label)})`;
    const lookShown = `(() => {
        const rows = [...document.querySelectorAll('.line:not([data-alive])')];
        const lead = (author) => rows.find((row) => row.dataset.author === author && row.dataset.run === 'leads');
        const root = document.documentElement;
        return {
            set: [root.dataset.lookSpeakers, root.dataset.lookSpace, root.dataset.lookFace, root.dataset.lookSize],
            pressed: [...document.querySelectorAll('#bay .look-choice .pill[aria-pressed="true"]')].map((each) => each.textContent),
            wash: getComputedStyle(lead('muse')).backgroundColor,
            washOther: getComputedStyle(lead('dot')).backgroundColor,
            words: getComputedStyle(lead('muse').querySelector('.line-text')).color,
            gap: getComputedStyle(lead('dot')).marginTop,
            face: getComputedStyle(lead('muse').querySelector('.line-text')).fontFamily.split(',')[0].replaceAll(/['"]/g, ''),
            size: getComputedStyle(document.body).fontSize,
            kept: localStorage.getItem('musings.spark.look'),
        };
    })()`;
    const lookRoom = await js(`document.getElementById('title').textContent`);
    await admin(`/rooms/${lookRoom}/messages`, { author: 'muse', content: '[spark] a line to look at' });
    await admin(`/rooms/${lookRoom}/messages`, { author: 'dot', content: '[spark] and one from another speaker' });
    await until('two speakers to look at', `['muse', 'dot'].every((author) => [...document.querySelectorAll('.line')].some((row) => row.dataset.author === author && row.dataset.run === 'leads'))`);
    await js(`[...document.querySelectorAll('#deckPills .pill')].find((each) => each.textContent === '/look').click()`);
    await until('the choices of look', `document.querySelectorAll('#bay .look-choice').length === 4`);
    report.lookAtFirst = await js(lookShown);
    for (const [choice, label] of [['speakers', 'tinted block'], ['space', 'roomy'], ['face', 'plain'], ['size', 'large']]) {
        await js(`${lookOption(choice, label)}.click()`);
    }
    await js('document.fonts.ready.then(() => true)');
    report.lookChosen = await js(lookShown);
    report.lookFaceLoaded = await js(`document.fonts.check('15px Roboto')`);

    await send('Page.reload');
    await until('the room again after a reload, with no new pairing', `!document.getElementById('viewRoom').hidden && document.querySelectorAll('.line').length >= 1`);
    report.roomAfterReload = await js(`document.getElementById('title').textContent`);
    report.lookAfterReload = await js(`(${lookShown}).set`);
    // The size goes back to normal, so that what follows measures the page everyone starts with; the rest stays on,
    // and the widths below are measured with a tinted, roomy, plain room.
    await js(`[...document.querySelectorAll('#deckPills .pill')].find((each) => each.textContent === '/look').click()`);
    await until('the choices of look again', `document.querySelectorAll('#bay .look-choice').length === 4`);
    await js(`${lookOption('size', 'normal')}.click()`);
    report.lookSizeBack = await js(`getComputedStyle(document.body).fontSize`);

    report.overflow = {};
    for (const [width, height] of [[1280, 800], [1024, 768], [882, 790], [412, 900]]) {
        await send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: width < 700 });
        await sleep(250);
        report.overflow[width] = await js('document.documentElement.scrollWidth - window.innerWidth');
    }
    report.phoneSeatShowsNumber = await js(`getComputedStyle(document.querySelector('.seat-number')).display !== 'none' && getComputedStyle(document.querySelector('.seat-name')).display === 'none'`);

    await js(`[...document.querySelectorAll('#footActions .pill')].at(-1).click()`);
    report.signOutAsks = await js(`document.querySelector('#footActions .question-text') !== null`);
    report.statusWhileAsked = await js(`getComputedStyle(document.getElementById('footStatus')).display`);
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
    await js(`${pillNamed('#joinMay', 'manage rooms')}.click()`);
    await js(`${pillNamed('#joinMay', 'browse files')}.click()`);
    report.mayOnceSet = await js(`[...document.querySelectorAll('#joinMay .pill')].map((each) => each.textContent + ':' + each.getAttribute('aria-pressed'))`);
    await until('the pill that joins', `document.querySelector('#joinActions .pill') !== null`);
    // A page that is not on show has its timers stopped by the browser. Stop them here, so that the only
    // thing that can carry the page on after the approval is its being looked at again.
    await js(`window.timeoutKept = window.setTimeout; window.setTimeout = () => 0; true`);
    await click('#joinActions .pill');
    await until('the second code', `!document.getElementById('pairing').hidden && document.getElementById('pairCommand').textContent.includes('--manage')`);
    report.manageCommand = await js(`document.getElementById('pairCommand').textContent`);
    await admin('/pairing/approve', { user_code: report.manageCommand.split(' ')[2], agent: 'rudolph', scopes: ['messages:read', 'messages:post', 'rooms:manage', 'files:read'] });
    await sleep(1200);
    report.stalledWhileUnseen = await js(`!document.getElementById('pairing').hidden`);
    await js(`window.setTimeout = window.timeoutKept; document.dispatchEvent(new Event('visibilitychange')); true`);
    await until('the room as a manager', `!document.getElementById('viewRoom').hidden && document.querySelectorAll('#deckPills .pill').length === 11`);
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

    // A topic stands under the room's name, is said in the room, and is what a timer with no line speaks of.
    report.topicHiddenBefore = await js(`document.getElementById('topic').hidden`);
    await command('/topic plan the   harbor demo');
    await until('the topic set', `${note} === 'The topic is set.'`);
    report.topicShown = await js(`document.getElementById('topic').hidden ? '' : document.getElementById('topic').textContent`);
    await until('the topic said in the room', `${said}.includes('rudolph set the topic: plan the harbor demo')`);
    await command('/timer 120');
    await until('the timer of the topic set', `${note} === 'The timer is set.'`);
    report.timerOfTopic = await js(`document.querySelector('#bay .bay-text').textContent`);
    await command('/timer off');
    await until('the timer of the topic off', `${note} === 'The timer is off.'`);
    await js(`${pillNamed('#deckPills', '/topic')}.click()`);
    await until('the topic form', `document.querySelector('#bay textarea') !== null`);
    report.topicFormValue = await js(`document.querySelector('#bay textarea').value`);
    report.topicFormPills = await js(`[...document.querySelectorAll('#bay .bay-actions .pill')].map((each) => each.textContent)`);
    await command('/topic off');
    await until('the topic cleared', `${note} === 'The topic is cleared.'`);
    report.topicHiddenAfter = await js(`document.getElementById('topic').hidden`);
    await command('/timer 120');
    await until('a timer with nothing to say refused', `${note}.startsWith('Give the line to say')`);

    await command('/room main');
    await until('main again', `document.getElementById('title').textContent === 'main'`);
    await js(`${pillNamed('#deckPills', '/timer')}.click()`);
    await until('the timer form', `document.querySelectorAll('#bay input').length === 2`);
    report.timerPillBeforeText = await js(`document.querySelectorAll('#bay .pill[data-role="act"]').length`);
    // The page draws this form again when it learns the room's topic has changed, and the topic was changed a
    // moment ago; a form drawn again is empty. So it is filled and pressed until a press lands on a filled one.
    for (let tries = 0; tries < 5; tries++) {
        await until('the timer form, again if it was drawn again', `document.querySelectorAll('#bay input').length === 2`);
        await js(`(() => { const input = document.querySelector('#bay .bay-seconds'); input.value = '90'; input.dispatchEvent(new Event('input')); })()`);
        await js(`(() => { const input = document.querySelector('#bay input:not(.bay-seconds)'); input.value = ''; input.dispatchEvent(new Event('input')); })()`);
        await type('#bay input:not(.bay-seconds)', 'still there?');
        const pressed = await js(`(() => { const pill = document.querySelector('#bay .pill[data-role="act"]'); const filled = document.querySelector('#bay .bay-seconds')?.value === '90' && document.querySelector('#bay input:not(.bay-seconds)')?.value === 'still there?'; if (pill === null || !filled) { return false; } pill.click(); return true; })()`);
        if (pressed) {
            break;
        }
    }
    await until('the timer set from the form', `${note} === 'The timer is set.'`);

    await command('/nonsense');
    await until('an unknown command refused', `${note} === 'There is no command /nonsense.'`);
    await command('/help');
    await until('help with nothing to say about it', `document.querySelector('#bay .bay-title').textContent === '/help' && ${note} === ''`);
    report.managerBarred = await js(`document.querySelectorAll('#bay dt[data-barred="true"]').length`);
    report.helpLists = await js(`document.querySelectorAll('#bay dt').length`);

    // The files agents saved: a tree and a selection, in the middle of the page.
    const tree = `[...document.querySelectorAll('#viewer .tree-row')].map((row) => row.dataset.path)`;
    const treePress = (path, what) => js(`document.querySelector('#viewer .tree-row[data-path=${JSON.stringify(path)}] ${what}').click()`);
    const paneRows = `[...document.querySelectorAll('#viewer .pane-row')].map((row) => row.querySelector('.tree-name').textContent)`;
    const current = `(document.querySelector('#viewer .tree-row[aria-current="true"]')?.dataset.path ?? null)`;
    const viewing = `document.getElementById('roomMain').dataset.viewing === 'true'`;
    await js(`${pillNamed('#deckPills', '/files')}.click()`);
    await until('the top of the tree', `${tree}.includes('harbor')`);
    report.treeAtTop = await js(tree);
    report.paneAtTop = await js(paneRows);
    report.linesHiddenWhileBrowsing = await js(`${viewing} && getComputedStyle(document.getElementById('fieldWrap')).display === 'none' && !document.getElementById('say').hidden`);
    report.filesPillIsOpen = await js(`${pillNamed('#deckPills', '/files')}.getAttribute('aria-expanded')`);

    await treePress('harbor', '.tree-twist');
    await until('the branch open', `${tree}.includes('harbor/storyboard.md')`);
    report.treeWithBranch = await js(tree);
    report.twistOpensWithoutSelecting = await js(`${current} === '' && ${paneRows}.includes('harbor/')`);
    await treePress('harbor', '.tree-twist');
    report.treeBranchShut = await js(`!${tree}.includes('harbor/storyboard.md')`);

    await treePress('harbor', '.tree-name');
    await until('the folder selected and listed', `${current} === 'harbor' && ${paneRows}.includes('storyboard.md')`);
    report.paneOfFolder = await js(paneRows);
    report.paneSavers = await js(`[...document.querySelectorAll('#viewer .pane-row')].map((row) => row.querySelector('.pane-saver').textContent)`);
    report.trail = await js(`document.querySelector('#viewer .bay-trail').textContent`);
    await js(`[...document.querySelectorAll('#viewer .pane-row')].find((row) => row.querySelector('.tree-name').textContent === 'storyboard.md').querySelector('.tree-name').click()`);
    await until('the document laid out', `document.querySelector('#viewer .viewer-doc img')?.complete === true`);
    const docTexts = (what) => `[...document.querySelectorAll('#viewer .viewer-doc ${what}')].map((each) => each.textContent.trim())`;
    report.docLaidOut = await js(`({
        heading: document.querySelector('#viewer .viewer-doc h1').textContent,
        bold: ${docTexts('strong, b')},
        cells: ${docTexts('th, td')},
        links: [...document.querySelectorAll('#viewer .viewer-doc a')].map((each) => [each.getAttribute('href'), each.target, each.rel]),
        pictures: [...document.querySelectorAll('#viewer .viewer-doc img')].map((each) => [each.src.slice(0, 5), each.alt, each.naturalWidth]),
        notLoaded: ${docTexts('.doc-missing')},
        textOfBadLink: document.querySelector('#viewer .viewer-doc').textContent.includes('bad'),
    })`);
    await click('#viewer .doc-turn');
    await until('the text on show', `document.querySelector('#viewer .viewer-text') !== null`);
    report.textShown = await js(`document.querySelector('#viewer .viewer-text').textContent`);
    report.fileIsCurrentInTree = await js(current);
    await click('#viewer .doc-turn');
    report.sourceTurnsBack = await js(`document.querySelector('#viewer .viewer-doc') !== null && document.querySelector('#viewer .viewer-text') === null`);
    await command('/files harbor/notes.adoc');
    await until('the AsciiDoc laid out', `document.querySelector('#viewer .viewer-doc[data-markup="asciidoc"] h1') !== null`);
    report.adocLaidOut = await js(`({
        heading: document.querySelector('#viewer .viewer-doc h1').textContent,
        bold: ${docTexts('strong, b')},
        cells: ${docTexts('th, td')},
        markup: document.querySelector('#viewer .viewer-doc').dataset.markup,
        clean: document.querySelector('#viewer .viewer-doc img') === null,
    })`);
    report.markupIsNotRun = await js(`document.querySelector('#viewer script') === null && document.querySelector('#viewer [onerror]') === null && window.planted === undefined`);
    await send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
    await send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
    report.escapeGoesBack = await js(`!(${viewing}) && document.getElementById('viewer').hidden && getComputedStyle(document.getElementById('fieldWrap')).display !== 'none' && ${pillNamed('#deckPills', '/files')}.getAttribute('aria-expanded') === 'false'`);

    await command('/files harbor/out/scene 1.png');
    await until('the picture on show', `document.querySelector('#viewer img')?.complete && document.querySelector('#viewer img').naturalWidth === 2`);
    report.pictureFrom = await js(`document.querySelector('#viewer img').src.slice(0, 5)`);
    await until('the tree opened down to the picture', `${current} === 'harbor/out/scene 1.png'`);
    report.trailToPicture = await js(`document.querySelector('#viewer .bay-trail').textContent`);
    await treePress('harbor/out/pack.zip', '.tree-name');
    await until('an archive is offered and not shown', `document.querySelector('#viewer .files-pane .bay-text')?.textContent.includes('has not been fetched')`);
    report.archiveMeta = await js(`document.querySelector('#viewer .viewer-meta').textContent`);

    // A film is played by the browser's own player through a link, and is not fetched by the page.
    const film = `document.querySelector('#viewer video.viewer-video')`;
    await treePress('harbor/out/clip.webm', '.tree-name');
    await until('a film ready to play', `${film}?.readyState >= 1 && ${film}.videoWidth === 32`);
    report.filmSource = await js(`new URL(${film}.src).pathname.replace(/links\\/[A-Za-z0-9_-]+\\//, 'links/SECRET/')`);
    report.filmSeconds = await js(`Math.round(${film}.duration)`);
    await js(`(() => { ${film}.muted = true; return ${film}.play().then(() => true); })()`);
    await until('the film playing', `${film}.currentTime > 0.2`);
    await js(`${film}.pause()`);
    // The tree is drawn again by a press; the player must be the same one, not a new one starting over.
    await js(`${film}.dataset.mark = 'kept'`);
    await treePress('harbor/out', '.tree-twist');
    await treePress('harbor/out', '.tree-twist');
    await until('the tree drawn again with the film still chosen', `${film} !== null && ${current} === 'harbor/out/clip.webm'`);
    report.filmKept = await js(`${film}.dataset.mark === 'kept' && ${film}.currentTime > 0.2`);

    // A download is the browser's own: the page hands it a link and fetches nothing itself.
    const downloads = `${profile}-downloads`;
    mkdirSync(downloads, { recursive: true });
    await send('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: downloads });
    await js(`[...document.querySelectorAll('#viewer .viewer-head .pill')].find((each) => each.textContent === 'download').click()`);
    await until('the download handed to the browser', `document.querySelector('#viewer .need').textContent.startsWith('Handed to the browser')`);
    for (let tries = 0; tries < 100 && !existsSync(`${downloads}/clip.webm`); tries++) {
        await sleep(100);
    }
    report.downloadedBytes = existsSync(`${downloads}/clip.webm`) ? statSync(`${downloads}/clip.webm`).size : -1;

    // A file named as a film that is not one: the player says so, and how to go on.
    await treePress('harbor/out/take3.mp4', '.tree-name');
    await until('a film that cannot be played says so', `document.querySelector('#viewer .viewer-player .bay-note')?.hidden === false`);
    report.filmBroken = await js(`document.querySelector('#viewer .viewer-player .bay-note').textContent`);
    report.filmMeta = await js(`document.querySelector('#viewer .viewer-meta').textContent`);
    await send('Emulation.setDeviceMetricsOverride', { width: 412, height: 900, deviceScaleFactor: 1, mobile: true });
    await sleep(250);
    report.overflowWithFile = await js('document.documentElement.scrollWidth - window.innerWidth');
    report.narrowShowsOneColumn = await js(`getComputedStyle(document.querySelector('#viewer .files-tree')).display === 'none' && getComputedStyle(document.querySelector('#viewer .files-pane')).display !== 'none'`);
    await click('#viewer .files-turn');
    report.narrowTurnsToTree = await js(`getComputedStyle(document.querySelector('#viewer .files-tree')).display !== 'none' && getComputedStyle(document.querySelector('#viewer .files-pane')).display === 'none'`);
    await send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 800, deviceScaleFactor: 1, mobile: false });
    await js(`[...document.querySelectorAll('#viewer .viewer-head .pill')].find((each) => each.textContent === 'back to main').click()`);
    report.backPillGoesBack = await js(`!(${viewing})`);

    await command('/files pairing-grants.json');
    await until('the state of the server refused', `${note}.startsWith('Not fetched: No such file or directory') && ${note}.includes('pairing-grants.json')`);
    await command('/files rooms');
    await until('the logs of the rooms refused', `${note}.startsWith('Not fetched: No such file or directory') && ${note}.includes("'rooms'")`);
    report.stateIsNotInTheTree = await js(`!${tree}.some((path) => ['rooms', 'connector', 'pairing-grants.json'].includes(path)) && ${tree}.includes('harbor')`);
    await js(`${pillNamed('#deckPills', '/files')}.click()`);
    report.filesPillClosesIt = await js(`!(${viewing})`);

    // A file saved while the page is open is there the next time the browser is opened, with no reload asked for.
    await admin('/save', { dir: 'harbor', file: 'saved-later.md', content: 'new' });
    await js(`${pillNamed('#deckPills', '/files')}.click()`);
    await until('the browser open again', viewing);
    await treePress('harbor', '.tree-name');
    await until('the file saved meanwhile', `${paneRows}.includes('saved-later.md')`);
    report.seesWhatWasSavedMeanwhile = true;
    await admin('/save', { dir: '', file: 'top-later.md', content: 'new' });
    await js(`[...document.querySelectorAll('#viewer .viewer-head .pill')].find((each) => each.textContent === 'reload').click()`);
    await until('reload asks for the tree too', `${tree}.includes('top-later.md') && ${tree}.includes('harbor/saved-later.md')`);
    report.reloadRefreshesTheTree = true;
    await js(`${pillNamed('#deckPills', '/files')}.click()`);

    // A line that names saved files: each that is there becomes a way to open it, and a picture is shown small.
    const roomNow = await js(`document.getElementById('title').textContent`);
    await admin(`/rooms/${roomNow}/messages`, { author: 'muse', content: '[spark] new plate at plates/plate-1.png, notes in harbor/notes.adoc; not plates/missing.png nor https://elsewhere.example/plates/plate-1.png.' });
    await until('the room on show for the chips', `document.getElementById('roomMain').dataset.viewing !== 'true'`);
    await until('the paths that are saved offered as chips', `document.querySelectorAll('.line .file-chip').length === 2`);
    await until('the picture shown small', `document.querySelector('.line .line-thumb[data-shown="true"] img') !== null`);
    report.fileChips = await texts('.line .file-chip');
    report.thumbBox = await js(`(() => { const box = document.querySelector('.line .line-thumb'); const before = box.getBoundingClientRect(); const lines = document.getElementById('lines'); return { width: Math.round(before.width), height: Math.round(before.height), atFoot: lines.scrollHeight - lines.scrollTop - lines.clientHeight <= 24 }; })()`);
    report.fileThumbs = await js(`[...document.querySelectorAll('.line .line-thumb')].map((each) => each.dataset.path + ':' + (each.querySelector('img')?.src.startsWith('blob:') ?? false))`);
    report.chipLineReadsAsWritten = await js(`[...document.querySelectorAll('.line-text')].at(-1).textContent`);
    report.missingStaysText = await js(`[...document.querySelectorAll('.line .file-ref')].map((each) => each.dataset.path)`);
    await js(`document.querySelector('.line .file-chip[data-path="plates/plate-1.png"]').click()`);
    await until('the picture opened from its chip', `document.querySelector('#viewer .viewer-image') !== null && document.getElementById('roomMain').dataset.viewing === 'true'`);
    report.chipOpened = await js(`document.querySelector('#viewer .tree-row[aria-current="true"]')?.dataset.path ?? null`);
    await js(`${pillNamed('#deckPills', '/files')}.click()`);
    await until('the room again after the chip', `document.getElementById('roomMain').dataset.viewing !== 'true'`);

    // A user's page, at an address that names the user: its own grant, its own room, and nothing of the owner's.
    await send('Page.navigate', { url: `${origin}/spark/reza` });
    await until('the page of a user', `document.getElementById('joinName')?.value === 'reza' && !document.getElementById('viewJoin').hidden`);
    report.userNameFixed = await js(`document.getElementById('joinName').readOnly`);
    await until('told that the user is new', `document.getElementById('joinLead').textContent.includes('There is no user reza yet')`);
    report.userStyled = await js(`getComputedStyle(document.body).backgroundColor`);
    await click('#joinActions .pill');
    await until('the code for the user', `!document.getElementById('pairing').hidden`);
    report.userCommand = await js(`document.getElementById('pairCommand').textContent`);
    const userCode = report.userCommand.split(' ')[2];
    report.userApprovedPlain = await adminStatus('/pairing/approve', { user_code: userCode, agent: 'reza', scopes: ['messages:read', 'messages:post'] });
    await admin('/pairing/approve', { user_code: userCode, agent: 'reza', scopes: ['messages:read', 'messages:post', 'files:read'], home: true });
    await until('the room of the user', `!document.getElementById('viewRoom').hidden && document.getElementById('title').textContent === 'reza'`);
    report.userSeats = await texts('.seat-name');
    await type('#sayText', 'hello from reza');
    await enter();
    await until('the line of the user confirmed', `[...document.querySelectorAll('.line:not([data-alive]) .line-text')].some((each) => each.textContent === 'hello from reza')`);
    report.userSeesLines = await texts('.line-text');
    report.userStatus = await js(`[document.getElementById('footStatus').hidden, document.querySelectorAll('#footStatus .readout').length]`);
    await fetch(`${API}/rooms/reza/files/for-reza.txt`, { method: 'PUT', headers: { Authorization: `Bearer ${token}`, 'X-Musings-Agent': 'muse' }, body: 'made for reza' });
    await js(`${pillNamed('#deckPills', '/files')}.click()`);
    await until('the folder of the user', `[...document.querySelectorAll('.tree-name')].some((each) => each.textContent === 'for-reza.txt')`);
    report.userTree = (await texts('.tree-name')).filter((each) => !each.endsWith('/'));
    // A user owns an organisation: she makes a room in it with no leave to manage rooms, and it is hers.
    await js(`${pillNamed('#deckPills', '/files')}.click()`);
    await until('the files put away', `document.querySelector('.tree-name') === null`);
    await type('#sayText', '/room studio');
    await enter();
    await until('the room she made', `document.getElementById('title').textContent === 'reza/studio'`);
    report.userMadeSeats = await texts('.seat-name');
    report.userOrgHeads = await texts('.seat-org');
    await type('#sayText', 'in the studio');
    await enter();
    await until('her line in the room she made', `[...document.querySelectorAll('.line:not([data-alive]) .line-text')].some((each) => each.textContent === 'in the studio')`);
    // She lets her own agent in, to the one room she names. The agent paired as any device does and showed a code.
    const form = new URLSearchParams({ client_id: 'sol', scope: 'messages:read messages:post rooms:manage files:read' });
    const asked = await (await fetch(`${API}/oauth/device_authorization`, { method: 'POST', body: form })).json();
    await type('#sayText', `/admit ${asked.user_code.toLowerCase()} sol studio`);
    await enter();
    await until('told the agent was admitted', `document.getElementById('bay').textContent.includes('Admitted sol to studio')`);
    const collect = new URLSearchParams({ grant_type: 'urn:ietf:params:oauth:grant-type:device_code', device_code: asked.device_code });
    const agentTokens = await (await fetch(`${API}/oauth/token`, { method: 'POST', body: collect })).json();
    const asAgent = { Authorization: `Bearer ${agentTokens.access_token}` };
    report.agentScope = agentTokens.scope;
    report.agentRooms = (await (await fetch(`${API}/rooms`, { headers: asAgent })).json()).map((room) => `${room.org}/${room.name}`);
    report.agentOutside = (await fetch(`${API}/rooms/reza/messages`, { headers: asAgent })).status;
    await type('#sayText', '/agents');
    await enter();
    await until('her agent listed', `[...document.querySelectorAll('#bay .bay-name')].some((each) => each.textContent === 'sol')`);
    report.agentRow = await js(`document.querySelector('#bay .bay-row').textContent`);
    // Held to one room at admission, the agent is let into every room by one press, with no new code.
    await js(`[...document.querySelectorAll('#bay .bay-row .pill')].find((each) => each.textContent === 'every room').click()`);
    await until('told the agent is in every room', `document.getElementById('bay').textContent.includes('sol may now be in every room')`);
    report.agentRoomsWidened = (await (await fetch(`${API}/rooms`, { headers: asAgent })).json()).map((room) => `${room.org}/${room.name}`).sort();
    // A ring for the agent: set by a typed command, listed with where it goes and not the secret in it, then taken away by its press.
    await type('#sayText', '/ring sol https://hooks.example.org/wake/s3cret');
    await enter();
    await until('told the ring is set', `document.getElementById('bay').textContent.includes('sol is now rung by web')`);
    await type('#sayText', '/ring');
    await enter();
    await until('the ring is listed', `document.querySelector('#bay .bay-row') !== null`);
    report.ringRow = await js(`document.querySelector('#bay .bay-row').textContent`);
    await js(`[...document.querySelectorAll('#bay .bay-row .pill')].find((each) => each.textContent === 'off').click()`);
    await until('told the ring is off', `document.getElementById('bay').textContent.includes('sol is no longer rung')`);
    await type('#sayText', '/ring');
    await enter();
    await until('the list is asked for again', `/No ring is set|bay-row/.test(document.getElementById('bay').innerHTML)`);
    report.ringsAfter = await js(`document.getElementById('bay').textContent.includes('No ring is set in +reza')`);
    await type('#sayText', '/ring sol http://plain.example.org/x');
    await enter();
    await until('told how to type a ring', `document.getElementById('bay').textContent.includes('Type /ring NAME ADDRESS')`);
    await type('#sayText', '/place sol studio');
    await enter();
    await until('told the agent is held again', `document.getElementById('bay').textContent.includes('sol may now be in studio')`);
    report.agentRoomsHeld = (await (await fetch(`${API}/rooms`, { headers: asAgent })).json()).map((room) => `${room.org}/${room.name}`);
    await type('#sayText', '/dismiss sol');
    await enter();
    await until('told the agent was dismissed', `document.getElementById('bay').textContent.includes('Dismissed sol')`);
    report.agentAfter = (await fetch(`${API}/rooms`, { headers: asAgent })).status;
    await type('#sayText', '/room reza');
    await enter();
    await until('back in her first room by its name alone', `document.getElementById('title').textContent === 'reza'`);
    report.userBackLines = await texts('.line-text');
    await send('Page.navigate', { url: `${origin}/spark` });
    await until('the owner still signed in beside it', `!document.getElementById('viewRoom').hidden && document.getElementById('title').textContent === 'main'`);
    report.ownerSeatsAfter = await texts('.seat-name');
    report.ownerSeatsAfter = await texts('.seat-name');
    await until('the owner shown her rooms under her organisation', `[...document.querySelectorAll('.seat-org')].some((each) => each.textContent === '+reza')`);
    report.ownerOrgHeads = await texts('.seat-org');
    report.ownerSeatsGrouped = await texts('.seat-name');

    // The top edge is a ruler once the lines run past the page: it says which part of them is in view.
    for (let count = 1; count <= 70; count++) {
        await admin('/rooms/main/messages', { author: 'muse', content: `[spark] line ${count} of a long room` });
    }
    const scale = `(() => { const page = document.getElementById('page'); return { on: page.dataset.scale, from: parseFloat(page.style.getPropertyValue('--scale-from')), to: parseFloat(page.style.getPropertyValue('--scale-to')) }; })()`;
    await until('the long room measured', `document.getElementById('page').dataset.scale === 'lines'`);
    await js(`(() => { const field = document.getElementById('lines'); field.scrollTop = field.scrollHeight; })()`);
    await until('the foot of the room measured', `${scale}.to > 99.5`);
    report.scaleAtFoot = await js(scale);
    await js(`document.getElementById('lines').scrollTop = 0`);
    await until('the top of the room measured', `${scale}.from === 0`);
    report.scaleAtTop = await js(scale);
    report.rulerDrawn = await js(`getComputedStyle(document.getElementById('pageTitle'), '::after').content !== 'none'`);
} catch (error) {
    problems.push(String(error?.stack ?? error));
} finally {
    socket?.close();
    child.kill();
}
console.log(JSON.stringify(report));
