const $ = (id) => document.getElementById(id);
const number = new Intl.NumberFormat();
const percentage = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 });
const groupOrder = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
const pageSize = 36;

const state = {
  library: null,
  personId: undefined,
  person: null,
  peopleLimit: pageSize,
  faceLimit: pageSize,
  returnGroup: null,
  peopleScroll: 0,
  scanDraft: null,
};

let libraryRequest = 0;
let personRequest = 0;
let pollTimer;
let renameId;
let keepGroup;
let selectedFace;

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

function portrait(faceId) {
  const frame = element('span', 'portrait');
  if (faceId) {
    const image = element('img');
    image.alt = '';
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
  $('open-scan').hidden = !people.length && state.personId === null;
  $('open-merge').disabled = people.length < 2;

  setText($('empty-title'), summary.photos ? 'No faces found yet' : 'Find the people in your photos');
  setText($('empty-description'), summary.photos
    ? `${count(summary.photos, 'photo')} in the library. Groups will appear here when a scan finds faces.`
    : 'Scan a folder on this computer to find faces and group likely matches for review.');
  renderScan();
  if (updateGroups) renderPeople();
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
  actions.append(element('span', 'face-status', face.reviewed ? 'Confirmed' : 'Needs review'));
  if (canSeparate) {
    const separate = element('button', 'separate-button', 'Separate');
    separate.type = 'button';
    separate.dataset.faceSeparate = face.id;
    separate.setAttribute('aria-label', `Separate face from ${face.relpath}`);
    separate.addEventListener('click', () => openSeparate(face));
    actions.append(separate);
  }
  item.append(photo, actions);
  return item;
}

function renderFaces(person) {
  const grid = $('face-grid');
  const { facePhoto, faceSeparate } = document.activeElement?.dataset || {};
  grid.replaceChildren(...person.faces.slice(0, state.faceLimit).map((face) => faceTile(face, person.face_count > 1)));
  $('more-faces').hidden = person.faces.length <= state.faceLimit;
  if (facePhoto) grid.querySelector(`[data-face-photo="${facePhoto}"]`)?.focus({ preventScroll: true });
  if (faceSeparate) grid.querySelector(`[data-face-separate="${faceSeparate}"]`)?.focus({ preventScroll: true });
}

function renderPerson(person) {
  setText($('person-title'), groupName(person));
  const details = [count(person.face_count, 'face'), count(person.photo_count, 'photo'), photoShare(person.photo_count)];
  setText($('person-counts'), details.filter(Boolean).join(' · '));
  setText($('review-count'), `${number.format(person.reviewed_face_count)} of ${count(person.face_count, 'face')} confirmed`);
  $('confirm-group').hidden = person.reviewed;
  $('open-merge').disabled = (state.library?.people.length || 0) < 2;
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
      $('person-content').hidden = true;
    }
    setText($('person-error'), error.message);
    $('person-error').hidden = false;
  }
}

function applyRoute() {
  const match = /^#person-([1-9]\d*)$/.exec(location.hash);
  const id = match ? Number(match[1]) : null;
  if (id === state.personId) return;
  const hadPerson = Boolean(state.personId);
  state.personId = id;
  state.person = null;
  state.faceLimit = pageSize;
  $('person-view').hidden = id === null;
  $('people-view').hidden = id !== null;
  if (state.library) $('open-scan').hidden = !state.library.people.length && id === null;

  if (id !== null) {
    window.scrollTo(0, 0);
    void loadPerson(id, { initial: true });
  } else if (hadPerson) {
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
  try {
    response = await api(endpoint, values);
  } catch (error) {
    setFormError(form, error.message);
  } finally {
    delete form.dataset.busy;
    for (const control of controls) control.disabled = false;
  }
  if (response) {
    dialog.close();
    await onSuccess(response);
  }
}

async function refreshReview({ personId = state.personId } = {}) {
  await refreshLibrary({ refreshDetail: false });
  if (personId && state.personId === personId) await loadPerson(personId);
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
  focusNextTile('face-grid', previousLimit, '.face-photo');
});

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
  showMessage('Merge undone.');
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
