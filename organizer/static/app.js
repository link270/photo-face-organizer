const $ = (id) => document.getElementById(id);
const number = new Intl.NumberFormat();
const percentage = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 });
const groupOrder = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
const pageSize = 36;
const matchPageSize = 8;

const state = {
  library: null,
  personId: undefined,
  person: null,
  peopleLimit: pageSize,
  faceLimit: pageSize,
  faceSelection: null,
  returnGroup: null,
  peopleScroll: 0,
  scanDraft: null,
  matchReview: null,
  autoReview: null,
};

let libraryRequest = 0;
let personRequest = 0;
let pollTimer;
let renameId;
let keepGroup;
let selectedFace;
let separateFacesSelection;
let matchMerge;

function element(tag, className = '', content) {
  const node = document.createElement(tag);
  node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

function setText(node, value) {
  if (node.textContent !== value) node.textContent = value;
}

function count(amount, singular, plural = `${singular}s`) {
  return `${number.format(amount)} ${amount === 1 ? singular : plural}`;
}

function groupName(person) {
  return person.name || `Unnamed group ${person.id}`;
}

function fileName(path) {
  return path.split(/[\\/]/).at(-1) || path;
}

function photoShare(photoCount) {
  const total = state.library?.summary.photos;
  if (!total) return '';
  const ratio = photoCount / total;
  return `${ratio > 0 && ratio < 0.001 ? '<0.1%' : percentage.format(ratio)} of photos`;
}

function portrait(faceId, alt = '') {
  const frame = element('span', 'portrait');
  if (faceId) {
    const image = element('img');
    image.alt = alt;
    image.loading = 'lazy';
    image.decoding = 'async';
    image.addEventListener('error', () => image.remove(), { once: true });
    image.src = `/api/faces/${faceId}/thumbnail`;
    frame.append(image);
  }
  return frame;
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  };
  const response = await fetch(`/api/${path}`, { ...options, cache: 'no-store' });
  const data = await response.json().catch(() => null);
  if (!response.ok || data === null) {
    const error = new Error(data?.error || `Request failed (${response.status}).`);
    error.status = response.status;
    throw error;
  }
  return data;
}

function showMessage(message, isError = false) {
  const notice = $('page-message');
  notice.hidden = !message;
  setText(notice, message);
  notice.classList.toggle('is-error', isError);
}

function renderScan() {
  const scan = state.library?.scan;
  const running = Boolean(scan?.running);
  const message = [scan?.message, scan?.error].filter(Boolean).join('\n');
  const notice = $('scan-status');
  notice.hidden = !running && !message;
  notice.classList.toggle('is-running', running);
  notice.classList.toggle('notice-error', Boolean(scan?.error));
  setText($('scan-title'), running ? 'Scanning photos' : scan?.error ? 'Scan issues' : 'Scan complete');
  setText($('scan-message'), message);
  for (const id of ['open-scan', 'first-scan']) $(id).disabled = running;
}

function renderLibrary(updateGroups) {
  const { summary, root, people } = state.library;
  const stats = {
    'stat-photos': summary.photos,
    'stat-faces': summary.faces,
    'stat-people': summary.people,
    'stat-unreviewed': summary.unreviewed_photos,
    'stat-no-faces': summary.no_face_photos,
  };
  for (const [id, value] of Object.entries(stats)) setText($(id), number.format(value));
  $('current-folder').hidden = !root;
  setText($('root-path'), root || '');
  $('undo-section').hidden = !summary.can_undo;
  $('library-loading').hidden = true;
  $('people-intro').hidden = !people.length;
  $('empty-library').hidden = Boolean(people.length);
  $('people-browser').hidden = !people.length;
  $('open-scan').hidden = !people.length && state.personId === null && $('photo-review-view').hidden;
  $('open-merge').disabled = people.length < 2;

  setText($('empty-title'), summary.photos ? 'No people groups yet' : 'Find the people in your photos');
  setText($('empty-description'), summary.photos
    ? `${count(summary.photos, 'photo')} in the library. Choose Review photos to tag someone the detector missed.`
    : 'Scan a folder on this computer to find faces and group likely matches for review.');
  renderScan();
  if (updateGroups) renderPeople();
  window.dispatchEvent(new Event('library-updated'));
}

async function refreshLibrary({ refreshDetail = true } = {}) {
  clearTimeout(pollTimer);
  const request = ++libraryRequest;
  try {
    const next = await api('library');
    if (request !== libraryRequest) return;

    const previous = state.library;
    const currentBefore = previous?.people.find((person) => person.id === state.personId);
    const currentAfter = next.people.find((person) => person.id === state.personId);
    const groupsChanged = previous?.summary.photos !== next.summary.photos
      || JSON.stringify(previous?.people) !== JSON.stringify(next.people);

    state.library = next;
    $('library-error').hidden = true;
    renderLibrary(groupsChanged);

    if (refreshDetail && state.person && JSON.stringify(currentBefore) !== JSON.stringify(currentAfter)) {
      void loadPerson(state.personId);
    }
    if (refreshDetail && previous?.scan.running && !next.scan.running) {
      window.dispatchEvent(new Event('scan-finished'));
      void refreshMatchReview();
      const review = state.autoReview;
      if (review && $('auto-merge-dialog').open && !review.committing) void loadAutoMatches(review);
    }
    if (next.scan.running) pollTimer = setTimeout(refreshLibrary, 900);
  } catch (error) {
    if (request !== libraryRequest) return;
    $('library-loading').hidden = true;
    setText($('library-error-message'), error.message);
    $('library-error').hidden = false;
    if (state.library?.scan.running) pollTimer = setTimeout(refreshLibrary, 2400);
  }
}

function sortedByPhotos(people) {
  return [...people].sort((a, b) => b.photo_count - a.photo_count || b.face_count - a.face_count || a.id - b.id);
}

function groupTile(person) {
  const item = element('li');
  const card = element('button', 'person-card');
  card.type = 'button';
  card.dataset.person = person.id;
  card.addEventListener('click', () => {
    state.returnGroup = person.id;
    state.peopleScroll = window.scrollY;
    location.hash = `person-${person.id}`;
  });

  const caption = element('span', 'person-caption');
  const metrics = [count(person.photo_count, 'photo'), photoShare(person.photo_count)].filter(Boolean);
  const status = element('span', `review-badge${person.reviewed ? ' confirmed' : ''}`,
    person.reviewed ? 'Confirmed' : 'Needs review');
  caption.append(element('strong', 'person-name', groupName(person)), element('span', 'person-metrics', metrics.join(' · ')), status);
  card.append(portrait(person.thumbnail_id), caption);
  item.append(card);
  return item;
}

function renderPeople() {
  if (!state.library) return;
  const filter = document.querySelector('input[name="people-filter"]:checked').value;
  const query = $('people-search').value.trim().toLocaleLowerCase();
  const sort = $('people-sort').value;
  let people = state.library.people.filter((person) => {
    if (filter === 'review' && person.reviewed) return false;
    if (filter === 'unnamed' && person.name) return false;
    return groupName(person).toLocaleLowerCase().includes(query);
  });

  if (sort === 'name') {
    people.sort((a, b) => Number(!a.name) - Number(!b.name) || groupOrder.compare(groupName(a), groupName(b)) || a.id - b.id);
  } else if (sort === 'newest') {
    people.sort((a, b) => b.id - a.id);
  } else {
    people = sortedByPhotos(people);
  }

  const grid = $('people-grid');
  const focused = document.activeElement?.dataset.person;
  grid.replaceChildren(...people.slice(0, state.peopleLimit).map(groupTile));
  if (focused) grid.querySelector(`[data-person="${focused}"]`)?.focus({ preventScroll: true });
  setText($('people-count'), count(people.length, 'group'));
  $('no-results').hidden = Boolean(people.length);
  $('more-people').hidden = people.length <= state.peopleLimit;
}

function faceTile(face, canSeparate) {
  const item = element('li', 'face-card');
  const photo = element('button', 'face-photo');
  const name = fileName(face.relpath);
  photo.type = 'button';
  photo.title = face.relpath;
  photo.dataset.facePhoto = face.id;
  photo.setAttribute('aria-label', `View photo ${face.relpath}`);
  photo.addEventListener('click', () => openPhoto(face));
  photo.append(portrait(face.id), element('span', 'face-caption', name));

  const actions = element('div', 'face-actions');
  actions.append(element('span', 'face-status', face.manual ? 'Manual tag' : face.reviewed ? 'Confirmed' : 'Needs review'));
  if (canSeparate && !face.manual) {
    const separate = element('button', 'separate-button', 'Separate');
    separate.type = 'button';
    separate.dataset.faceSeparate = face.id;
    separate.setAttribute('aria-label', `Separate face from ${face.relpath}`);
    separate.addEventListener('click', () => openSeparate(face));
    actions.append(separate);
  }
  const review = element('a', 'separate-button face-review-link', 'Review photo');
  review.href = `#photo-${face.photo_id}`;
  review.dataset.reviewFaceLink = face.id;
  review.title = face.manual ? 'Review or remove this tag' : 'Review or ignore this face';
  actions.append(review);
  item.append(photo, actions);
  return item;
}

function selectableFaceTile(face, selection) {
  const item = element('li', 'face-card face-selection-tile');
  const label = element('label', 'face-photo');
  const control = element('input');
  control.type = 'checkbox';
  control.dataset.selectFace = face.id;
  control.checked = selection.has(face.id);
  control.setAttribute('aria-label', `Select face from ${face.relpath}`);
  label.title = face.relpath;
  label.append(portrait(face.id), control, element('span', 'face-caption', fileName(face.relpath)));
  item.append(label);
  return item;
}

function renderFaceSelection() {
  const selection = state.faceSelection;
  $('select-faces').hidden = Boolean(selection) || !state.person?.faces.some((face) => !face.manual);
  $('face-selection').hidden = !selection;
  $('open-separate-faces').disabled = !selection?.size;
  if (selection) setText($('face-selection-count'), `${count(selection.size, 'face')} selected`);
}

function resetFaceSelection() {
  state.faceSelection = null;
  renderFaceSelection();
  const dialog = $('separate-faces-dialog');
  if (dialog.open && !$('separate-faces-form').dataset.busy) dialog.close();
}

function reconcileFaceSelection(person) {
  const selection = state.faceSelection;
  if (!selection?.size) return;
  const current = new Set(person.faces.filter((face) => !face.manual).map((face) => face.id));
  const size = selection.size;
  for (const id of selection) {
    if (!current.has(id)) selection.delete(id);
  }
  if (selection.size !== size) showMessage('Some selected faces are no longer in this group.', true);
}

function renderFaces(person) {
  const grid = $('face-grid');
  const { facePhoto, faceSeparate, selectFace } = document.activeElement?.dataset || {};
  const selection = state.faceSelection;
  grid.replaceChildren(...person.faces.slice(0, state.faceLimit).map((face) => selection && !face.manual
    ? selectableFaceTile(face, selection)
    : faceTile(face, !selection && person.face_count > 1)));
  $('more-faces').hidden = person.faces.length <= state.faceLimit;
  renderFaceSelection();
  if (facePhoto) grid.querySelector(`[data-face-photo="${facePhoto}"]`)?.focus({ preventScroll: true });
  if (faceSeparate) grid.querySelector(`[data-face-separate="${faceSeparate}"]`)?.focus({ preventScroll: true });
  if (selectFace) grid.querySelector(`[data-select-face="${selectFace}"]`)?.focus({ preventScroll: true });
}

function renderPerson(person) {
  setText($('person-title'), groupName(person));
  const details = [count(person.face_count, 'face'), count(person.photo_count, 'photo'), photoShare(person.photo_count)];
  setText($('person-counts'), details.filter(Boolean).join(' · '));
  setText($('review-count'), `${number.format(person.reviewed_face_count)} of ${count(person.face_count, 'face')} confirmed`);
  $('confirm-group').hidden = person.reviewed;
  $('open-merge').disabled = (state.library?.people.length || 0) < 2;
  if (state.matchReview?.open) renderMatchTarget(person);
  if ($('auto-merge-dialog').open) renderAutoTarget(person);
  reconcileFaceSelection(person);
  renderFaces(person);
}

async function loadPerson(id, { initial = false } = {}) {
  const request = ++personRequest;
  if (initial) {
    $('person-loading').hidden = false;
    $('person-content').hidden = true;
    $('person-error').hidden = true;
  }
  try {
    const person = await api(`people/${id}`);
    if (request !== personRequest || state.personId !== id) return;
    state.person = person;
    renderPerson(person);
    $('person-loading').hidden = true;
    $('person-error').hidden = true;
    $('person-content').hidden = false;
    if (initial) $('person-title').focus({ preventScroll: true });
  } catch (error) {
    if (request !== personRequest || state.personId !== id) return;
    $('person-loading').hidden = true;
    if (error.status === 404) {
      state.person = null;
      resetMatchReview();
      resetAutoReview();
      resetFaceSelection();
      $('person-content').hidden = true;
    }
    setText($('person-error'), error.message);
    $('person-error').hidden = false;
  }
}

function applyRoute() {
  const match = /^#person-([1-9]\d*)$/.exec(location.hash);
  const id = match ? Number(match[1]) : null;
  const photoReview = /^#(?:photos(?:-(?:pending|empty|ignored|all))?|photo-[1-9]\d*)$/.test(location.hash);
  $('photo-review-view').hidden = !photoReview;
  $('people-view').hidden = id !== null || photoReview;
  if (state.library) $('open-scan').hidden = !state.library.people.length && id === null && !photoReview;
  if (id === state.personId) return;
  const hadPerson = Boolean(state.personId);
  state.personId = id;
  state.person = null;
  resetMatchReview();
  resetAutoReview();
  resetFaceSelection();
  state.faceLimit = pageSize;
  $('person-view').hidden = id === null;

  if (id !== null) {
    window.scrollTo(0, 0);
    void loadPerson(id, { initial: true });
  } else if (hadPerson && !photoReview) {
    const card = $('people-grid').querySelector(`[data-person="${state.returnGroup}"]`);
    (card || $('people-title')).focus({ preventScroll: true });
    window.scrollTo(0, card ? state.peopleScroll : 0);
  }
}

function setFormError(form, message) {
  const error = form.querySelector('.form-error');
  setText(error, message);
  error.hidden = !message;
}

function openDialog(id) {
  const dialog = $(id);
  const form = dialog.querySelector('form');
  if (form) setFormError(form, '');
  dialog.showModal();
}

function openScan() {
  const root = $('scan-root');
  root.value = state.scanDraft ?? state.library?.root ?? '';
  root.required = !state.library?.root;
  openDialog('scan-dialog');
}

function previewRow(faceId, name, details) {
  const content = element('div');
  content.append(element('strong', '', name), element('small', '', details));
  return [portrait(faceId), content];
}

function resetMatchReview() {
  state.matchReview = null;
  $('match-grid').replaceChildren();
  setMatchReviewOpen(false);
  const dialog = $('merge-matches-dialog');
  if (dialog.open && !$('merge-matches-form').dataset.busy) dialog.close();
}

function setMatchReviewOpen(open) {
  const button = $('find-matches');
  button.setAttribute('aria-expanded', String(open));
  setText(button, open ? 'Hide match suggestions' : 'Find more matches');
  $('match-review').hidden = !open;
}

function renderMatchTarget(person) {
  $('match-keep').replaceChildren(...previewRow(person.thumbnail_id, groupName(person),
    `Group to keep · ${count(person.face_count, 'face')}`));
}

function toggleMatchReview() {
  const person = state.person;
  if (!person) return;
  const review = state.matchReview ??= {
    personId: person.id,
    open: false,
    request: 0,
    loading: false,
    candidates: null,
    selected: new Set(),
    includeWeaker: false,
    page: 0,
    error: '',
    notice: '',
  };
  review.open = !review.open;
  setMatchReviewOpen(review.open);
  if (!review.open) return;

  renderMatchTarget(person);
  if (!review.candidates && !review.loading && !review.error) void loadMatches(review);
  $('matches-title').focus();
}

function isCurrentMatchReview(review) {
  return state.matchReview === review && state.personId === review.personId;
}

async function loadMatches(review, notice = '') {
  const request = ++review.request;
  review.loading = true;
  review.candidates = null;
  review.selected.clear();
  review.page = 0;
  review.error = '';
  review.notice = notice;
  renderMatchReview(review);

  try {
    const data = await api(`people/${review.personId}/matches`);
    if (!isCurrentMatchReview(review) || request !== review.request) return;
    review.candidates = data.matches;
  } catch (error) {
    if (!isCurrentMatchReview(review) || request !== review.request) return;
    review.error = error.message;
  }
  review.loading = false;
  renderMatchReview(review);
}

async function refreshMatchReview() {
  const review = state.matchReview;
  if (!review) return;
  if (review.open) await loadMatches(review);
  else resetMatchReview();
}

function matchPhoto(faceId, caption, alt) {
  const item = element('figure');
  item.append(portrait(faceId, alt), element('figcaption', '', caption));
  return item;
}

function matchCard(review, candidate) {
  const name = groupName(candidate);
  const faceCount = candidate.face_ids.length;
  const card = element('li', 'match-card');
  const label = element('label', 'match-select');
  const checkbox = element('input');
  checkbox.type = 'checkbox';
  checkbox.setAttribute('aria-label', `Select ${name}, ${count(faceCount, 'face')}`);
  const caption = element('span', 'match-caption');
  caption.append(element('strong', '', name), element('span', '', count(faceCount, 'face')));
  label.append(checkbox, caption);

  const conflict = element('p', 'match-conflict', 'Shares a photo with a selected group.');
  conflict.id = `match-conflict-${candidate.id}`;
  conflict.hidden = true;
  const pair = element('div', 'match-pair');
  pair.append(
    matchPhoto(candidate.reference_id, 'Current group', `Face from ${groupName(state.person)}`),
    matchPhoto(candidate.face_ids[0], 'Suggested group', `Closest face from ${name}`),
  );
  card.append(label, conflict, pair);

  if (faceCount > 1) {
    const inspection = element('details', 'match-inspection');
    inspection.append(element('summary', '', `View all ${count(faceCount, 'face')}`));
    inspection.addEventListener('toggle', () => {
      if (!inspection.open || inspection.querySelector('ul')) return;
      const faces = element('ul', 'match-all-faces');
      for (const [index, faceId] of candidate.face_ids.entries()) {
        const item = element('li');
        item.append(portrait(faceId, `Face ${number.format(index + 1)} from ${name}`));
        faces.append(item);
      }
      inspection.append(faces);
    });
    card.append(inspection);
  }

  checkbox.addEventListener('change', () => {
    if (checkbox.checked) review.selected.add(candidate.id);
    else review.selected.delete(candidate.id);
    renderMatchSelection(review);
  });
  return card;
}

function selectedMatches(review) {
  return availableMatches(review).filter((candidate) => review.selected.has(candidate.id));
}

function availableMatches(review) {
  const all = review.candidates || [];
  return review.includeWeaker ? all : all.filter((candidate) => candidate.close);
}

function renderMatchSelection(review) {
  const candidates = availableMatches(review);
  const selected = selectedMatches(review);
  const faces = selected.reduce((total, candidate) => total + candidate.face_ids.length, 0);
  const occupiedPhotos = new Set(selected.flatMap((candidate) => candidate.photo_ids));
  setText($('match-selection'), selected.length
    ? `${count(selected.length, 'group')} selected · ${count(faces, 'face')}`
    : 'No groups selected');
  $('open-merge-matches').disabled = !selected.length;

  for (const [index, card] of Array.from($('match-grid').children).entries()) {
    const candidate = candidates[review.page * matchPageSize + index];
    const checked = review.selected.has(candidate.id);
    const disabled = !checked && candidate.photo_ids.some((photoId) => occupiedPhotos.has(photoId));
    const checkbox = card.querySelector('input');
    const conflict = card.querySelector('.match-conflict');
    checkbox.checked = checked;
    checkbox.disabled = disabled;
    conflict.hidden = !disabled;
    if (disabled) checkbox.setAttribute('aria-describedby', conflict.id);
    else checkbox.removeAttribute('aria-describedby');
    card.classList.toggle('is-selected', checked);
  }
}

function renderMatchReview(review) {
  const candidates = availableMatches(review);
  const weakerCount = review.candidates?.filter((candidate) => !candidate.close).length || 0;
  const total = candidates.length;
  const first = review.page * matchPageSize;
  const last = Math.min(first + matchPageSize, total);
  const pages = Math.ceil(total / matchPageSize);
  const grid = $('match-grid');
  grid.replaceChildren(...candidates.slice(first, last).map((candidate) => matchCard(review, candidate)));
  $('match-broaden').hidden = !weakerCount;
  $('include-weaker-matches').checked = review.includeWeaker;
  setText($('weaker-match-count'), `(${number.format(weakerCount)})`);
  $('match-toolbar').hidden = !total;
  $('match-pages').hidden = pages < 2;
  $('previous-matches').disabled = review.page === 0;
  $('next-matches').disabled = review.page + 1 >= pages;
  setText($('match-page'), `Page ${number.format(review.page + 1)} of ${number.format(pages)}`);

  let status = '';
  if (review.loading) status = 'Finding suggested groups…';
  else if (!total && weakerCount) status = 'No close matches. Include weaker matches to review more suggestions.';
  else if (!review.error && !total) status = 'No suggested matches for this group.';
  else if (pages > 1) status = `Showing ${number.format(first + 1)}–${number.format(last)} of ${count(total, 'suggested group')}`;
  else if (total) status = count(total, 'suggested group');
  setText($('match-status'), status);
  setText($('match-error'), review.error);
  setText($('match-notice'), review.notice);
  $('match-error').hidden = !review.error;
  $('match-notice').hidden = !review.notice;
  $('retry-matches').hidden = !review.error;
  renderMatchSelection(review);
}

function setWeakerMatches(included) {
  const review = state.matchReview;
  review.includeWeaker = included;
  review.page = 0;
  if (!included) {
    for (const candidate of review.candidates) {
      if (!candidate.close) review.selected.delete(candidate.id);
    }
  }
  renderMatchReview(review);
}

function changeMatchPage(offset) {
  const review = state.matchReview;
  const page = review.page + offset;
  if (page < 0 || page * matchPageSize >= availableMatches(review).length) return;
  review.page = page;
  renderMatchReview(review);
  $('matches-title').focus();
}

function openMatchMerge() {
  const review = state.matchReview;
  if (!review?.selected.size || !state.person) return;
  const candidates = selectedMatches(review);
  const person = state.person;
  matchMerge = { review, request: review.request, candidates, person };

  const adopting = !person.name && candidates.find((candidate) => candidate.name);
  let direction = `Move all faces from ${count(candidates.length, 'selected group')} into ${groupName(person)}.`;
  if (adopting) direction += ` The combined group will use the name ${adopting.name}.`;
  if (candidates.length > 1) direction += ' Undo last merge restores one group at a time.';
  setText($('merge-matches-direction'), direction);
  const rows = candidates.map((candidate) => element('li', '',
    `${groupName(candidate)} · ${count(candidate.face_ids.length, 'face')}`));
  $('merge-matches-list').replaceChildren(...rows);
  openDialog('merge-matches-dialog');
}

async function submitMatchMerge(event) {
  event.preventDefault();
  if (!matchMerge) return;
  const { review, request, candidates, person } = matchMerge;
  if (!isCurrentMatchReview(review) || request !== review.request) {
    $('merge-matches-dialog').close();
    if (isCurrentMatchReview(review)) $('matches-title').focus();
    return;
  }

  const failure = await submitDialog(event, 'merge-matches', {
    keep_id: review.personId,
    groups: candidates.map(({ id, face_ids }) => ({ id, face_ids })),
  }, async () => {
    if (isCurrentMatchReview(review)) {
      review.selected.clear();
      renderMatchSelection(review);
      $('matches-title').focus({ preventScroll: true });
    }
    await refreshReview({ personId: review.personId });
    if (state.personId === review.personId) {
      const name = groupName(state.person || person);
      showMessage(`Merged ${count(candidates.length, 'group')} into ${name}.`);
    }
  });
  if (failure?.status === 400 && isCurrentMatchReview(review)) {
    $('merge-matches-dialog').close();
    $('matches-title').focus({ preventScroll: true });
    await loadMatches(review, failure.message);
  } else if (failure?.status === 404 && isCurrentMatchReview(review)) {
    $('merge-matches-dialog').close();
    await refreshReview({ personId: review.personId });
  }
}

function resetAutoReview() {
  state.autoReview = null;
  const dialog = $('auto-merge-dialog');
  if (dialog.open) dialog.close();
  $('auto-face-grid').replaceChildren();
}

function renderAutoTarget(person) {
  $('auto-merge-keep').replaceChildren(...previewRow(person.thumbnail_id, groupName(person),
    `Group to keep · ${count(person.face_count, 'face')}`));
}

function openAutoReview() {
  const person = state.person;
  if (!person) return;
  const review = state.autoReview ??= {
    personId: person.id,
    tier: 'close',
    excluded: new Set(),
    conflictsOnly: false,
    request: 0,
    loading: false,
    committing: false,
    candidates: [],
    groups: [],
    tiles: [],
  };
  renderAutoTarget(person);
  openDialog('auto-merge-dialog');
  $('auto-merge-title').focus();
  void loadAutoMatches(review);
}

function isCurrentAutoReview(review) {
  return state.autoReview === review && state.personId === review.personId;
}

async function loadAutoMatches(review, { notice = '', errorMessage = '' } = {}) {
  const request = ++review.request;
  review.loading = true;
  review.failed = false;
  review.candidates = [];
  review.conflictsOnly = false;
  review.status = 'Finding suggested faces…';
  review.error = errorMessage;
  renderAutoMatches(review);

  try {
    const { matches } = await api(`people/${review.personId}/matches`);
    if (!isCurrentAutoReview(review) || request !== review.request) return;
    if (matches.some((group) => group.face_photo_ids?.length !== group.face_ids.length)) {
      throw new Error('Photo details are unavailable for these suggestions.');
    }
    review.candidates = matches;
    review.status = notice;
  } catch (error) {
    if (!isCurrentAutoReview(review) || request !== review.request) return;
    review.failed = true;
    review.error = error.message;
    review.status = '';
  }
  review.loading = false;
  renderAutoMatches(review);
  $('auto-merge-dialog').scrollTop = 0;
}

function autoFaceTile(group, faceId, index) {
  const tile = element('li', 'auto-face-tile');
  const label = element('label');
  const control = element('input');
  const caption = element('span', 'auto-face-state');
  caption.id = `auto-face-state-${faceId}`;
  control.type = 'checkbox';
  control.dataset.autoFace = faceId;
  control.setAttribute('aria-label', `Include face ${index + 1} from ${groupName(group)}`);
  control.setAttribute('aria-describedby', caption.id);
  label.append(portrait(faceId), control, caption);
  tile.append(label);
  return { tile, control, caption, faceId, photoId: group.face_photo_ids[index] };
}

function renderAutoMatches(review) {
  const close = review.tier === 'close';
  review.groups = review.candidates.filter((group) => Boolean(group.close) === close);
  review.tiles = [];
  const cards = document.createDocumentFragment();
  for (const group of review.groups) {
    for (const [index, faceId] of group.face_ids.entries()) {
      const card = autoFaceTile(group, faceId, index);
      review.tiles.push(card);
      cards.append(card.tile);
    }
  }
  $('auto-face-grid').replaceChildren(cards);
  const counts = { close: 0, weak: 0 };
  for (const group of review.candidates) counts[group.close ? 'close' : 'weak'] += group.face_ids.length;
  $('auto-tier-close').setAttribute('aria-pressed', String(close));
  $('auto-tier-weak').setAttribute('aria-pressed', String(!close));
  setText($('auto-tier-close'), `Close matches${counts.close ? ` · ${number.format(counts.close)}` : ''}`);
  setText($('auto-tier-weak'), `Weaker matches${counts.weak ? ` · ${number.format(counts.weak)}` : ''}`);
  const noFaces = !review.tiles.length && !review.loading && !review.failed;
  const emptyMessage = noFaces ? `No ${close ? 'close' : 'weaker'} suggested faces.` : '';
  setText($('auto-merge-status'), [review.status, emptyMessage].filter(Boolean).join(' '));
  setText($('auto-merge-error'), review.error);
  $('auto-merge-error').hidden = !review.error;
  $('retry-auto-matches').hidden = !review.failed;
  renderAutoSelection(review);
}

function renderAutoSelection(review) {
  const includedPerPhoto = new Map();
  let included = 0;
  for (const face of review.tiles) {
    if (review.excluded.has(face.faceId)) continue;
    included += 1;
    includedPerPhoto.set(face.photoId, (includedPerPhoto.get(face.photoId) || 0) + 1);
  }
  const conflictingPhotos = new Set();
  for (const [photoId, total] of includedPerPhoto) {
    if (total > 1) conflictingPhotos.add(photoId);
  }
  review.canMerge = !review.loading && !review.committing && included > 0 && !conflictingPhotos.size;
  const focused = document.activeElement;
  const restoredOrder = review.conflictsOnly && !conflictingPhotos.size;
  if (restoredOrder) {
    review.conflictsOnly = false;
    orderAutoFaces(review);
  }

  let hiddenFocus = false;
  for (const face of review.tiles) {
    const excluded = review.excluded.has(face.faceId);
    const conflict = !excluded && conflictingPhotos.has(face.photoId);
    face.tile.classList.toggle('is-excluded', excluded);
    face.tile.classList.toggle('is-conflicting', conflict);
    face.tile.hidden = review.conflictsOnly && !conflict;
    face.control.checked = !excluded;
    face.control.disabled = review.committing;
    setText(face.caption, conflict ? `Photo conflict · ${number.format(face.photoId)}` : excluded ? 'Excluded' : 'Included');
    if (face.control === focused && face.tile.hidden) hiddenFocus = true;
  }

  let summary = '';
  if (review.tiles.length) summary = `${count(included, 'face')} included · ${count(review.tiles.length - included, 'face')} excluded`;
  setText($('auto-merge-count'), summary);
  const conflicts = $('auto-conflict-count');
  conflicts.hidden = !conflictingPhotos.size;
  setText(conflicts, conflictingPhotos.size
    ? `${count(conflictingPhotos.size, 'photo')} with multiple included faces. Include at most one face per photo.`
    : '');
  $('auto-conflicts').hidden = !conflictingPhotos.size;
  $('auto-conflicts').disabled = review.committing;
  $('auto-conflicts').setAttribute('aria-pressed', String(review.conflictsOnly));
  $('auto-merge-commit').disabled = !review.canMerge;
  setText($('auto-merge-commit'), review.committing ? 'Merging faces…' : 'Merge included faces');
  for (const id of ['auto-tier-close', 'auto-tier-weak', 'close-auto-merge']) $(id).disabled = review.committing;

  if (hiddenFocus) $('auto-face-grid').querySelector('li:not([hidden]) input')?.focus();
  else if (restoredOrder && focused?.matches('[data-auto-face]')) focused.focus();
}

function orderAutoFaces(review) {
  const tiles = review.conflictsOnly ? [...review.tiles].sort((a, b) => a.photoId - b.photoId) : review.tiles;
  const cards = document.createDocumentFragment();
  for (const face of tiles) cards.append(face.tile);
  $('auto-face-grid').append(cards);
}

function chooseAutoTier(tier) {
  const review = state.autoReview;
  if (!review || review.committing || review.tier === tier) return;
  review.tier = tier;
  review.conflictsOnly = false;
  renderAutoMatches(review);
  $('auto-merge-dialog').scrollTop = 0;
}

async function mergeAutoFaces() {
  const review = state.autoReview;
  if (!review?.canMerge || !$('auto-merge-dialog').open) return;
  const groups = [];
  let included = 0;
  for (const group of review.groups) {
    const includedIds = group.face_ids.filter((faceId) => !review.excluded.has(faceId));
    if (!includedIds.length) continue;
    included += includedIds.length;
    groups.push({ id: group.id, face_ids: group.face_ids, included_face_ids: includedIds });
  }

  review.committing = true;
  $('auto-merge-title').focus({ preventScroll: true });
  renderAutoSelection(review);
  let errorMessage = '';
  try {
    await api('merge-suggested-faces', { keep_id: review.personId, tier: review.tier, groups });
  } catch (error) {
    errorMessage = error.message;
  }
  if (!errorMessage) await refreshReview({ personId: review.personId });
  if (!isCurrentAutoReview(review)) return;

  review.committing = false;
  const notice = errorMessage ? '' : `Merged ${count(included, 'face')}. Review the updated suggestions before merging again.`;
  await loadAutoMatches(review, { notice, errorMessage });
}

function openMerge() {
  keepGroup = state.person;
  if (!keepGroup) return;
  const targets = sortedByPhotos(state.library.people.filter((person) => person.id !== keepGroup.id));
  const target = $('merge-target');
  const placeholder = new Option('Choose a group', '', true, true);
  placeholder.disabled = true;
  target.replaceChildren(placeholder, ...targets.map((person) => new Option(
    `${groupName(person)} · ${count(person.photo_count, 'photo')} (group ${person.id})`, person.id,
  )));
  $('merge-keep').replaceChildren(...previewRow(keepGroup.thumbnail_id, groupName(keepGroup), 'Group to keep'));
  renderMergeTarget();
  openDialog('merge-dialog');
}

function renderMergeTarget() {
  const target = state.library.people.find((person) => person.id === Number($('merge-target').value));
  const preview = $('merge-preview');
  preview.hidden = !target;
  if (target) preview.replaceChildren(...previewRow(target.thumbnail_id, groupName(target), count(target.face_count, 'face')));
  let direction = '';
  if (target) {
    direction = `Move all faces from ${groupName(target)} into ${groupName(keepGroup)}.`;
    if (!keepGroup.name && target.name) direction += ` The combined group will use the name ${target.name}.`;
  }
  setText($('merge-direction'), direction);
  $('merge-form').querySelector('[type="submit"]').disabled = !target;
}

function openSeparate(face) {
  selectedFace = face;
  $('separate-preview').replaceChildren(...previewRow(face.id, fileName(face.relpath), face.relpath));
  openDialog('separate-dialog');
}

function openSeparateFaces() {
  const person = state.person;
  const selection = state.faceSelection;
  if (!person || !selection?.size) return;
  separateFacesSelection = { person_id: person.id, face_ids: [...selection] };
  setText($('separate-faces-description'), `Separate ${count(selection.size, 'face')} from ${groupName(person)}. Each selected face will become its own unnamed group.`);
  openDialog('separate-faces-dialog');
}

async function submitSeparateFaces(event) {
  event.preventDefault();
  const dialog = $('separate-faces-dialog');
  if (!dialog.open || !separateFacesSelection) return;
  const { person_id, face_ids } = separateFacesSelection;
  const selection = state.faceSelection;
  if (state.personId !== person_id || selection?.size !== face_ids.length || face_ids.some((id) => !selection.has(id))) {
    dialog.close();
    showMessage('The selection changed. Review the faces before separating them.', true);
    return;
  }

  const failure = await submitDialog(event, 'separate-faces', { person_id, face_ids }, async (data) => {
    if (state.personId !== person_id) {
      await refreshLibrary();
      return;
    }
    resetFaceSelection();
    if (data.source_remaining === 0) {
      if (state.returnGroup === person_id) state.returnGroup = null;
      location.hash = 'people';
      await refreshLibrary({ refreshDetail: false });
    } else {
      if (state.person) renderFaces(state.person);
      await refreshReview({ personId: person_id });
      if (state.personId === person_id && document.activeElement === document.body) {
        $('select-faces').focus({ preventScroll: true });
      }
    }
    const separated = data.separated_count;
    showMessage(`Moved ${count(separated, 'face')} into ${count(separated, 'new unnamed group')}.`);
  });

  if (failure && state.personId !== person_id) dialog.close();
  if ([400, 404, 409].includes(failure?.status) && state.personId === person_id) {
    dialog.close();
    await refreshReview({ personId: person_id });
    if (state.personId !== person_id) return;
    showMessage(failure.message, true);
    if (document.activeElement === document.body) {
      const target = state.faceSelection ? $('cancel-face-selection') : $('person-view').querySelector('.back-link');
      target.focus({ preventScroll: true });
    }
  }
}

function openPhoto(face) {
  const name = fileName(face.relpath);
  const url = `/api/photos/${face.photo_id}`;
  setText($('photo-title'), name);
  setText($('photo-path'), face.relpath);
  $('photo-path').hidden = face.relpath === name;
  $('open-photo').href = url;
  const image = element('img');
  image.alt = `Photo ${name}`;
  image.addEventListener('error', () => {
    image.replaceWith(element('p', '', 'This photo could not be displayed.'));
  }, { once: true });
  $('photo-stage').replaceChildren(image);
  image.src = url;
  openDialog('photo-dialog');
}

async function submitDialog(event, endpoint, values, onSuccess) {
  event.preventDefault();
  const form = event.currentTarget;
  const dialog = form.closest('dialog');
  if (form.dataset.busy) return;
  form.dataset.busy = 'true';
  const controls = [...dialog.querySelectorAll('button:not(:disabled), input:not(:disabled), select:not(:disabled)')];
  for (const control of controls) control.disabled = true;
  setFormError(form, '');
  showMessage('');
  let response;
  let failure;
  try {
    response = await api(endpoint, values);
  } catch (error) {
    failure = error;
    setFormError(form, error.message);
  } finally {
    delete form.dataset.busy;
    for (const control of controls) control.disabled = false;
  }
  if (response) {
    dialog.close();
    await onSuccess(response);
  }
  return failure;
}

async function refreshReview({ personId = state.personId } = {}) {
  await refreshLibrary({ refreshDetail: false });
  if (personId && state.personId === personId) {
    await loadPerson(personId);
    if (state.personId === personId) await refreshMatchReview();
  }
}

for (const dialog of document.querySelectorAll('dialog')) {
  dialog.addEventListener('cancel', (event) => {
    if (dialog.querySelector('form')?.dataset.busy) event.preventDefault();
  });
  for (const close of dialog.querySelectorAll('[data-close]')) {
    close.addEventListener('click', () => dialog.close());
  }
}

document.querySelector('.skip-link').addEventListener('click', (event) => {
  event.preventDefault();
  $('main').focus();
});
document.querySelector('.filters').addEventListener('change', resetPeople);
$('people-search').addEventListener('input', resetPeople);
$('people-sort').addEventListener('change', resetPeople);

function resetPeople() {
  state.peopleLimit = pageSize;
  renderPeople();
}

function focusNextTile(gridId, index, selector) {
  $(gridId).children[index]?.querySelector(selector)?.focus();
}

$('more-people').addEventListener('click', () => {
  const previousLimit = state.peopleLimit;
  state.peopleLimit += pageSize;
  renderPeople();
  focusNextTile('people-grid', previousLimit, '.person-card');
});
$('more-faces').addEventListener('click', () => {
  if (!state.person) return;
  const previousLimit = state.faceLimit;
  state.faceLimit += pageSize;
  renderFaces(state.person);
  focusNextTile('face-grid', previousLimit, state.faceSelection ? '[data-select-face], button.face-photo' : '.face-photo');
});
$('select-faces').addEventListener('click', () => {
  if (!state.person) return;
  state.faceSelection = new Set();
  renderFaces(state.person);
  $('face-grid').querySelector('[data-select-face]')?.focus();
});
$('cancel-face-selection').addEventListener('click', () => {
  resetFaceSelection();
  if (state.person) renderFaces(state.person);
  $('select-faces').focus();
});
$('face-grid').addEventListener('change', (event) => {
  const selection = state.faceSelection;
  const faceId = Number(event.target.dataset.selectFace);
  if (!selection || !faceId) return;
  if (event.target.checked) selection.add(faceId);
  else selection.delete(faceId);
  renderFaceSelection();
});
$('open-separate-faces').addEventListener('click', openSeparateFaces);
$('separate-faces-form').addEventListener('submit', submitSeparateFaces);

$('retry-library').addEventListener('click', () => refreshLibrary());
$('open-scan').addEventListener('click', openScan);
$('first-scan').addEventListener('click', openScan);
$('scan-root').addEventListener('input', () => { state.scanDraft = $('scan-root').value; });
$('scan-form').addEventListener('submit', (event) => submitDialog(event, 'scan', { root: $('scan-root').value.trim() }, async () => {
  state.scanDraft = null;
  if (state.library) {
    state.library.scan = { running: true, message: 'Starting scan…', error: null };
    renderScan();
  }
  await refreshLibrary();
}));

$('open-rename').addEventListener('click', () => {
  if (!state.person) return;
  renameId = state.person.id;
  $('group-name').value = state.person.name;
  openDialog('rename-dialog');
  $('group-name').select();
});
$('rename-form').addEventListener('submit', (event) => submitDialog(event, 'rename', {
  person_id: renameId, name: $('group-name').value.trim(),
}, async () => {
  await refreshReview();
  showMessage('Group name saved.');
}));

$('open-merge').addEventListener('click', openMerge);
$('find-matches').addEventListener('click', toggleMatchReview);
$('retry-matches').addEventListener('click', () => loadMatches(state.matchReview));
$('include-weaker-matches').addEventListener('change', (event) => setWeakerMatches(event.currentTarget.checked));
$('previous-matches').addEventListener('click', () => changeMatchPage(-1));
$('next-matches').addEventListener('click', () => changeMatchPage(1));
$('open-merge-matches').addEventListener('click', openMatchMerge);
$('merge-matches-form').addEventListener('submit', submitMatchMerge);
$('open-auto-merge').addEventListener('click', openAutoReview);
$('auto-tier-close').addEventListener('click', () => chooseAutoTier('close'));
$('auto-tier-weak').addEventListener('click', () => chooseAutoTier('weak'));
$('retry-auto-matches').addEventListener('click', () => loadAutoMatches(state.autoReview));
$('auto-merge-dialog').addEventListener('cancel', (event) => {
  if (state.autoReview?.committing) event.preventDefault();
});
$('auto-face-grid').addEventListener('change', (event) => {
  const review = state.autoReview;
  const faceId = Number(event.target.dataset.autoFace);
  if (!faceId || !review || review.committing) return;
  if (event.target.checked) review.excluded.delete(faceId);
  else review.excluded.add(faceId);
  renderAutoSelection(review);
});
$('auto-conflicts').addEventListener('click', () => {
  const review = state.autoReview;
  review.conflictsOnly = !review.conflictsOnly;
  orderAutoFaces(review);
  renderAutoSelection(review);
  $('auto-merge-dialog').scrollTop = 0;
});
$('auto-merge-commit').addEventListener('click', mergeAutoFaces);
$('merge-target').addEventListener('change', renderMergeTarget);
$('merge-form').addEventListener('submit', (event) => submitDialog(event, 'merge', {
  keep_id: keepGroup.id, other_id: Number($('merge-target').value),
}, async () => {
  await refreshReview();
  const current = state.library?.people.find((person) => person.id === keepGroup.id);
  showMessage(`Groups merged into ${groupName(current || keepGroup)}.`);
}));

$('separate-form').addEventListener('submit', (event) => submitDialog(event, 'separate', {
  face_id: selectedFace.id,
}, async (data) => {
  location.hash = `person-${data.person_id}`;
  await refreshLibrary({ refreshDetail: false });
  showMessage('Face moved to a new group.');
}));

$('open-undo').addEventListener('click', () => openDialog('undo-dialog'));
$('undo-form').addEventListener('submit', (event) => submitDialog(event, 'undo-merge', {}, async () => {
  await refreshReview();
  showMessage('Previous face assignments restored.');
  if (document.activeElement === document.body) {
    $(state.person ? 'person-title' : 'people-title').focus({ preventScroll: true });
  }
}));

$('confirm-group').addEventListener('click', async (event) => {
  const id = state.person?.id;
  if (!id) return;
  const button = event.currentTarget;
  button.disabled = true;
  showMessage('');
  try {
    await api('confirm', { person_id: id });
    await refreshReview({ personId: id });
    showMessage('Group confirmed.');
    if (state.personId === id && document.activeElement === document.body) {
      $('person-title').focus({ preventScroll: true });
    }
  } catch (error) {
    showMessage(error.message, true);
  } finally {
    button.disabled = false;
  }
});

$('photo-dialog').addEventListener('close', () => $('photo-stage').replaceChildren());
window.addEventListener('hashchange', applyRoute);
applyRoute();
void refreshLibrary();
