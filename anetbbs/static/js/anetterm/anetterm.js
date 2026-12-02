/*
 * ANetTerm -- the ANetBBS browser terminal (door games and dial-out).
 *
 * Built on xterm.js 5.5 with:
 *   - the IBM VGA 8x16-era look: CGA palette and the bundled
 *     Ac437 IBM VGA font, drawn by the canvas renderer so CP437 block
 *     and box characters are drawn as solid shapes, not font glyphs;
 *   - sixel (and iTerm2 inline images) through @xterm/addon-image;
 *   - SyncTERM pixel graphics -- PPM, PBM masks and JPEG XL -- through
 *     the SyncTERM APC commands (syncterm.js does the protocol);
 *   - CTerm identification, so Synchronet and other BBS software that
 *     only send graphics to SyncTERM-compatible terminals will send them;
 *   - scrollback you can browse (Shift+PgUp / mouse wheel) while the
 *     live 80x25 screen keeps running underneath;
 *   - zoom, fullscreen and a session capture you can save as .ans.
 *
 * Everything screen-side is in this file; the page only supplies the
 * transport (Socket.IO) through opts.onInput / term.write().
 */
(function (global) {
  'use strict';

  var S = global.ANetSyncTERM;
  var CW = S.CELL_W, CH = S.CELL_H;          // SyncTERM pixel cell: 8x16
  var COLS = 80, ROWS = 25;

  // The DOS/CGA palette, so ANSI art looks the way it was drawn.
  var CGA = ['#000000', '#aa0000', '#00aa00', '#aa5500', '#0000aa', '#aa00aa',
             '#00aaaa', '#aaaaaa', '#555555', '#ff5555', '#55ff55', '#ffff55',
             '#5555ff', '#ff55ff', '#55ffff', '#ffffff'];
  var THEME = {
    background: '#000000', foreground: '#aaaaaa',
    cursor: '#aaaaaa', cursorAccent: '#000000',
    selectionBackground: 'rgba(85,255,255,0.35)',
    black: CGA[0], red: CGA[1], green: CGA[2], yellow: CGA[3],
    blue: CGA[4], magenta: CGA[5], cyan: CGA[6], white: CGA[7],
    brightBlack: CGA[8], brightRed: CGA[9], brightGreen: CGA[10],
    brightYellow: CGA[11], brightBlue: CGA[12], brightMagenta: CGA[13],
    brightCyan: CGA[14], brightWhite: CGA[15]
  };

  var FONT_FAMILY = 'ANetVGA';
  var FONT_URL = '/static/fonts/Ac437_IBM_VGA_9x16.woff';
  var FONT_PX = 16;          // the font's native size; zoom multiplies it
  // int10h's "Ac437" fonts are aspect-corrected: the 9x16 VGA glyphs are
  // drawn for a 4:3 screen, so the advance is 675/1600 em (6.75 px at
  // 16 px) and 80x25 comes out 4:3 like the CRT it was designed on.
  var GLYPH_W = FONT_PX * 675 / 1600;

  // "CTerm" in decimal ASCII, then the CTerm revision this client
  // implements the SyncTERM graphics of (1.318: copy buffers + JPEG XL,
  // the level Synchronet's cterm_lib.js checks), then a fork revision.
  // cterm.adoc: a fork adds its own trailing parameter rather than
  // bumping CTerm's numbers; Synchronet's answer.cpp parses it as such.
  var CTERM_DA = '\x1b[=67;84;101;114;109;1;318;1c';
  // CTDA: 4 = pixel operations (sixel and PPM/JXL graphics). Nothing
  // else is claimed: no loadable fonts, palette changes or iCE colours.
  var CTERM_CTDA = '\x1b[<0;4c';

  var JXL_WASM_URL = 'https://cdn.jsdelivr.net/npm/jxl-oxide-wasm@0.12.6/jxl_oxide_wasm_bg.wasm';
  var JXL_WASM_SRI = 'sha384-ZgFZ2pLMceh2E+RZ+TYjWFxKR4zh4uSgm9GB2OWIClXjGx28HRc6CWpy7cvAP6EX';
  var JXL_GLUE_URL = '/static/js/vendor/jxl-oxide/jxl_oxide_wasm.js';
  // A 2x2 lossless JPEG XL (red, green / blue, white) for the native probe.
  var JXL_PROBE = '/woIEBBQXAgIAgEAdABLGIsVUlwfmnEJhoF0oz1MdgBR/LFc+8+2/PfbfA==';
  var JXL_QUERY_WAIT_MS = 2500;   // Synchronet's query waits 3 s

  var CAPTURE_LIMIT = 4 * 1024 * 1024;   // characters kept for "Save .ans"
  var SETTINGS_KEY = 'anetterm.settings.v1';

  // CP437 high half, for turning the capture back into .ans bytes.
  var CP437_HIGH = 'ÇüéâäàåçêëèïîìÄÅÉæÆôöòûùÿÖÜ¢£¥₧ƒáíóúñÑªº¿⌐¬½¼¡«»░▒▓│┤╡╢╖╕╣║╗╝╜╛┐└┴┬├─┼╞╟╚╔╩╦╠═╬╧╨╤╥╙╘╒╓╫╪┘┌█▄▌▐▀αßΓπΣσµτΦΘΩδ∞φε∩≡±≥≤⌠⌡÷≈°∙·√ⁿ²■ ';
  var CP437_REV = null;

  function loadSettings() {
    try { return JSON.parse(global.localStorage.getItem(SETTINGS_KEY)) || {}; }
    catch (e) { return {}; }
  }
  function saveSettings(s) {
    try { global.localStorage.setItem(SETTINGS_KEY, JSON.stringify(s)); } catch (e) { /* private mode */ }
  }

  var fontPromise = null;
  function loadFont() {
    if (fontPromise) return fontPromise;
    if (!global.FontFace || !global.document.fonts) {
      fontPromise = Promise.resolve(false);
      return fontPromise;
    }
    var face = new global.FontFace(FONT_FAMILY, 'url(' + FONT_URL + ')');
    global.document.fonts.add(face);
    fontPromise = face.load().then(function () { return true; }, function () { return false; });
    return fontPromise;
  }

  /* ---------------------------------------------------------------- *
   * JPEG XL                                                           *
   * ---------------------------------------------------------------- */
  var jxl = { native: null, wasm: null, wasmLoading: null };

  function bitmapToImage(bm) {
    var c = global.document.createElement('canvas');
    c.width = bm.width;
    c.height = bm.height;
    var ctx = c.getContext('2d');
    ctx.drawImage(bm, 0, 0);
    var id = ctx.getImageData(0, 0, bm.width, bm.height);
    if (bm.close) bm.close();
    return { width: id.width, height: id.height, data: id.data };
  }

  function probeNativeJXL() {
    if (jxl.native !== null) return Promise.resolve(jxl.native);
    if (!global.createImageBitmap) { jxl.native = false; return Promise.resolve(false); }
    var bytes = S.b64decode(JXL_PROBE);
    return global.createImageBitmap(new Blob([bytes], { type: 'image/jxl' })).then(function (bm) {
      var img = bitmapToImage(bm);
      jxl.native = img.width === 2 && img.data[0] > 200 && img.data[1] < 60;
      return jxl.native;
    }, function () { jxl.native = false; return false; });
  }

  function loadWasmJXL() {
    if (jxl.wasm) return Promise.resolve(jxl.wasm);
    if (jxl.wasmLoading) return jxl.wasmLoading;
    jxl.wasmLoading = import(JXL_GLUE_URL).then(function (mod) {
      var wasm = fetch(JXL_WASM_URL, { integrity: JXL_WASM_SRI, mode: 'cors', credentials: 'omit' });
      return mod.default({ module_or_path: wasm }).then(function () {
        jxl.wasm = mod;
        return mod;
      });
    }).catch(function (e) {
      if (global.console) global.console.warn('ANetTerm: JPEG XL decoder unavailable:', e);
      jxl.wasmLoading = null;
      return null;
    });
    return jxl.wasmLoading;
  }

  function decodeJXL(bytes) {
    return probeNativeJXL().then(function (native) {
      if (native) {
        return global.createImageBitmap(new Blob([bytes], { type: 'image/jxl' })).then(bitmapToImage);
      }
      return loadWasmJXL().then(function (mod) {
        if (!mod) return null;
        var image = new mod.JxlImage();
        try {
          image.feedBytes(bytes);
          if (!image.tryInit()) return null;
          var w = image.width, h = image.height;
          if (!w || !h || w * h > 4096 * 4096) return null;
          var res = image.render();
          var png = res.encodeToPng();
          res.free();
          return global.createImageBitmap(new Blob([png], { type: 'image/png' })).then(bitmapToImage);
        } finally {
          image.free();
        }
      });
    }).catch(function () { return null; });
  }

  function jxlSupported() {
    return probeNativeJXL().then(function (native) {
      if (native) return true;
      var timer;
      var timeout = new Promise(function (resolve) {
        timer = setTimeout(function () { resolve(null); }, JXL_QUERY_WAIT_MS);
      });
      return Promise.race([loadWasmJXL(), timeout]).then(function (mod) {
        clearTimeout(timer);
        return !!mod;
      });
    });
  }

  /* ---------------------------------------------------------------- *
   * The terminal                                                      *
   * ---------------------------------------------------------------- */
  // opts:
  //   container      element the terminal goes in
  //   toolbar        optional element to fill with controls
  //   onInput(str)   called with everything to send to the remote side
  //   backspace      'bs' (default; BBS convention) or 'del'
  //   scrollback     default scrollback lines (user setting overrides)
  //   name           short name used for the capture filename
  function ANetTerm(opts) {
    this.opts = opts || {};
    this.settings = loadSettings();
    if (this.settings.cterm === undefined) this.settings.cterm = true;
    if (this.settings.zoom === undefined) this.settings.zoom = 'auto';
    if (this.settings.scrollback === undefined) {
      this.settings.scrollback = this.opts.scrollback === undefined ? 2000 : this.opts.scrollback;
    }
    this.term = null;
    this.images = null;
    this._splitter = new S.ApcSplitter();
    this._queue = [];
    this._busy = false;
    this._capture = [];
    this._captureLen = 0;
    this._decModes = { 7: true, 25: true };
    this._scaleSixel = false;
    this._origAddImage = null;
    var self = this;
    this.engine = new S.Engine({
      reply: function (s) { self._reply(s); },
      screenSize: function () { return { w: COLS * CW, h: ROWS * CH }; },
      blit: function (img, mask, o, clip) { self._blit(img, mask, o, clip); },
      snapshot: function (x, y, w, h) { return self._snapshot(x, y, w, h); },
      decodeJXL: decodeJXL,
      jxlSupported: jxlSupported
    });
  }

  ANetTerm.prototype.open = function () {
    var self = this;
    return loadFont().then(function () { self._open(); return self; });
  };

  ANetTerm.prototype._open = function () {
    var self = this;
    var container = this.opts.container;
    container.classList.add('anetterm');

    this.wrap = global.document.createElement('div');
    this.wrap.className = 'anetterm-screen';
    container.appendChild(this.wrap);
    this.badge = global.document.createElement('div');
    this.badge.className = 'anetterm-badge';
    this.badge.textContent = 'SCROLLBACK — End or any key returns to the live screen';
    this.badge.hidden = true;
    container.appendChild(this.badge);

    var term = new global.Terminal({
      cols: COLS,
      rows: ROWS,
      fontFamily: '"' + FONT_FAMILY + '", "Cascadia Mono", Consolas, monospace',
      fontSize: FONT_PX,
      lineHeight: 1,
      letterSpacing: 0,
      theme: THEME,
      scrollback: this.settings.scrollback,
      cursorBlink: true,
      cursorStyle: 'underline',
      drawBoldTextInBrightColors: true,
      minimumContrastRatio: 1,
      customGlyphs: true,
      allowProposedApi: true,
      convertEol: false,
      fastScrollModifier: 'shift',
      macOptionIsMeta: true,
      rightClickSelectsWord: false
    });
    this.term = term;

    // Images first, so the CTerm handlers registered below run before
    // the image addon's own DA / size-report handlers (xterm.js calls
    // the most recently registered handler first).
    if (global.ImageAddon) {
      try {
        this.images = new global.ImageAddon.ImageAddon({
          enableSizeReports: true,
          pixelLimit: 16777216,
          sixelSupport: true,
          sixelScrolling: true,
          iipSupport: true,
          storageLimit: 128
        });
        term.loadAddon(this.images);
      } catch (e) {
        this.images = null;
        if (global.console) global.console.warn('ANetTerm: image addon failed:', e);
      }
    }
    term.open(this.wrap);
    if (global.CanvasAddon) {
      try { term.loadAddon(new global.CanvasAddon.CanvasAddon()); }
      catch (e) { if (global.console) global.console.warn('ANetTerm: canvas renderer unavailable:', e); }
    }
    this._hookImages();
    this._registerCTerm();

    term.onData(function (d) { self._input(d); });
    term.onBinary(function (d) { self._input(d); });
    term.onScroll(function () { self._updateBadge(); });
    this.wrap.addEventListener('wheel', function () { setTimeout(function () { self._updateBadge(); }, 0); }, { passive: true });
    term.attachCustomKeyEventHandler(function (ev) { return self._key(ev); });

    this._applyZoom();
    global.addEventListener('resize', function () {
      if (self.settings.zoom === 'auto') self._applyZoom();
    });
    global.document.addEventListener('fullscreenchange', function () { self._applyZoom(); });
    if (this.opts.toolbar) this._buildToolbar(this.opts.toolbar);
  };

  /* ---- input ---------------------------------------------------- */
  ANetTerm.prototype._input = function (d) {
    if (this.opts.backspace !== 'del') d = d.replace(/\x7f/g, '\x08');
    if (this.opts.onInput) this.opts.onInput(d);
  };

  ANetTerm.prototype._reply = function (s) {
    // Terminal reports go out the same way as keystrokes, in order.
    if (this.opts.onInput) this.opts.onInput(s);
  };

  ANetTerm.prototype._key = function (ev) {
    if (ev.type !== 'keydown') return true;
    var term = this.term;
    if (ev.shiftKey && !ev.ctrlKey && !ev.altKey) {
      if (ev.key === 'PageUp') { term.scrollPages(-1); this._updateBadge(); return false; }
      if (ev.key === 'PageDown') { term.scrollPages(1); this._updateBadge(); return false; }
    }
    if (ev.ctrlKey && ev.shiftKey && (ev.key === 'C' || ev.key === 'c')) {
      var sel = term.getSelection();
      if (sel && global.navigator.clipboard) global.navigator.clipboard.writeText(sel);
      return false;
    }
    if (ev.ctrlKey && ev.shiftKey && (ev.key === 'V' || ev.key === 'v')) {
      if (global.navigator.clipboard && global.navigator.clipboard.readText) {
        global.navigator.clipboard.readText().then(function (t) { if (t) term.paste(t); });
      }
      return false;
    }
    if (this._scrolledBack()) {
      if (ev.key === 'End' || ev.key === 'Escape') {
        term.scrollToBottom();
        this._updateBadge();
        return false;
      }
      // Any other key goes to the BBS; xterm snaps back to the live screen.
      setTimeout(this._updateBadge.bind(this), 0);
    }
    return true;
  };

  ANetTerm.prototype._scrolledBack = function () {
    var b = this.term.buffer.active;
    return b.viewportY < b.baseY;
  };

  ANetTerm.prototype._updateBadge = function () {
    if (this.badge) this.badge.hidden = !this._scrolledBack();
  };

  /* ---- output --------------------------------------------------- */
  ANetTerm.prototype.write = function (str) {
    if (!str) return;
    this._capturePush(str);
    var parts = this._splitter.feed(str);
    for (var i = 0; i < parts.length; i++) this._queue.push(parts[i]);
    this._pump();
  };

  ANetTerm.prototype.writeln = function (str) {
    this.write(str + '\r\n');
  };

  // Text goes straight to xterm. Before an APC command runs, wait until
  // xterm has parsed everything ahead of it, so replies and drawing
  // happen in stream order (a JXL query must be answered before the
  // cursor-position report Synchronet sends right after it).
  ANetTerm.prototype._pump = function () {
    var self = this;
    while (!this._busy && this._queue.length) {
      var part = this._queue.shift();
      if (part.type === 'text') {
        this.term.write(part.data);
        continue;
      }
      this._busy = true;
      this.term.write('', function () {
        var r;
        try { r = self.settings.cterm ? self.engine.handle(part.data) : undefined; }
        catch (e) { if (global.console) global.console.warn('ANetTerm: APC failed:', e); }
        var done = function () { self._busy = false; self._pump(); };
        if (r && r.then) r.then(done, done); else done();
      });
    }
  };

  /* ---- CTerm identification and reports ------------------------- */
  ANetTerm.prototype._registerCTerm = function () {
    var self = this;
    var p = this.term.parser;
    var first = function (params) { var v = params[0]; return Array.isArray(v) ? v[0] : (v || 0); };

    // DA: SyncTERM answers with its CTerm identity, not a VT list.
    p.registerCsiHandler({ final: 'c' }, function (params) {
      if (!self.settings.cterm || first(params) !== 0) return false;
      self._reply(CTERM_DA);
      return true;
    });
    // CTDA: CSI < c / CSI < 0 c
    p.registerCsiHandler({ prefix: '<', final: 'c' }, function (params) {
      if (!self.settings.cterm || first(params) !== 0) return false;
      self._reply(CTERM_CTDA);
      return true;
    });
    // CTSMRR: CSI = Ps n (cterm.adoc "State/Mode Request/Report")
    p.registerCsiHandler({ prefix: '=', final: 'n' }, function (params) {
      if (!self.settings.cterm) return false;
      var ps = params.length ? first(params) : 1;
      switch (ps) {
        case 1: self._reply('\x1b[=1;43;99;0;0;0;0n'); break;      // no font changes
        case 2: self._reply('\x1b[=2;' + self._modeList() + 'n'); break;
        case 3: self._reply('\x1b[=3;' + CH + ';' + CW + 'n'); break;
        case 4: self._reply('\x1b[=4;0n'); break;
        case 5: self._reply('\x1b[=5;0n'); break;
        case 6: self._reply('\x1b[=6;0n'); break;
        case 7: self._reply(params.length > 1 ? '\x1b[=7;' + first([params[1]]) + ';0n' : '\x1b[=7n'); break;
        default: return true;
      }
      return true;
    });
    // Track the DEC modes the mode report lists.
    var track = function (on) {
      return function (params) {
        for (var i = 0; i < params.length; i++) {
          var v = Array.isArray(params[i]) ? params[i][0] : params[i];
          if (v === 6 || v === 7 || v === 25) self._decModes[v] = on;
        }
        return false;
      };
    };
    p.registerCsiHandler({ prefix: '?', final: 'h' }, track(true));
    p.registerCsiHandler({ prefix: '?', final: 'l' }, track(false));

    // Pixel geometry is always reported in SyncTERM's 8x16-cell space;
    // images are scaled from it to the zoom the screen is drawn at.
    p.registerCsiHandler({ final: 't' }, function (params) {
      switch (first(params)) {
        case 14: self._reply('\x1b[4;' + (ROWS * CH) + ';' + (COLS * CW) + 't'); return true;
        case 16: self._reply('\x1b[6;' + CH + ';' + CW + 't'); return true;
        case 18: self._reply('\x1b[8;' + ROWS + ';' + COLS + 't'); return true;
      }
      return false;
    });
    p.registerCsiHandler({ prefix: '?', final: 'S' }, function (params) {
      if (first(params) !== 2 || params.length < 2) return false;
      var action = Array.isArray(params[1]) ? params[1][0] : params[1];
      if (action !== 1 && action !== 4) return false;
      self._reply('\x1b[?2;0;' + (COLS * CW) + ';' + (ROWS * CH) + 'S');
      return true;
    });
    // ESC c (RIS): drop the graphics buffers along with everything else.
    p.registerEscHandler({ final: 'c' }, function () { self.engine.reset(); return false; });

    // Clear screen, the SyncTERM way (cterm.c cterm_clearscreen(), used
    // by ED 2 and by FF): the screen's lines go into scrollback first,
    // then the screen is cleared and the cursor homed. xterm.js's own
    // ED 2 just discards the screen, and it treats FF as a line feed.
    // BBSes clear between nearly every screen, so without this almost
    // nothing ever reached scrollback.
    p.registerCsiHandler({ final: 'J' }, function (params) {
      if (first(params) !== 2 || params.length > 1) return false;
      return self._clearScreen();
    });
    var ih = this.term._core && this.term._core._inputHandler;
    this._hookImmediateWrap(ih);
    if (ih && ih._parser && typeof ih._parser.setExecuteHandler === 'function') {
      try {
        ih._parser.setExecuteHandler('\x0c', function () {   // C0.FF
          if (!self._clearScreen()) ih.lineFeed();
          return true;
        });
      } catch (e) {
        // Internal API changed: keep xterm.js's default (FF = line feed).
        if (global.console) global.console.warn('ANetTerm: FF handler unavailable:', e);
      }
    }
  };

  // Column-80 wrap, the ANSI-BBS way. A character printed in the last
  // column moves the cursor to the start of the next line at once
  // (scrolling if that was the bottom line), as in ANSI.SYS and in
  // SyncTERM with its Last Column Flag off, the default (cterm.c
  // cterm_advance_char; cterm_init sets last_column_flag = 0). xterm.js
  // instead parks the cursor in column 80 until the next character, so
  // a CR, LF or cursor move sent right after a full-width line lands a
  // line or a column off, and BBS art drawn for ANSI-BBS comes apart.
  ANetTerm.prototype._hookImmediateWrap = function (ih) {
    if (!ih || !ih._parser || typeof ih._parser.setPrintHandler !== 'function' ||
        typeof ih.print !== 'function' || !ih._bufferService || !ih._coreService ||
        typeof ih._eraseAttrData !== 'function') {
      return;
    }
    try {
      ih._parser.setPrintHandler(function (data, start, end) {
        ih.print(data, start, end);
        var buf = ih._activeBuffer;
        var cols = ih._bufferService.cols;
        if (buf.x < cols || !ih._coreService.decPrivateModes.wraparound) return;
        // Same steps as xterm.js's own deferred wrap in print().
        buf.x = 0;
        buf.y++;
        if (buf.y === buf.scrollBottom + 1) {
          buf.y--;
          ih._bufferService.scroll(ih._eraseAttrData(), true);
        } else {
          if (buf.y >= ih._bufferService.rows) buf.y = ih._bufferService.rows - 1;
          var line = buf.lines.get(buf.ybase + buf.y);
          if (line) line.isWrapped = true;
        }
        ih._dirtyRowTracker.markDirty(buf.y);
      });
    } catch (e) {
      if (global.console) global.console.warn('ANetTerm: immediate wrap unavailable:', e);
    }
  };

  // Returns false when the internals it needs are missing, so the
  // caller can fall back to xterm.js's default handling.
  ANetTerm.prototype._clearScreen = function () {
    var core = this.term._core;
    var ih = core && core._inputHandler;
    var buf = core && core.buffer;
    if (!ih || !buf || typeof ih.lineFeed !== 'function' || typeof ih.eraseInDisplay !== 'function') {
      return false;
    }
    var active = this.term.buffer.active;
    var rows = this.term.rows;
    // Only on the normal screen with no scroll region: lines scrolled
    // out of a region or the alternate screen never reach scrollback.
    if (active.type === 'normal' && this.term.options.scrollback > 0 &&
        buf.scrollTop === 0 && buf.scrollBottom === rows - 1) {
      var keep = this._usedRows();
      if (keep > 0) {
        var x = buf.x;
        buf.y = buf.scrollBottom;
        for (var i = 0; i < keep; i++) ih.lineFeed();
        buf.x = x;
      }
    }
    ih.eraseInDisplay({ params: [2] });
    buf.x = 0;
    buf.y = 0;
    return true;
  };

  // Rows down to the last one with anything on it (text, a coloured
  // background or an image), so an empty bottom half isn't pushed into
  // scrollback as blank lines.
  ANetTerm.prototype._usedRows = function () {
    var b = this.term.buffer.active;
    var cell = b.getNullCell();
    for (var r = this.term.rows - 1; r >= 0; r--) {
      var line = b.getLine(b.baseY + r);
      if (!line) continue;
      if (line.translateToString(true).length) return r + 1;
      for (var c = 0; c < this.term.cols; c++) {
        if (!line.getCell(c, cell)) continue;
        if (!cell.isBgDefault() || cell.isInverse() ||
            (this.images && this.images.getImageAtBufferCell(c, b.baseY + r))) {
          return r + 1;
        }
      }
    }
    return 0;
  };

  ANetTerm.prototype._modeList = function () {
    var on = [];
    var m = this.term.modes;
    if (m.originMode || this._decModes[6]) on.push(6);
    if (m.wraparoundMode) on.push(7);
    if (this._decModes[25]) on.push(25);
    return on.join(';');
  };

  /* ---- images --------------------------------------------------- */
  ANetTerm.prototype._cellSize = function () {
    var r = this.images && this.images._renderer;
    var cs = r && r.cellSize;
    if (cs && cs.width > 0 && cs.height > 0) return { w: cs.width, h: cs.height };
    var z = this.term.options.fontSize / FONT_PX;
    return { w: GLYPH_W * z, h: FONT_PX * z };
  };

  // addon-image 0.8.0 internals: _storage.addImage(canvas) places an
  // image at the cursor, and the sixel handler calls it from unhook().
  // Sixel is scaled from 8x16 cells to the drawn cell size, so an image
  // covers the cells the BBS computed from the geometry we reported.
  ANetTerm.prototype._hookImages = function () {
    var self = this;
    var img = this.images;
    var storage = img && img._storage;
    if (!storage || typeof storage.addImage !== 'function') return;
    this._origAddImage = storage.addImage.bind(storage);
    storage.addImage = function (canvas) {
      if (self._scaleSixel) canvas = self._scaleCanvas(canvas);
      return self._origAddImage(canvas);
    };
    var sixel = img._handlers && img._handlers.get && img._handlers.get('sixel');
    if (sixel && typeof sixel.unhook === 'function') {
      var orig = sixel.unhook.bind(sixel);
      sixel.unhook = function (ok) {
        self._scaleSixel = true;
        try { return orig(ok); } finally { self._scaleSixel = false; }
      };
    }
  };

  ANetTerm.prototype._scaleCanvas = function (canvas) {
    var cs = this._cellSize();
    var fx = cs.w / CW, fy = cs.h / CH;
    if (Math.abs(fx - 1) < 0.01 && Math.abs(fy - 1) < 0.01) return canvas;
    var w = Math.max(1, Math.round(canvas.width * fx));
    var h = Math.max(1, Math.round(canvas.height * fy));
    var c = global.document.createElement('canvas');
    c.width = w;
    c.height = h;
    var ctx = c.getContext('2d');
    ctx.imageSmoothingEnabled = false;
    ctx.drawImage(canvas, 0, 0, w, h);
    return c;
  };

  function colorOf(idx) { return CGA[idx & 15]; }
  function rgbOf(n) { return '#' + ('000000' + n.toString(16)).slice(-6); }

  // Renders screen cells [c0, c0+nc) x [r0, r0+nr) into a canvas in
  // SyncTERM pixel space: image tiles where there are images,
  // background + glyph where there is text.
  ANetTerm.prototype._compose = function (c0, r0, nc, nr) {
    var canvas = global.document.createElement('canvas');
    canvas.width = nc * CW;
    canvas.height = nr * CH;
    var ctx = canvas.getContext('2d');
    ctx.imageSmoothingEnabled = false;
    ctx.fillStyle = THEME.background;
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    var buf = this.term.buffer.active;
    var base = buf.baseY;
    var cell = buf.getNullCell();
    ctx.font = FONT_PX + 'px "' + FONT_FAMILY + '"';
    ctx.textBaseline = 'top';
    for (var r = 0; r < nr; r++) {
      var line = buf.getLine(base + r0 + r);
      for (var c = 0; c < nc; c++) {
        var x = c * CW, y = r * CH;
        var tile = this.images && this.images.extractTileAtBufferCell(c0 + c, base + r0 + r);
        if (tile) {
          ctx.drawImage(tile, x, y, CW, CH);
          continue;
        }
        if (!line || !line.getCell(c0 + c, cell)) continue;
        var fg = THEME.foreground, bg = THEME.background;
        if (cell.isFgPalette()) {
          var fi = cell.getFgColor();
          if (cell.isBold() && fi < 8) fi += 8;
          fg = fi < 16 ? colorOf(fi) : fg;
        } else if (cell.isFgRGB()) fg = rgbOf(cell.getFgColor());
        if (cell.isBgPalette()) {
          var bi = cell.getBgColor();
          bg = bi < 16 ? colorOf(bi) : bg;
        } else if (cell.isBgRGB()) bg = rgbOf(cell.getBgColor());
        if (cell.isInverse()) { var t = fg; fg = bg; bg = t; }
        ctx.fillStyle = bg;
        ctx.fillRect(x, y, CW, CH);
        var ch = cell.getChars();
        if (ch && ch !== ' ' && !cell.isInvisible()) {
          ctx.save();
          ctx.beginPath();
          ctx.rect(x, y, CW, CH);
          ctx.clip();
          ctx.translate(x, y);
          ctx.scale(CW / GLYPH_W, 1);
          ctx.fillStyle = fg;
          ctx.fillText(ch, 0, 0);
          ctx.restore();
        }
      }
    }
    return canvas;
  };

  ANetTerm.prototype._snapshot = function (x, y, w, h) {
    var c0 = Math.floor(x / CW), r0 = Math.floor(y / CH);
    var c1 = Math.floor((x + w - 1) / CW), r1 = Math.floor((y + h - 1) / CH);
    var canvas = this._compose(c0, r0, c1 - c0 + 1, r1 - r0 + 1);
    var id = canvas.getContext('2d').getImageData(x - c0 * CW, y - r0 * CH, w, h);
    return { width: w, height: h, data: id.data };
  };

  // SyncTERM draws pixels straight onto the screen; text written over
  // them later replaces them cell by cell. addon-image has exactly that
  // model (an image is a set of per-cell tiles, and printing into a cell
  // drops its tile), so the drawn area is rebuilt as per-cell tiles.
  ANetTerm.prototype._blit = function (img, mask, o, clip) {
    if (!this._origAddImage) return;
    var c0 = Math.floor(clip.x / CW), r0 = Math.floor(clip.y / CH);
    var c1 = Math.floor((clip.x + clip.w - 1) / CW), r1 = Math.floor((clip.y + clip.h - 1) / CH);
    var nc = c1 - c0 + 1, nr = r1 - r0 + 1;
    var logical = this._compose(c0, r0, nc, nr);
    var lctx = logical.getContext('2d');
    var id = lctx.getImageData(0, 0, logical.width, logical.height);
    S.blitInto(id.data, logical.width, c0 * CW, r0 * CH, img, mask, o, clip);
    lctx.putImageData(id, 0, 0);

    var cs = this._cellSize();
    var stripW = Math.max(1, Math.floor(nc * cs.w));
    var stripH = Math.max(1, Math.floor(cs.h));
    for (var r = 0; r < nr; r++) {
      var strip = global.document.createElement('canvas');
      strip.width = stripW;
      strip.height = stripH;
      var sctx = strip.getContext('2d');
      sctx.imageSmoothingEnabled = false;
      sctx.drawImage(logical, 0, r * CH, nc * CW, CH, 0, 0, stripW, stripH);
      this._placeAt(strip, c0, r0 + r);
    }
    // addImage marks rows dirty in xterm's input handler, but that
    // tracker is reset at the start of the next parse; repaint now.
    this.term.refresh(r0, r1);
  };

  // One cell-row strip at (col, row) with the cursor left where it was.
  // A single row never makes addImage line-feed, so a scroll region set
  // by the door can't be scrolled by a graphics command.
  ANetTerm.prototype._placeAt = function (canvas, col, row) {
    var core = this.term._core;
    var buf = core && core.buffer;
    var opts = this.images._opts;
    if (!buf || !opts) return;
    var sx = buf.x, sy = buf.y, scrolling = opts.sixelScrolling;
    opts.sixelScrolling = true;
    buf.x = col;
    buf.y = row;
    try { this._origAddImage(canvas); }
    finally {
      buf.x = sx;
      buf.y = sy;
      opts.sixelScrolling = scrolling;
    }
  };

  /* ---- zoom, settings, toolbar ---------------------------------- */
  ANetTerm.prototype._fitZoom = function () {
    var avail = this.opts.container.parentElement
      ? this.opts.container.parentElement.clientWidth : global.innerWidth;
    var availH = global.innerHeight - 160;
    if (global.document.fullscreenElement) {
      avail = global.innerWidth;
      availH = global.innerHeight;
    }
    var steps = [3, 2.5, 2, 1.5, 1];
    for (var i = 0; i < steps.length; i++) {
      var z = steps[i];
      if (COLS * GLYPH_W * z + 16 <= avail && ROWS * FONT_PX * z <= Math.max(availH, ROWS * FONT_PX)) return z;
    }
    return 1;
  };

  ANetTerm.prototype._applyZoom = function () {
    var z = this.settings.zoom === 'auto' ? this._fitZoom() : parseFloat(this.settings.zoom) || 1;
    if (this.term.options.fontSize !== FONT_PX * z) this.term.options.fontSize = FONT_PX * z;
  };

  ANetTerm.prototype.setScrollback = function (lines) {
    this.settings.scrollback = lines;
    saveSettings(this.settings);
    this.term.options.scrollback = lines;
    this._updateBadge();
  };

  ANetTerm.prototype._capturePush = function (str) {
    this._capture.push(str);
    this._captureLen += str.length;
    while (this._captureLen > CAPTURE_LIMIT && this._capture.length > 1) {
      this._captureLen -= this._capture.shift().length;
    }
  };

  ANetTerm.prototype.captureBytes = function () {
    if (!CP437_REV) {
      CP437_REV = new Map();
      for (var i = 0; i < CP437_HIGH.length; i++) CP437_REV.set(CP437_HIGH.charCodeAt(i), 128 + i);
    }
    var text = this._capture.join('');
    var out = new Uint8Array(text.length);
    for (var j = 0; j < text.length; j++) {
      var c = text.charCodeAt(j);
      out[j] = c < 128 ? c : (CP437_REV.get(c) || 0x3f);
    }
    return out;
  };

  ANetTerm.prototype.saveCapture = function () {
    var blob = new Blob([this.captureBytes()], { type: 'application/octet-stream' });
    var a = global.document.createElement('a');
    var stamp = new Date().toISOString().replace(/[:T]/g, '-').slice(0, 19);
    a.href = URL.createObjectURL(blob);
    a.download = (this.opts.name || 'session').replace(/[^A-Za-z0-9._-]+/g, '_') + '-' + stamp + '.ans';
    global.document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  };

  ANetTerm.prototype.focus = function () { if (this.term) this.term.focus(); };

  ANetTerm.prototype.reset = function () {
    this._splitter = new S.ApcSplitter();
    this._queue = [];
    this.engine.reset();
    this.engine.clearCache();
  };

  ANetTerm.prototype._buildToolbar = function (bar) {
    var self = this;
    bar.classList.add('anetterm-toolbar');
    function el(tag, attrs, text) {
      var e = global.document.createElement(tag);
      Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, attrs[k]); });
      if (text) e.textContent = text;
      return e;
    }
    function select(label, title, options, value, onchange) {
      var wrap = el('label', { title: title });
      wrap.appendChild(global.document.createTextNode(label + ' '));
      var s = el('select', { 'class': 'form-select form-select-sm' });
      options.forEach(function (o) {
        var opt = el('option', { value: String(o[0]) }, o[1]);
        if (String(o[0]) === String(value)) opt.selected = true;
        s.appendChild(opt);
      });
      s.addEventListener('change', function () { onchange(s.value); self.focus(); });
      wrap.appendChild(s);
      return wrap;
    }
    function button(icon, text, title, onclick) {
      var b = el('button', { type: 'button', 'class': 'btn btn-sm btn-outline-secondary', title: title });
      b.appendChild(el('i', { 'class': 'bi ' + icon }));
      if (text) b.appendChild(global.document.createTextNode(' ' + text));
      b.addEventListener('click', function () { onclick(); self.focus(); });
      return b;
    }

    bar.appendChild(select('Zoom', 'Screen size', [['auto', 'Fit'], [1, '1x'], [1.5, '1.5x'], [2, '2x'], [2.5, '2.5x'], [3, '3x']],
      this.settings.zoom, function (v) { self.settings.zoom = v; saveSettings(self.settings); self._applyZoom(); }));
    bar.appendChild(select('Scrollback', 'Lines kept above the screen (Shift+PgUp to browse)',
      [[0, 'Off'], [500, '500'], [2000, '2,000'], [10000, '10,000']],
      this.settings.scrollback, function (v) { self.setScrollback(parseInt(v, 10) || 0); }));

    var ct = el('label', { 'class': 'form-check-label', title:
      'Identify as a CTerm/SyncTERM-compatible terminal, so BBSes send sixel, PPM and JPEG XL graphics. Takes effect on the next connection.' });
    var cb = el('input', { type: 'checkbox', 'class': 'form-check-input me-1' });
    cb.checked = !!this.settings.cterm;
    cb.addEventListener('change', function () { self.settings.cterm = cb.checked; saveSettings(self.settings); self.focus(); });
    ct.appendChild(cb);
    ct.appendChild(global.document.createTextNode('SyncTERM graphics'));
    bar.appendChild(ct);

    bar.appendChild(button('bi-arrow-up-square', 'Scrollback', 'Browse scrollback (Shift+PgUp / PgDn, End to return)', function () {
      self.term.scrollPages(-1);
      self._updateBadge();
    }));
    bar.appendChild(button('bi-download', 'Save .ans', 'Save this session as an ANSI file', function () { self.saveCapture(); }));
    bar.appendChild(button('bi-arrows-fullscreen', '', 'Full screen', function () {
      var target = self.opts.container;
      if (global.document.fullscreenElement) global.document.exitFullscreen();
      else if (target.requestFullscreen) target.requestFullscreen();
    }));
  };

  ANetTerm.create = function (opts) {
    var t = new ANetTerm(opts);
    return t.open();
  };
  ANetTerm.CTERM_DA = CTERM_DA;
  ANetTerm.CTERM_CTDA = CTERM_CTDA;

  global.ANetTerm = ANetTerm;
})(window);
