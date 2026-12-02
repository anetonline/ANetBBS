jxl-oxide-wasm 0.12.6 (https://github.com/tirr-c/jxl-oxide), MIT OR Apache-2.0.

Only the JavaScript bindings (jxl_oxide_wasm.js, unmodified from the npm
package) live here. The 1.7 MB WebAssembly decoder itself is fetched from
https://cdn.jsdelivr.net/npm/jxl-oxide-wasm@0.12.6/jxl_oxide_wasm_bg.wasm
with a Subresource Integrity hash (see static/js/anetterm/anetterm.js),
and only when a BBS actually sends a JPEG XL image to a browser that
can't decode JPEG XL natively.
