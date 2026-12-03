const { readFileSync } = require('node:fs');
const { pathToFileURL } = require('node:url');
const { runInNewContext } = require('node:vm');

// Give scripts their source URL so V8 can attribute browser code to its file.
function runBrowserScript(path, globals, render = source => source) {
  return runInNewContext(render(readFileSync(path, 'utf8')), globals, {
    filename: pathToFileURL(path).href,
  });
}

module.exports = { runBrowserScript };
