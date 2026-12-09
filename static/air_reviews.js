(() => {
  const form = document.getElementById('air-review-form');
  const client = document.getElementById('review-client');
  if (client) {
    const nameField = document.getElementById('review-new-client');
    const name = document.getElementById('review-name');
    const phone = document.getElementById('review-phone');

    function showClientFields(changed) {
      const isNew = client.value === 'new';
      nameField.hidden = !isNew;
      name.required = isNew;
      name.disabled = !isNew;
      phone.required = true;
      if (changed || !phone.value) {
        phone.value = client.selectedOptions[0]?.dataset.phone || '';
      }
    }
    showClientFields(false);
    client.addEventListener('change', () => showClientFields(true));
  }

  const anchor = document.getElementById('review-anchor');
  const next = document.getElementById('review-next');
  function dateLimits() {
    const value = form.dataset.fixedAnchor || anchor.value;
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return { min: '', suggested: '' };
    const [year, month, day] = value.split('-').map(Number);
    const followingDay = new Date(0);
    followingDay.setUTCFullYear(year, month - 1, day + 1);
    const suggested = new Date(0);
    // O dia zero do mês seguinte é o último dia do mês de destino.
    suggested.setUTCFullYear(year, month + 6, 0);
    suggested.setUTCDate(Math.min(day, suggested.getUTCDate()));
    const iso = date => date.getUTCFullYear() <= 9999 ? date.toISOString().slice(0, 10) : '';
    return { min: iso(followingDay), suggested: iso(suggested) };
  }

  let useSuggestion = !next.value || next.value === dateLimits().suggested;
  function refreshDates() {
    const { min, suggested } = dateLimits();
    next.min = min;
    if (useSuggestion) next.value = suggested;
  }
  next.addEventListener('input', () => {
    useSuggestion = !next.value || next.value === dateLimits().suggested;
  });
  anchor.addEventListener('input', refreshDates);
  anchor.addEventListener('change', refreshDates);
  refreshDates();
})();
