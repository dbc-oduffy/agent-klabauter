// Node side of node_host.py: one long-lived process that runs each request's script in a fresh
// worker thread. Start it with --experimental-vm-modules --no-warnings.
// One JSON object per line: requests on stdin, replies on stdout, payload bytes in base64.
'use strict';

const fs = require('fs');
const path = require('path');
const util = require('util');
const vm = require('vm');
const readline = require('readline');
const { Worker, MessageChannel, SHARE_ENV } = require('worker_threads');

// Runs inside the worker, serialized with toString(): it may reference nothing from this module.
function workerMain() {
  const fs = require('fs');
  const path = require('path');
  const util = require('util');
  const vm = require('vm');
  const Module = require('module');
  const { Readable } = require('stream');
  const { pathToFileURL } = require('url');
  const { workerData } = require('worker_threads');
  const { form, source, args, inputType, stdinPort } = workerData;

  const input = workerData.input === null ? null : Buffer.from(workerData.input, 'base64');
  let cursor = 0;
  const isStdin = (file) => file === 0 || file === '/dev/stdin';
  const held = () => {
    if (input === null) throw new Error('node host: a streaming script cannot read fd 0 synchronously');
    return input;
  };
  const takeAll = (options) => {
    const rest = held().subarray(cursor);
    cursor += rest.length;
    const encoding = typeof options === 'string' ? options : options && options.encoding;
    return encoding ? rest.toString(encoding) : Buffer.from(rest);
  };
  const { readFileSync, readFile, readSync } = fs;
  fs.readFileSync = function (file, options) {
    return isStdin(file) ? takeAll(options) : readFileSync.apply(this, arguments);
  };
  fs.readFile = function (file, options, callback) {
    if (!isStdin(file)) return readFile.apply(this, arguments);
    const done = typeof options === 'function' ? options : callback;
    process.nextTick(() => done(null, takeAll(typeof options === 'function' ? undefined : options)));
  };
  fs.readSync = function (fd, buffer, offset, length) {
    if (fd !== 0) return readSync.apply(this, arguments);
    if (offset !== null && typeof offset === 'object') ({ offset, length } = offset);
    offset = offset || 0;
    if (length === undefined || length === null) length = buffer.byteLength - offset;
    const count = held().copy(buffer, offset, cursor, cursor + length);
    cursor += count;
    return count;
  };
  Module.syncBuiltinESMExports();

  // A stdin that holds the event loop open only while the script is reading it.
  let stdin;
  Object.defineProperty(process, 'stdin', {
    configurable: true,
    enumerable: true,
    get() {
      if (stdin) return stdin;
      stdin = new Readable({
        read() {
          // A paused stream still reads ahead; only a consumer may keep the worker alive.
          if (!this.isPaused() || this.listenerCount('readable')) stdinPort.ref();
        },
        destroy(error, callback) {
          stdinPort.close();
          callback(error);
        },
      });
      stdin.fd = 0;
      stdinPort.on('message', (chunk) => {
        stdinPort.unref();
        if (chunk === null) stdinPort.close();
        stdin.push(chunk === null ? null : Buffer.from(chunk, 'base64'));
      });
      stdinPort.unref();
      stdin.on('pause', () => stdinPort.unref());
      // 'resume' is emitted a tick late, possibly after the consumer has paused again.
      stdin.on('resume', () => { if (!stdin.readableEnded && !stdin.isPaused()) stdinPort.ref(); });
      return stdin;
    },
  });

  process.on('uncaughtExceptionMonitor', (error) => {
    if (process.listenerCount('uncaughtException') || process.hasUncaughtExceptionCaptureCallback()) return;
    process.stderr.write(`${typeof error === 'string' ? error : util.inspect(error)}\n`);
  });

  let unsettled = false;
  process.on('exit', (code) => { if (unsettled && code === 0) process.exitCode = 13; });

  const head = form === 'stdin' ? ['-'] : form === 'file' ? [path.resolve(workerData.file)] : [];
  process.argv.splice(1, Infinity, ...head, ...args);

  if (form === 'file') {
    Module.runMain();
    return;
  }

  const name = form === 'stdin' ? '[stdin]' : '[eval]';
  const compiles = (Compile) => {
    try {
      new Compile(source);
      return true;
    } catch (error) {
      if (error.name !== 'SyntaxError') throw error;
      return false;
    }
  };
  const asModule = inputType === 'module'
    || (inputType === null && !compiles(vm.Script) && compiles(vm.SourceTextModule));

  if (asModule) {
    // Appended after conversion: native leaves the brackets unescaped.
    const url = `${pathToFileURL(process.cwd()).href.replace(/\/$/, '')}/[eval1]`;
    Module.registerHooks({
      resolve: (specifier, context, next) => (
        specifier === url ? { url, shortCircuit: true } : next(specifier, context)),
      load: (target, context, next) => (
        target === url ? { format: 'module', source, shortCircuit: true } : next(target, context)),
    });
    unsettled = true;
    import(url).then(
      () => { unsettled = false; },
      (error) => { unsettled = false; process.nextTick(() => { throw error; }); },
    );
    return;
  }

  const own = new Module(name);
  own.paths = Module._nodeModulePaths(process.cwd());
  Object.assign(globalThis, {
    module: own,
    exports: own.exports,
    require: Module.createRequire(path.join(process.cwd(), name)),
    __filename: name,
    __dirname: '.',
  });
  vm.runInThisContext(source, {
    filename: name,
    importModuleDynamically: vm.constants.USE_MAIN_CONTEXT_DEFAULT_LOADER,
  });
}

const HOME = process.cwd();
const BASE_ENV = { ...process.env };
const running = new Map();

function send(message) {
  process.stdout.write(`${JSON.stringify(message)}\n`);
}

function done(id, code, stdout, stderr) {
  send({ id, type: 'done', code, stdout: stdout.toString('base64'), stderr: stderr.toString('base64') });
}

function setEnv(env) {
  for (const key of Object.keys(process.env)) delete process.env[key];
  Object.assign(process.env, env);
}

// Compile only, never run.
function check(request) {
  let filename = '[stdin]';
  let source;
  if (request.file === null) {
    source = Buffer.from(request.input || '', 'base64').toString('utf8');
  } else {
    filename = path.resolve(request.file);
    source = fs.readFileSync(filename, 'utf8');
  }
  source = source.replace(/^#!.*/, '');
  const script = () => vm.compileFunction(
    source, ['exports', 'require', 'module', '__filename', '__dirname'], { filename });
  const esm = () => new vm.SourceTextModule(source, { identifier: filename });
  if (request.file === null) return request.inputType === 'module' ? esm() : script();
  if (filename.endsWith('.mjs')) return esm();
  if (filename.endsWith('.cjs')) return script();
  try {
    return script();
  } catch (error) {
    try {
      return esm();
    } catch {
      throw error;
    }
  }
}

function start(request) {
  const { id, streaming } = request;
  const empty = Buffer.alloc(0);
  if (request.form === 'version') {
    done(id, 0, Buffer.from(`${process.version}\n`), empty);
    return;
  }
  const restore = () => {
    process.chdir(HOME);
    setEnv(BASE_ENV);
  };
  const fail = (error) => done(id, 1, empty, Buffer.from(`${util.inspect(error)}\n`));
  let worker;
  let port;
  try {
    setEnv(request.env);
    process.chdir(request.cwd);
    if (request.form === 'check') {
      try {
        check(request);
        done(id, 0, empty, empty);
      } finally {
        restore();
      }
      return;
    }
    const fromStdin = request.form === 'stdin';
    const channel = new MessageChannel();
    port = channel.port1;
    let { input } = request;
    if (fromStdin) input = '';
    if (input === null && !streaming) input = '';
    if (!streaming || fromStdin) {
      if (input) port.postMessage(input);
      port.postMessage(null);
    }
    worker = new Worker(`(${workerMain.toString()})();`, {
      eval: true,
      env: SHARE_ENV,
      stdout: true,
      stderr: true,
      workerData: {
        form: request.form,
        source: fromStdin ? Buffer.from(request.input || '', 'base64').toString('utf8') : request.source,
        file: request.file,
        args: request.args,
        inputType: request.inputType,
        input: streaming && !fromStdin ? null : input,
        stdinPort: channel.port2,
      },
      transferList: [channel.port2],
    });
  } catch (error) {
    restore();
    fail(error);
    return;
  }

  const chunks = { stdout: [], stderr: [] };
  const ended = Object.keys(chunks).map((stream) => new Promise((resolve) => {
    worker[stream].on('data', (data) => {
      if (streaming) send({ id, type: 'out', stream, data: data.toString('base64') });
      else chunks[stream].push(data);
    });
    worker[stream].on('end', resolve);
  }));
  let uncaught = null;
  worker.on('error', (error) => { uncaught = error; });
  const exited = new Promise((resolve) => worker.on('exit', resolve));
  running.set(id, { worker, port });

  Promise.all([exited, ...ended]).then(([code]) => {
    running.delete(id);
    port.close();
    const stderr = Buffer.concat(chunks.stderr);
    let tail = empty;
    // The worker prints its own uncaught errors; this covers one that died before it could.
    if (uncaught && !streaming && stderr.length === 0) {
      tail = Buffer.from(`${(uncaught && uncaught.stack) || String(uncaught)}\n`);
    }
    restore();
    done(id, code, Buffer.concat(chunks.stdout), Buffer.concat([stderr, tail]));
  });
}

// Module.registerHooks arrived in node 22.15 and 23.5; without it node_host.py runs every script natively.
send({ id: 0, type: 'hello', able: typeof require('module').registerHooks === 'function' });

const lines = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
lines.on('line', (line) => {
  const request = JSON.parse(line);
  if (request.op === 'run') {
    start(request);
    return;
  }
  const active = running.get(request.id);
  if (!active) return;
  if (request.op === 'kill') active.worker.terminate();
  else if (request.op === 'stdin') active.port.postMessage(request.data);
  else if (request.op === 'stdin_end') active.port.postMessage(null);
});
lines.on('close', () => process.exit(0));
