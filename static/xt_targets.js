document.querySelectorAll('[data-xt-consult]').forEach((form) => {
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = form.querySelector('button');
    const output = form.nextElementSibling;
    button.disabled = true;
    output.textContent = 'Claude is reviewing this path…';
    try {
      const response = await fetch(form.action, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify(Object.fromEntries(new FormData(form))),
      });
      const result = await response.json();
      if (!response.ok || result.status !== 'ok') throw new Error(result.status);
      const heading = document.createElement('strong');
      heading.textContent = result.choice.label + ' · target ' + result.choice.target;
      const advice = document.createElement('p');
      advice.textContent = result.advice;
      const assumption = document.createElement('p');
      assumption.textContent = result.assumption;
      output.replaceChildren(heading, advice, assumption);
    } catch {
      output.textContent = 'AI review is unavailable. The calculated recommendation and evidence are above.';
    } finally {
      button.disabled = false;
    }
  });
});

document.querySelectorAll('a.xtw-cell').forEach((link) => {
  if (matchMedia('(min-width: 1070px)').matches) {
    link.hash = '';
  }
});
