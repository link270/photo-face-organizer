{
  let route = null;
  let photos = [];
  let limit = pageSize;
  let pendingWrite = null;
  let returnPhoto = null;
  let returnScroll = 0;
  let tagOptions = '';

  function current(view) {
    return route === view && location.hash === view.hash;
  }

  function message(id, value) {
    const node = $(id);
    setText(node, value);
    node.hidden = !value;
  }

  function filterPhotos(filter) {
    if (filter === 'pending') return photos.filter((photo) => photo.pending > 0 || (photo.detected === 0 && !photo.checked));
    if (filter === 'empty') return photos.filter((photo) => photo.detected === 0);
    if (filter === 'ignored') return photos.filter((photo) => photo.ignored > 0);
    return photos;
  }

  function photoTile(photo) {
    const name = fileName(photo.relpath);
    const item = element('li');
    const link = element('a', 'person-card photo-review-card');
    link.href = `#photo-${photo.id}`;
    link.dataset.reviewPhoto = photo.id;
    link.title = photo.relpath;
    link.addEventListener('click', () => {
      returnPhoto = photo.id;
      returnScroll = window.scrollY;
    });
    const frame = element('span', 'review-photo-thumbnail');
    const image = element('img');
    image.src = `/api/photos/${photo.id}/thumbnail`;
    image.alt = '';
    image.loading = 'lazy';
    image.decoding = 'async';
    image.addEventListener('error', () => image.remove(), { once: true });
    frame.append(image);

    const metrics = [];
    if (!photo.detected) metrics.push(photo.checked ? 'Checked' : 'No detected faces');
    else if (photo.pending) metrics.push(`${count(photo.pending, 'face')} to review`);
    else metrics.push(count(photo.detected, 'detected face'));
    if (photo.ignored) metrics.push(`${number.format(photo.ignored)} ignored`);
    if (photo.manual) metrics.push(count(photo.manual, 'manual tag'));
    const caption = element('span', 'person-caption');
    caption.append(element('strong', 'person-name', name), element('span', 'person-metrics', metrics.join(' · ')));
    link.append(frame, caption);
    item.append(link);
    return item;
  }

  function renderOverview() {
    const filter = document.querySelector('input[name="photo-filter"]:checked').value;
    const shown = filterPhotos(filter);
    $('photo-review-grid').replaceChildren(...shown.slice(0, limit).map(photoTile));
    setText($('photo-review-count'), count(shown.length, 'photo'));
    $('more-review-photos').hidden = shown.length <= limit;
    const emptyMessages = {
      pending: 'No photos need review.',
      empty: 'Every photo has a detected face.',
      ignored: 'No photos have ignored faces.',
    };
    const empty = !photos.length ? 'Scan a photo folder to add photos for review.' : emptyMessages[filter];
    message('photo-review-status', shown.length ? '' : empty);
  }

  async function loadOverview(view, restore = false) {
    message('photo-review-error', '');
    message('photo-review-status', 'Loading photos…');
    setText($('photo-review-count'), '');
    $('photo-review-grid').replaceChildren();
    $('retry-review-photos').hidden = true;
    $('more-review-photos').hidden = true;
    $('photo-review-filters').disabled = true;

    if (pendingWrite) await pendingWrite.catch(() => {});
    if (!current(view)) return;
    try {
      const data = await api('photo-reviews');
      if (!current(view)) return;
      photos = data.photos;
      view.loaded = true;
      renderOverview();
      if (restore) {
        const tile = $('photo-review-grid').querySelector(`[data-review-photo="${returnPhoto}"]`);
        (tile || $('photo-review-title')).focus({ preventScroll: true });
        window.scrollTo(0, tile ? returnScroll : 0);
      }
    } catch (error) {
      if (!current(view)) return;
      message('photo-review-status', '');
      message('photo-review-error', error.message);
      $('retry-review-photos').hidden = false;
    }
    $('photo-review-filters').disabled = false;
  }

  function actionButton(label, key, face, endpoint, payload, feedback) {
    const control = element('button', 'button button-secondary', label);
    control.type = 'button';
    control.dataset[key] = face.id;
    control.addEventListener('click', (event) => {
      if (event.detail > 1 || !route?.photo) return;
      void save(route, endpoint, payload, feedback, { faceId: face.id });
    });
    return control;
  }

  function faceTile(face) {
    const item = element('li', 'review-face');
    item.dataset.reviewFace = face.id;
    item.tabIndex = -1;
    const row = element('div', 'review-face-row');
    if (!face.manual) row.append(portrait(face.id));
    const info = element('div', 'review-face-info');
    const name = face.person_id ? groupName({ id: face.person_id, name: face.name }) : 'Detected face';
    const availableGroup = face.person_id && (!face.ignored || state.library?.people.some((person) => person.id === face.person_id));
    const person = element(availableGroup ? 'a' : 'strong', 'review-face-person', name);
    if (availableGroup) person.href = `#person-${face.person_id}`;
    const status = face.manual ? 'Manual tag' : face.ignored ? 'Ignored detection' : face.reviewed ? 'Confirmed' : 'Needs review';
    info.append(person, element('p', '', status));
    row.append(info);

    const actions = element('div', 'review-face-actions');
    if (face.manual) {
      actions.append(actionButton('Remove tag', 'removeTag', face, 'remove-photo-tag', { face_id: face.id }, 'Tag removed.'));
    } else {
      if (!face.ignored && !face.reviewed && face.person_id) {
        actions.append(actionButton('Confirm face', 'faceReviewed', face, 'confirm-face', {
          face_id: face.id, person_id: face.person_id,
        }, 'Face confirmed.'));
      }
      actions.append(actionButton(face.ignored ? 'Restore face' : 'Ignore face', 'faceIgnore', face, 'face-ignored', {
        face_id: face.id, ignored: !face.ignored,
      }, face.ignored ? 'Face restored.' : 'Face ignored. You can restore it here anytime.'));
    }
    item.append(row, actions);
    return item;
  }

  function renderTagOptions() {
    const people = state.library?.people || [];
    const key = JSON.stringify(people.map(({ id, name }) => [id, name]));
    if (key === tagOptions) return;
    tagOptions = key;
    const select = $('photo-tag-person');
    const selected = Number(select.value);
    const placeholder = new Option(people.length ? 'Choose a group' : 'No groups available', '', true, true);
    placeholder.disabled = true;
    const ordered = [...people].sort((a, b) => Number(!a.name) - Number(!b.name)
      || groupOrder.compare(groupName(a), groupName(b)) || a.id - b.id);
    select.replaceChildren(placeholder, ...ordered.map((person) => new Option(groupName(person), person.id)));
    if (people.some((person) => person.id === selected)) select.value = String(selected);
  }

  function editorControls(view) {
    const blocked = !view.photo || view.saving || view.loading;
    $('review-photo-faces').inert = blocked;
    $('review-photo-checked').disabled = blocked;
    $('photo-tag-person').disabled = blocked || !state.library?.people.length;
    $('photo-tag-existing').disabled = $('photo-tag-person').disabled;
    $('photo-tag-name').disabled = blocked;
    $('photo-tag-new').disabled = blocked;
  }

  function renderEditor(view) {
    const { photo } = view;
    const name = fileName(photo.relpath);
    setText($('review-photo-title'), name);
    message('review-photo-path', name === photo.relpath ? '' : photo.relpath);
    const image = $('review-photo-image');
    if (image.dataset.photoId !== String(photo.id) || image.hidden) {
      image.dataset.photoId = photo.id;
      image.hidden = false;
      $('review-photo-image-error').hidden = true;
      image.alt = `Photo ${name}`;
      image.src = `/api/photos/${photo.id}`;
    }

    $('review-photo-check-panel').hidden = photo.detected !== 0;
    setText($('review-photo-check-status'), photo.checked ? 'No faces detected · Checked' : 'No faces detected · Needs review');
    setText($('review-photo-checked'), photo.checked ? 'Reopen photo' : 'Mark checked');
    $('review-photo-no-faces').hidden = Boolean(photo.faces.length);
    $('review-photo-faces').replaceChildren(...photo.faces.map(faceTile));
    renderTagOptions();
    $('review-photo-content').hidden = false;
    editorControls(view);
  }

  async function loadEditor(view, { error = '', feedback = '', faceId = null } = {}) {
    view.loading = true;
    message('review-photo-status', 'Loading photo…');
    message('review-photo-error', error);
    message('review-photo-feedback', feedback);
    $('retry-review-photo').hidden = true;
    editorControls(view);

    if (pendingWrite) await pendingWrite.catch(() => {});
    if (!current(view)) return;
    try {
      const photo = await api(`photo-reviews/${view.id}`);
      if (!current(view)) return;
      view.photo = photo;
      renderEditor(view);
    } catch (loadError) {
      if (!current(view)) return;
      view.photo = null;
      $('review-photo-content').hidden = true;
      message('review-photo-error', loadError.message);
      $('retry-review-photo').hidden = false;
    }
    view.loading = false;
    message('review-photo-status', '');
    editorControls(view);
    const face = faceId && $('review-photo-faces').querySelector(`[data-review-face="${faceId}"]`);
    if (face && view.photo) face.focus({ preventScroll: true });
    else if (document.activeElement === document.body) $('review-photo-title').focus({ preventScroll: true });
  }

  async function save(view, endpoint, payload, feedback, { faceId = null, resetForm = '' } = {}) {
    if (!current(view) || view.loading || view.saving || pendingWrite) return;
    view.saving = true;
    message('review-photo-error', '');
    message('review-photo-feedback', '');
    message('review-photo-status', 'Saving changes…');
    editorControls(view);
    let error = '';
    const request = api(endpoint, payload);
    pendingWrite = request;
    try {
      await request;
      if (resetForm && current(view)) $(resetForm).reset();
    } catch (failure) {
      error = failure.message;
    } finally {
      pendingWrite = null;
      view.saving = false;
      void refreshLibrary();
    }

    if (current(view)) await loadEditor(view, { error, feedback: error ? '' : feedback, faceId });
  }

  function applyPhotoRoute() {
    const hash = location.hash;
    const overview = /^#photos(?:-(pending|empty|ignored|all))?$/.exec(hash);
    const id = Number(/^#photo-([1-9]\d*)$/.exec(hash)?.[1] || 0);
    if (!overview && !id) {
      route = null;
      return;
    }
    if (route?.hash === hash) return;
    if (overview?.[1]) {
      const control = document.querySelector(`input[name="photo-filter"][value="${overview[1]}"]`);
      if (!control.checked) {
        control.checked = true;
        limit = pageSize;
        returnPhoto = null;
      }
    }
    if (overview && route?.id === 0 && route.loaded) {
      route.hash = hash;
      renderOverview();
      $('photo-review-title').focus();
      return;
    }
    route = { hash, id, photo: null, loading: false, saving: false };
    $('photo-review-overview').hidden = Boolean(id);
    $('review-photo-editor').hidden = !id;
    if (id) {
      $('review-photo-content').hidden = true;
      setText($('review-photo-title'), 'Review photo');
      message('review-photo-path', '');
      $('photo-tag-existing-form').reset();
      $('photo-tag-new-form').reset();
      $('review-photo-title').focus({ preventScroll: true });
      window.scrollTo(0, 0);
      void loadEditor(route);
    } else {
      $('photo-review-title').focus({ preventScroll: true });
      void loadOverview(route, true);
    }
  }

  $('photo-review-filters').addEventListener('change', (event) => {
    if (!route || route.id) return;
    route.hash = `#photos-${event.target.value}`;
    history.replaceState(history.state, '', route.hash);
    limit = pageSize;
    returnPhoto = null;
    renderOverview();
  });
  $('more-review-photos').addEventListener('click', () => {
    const previous = limit;
    limit += pageSize;
    renderOverview();
    focusNextTile('photo-review-grid', previous, '.photo-review-card');
  });
  $('retry-review-photos').addEventListener('click', () => { if (route) void loadOverview(route); });
  $('retry-review-photo').addEventListener('click', () => { if (route) void loadEditor(route); });
  $('review-photo-image').addEventListener('error', () => {
    $('review-photo-image').hidden = true;
    $('review-photo-image-error').hidden = false;
  });
  $('review-photo-checked').addEventListener('click', (event) => {
    const photo = route?.photo;
    if (event.detail > 1 || !photo || photo.detected !== 0) return;
    void save(route, 'photo-checked', { photo_id: photo.id, checked: !photo.checked }, photo.checked ? 'Photo reopened.' : 'Photo marked checked.');
  });
  $('photo-tag-existing-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const personId = Number($('photo-tag-person').value);
    if (!route?.photo || !personId) return;
    void save(route, 'tag-photo', { photo_id: route.id, person_id: personId }, 'Person tagged.', { resetForm: 'photo-tag-existing-form' });
  });
  $('photo-tag-new-form').addEventListener('submit', (event) => {
    event.preventDefault();
    if (!route?.photo) return;
    const name = $('photo-tag-name').value.trim();
    if (!name) {
      message('review-photo-error', 'Enter a name for the new tag.');
      return;
    }
    void save(route, 'tag-photo', { photo_id: route.id, name }, 'New person tagged.', { resetForm: 'photo-tag-new-form' });
  });
  window.addEventListener('library-updated', () => {
    if (!route?.photo || !current(route)) return;
    renderTagOptions();
    editorControls(route);
  });
  window.addEventListener('scan-finished', () => {
    if (route && current(route) && !route.id) void loadOverview(route);
  });
  window.addEventListener('hashchange', applyPhotoRoute);
  applyPhotoRoute();
}
