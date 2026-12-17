// Tell Node which dialect each build is, so require() and import both work on Node 18+.
const fs = require('fs')
fs.writeFileSync('dist/cjs/package.json', '{"type":"commonjs"}\n')
fs.writeFileSync('dist/esm/package.json', '{"type":"module"}\n')
