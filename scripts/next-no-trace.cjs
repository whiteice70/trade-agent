// Local Windows harness workaround: Next's build trace writer gets EPERM opening <distDir>/trace in this sandbox.
// Trace files are telemetry only; this preload discards writes to files literally named "trace".
// Usage: node -r ../../scripts/next-no-trace.cjs node_modules/next/dist/bin/next build
const fs = require("fs");
const { Writable } = require("stream");
const orig = fs.createWriteStream;
fs.createWriteStream = function patched(file, opts) {
  if (typeof file === "string" && /(^|[\\/])trace$/.test(file)) {
    return new Writable({ write(_chunk, _enc, cb) { cb(); } });
  }
  return orig.apply(this, arguments);
};
