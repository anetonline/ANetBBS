// Node checks for anetbbs/static/js/anetterm/syncterm.js, run by
// tests/test_web_terminal_client_js.py. Prints one JSON object of
// results; the Python side asserts on it.
'use strict';
const path = require('path');
const S = require(path.join(__dirname, '..', '..', 'anetbbs', 'static', 'js', 'anetterm', 'syncterm.js'));

const out = {};
const enc = (s) => Buffer.from(s, 'latin1');

// --- MD5 (RFC 1321 test vectors) -------------------------------------
out.md5 = [
  S.md5hex(enc('')),
  S.md5hex(enc('abc')),
  S.md5hex(enc('12345678901234567890123456789012345678901234567890123456789012345678901234567890')),
];

// --- base64 -------------------------------------------------------------
out.b64 = Buffer.from(S.b64decode('SGVs\nbG8s IHdvcmxkIQ==')).toString('latin1');

// --- APC splitting across chunk boundaries -----------------------------
function split(chunks) {
  const sp = new S.ApcSplitter();
  const parts = [];
  for (const c of chunks) parts.push(...sp.feed(c));
  // merge adjacent text for easy comparison
  const merged = [];
  for (const p of parts) {
    const last = merged[merged.length - 1];
    if (last && last.type === 'text' && p.type === 'text') last.data += p.data;
    else merged.push({ type: p.type, data: p.data });
  }
  return merged;
}
out.split_whole = split(['A\x1b[1mB\x1b_SyncTERM:C;L\x1b\\C']);
out.split_bytewise = split('A\x1b[1mB\x1b_SyncTERM:C;L\x1b\\C'.split(''));
out.split_esc_at_end = split(['X\x1b', '[0mY']);
out.split_aborted = split(['\x1b_junk\x1b[31mZ']);
out.split_two = split(['\x1b_one\x1b\\\x1b_two\x1b\\']);

// --- glob ---------------------------------------------------------------
const g = S.globToRegExp('mine/*.ppm');
out.glob = [g.test('mine/a.ppm'), g.test('mine/sub/a.ppm'), g.test('other/a.ppm'),
            S.globToRegExp('*').test('a/b'), S.globToRegExp('f?.p[bp]m').test('f1.pbm')];

// --- Netpbm ------------------------------------------------------------
const p6 = Buffer.concat([enc('P6\n# comment\n2 1\n255\n'), Buffer.from([255, 0, 0, 0, 0, 255])]);
const ppm = S.decodePPM(p6);
out.ppm = ppm && [ppm.width, ppm.height, Array.from(ppm.data)];
const p3 = S.decodePPM(enc('P3 1 1 15 15 0 15'));
out.ppm_p3 = p3 && Array.from(p3.data);
out.ppm_16bit = S.decodePPM(Buffer.concat([enc('P6 1 1 65535\n'), Buffer.alloc(6)]));
out.ppm_truncated = S.decodePPM(Buffer.concat([enc('P6 4 4 255\n'), Buffer.alloc(5)]));
out.ppm_huge = S.decodePPM(enc('P6 100000 100000 255\n'));
const p4 = S.decodePBM(Buffer.concat([enc('P4\n10 2\n'), Buffer.from([0b10100000, 0b01000000, 0xff, 0xc0])]));
out.pbm = p4 && [p4.width, p4.height, Array.from(p4.bits)];
const p1 = S.decodePBM(enc('P1\n3 1\n1 0 1'));
out.pbm_p1 = p1 && Array.from(p1.bits);
const packed = S.maskFromPacked(Buffer.from([0b10110000]), 2, 2);
out.mask_packed = packed && Array.from(packed.bits);

// --- option parsing (term.c draw_image_str_handler order) --------------
out.opts = S.parseOpts('SX=1;SY=2;DX=-5;ZX=2;FX;MBUF;dir/file.ppm', true,
  ['SX', 'SY', 'SW', 'SH', 'DX', 'DY', 'MX', 'MY', 'MW', 'MH', 'ZX', 'ZY']);
out.opts_unknown_starts_name = S.parseOpts('SX=1;LOGO;more', true, ['SX']).rest;

// --- blit semantics (bitmap_con.c) --------------------------------------
// 2x2 source: R G / B W
const src = { width: 2, height: 2, data: new Uint8ClampedArray([
  255, 0, 0, 255, 0, 255, 0, 255,
  0, 0, 255, 255, 255, 255, 255, 255]) };
function render(o, mask, sw, sh) {
  const opts = Object.assign({ sx: 0, sy: 0, sw: 2, sh: 2, dx: 0, dy: 0, mx: 0, my: 0, zx: 1, zy: 1, fx: false, fy: false }, o);
  const clip = S.blitClip(src, mask, opts, sw, sh);
  const dst = new Uint8ClampedArray(sw * sh * 4);
  if (clip) S.blitInto(dst, sw, 0, 0, src, mask, opts, clip);
  const px = [];
  for (let i = 0; i < sw * sh; i++) {
    const r = dst[i * 4], gg = dst[i * 4 + 1], b = dst[i * 4 + 2], a = dst[i * 4 + 3];
    px.push(a === 0 ? '.' : r && gg && b ? 'W' : r ? 'R' : gg ? 'G' : 'B');
  }
  return { clip, px: px.join('') };
}
out.blit_plain = render({}, null, 2, 2).px;
out.blit_flipx = render({ fx: true }, null, 2, 2).px;
out.blit_flipy = render({ fy: true }, null, 2, 2).px;
out.blit_zoom = render({ zx: 2, zy: 1 }, null, 4, 2).px;
out.blit_neg = render({ dx: -1, dy: 0 }, null, 2, 2);
out.blit_offscreen = render({ dx: 5 }, null, 2, 2).clip;
out.blit_mask = render({}, { width: 2, height: 2, bits: new Uint8Array([1, 0, 0, 1]) }, 2, 2).px;
// Mask sampling follows the flip, as in bitmap_blit_scaled.
out.blit_mask_flip = render({ fx: true, zx: 1, zy: 2 }, { width: 2, height: 2, bits: new Uint8Array([1, 0, 0, 1]) }, 2, 4).px;
out.blit_bad_source = render({ sx: 1, sw: 2 }, null, 2, 2).clip;

// --- the engine against a fake screen ---------------------------------
function fakeHost(jxlOk) {
  const h = {
    replies: [], blits: [], snapshots: [],
    reply(s) { h.replies.push(s); },
    screenSize() { return { w: 640, h: 400 }; },
    blit(img, mask, o, clip) { h.blits.push({ w: img.width, h: img.height, mask: !!mask, o: { dx: o.dx, dy: o.dy, sw: o.sw, sh: o.sh }, clip }); },
    snapshot(x, y, w, hh) { h.snapshots.push([x, y, w, hh]); return { width: w, height: hh, data: new Uint8ClampedArray(w * hh * 4) }; },
    decodeJXL() { return Promise.resolve(jxlOk ? src : null); },
    jxlSupported() { return Promise.resolve(!!jxlOk); },
  };
  return h;
}
const ppmB64 = Buffer.from(p6).toString('base64');
async function engineRun() {
  const h = fakeHost(true);
  const e = new S.Engine(h);
  e.handle('SyncTERM:C;S;game/a.ppm;' + ppmB64);
  e.handle('SyncTERM:C;S;game/b.ppm;' + ppmB64);
  e.handle('SyncTERM:C;S;../escape.ppm;' + ppmB64);
  e.handle('SyncTERM:C;L;game/a*');
  e.handle('SyncTERM:C;L');
  e.handle('SyncTERM:C;DrawPPM;DX=8;DY=16;game/a.ppm');
  e.handle('SyncTERM:C;DrawPPM;DX=8;DY=16;missing.ppm');
  e.handle('SyncTERM:C;DrawPPMBlob;ZX=3;' + ppmB64);
  e.handle('SyncTERM:C;LoadPPM;B=1;game/b.ppm');
  e.handle('SyncTERM:C;LoadPBMBlob;' + Buffer.from('P1 2 1 1 0').toString('base64'));
  e.handle('SyncTERM:P;Paste;SX=0;SY=0;SW=2;SH=1;DX=100;DY=200;MBUF;B=1');
  e.handle('SyncTERM:P;Paste;B=0');                         // empty buffer: nothing
  e.handle('SyncTERM:P;Copy;X=10;Y=20;W=30;H=40;B=0');
  e.handle('SyncTERM:P;Paste;DX=1;B=0');
  e.handle('SyncTERM:P;Copy;B=0');                           // whole screen
  e.handle('SyncTERM:C;LoadPPM;B=7;game/a.ppm');            // bad buffer ignored
  e.handle('NotSyncTERM:C;L');
  e.handle('SyncTERM:VER');                                   // not answered
  await e.handle('SyncTERM:Q;JXL');
  await e.handle('SyncTERM:C;DrawJXLBlob;DX=4;' + ppmB64);
  const noJxl = new S.Engine(fakeHost(false));
  await noJxl.handle('SyncTERM:Q;JXL');
  out.engine = { replies: h.replies, blits: h.blits, snapshots: h.snapshots,
                 noJxlReply: noJxl.host.replies, cacheNames: Array.from(e.cache.keys()) };
}

engineRun().then(() => {
  process.stdout.write(JSON.stringify(out));
}, (err) => {
  process.stdout.write(JSON.stringify({ error: String(err && err.stack || err) }));
});
