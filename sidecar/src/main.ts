import { createInterface } from 'node:readline';
import { Helper, safeError } from './helper.js';

// stdout is the protocol channel; SDK console output goes to stderr.
console.log = console.info = console.debug = console.error;

let stopping = false;
const pending = new Set<number>();
const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
const helper = new Helper(undefined, write);

function write(frame: object): void {
  if (stopping) return;
  process.stdout.write(JSON.stringify(frame) + '\n');
}
function shutdown(): void {
  if (stopping) return;
  stopping = true;
  void helper.dispatch('close', {});
  rl.close(); // ends the line loop; destroying stdin alone leaves it unsettled
  process.stdin.destroy();
  process.stdout.end();
}
function invalid(): void {
  write({ event: 'status', data: { state: 'error', terminal: true, error: { code: 'invalid_request', message: 'Invalid request' } } });
  shutdown();
}
function accept(line: string): void {
  let frame: unknown;
  try { frame = JSON.parse(line); }
  catch { invalid(); return; }
  if (!frame || typeof frame !== 'object' || Array.isArray(frame) || !('id' in frame) || !('method' in frame) || !('params' in frame)) { invalid(); return; }
  const { id, method, params } = frame;
  if (typeof id !== 'number' || !Number.isSafeInteger(id) || id < 1 || typeof method !== 'string' || pending.has(id)) { invalid(); return; }
  pending.add(id);
  void helper.dispatch(method, params).then(
    (result) => { write({ id, result }); if (method === 'close') shutdown(); },
    (error: unknown) => write({ id, error: safeError(error) }),
  ).finally(() => pending.delete(id));
}

process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);
process.stdout.on('error', shutdown);
try {
  for await (const line of rl) { if (stopping) break; accept(line); }
} catch { /* stdin can close while an init is pending. */ }
finally { shutdown(); }
