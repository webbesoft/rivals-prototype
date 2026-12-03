const test = require('node:test');
const assert = require('node:assert/strict');
const { runBrowserScript } = require('./browser-script.cjs');

test('returning sign-in submits the CSRF form without another click', () => {
  let submissions = 0;
  runBrowserScript('assets/js/email-sign-in.js', {
    document: {
      querySelector(selector) {
        assert.equal(selector, 'form[data-auto-sign-in]');
        return { requestSubmit() { submissions++; } };
      },
    },
  });
  assert.equal(submissions, 1);
});

test('pages without automatic sign-in do not submit', () => {
  runBrowserScript('assets/js/email-sign-in.js', { document: { querySelector: () => null } });
});
