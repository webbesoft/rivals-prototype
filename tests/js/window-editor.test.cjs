const test = require('node:test');
const assert = require('node:assert/strict');
const { runBrowserScript } = require('./browser-script.cjs');

test('week controls follow the transfer, chip and outgoing position', () => {
  const events = {};
  const label = {};
  const select = value => {
    const parent = {};
    return { value, closest: () => parent };
  };
  const option = (value, position) => ({value, dataset: {position}});
  const elements = {
    week: select('15'), move: select('roll'), chip: select(''), out: select(''), in: select(''),
  };
  elements.chip.options = [option(''), option('freehit'), option('save-boost')];
  elements.out.options = [option(''), option('1', 'FWD')];
  elements.out.selectedOptions = [];
  elements.in.options = [option(''), option('2', 'DEF'), option('3', 'FWD')];
  const summary = {dataset: {savedWeek: '15'}};
  const form = {elements, querySelectorAll: () => [summary], querySelector: () => label, matches: () => true};
  let focused = 0;
  const document = {
    addEventListener: (type, handler) => {events[type] = handler;},
    querySelector: () => form,
    getElementById: () => ({focus: () => focused++}),
  };
  runBrowserScript('assets/js/window-editor.js', {document});
  const change = () => events.change({target: {closest: () => form}});
  assert.equal(summary.hidden, false);
  assert.ok(elements.out.disabled && elements.in.disabled);

  elements.move.value = 'keep';
  change();
  assert.equal(label.textContent, 'Keep');
  assert.equal(elements.out.disabled, false);
  assert.ok(elements.out.required && elements.in.disabled);

  elements.move.value = 'buy';
  elements.out.selectedOptions = [elements.out.options[1]];
  elements.in.options[1].selected = true;
  elements.in.value = '2';
  change();
  assert.equal(label.textContent, 'Sell');
  assert.equal(elements.in.options[1].hidden, true);
  assert.equal(elements.in.options[2].disabled, false);
  assert.equal(elements.in.value, '');
  assert.ok(elements.in.required && !elements.out.required);

  elements.week.value = 'all';
  elements.chip.value = 'freehit';
  elements.chip.options[1].selected = true;
  change();
  assert.ok(elements.move.disabled && elements.out.disabled && elements.in.disabled);
  assert.ok(elements.chip.options[1].disabled);
  assert.equal(elements.chip.options[2].disabled, false);
  assert.equal(elements.chip.value, '');
  assert.equal(summary.hidden, true);

  elements.week.value = '16';
  events['htmx:load']({detail: {elt: form}});
  assert.equal(elements.move.disabled, false);
  events['htmx:load']({detail: {elt: {querySelector: () => null}}});
  events.change({target: {closest: () => null}});
  events['htmx:afterSettle']({detail: {requestConfig: {elt: {matches: () => true}}}});
  events['htmx:afterSettle']({detail: {}});
  assert.equal(focused, 1);
});
