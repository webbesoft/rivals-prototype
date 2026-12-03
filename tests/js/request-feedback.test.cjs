const test = require('node:test');
const assert = require('node:assert/strict');
const { runBrowserScript } = require('./browser-script.cjs');

// Small DOM fixture; these tests exercise events rather than exported internals.
class Element {
  constructor(tag, attrs = {}, parent = null) {
    this.tagName = tag.toUpperCase();
    this.attrs = { ...attrs };
    this.parent = parent;
    this.dataset = {};
    this.classes = new Set();
    this.classList = {
      add: name => this.classes.add(name),
      remove: name => this.classes.delete(name),
      contains: name => this.classes.has(name),
    };
    if (['BUTTON', 'INPUT'].includes(this.tagName)) this.disabled = false;
    if (this.tagName === 'FORM') { this.elements = []; this.method = 'post'; }
    if (parent?.tagName === 'FORM') { this.form = parent; parent.elements.push(this); }
    if (attrs.href) this.href = new URL(attrs.href, 'https://rivals.test/teams/1/').href;
  }
  getAttribute(name) { return this.attrs[name] ?? null; }
  hasAttribute(name) { return name in this.attrs; }
  setAttribute(name, value) { this.attrs[name] = value; }
  removeAttribute(name) { delete this.attrs[name]; }
  matches(selector) {
    return selector.split(',').some(part => {
      part = part.trim();
      if (part.includes(':not([type])')) return this.tagName === 'BUTTON' && !this.hasAttribute('type');
      const [, tag, attr, value] = part.match(/^(\w+)?(?:\[([\w-]+)(?:="([^"]*)")?\])?$/) || [];
      return (tag || attr) && (!tag || this.tagName === tag.toUpperCase()) &&
        (!attr || (this.hasAttribute(attr) && (value === undefined || this.getAttribute(attr) === value)));
    });
  }
  closest(selector) { return this.matches(selector) ? this : this.parent?.closest(selector) || null; }
}

function setup({ announcer = true } = {}) {
  const listeners = {}, windowListeners = {}, timers = [];
  const status = { hidden: true, textContent: '' };
  runBrowserScript('assets/js/request-feedback.js', {
    document: {
      querySelector: () => announcer ? status : null,
      addEventListener(name, handler, capture = false) {
        (listeners[name] ||= []).push({ handler, capture });
      },
    },
    window: {
      location: new URL('https://rivals.test/teams/1/'),
      addEventListener: (name, handler) => { windowListeners[name] = handler; },
    },
    URL,
    setTimeout: handler => timers.push(handler),
  });
  function fire(name, target, options = {}) {
    const event = {
      target, button: 0, defaultPrevented: false, ...options,
      preventDefault() { this.defaultPrevented = true; },
      stopImmediatePropagation() { this.stopped = true; },
    };
    for (const { handler } of [...(listeners[name] || [])].sort((a, b) => Number(b.capture) - Number(a.capture))) {
      handler(event);
      if (event.stopped) break;
    }
    return event;
  }
  const ajax = (name, elt, xhr, extras = {}) => fire(`htmx:${name}`, elt, { detail: { elt, xhr, ...extras } });
  return {
    fire, ajax, status,
    flush: () => { while (timers.length) timers.shift()(); },
    pageshow: persisted => windowListeners.pageshow({ persisted }),
  };
}

test('comparison buttons reject duplicate clicks and requests until completion', () => {
  const s = setup(), button = new Element('button'), xhr = {};
  button.dataset.loadingLabel = 'Comparing teams…';
  s.ajax('beforeRequest', button, xhr);
  assert.equal(button.disabled, true);
  assert.equal(button.getAttribute('aria-busy'), 'true');
  assert.equal(s.status.textContent, 'Comparing teams…');
  assert.equal(s.fire('click', button).defaultPrevented, true);
  assert.equal(s.ajax('beforeRequest', button, {}).defaultPrevented, true);
  s.ajax('afterRequest', button, xhr);
  assert.equal(button.disabled, false);
  assert.equal(button.getAttribute('aria-busy'), null);
  assert.equal(s.status.hidden, true);
  assert.equal(s.ajax('beforeRequest', button, {}).defaultPrevented, false);
});

for (const outcome of ['timeout', 'sendError', 'sendAbort', 'onLoadError', 'swapError']) {
  test(`${outcome} releases all submit controls and permits retry`, () => {
    const s = setup(), form = new Element('form'), xhr = {};
    const first = new Element('button', { type: 'submit' }, form);
    const second = new Element('button', { type: 'submit' }, form);
    const disabled = new Element('button', { type: 'submit' }, form);
    disabled.disabled = true;
    s.ajax('beforeRequest', form, xhr);
    assert.equal(first.disabled, true);
    assert.equal(second.disabled, true);
    assert.equal(s.fire('submit', form).defaultPrevented, true);
    s.ajax(outcome, form, xhr);
    assert.equal(first.disabled, false);
    assert.equal(second.disabled, false);
    assert.equal(disabled.disabled, true);
    assert.equal(s.status.hidden, true);
  });
}

test('native forms preserve named submitter values during serialization', () => {
  const s = setup(), form = new Element('form');
  const preview = new Element('button', { type: 'submit', name: 'action', value: 'preview' }, form);
  const email = new Element('button', { type: 'submit', name: 'action', value: 'test' }, form);
  s.fire('submit', form, { submitter: preview });
  assert.equal(preview.disabled, false);
  assert.equal(preview.getAttribute('name'), 'action');
  assert.equal(preview.getAttribute('value'), 'preview');
  assert.equal(s.fire('click', email).defaultPrevented, true);
  assert.equal(s.fire('submit', form, { submitter: email }).defaultPrevented, true);
  s.flush();
  assert.equal(preview.disabled, true);
  assert.equal(email.disabled, true);
});

test('restoring from browser history clears stale disabled states', () => {
  const s = setup(), link = new Element('a', { href: '/teams/2/compare/' });
  s.fire('click', link);
  assert.equal(link.getAttribute('aria-disabled'), 'true');
  assert.equal(s.fire('click', link, { ctrlKey: true }).defaultPrevented, false);
  s.pageshow(false);
  assert.equal(link.getAttribute('aria-disabled'), 'true');
  s.pageshow(true);
  assert.equal(link.getAttribute('aria-disabled'), null);
  assert.equal(s.status.hidden, true);
  assert.equal(s.fire('click', link).defaultPrevented, false);
});

test('same comparison destination cannot be requested through another link', () => {
  const s = setup();
  s.fire('click', new Element('a', { href: '/teams/2/compare/' }));
  assert.equal(s.fire('click', new Element('a', { href: '/teams/2/compare/' })).defaultPrevented, true);
});

test('modified clicks, downloads, external links and local anchors stay native', () => {
  for (const [href, options, attrs] of [
    ['/teams/2/', { ctrlKey: true }, {}],
    ['/teams/2/', { metaKey: true }, {}],
    ['/teams/2/', { shiftKey: true }, {}],
    ['/teams/2/', { altKey: true }, {}],
    ['/teams/2/', { button: 1 }, {}],
    ['/report.png', {}, { download: '' }],
    ['https://example.com/', {}, {}],
    ['#', {}, {}], ['#lineup', {}, {}], ['/teams/1/#lineup', {}, {}],
    ['/teams/2/', {}, { 'data-no-loading': '' }],
  ]) {
    const s = setup(), link = new Element('a', { href, ...attrs });
    assert.equal(s.fire('click', link, options).defaultPrevented, false);
    assert.equal(s.status.hidden, true);
  }
});

test('links and forms opening a separate tab leave the current page ready', () => {
  const page = setup();
  const link = new Element('a', { href: '/teams/2/' });
  link.target = '_blank';
  page.fire('click', link);
  const form = new Element('form');
  const submitter = new Element('button', { type: 'submit' }, form);
  submitter.formTarget = '_blank';
  page.fire('submit', form, { submitter });
  form.target = '_blank';
  page.fire('submit', form);
  page.flush();
  assert.equal(submitter.disabled, false);
  assert.equal(link.getAttribute('aria-busy'), null);
  assert.equal(page.status.hidden, true);
});

test('dialog forms, invalid/canceled submissions and local buttons never lock', () => {
  const s = setup(), form = new Element('form');
  form.method = 'dialog';
  s.fire('submit', form);
  const canceled = new Element('form');
  s.fire('submit', canceled, { defaultPrevented: true });
  s.fire('click', new Element('button', { type: 'button' }));
  assert.equal(s.status.hidden, true);
});

test('a replaced HTMX form unlocks through the request identity', () => {
  const s = setup(), old = new Element('form'), xhr = {};
  new Element('button', { type: 'submit' }, old);
  s.ajax('beforeRequest', old, xhr);
  s.ajax('afterRequest', new Element('div'), xhr);
  assert.equal(s.status.hidden, true);
});

test('polling containers and live search inputs do not lock user controls', () => {
  const s = setup();
  s.ajax('beforeRequest', new Element('div', { 'hx-trigger': 'every 60s' }), {});
  const input = new Element('input', { type: 'search' });
  s.ajax('beforeRequest', input, {});
  assert.equal(input.disabled, false);
  assert.equal(s.status.hidden, true);
});

test('finishing an older request cannot unlock a retried action', () => {
  const s = setup(), button = new Element('button'), first = {}, second = {};
  s.ajax('beforeRequest', button, first);
  s.ajax('timeout', button, first);
  s.ajax('beforeRequest', button, second);
  s.ajax('afterRequest', button, first);
  assert.equal(button.disabled, true);
  s.ajax('afterRequest', button, second);
  assert.equal(button.disabled, false);
});

test('cancellation by a later event handler restores the action', () => {
  const s = setup(), button = new Element('button');
  const event = s.ajax('beforeRequest', button, {});
  event.preventDefault();
  s.flush();
  assert.equal(button.disabled, false);
  assert.equal(s.status.hidden, true);
});

test('finishing a request restores the pre-existing accessibility state', () => {
  const page = setup(), xhr = {};
  const link = new Element('a', { 'hx-get': '/panel', 'aria-busy': 'false', 'aria-disabled': 'false' });
  page.ajax('beforeRequest', link, xhr);
  assert.equal(link.getAttribute('aria-busy'), 'true');
  page.ajax('afterRequest', link, xhr);
  assert.equal(link.getAttribute('aria-busy'), 'false');
  assert.equal(link.getAttribute('aria-disabled'), 'false');
});

test('cancelled native navigation and form submission restore loading state', () => {
  for (const [name, target] of [['click', new Element('a', { href: '/teams/2/' })], ['submit', new Element('form')]]) {
    const page = setup();
    const event = page.fire(name, target);
    assert.equal(page.status.hidden, false);
    event.preventDefault();
    page.flush();
    assert.equal(page.status.hidden, true);
  }
});

test('restoring a page before deferred submit runs keeps its form enabled even without an announcer', () => {
  const page = setup({ announcer: false });
  const form = new Element('form');
  const button = new Element('button', { type: 'submit' }, form);
  page.fire('submit', form);
  page.pageshow(true);
  page.flush();
  assert.equal(button.disabled, false);
  assert.equal(button.getAttribute('aria-busy'), null);
});

test('HTMX announces the triggering submitter and permits unrelated clicks inside a pending form', () => {
  const page = setup(), form = new Element('form'), xhr = {};
  const submitter = new Element('button', { type: 'submit' }, form);
  submitter.dataset.loadingLabel = 'Saving plan…';
  page.ajax('beforeRequest', form, xhr, { requestConfig: { triggeringEvent: { submitter } } });
  assert.equal(page.status.textContent, 'Saving plan…');
  assert.equal(page.fire('click', new Element('div', {}, form)).defaultPrevented, false);
  assert.equal(page.fire('click', new Element('button', { type: 'button' }, form)).defaultPrevented, false);
  assert.equal(page.fire('click', new Element('button', { type: 'submit' }, form)).defaultPrevented, true);
  page.ajax('afterRequest', form, xhr);
  assert.equal(page.status.hidden, true);
});
