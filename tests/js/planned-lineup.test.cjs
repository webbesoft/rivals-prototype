const { test } = require('node:test');
const assert = require('node:assert/strict');
const { runBrowserScript } = require('./browser-script.cjs');
const { formationError, swapError } = require('../../assets/js/planned-lineup.js');

function squad() {
  const types = [1, 1, 2, 2, 2, 2, 2, 3, 3, 3, 3, 3, 4, 4, 4];
  const xi = [1, 3, 4, 5, 8, 9, 10, 11, 13, 14, 15];
  return types.map((position, i) => ({ id: i + 1, position, starting: xi.includes(i + 1) }));
}

test('a legal midfield substitution preserves the starting count', () => {
  const players = squad();
  assert.equal(swapError(players, players[7], players[11]), '');
  assert.equal(players.filter(p => p.starting).length, 11);
  assert.equal(players[7].starting, true);
  assert.equal(players[11].starting, false);
});
test('changing formation is allowed when the resulting XI is legal', () => {
  const players = squad();
  assert.equal(swapError(players, players[12], players[5]), '');
});
test('a third defender cannot be replaced by a midfielder', () => {
  const players = squad();
  assert.match(swapError(players, players[2], players[11]), /2 defenders.*at least 3 defenders/);
  assert.equal(players[2].starting, true);
  assert.equal(players[11].starting, false);
});
test('goalkeeper substitutions work in both directions but reject outfield players', () => {
  const players = squad();
  assert.equal(swapError(players, players[0], players[1]), '');
  assert.equal(swapError(players, players[1], players[0]), '');
  assert.match(swapError(players, players[0], players[11]), /Goalkeepers can only swap with goalkeepers/);
});
test('the 12-player error says how to fix the selection', () => {
  const players = squad().filter(p => p.starting);
  players.push({ id: 12, position: 3 });
  assert.equal(formationError(players), 'You selected 12 starters. Select exactly 11: remove 1 player.');
});

test('invalid formations explain how to fix the XI', () => {
  const starters = positions => positions.map(position => ({ position }));
  for (const [positions, message] of [
    [[1, 2, 2, 2, 3, 3, 3, 4, 4], /add 2 players/],
    [[1, 1, 2, 2, 2, 3, 3, 3, 3, 4, 4], /exactly 1 goalkeeper/],
    [[1, 2, 2, 2, 2, 2, 2, 3, 3, 4, 4], /no more than 5 defenders/],
    [[1, 2, 3, 3, 3, 3, 3, 4, 4, 4, 4], /1 defender\. You need at least 3 defenders/],
  ]) assert.match(formationError(starters(positions)), message);
  const players = squad();
  assert.match(swapError(players, players[7], players[8]), /one starter and one substitute/);
});

function pitchEditor({ captain = 8, vice = 9, count = 15, invalidOnLoad = false, scores = {} } = {}) {
  function node(textContent = '') {
    const handlers = new Map(), classes = new Set();
    return {
      textContent, hidden: true, disabled: false, children: [], dataset: {}, fields: {},
      classList: {
        add: key => classes.add(key), remove: key => classes.delete(key),
        toggle(key, value) { if (value) classes.add(key); else classes.delete(key); },
      },
      addEventListener(name, fn) {
        if (!handlers.has(name)) handlers.set(name, []);
        handlers.get(name).push(fn);
      },
      fire(type, details = {}) {
        const event = { type, preventDefault() { this.prevented = true; }, stopImmediatePropagation() {}, ...details };
        for (const fn of handlers.get(type) || []) fn(event);
        return event;
      },
      querySelector(key) { return this.fields[key]; },
      setAttribute(key, value) { this[key] = value; },
      focus() { this.focused = true; },
      replaceChildren() { this.children = []; },
      append(child) { this.children.push(child); },
      insertBefore(child, before) {
        if (child.parent) child.parent.children.splice(child.parent.children.indexOf(child), 1);
        this.children.splice(before ? this.children.indexOf(before) : this.children.length, 0, child);
        child.parent = this;
      },
    };
  }
  const section = node(), pitch = node(), form = node(), document = node();
  function field(parent, name, value) {
    const result = node(value);
    parent.fields['[data-lineup-' + name + ']'] = result;
    return result;
  }
  section.fields['[data-lineup-form]'] = form;
  section.fields['[data-lineup-pitch-editor]'] = pitch;
  form.elements = { mode: { value: 'optimised' } };
  const inputs = field(form, 'inputs');
  const points = field(pitch, 'points', '62.1');
  field(pitch, 'points-note', 'Projected');
  field(pitch, 'title', 'Best XI');
  field(pitch, 'formation');
  pitch.fields['.lineup-pitch'] = node();
  const rows = [1, 2, 3, 4].map(i => field(pitch, 'position="' + i + '"'));
  const bench = field(pitch, 'bench');
  for (const name of ['count', 'actions', 'captain', 'vice', 'undo', 'save']) field(section, name);
  const feedback = field(section, 'feedback'), state = field(section, 'save-state', 'Saved');
  const error = field(section, 'error');
  error.hidden = !invalidOnLoad;
  error.fields.strong = node();
  error.fields.p = node();
  field(error, 'error-detail');
  const players = squad().slice(0, count).map(({ id, position, starting }) => {
    const player = node(), button = field(player, 'select');
    player.dataset = { lineupPlayer: String(id), name: 'Player ' + id, position: String(position),
      points: String(scores[id] ?? (16 - id)), starting: String(starting), captain: String(id === captain), vice: String(id === vice) };
    player.fields['.lineup-bench-position'] = node();
    player.fields['.lineup-kit'] = {
      append(armband) {
        player.fields['.lineup-armband'] = armband;
        armband.remove = () => { delete player.fields['.lineup-armband']; };
      },
    };
    player.fields.button = button;
    button.closest = selector => selector === '[data-lineup-select]' ? button : player;
    return player;
  });
  const buttons = players.map(p => p.fields.button);
  const comparison = node();
  pitch.querySelectorAll = selector => ({
    '[data-lineup-player]': players, '[data-lineup-position]': rows, '[data-lineup-comparison]': [comparison],
  })[selector];
  section.querySelectorAll = () => buttons;
  section.matches = selector => selector === '.planner-panel';
  document.createElement = () => node();
  document.querySelectorAll = () => [section];
  runBrowserScript('assets/js/planned-lineup.js', { document });
  function click(action) {
    section.fire('click', { target: { closest: selector => selector.split(', ').includes('[data-lineup-' + action + ']') } });
  }
  return {
    form, inputs: name => inputs.children.filter(i => i.name === name).map(i => i.value),
    section, document, points, state, feedback, error, bench, comparison, buttons,
    armband: id => players[id - 1].fields['.lineup-armband']?.textContent,
    choose: id => section.fire('click', { target: buttons[id - 1] }), click,
  };
}

test('pitch substitutions update submitted starters and armbands, then undo restores the published XI', () => {
  const page = pitchEditor();
  const starters = page.inputs('starters');
  page.choose(8);
  page.choose(12);
  assert.deepEqual(page.inputs('starters'), starters.filter(id => id !== 8).concat(12).sort((a, b) => a - b));
  assert.deepEqual(page.inputs('captain'), [12]);
  assert.deepEqual(page.inputs('vice'), [9]);
  assert.equal(page.form.elements.mode.value, 'planned');
  assert.equal(page.points.textContent, '—');
  assert.equal(page.comparison.hidden, true);
  assert.equal(page.bench.children[0].dataset.position, '1');
  assert.match(page.state.textContent, /Unsaved changes.*captain/);

  page.choose(9);
  page.click('captain');
  assert.deepEqual(page.inputs('captain'), [9]);
  assert.deepEqual(page.inputs('vice'), [12]);
  page.choose(9);
  page.click('vice');
  assert.deepEqual(page.inputs('captain'), [12]);
  assert.deepEqual(page.inputs('vice'), [9]);
  page.click('undo');
  assert.deepEqual(page.inputs('starters'), starters);
  assert.deepEqual(page.inputs('captain'), [8]);
  assert.deepEqual(page.inputs('vice'), [9]);
  assert.equal(page.points.textContent, '62.1');
  assert.equal(page.comparison.hidden, false);
  assert.equal(page.form.elements.mode.value, 'optimised');
  assert.equal(page.state.textContent, 'Saved');
});

test('illegal swaps and cancelled selections preserve the draft', () => {
  const page = pitchEditor();
  const original = page.inputs('starters');
  page.choose(1);
  page.choose(12);
  assert.match(page.error.fields['[data-lineup-error-detail]'].textContent, /Goalkeepers can only swap/);
  assert.equal(page.error.focused, true);
  assert.deepEqual(page.inputs('starters'), original);
  page.click('cancel');
  assert.equal(page.buttons[0]['aria-pressed'], 'false');
  page.choose(9);
  page.section.fire('keydown', { key: 'Escape' });
  assert.equal(page.buttons[8]['aria-pressed'], 'false');
  page.choose(9);
  page.section.fire('change', { target: { matches: () => true } });
  assert.equal(page.buttons[8]['aria-pressed'], 'false');
});

test('a save locks the pitch until completion and preserves the lineup for a retry', () => {
  const page = pitchEditor();
  page.document.fire('DOMContentLoaded');
  page.document.fire('htmx:load', { detail: { elt: page.section } });
  page.document.fire('htmx:load', { target: page.section });
  page.choose(9);
  page.section.fire('change', { target: { matches: () => false } });
  assert.equal(page.buttons[8]['aria-pressed'], 'true');
  page.choose(12);
  assert.deepEqual(page.inputs('vice'), [12]);
  assert.match(page.state.textContent, /vice-captain/);
  const draft = page.inputs('starters');
  page.buttons[0].disabled = true;
  assert.ok(!page.form.fire('submit').prevented);
  page.form.fire('htmx:beforeSend');
  assert.ok(page.buttons.every(b => b.disabled));
  assert.equal(page.form.fire('submit').prevented, true);
  page.click('undo');
  assert.deepEqual(page.inputs('starters'), draft);
  page.form.fire('htmx:swapError');
  assert.equal(page.form['aria-busy'], 'false');
  assert.equal(page.buttons[0].disabled, true);
  assert.equal(page.buttons[1].disabled, false);
  assert.equal(page.error.hidden, false);
  assert.match(page.error.fields['[data-lineup-error-detail]'].textContent, /try saving again/);
  page.form.fire('htmx:beforeSend');
  page.form.fire('htmx:afterRequest', { detail: { successful: true } });
  assert.equal(page.error.hidden, true);
  assert.deepEqual(page.inputs('starters'), draft);
});

test('bench order puts the keeper first and breaks equal forecasts by player ID', () => {
  const page = pitchEditor({ scores: { 2: 0, 6: 5, 7: 6, 12: 5 } });
  assert.deepEqual(page.bench.children.map(p => Number(p.dataset.lineupPlayer)), [2, 7, 6, 12]);
});

test('a planned XI needs distinct captains and switching to optimised mode permits a new projection', () => {
  const page = pitchEditor({ vice: 8 });
  page.form.elements.mode.value = 'planned';
  page.form.fire('change');
  assert.match(page.feedback.textContent, /compare transfers/);
  assert.equal(page.form.fire('submit').prevented, true);
  assert.match(page.error.fields['[data-lineup-error-detail]'].textContent, /different starting captain/);
  page.form.elements.mode.value = 'optimised';
  page.form.fire('change');
  assert.match(page.feedback.textContent, /restore the best projected XI/);
  assert.ok(!page.form.fire('submit').prevented);
});

test('selecting a substitute first moves the captain armband onto the incoming starter', () => {
  const page = pitchEditor();
  page.choose(12);
  page.choose(8);
  assert.equal(page.armband(12), 'C');
  assert.equal(page.armband(8), undefined);
  page.click('undo');
  assert.equal(page.armband(8), 'C');
  assert.equal(page.armband(12), undefined);
  page.choose(8);
  page.choose(8);
  assert.equal(page.buttons[7]['aria-pressed'], 'false');
});

test('incomplete squads stay uneditable and server validation errors receive focus', () => {
  assert.deepEqual(pitchEditor({ count: 14 }).inputs('starters'), []);
  const page = pitchEditor({ captain: null, vice: null, invalidOnLoad: true });
  assert.equal(page.error.focused, true);
  assert.deepEqual(page.inputs('captain'), ['']);
  assert.deepEqual(page.inputs('vice'), ['']);
  page.form.fire('htmx:beforeSend');
  page.form.fire('change');
  assert.equal(page.state.textContent, 'Saved');
  page.form.fire('htmx:afterRequest', { detail: { successful: false } });
  page.form.fire('htmx:onLoadError');
  assert.equal(page.form['aria-busy'], 'false');
  assert.equal(page.error.hidden, false);
});

test('an ordinary substitution keeps both armbands and shows the unsaved state', () => {
  const page = pitchEditor();
  page.choose(10);
  page.choose(12);
  assert.equal(page.state.textContent, 'Unsaved changes');
  assert.deepEqual(page.inputs('captain'), [8]);
  assert.deepEqual(page.inputs('vice'), [9]);
});
