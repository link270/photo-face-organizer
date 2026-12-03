"""Rank one-face review cards and their directly matching provisional links."""

import hashlib
import json

import numpy as np


_CARD_THRESHOLD = 0.40
_AUTO_THRESHOLD = 0.75
_AUTO_MARGIN = 0.10


def _embedding(face):
    value = face["embedding"]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return np.frombuffer(value, dtype="<f4")
    return np.asarray(value, dtype="<f4")


def _unit_vectors(faces):
    vectors = np.stack([_embedding(face) for face in faces])
    lengths = np.linalg.norm(vectors, axis=1, keepdims=True)
    if not np.isfinite(lengths).all() or np.any(lengths <= 0):
        raise ValueError("Guided review needs finite, nonzero face vectors.")
    return vectors / lengths


def _fingerprint(face):
    return (
        face["id"], face["photo_id"], face["person_id"],
        hashlib.sha256(_embedding(face).tobytes()).hexdigest(),
    )


def _extra_matches(vectors, photo_ids, scores, face_index, target_index):
    """Compare each potential extra directly against the newly confirmed example."""
    direct = vectors @ vectors[face_index]
    other_targets = np.arange(scores.shape[1]) != target_index
    runner_up = np.max(scores, axis=1, where=other_targets, initial=-1.0)
    eligible = (
        np.isfinite(scores[:, target_index])
        & (photo_ids != photo_ids[face_index])
        & (direct >= _AUTO_THRESHOLD)
        & ((direct - runner_up) >= _AUTO_MARGIN)
    )
    indices = np.flatnonzero(eligible)
    ordered = indices[np.argsort(-direct[indices], kind="stable")]
    used_photos = set()
    matches = []
    for index in ordered:
        photo_id = photo_ids[index]
        if photo_id not in used_photos:
            matches.append((index, float(direct[index]), float(runner_up[index])))
            used_photos.add(photo_id)
    return matches


def next_card(faces, rejected_pairs, preferred_face_id=None, *, occupied_tags=()):
    """Return the next eligible card from visible catalog rows in one snapshot.

    A preferred face stays in review while it has another plausible identity.
    The catalog verifies the token in its write transaction before moving faces.
    """
    exemplar_groups = {}
    occupied_photos = {}
    for person_id, photo_id in occupied_tags:
        occupied_photos.setdefault(person_id, set()).add(photo_id)
    candidates = []
    for face in sorted(faces, key=lambda row: row["id"]):
        if face["name"]:
            person_id = face["person_id"]
            occupied_photos.setdefault(person_id, set()).add(face["photo_id"])
            if not face["guided_provisional"] and (face["reviewed"] or face["anchor"]):
                exemplar_groups.setdefault(person_id, []).append(face)
        elif not face["reviewed"]:
            candidates.append(face)
    if not exemplar_groups or not candidates:
        return None

    person_ids = sorted(exemplar_groups)
    examples = []
    starts = [0]
    for person_id in person_ids:
        examples.extend(exemplar_groups[person_id])
        starts.append(len(examples))

    vectors = _unit_vectors(candidates)
    similarities = vectors @ _unit_vectors(examples).T
    scores = np.maximum.reduceat(similarities, starts[:-1], axis=1)
    photo_ids = np.array([face["photo_id"] for face in candidates], dtype=np.int64)
    candidate_positions = {face["id"]: index for index, face in enumerate(candidates)}
    target_positions = {person_id: index for index, person_id in enumerate(person_ids)}
    for person_id, target_index in target_positions.items():
        scores[np.isin(photo_ids, tuple(occupied_photos[person_id])), target_index] = -np.inf
    for face_id, person_id in rejected_pairs:
        if face_id in candidate_positions and person_id in target_positions:
            scores[candidate_positions[face_id], target_positions[person_id]] = -np.inf

    best_scores = np.max(scores, axis=1)
    face_index = candidate_positions.get(preferred_face_id)
    if face_index is None or best_scores[face_index] < _CARD_THRESHOLD:
        face_index = int(np.argmax(best_scores))
    score = float(best_scores[face_index])
    if score < _CARD_THRESHOLD:
        return None

    target_index = int(np.argmax(scores[face_index]))
    first, end = starts[target_index:target_index + 2]
    reference_index = first + int(np.argmax(similarities[face_index, first:end]))
    face, reference = candidates[face_index], examples[reference_index]
    matches = _extra_matches(vectors, photo_ids, scores, face_index, target_index)
    extra_face_ids = [candidates[index]["id"] for index, _, _ in matches]
    # Capture membership, model output, and the exact cohort shown by this card.
    snapshot = (
        _fingerprint(face), _fingerprint(reference), reference["name"], score,
        [(_fingerprint(candidates[index]), direct, runner_up) for index, direct, runner_up in matches],
    )
    token = hashlib.sha256(json.dumps(snapshot, ensure_ascii=True).encode("ascii")).hexdigest()
    return {
        "face_id": face["id"],
        "source_id": face["person_id"],
        "photo_id": face["photo_id"],
        "person_id": person_ids[target_index],
        "person_name": reference["name"],
        "reference_face_id": reference["id"],
        "score": score,
        "extra_face_ids": extra_face_ids,
        "extra_count": len(extra_face_ids),
        "token": token,
    }
