"""Exercise the real ANetTerm page script with Node and a small DOM double.

Socket.IO and xterm are doubles here: the server's event order and actual TCP
closure are covered by the web-terminal session tests. The buttons implement
disabled click semantics, so the retry must go through the page's listener.
"""
from pathlib import Path
import shutil
import subprocess

from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader
import pytest


TEMPLATES = Path(__file__).resolve().parents[1] / 'anetbbs/templates'
NODE = shutil.which('node') or shutil.which('nodejs')

HARNESS = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const template = fs.readFileSync(process.argv[1], 'utf8');
const scripts = [...template.matchAll(/<script>\s*([\s\S]+?)<\/script>/g)];
assert.equal(scripts.length, 1, 'Run the terminal page controller itself');

const elements = new Map();
function element(id) {
    if (!elements.has(id)) {
        const match = template.match(new RegExp(`<[^>]+\\bid="${id}"[^>]*>`));
        assert.ok(match, `Missing DOM element: ${id}`);
        const listeners = new Map();
        elements.set(id, {
            disabled: /\sdisabled(?=\s|=|>)/.test(match[0]),
            value: '', checked: false, textContent: '',
            addEventListener: (name, callback) => listeners.set(name, callback),
            click() {
                if (!this.disabled) {
                    assert.ok(listeners.has('click'), `${id} has no click listener`);
                    listeners.get('click').call(this);
                }
            }
        });
    }
    return elements.get(id);
}

const connect = element('btnConnect');
const disconnect = element('btnDisconnect');
const status = element('status');
const localOnly = process.argv[3] === 'local';
if (!localOnly) {
    element('cfg_host').value = '127.0.0.1';
    element('cfg_port').value = '2233';
    element('cfg_proto').value = 'raw';
}

let screen = '', input, creates = 0, sockets = 0;
const outgoing = [], handlers = new Map();
const socket = {
    on: (name, handler) => handlers.set(name, handler),
    emit: (name, data) => outgoing.push([name, data === undefined ? null :
        JSON.parse(JSON.stringify(data))])
};
const term = {
    write: data => { screen += data; },
    reset: () => { screen = ''; },
    focus: () => {}
};
const server = (name, data) => {
    assert.ok(handlers.has(name), `No Socket.IO handler for ${name}`);
    handlers.get(name)(data);
};
const destination = port => ({host: '127.0.0.1', port, use_ssl: false,
    protocol: localOnly ? 'telnet' : 'raw'});
const openRequest = port => ['term_open', localOnly ? {} : destination(port)];

async function run() {
    vm.runInNewContext(scripts[0][1], {
        document: {getElementById: element, querySelectorAll: () => []},
        ANetTerm: {create: options => {
            creates++;
            input = options.onInput;
            return Promise.resolve(term);
        }},
        io: namespace => {
            assert.equal(namespace, '/term');
            sockets++;
            return socket;
        }
    }, {filename: process.argv[1], timeout: 1000});
    await Promise.resolve(); // ANetTerm.create's .then installs Socket.IO handlers.
    server('connect');
    connect.click();
    assert.deepEqual(outgoing, [openRequest(2233)]);
    server('term_connected', destination(2233));
    assert.equal(connect.disabled, true);
    assert.equal(disconnect.disabled, false);
    const connectedStatus = status.textContent;

    if (process.argv[2] === 'informational') {
        const message = 'Port 25 is not allowed for the web terminal.';
        server('term_error', {message});
        assert.ok(screen.includes(message), 'The informative error is visible');
        assert.equal(status.textContent, connectedStatus);
        assert.equal(connect.disabled, true);
        assert.equal(disconnect.disabled, false);
        connect.click(); // A disabled button cannot replace the healthy session.
        input('still connected');
        assert.deepEqual(outgoing, [
            openRequest(2233), ['term_input', {data: 'still connected'}]
        ]);
    } else {
        const message = 'Connect failed: Connection refused';
        server('term_error', {message});
        server('term_disconnected');
        assert.ok(screen.includes(message), 'Disconnect must leave the error visible');
        assert.equal(connect.disabled, false);
        assert.equal(disconnect.disabled, true);
        assert.equal(status.textContent, 'disconnected');
        disconnect.click();
        input('not on a closed socket');
        assert.deepEqual(outgoing, [openRequest(2233)]);

        const retryPort = localOnly ? 2233 : 2234;
        if (!localOnly) element('cfg_port').value = String(retryPort);
        connect.click(); // The same page and buttons, without a reload.
        assert.deepEqual(outgoing[1], openRequest(retryPort));
        server('term_connected', destination(retryPort));
        assert.equal(status.textContent, localOnly ? 'Connected to this BBS' :
            'connected to 127.0.0.1:2234 (raw)');
        assert.equal(connect.disabled, true);
        assert.equal(disconnect.disabled, false);
        input('retry key');
        assert.deepEqual(outgoing, [
            openRequest(2233),
            openRequest(retryPort),
            ['term_input', {data: 'retry key'}]
        ]);
    }
    assert.equal(creates, 1);
    assert.equal(sockets, 1);
}
run().catch(error => { console.error(error); process.exitCode = 1; });
'''


@pytest.mark.skipif(not NODE, reason='Node.js not installed')
@pytest.mark.parametrize(('scenario', 'mode'), [
    ('failed_replacement', 'external'),
    ('failed_replacement', 'local'),
    ('informational', 'external'),
])
def test_terminal_page_retry_controls(scenario, mode, tmp_path):
    loader = ChoiceLoader([DictLoader({
        'base.html': '{% block content %}{% endblock %}{% block extra_js %}{% endblock %}',
        '_anetterm_assets.html': '',
    }), FileSystemLoader(TEMPLATES)])
    template = Environment(loader=loader, autoescape=True).get_template('terminal/index.html')
    rendered = tmp_path / 'terminal.html'
    rendered.write_text(template.render(
        terminal_mode=mode, default_host='127.0.0.1', default_port=2233,
        t=lambda key, source: source), encoding='utf-8')
    result = subprocess.run([NODE, '-e', HARNESS, str(rendered), scenario, mode],
                            capture_output=True, text=True, encoding='utf-8', timeout=10)
    assert result.returncode == 0, result.stderr
