"""Plan provisional reassignments using only confirmed face examples."""

import hashlib
import json
from collections import Counter, defaultdict

import numpy as np

from .guided import _fingerprint, _unit_vectors


_MIN_SIMILARITY = 0.58
_MIN_MARGIN = 0.10


def _label(face):
    return face["name"] or f'Group {face["person_id"]}'


def _strong_matches(faces, groups, rejected_pairs):
    if not faces or not groups:
        return []

    person_ids = sorted(groups)
    references = []
    starts = [0]
    for person_id in person_ids:
        references.extend(groups[person_id])
        starts.append(len(references))

    similarities = _unit_vectors(faces) @ _unit_vectors(references).T
    scores = np.maximum.reduceat(similarities, starts[:-1], axis=1)
    face_indices = {face["id"]: index for index, face in enumerate(faces)}
    person_indices = {person_id: index for index, person_id in enumerate(person_ids)}
    for face_id, person_id in rejected_pairs:
        if face_id in face_indices and person_id in person_indices:
            scores[face_indices[face_id], person_indices[person_id]] = -np.inf
    winners = np.argmax(scores, axis=1)
    best_scores = scores[np.arange(len(faces)), winners]
    # Occupied identities still count as competing evidence even if the
    # photo constraint later rules out the highest-scoring assignment.
    runners_up = np.max(
        scores, axis=1, where=np.arange(len(person_ids)) != winners[:, None], initial=-1.0
    )
    strong = np.flatnonzero(
        (best_scores >= _MIN_SIMILARITY) & (best_scores - runners_up >= _MIN_MARGIN)
    )

    matches = []
    for index in strong:
        face = faces[index]
        winner = winners[index]
        person_id = person_ids[winner]
        if person_id == face["person_id"]:
            continue
        first, end = starts[winner:winner + 2]
        closest = first + int(np.argmax(similarities[index, first:end]))
        reference = references[closest]
        matches.append({
            "face_id": face["id"],
            "source_id": face["person_id"],
            "source_name": _label(face),
            "person_id": person_id,
            "name": _label(reference),
            "photo_id": face["photo_id"],
            "reference_id": reference["id"],
            "score": float(best_scores[index]),
        })
    return matches


def _stage_moves(matches, occupancy):
    by_photo = defaultdict(list)
    for match in sorted(matches, key=lambda row: (-row["score"], row["face_id"])):
        by_photo[match["photo_id"]].append(match)

    staged = []
    for photo_id, pending in sorted(by_photo.items()):
        occupied = occupancy[photo_id]
        # A staged departure can make a slot available. Recheck the stronger
        # requests first until the photo has no further valid moves.
        while pending:
            index = next((i for i, move in enumerate(pending) if not occupied[move["person_id"]]), None)
            if index is None:
                break
            move = pending.pop(index)
            occupied[move["source_id"]] -= 1
            occupied[move["person_id"]] += 1
            staged.append(move)
    return staged


def build_plan(rows, rejected_pairs, *, occupied_tags=()):
    """Build the same preview for the same visible catalog evidence."""
    faces = sorted(rows, key=lambda row: row["id"])
    rejections = {(face_id, person_id) for face_id, person_id in rejected_pairs}
    groups = defaultdict(list)
    occupancy = defaultdict(Counter)
    occupied_tags = sorted(occupied_tags)
    for person_id, photo_id in occupied_tags:
        occupancy[photo_id][person_id] += 1
    manually_merged_groups = set()
    unreviewed = []
    for face in faces:
        occupancy[face["photo_id"]][face["person_id"]] += 1
        if face["assigned_merge_id"] is not None:
            manually_merged_groups.add(face["person_id"])
        if face["reviewed"]:
            groups[face["person_id"]].append(face)
        else:
            unreviewed.append(face)

    candidates = [
        face for face in unreviewed
        if face["assigned_merge_id"] is None
        and (not face["name"] or (not face["anchor"] and face["person_id"] in groups))
        and not (face["anchor"] and face["person_id"] in manually_merged_groups)
    ]
    moves = _stage_moves(_strong_matches(candidates, groups, rejections), occupancy)
    evidence = [
        (_fingerprint(face), face["name"], face["reviewed"], face["anchor"],
         face["assigned_merge_id"])
        for face in faces
    ]
    snapshot = (evidence, sorted(rejections), occupied_tags, moves)
    token = hashlib.sha256(json.dumps(snapshot, ensure_ascii=True).encode("ascii")).hexdigest()
    return {
        "token": token,
        "examined": len(unreviewed),
        "reference_count": len(faces) - len(unreviewed),
        "target_count": len(groups),
        "moves": moves,
    }
