/*
 * ANetTerm -- SyncTERM/CTerm protocol pieces with no DOM dependency.
 *
 * Implements the SyncTERM Application Program Commands (APC) that BBS
 * software uses for pixel graphics, as documented in SyncTERM's
 * cterm.adoc and implemented in src/syncterm/term.c (apc_handler,
 * draw_image_str_handler, load_image_str_handler, paste_pixmap,
 * copy_pixmap) and src/conio/bitmap_con.c (bitmap_blitpixels):
 *
 *   SyncTERM:C;S;<name>;<base64>           store a file in the cache
 *   SyncTERM:C;L[;<glob>]                  list cache (name TAB md5)
 *   SyncTERM:C;DrawPPM|DrawJXL;<opts>;<name>
 *   SyncTERM:C;DrawPPMBlob|DrawJXLBlob;<opts>;<base64>
 *   SyncTERM:C;LoadPPM|LoadJXL;B=n;<name>  load into pixel buffer 0/1
 *   SyncTERM:C;LoadPPMBlob|LoadJXLBlob;B=n;<base64>
 *   SyncTERM:C;LoadPBM;<name> / LoadPBMBlob;<base64>   mask buffer
 *   SyncTERM:P;Copy;<opts> / SyncTERM:P;Paste;<opts>
 *   SyncTERM:Q;JXL                         JXL support query
 *
 * Pixel space is SyncTERM's: 8x16 character cells, so an 80x25 screen
 * is 640x400. The browser layer (anetterm.js) maps that onto whatever
 * size the terminal is drawn at.
 *
 * Exposed as window.ANetSyncTERM in a browser and module.exports under
 * Node (used by tests/test_web_terminal_client_js.py).
 */
(function (root, factory) {
  'use strict';
  var mod = factory();
  if (typeof module === 'object' && module.exports) {
    module.exports = mod;
  } else {
    root.ANetSyncTERM = mod;
  }
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var CELL_W = 8;
  var CELL_H = 16;

  // Limits: a BBS is untrusted input. One APC string, one decoded image
  // and the whole in-memory cache are each bounded.
  var MAX_APC = 32 * 1024 * 1024;        // characters in one APC string
  var MAX_PIXELS = 4096 * 4096;          // per decoded image
  var MAX_CACHE_BYTES = 64 * 1024 * 1024;
  var MAX_CACHE_FILES = 2048;
  var MAX_NAME = 255;

  /* ---------------------------------------------------------------- *
   * APC splitter: pulls ESC _ ... ESC \ strings out of the stream.   *
   * xterm.js parses APC but throws the contents away, so the client  *
   * has to take them out before the text reaches xterm.              *
   * ---------------------------------------------------------------- */
  function ApcSplitter() {
    this.state = 0;   // 0 text, 1 saw ESC in text, 2 in APC, 3 saw ESC in APC
    this.buf = [];
    this.len = 0;
    this.overflow = false;
  }

  // Returns a list of {type:'text', data} / {type:'apc', data} in order.
  ApcSplitter.prototype.feed = function (s) {
    var out = [];
    var i = 0;
    var n = s.length;
    var textStart = 0;
    var self = this;

    function pushText(a, b) {
      if (b > a) out.push({ type: 'text', data: s.substring(a, b) });
    }
    function apcAppend(str) {
      if (self.overflow) return;
      if (self.len + str.length > MAX_APC) {
        self.overflow = true;
        self.buf = [];
        self.len = 0;
        return;
      }
      self.buf.push(str);
      self.len += str.length;
    }
    function apcEnd() {
      if (!self.overflow) out.push({ type: 'apc', data: self.buf.join('') });
      self.buf = [];
      self.len = 0;
      self.overflow = false;
    }

    while (i < n) {
      if (this.state === 0) {
        var e = s.indexOf('\x1b', i);
        if (e < 0) { i = n; break; }
        if (e + 1 < n) {
          if (s.charCodeAt(e + 1) === 0x5f) {          // ESC _
            pushText(textStart, e);
            this.state = 2;
            i = e + 2;
            continue;
          }
          i = e + 1;
          continue;
        }
        // ESC is the last character of this chunk: hold it back.
        pushText(textStart, e);
        this.state = 1;
        i = n;
        textStart = n;
        break;
      } else if (this.state === 1) {
        if (s.charCodeAt(i) === 0x5f) {
          this.state = 2;
          i += 1;
        } else {
          // Not an APC: give the held ESC back to the text stream.
          out.push({ type: 'text', data: '\x1b' });
          this.state = 0;
          textStart = i;
        }
      } else if (this.state === 2) {
        var esc = s.indexOf('\x1b', i);
        if (esc < 0) { apcAppend(s.substring(i)); i = n; break; }
        apcAppend(s.substring(i, esc));
        i = esc + 1;
        this.state = 3;
      } else {   // state 3: ESC inside APC
        if (s.charCodeAt(i) === 0x5c) {            // ESC \ = ST
          apcEnd();
          i += 1;
          this.state = 0;
          textStart = i;
        } else {
          // ESC not followed by '\': ECMA-48 says the string is
          // aborted. Drop it and let the ESC start a new sequence.
          this.buf = []; this.len = 0; this.overflow = false;
          this.state = 0;
          if (i === 0) { out.push({ type: 'text', data: '\x1b' }); textStart = 0; }
          else textStart = i - 1;
        }
      }
    }
    if (this.state === 0) pushText(textStart, n);
    return out;
  };

  /* ---------------------------------------------------------------- *
   * Small helpers: base64, MD5, glob                                  *
   * ---------------------------------------------------------------- */
  var B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
  var B64_REV = new Int16Array(256);
  (function () {
    for (var k = 0; k < 256; k++) B64_REV[k] = -1;
    for (var j = 0; j < 64; j++) B64_REV[B64.charCodeAt(j)] = j;
    B64_REV[0x2d] = 62; B64_REV[0x5f] = 63;   // tolerate URL-safe input
  })();

  // Lenient decoder (skips whitespace and anything not in the alphabet,
  // like SyncTERM's b64_decode). Returns a Uint8Array.
  function b64decode(str) {
    var out = new Uint8Array(Math.floor(str.length * 3 / 4) + 3);
    var o = 0, acc = 0, bits = 0;
    for (var i = 0; i < str.length; i++) {
      var c = str.charCodeAt(i);
      if (c === 0x3d) break;                       // '=' padding
      var v = c < 256 ? B64_REV[c] : -1;
      if (v < 0) continue;
      acc = (acc << 6) | v;
      bits += 6;
      if (bits >= 8) {
        bits -= 8;
        out[o++] = (acc >> bits) & 0xff;
      }
    }
    return out.subarray(0, o);
  }

  // MD5 (RFC 1321) of a Uint8Array, as lowercase hex. SyncTERM's cache
  // listing reports MD5 sums and doors compare them before uploading.
  var MD5_S = [7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22,
    5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20,
    4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23,
    6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21];
  var MD5_K = new Int32Array(64);
  for (var mk = 0; mk < 64; mk++) {
    MD5_K[mk] = Math.floor(Math.abs(Math.sin(mk + 1)) * 4294967296) | 0;
  }
  function md5hex(bytes) {
    var len = bytes.length;
    var nblk = ((len + 8) >>> 6) + 1;
    var words = new Int32Array(nblk * 16);
    for (var i = 0; i < len; i++) words[i >> 2] |= bytes[i] << ((i % 4) * 8);
    words[len >> 2] |= 0x80 << ((len % 4) * 8);
    words[nblk * 16 - 2] = (len * 8) | 0;
    words[nblk * 16 - 1] = Math.floor(len / 536870912) | 0;
    var a0 = 0x67452301, b0 = 0xefcdab89 | 0, c0 = 0x98badcfe | 0, d0 = 0x10325476;
    for (var blk = 0; blk < nblk; blk++) {
      var A = a0, B = b0, C = c0, D = d0, base = blk * 16;
      for (var r = 0; r < 64; r++) {
        var F, g;
        if (r < 16) { F = (B & C) | (~B & D); g = r; }
        else if (r < 32) { F = (D & B) | (~D & C); g = (5 * r + 1) % 16; }
        else if (r < 48) { F = B ^ C ^ D; g = (3 * r + 5) % 16; }
        else { F = C ^ (B | ~D); g = (7 * r) % 16; }
        var tmp = D;
        D = C;
        C = B;
        var x = (A + F + MD5_K[r] + words[base + g]) | 0;
        B = (B + ((x << MD5_S[r]) | (x >>> (32 - MD5_S[r])))) | 0;
        A = tmp;
      }
      a0 = (a0 + A) | 0; b0 = (b0 + B) | 0; c0 = (c0 + C) | 0; d0 = (d0 + D) | 0;
    }
    var hex = '';
    [a0, b0, c0, d0].forEach(function (w) {
      for (var q = 0; q < 4; q++) {
        var byte = (w >>> (q * 8)) & 0xff;
        hex += (byte < 16 ? '0' : '') + byte.toString(16);
      }
    });
    return hex;
  }

  // glob(3)-style match: * and ? never cross '/', [...] classes.
  function globToRegExp(pat) {
    var re = '^';
    for (var i = 0; i < pat.length; i++) {
      var c = pat[i];
      if (c === '*') re += '[^/]*';
      else if (c === '?') re += '[^/]';
      else if (c === '[') {
        var j = pat.indexOf(']', i + 2);
        if (j < 0) { re += '\\['; continue; }
        var body = pat.substring(i + 1, j).replace(/\\/g, '\\\\');
        if (body[0] === '!') body = '^' + body.substring(1);
        re += '[' + body + ']';
        i = j;
      } else re += c.replace(/[.+^${}()|\\\/]/g, '\\$&');
    }
    return new RegExp(re + '$');
  }

  /* ---------------------------------------------------------------- *
   * Netpbm decoders (PPM P3/P6, PBM P1/P4)                            *
   * ---------------------------------------------------------------- */
  function PnmReader(bytes) { this.b = bytes; this.p = 0; }
  PnmReader.prototype.skipWs = function () {
    var b = this.b;
    while (this.p < b.length) {
      var c = b[this.p];
      if (c === 0x23) {                         // '#' comment to EOL
        while (this.p < b.length && b[this.p] !== 0x0a && b[this.p] !== 0x0d) this.p++;
      } else if (c === 0x20 || c === 0x09 || c === 0x0a || c === 0x0d || c === 0x0b || c === 0x0c) {
        this.p++;
      } else break;
    }
  };
  PnmReader.prototype.int = function () {
    this.skipWs();
    var v = 0, digits = 0, b = this.b;
    while (this.p < b.length && b[this.p] >= 0x30 && b[this.p] <= 0x39) {
      v = v * 10 + (b[this.p] - 0x30);
      this.p++;
      if (++digits > 9) return -1;
    }
    return digits ? v : -1;
  };

  // Returns {width, height, data: Uint8ClampedArray RGBA} or null.
  function decodePPM(bytes) {
    if (!bytes || bytes.length < 3 || bytes[0] !== 0x50) return null;
    var kind = bytes[1];
    if (kind !== 0x36 && kind !== 0x33) return null;        // P6 / P3
    var r = new PnmReader(bytes);
    r.p = 2;
    var w = r.int(), h = r.int(), max = r.int();
    if (w <= 0 || h <= 0 || max <= 0 || max > 255 || w * h > MAX_PIXELS) return null;
    var out = new Uint8ClampedArray(w * h * 4);
    var n = w * h, i, o;
    if (kind === 0x36) {
      r.p++;                                  // single whitespace after maxval
      if (r.p + n * 3 > bytes.length) return null;
      for (i = 0, o = 0; i < n; i++, o += 4) {
        var q = r.p + i * 3;
        out[o] = bytes[q] * 255 / max;
        out[o + 1] = bytes[q + 1] * 255 / max;
        out[o + 2] = bytes[q + 2] * 255 / max;
        out[o + 3] = 255;
      }
    } else {
      for (i = 0, o = 0; i < n; i++, o += 4) {
        var rr = r.int(), gg = r.int(), bb = r.int();
        if (rr < 0 || gg < 0 || bb < 0) return null;
        out[o] = rr * 255 / max;
        out[o + 1] = gg * 255 / max;
        out[o + 2] = bb * 255 / max;
        out[o + 3] = 255;
      }
    }
    return { width: w, height: h, data: out };
  }

  // Returns {width, height, bits: Uint8Array (1 = draw)} or null.
  // PBM "1" is black, and SyncTERM draws where the mask is black.
  function decodePBM(bytes) {
    if (!bytes || bytes.length < 3 || bytes[0] !== 0x50) return null;
    var kind = bytes[1];
    if (kind !== 0x34 && kind !== 0x31) return null;        // P4 / P1
    var r = new PnmReader(bytes);
    r.p = 2;
    var w = r.int(), h = r.int();
    if (w <= 0 || h <= 0 || w * h > MAX_PIXELS) return null;
    var bits = new Uint8Array(w * h);
    var x, y;
    if (kind === 0x34) {
      r.p++;
      var stride = (w + 7) >> 3;
      if (r.p + stride * h > bytes.length) return null;
      for (y = 0; y < h; y++) {
        for (x = 0; x < w; x++) {
          var byte = bytes[r.p + y * stride + (x >> 3)];
          bits[y * w + x] = (byte >> (7 - (x & 7))) & 1;
        }
      }
    } else {
      var k = 0;
      while (k < w * h) {
        r.skipWs();
        if (r.p >= bytes.length) return null;
        var c = bytes[r.p++];
        if (c === 0x30 || c === 0x31) bits[k++] = c - 0x30;
        else return null;
      }
    }
    return { width: w, height: h, bits: bits };
  }

  // MASK=<base64>: tightly packed, row-major, MSB first, no row padding.
  function maskFromPacked(bytes, w, h) {
    if (w <= 0 || h <= 0 || w * h > MAX_PIXELS || bytes.length < ((w * h + 7) >> 3)) return null;
    var bits = new Uint8Array(w * h);
    for (var pos = 0; pos < w * h; pos++) {
      bits[pos] = (bytes[pos >> 3] >> (7 - (pos & 7))) & 1;
    }
    return { width: w, height: h, bits: bits };
  }

  /* ---------------------------------------------------------------- *
   * Blit (bitmap_con.c bitmap_blitpixels semantics)                   *
   * ---------------------------------------------------------------- */
  // Validates and clips; returns the clip rect {x,y,w,h} in screen
  // pixels, or null when nothing is drawn.
  function blitClip(img, mask, o, screenW, screenH) {
    if (!img || o.sw === 0 || o.sh === 0 || o.zx === 0 || o.zy === 0) return null;
    if (o.sx >= img.width || o.sy >= img.height) return null;
    if (o.sw > img.width - o.sx || o.sh > img.height - o.sy) return null;
    if (mask) {
      if (o.mx >= mask.width || o.my >= mask.height) return null;
      if (o.sw > mask.width - o.mx || o.sh > mask.height - o.my) return null;
    }
    var left = o.dx, top = o.dy;
    var right = left + o.sw * o.zx, bottom = top + o.sh * o.zy;
    if (right <= 0 || bottom <= 0 || left >= screenW || top >= screenH) return null;
    if (left < 0) left = 0;
    if (top < 0) top = 0;
    if (right > screenW) right = screenW;
    if (bottom > screenH) bottom = screenH;
    if (left >= right || top >= bottom) return null;
    return { x: left, y: top, w: right - left, h: bottom - top };
  }

  // Draws img into dst (RGBA, dstW wide) whose top-left is screen pixel
  // (originX, originY). clip must come from blitClip and lie inside dst.
  function blitInto(dst, dstW, originX, originY, img, mask, o, clip) {
    var flipX = !!o.fx, flipY = !!o.fy;
    for (var y = 0; y < clip.h; y++) {
      var relY = Math.floor((clip.y - o.dy + y) / o.zy);
      if (flipY) relY = o.sh - 1 - relY;
      var srcRow = (o.sy + relY) * img.width;
      var dstRow = (clip.y + y - originY) * dstW;
      for (var x = 0; x < clip.w; x++) {
        var relX = Math.floor((clip.x - o.dx + x) / o.zx);
        if (flipX) relX = o.sw - 1 - relX;
        if (mask && !mask.bits[(o.my + relY) * mask.width + o.mx + relX]) continue;
        var s = (srcRow + o.sx + relX) * 4;
        var d = (dstRow + clip.x + x - originX) * 4;
        dst[d] = img.data[s];
        dst[d + 1] = img.data[s + 1];
        dst[d + 2] = img.data[s + 2];
        dst[d + 3] = 255;
      }
    }
  }

  /* ---------------------------------------------------------------- *
   * Option parsing, matching term.c's loops                           *
   * ---------------------------------------------------------------- */
  // Splits "<verb>;opt;opt;...;<rest>" the way draw_image_str_handler
  // does: known options are consumed until the first one that isn't,
  // and everything after that ';' is the filename or base64 blob.
  // withRest=false (Paste/Copy) means every field must be an option.
  function parseOpts(str, withRest, allowed) {
    var o = { sx: 0, sy: 0, sw: 0, sh: 0, dx: 0, dy: 0, mx: 0, my: 0, mw: 0, mh: 0,
              zx: 1, zy: 1, fx: false, fy: false, b: 0, x: 0, y: 0, w: 0, h: 0,
              mfile: null, maskb64: null, mbuf: false, rest: null };
    var pos = 0;
    while (pos < str.length) {
      var semi = str.indexOf(';', pos);
      var field = semi < 0 ? str.substring(pos) : str.substring(pos, semi);
      var m = /^([A-Z]+)(=(-?\d*))?$/.exec(field);
      var key = m ? m[1] : null;
      if (m && key === 'FX') { o.fx = true; }
      else if (m && key === 'FY') { o.fy = true; }
      else if (m && key === 'MBUF') { o.mbuf = true; o.mfile = null; o.maskb64 = null; }
      else if (!m && /^MFILE=/.test(field)) { o.mfile = field.substring(6); o.mbuf = false; o.maskb64 = null; }
      else if (!m && /^MASK=/.test(field)) { o.maskb64 = field.substring(5); o.mbuf = false; o.mfile = null; }
      else if (m && m[2] && allowed.indexOf(key) >= 0) {
        var v = parseInt(m[3] || '0', 10);
        if (isNaN(v)) v = 0;
        if (key !== 'DX' && key !== 'DY' && v < 0) v = 0;
        o[key.toLowerCase()] = v;
      } else {
        if (withRest) { o.rest = str.substring(pos); return o; }
        return o;
      }
      if (semi < 0) { pos = str.length; break; }
      pos = semi + 1;
    }
    if (withRest) o.rest = null;
    return o;
  }

  var DRAW_KEYS = ['SX', 'SY', 'SW', 'SH', 'DX', 'DY', 'MX', 'MY', 'MW', 'MH', 'ZX', 'ZY'];
  var PASTE_KEYS = DRAW_KEYS.concat(['B']);
  var COPY_KEYS = ['X', 'Y', 'W', 'H', 'B'];

  /* ---------------------------------------------------------------- *
   * The engine                                                        *
   * ---------------------------------------------------------------- */
  // host: {
  //   reply(str)                      send bytes back to the BBS
  //   screenSize() -> {w, h}           in SyncTERM pixels
  //   blit(img, mask, opts, clip)      draw on the screen
  //   snapshot(x, y, w, h) -> img      read screen pixels (for Copy)
  //   decodeJXL(bytes) -> Promise<img|null>
  //   jxlSupported() -> Promise<bool>
  // }
  function Engine(host) {
    this.host = host;
    this.cache = new Map();          // name -> {bytes, md5}
    this.cacheBytes = 0;
    this.pixbuf = [null, null];
    this.maskbuf = null;
  }

  Engine.prototype.reset = function () {
    this.pixbuf = [null, null];
    this.maskbuf = null;
  };

  Engine.prototype.clearCache = function () {
    this.cache.clear();
    this.cacheBytes = 0;
  };

  Engine.prototype._store = function (name, bytes) {
    if (!name || name.length > MAX_NAME || /(^|\/)\.\.(\/|$)/.test(name) || name[0] === '/') return;
    var old = this.cache.get(name);
    if (old) { this.cacheBytes -= old.bytes.length; this.cache.delete(name); }
    if (bytes.length > MAX_CACHE_BYTES) return;
    // Evict oldest entries (Map keeps insertion order) to stay in bounds.
    while (this.cache.size && (this.cacheBytes + bytes.length > MAX_CACHE_BYTES ||
                               this.cache.size >= MAX_CACHE_FILES)) {
      var first = this.cache.keys().next().value;
      this.cacheBytes -= this.cache.get(first).bytes.length;
      this.cache.delete(first);
    }
    this.cache.set(name, { bytes: bytes, md5: null });
    this.cacheBytes += bytes.length;
  };

  Engine.prototype._list = function (pattern) {
    var re = globToRegExp(pattern || '*');
    var out = 'SyncTERM:C;L\n';
    this.cache.forEach(function (ent, name) {
      if (re.test(name)) {
        if (!ent.md5) ent.md5 = md5hex(ent.bytes);
        // term.c sends getfname(path): the base name only, without the
        // directory part ("graphics.ppm", not "minesweeper/graphics.ppm").
        // Doors match on exactly that (minesweeper.js: /\ngraphics.ppm\t/).
        out += name.substring(name.lastIndexOf('/') + 1) + '\t' + ent.md5 + '\n';
      }
    });
    this.host.reply('\x1b_' + out + '\x1b\\');
  };

  Engine.prototype._file = function (name) {
    var ent = name ? this.cache.get(name) : null;
    return ent ? ent.bytes : null;
  };

  // kind: 'ppm' | 'jxl'. Returns a Promise of an image or null.
  Engine.prototype._decode = function (kind, bytes) {
    if (!bytes) return Promise.resolve(null);
    if (kind === 'ppm') return Promise.resolve(decodePPM(bytes));
    return this.host.decodeJXL(bytes).then(function (img) {
      if (!img || img.width * img.height > MAX_PIXELS) return null;
      return img;
    }, function () { return null; });
  };

  Engine.prototype._maskFor = function (o) {
    if (o.mbuf) return this.maskbuf;
    if (o.mfile) {
      var mf = decodePBM(this._file(o.mfile));
      return mf || false;                       // false = invalid, abort
    }
    if (o.maskb64 !== null) {
      // term.c: MW/MH default to SW/SH for an inline mask.
      return { b64: o.maskb64 };
    }
    return null;
  };

  Engine.prototype._draw = function (img, o) {
    if (!img) return;
    if (o.sw === 0) o.sw = img.width - o.sx;
    if (o.sh === 0) o.sh = img.height - o.sy;
    var mask = this._maskFor(o);
    if (mask === false) return;
    if (mask && mask.b64 !== undefined) {
      var mw = o.mw || o.sw, mh = o.mh || o.sh;
      mask = maskFromPacked(b64decode(mask.b64), mw, mh);
      if (!mask) return;
    }
    var scr = this.host.screenSize();
    var clip = blitClip(img, mask, o, scr.w, scr.h);
    if (clip) this.host.blit(img, mask, o, clip);
  };

  // Handles one APC string. Returns a Promise when the command needs
  // async work (JXL decode), otherwise undefined. Unknown commands are
  // ignored, as SyncTERM does.
  Engine.prototype.handle = function (apc) {
    if (apc.lastIndexOf('SyncTERM:', 0) !== 0) return undefined;
    var body = apc.substring(9);
    var self = this;
    var m;

    if (body.lastIndexOf('Q;JXL', 0) === 0 && body.length === 5) {
      return this.host.jxlSupported().then(function (ok) {
        self.host.reply('\x1b[=1;' + (ok ? 1 : 0) + '-n');
      });
    }
    if (body.lastIndexOf('C;S;', 0) === 0) {
      var rest = body.substring(4);
      var semi = rest.indexOf(';');
      if (semi > 0) this._store(rest.substring(0, semi), b64decode(rest.substring(semi + 1)));
      return undefined;
    }
    if (body === 'C;L' || body.lastIndexOf('C;L;', 0) === 0) {
      this._list(body.length > 4 ? body.substring(4) : '*');
      return undefined;
    }
    m = /^C;(Draw|Load)(PPM|JXL|PBM)(Blob)?(;|$)/.exec(body);
    if (m) {
      var verb = m[1], kind = m[2].toLowerCase(), blob = !!m[3];
      var args = body.substring(m[0].length - (m[4] ? 1 : 0) + 1);
      if (!m[4]) return undefined;
      if (verb === 'Load' && kind === 'pbm') {
        var pbmBytes = blob ? b64decode(args) : this._file(args);
        this.maskbuf = decodePBM(pbmBytes);
        return undefined;
      }
      if (verb === 'Draw' && kind === 'pbm') return undefined;
      if (verb === 'Load') {
        var lo = parseOpts(args, true, ['B']);
        if (lo.b > 1) return undefined;
        this.pixbuf[lo.b] = null;
        if (lo.rest === null) return undefined;
        var lbytes = blob ? b64decode(lo.rest) : this._file(lo.rest);
        if (kind === 'ppm') {
          this.pixbuf[lo.b] = decodePPM(lbytes);
          return undefined;
        }
        return this._decode(kind, lbytes).then(function (img) {
          self.pixbuf[lo.b] = img;
        });
      }
      var o = parseOpts(args, true, DRAW_KEYS);
      if (o.rest === null) return undefined;
      var dbytes = blob ? b64decode(o.rest) : this._file(o.rest);
      if (kind === 'ppm') {
        this._draw(decodePPM(dbytes), o);
        return undefined;
      }
      return this._decode(kind, dbytes).then(function (img) { self._draw(img, o); });
    }
    if (body.lastIndexOf('P;Paste', 0) === 0) {
      var po = parseOpts(body.substring(8), false, PASTE_KEYS);
      if (po.b > 1) return undefined;
      this._draw(this.pixbuf[po.b], po);
      return undefined;
    }
    if (body.lastIndexOf('P;Copy', 0) === 0) {
      var co = parseOpts(body.substring(7), false, COPY_KEYS);
      if (co.b > 1) return undefined;
      var scr = this.host.screenSize();
      var w = co.w || (scr.w - co.x), h = co.h || (scr.h - co.y);
      if (co.x >= scr.w || co.y >= scr.h || w <= 0 || h <= 0) { this.pixbuf[co.b] = null; return undefined; }
      w = Math.min(w, scr.w - co.x);
      h = Math.min(h, scr.h - co.y);
      this.pixbuf[co.b] = this.host.snapshot(co.x, co.y, w, h);
      return undefined;
    }
    return undefined;
  };

  return {
    CELL_W: CELL_W,
    CELL_H: CELL_H,
    MAX_APC: MAX_APC,
    ApcSplitter: ApcSplitter,
    Engine: Engine,
    b64decode: b64decode,
    md5hex: md5hex,
    globToRegExp: globToRegExp,
    decodePPM: decodePPM,
    decodePBM: decodePBM,
    maskFromPacked: maskFromPacked,
    blitClip: blitClip,
    blitInto: blitInto,
    parseOpts: parseOpts
  };
});
