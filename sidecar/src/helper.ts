import { RealtimeEvent, RoomKind } from '@chatto/client';
import { createSession, type Session } from './sdk.js';
import { extractMentions } from './mentions.js';

export class LocalError extends Error {
  constructor(readonly code: string, message: string) { super(message); }
}
export function safeError(error: unknown): { code: string | number; message: string } {
  if (error instanceof LocalError) return { code: error.code, message: error.message };
  if (typeof error === 'object' && error !== null && 'code' in error && typeof error.code === 'number' && Number.isInteger(error.code) && error.code >= 1 && error.code <= 16)
    return { code: error.code, message: 'Chatto request failed' };
  return { code: 'internal', message: 'Chatto request failed' };
}
function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new LocalError('invalid_request', 'Invalid request');
  return value as Record<string, unknown>;
}
function string(params: Record<string, unknown>, key: string, optional = false): string {
  const value = params[key];
  if (optional && value === undefined) return '';
  if (typeof value !== 'string' || (!optional && !value)) throw new LocalError('invalid_request', 'Invalid request');
  return value;
}
// Base64 of this must stay under the Python bridge's 16 MiB frame cap.
const MAX_DOWNLOAD = 10 * 1024 * 1024;
// A history reply must stay well under that same bridge frame cap.
const MAX_HISTORY_BYTES = 8 * 1024 * 1024;
// Distinct other-user handles resolved per history message; more than this is treated as mentioning another bot.
const MAX_HISTORY_HANDLES = 20;
// Uploads and history (per-message lookups) get longer than a small API call. Downloads keep 30 s: the SDK's readAttachment times out at 30 s itself.
const TRANSFER_TIMEOUT_MS = 300_000;
type Author = { login: string; displayName: string; isBot?: boolean; unknown?: boolean };
export type Emit = (frame: { event: 'message' | 'status'; data: Record<string, unknown> }) => void;

export class Helper {
  #session: Session | undefined;
  #viewerId = '';
  #viewerLogin = '';
  #ready = false;
  #closed = false;
  #stop = new AbortController();
  #authors = new Map<string, Author>();
  #logins = new Map<string, Author | null>(); // lowercase login -> user, null = no such user
  constructor(readonly factory = createSession, readonly emit: Emit = () => {}) {}

  async dispatch(method: string, input: unknown): Promise<object> {
    const params = record(input);
    if (method === 'close') {
      this.#closed = true;
      this.#stop.abort(new LocalError('closed', 'Helper closed'));
      this.#session?.close();
      return {};
    }
    if (this.#closed) throw new LocalError('closed', 'Helper closed');
    const signal = AbortSignal.any([this.#stop.signal, AbortSignal.timeout(method === 'upload' || method === 'history' ? TRANSFER_TIMEOUT_MS : 30_000)]);
    if (method === 'init') {
      if (this.#session) throw new LocalError('invalid_request', 'Already initialized');
      const url = string(params, 'url');
      const key = string(params, 'apiKey');
      const realtime = params.realtime ?? true;
      if (typeof realtime !== 'boolean') throw new LocalError('invalid_request', 'Invalid request');
      const session = this.factory(url, key, realtime);
      this.#session = session;
      try {
        const { viewerId } = await session.api.ready({ signal });
        this.#viewerId = viewerId;
        const [viewer, rooms] = await Promise.all([session.viewer(signal), realtime ? session.listRooms(signal) : Promise.resolve([])]);
        signal.throwIfAborted();
        this.#viewerLogin = viewer.login;
        this.#ready = true;
        session.reportPresence?.(); // a bot shows Online only while its host sends presence heartbeats
        if (session.consumeEvents) {
          void session.consumeEvents({ signal: this.#stop.signal, onEvent: async (event) => {
            try { await this.receive(event); }
            catch { console.error('Chatto helper: message handling failed'); } // stderr is logged by the bridge; no error text
          }, onStatus: (status) => this.emit({ event: 'status', data: { state: status.state } }) })
            .then(() => {
              if (!this.#closed) { this.emit({ event: 'status', data: { state: 'closed', terminal: true, error: safeError(new LocalError('closed', 'Helper closed')) } }); void this.dispatch('close', {}); }
            }, (error: unknown) => {
              if (!this.#closed) { this.emit({ event: 'status', data: { state: 'error', terminal: true, error: safeError(error) } }); void this.dispatch('close', {}); }
            });
        }
        return { viewer, rooms };
      } catch (error) { session.close(); this.#session = undefined; throw error; }
    }
    const session = this.#session;
    if (!session || !this.#ready) throw new LocalError('not_initialized', 'Helper is not initialized');
    const roomId = () => string(params, 'roomId');
    const destination = () => ({ roomId: roomId(), threadRootId: string(params, 'threadRootId', true), ...(params.inReplyTo ? { inReplyTo: string(params, 'inReplyTo') } : {}) });
    switch (method) {
      case 'send': return session.api.postMessage(destination(), string(params, 'body'), { signal });
      case 'upload': {
        const { id } = await session.upload({ roomId: roomId(), threadRootId: string(params, 'threadRootId', true), inReplyTo: string(params, 'inReplyTo', true), body: string(params, 'body', true), path: string(params, 'path'), filename: string(params, 'filename'), contentType: string(params, 'contentType') }, signal);
        return { ids: [id] };
      }
      case 'download': {
        const content = await session.api.readAttachment({ roomId: roomId(), attachmentId: string(params, 'attachmentId') }, { signal, maxBytes: MAX_DOWNLOAD });
        return { filename: content.filename, contentType: content.contentType, data: Buffer.from(content.data.buffer, content.data.byteOffset, content.data.byteLength).toString('base64') };
      }
      case 'attachments': {
        const message = await session.api.getMessage({ roomId: roomId(), messageId: string(params, 'messageId') }, { signal });
        return { attachments: (message?.attachments ?? []).map(({ id, filename, contentType }) => ({ id, filename, contentType })) };
      }
      case 'history': return { messages: await this.#history(session, roomId(), string(params, 'threadRootId', true), params, signal) };
      case 'typing': await session.api.refreshTyping(destination(), { signal }); return {};
      case 'edit': {
        if (!(await session.edit(roomId(), string(params, 'eventId'), string(params, 'body'), signal)).updated) throw new LocalError('not_updated', 'Message was not updated');
        return { id: string(params, 'eventId') };
      }
      case 'react': {
        const emoji = string(params, 'emoji');
        if (params.remove === true) await session.removeReaction(roomId(), string(params, 'eventId'), emoji, signal);
        else await session.api.addReaction({ roomId: roomId(), messageId: string(params, 'eventId') }, emoji, { signal });
        return {};
      }
      case 'info': return session.info(roomId(), signal);
      default: throw new LocalError('unsupported', 'Unsupported method');
    }
  }

  async #author(session: Session, id: string, signal: AbortSignal): Promise<Author> {
    const cached = this.#authors.get(id);
    if (cached) return cached;
    try {
      const author = await session.getUser(id, signal);
      if (this.#authors.size >= 1024) this.#authors.delete(this.#authors.keys().next().value!);
      this.#authors.set(id, author);
      return author;
    } catch { return { login: '', displayName: id, unknown: true }; } // a transient lookup failure must not drop the message; the adapter fails closed on it
  }

  async #byLogin(session: Session, login: string, signal: AbortSignal): Promise<Author | null> {
    const cached = this.#logins.get(login);
    if (cached !== undefined) return cached;
    let user: Author | null;
    try { user = (await session.findUser(login, signal)) ?? null; }
    catch { return { login, displayName: login }; } // fail closed: an unresolved handle counts as a real non-bot user; not cached
    if (this.#logins.size >= 1024) this.#logins.delete(this.#logins.keys().next().value!);
    this.#logins.set(login, user);
    return user;
  }

  async #history(session: Session, roomId: string, threadRootId: string, params: Record<string, unknown>, signal: AbortSignal): Promise<object[]> {
    const { limit, windowSeconds } = params;
    if (typeof limit !== 'number' || !Number.isInteger(limit) || limit < 1 || limit > 500 || typeof windowSeconds !== 'number' || !(windowSeconds > 0)) throw new LocalError('invalid_request', 'Invalid request');
    const [events, room] = await Promise.all([session.history(roomId, threadRootId, limit, signal), session.info(roomId, signal)]);
    const cutoff = Date.now() - windowSeconds * 1000;
    const recent = events.filter((m) => m.occurredAt.getTime() >= cutoff).sort((a, b) => b.occurredAt.getTime() - a.occurredAt.getTime()).slice(0, limit);
    const out: object[] = [];
    let bytes = 0;
    for (const m of recent) {
      if (params.bare === true) { // only id/authorId/body/threadRootId are read; skip the per-event lookups
        out.push({ id: m.id, authorId: m.authorId, body: m.body, threadRootId: m.threadRootId });
        continue;
      }
      const author = await this.#author(session, m.authorId, signal);
      const addressed = await session.api.addressedMessage(new RealtimeEvent({ id: m.id, actorId: m.authorId, event: { case: 'messagePosted', value: {
        roomId, bodyPlaintext: m.body, inReplyTo: m.inReplyTo, threadRootEventId: m.threadRootId, roomKind: room.isDm ? RoomKind.DM : RoomKind.CHANNEL } } }), { signal });
      const reasons = [...(addressed?.reasons ?? [])];
      // History carries no mention list, so plain-text @handles stand in for it, resolved to real users like the live path.
      const handles = extractMentions(m.body).map((h) => h.toLowerCase());
      if (this.#viewerLogin && !reasons.includes('mention') && m.authorId !== this.#viewerId && handles.includes(this.#viewerLogin.toLowerCase())) reasons.push('mention');
      const others = [...new Set(handles)].filter((h) => h !== this.#viewerLogin.toLowerCase() && h !== 'all' && h !== 'here');
      const flood = others.length > MAX_HISTORY_HANDLES; // fail closed without lookups: a handle-stuffed body must not fan out server calls
      const users = flood ? [] : (await Promise.all(others.map((h) => this.#byLogin(session, h, signal)))).filter((u) => u !== null);
      const mentionsOtherBot = flood || users.some((u) => u.isBot === true);
      const frame = { id: m.id, roomId, authorId: m.authorId, authorLogin: author.login, authorName: author.displayName || author.login, authorIsBot: author.isBot === true, ...(author.unknown ? { authorUnknown: true } : {}),
        body: m.body, attachments: m.attachments, threadRootId: m.threadRootId, inReplyTo: m.inReplyTo, occurredAt: m.occurredAt.toISOString(), isDm: room.isDm, reasons, mentionsOthers: flood || users.length > 0, mentionsOtherBot };
      bytes += Buffer.byteLength(JSON.stringify(frame));
      if (bytes > MAX_HISTORY_BYTES) break;
      out.push(frame);
    }
    return out.reverse();
  }

  async receive(event: RealtimeEvent): Promise<void> {
    const session = this.#session;
    if (!session || this.#closed || event.event.case !== 'messagePosted' || !event.id || !event.actorId || event.actorId === this.#viewerId) return;
    const message = event.event.value;
    if (!message.roomId || message.echoOfEventId) return;
    const signal = AbortSignal.any([this.#stop.signal, AbortSignal.timeout(30_000)]);
    const [addressed, author] = await Promise.all([
      session.api.addressedMessage(event, { signal }),
      this.#author(session, event.actorId, signal),
    ]);
    signal.throwIfAborted();
    const others = message.mentions.flatMap((m) => m.cause.case === 'direct' && m.cause.value.userId !== this.#viewerId ? [m.cause.value.userId] : []);
    const mentionsOtherBot = (await Promise.all(others.map((id) => this.#author(session, id, signal)))).some((a) => a.isBot === true);
    this.emit({ event: 'message', data: {
      id: event.id, roomId: message.roomId, authorId: event.actorId,
      authorLogin: author.login, authorName: author.displayName || author.login, authorIsBot: author.isBot === true, ...(author.unknown ? { authorUnknown: true } : {}),
      body: message.bodyPlaintext ?? '', threadRootId: message.threadRootEventId || '', inReplyTo: message.inReplyTo || '',
      occurredAt: event.createdAt?.toDate().toISOString() ?? '', isDm: message.roomKind === RoomKind.DM,
      reasons: addressed?.reasons ?? [], mentionsOthers: others.length > 0, mentionsOtherBot,
    } });
  }
}
