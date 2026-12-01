// xterm/headless 6.0.0 and addon-serialize 0.14.0, distributed under the MIT license.
const fs = require('node:fs');
const readline = require('node:readline');
const { Terminal } = require('./vendor/xterm-headless.cjs');
const { SerializeAddon } = require('./vendor/xterm-addon-serialize.cjs');

const terminals = new Map();
const write = (term, data) => new Promise(resolve => term.write(data, resolve));

function create(cols, rows, scrollback = 10000) {
  const term = new Terminal({ cols, rows, scrollback, allowProposedApi: true });
  const serialize = new SerializeAddon();
  term.loadAddon(serialize);
  return { term, serialize, offset: 0 };
}

async function restore(path, end, sizes, scrollback) {
  const state = create(sizes[0].cols, sizes[0].rows, scrollback);
  const fd = fs.openSync(path, 'r');
  const block = Buffer.alloc(65536);
  let offset = 0;
  try {
    for (let index = 0; index < sizes.length; index++) {
      const size = sizes[index];
      if (size.offset > end) break;
      const next = Math.min(end, sizes[index + 1]?.offset ?? end);
      state.term.resize(size.cols, size.rows);
      while (offset < next) {
        const count = fs.readSync(fd, block, 0, Math.min(block.length, next - offset), offset);
        if (!count) throw new Error(`Recording ends before offset ${end}`);
        await write(state.term, block.subarray(0, count));
        offset += count;
      }
    }
    state.offset = end;
    return state;
  } catch (error) {
    state.term.dispose();
    throw error;
  } finally {
    fs.closeSync(fd);
  }
}

function snapshot(state) {
  // SerializeAddon 0.14 omits mouse encoding: xtermjs/xterm.js#6333.
  // Read xterm 6's parsed state until the upstream fix (#6329) is released.
  const encoding = state.term._core.coreMouseService.activeEncoding;
  const mouse = encoding === 'SGR' ? '\x1b[?1006h' : encoding === 'SGR_PIXELS' ? '\x1b[?1016h' : '';
  return {
    offset: state.offset, cols: state.term.cols, rows: state.term.rows,
    data: Buffer.from(state.serialize.serialize() + mouse).toString('base64'),
  };
}

async function handle(message) {
  const { method, id } = message;
  if (method === 'ping') return;
  if (method === 'open') {
    const state = await restore(message.path, message.offset, message.sizes, 10000);
    state.path = message.path;
    terminals.set(id, state);
    return;
  }
  const state = terminals.get(id);
  if (method === 'write') {
    await write(state.term, Buffer.from(message.data, 'base64'));
    state.offset = message.offset;
  } else if (method === 'resize') {
    state.term.resize(message.cols, message.rows);
  } else if (method === 'snapshot') {
    return snapshot(state);
  } else if (method === 'history') {
    const review = await restore(state.path, message.offset, message.sizes, 0);
    try { return snapshot(review); }
    finally { review.term.dispose(); }
  } else if (method === 'dispose') {
    state.term.dispose();
    terminals.delete(id);
  }
}

function reply(requestId, result, error) {
  const payload = Buffer.from(JSON.stringify({ requestId, result, ...(error ? { error } : {}) }));
  const header = Buffer.alloc(4);
  header.writeUInt32BE(payload.length);
  process.stdout.write(header);
  process.stdout.write(payload);
}

let queue = Promise.resolve();
readline.createInterface({ input: process.stdin }).on('line', line => {
  const message = JSON.parse(line);
  queue = queue.then(async () => {
    try {
      const result = await handle(message);
      if (message.requestId) reply(message.requestId, result);
    } catch (error) {
      if (message.requestId) reply(message.requestId, undefined, error.message);
      else throw error;
    }
  });
}).on('close', () => queue.then(() => {
  for (const state of terminals.values()) state.term.dispose();
}));
