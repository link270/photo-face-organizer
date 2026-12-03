{
  const dialog = $('guided-dialog');
  let review = null;
  let pendingWrite = null;
  let sourcePreviewOpen = false;

  function isCurrent(session) {
    return review === session && dialog.open && location.hash === '#guided';
  }

  function renderMessage(id, message) {
    const node = $(id);
    setText(node, message);
    node.hidden = !message;
  }

  function renderPortrait(id, faceId, alt) {
    const node = $(id);
    if (node.dataset.faceId === String(faceId) && node.dataset.alt === alt) return;
    node.dataset.faceId = faceId;
    node.dataset.alt = alt;
    node.replaceChildren(portrait(faceId, alt));
  }

  function emptyStatus() {
    const people = state.library?.people;
    return people?.length && people.every((person) => !person.name)
      ? 'Name a group in People to start reviewing suggested matches.'
      : 'No suggested faces are ready to review.';
  }

  function render(session) {
    const { card, lastDecision, phase, error, feedback, retry } = session;
    $('guided-card').hidden = !card;
    if (card) {
      setText($('guided-question'), `Is this ${card.name}?`);
      renderPortrait('guided-query', card.face_id, 'Face to review');
      renderPortrait('guided-reference', card.reference_id, `Reference face for ${card.name}`);
      setText($('guided-reference-label'), `Reference · ${card.name}`);
      setText($('guided-extra'), card.extra_count
        ? `Yes will link this face and ${count(card.extra_count, 'additional strong match', 'additional strong matches')}.`
        : 'Yes will link this face only.');
    }

    const statuses = {
      loading: 'Loading the next face…',
      answering: 'Saving your answer…',
      undoing: 'Undoing the last answer…',
    };
    renderMessage('guided-status', statuses[phase] || (!card && !retry ? emptyStatus() : ''));
    renderMessage('guided-error', error);
    renderMessage('guided-feedback', feedback);

    for (const id of ['guided-yes', 'guided-no', 'guided-ignore', 'guided-source-photo']) $(id).disabled = !card || Boolean(phase);
    $('close-guided').disabled = Boolean(phase && phase !== 'loading');
    $('guided-source-photo').hidden = !card?.photo_id;
    $('guided-footer').hidden = !lastDecision && !retry;
    $('guided-undo').hidden = !lastDecision;
    $('guided-retry').hidden = !retry;
    $('guided-undo').disabled = !lastDecision || Boolean(phase) || retry;
    $('guided-retry').disabled = Boolean(phase);
  }

  function usePayload(session, data) {
    session.card = data.card;
    session.lastDecision = data.last_decision_id;
  }

  function focusReview(session) {
    $(session.card ? 'guided-question' : 'guided-title').focus({ preventScroll: true });
    dialog.scrollTop = 0;
  }

  async function load(session, mutationError = '') {
    session.phase = 'loading';
    session.card = null;
    session.error = mutationError;
    session.feedback = '';
    session.retry = false;
    render(session);

    if (pendingWrite) await pendingWrite.catch(() => {});
    if (!isCurrent(session)) return;
    try {
      const data = await api('guided');
      if (!isCurrent(session)) return;
      usePayload(session, data);
    } catch (error) {
      if (!isCurrent(session)) return;
      session.error = error.message;
      session.retry = true;
    }
    session.phase = '';
    render(session);
    focusReview(session);
  }

  async function record(session, action, values, describe) {
    if (!isCurrent(session) || session.phase || pendingWrite) return;
    session.phase = action === 'undo' ? 'undoing' : 'answering';
    session.error = '';
    session.feedback = '';
    render(session);
    $('guided-title').focus({ preventScroll: true });

    const request = action === 'ignore'
      ? api('face-ignored', values).then(() => api('guided'))
      : api(`guided/${action}`, values);
    pendingWrite = request;
    try {
      const data = await request;
      if (!isCurrent(session)) return;
      usePayload(session, data);
      session.feedback = describe(data);
      session.phase = '';
      render(session);
      focusReview(session);
    } catch (error) {
      if (isCurrent(session)) void load(session, error.message);
    } finally {
      pendingWrite = null;
      void refreshLibrary();
    }
  }

  function answer(choice) {
    const session = review;
    const card = session?.card;
    if (!card) return;
    const { face_id, person_id, source_id, token, name } = card;
    void record(session, 'answer', { face_id, person_id, source_id, token, answer: choice }, (data) => {
      if (choice === 'no') return `Marked this face as someone other than ${name}.`;
      return `Linked this face to ${name}. ${count(data.linked, 'additional face')} linked.`;
    });
  }

  function closeReview() {
    if (review?.phase === 'answering' || review?.phase === 'undoing') return;
    review = null;
    dialog.close();
    if (location.hash === '#guided') history.replaceState(history.state, '', '#people');
    $('open-guided').focus({ preventScroll: true });
  }

  function applyGuidedRoute() {
    if (location.hash !== '#guided') {
      review = null;
      if (sourcePreviewOpen && $('photo-dialog').open) $('photo-dialog').close();
      if (dialog.open) dialog.close();
      return;
    }
    if (dialog.open) return;

    review = { card: null, lastDecision: null, phase: '', error: '', feedback: '', retry: false };
    dialog.showModal();
    $('guided-title').focus({ preventScroll: true });
    void load(review);
  }

  $('close-guided').addEventListener('click', closeReview);
  dialog.addEventListener('cancel', (event) => {
    event.preventDefault();
    closeReview();
  });
  $('guided-yes').addEventListener('click', (event) => {
    if (!(event.detail > 1)) answer('yes');
  });
  $('guided-no').addEventListener('click', (event) => {
    if (!(event.detail > 1)) answer('no');
  });
  $('guided-ignore').addEventListener('click', (event) => {
    const session = review;
    if (event.detail > 1 || !session?.card) return;
    void record(session, 'ignore', { face_id: session.card.face_id, ignored: true },
      () => 'Face ignored. You can restore it under Ignored faces in photo review.');
  });
  $('guided-undo').addEventListener('click', (event) => {
    if (event.detail > 1) return;
    const session = review;
    if (session?.lastDecision) void record(session, 'undo', { decision_id: session.lastDecision }, () => 'Last answer undone.');
  });
  $('guided-retry').addEventListener('click', () => {
    if (review && !review.phase) void load(review);
  });
  $('guided-source-photo').addEventListener('click', () => {
    const card = review?.card;
    if (card?.photo_id) {
      sourcePreviewOpen = true;
      openPhoto({ photo_id: card.photo_id, relpath: 'Source photo' });
    }
  });
  $('photo-dialog').addEventListener('close', () => { sourcePreviewOpen = false; });
  window.addEventListener('library-updated', () => {
    if (review && isCurrent(review) && !review.card && !review.phase && !review.retry) render(review);
  });
  window.addEventListener('hashchange', applyGuidedRoute);
  applyGuidedRoute();
}
