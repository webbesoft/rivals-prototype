const test = require('node:test');
const assert = require('node:assert/strict');
const { runBrowserScript } = require('./browser-script.cjs');

function setup({ data = {}, native = true, failExport = false, shareError } = {}) {
  const labels = [], revoked = [], shares = [];
  function element() {
    return {
      hidden: true, handlers: {},
      addEventListener(name, handler) { this.handlers[name] = handler; },
      removeAttribute(name) { delete this[name]; },
    };
  }
  const trigger = element();
  trigger.dataset = {
    mine: '<My XI>', rival: 'Rival XI', myManager: 'Alice', rivalManager: 'Bob',
    myPoints: '704', rivalPoints: '690', gameweek: '10', myCaptain: 'Salah',
    rivalCaptain: 'Haaland', myForm: '54.0', rivalForm: '51.0',
    myForecast: '62.1', rivalForecast: '59.2', scoreSource: 'FPL entry totals',
    timestamp: '2026-11-12 10:00:00', ...data,
  };
  const preview = element(), save = element(), share = element(), status = element();
  const parts = { '[data-share-preview]': preview, '[data-share-save]': save,
    '[data-share-native]': share, '[data-share-status]': status };
  const dialog = element();
  dialog.querySelector = name => parts[name];
  dialog.showModal = () => { dialog.open = true; };
  const context = {
    fillRect() {}, measureText: value => ({ width: String(value).length * 12 }),
    fillText: value => labels.push(value),
  };
  const canvas = {
    getContext: () => context,
    toBlob: callback => callback(failExport ? null : { type: 'image/png' }),
  };
  runBrowserScript('assets/js/comparison-share.js', {
    document: {
      querySelector: selector => selector === '[data-comparison-share]' ? trigger : dialog,
      createElement: () => canvas,
    },
    navigator: native ? {
      canShare: () => true,
      share: async payload => { shares.push(payload); if (shareError) throw shareError; },
    } : {},
    File: class { constructor(parts, name, options) { this.name = name; this.type = options.type; } },
    URL: { createObjectURL: () => 'blob:comparison', revokeObjectURL: url => revoked.push(url) },
  });
  return { trigger, dialog, canvas, preview, save, share, status, labels, shares, revoked };
}

test('creates a portrait PNG with actual scores and a downloadable safe filename', async () => {
  const s = setup();
  assert.equal(s.trigger.hidden, false);
  await s.trigger.handlers.click();
  assert.equal(s.canvas.width, 1080);
  assert.equal(s.canvas.height, 1350);
  for (const label of ['<My XI>', '704', '690', '14 pts ahead', 'Salah', 'GW11 forecast']) {
    assert.ok(s.labels.includes(label), label);
  }
  assert.equal(s.save.download, 'rivalspy-My-XI-vs-Rival-XI.png');
  assert.equal(s.save.href, s.preview.src);
  assert.equal(s.save.hidden, false);
  await s.share.handlers.click();
  assert.equal(s.shares[0].files[0].type, 'image/png');
});

test('keeps genuine zero points while treating missing totals as unavailable', async () => {
  const zero = setup({ data: { myPoints: '0', rivalPoints: '12' } });
  await zero.trigger.handlers.click();
  assert.ok(zero.labels.includes('0'));
  assert.ok(zero.labels.includes('12 pts behind'));
  const missing = setup({ data: { myPoints: '', rivalPoints: '12' } });
  await missing.trigger.handlers.click();
  assert.ok(missing.labels.includes('Totals not available'));
  assert.ok(!missing.labels.includes('12 pts behind'));
});

test('offers download when native file sharing is unsupported', async () => {
  const s = setup({ native: false });
  await s.trigger.handlers.click();
  assert.equal(s.share.hidden, true);
  assert.equal(s.save.hidden, false);
});

test('an export failure leaves a retry message without a broken download', async () => {
  const s = setup({ failExport: true });
  await s.trigger.handlers.click();
  assert.match(s.status.textContent, /try again/);
  assert.equal(s.save.hidden, true);
});

test('cancellation preserves the ready preview; other share failures offer saving', async () => {
  for (const name of ['AbortError', 'NotAllowedError']) {
    const s = setup({ shareError: { name } });
    await s.trigger.handlers.click();
    await s.share.handlers.click();
    assert.equal(s.share.disabled, false);
    assert.match(s.status.textContent, name === 'AbortError' ? /ready/ : /Save PNG/);
    assert.equal(s.save.hidden, false);
  }
});

test('closing releases the generated image and reopening creates a new one', async () => {
  const s = setup();
  await s.trigger.handlers.click();
  s.dialog.open = false;
  s.dialog.handlers.close();
  assert.deepEqual(s.revoked, ['blob:comparison']);
  assert.equal(s.preview.src, undefined);
  assert.equal(s.save.href, undefined);
  await s.trigger.handlers.click();
  assert.equal(s.preview.src, 'blob:comparison');
});

test('long team names fit the graphic and tied totals are labelled', async () => {
  const page = setup({ data: { mine: 'X'.repeat(140), myPoints: '690' } });
  await page.trigger.handlers.click();
  assert.ok(page.labels.includes('X'.repeat(34) + '…'));
  assert.ok(page.labels.includes('Level on points'));
});

test('closing while the image is exporting discards the late result', async () => {
  const page = setup();
  let finish;
  page.canvas.toBlob = callback => { finish = callback; };
  const exportDone = page.trigger.handlers.click();
  page.dialog.open = false;
  page.dialog.handlers.close();
  finish({ type: 'image/png' });
  await exportDone;
  assert.equal(page.preview.src, undefined);
  assert.equal(page.save.hidden, true);
  await page.share.handlers.click();
  assert.deepEqual(page.shares, []);
});

test('missing labels and scores keep a downloadable image with safe defaults', async () => {
  const page = setup({ data: { mine: '⚽', myPoints: 'N/A', rivalPoints: '', gameweek: '' } });
  await page.trigger.handlers.click();
  assert.ok(page.labels.includes('PUBLISHED SQUADS'));
  assert.ok(page.labels.includes('Next gameweek forecast'));
  assert.ok(page.labels.includes('Totals not available'));
  assert.equal(page.labels.filter(label => label === '—').length, 2);
  assert.equal(page.save.download, 'rivalspy-team-vs-Rival-XI.png');
});

test('lack of canvas support leaves sharing disabled and offers a retry', async () => {
  const page = setup();
  page.canvas.getContext = () => null;
  await page.trigger.handlers.click();
  assert.equal(page.save.hidden, true);
  assert.match(page.status.textContent, /try again/);
});

test('browsers without modal dialogs keep the share control hidden', () => {
  const trigger = { hidden: true };
  runBrowserScript('assets/js/comparison-share.js', { document: {
    querySelector: selector => selector === '[data-comparison-share]' ? trigger : {},
  } });
  assert.equal(trigger.hidden, true);
});

test('reopening before the close event is delivered releases the previous image', async () => {
  const page = setup();
  await page.trigger.handlers.click();
  page.dialog.open = false;
  await page.trigger.handlers.click();
  assert.deepEqual(page.revoked, ['blob:comparison']);
  assert.equal(page.save.hidden, false);
});
