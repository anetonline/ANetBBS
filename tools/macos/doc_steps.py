#!/usr/bin/env python3
"""Turn one section of a guide into a bash script of its commands.

    doc_steps.py docs/INSTALL-MACOS-MANUAL.md "Try it without root" > tryout.sh

Every ```sh block under the "## <section>" heading, up to the next
"## " heading, goes into the script in order, as the reader would type
them into one Terminal window. ```console blocks (downloads, a real
domain) are left out. A command ending in "# runs until you press
Ctrl-C" is started in the background, its pid appended to $DOC_PIDS,
its output to $DOC_LOG_DIR/<n>.log, as the reader would start it in a
second window.

The macOS CI job runs the result, so the guide's commands are the ones
tested.
"""
import re
import sys

FOREVER = '# runs until you press Ctrl-C'


def blocks(text, section):
    head = re.search(rf'^## {re.escape(section)}\s*$', text, re.M)
    if not head:
        raise SystemExit(f'no "## {section}" heading')
    rest = text[head.end():]
    nxt = re.search(r'^## ', rest, re.M)
    body = rest[:nxt.start()] if nxt else rest
    return re.findall(r'^```sh\n(.*?)^```\s*$', body, re.M | re.S)


def script(text, section):
    out = ['#!/bin/bash', f'# Generated from the guide section "{section}".',
           'set -euxo pipefail',
           ': "${DOC_PIDS:=/tmp/doc_steps.pids}" "${DOC_LOG_DIR:=/tmp}"']
    n = 0
    for block in blocks(text, section):
        for line in block.rstrip('\n').split('\n'):
            if line.rstrip().endswith(FOREVER):
                n += 1
                cmd = line.rstrip()[:-len(FOREVER)].rstrip()
                out.append(f'{cmd} > "$DOC_LOG_DIR/doc_bg_{n}.log" 2>&1 &')
                out.append('echo $! >> "$DOC_PIDS"')
            else:
                out.append(line)
    if len(out) == 4:
        raise SystemExit(f'no sh blocks under "## {section}"')
    return '\n'.join(out) + '\n'


if __name__ == '__main__':
    path, section = sys.argv[1], sys.argv[2]
    with open(path, encoding='utf-8') as f:
        sys.stdout.write(script(f.read(), section))
