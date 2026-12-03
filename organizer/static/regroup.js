{
  const dialog = $('regroup-dialog');
  let review = null;
  let pendingApply = null;
  let photoOpen = false;

  function isCurrent(session) {
    return review === session && dialog.open && location.hash === '#regroup';
  }

  function message(id, value) {
    const node = $(id);
    setText(node, value);
    node.hidden = !value;
  }

  function movePortrait(faceId, caption, alt) {
    const figure = element('figure');
    figure.append(portrait(faceId, alt), element('figcaption', '', caption));
    return figure;
  }

  function moveTile(move, name) {
    const item = element('li', 'regroup-move');
    const option = element('label', 'regroup-option');
    const include = element('input');
    include.type = 'checkbox';
    include.checked = true;
    include.dataset.regroupInclude = move.face_id;
    include.setAttribute('aria-label', `Include face ${move.face_id} in the move to ${name}`);
    option.append(include, element('span', '', 'Include face'));

    const pair = element('div', 'regroup-pair');
    pair.append(
      movePortrait(move.face_id, 'Face to move', 'Face proposed for regrouping'),
      movePortrait(move.reference_id, 'Matching reference', `Reference face for ${name}`),
    );
    const photo = element('button', 'guided-photo-link', 'View source photo');
    photo.type = 'button';
    photo.dataset.regroupFace = move.face_id;
    photo.setAttribute('aria-haspopup', 'dialog');
    photo.addEventListener('click', () => {
      photoOpen = true;
      openPhoto({ photo_id: move.photo_id, relpath: 'Source photo' });
    });
    item.append(option, pair, photo);
    return item;
  }

  function renderDestinations(moves) {
    const destinations = new Map();
    for (const move of moves) {
      if (!destinations.has(move.person_id)) destinations.set(move.person_id, []);
      destinations.get(move.person_id).push(move);
    }

    const content = document.createDocumentFragment();
    for (const [personId, candidates] of destinations) {
      const name = candidates[0].name || `Group ${personId}`;
      const section = element('section', 'regroup-destination');
      section.dataset.regroupPerson = personId;
      const heading = element('h3', '', `Move to ${name}`);
      heading.id = `regroup-destination-${personId}`;
      section.setAttribute('aria-labelledby', heading.id);
      const header = element('div', 'regroup-destination-heading');
      header.append(heading, element('p', '', count(candidates.length, 'proposed face')));
      const tiles = element('ul', 'regroup-move-grid');
      for (const move of candidates) tiles.append(moveTile(move, name));
      section.append(header, tiles);
      content.append(section);
    }
    $('regroup-destinations').replaceChildren(content);
  }

  function previewStatus(session) {
    if (session.phase === 'loading') return 'Checking faces already in the library…';
    if (session.phase === 'applying') return 'Applying the selected moves…';
    if (session.feedback) return session.feedback;
    if (!session.plan) return '';
    const { examined, reference_count, moves } = session.plan;
    let result = '';
    if (!reference_count) {
      result = state.library?.summary.faces === 0
        ? 'Scan a photo folder to add faces, then confirm a group to use as a reference.'
        : 'Confirm a face group to give regrouping a reference.';
    } else if (!examined) result = 'There are no unconfirmed faces to regroup.';
    else if (!moves.length) result = 'No strong matches were found for the faces checked.';
    if (session.reloaded) {
      const notice = moves.length
        ? 'Preview refreshed. All shown proposals are selected again. Review them before applying.'
        : 'Preview refreshed.';
      return [notice, result].filter(Boolean).join(' ');
    }
    return result;
  }

  function render(session) {
    const { plan, phase, excluded, error, reloadAvailable, feedback } = session;
    const total = plan?.moves.length || 0;
    const included = total - excluded.size;
    const busy = Boolean(phase);

    $('regroup-preview').hidden = !plan;
    $('regroup-instructions').hidden = !total;
    if (plan) {
      setText($('regroup-examined'), number.format(plan.examined));
      setText($('regroup-move-count'), number.format(included));
      setText($('regroup-untouched'), number.format(plan.examined - included));
      setText($('regroup-reference-count'), number.format(plan.reference_count));
      setText($('regroup-target-count'), number.format(plan.target_count));
    }

    message('regroup-status', previewStatus(session));
    message('regroup-error', error);
    $('regroup-footer').hidden = !total;
    $('regroup-destinations').inert = busy;
    $('regroup-apply').disabled = busy || !included;
    setText($('regroup-apply'), phase === 'applying' ? 'Applying moves…' : included ? `Apply ${count(included, 'move')}` : 'Apply moves');
    setText($('regroup-selected'), total ? `${number.format(included)} of ${count(total, 'proposed face')} selected` : '');
    $('regroup-retry').hidden = !reloadAvailable;
    setText($('regroup-retry'), feedback ? 'Preview again' : 'Reload preview');
    $('close-regroup').disabled = phase === 'applying';
  }

  async function loadPreview(session, previousError = '') {
    session.plan = null;
    session.excluded.clear();
    session.phase = 'loading';
    session.error = previousError;
    session.feedback = '';
    session.reloadAvailable = false;
    session.reloaded = Boolean(previousError);
    renderDestinations([]);
    render(session);

    if (pendingApply) await pendingApply.catch(() => {});
    if (!isCurrent(session)) return;
    try {
      const data = await api('regroup');
      if (!isCurrent(session)) return;
      session.plan = data;
      renderDestinations(data.moves);
    } catch (error) {
      if (!isCurrent(session)) return;
      session.error = error.message;
      session.reloadAvailable = true;
    }
    session.phase = '';
    render(session);
    $('regroup-body').scrollTop = 0;
  }

  async function applyPlan(event) {
    const session = review;
    if (event.detail > 1 || !session?.plan || session.phase || pendingApply || !isCurrent(session)) return;
    if (session.excluded.size === session.plan.moves.length) return;

    const values = { token: session.plan.token };
    if (session.excluded.size) values.excluded_face_ids = [...session.excluded];
    session.phase = 'applying';
    session.error = '';
    session.reloaded = false;
    $('regroup-title').focus({ preventScroll: true });
    render(session);
    const request = api('regroup/apply', values);
    pendingApply = request;
    try {
      const data = await request;
      if (!isCurrent(session)) return;
      session.plan = null;
      session.excluded.clear();
      session.phase = '';
      session.feedback = `Moved ${count(data.moved, 'face')} to matching groups. Use Undo last merge in Review history to reverse this regroup.`;
      session.reloadAvailable = true;
      renderDestinations([]);
      render(session);
      $('regroup-body').scrollTop = 0;
    } catch (error) {
      if (isCurrent(session)) void loadPreview(session, error.message);
    } finally {
      pendingApply = null;
      void refreshLibrary();
    }
  }

  function closeReview() {
    if (review?.phase === 'applying') return;
    review = null;
    dialog.close();
    if (location.hash === '#regroup') history.replaceState(history.state, '', '#people');
    $('open-regroup').focus({ preventScroll: true });
  }

  function applyRegroupRoute() {
    if (location.hash !== '#regroup') {
      review = null;
      if (photoOpen && $('photo-dialog').open) $('photo-dialog').close();
      if (dialog.open) dialog.close();
      return;
    }
    if (dialog.open) return;

    review = { plan: null, excluded: new Set(), phase: '', feedback: '', error: '', reloadAvailable: false, reloaded: false };
    dialog.showModal();
    $('regroup-title').focus({ preventScroll: true });
    void loadPreview(review);
  }

  $('close-regroup').addEventListener('click', closeReview);
  dialog.addEventListener('cancel', (event) => {
    event.preventDefault();
    closeReview();
  });
  $('regroup-destinations').addEventListener('change', (event) => {
    const session = review;
    const faceId = Number(event.target.dataset.regroupInclude);
    if (!session?.plan || session.phase || !faceId) return;
    if (event.target.checked) session.excluded.delete(faceId);
    else session.excluded.add(faceId);
    render(session);
  });
  $('regroup-apply').addEventListener('click', applyPlan);
  $('regroup-retry').addEventListener('click', () => {
    if (review && !review.phase) void loadPreview(review);
  });
  $('photo-dialog').addEventListener('close', () => { photoOpen = false; });
  window.addEventListener('library-updated', () => {
    if (review?.plan?.reference_count === 0 && isCurrent(review) && !review.phase) render(review);
  });
  window.addEventListener('hashchange', applyRegroupRoute);
  applyRegroupRoute();
}
