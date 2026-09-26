/* Refresh dependent choices locally; form submission also works without JS. */
(() => {
  document.getElementById('print-diagram')?.addEventListener('click', () => window.print());
  const catalog = JSON.parse(document.getElementById('selection-catalog').textContent);
  const disease = document.getElementById('selection-disease');
  const exposure = document.getElementById('selection-exposure');
  const outcome = document.getElementById('selection-outcome');
  function options(select, values) {
    if (!select) return;
    const previous = select.value;
    select.replaceChildren(...values.map(value => new Option(value, value)));
    if (values.includes(previous)) select.value = previous;
  }
  disease.addEventListener('change', () => {
    options(exposure, Object.keys(catalog[disease.value] || {}));
    options(outcome, (catalog[disease.value] || {})[exposure.value] || []);
  });
  exposure.addEventListener('change', () => {
    options(outcome, (catalog[disease.value] || {})[exposure.value] || []);
  });
})();
