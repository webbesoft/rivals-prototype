const test = require('node:test');
const assert = require('node:assert/strict');
const { runBrowserScript } = require('./browser-script.cjs');

function setup() {
  const listeners = {};
  const navigations = [];
  const status = { hidden: true, textContent: '' };
  const panel = {
    dataset: { loadingMessage: 'Loading lineup…', errorMessage: 'Please try again.' },
    attributes: {},
    setAttribute(key, value) { this.attributes[key] = value; },
    querySelector() { return status; },
  };
  const elt = { closest: () => panel };
  runBrowserScript('assets/js/team-panels.js', {
    window: { location: { assign: (url) => navigations.push(url) } },
    document: { addEventListener: (name, handler) => { listeners[name] = handler; } },
  });
  const fire = (name, detail) => listeners[`htmx:${name}`]({ detail, target: elt });
  return { panel, status, elt, fire, navigations };
}

test('shows loading without an explicit target and clears after the form is replaced', () => {
  const { panel, status, elt, fire } = setup();
  const xhr = {};
  fire('beforeRequest', { elt, xhr });
  assert.equal(panel.attributes['aria-busy'], 'true');
  assert.equal(status.hidden, false);
  assert.equal(status.textContent, 'Loading lineup…');
  elt.closest = () => null;
  fire('afterRequest', { elt, xhr, successful: true });
  assert.equal(panel.attributes['aria-busy'], 'false');
  assert.equal(status.hidden, true);
});

test('an older request cannot clear a newer loading state; errors stay visible', () => {
  const { panel, status, elt, fire } = setup();
  const first = {};
  const latest = {};
  fire('beforeRequest', { target: elt, xhr: first });
  fire('beforeRequest', { target: elt, xhr: latest });
  fire('afterRequest', { target: elt, xhr: first, successful: false });
  assert.equal(panel.attributes['aria-busy'], 'true');
  assert.equal(status.textContent, 'Loading lineup…');
  fire('afterRequest', { target: elt, xhr: latest, successful: false });
  assert.equal(panel.attributes['aria-busy'], 'false');
  assert.equal(status.hidden, false);
  assert.equal(status.textContent, 'Please try again.');
});

test('a timeout without a successful flag clears loading and explains the failure', () => {
  const { panel, status, elt, fire } = setup();
  panel.dataset.timeoutMessage = 'Comparing your options took too long. Reload this page to try again.';
  const xhr = {};
  fire('beforeRequest', { elt, xhr });
  fire('afterRequest', { elt, xhr });
  fire('timeout', { elt, xhr });
  assert.equal(panel.attributes['aria-busy'], 'false');
  assert.equal(status.hidden, false);
  assert.equal(status.textContent, panel.dataset.timeoutMessage);
});

test('an older timeout cannot replace the current loading message', () => {
  const { panel, status, elt, fire } = setup();
  const first = {}, latest = {};
  fire('beforeRequest', { elt, xhr: first });
  fire('beforeRequest', { elt, xhr: latest });
  fire('timeout', { elt, xhr: first });
  assert.equal(panel.attributes['aria-busy'], 'true');
  assert.equal(status.textContent, 'Loading lineup…');
});

for (const name of ['onLoadError', 'swapError']) {
  test(`${name} clears loading even when afterRequest is never emitted`, () => {
    const { panel, status, elt, fire } = setup();
    const xhr = {};
    fire('beforeRequest', { elt, xhr });
    fire(name, { elt, xhr, successful: true });
    assert.equal(panel.attributes['aria-busy'], 'false');
    assert.equal(status.hidden, false);
    assert.equal(status.textContent, 'Please try again.');
  });
}

test('panels without a status element still release their busy state', () => {
  const { panel, elt, fire } = setup();
  panel.querySelector = () => null;
  const xhr = {};
  fire('beforeRequest', { elt, xhr });
  assert.equal(panel.attributes['aria-busy'], 'true');
  fire('onLoadError', { elt, xhr });
  assert.equal(panel.attributes['aria-busy'], 'false');
});

test('events unrelated to a panel leave its loading state untouched', () => {
  const { panel, fire } = setup();
  const elt = { closest: () => null };
  for (const name of ['beforeRequest', 'afterRequest', 'timeout', 'swapError']) {
    fire(name, { elt, xhr: {} });
  }
  assert.deepEqual(panel.attributes, {});
});

test('a request uses the bubbling event target when HTMX omits a target from its detail', () => {
  const { panel, status, fire } = setup();
  const xhr = {};
  fire('beforeRequest', { xhr });
  assert.equal(panel.attributes['aria-busy'], 'true');
  fire('afterRequest', { xhr, successful: true });
  assert.equal(status.hidden, true);
});

test('a blocked chip-date click opens its full-page URL only for the latest request', () => {
  const { elt, panel, fire, navigations } = setup();
  const link = {
    href: '/dashboard/decisions/?chip=freehit&week=15', closest: () => panel,
    matches: (selector) => selector === 'a[data-chip-date]',
  };
  const old = {}, xhr = {};
  fire('beforeRequest', { elt: link, xhr: old });
  fire('beforeRequest', { elt: link, xhr });
  fire('sendError', { elt: link, xhr: old });
  fire('sendError', { elt: link, xhr });
  elt.matches = () => false;
  fire('beforeRequest', { elt, xhr });
  fire('sendError', { elt, xhr });
  assert.deepEqual(navigations, [link.href]);
});
