const test = require('node:test');
const assert = require('node:assert/strict');
const { runBrowserScript } = require('./browser-script.cjs');

function setup(target, clipboard) {
  const status = {};
  let click;
  runBrowserScript('assets/js/mcp-settings.js', { navigator: { clipboard }, document: {
    addEventListener(name, handler) { assert.equal(name, 'click'); click = handler; },
    getElementById: id => ({ url: target, status })[id],
  } });
  const button = { dataset: { copyTarget: 'url', copyStatus: 'status' } };
  return { status, copy: (clicked = button) => click({ target: { closest: () => clicked } }) };
}

test('copies the input value or the trimmed text of a displayed setting', async () => {
  for (const [target, expected] of [[{ value: 'https://rivals.test/mcp' }, 'https://rivals.test/mcp'], [{ textContent: '  settings  ' }, 'settings']]) {
    let copied;
    const page = setup(target, { writeText: async value => { copied = value; } });
    await page.copy();
    assert.equal(copied, expected);
    assert.match(page.status.textContent, /Copied/);
  }
});

test('a clipboard failure selects the field for manual copying', async () => {
  const events = [];
  const page = setup({ value: 'setting', focus: () => events.push('focus'), select: () => events.push('select') });
  await page.copy();
  assert.match(page.status.textContent, /manually/);
  assert.deepEqual(events, ['focus', 'select']);
});

test('unrelated clicks and a missing copy field leave the clipboard alone', async () => {
  const page = setup(undefined, { writeText: () => assert.fail('unexpected copy') });
  await page.copy(null);
  await page.copy();
  assert.equal(page.status.textContent, undefined);
});

test('read-only display text still offers manual copying when clipboard access fails', async () => {
  const page = setup({ textContent: 'https://rivals.test/mcp' });
  await page.copy();
  assert.match(page.status.textContent, /copy it manually/);
});
