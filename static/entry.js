(() => {
  function prepareRow(row) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'remove-row';
    button.textContent = '×';
    button.title = '行を削除';
    button.setAttribute('aria-label', button.title);
    button.addEventListener('click', () => {
      if (row.dataset.candidateId) {
        const box = document.querySelector('#link-candidates input[data-candidate-id="' + row.dataset.candidateId + '"]');
        if (box) box.checked = false;
      }
      const target = row.nextElementSibling || row.previousElementSibling;
      const add = row.closest('fieldset').querySelector('button.secondary-button');
      row.remove();
      (target?.querySelector('input:not([type="hidden"])') || add).focus();
    });
    row.addEventListener('keydown', event => {
      if (!event.altKey || !['ArrowUp', 'ArrowDown'].includes(event.key)) return;
      event.preventDefault();
      if (event.key === 'ArrowUp') row.previousElementSibling?.before(row);
      else row.nextElementSibling?.after(row);
      event.target.focus();
    });
    row.append(button);
    return row;
  }
  document.querySelectorAll('.artist-row, .purchase-row, .link-row').forEach(prepareRow);
  const artistFields = document.querySelector('#artist-fields');
  const splitNames = text => text.split(/\r\n?|\n/).map(line => line.trim()).filter(Boolean);
  function artistRow(name) {
    const row = prepareRow(document.querySelector('#artist-row-template').content.firstElementChild.cloneNode(true));
    row.querySelector('input').value = name;
    return row;
  }
  artistFields.addEventListener('paste', event => {
    const input = event.target;
    if (input.name !== 'artists' || input.selectionStart !== 0 || input.selectionEnd !== input.value.length) return;
    const names = splitNames(event.clipboardData.getData('text/plain'));
    if (names.length < 2) return;
    event.preventDefault();
    input.value = names.shift();
    const rows = names.map(artistRow);
    input.closest('.artist-row').after(...rows);
    rows.at(-1).querySelector('input').focus();
  });

  function offerArtists(checkbox, description) {
    const details = document.createElement('details');
    details.innerHTML = `
      <summary>Flickr の概要から演者を取り込む</summary>
      <textarea rows="5" aria-label="演者名（1 行に 1 組）"></textarea>
      <button type="button" class="secondary-button">1 行ずつ演者に追加</button>
      <span role="status"></span>`;
    const area = details.querySelector('textarea');
    area.value = description.replace(/<br\s*\/?>/gi, '\n');
    details.querySelector('button').addEventListener('click', () => {
      const status = details.querySelector('span');
      if ([...artistFields.querySelectorAll('input')].some(input => input.value.trim())) {
        status.textContent = '演者名または回数が入力済みです。空欄のときだけ取り込めます。';
        return;
      }
      const names = splitNames(area.value);
      if (!names.length) {
        status.textContent = '演者名を入力してください。';
        return;
      }
      artistFields.replaceChildren(...names.map(artistRow));
      status.textContent = names.length + ' 組を追加しました。';
      artistFields.querySelector('input').focus();
    });
    checkbox.closest('label').after(details);
  }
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
  const refreshButton = document.querySelector('[data-refresh-link-candidates]');
  async function loadCandidates(refresh) {
    if (!eventDate.value) {
      candidateContainer.textContent = '先に開催日を入力してください。';
      return;
    }
    candidateButton.disabled = refreshButton.disabled = true;
    candidateContainer.textContent = refresh ? 'リンク元を同期しています…' : '候補を読み込んでいます…';
    const query = new URLSearchParams({event_date: eventDate.value, title: eventTitle.value, venue: venue.value});
    try {
      const endpoint = '/api/link-candidates';
      if (refresh) query.set('csrf_token', refreshButton.form.elements.csrf_token.value);
      const response = refresh
        ? await fetch(endpoint, {method: 'POST', body: query})
        : await fetch(endpoint + '?' + query);
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (data.source_count === 0) {
        candidateContainer.textContent = '「リンク元」でブログや Flickr を登録し、有効にしてください。';
        return;
      }
      const status = refresh ? '同期完了（' + data.source_count + '件）。' : '';
      candidateContainer.textContent = data.failed?.length
        ? '同期失敗（取得済みの候補を使用） ' + data.failed.join('、') + '。'
        : status;
      if (['event_date', 'title', 'venue'].some(name => query.get(name) !== candidateButton.form.elements[name].value)) {
        candidateContainer.append('入力内容が変わりました。候補を読み込み直してください。');
        return;
      }
      if (!data.candidates.length) {
        candidateContainer.append('一致する候補がありません。');
        return;
      }
      const selected = new Set([...linkFields.querySelectorAll('[name="link_candidate_ids"]')].map(input => input.value));
      candidateContainer.insertAdjacentHTML('beforeend', data.candidates.map((candidate) => `
        <label class="candidate-row">
          <input type="checkbox" data-candidate-id="${candidate.id}" ${candidate.exact || selected.has(String(candidate.id)) ? 'checked' : ''}>
          <span><strong>${escapeHtml(candidate.source_name)}</strong> ${candidate.exact ? '（自動一致）' : '（参考候補）'}<br>${escapeHtml(candidate.title)}</span>
        </label>`).join(''));
      candidateContainer.querySelectorAll('input[type="checkbox"]').forEach((checkbox) => {
        const candidate = data.candidates.find((item) => String(item.id) === checkbox.dataset.candidateId);
        if (candidate.kind === 'flickr' && candidate.description) offerArtists(checkbox, candidate.description);
        checkbox.addEventListener('change', () => {
          if (checkbox.checked) addCandidate(candidate);
          else removeCandidate(candidate);
        });
      });
      data.candidates.filter((candidate) => candidate.exact).forEach((candidate) => addCandidate(candidate));
    } catch {
      candidateContainer.textContent = '候補の取得に失敗しました。もう一度お試しください。';
    } finally {
      candidateButton.disabled = refreshButton.disabled = false;
    }
  }
  candidateButton.addEventListener('click', () => loadCandidates(false));
  refreshButton.addEventListener('click', () => loadCandidates(true));
})();
