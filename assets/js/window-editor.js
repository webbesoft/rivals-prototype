(() => {
  function update(form) {
    const {week, move, chip, out, in: buy} = form.elements;
    for (const summary of form.querySelectorAll('[data-saved-week]')) {
      summary.hidden = summary.dataset.savedWeek !== week.value;
    }
    const allWeeks = week.value === 'all';
    move.closest('label').hidden = move.disabled = allWeeks;
    for (const option of chip.options) {
      const singleWeek = ['bboost', 'freehit'].includes(option.value);
      option.hidden = option.disabled = allWeeks && singleWeek;
      if (option.disabled && option.selected) chip.value = '';
    }
    const keep = !allWeeks && move.value === 'keep';
    const sell = !allWeeks && move.value === 'buy';
    out.closest('label').hidden = out.disabled = !keep && !sell;
    out.required = keep;
    out.options[0].textContent = keep ? 'Choose player' : 'Any player';
    form.querySelector('[data-owned-label]').textContent = keep ? 'Keep' : 'Sell';
    buy.closest('label').hidden = buy.disabled = !sell;
    buy.required = sell;
    const position = sell && out.selectedOptions[0]?.dataset.position;
    for (const option of buy.options) {
      const mismatch = Boolean(option.value && position && option.dataset.position !== position);
      option.hidden = option.disabled = mismatch;
      if (mismatch && option.selected) buy.value = '';
    }
  }

  function initialise(root) {
    const form = root.matches?.('[data-window-editor]') ? root : root.querySelector('[data-window-editor]');
    if (form) update(form);
  }

  document.addEventListener('change', event => {
    const form = event.target.closest('[data-window-editor]');
    if (form) update(form);
  });
  document.addEventListener('htmx:load', event => initialise(event.detail.elt));
  document.addEventListener('htmx:afterSettle', event => {
    if (event.detail.requestConfig?.elt?.matches('[data-window-editor], [data-chip-date]')) {
      document.getElementById('window-results')?.focus({preventScroll: true});
    }
  });
  initialise(document);
})();
