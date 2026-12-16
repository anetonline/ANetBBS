// Exercise the real inline client's connection state, without network or DOM.
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const template = fs.readFileSync(path.join(__dirname, '..', '..', 'anetbbs',
  'templates', 'terminal', 'index.html'), 'utf8');
const script = template.match(/<script>([\s\S]*?)<\/script>/)[1];
const cases = [];

for (const localOnly of [false, true]) {
  const elements = Object.create(null);
  for (const id of ['status', 'local_echo', 'xterm', 'term-toolbar', 'btnConnect',
    'btnDisconnect', 'cfg_host', 'cfg_port', 'cfg_ssl', 'cfg_proto']) {
    elements[id] = {disabled: false, checked: false,
      addEventListener(event, callback) { this[event] = callback; }};
  }
  elements.cfg_host.value = 'external.example';
  elements.cfg_port.value = '2234';
  elements.cfg_proto.value = 'telnet';
  const events = Object.create(null);
  const sent = [];
  let input;
  const socket = {on(event, callback) { events[event] = callback; },
    emit(event, payload) { sent.push({event, payload}); }};
  const terminal = {reset() {}, write() {}, focus() {}};
  const source = script.replace(/{{[\s\S]*?}}/g, expression => {
    if (expression.includes('terminal_mode')) return JSON.stringify(localOnly);
    if (expression.includes('terminal.local_connected')) return '"Connected to this BBS"';
    throw new Error('Unrecognised template expression: ' + expression);
  });
  vm.runInNewContext(source, {
    document: {getElementById: id => elements[id], querySelectorAll: () => []},
    ANetTerm: {create(options) { input = options.onInput;
      return {then(callback) { callback(terminal); }}; }},
    io: () => socket,
  });
  events.term_connected({host: 'external.example', port: 2234,
    use_ssl: false, protocol: 'telnet'});
  assert.strictEqual(elements.btnConnect.disabled, true);
  assert.strictEqual(elements.btnDisconnect.disabled, false);

  // Process loss may never deliver term_disconnected. Namespace reconnection
  // alone must not leave the old tab unable to start a new TCP connection.
  events.disconnect();
  assert.strictEqual(elements.btnConnect.disabled, false);
  assert.strictEqual(elements.btnDisconnect.disabled, true);
  input('lost keystrokes');
  assert.strictEqual(sent.length, 0);
  events.connect();
  assert.strictEqual(elements.status.textContent, 'ready');
  assert.strictEqual(sent.length, 0, 'must not automatically reopen any destination');

  elements.btnConnect.click();
  assert.strictEqual(sent[0].event, 'term_open');
  if (localOnly) assert.strictEqual(Object.keys(sent[0].payload).length, 0);
  else assert.strictEqual(sent[0].payload.host, 'external.example');
  events.term_connected({host: '127.0.0.1', port: 2233,
    use_ssl: false, protocol: 'telnet'});
  input('new input');
  assert.strictEqual(sent[1].event, 'term_input');
  assert.strictEqual(sent[1].payload.data, 'new input');
  assert.strictEqual(elements.btnConnect.disabled, true);
  cases.push(localOnly ? 'local' : 'external');
}
process.stdout.write(JSON.stringify({passed: cases, network_connections: 0}));
