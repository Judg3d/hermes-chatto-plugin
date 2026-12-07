import { openAsBlob } from 'node:fs';
import {
  createApi, createClient, RoomKind,
  type Api, type ConsumeEventsOptions,
} from '@chatto/client';
import { createMessageAPI } from '@chatto/client/api/messages';
import { connectEndpoint } from '@chatto/client/api/connect';
import {
  MessageService, RoomDirectoryService, RoomService, ThreadService, UserService, ViewerService,
  type Room, type User,
} from '@chatto/client/types';

export type Identity = { id: string; login: string; displayName: string; isBot: boolean };
export type UploadInput = { roomId: string; threadRootId: string; inReplyTo: string; body: string; path: string; filename: string; contentType: string };
export type RoomInfo = { id: string; name: string; isDm: boolean };
export type Attachment = { id: string; filename: string; contentType: string };
export type HistoryMessage = { id: string; authorId: string; occurredAt: Date; body: string; threadRootId: string; inReplyTo: string; attachments: Attachment[] };
export interface Session {
  api: Pick<Api, 'ready' | 'postMessage' | 'refreshTyping' | 'addressedMessage' | 'addReaction' | 'getMessage' | 'readAttachment'>;
  viewer(signal: AbortSignal): Promise<Identity>;
  getUser(id: string, signal: AbortSignal): Promise<Identity>;
  findUser(login: string, signal: AbortSignal): Promise<Identity | undefined>; // undefined = no such user
  listRooms(signal: AbortSignal): Promise<RoomInfo[]>;
  info(id: string, signal: AbortSignal): Promise<RoomInfo>;
  history(roomId: string, threadRootId: string, limit: number, signal: AbortSignal): Promise<HistoryMessage[]>;
  edit(roomId: string, eventId: string, body: string, signal: AbortSignal): Promise<{ updated: boolean }>;
  upload(input: UploadInput, signal: AbortSignal): Promise<{ id: string }>;
  removeReaction(roomId: string, eventId: string, emoji: string, signal: AbortSignal): Promise<void>;
  consumeEvents?(options: ConsumeEventsOptions): Promise<void>;
  reportPresence?(): void;
  close(): void;
}

function identity(user: User | undefined): Identity {
  if (!user?.id) throw new Error('Missing user');
  return { id: user.id, login: user.login, displayName: user.displayName, isBot: user.bot !== undefined };
}
function roomInfo(room: Room | undefined): RoomInfo {
  if (!room?.id) throw new Error('Missing room');
  return { id: room.id, name: room.name, isDm: room.kind === RoomKind.DM };
}

export function createSession(url: string, apiKey: string, realtime: boolean): Session {
  const client = realtime ? createClient() : undefined;
  const server = client?.connect({ serverUrl: url, apiKey });
  const api = server ?? createApi({ serverUrl: url, apiKey });
  const rooms = api.service(RoomDirectoryService);
  const messages = createMessageAPI({ baseUrl: connectEndpoint(new URL(url).origin), bearerToken: apiKey });
  return {
    api,
    viewer: async (signal) => identity((await api.service(ViewerService).getViewer({}, { signal, timeoutMs: 10_000 })).user?.profile),
    getUser: async (id, signal) => identity((await api.service(UserService).getUser({ target: { case: 'userId', value: id } }, { signal, timeoutMs: 10_000 })).user?.user),
    findUser: async (login, signal) => {
      try { return identity((await api.service(UserService).getUser({ target: { case: 'login', value: login } }, { signal, timeoutMs: 10_000 })).user?.user); }
      catch (error) { if ((error as { code?: unknown }).code === 5 || (error as Error).message === 'Missing user') return undefined; throw error; } // 5 = Connect NotFound
    },
    listRooms: async (signal) => {
      const result: RoomInfo[] = [];
      for (let offset = 0; offset < 100_000;) {
        const page = await rooms.listRooms({ page: { limit: 100, offset } }, { signal, timeoutMs: 10_000 });
        for (const entry of page.rooms) if (entry.room) result.push(roomInfo(entry.room));
        if (!page.page?.hasMore) return result;
        if (!page.rooms.length) throw new Error('Invalid room page');
        offset += page.rooms.length;
      }
      throw new Error('Room directory too large');
    },
    info: async (id, signal) => roomInfo((await rooms.getRoom({ roomId: id }, { signal, timeoutMs: 10_000 })).room?.room),
    history: async (roomId, threadRootId, limit, signal) => {
      const options = { signal, timeoutMs: 10_000 };
      const { page } = threadRootId
        ? await api.service(ThreadService).getThreadEvents({ roomId, threadRootEventId: threadRootId, limit }, options)
        : await api.service(RoomService).getRoomEvents({ roomId, limit }, options);
      return (page?.events ?? []).flatMap((e) => {
        const m = e.event.case === 'messagePosted' ? e.event.value.message : undefined;
        if (!m?.id || m.echoOfEventId || !m.createdAt) return [];
        return [{ id: m.id, authorId: m.actorId, occurredAt: m.createdAt.toDate(), body: m.body ?? '', threadRootId: m.threadRootEventId, inReplyTo: m.inReplyTo,
          attachments: m.attachments.map(({ id, filename, contentType }) => ({ id, filename, contentType })) }];
      });
    },
    edit: async (roomId, eventId, body, signal) => ({ updated: !!(await api.service(MessageService).updateMessage({ roomId, eventId, body }, { signal, timeoutMs: 10_000 })).message }),
    upload: async (input, signal) => {
      // The SDK uploads the file lazily from the Blob, so a large file is not held in memory.
      const file = new File([await openAsBlob(input.path)], input.filename, { type: input.contentType });
      const { event } = await messages.createMessage({ roomId: input.roomId, body: input.body, attachments: [file], threadRootEventId: input.threadRootId, inReplyTo: input.inReplyTo }, { signal });
      if (!event?.id) throw new Error('Missing message id');
      return { id: event.id };
    },
    removeReaction: async (roomId, eventId, emoji, signal) => { await api.service(MessageService).removeReaction({ roomId, messageEventId: eventId, emoji }, { signal, timeoutMs: 10_000 }); },
    ...(server ? { consumeEvents: (options: ConsumeEventsOptions) => server.consumeEvents(options), reportPresence: () => server.reportPresence() } : {}),
    close: () => client?.close(),
  };
}
