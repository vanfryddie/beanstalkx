document.querySelectorAll('[data-xt-review]').forEach((button) => {
  button.addEventListener('click', async () => {
    const panel = button.nextElementSibling;
    button.disabled = true;
    panel.textContent = 'Claude is reviewing the calculated options…';
    try {
      const response = await fetch(button.dataset.xtReview, { credentials: 'same-origin' });
      const result = await response.json();
      if (result.status !== 'ok') throw new Error(result.status);
      const pick = result.choice;
      const heading = document.createElement('strong');
      const routes = Object.entries(pick.route_targets).map(([name, count]) => name + ' ' + count);
      heading.textContent = 'Claude: ' + pick.label
        + (pick.hire ? ' · +' + pick.hire + ' in ' + pick.source : '')
        + (routes.length && !['keep', 'hold', 'fix_rate'].includes(pick.action) ? ' · ' + routes.join(', ') : '');
      panel.replaceChildren(heading);
      for (const text of [result.reason, result.limitation]) {
        const line = document.createElement('p');
        line.textContent = text;
        panel.append(line);
      }
    } catch {
      panel.textContent = 'Claude could not return a checked review. The calculated evidence is above.';
    } finally {
      button.disabled = false;
    }
  });
});
