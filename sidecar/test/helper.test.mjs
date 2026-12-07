import test, { mock } from 'node:test';
import assert from 'node:assert/strict';
import { Helper, safeError } from '../dist/helper.js';
import { RealtimeEvent, RoomKind } from '@chatto/client';
import { createClient, createApi } from '@chatto/client';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { existsSync, readFileSync } from 'node:fs';

const viewer = { id: 'bot', login: 'helper', displayName: 'Helper' };
function fixture(overrides = {}) {
  const events = [];
  const calls = [];
  const api = {
    ready: async () => ({ viewerId: 'bot' }),
    postMessage: async (...args) => { calls.push(args); return { ids: ['sent'] }; },
    addressedMessage: async () => undefined,
    getMessage: async () => undefined,
    ...overrides.api,
  };
  const session = {
    api, viewer: async () => viewer, listRooms: async () => [{ id: 'r', name: 'Room', isDm: false }],
    getUser: async () => ({ id: 'human', login: 'alice', displayName: 'Alice', isBot: false }),
    findUser: async () => undefined,
    close: () => { calls.push('closed'); },
    ...overrides,
    api,
  };
  const helper = new Helper(() => session, (event) => events.push(event));
  return { helper, events, calls, session };
}

test('published SDK exports load in Node', () => {
  assert.equal(typeof createClient, 'function');
  assert.equal(typeof createApi, 'function');
});

test('init and send preserve the bridge contract', async () => {
  const { helper, calls } = fixture();
  assert.deepEqual(await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false }),
    { viewer, rooms: [] });
  assert.deepEqual(await helper.dispatch('send', { roomId: 'r', body: 'hello', threadRootId: 'root', inReplyTo: 'm' }), { ids: ['sent'] });
  assert.deepEqual(calls[0].slice(0, 2), [{ roomId: 'r', threadRootId: 'root', inReplyTo: 'm' }, 'hello']);
});

test('close interrupts an init waiting for readiness', async () => {
  const { helper, calls } = fixture({ api: { ready: ({ signal }) => new Promise((_, reject) => signal.addEventListener('abort', () => reject(signal.reason))) } });
  const pending = helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret' });
  await helper.dispatch('close', {});
  await assert.rejects(pending);
  assert.ok(calls.includes('closed'));
});

test('unaddressed messages arrive with metadata; self and echo are ignored', async () => {
  const { helper, events } = fixture();
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  const event = new RealtimeEvent({ id: 'm', actorId: 'human', event: { case: 'messagePosted', value: { roomId: 'r', bodyPlaintext: 'hello', inReplyTo: 'parent', roomKind: RoomKind.CHANNEL } } });
  await helper.receive(event);
  await helper.receive(new RealtimeEvent({ ...event, id: 'own', actorId: 'bot' }));
  await helper.receive(new RealtimeEvent({ id: 'echo', actorId: 'human', event: { case: 'messagePosted', value: { roomId: 'r', bodyPlaintext: 'echo', echoOfEventId: 'm' } } }));
  assert.equal(events.length, 1);
  assert.deepEqual(events[0], { event: 'message', data: { id: 'm', roomId: 'r', authorId: 'human', authorLogin: 'alice', authorName: 'Alice', authorIsBot: false, body: 'hello', threadRootId: '', inReplyTo: 'parent', occurredAt: '', isDm: false, reasons: [], mentionsOthers: false, mentionsOtherBot: false } });
});

test('mentions of other users and bots are flagged; self mention is not', async () => {
  const { helper, events } = fixture({ getUser: async (id) => ({ id, login: id, displayName: id, isBot: id === 'otherbot' }) });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  const post = (id, ids) => helper.receive(new RealtimeEvent({ id, actorId: 'human', event: { case: 'messagePosted', value: { roomId: 'r', bodyPlaintext: 'hi', mentions: ids.map((userId) => ({ cause: { case: 'direct', value: { userId } } })) } } }));
  await post('a', ['bot']);
  await post('b', ['bot', 'someone']);
  await post('c', ['otherbot']);
  assert.deepEqual(events.map((e) => [e.data.mentionsOthers, e.data.mentionsOtherBot]), [[false, false], [true, false], [true, true]]);
});

test('textless messages are forwarded without an attachment lookup; attachments and download are separate calls', async () => {
  const reads = [], lookups = [];
  const attachments = [{ id: 'a1', filename: 'p.png', contentType: 'image/png', width: 1, description: 'd' }];
  const { helper, events } = fixture({ api: {
    getMessage: async (...a) => { lookups.push(a); return { id: 'm', attachments }; },
    readAttachment: async (...a) => { reads.push(a); return { filename: 'p.png', contentType: 'image/png', data: new Uint8Array([0, 1, 2]) }; },
  } });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  await helper.receive(new RealtimeEvent({ id: 'm', actorId: 'human', event: { case: 'messagePosted', value: { roomId: 'r' } } }));
  assert.equal(events[0].data.body, '');
  assert.ok(!('attachments' in events[0].data));
  assert.equal(lookups.length, 0);
  assert.deepEqual(await helper.dispatch('attachments', { roomId: 'r', messageId: 'm' }), { attachments: [{ id: 'a1', filename: 'p.png', contentType: 'image/png' }] });
  assert.deepEqual(lookups[0][0], { roomId: 'r', messageId: 'm' });
  assert.deepEqual(await helper.dispatch('download', { roomId: 'r', attachmentId: 'a1' }), { filename: 'p.png', contentType: 'image/png', data: 'AAEC' });
  assert.deepEqual(reads[0].slice(0, 1), [{ roomId: 'r', attachmentId: 'a1' }]);
  assert.equal(reads[0][1].maxBytes, 10 * 1024 * 1024);
});

test('a failed attachment lookup rejects so the caller can keep the text', async () => {
  const { helper } = fixture({ api: { getMessage: async () => { throw new Error('x'); } } });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  await assert.rejects(helper.dispatch('attachments', { roomId: 'r', messageId: 'm' }));
});

test('upload and history get the long timeout, download and other methods 30 s', async () => {
  const ms = [];
  const real = AbortSignal.timeout.bind(AbortSignal);
  mock.method(AbortSignal, 'timeout', (n) => { ms.push(n); return real(n); });
  try {
    const { helper } = fixture({ upload: async () => ({ id: 'up' }), history: async () => [], info: async () => ({ id: 'r', name: 'Room', isDm: false }), api: { readAttachment: async () => ({ filename: 'f', contentType: 'x/y', data: new Uint8Array() }), refreshTyping: async () => {} } });
    await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
    ms.length = 0;
    await helper.dispatch('upload', { roomId: 'r', body: '', path: '/tmp/x', filename: 'x', contentType: 'x/y' });
    await helper.dispatch('download', { roomId: 'r', attachmentId: 'a' });
    await helper.dispatch('history', { roomId: 'r', windowSeconds: 10, limit: 1 });
    await helper.dispatch('typing', { roomId: 'r' });
    assert.deepEqual(ms, [300_000, 30_000, 300_000, 30_000]);
  } finally { mock.restoreAll(); }
});

test('history returns live-shaped frames, oldest first, inside the window', async () => {
  const now = Date.now();
  const at = (s) => new Date(now - s * 1000);
  const att = [{ id: 'a1', filename: 'f.txt', contentType: 'text/plain' }];
  const asked = [];
  const { helper } = fixture({
    history: async (...a) => { asked.push(a.slice(0, 3)); return [
      { id: 'new', authorId: 'human', occurredAt: at(10), body: 'hey @Helper please', threadRootId: '', inReplyTo: '', attachments: att },
      { id: 'old', authorId: 'human', occurredAt: at(5000), body: 'too old', threadRootId: '', inReplyTo: '', attachments: [] },
      { id: 'mid', authorId: 'human', occurredAt: at(100), body: 'plain', threadRootId: 't', inReplyTo: '', attachments: [] },
      { id: 'own', authorId: 'bot', occurredAt: at(50), body: 'self', threadRootId: '', inReplyTo: '', attachments: [] },
    ]; },
    info: async () => ({ id: 'r', name: 'Room', isDm: true }),
    api: { addressedMessage: async (event) => (event.id === 'mid' ? { reasons: ['direct_message'] } : undefined) },
  });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  const { messages } = await helper.dispatch('history', { roomId: 'r', threadRootId: 't', windowSeconds: 1000, limit: 3 });
  assert.deepEqual(asked, [['r', 't', 3]]);
  assert.deepEqual(messages.map((m) => m.id), ['mid', 'own', 'new']);
  assert.deepEqual(messages[0], { id: 'mid', roomId: 'r', authorId: 'human', authorLogin: 'alice', authorName: 'Alice', authorIsBot: false, body: 'plain', attachments: [], threadRootId: 't', inReplyTo: '', occurredAt: at(100).toISOString(), isDm: true, reasons: ['direct_message'], mentionsOthers: false, mentionsOtherBot: false });
  assert.deepEqual(messages[2].reasons, ['mention']);
  assert.deepEqual(messages[2].attachments, att);
  await assert.rejects(helper.dispatch('history', { roomId: 'r', windowSeconds: 1000, limit: 501 }), /Invalid request/);
});

test('history resolves plain-text handles to real users; unknown handles and roles do not count', async () => {
  const now = Date.now();
  const msg = (id, body, inReplyTo = '') => ({ id, authorId: 'human', occurredAt: new Date(now - 1000), body, threadRootId: '', inReplyTo, attachments: [] });
  const lookups = [];
  const users = { alice: { id: 'u1', login: 'alice', displayName: 'A', isBot: false }, otherbot: { id: 'u2', login: 'otherbot', displayName: 'B', isBot: true } };
  const { helper } = fixture({
    findUser: async (login) => { lookups.push(login); if (login === 'flaky') throw new Error('boom'); return users[login]; },
    history: async () => [msg('a', '@alice hi', 'p'), msg('b', '@admins ping'), msg('c', '@otherbot go'), msg('d', '@helper @all hi'), msg('e', 'mail me@alice.example'), msg('f', '@admins @flaky')],
    info: async () => ({ id: 'r', name: 'Room', isDm: false }),
  });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  const { messages } = await helper.dispatch('history', { roomId: 'r', windowSeconds: 1000, limit: 6 });
  const flags = Object.fromEntries(messages.map((m) => [m.id, [m.mentionsOthers, m.mentionsOtherBot]]));
  assert.deepEqual(flags, { a: [true, false], b: [false, false], c: [true, true], d: [false, false], e: [false, false], f: [true, false] });
  assert.equal(messages.find((m) => m.id === 'a').inReplyTo, 'p');
  assert.deepEqual(lookups.filter((l) => l === 'admins'), ['admins']);
});

test('history caps handle lookups per message and fails closed above the cap', async () => {
  const handles = (n) => Array.from({ length: n }, (_, i) => `@u${i}`).join(' ');
  const msg = (id, n) => ({ id, authorId: 'human', occurredAt: new Date(), body: handles(n), threadRootId: '', inReplyTo: '', attachments: [] });
  const lookups = [];
  const { helper } = fixture({
    findUser: async (login) => { lookups.push(login); return { id: login, login, displayName: login, isBot: false }; },
    history: async () => [msg('over', 21)],
    info: async () => ({ id: 'r', name: 'Room', isDm: false }),
  });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  let { messages } = await helper.dispatch('history', { roomId: 'r', windowSeconds: 1000, limit: 1 });
  assert.deepEqual([messages[0].mentionsOthers, messages[0].mentionsOtherBot, lookups.length], [true, true, 0]);
  const at = fixture({
    findUser: async (login) => { lookups.push(login); return { id: login, login, displayName: login, isBot: false }; },
    history: async () => [msg('at', 20)],
    info: async () => ({ id: 'r', name: 'Room', isDm: false }),
  });
  await at.helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  ({ messages } = await at.helper.dispatch('history', { roomId: 'r', windowSeconds: 1000, limit: 1 }));
  assert.deepEqual([messages[0].mentionsOthers, messages[0].mentionsOtherBot, lookups.length], [true, false, 20]);
});

test('bare history skips author and addressing lookups', async () => {
  const calls = [];
  const { helper } = fixture({
    getUser: async () => { calls.push('getUser'); return { id: 'x', login: 'x', displayName: 'x' }; },
    history: async () => [{ id: 'a', authorId: 'human', occurredAt: new Date(), body: 'hi', threadRootId: 't', inReplyTo: '', attachments: [] }],
    info: async () => ({ id: 'r', name: 'Room', isDm: false }),
    api: { addressedMessage: async () => { calls.push('addressed'); } },
  });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  calls.length = 0;
  const { messages } = await helper.dispatch('history', { roomId: 'r', windowSeconds: 1000, limit: 1, bare: true });
  assert.deepEqual(messages, [{ id: 'a', authorId: 'human', body: 'hi', threadRootId: 't' }]);
  assert.deepEqual(calls, []);
});

test('upload posts one message with the file, caption and thread scope', async () => {
  const uploads = [];
  const { helper } = fixture({ upload: async (...a) => { uploads.push(a); return { id: 'up' }; } });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  const input = { roomId: 'r', threadRootId: 'root', inReplyTo: 'm', body: 'cap', path: '/tmp/x', filename: 'x.png', contentType: 'image/png' };
  assert.deepEqual(await helper.dispatch('upload', input), { ids: ['up'] });
  assert.deepEqual(uploads[0][0], input);
  await assert.rejects(helper.dispatch('upload', { ...input, path: '' }));
});

test('react adds and removes reactions through the SDK', async () => {
  const added = [], removed = [];
  const { helper } = fixture({ api: { addReaction: async (...a) => { added.push(a); } }, removeReaction: async (...a) => { removed.push(a); } });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  await helper.dispatch('react', { roomId: 'r', eventId: 'm', emoji: 'eyes', remove: false });
  await helper.dispatch('react', { roomId: 'r', eventId: 'm', emoji: 'eyes', remove: true });
  assert.deepEqual(added[0].slice(0, 2), [{ roomId: 'r', messageId: 'm' }, 'eyes']);
  assert.deepEqual(removed[0].slice(0, 3), ['r', 'm', 'eyes']);
  await assert.rejects(helper.dispatch('react', { roomId: 'r', eventId: 'm' }));
});

test('presence heartbeats start once the session is ready', async () => {
  let reports = 0;
  const { helper } = fixture({ reportPresence: () => { reports++; } });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: true });
  assert.equal(reports, 1);
});

test('author lookup failure falls back instead of dropping the message', async () => {
  let lookups = 0;
  const { helper, events } = fixture({ getUser: async () => { lookups++; throw new Error('transient'); } });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  await helper.receive(new RealtimeEvent({ id: 'm', actorId: 'human', event: { case: 'messagePosted', value: { roomId: 'r', bodyPlaintext: 'hi' } } }));
  assert.equal(events[0].data.authorLogin, '');
  assert.equal(events[0].data.authorName, 'human');
  assert.equal(events[0].data.authorUnknown, true);
  assert.equal(events[0].data.authorIsBot, false);
  await helper.receive(new RealtimeEvent({ id: 'm2', actorId: 'human', event: { case: 'messagePosted', value: { roomId: 'r', bodyPlaintext: 'again' } } }));
  assert.equal(events.length, 2);
  assert.equal(lookups, 2); // failures are not cached, so a later lookup can recover
});

test('addressing uses SDK default reasons so a reply with @all keeps reply', async () => {
  let options;
  const { helper, events } = fixture({ api: { addressedMessage: async (_event, o) => { options = o; return { reasons: ['mention', 'reply'] }; } } });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  await helper.receive(new RealtimeEvent({ id: 'm', actorId: 'human', event: { case: 'messagePosted', value: { roomId: 'r', bodyPlaintext: '@all hi' } } }));
  assert.equal(options.reasons, undefined);
  assert.ok(events[0].data.reasons.includes('reply'));
});

test('invalid requests and error messages never echo credentials or remote text', async () => {
  const { helper } = fixture();
  await assert.rejects(helper.dispatch('send', {}), /initialized/);
  assert.deepEqual(safeError({ code: 16, message: 'secret remote content' }), { code: 16, message: 'Chatto request failed' });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  await assert.rejects(helper.dispatch('send', { roomId: 'r', body: 123 }), /Invalid request/);
  await assert.rejects(helper.dispatch('invented', {}), /Unsupported method/);
});

test('typing preserves thread scope, info returns room metadata and optional methods fail', async () => {
  let destination;
  const { helper } = fixture({
    api: { refreshTyping: async (value) => { destination = value; } },
    info: async () => ({ id: 'r', name: 'Room', isDm: false }),
  });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  assert.deepEqual(await helper.dispatch('typing', { roomId: 'r', threadRootId: 'root' }), {});
  assert.deepEqual(destination, { roomId: 'r', threadRootId: 'root' });
  assert.deepEqual(await helper.dispatch('info', { roomId: 'r' }), { id: 'r', name: 'Room', isDm: false });
  await assert.rejects(helper.dispatch('nope', {}), (error) => error.code === 'unsupported');
});

test('edit calls the SDK with room, event and body and rejects when not updated', async () => {
  const seen = [];
  let updated = true;
  const { helper } = fixture({ edit: async (...args) => { seen.push(args.slice(0, 3)); return { updated }; } });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret', realtime: false });
  assert.deepEqual(await helper.dispatch('edit', { roomId: 'r', eventId: 'e', body: 'hi' }), { id: 'e' });
  assert.deepEqual(seen, [['r', 'e', 'hi']]);
  updated = false;
  await assert.rejects(helper.dispatch('edit', { roomId: 'r', eventId: 'e', body: 'hi' }), (error) => error.code === 'not_updated');
});

test('SDK status changes are safe and terminal authentication ends the helper', async () => {
  const { helper, events, calls } = fixture({ consumeEvents: async ({ onStatus }) => {
    onStatus({ state: 'connecting' });
    onStatus({ state: 'ready' });
    throw Object.assign(new Error('remote-secret'), { code: 16 });
  } });
  await helper.dispatch('init', { url: 'https://chat.example', apiKey: 'secret' });
  await new Promise(setImmediate);
  assert.deepEqual(events.map((event) => event.data.state), ['connecting', 'ready', 'error']);
  assert.equal(events.at(-1).data.terminal, true);
  assert.equal(events.at(-1).data.error.code, 16);
  assert.ok(calls.includes('closed'));
  assert.ok(!JSON.stringify(events).includes('remote-secret'));
});

async function processFrames(writeInput) {
  const child = spawn(process.execPath, ['sidecar/dist/main.js'], { stdio: ['pipe', 'pipe', 'pipe'] });
  let stdout = '';
  let stderr = '';
  child.stdout.setEncoding('utf8').on('data', (data) => { stdout += data; });
  child.stderr.setEncoding('utf8').on('data', (data) => { stderr += data; });
  const done = once(child, 'close');
  writeInput(child.stdin);
  const timer = setTimeout(() => child.kill('SIGKILL'), 5000);
  try {
    const [code] = await done;
    assert.equal(code, 0);
    return { stderr, frames: stdout.trim().split('\n').filter(Boolean).map(JSON.parse) };
  } finally { clearTimeout(timer); child.kill(); }
}

test('stdio stays JSON-only and close responds independently of another request', async () => {
  const { frames, stderr } = await processFrames((stdin) => {
    stdin.write(JSON.stringify({ id: 1, method: 'init', params: { url: 'http://127.0.0.1:1', apiKey: 'never-log-this' } }) + '\n');
    stdin.write(JSON.stringify({ id: 2, method: 'close', params: {} }) + '\n');
  });
  assert.deepEqual(frames.find((frame) => frame.id === 2), { id: 2, result: {} });
  assert.ok(!JSON.stringify(frames).includes('never-log-this'));
  assert.ok(stderr.includes('failed to load server info')); // SDK console output lands on stderr, not stdout
});

test('malformed frames terminate without reflecting input', async () => {
  const { frames, stderr } = await processFrames((stdin) => stdin.write('secret-broken-json\n'));
  assert.equal(frames[0].event, 'status');
  assert.equal(frames[0].data.terminal, true);
  assert.ok(!JSON.stringify(frames).includes('secret-broken-json'));
});

const corpusPath = new URL('../../chatto/testdata/mentions/extraction.json', import.meta.url);
test('mention extraction matches the Chatto corpus', { skip: !existsSync(corpusPath) }, async () => {
  const { extractMentions } = await import('../dist/mentions.js');
  const cases = JSON.parse(readFileSync(corpusPath, 'utf8')).cases;
  const bad = cases.filter(({ body, mentions }) => JSON.stringify(extractMentions(body)) !== JSON.stringify(mentions)).map((c) => c.name);
  assert.deepEqual(bad, []);
});
