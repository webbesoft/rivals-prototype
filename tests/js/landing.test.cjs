const test = require('node:test');
const assert = require('node:assert/strict');
const { runBrowserScript } = require('./browser-script.cjs');

function setup(panelCount = 3) {
  const panels = Array.from({ length: panelCount }, () => ({ hidden: false }));
  let focused;
  const tabs = [0, 1, 2].map(index => ({
    handlers: {},
    getAttribute: () => 'panel-' + index,
    setAttribute(key, value) { this[key] = value; },
    addEventListener(name, fn) { this.handlers[name] = fn; },
    focus() { focused = index; },
  }));
  const tablist = { hidden: true, querySelectorAll: () => tabs };
  runBrowserScript('assets/js/landing.js', { document: {
    querySelector: () => tablist,
    getElementById: id => panels[Number(id.slice(6))],
  } });
  function selected(index) {
    assert.deepEqual(tabs.map(t => t['aria-selected']), tabs.map((_, i) => String(i === index)));
    assert.deepEqual(tabs.map(t => t.tabIndex), tabs.map((_, i) => i === index ? 0 : -1));
    assert.deepEqual(panels.map(p => p.hidden), panels.map((_, i) => i !== index));
  }
  return { tabs, tablist, selected, focused: () => focused };
}

test('rival tabs keep visibility, focus and keyboard navigation in sync', () => {
  const page = setup();
  assert.equal(page.tablist.hidden, false);
  page.selected(0);
  page.tabs[1].handlers.click();
  page.selected(1);
  for (const [from, key, to] of [[1, 'End', 2], [2, 'ArrowRight', 0], [0, 'ArrowLeft', 2], [2, 'Home', 0]]) {
    let prevented = false;
    page.tabs[from].handlers.keydown({ key, preventDefault() { prevented = true; } });
    assert.equal(prevented, true);
    assert.equal(page.focused(), to);
    page.selected(to);
  }
  page.tabs[0].handlers.keydown({ key: 'Tab', preventDefault: () => assert.fail('trapped focus') });
  page.selected(0);
});

test('an incomplete set of panels keeps the static view', () => {
  const page = setup(2);
  assert.equal(page.tablist.hidden, true);
  assert.deepEqual(page.tabs[0].handlers, {});
});

test('a landing page without rivalry data keeps its static content', () => {
  runBrowserScript('assets/js/landing.js', { document: {
    querySelector: () => null,
    getElementById: () => assert.fail('unexpected panel lookup'),
  } });
});
