(() => {
  function prepareRow(row) {
    const controls = document.createElement('div');
    controls.className = 'row-controls';
    for (const [text, label, action] of [
      ['↑', '上へ移動', () => row.previousElementSibling?.before(row)],
      ['↓', '下へ移動', () => row.nextElementSibling?.after(row)],
      ['行を削除', '行を削除', () => {
        if (row.dataset.candidateId) {
          const box = document.querySelector('#link-candidates input[data-candidate-id="' + row.dataset.candidateId + '"]');
          if (box) box.checked = false;
        }
        const target = row.nextElementSibling || row.previousElementSibling;
        const add = row.closest('fieldset').querySelector('button.secondary-button');
        row.remove();
        (target?.querySelector('input') || add).focus();
      }],
    ]) {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = text;
      button.setAttribute('aria-label', label);
      button.addEventListener('click', () => {
        action();
        if (row.isConnected) button.focus();
      });
      controls.append(button);
    }
    row.append(controls);
    return row;
  }
  document.querySelectorAll('.artist-row, .purchase-row, .link-row').forEach(prepareRow);
  document.querySelector('#artist-fields').addEventListener('paste', event => {
    if (event.target.name !== 'artists' || event.target.value) return;
    const names = event.clipboardData.getData('text/plain').split(/\r?\n/).map(s => s.trim()).filter(Boolean);
    if (names.length < 2) return;
    event.preventDefault();
    event.target.value = names.shift();
    let row = event.target.closest('.artist-row');
    for (const name of names) {
      const next = prepareRow(document.querySelector('#artist-row-template').content.firstElementChild.cloneNode(true));
      next.querySelector('input').value = name;
      row.after(next);
      row = next;
    }
    row.querySelector('input').focus();
  });
  const addRow = (buttonSelector, fieldsSelector, templateSelector) => {
    const addButton = document.querySelector(buttonSelector);
    const fields = document.querySelector(fieldsSelector);
    const template = document.querySelector(templateSelector);
    if (!addButton || !fields || !template) return;
    addButton.addEventListener('click', () => {
      fields.appendChild(prepareRow(template.content.firstElementChild.cloneNode(true))).querySelector("input").focus();
    });
  };
  addRow('[data-add-artist]', '#artist-fields', '#artist-row-template');
  addRow('[data-add-purchase]', '#purchase-fields', '#purchase-row-template');
  addRow('[data-add-link]', '#link-fields', '#link-row-template');
  const candidateButton = document.querySelector('[data-load-link-candidates]');
  const candidateContainer = document.querySelector('#link-candidates');
  const eventDate = document.querySelector('[name="event_date"]');
  const eventTitle = document.querySelector('[name="title"]');
  const venue = document.querySelector('[name="venue"]');
  const linkFields = document.querySelector('#link-fields');
  const escapeHtml = (value) => String(value).replace(/[&<>\"']/g, (character) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '\"': '&quot;', "'": '&#39;'}[character]));
  const addCandidate = (candidate) => {
    const candidateId = String(candidate.id);
    if ([...linkFields.querySelectorAll('[name="link_candidate_ids"]')].some((input) => input.value === candidateId)) return;
    const row = document.querySelector('#link-row-template').content.firstElementChild.cloneNode(true);
    row.dataset.candidateId = candidateId;
    row.querySelector('[name="link_labels"]').value = candidate.kind === 'flickr' ? 'Flickr' : 'Blog';
    row.querySelector('[name="link_titles"]').value = candidate.title;
    row.querySelector('[name="link_urls"]').value = candidate.url;
    row.querySelector('[name="link_candidate_ids"]').value = candidateId;
    linkFields.appendChild(prepareRow(row));
  };
  const removeCandidate = (candidate) => {
    const candidateId = String(candidate.id);
    [...linkFields.querySelectorAll('.link-row[data-candidate-id]')]
      .find((row) => row.dataset.candidateId === candidateId)?.remove();
  };
  if (candidateButton) candidateButton.addEventListener('click', async () => {
    if (!eventDate.value) {
      candidateContainer.textContent = '先に開催日を入力してください。';
      return;
    }
    candidateContainer.textContent = '候補を読み込んでいます…';
    const query = new URLSearchParams({event_date: eventDate.value, title: eventTitle.value, venue: venue.value});
    try {
      const response = await fetch('/api/link-candidates?' + query.toString());
      if (!response.ok) throw new Error('候補の取得に失敗しました。');
      const data = await response.json();
      if (!data.candidates.length) {
        candidateContainer.textContent = '一致する候補がありません。各リンク元の「今すぐ更新」と手動リンクをお試しください。';
        return;
      }
      candidateContainer.innerHTML = data.candidates.map((candidate) => `
        <label class="candidate-row">
          <input type="checkbox" data-candidate-id="${candidate.id}" ${candidate.exact ? 'checked' : ''}>
          <span><strong>${escapeHtml(candidate.source_name)}</strong> ${candidate.exact ? '（自動一致）' : '（参考候補）'}<br>${escapeHtml(candidate.title)}</span>
        </label>`).join('');
      candidateContainer.querySelectorAll('input[type="checkbox"]').forEach((checkbox) => {
        checkbox.addEventListener('change', () => {
          const candidate = data.candidates.find((item) => String(item.id) === checkbox.dataset.candidateId);
          if (checkbox.checked) addCandidate(candidate);
          else removeCandidate(candidate);
        });
      });
      data.candidates.filter((candidate) => candidate.exact).forEach((candidate) => addCandidate(candidate));
    } catch (error) {
      candidateContainer.textContent = error.message;
    }
  });
})();
