"""Persistent photo, face, and identity catalog."""

from collections.abc import Iterable
from contextlib import contextmanager
from itertools import groupby
import json
from pathlib import Path, PurePosixPath
import sqlite3
from time import monotonic, sleep
import unicodedata

import numpy as np

from .guided import next_card
from .regroup import build_plan


# These conservative SFace cosine thresholds favor an extra provisional
# group over assigning a face to the wrong person.
_MATCH_THRESHOLD = 0.52
_MATCH_MARGIN = 0.08
_REVIEW_CLOSE_THRESHOLD = 0.50
_REVIEW_GROUP_THRESHOLD = 0.32
_REVIEW_FACE_THRESHOLD = 0.25
_RESCAN_THRESHOLD = 0.80
_RESCAN_MARGIN = 0.05
_SCHEMA_VERSION = 4
_DB_TIMEOUT_SECONDS = 15
_UNDO_TAG_CONFLICT = "Remove the conflicting manual photo tag before undoing this move."

_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY,
    relpath TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    present INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    name_revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS merges (
    id INTEGER PRIMARY KEY,
    keep_id INTEGER NOT NULL REFERENCES people(id),
    other_id INTEGER NOT NULL REFERENCES people(id),
    adopted_name_revision INTEGER,
    undone INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS faces (
    id INTEGER PRIMARY KEY,
    photo_id INTEGER NOT NULL REFERENCES photos(id),
    person_id INTEGER NOT NULL REFERENCES people(id),
    embedding BLOB NOT NULL,
    thumbnail BLOB NOT NULL,
    bbox TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    anchor INTEGER NOT NULL DEFAULT 0,
    reviewed INTEGER NOT NULL DEFAULT 0,
    assigned_merge_id INTEGER REFERENCES merges(id)
);
CREATE INDEX IF NOT EXISTS faces_by_photo ON faces(photo_id, active);
CREATE INDEX IF NOT EXISTS faces_by_person ON faces(person_id, active);
CREATE TABLE IF NOT EXISTS merge_members (
    merge_id INTEGER NOT NULL REFERENCES merges(id),
    face_id INTEGER NOT NULL REFERENCES faces(id),
    previous_merge_id INTEGER REFERENCES merges(id),
    PRIMARY KEY (merge_id, face_id)
);
CREATE VIEW IF NOT EXISTS visible_faces AS
    SELECT faces.*, photos.relpath
    FROM faces JOIN photos ON photos.id = faces.photo_id
    WHERE faces.active = 1 AND photos.present = 1;
"""

_GUIDED_SCHEMA = """
ALTER TABLE faces ADD COLUMN guided_provisional INTEGER NOT NULL DEFAULT 0;
CREATE TABLE guided_decisions (
    id INTEGER PRIMARY KEY,
    face_id INTEGER NOT NULL REFERENCES faces(id),
    person_id INTEGER NOT NULL REFERENCES people(id),
    source_id INTEGER NOT NULL REFERENCES people(id),
    answer TEXT NOT NULL CHECK (answer IN ('yes', 'no')),
    undone INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX guided_rejections ON guided_decisions(person_id, face_id)
    WHERE answer = 'no' AND undone = 0;
CREATE TABLE guided_members (
    decision_id INTEGER NOT NULL REFERENCES guided_decisions(id),
    face_id INTEGER NOT NULL REFERENCES faces(id),
    previous_person_id INTEGER NOT NULL REFERENCES people(id),
    previous_reviewed INTEGER NOT NULL,
    previous_anchor INTEGER NOT NULL,
    previous_provisional INTEGER NOT NULL,
    previous_merge_id INTEGER REFERENCES merges(id),
    PRIMARY KEY (decision_id, face_id)
);
CREATE INDEX guided_members_by_merge ON guided_members(previous_merge_id);
"""

_REGROUP_SCHEMA = """
ALTER TABLE merges ADD COLUMN regroup_batch_id INTEGER REFERENCES merges(id);
CREATE INDEX merges_by_regroup_batch ON merges(regroup_batch_id);
ALTER TABLE merge_members ADD COLUMN previous_anchor INTEGER;
ALTER TABLE merge_members ADD COLUMN previous_provisional INTEGER;
CREATE TABLE regroup_exclusions (
    face_id INTEGER NOT NULL REFERENCES faces(id),
    person_id INTEGER NOT NULL REFERENCES people(id),
    PRIMARY KEY (face_id, person_id)
);
"""

_PHOTO_REVIEW_SCHEMA = """
ALTER TABLE photos ADD COLUMN checked INTEGER NOT NULL DEFAULT 0;
ALTER TABLE faces ADD COLUMN ignored INTEGER NOT NULL DEFAULT 0;
ALTER TABLE faces ADD COLUMN manual INTEGER NOT NULL DEFAULT 0;
DROP VIEW visible_faces;
CREATE VIEW visible_faces AS
    SELECT faces.*, photos.relpath
    FROM faces JOIN photos ON photos.id = faces.photo_id
    WHERE faces.active = 1 AND photos.present = 1 AND faces.ignored = 0;
"""

_PHOTO_REVIEW_SELECT = """
    SELECT photos.id, photos.relpath, photos.checked,
        COUNT(CASE WHEN faces.manual = 0 THEN 1 END) AS detected,
        COUNT(CASE WHEN faces.manual = 0 AND faces.ignored = 1 THEN 1 END) AS ignored,
        COUNT(CASE WHEN faces.manual = 1 THEN 1 END) AS manual,
        COUNT(CASE WHEN faces.manual = 0 AND faces.ignored = 0 AND faces.reviewed = 0
            THEN 1 END) AS pending
    FROM photos LEFT JOIN faces ON faces.photo_id = photos.id AND faces.active = 1
    WHERE photos.present = 1
"""

_PERSON_SELECT = """
    SELECT people.id, people.name,
        COUNT(visible_faces.id) AS face_count,
        COUNT(DISTINCT photo_id) AS photo_count,
        SUM(reviewed) AS reviewed_face_count,
        COALESCE(MIN(CASE WHEN manual = 0 AND reviewed = 1 THEN visible_faces.id END),
                 MIN(CASE WHEN manual = 0 THEN visible_faces.id END),
                 MIN(visible_faces.id)) AS thumbnail_id
    FROM people JOIN visible_faces ON visible_faces.person_id = people.id
"""
_PERSON_ORDER = "ORDER BY people.name = '', people.name COLLATE NOCASE, people.id"


class _MatchIndex:
    """An appendable matrix of the currently visible matching examples."""

    def __init__(self, rows):
        self.count = 0
        self.vectors = None
        self.people = None
        for row in rows:
            self.append(row["person_id"], np.frombuffer(row["embedding"], dtype="<f4"))

    def append(self, person_id, embedding):
        if self.vectors is None or self.count == len(self.vectors):
            capacity = max(64, self.count * 2)
            vectors = np.empty((capacity, embedding.size), dtype=np.float32)
            people = np.empty(capacity, dtype=np.int64)
            if self.count:
                vectors[:self.count] = self.vectors[:self.count]
                people[:self.count] = self.people[:self.count]
            self.vectors, self.people = vectors, people
        self.vectors[self.count] = embedding
        self.people[self.count] = person_id
        self.count += 1

    def match(self, embedding):
        if self.count == 0:
            return None
        scores = np.einsum("ij,j->i", self.vectors[:self.count], embedding)
        best = int(np.argmax(scores))
        score = float(scores[best])
        if score < _MATCH_THRESHOLD:
            return None
        person_id = self.people[best]
        runner_up = float(np.max(scores, where=self.people[:self.count] != person_id,
                                 initial=-1.0))
        if score - runner_up < _MATCH_MARGIN:
            return None
        return int(person_id), score


class Catalog:
    """One connection to a catalog bound to a single photo collection."""

    def __init__(self, db_path: Path):
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(db_path, timeout=_DB_TIMEOUT_SECONDS)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys = ON")
            self._initialize()
        except BaseException:
            self._db.close()
            raise
        self._index = None
        self._index_version = None

    def _initialize(self):
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version == _SCHEMA_VERSION:
            return
        if version == 0:
            self._enable_wal()
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version == _SCHEMA_VERSION:
                return
            if version not in (0, 1, 2, 3):
                raise ValueError(f"Unsupported catalog schema version {version}")
            schema = "".join((_SCHEMA, _GUIDED_SCHEMA, _REGROUP_SCHEMA, _PHOTO_REVIEW_SCHEMA)[version:])
            # Execute the schema inside this transaction. executescript would
            # commit before applying it and drop the version check's write lock.
            for statement in schema.split(";"):
                if statement.strip():
                    self._db.execute(statement)
            self._db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def _enable_wal(self):
        deadline = monotonic() + _DB_TIMEOUT_SECONDS
        while True:
            try:
                self._db.execute("PRAGMA journal_mode = WAL").fetchone()
                return
            except sqlite3.OperationalError as error:
                # Switching journal modes can return busy without using the
                # connection's timeout when another connection is opening it.
                code = error.sqlite_errorcode & 0xff
                if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or monotonic() >= deadline:
                    raise
                sleep(0.025)

    def close(self):
        self._db.close()

    @contextmanager
    def _write(self):
        if self._db.in_transaction:
            raise RuntimeError("Cannot edit the catalog during a read snapshot")
        try:
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")
                yield
        except BaseException:
            self._index = None
            raise

    @contextmanager
    def snapshot(self):
        """Keep several catalog reads on one coherent database snapshot."""
        if self._db.in_transaction:
            yield self
        else:
            with self._db:
                self._db.execute("BEGIN")
                yield self

    @property
    def root(self) -> Path | None:
        row = self._db.execute("SELECT value FROM settings WHERE key = 'root'").fetchone()
        return Path(row["value"]) if row is not None else None

    def bind_root(self, root: Path):
        root = Path(root).resolve(strict=True)
        if not root.is_dir():
            raise ValueError(f"Photo collection must be a directory: {root}")
        with self._write():
            current = self.root
            if current is None:
                self._db.execute("INSERT INTO settings VALUES ('root', ?)", (str(root),))
            elif current != root:
                raise ValueError(f"This catalog already uses {current}")

    def unchanged(self, relpath: str, size: int, mtime_ns: int) -> bool:
        return self._db.execute(
            """SELECT 1 FROM photos
            WHERE relpath = ? AND size = ? AND mtime_ns = ? AND present = 1""",
            (relpath, size, mtime_ns),
        ).fetchone() is not None

    def _examples(self):
        # data_version detects review edits made through another connection.
        version = self._db.execute("PRAGMA data_version").fetchone()[0]
        if self._index is None or self._index_version != version:
            rows = self._db.execute(
                """
                SELECT person_id, embedding FROM visible_faces
                WHERE manual = 0 AND guided_provisional = 0 AND (anchor = 1 OR reviewed = 1
                   OR id IN (
                        SELECT MIN(id) FROM visible_faces
                        WHERE manual = 0 AND guided_provisional = 0
                        GROUP BY person_id HAVING MAX(anchor OR reviewed) = 0
                   ))
                ORDER BY id
                """
            )
            self._index = _MatchIndex(rows)
            self._index_version = version
        return self._index

    @staticmethod
    def _prepare_detections(detections):
        prepared = []
        for embedding, thumbnail, *locations in detections:
            vector = np.asarray(embedding, dtype="<f4")
            if vector.ndim != 1 or not vector.size or not np.isfinite(vector).all():
                raise ValueError("Face embeddings must be finite one-dimensional vectors")
            norm = float(np.linalg.norm(vector))
            if not np.isfinite(norm) or norm <= 0:
                raise ValueError("Face embeddings must have a finite nonzero length")
            if len(locations) > 1:
                raise ValueError("A detected face accepts one bounding box")
            bbox = None
            if locations and locations[0] is not None:
                coordinates = tuple(float(value) for value in locations[0])
                if len(coordinates) != 4 or not all(0 <= value <= 1 for value in coordinates):
                    raise ValueError("Face bounds must have four normalized coordinates")
                bbox = json.dumps(coordinates)
            prepared.append(((vector / norm).astype("<f4", copy=False), bytes(thumbnail), bbox))
        return prepared

    def _check_embedding_size(self, prepared):
        if not prepared:
            return
        dimension = prepared[0][0].size
        if any(vector.size != dimension for vector, _, _ in prepared):
            raise ValueError("Inconsistent face embedding dimensions in this photo")
        row = self._db.execute(
            "SELECT value FROM settings WHERE key = 'embedding_size'"
        ).fetchone()
        if row is None:
            self._db.execute(
                "INSERT INTO settings VALUES ('embedding_size', ?)", (str(dimension),)
            )
        elif int(row["value"]) != dimension:
            raise ValueError("Face embedding dimensions differ from the existing catalog")

    @staticmethod
    def _restore_faces(previous, prepared):
        """Keep face IDs and review decisions when a photo is scanned again."""
        if not previous or not prepared:
            return {}
        old_vectors = np.stack([np.frombuffer(row["embedding"], dtype="<f4")
                                for row in previous])
        new_vectors = np.stack([vector for vector, _, _ in prepared])
        similarities = new_vectors @ old_vectors.T
        restored = {}
        for new_index, scores in enumerate(similarities):
            old_index = int(np.argmax(scores))
            score = float(scores[old_index])
            other_old = float(np.max(scores, where=np.arange(len(previous)) != old_index,
                                     initial=-1.0))
            other_new = float(np.max(similarities[:, old_index],
                                     where=np.arange(len(prepared)) != new_index,
                                     initial=-1.0))
            if (score >= _RESCAN_THRESHOLD and score - other_old >= _RESCAN_MARGIN
                    and score - other_new >= _RESCAN_MARGIN):
                restored[new_index] = previous[old_index]
        return restored

    def save_photo(
        self,
        relpath: str,
        size: int,
        mtime_ns: int,
        detections: Iterable[
            tuple[np.ndarray, bytes]
            | tuple[np.ndarray, bytes, tuple[float, float, float, float] | None]
        ],
    ):
        relpath = self._relative_path(relpath)
        prepared = self._prepare_detections(detections)
        new_examples = []
        with self._write():
            if self.root is None:
                raise ValueError("Select a photo collection before scanning")
            photo = self._db.execute(
                "SELECT id, size, mtime_ns, present FROM photos WHERE relpath = ?",
                (relpath,),
            ).fetchone()
            if photo is not None and (photo["size"], photo["mtime_ns"]) == (size, mtime_ns):
                if not photo["present"]:
                    self._db.execute("UPDATE photos SET present = 1 WHERE id = ?", (photo["id"],))
                    self._index = None
                return
            self._check_embedding_size(prepared)
            if photo is None:
                photo_id = self._db.execute(
                    "INSERT INTO photos(relpath, size, mtime_ns) VALUES (?, ?, ?)",
                    (relpath, size, mtime_ns),
                ).lastrowid
                restored = {}
            else:
                photo_id = photo["id"]
                previous = self._db.execute(
                    """SELECT id, person_id, embedding, ignored FROM faces
                    WHERE photo_id = ? AND active = 1 AND manual = 0""",
                    (photo_id,),
                ).fetchall()
                restored = self._restore_faces(previous, prepared)
                self._db.execute(
                    "UPDATE photos SET size = ?, mtime_ns = ?, present = 1, checked = 0 WHERE id = ?",
                    (size, mtime_ns, photo_id),
                )
                self._db.execute("UPDATE faces SET active = 0 WHERE photo_id = ? AND manual = 0",
                                 (photo_id,))
                for index, row in restored.items():
                    vector, thumbnail, bbox = prepared[index]
                    self._db.execute(
                        """UPDATE faces SET active = 1, embedding = ?, thumbnail = ?, bbox = ?
                        WHERE id = ?""",
                        (vector.tobytes(), thumbnail, bbox, row["id"]),
                    )
                self._index = None

            used_people = {row["person_id"] for row in restored.values() if not row["ignored"]}
            used_people.update(row["person_id"] for row in self._db.execute(
                "SELECT person_id FROM visible_faces WHERE photo_id = ? AND manual = 1",
                (photo_id,),
            ))
            matches = {}
            if len(restored) < len(prepared):
                examples = self._examples()
                for index, (vector, _, _) in enumerate(prepared):
                    if index not in restored:
                        matches[index] = examples.match(vector)
            # If two faces choose the same group, give it to the stronger match.
            new_faces = sorted(matches, key=lambda index: -matches[index][1]
                               if matches[index] is not None else 0)
            for index in new_faces:
                vector, thumbnail, bbox = prepared[index]
                match = matches[index]
                anchor = match is None or match[0] in used_people
                if anchor:
                    person_id = self._db.execute("INSERT INTO people DEFAULT VALUES").lastrowid
                    new_examples.append((person_id, vector))
                else:
                    person_id = match[0]
                used_people.add(person_id)
                self._db.execute(
                    """INSERT INTO faces(photo_id, person_id, embedding, thumbnail, bbox, anchor)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (photo_id, person_id, vector.tobytes(), thumbnail, bbox, anchor),
                )
        if self._index is not None:
            for person_id, vector in new_examples:
                self._index.append(person_id, vector)

    def finish_scan(self, seen: set[str]):
        with self._write():
            missing = [row["id"] for row in self._db.execute(
                "SELECT id, relpath FROM photos WHERE present = 1"
            ) if row["relpath"] not in seen]
            self._db.executemany("UPDATE photos SET present = 0 WHERE id = ?",
                                 ((photo_id,) for photo_id in missing))
        if missing:
            self._index = None

    def summary(self) -> dict:
        row = self._db.execute(
            f"""
            WITH reviews AS ({_PHOTO_REVIEW_SELECT} GROUP BY photos.id)
            SELECT
                (SELECT COUNT(*) FROM reviews) AS photos,
                COUNT(CASE WHEN manual = 0 THEN 1 END) AS faces,
                COUNT(DISTINCT person_id) AS people,
                COUNT(DISTINCT CASE WHEN people.name = '' THEN person_id END) AS unnamed,
                (SELECT COUNT(*) FROM reviews WHERE detected = 0) AS no_face_photos,
                (SELECT COUNT(*) FROM reviews WHERE pending > 0 OR (detected = 0 AND checked = 0))
                    AS unreviewed_photos,
                EXISTS (SELECT 1 FROM merges WHERE undone = 0) AS can_undo
            FROM visible_faces JOIN people ON people.id = visible_faces.person_id
            """
        ).fetchone()
        result = dict(row)
        result["can_undo"] = bool(result["can_undo"])
        return result

    @staticmethod
    def _person_data(row):
        result = dict(row)
        result["reviewed"] = result["face_count"] == result["reviewed_face_count"]
        return result

    def people(self) -> list[dict]:
        rows = self._db.execute(f"{_PERSON_SELECT} GROUP BY people.id {_PERSON_ORDER}")
        return [self._person_data(row) for row in rows]

    def _person_row(self, person_id):
        row = self._db.execute(f"{_PERSON_SELECT} WHERE people.id = ? GROUP BY people.id",
                               (person_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown person {person_id}")
        return row

    def person(self, person_id: int) -> dict:
        with self.snapshot():
            result = self._person_data(self._person_row(person_id))
            result["faces"] = []
            for row in self._db.execute(
                """SELECT id, photo_id, relpath, reviewed, manual, bbox FROM visible_faces
                WHERE person_id = ? ORDER BY relpath COLLATE NOCASE, id""",
                (person_id,),
            ):
                face = dict(row)
                face["reviewed"] = bool(face["reviewed"])
                face["manual"] = bool(face["manual"])
                face["bbox"] = json.loads(face["bbox"]) if face["bbox"] is not None else None
                result["faces"].append(face)
        return result

    @staticmethod
    def _normalized_name(name):
        return " ".join(unicodedata.normalize("NFKC", name).casefold().split())

    def matches(self, person_id: int) -> list[dict]:
        """Find likely groups for review using the catalog's stored embeddings."""
        with self.snapshot():
            target = self._person_row(person_id)
            return self._matches(target)

    def _matches(self, target, candidate_ids=None):
        target_faces = self._db.execute(
            """SELECT id, photo_id, embedding, anchor, reviewed, guided_provisional, manual
            FROM visible_faces WHERE person_id = ? ORDER BY id""",
            (target["id"],),
        ).fetchall()
        trusted = [face for face in target_faces if not face["guided_provisional"] and not face["manual"]]
        if not trusted:
            return []
        examples = [face for face in trusted if face["anchor"] or face["reviewed"]] or trusted[:1]
        reference_vectors = np.stack([
            np.frombuffer(face["embedding"], dtype="<f4") for face in examples
        ])
        target_photos = {face["photo_id"] for face in target_faces}
        target_name = self._normalized_name(target["name"])
        rejected_groups = {row["person_id"] for row in self._db.execute(
            """SELECT DISTINCT faces.person_id FROM guided_decisions
            JOIN faces ON faces.id = guided_decisions.face_id
            WHERE guided_decisions.person_id = ? AND answer = 'no' AND undone = 0
                AND active = 1 AND ignored = 0""",
            (target["id"],),
        )}

        rows = self._db.execute(
            """SELECT visible_faces.id, person_id, photo_id, embedding, name
            FROM visible_faces JOIN people ON people.id = person_id
            WHERE person_id != ? AND manual = 0 ORDER BY person_id, visible_faces.id""",
            (target["id"],),
        )
        ranked = []
        for candidate_id, group in groupby(rows, key=lambda row: row["person_id"]):
            if (candidate_id in rejected_groups
                    or (candidate_ids is not None and candidate_id not in candidate_ids)):
                continue
            faces = list(group)
            name = faces[0]["name"]
            normalized_name = self._normalized_name(name)
            if normalized_name and normalized_name != target_name:
                continue
            photo_ids = {face["photo_id"] for face in faces}
            if target_photos & photo_ids:
                continue

            vectors = np.stack([np.frombuffer(face["embedding"], dtype="<f4") for face in faces])
            similarities = vectors @ reference_vectors.T
            closest = np.argmax(similarities, axis=1)
            scores = similarities[np.arange(len(faces)), closest]
            average = float(np.mean(scores))
            # A single close hit cannot carry a mostly dissimilar group.
            if (average < _REVIEW_GROUP_THRESHOLD
                    or np.count_nonzero(scores >= _REVIEW_FACE_THRESHOLD) * 2 <= len(faces)):
                continue
            order = np.argsort(-scores, kind="stable")
            ranked.append((average, {
                "id": candidate_id,
                "name": name,
                "close": average >= _REVIEW_CLOSE_THRESHOLD,
                "reference_id": examples[closest[order[0]]]["id"],
                "face_ids": [faces[index]["id"] for index in order],
                "face_photo_ids": [faces[index]["photo_id"] for index in order],
                "photo_ids": sorted(photo_ids),
            }))

        ranked.sort(key=lambda match: (-match[0], match[1]["id"]))
        return [match for _, match in ranked]

    def _manual_photo_assignments(self):
        return [(row["person_id"], row["photo_id"]) for row in self._db.execute(
            "SELECT person_id, photo_id FROM visible_faces WHERE manual = 1"
        )]

    def _regroup_plan(self, faces, manual_assignments):
        exclusions = self._db.execute(
            """SELECT face_id, person_id FROM regroup_exclusions
            UNION
            SELECT face_id, person_id FROM guided_decisions WHERE answer = 'no' AND undone = 0"""
        )
        return build_plan(faces, exclusions, occupied_tags=manual_assignments)

    def _regroup_faces(self):
        return self._db.execute(
            """SELECT visible_faces.id, person_id, photo_id, embedding, name, reviewed, anchor,
                      CASE WHEN merges.regroup_batch_id IS NULL THEN visible_faces.assigned_merge_id END
                          AS assigned_merge_id
            FROM visible_faces JOIN people ON people.id = person_id
            LEFT JOIN merges ON merges.id = visible_faces.assigned_merge_id
            WHERE manual = 0
            ORDER BY visible_faces.id"""
        ).fetchall()

    def regroup_preview(self) -> dict:
        """Plan moves from confirmed examples using one read-only snapshot."""
        with self.snapshot():
            plan = self._regroup_plan(self._regroup_faces(), self._manual_photo_assignments())
            last = self._last_merge()
            return {**plan, "undo_available": last is not None and last["regroup_batch_id"] is not None}

    def regroup_apply(self, token: str, excluded_face_ids: list[int] | None = None) -> dict:
        """Commit the selected subset if the plan and destination photos still match."""
        if excluded_face_ids is None:
            excluded_face_ids = []
        if (not isinstance(excluded_face_ids, (list, tuple))
                or any(type(face_id) is not int or face_id <= 0 for face_id in excluded_face_ids)
                or len(set(excluded_face_ids)) != len(excluded_face_ids)):
            raise ValueError("Exclude each face from the regroup preview at most once.")
        excluded = set(excluded_face_ids)
        with self._write():
            faces = self._regroup_faces()
            manual_assignments = self._manual_photo_assignments()
            plan = self._regroup_plan(faces, manual_assignments)
            if not isinstance(token, str) or token != plan["token"]:
                raise ValueError("The regroup preview changed. Refresh and review the moves again.")
            if not excluded.issubset(move["face_id"] for move in plan["moves"]):
                raise ValueError("Exclude only faces shown in the regroup preview.")
            moves = [move for move in plan["moves"] if move["face_id"] not in excluded]
            if not moves:
                raise ValueError("Include at least one face to regroup.")
            moving_ids = {move["face_id"] for move in moves}
            occupied = set(manual_assignments)
            occupied.update((face["person_id"], face["photo_id"])
                            for face in faces if face["id"] not in moving_ids)
            pairs = {}
            for move in moves:
                destination = (move["person_id"], move["photo_id"])
                if destination in occupied:
                    raise ValueError(
                        "A destination group already has a kept face from the same photo. "
                        "Change the selection so each group gets only one face from that photo."
                    )
                occupied.add(destination)
                pairs.setdefault((move["person_id"], move["source_id"]), []).append(move["face_id"])
            self._apply_regroup_pairs(pairs)
        self._index = None
        return {"moved": len(moves)}

    def _apply_regroup_pairs(self, pairs):
        batch_id = None
        for (keep_id, other_id), face_ids in pairs.items():
            merge_id = self._merge(keep_id, other_id, face_ids, adopt_name=False)
            if batch_id is None:
                batch_id = merge_id
            self._db.execute("UPDATE merges SET regroup_batch_id = ? WHERE id = ?",
                             (batch_id, merge_id))
            self._db.execute(
                """UPDATE merge_members SET
                    previous_anchor = (SELECT anchor FROM faces WHERE id = face_id),
                    previous_provisional = (SELECT guided_provisional FROM faces WHERE id = face_id)
                WHERE merge_id = ?""",
                (merge_id,),
            )
            self._db.execute(
                "UPDATE faces SET anchor = 0, guided_provisional = 1 WHERE assigned_merge_id = ?",
                (merge_id,),
            )

    def _guided_card(self, preferred_face):
        faces = self._db.execute(
            """SELECT visible_faces.id, person_id, photo_id, embedding, name,
                      reviewed, anchor, guided_provisional
            FROM visible_faces JOIN people ON people.id = person_id
            WHERE manual = 0
            ORDER BY visible_faces.id"""
        ).fetchall()
        rejections = self._db.execute(
            """SELECT face_id, person_id FROM guided_decisions
            WHERE answer = 'no' AND undone = 0"""
        )
        return next_card(faces, rejections, preferred_face_id=preferred_face,
                         occupied_tags=self._manual_photo_assignments())

    def _last_guided_decision(self):
        return self._db.execute(
            "SELECT * FROM guided_decisions WHERE undone = 0 ORDER BY id DESC LIMIT 1"
        ).fetchone()

    def guided_next(self, preferred_face: int | None = None) -> dict:
        with self.snapshot():
            last = self._last_guided_decision()
            if preferred_face is None:
                rejection = self._db.execute(
                    """SELECT face_id FROM guided_decisions
                    WHERE answer = 'no' AND undone = 0 ORDER BY id DESC LIMIT 1"""
                ).fetchone()
                if rejection is not None:
                    preferred_face = rejection["face_id"]
            candidate = self._guided_card(preferred_face)
            card = None
            if candidate is not None:
                card = {
                    "face_id": candidate["face_id"],
                    "photo_id": candidate["photo_id"],
                    "person_id": candidate["person_id"],
                    "source_id": candidate["source_id"],
                    "name": candidate["person_name"],
                    "reference_id": candidate["reference_face_id"],
                    "extra_count": candidate["extra_count"],
                    "token": candidate["token"],
                }
            return {"card": card, "last_decision_id": last["id"] if last is not None else None}

    def guided_decide(self, face_id: int, person_id: int, source_id: int,
                      token: str, answer: str) -> dict:
        if answer not in ("yes", "no"):
            raise ValueError("Choose yes or no for this face")
        with self._write():
            card = self._guided_card(face_id)
            if (card is None or card["face_id"] != face_id or card["person_id"] != person_id
                    or card["source_id"] != source_id or card["token"] != token):
                raise ValueError("The guided suggestion changed. Refresh and review it again.")
            decision_id = self._db.execute(
                """INSERT INTO guided_decisions(face_id, person_id, source_id, answer)
                VALUES (?, ?, ?, ?)""",
                (face_id, person_id, source_id, answer),
            ).lastrowid
            linked = 0
            if answer == "yes":
                extra_faces = card["extra_face_ids"]
                self._apply_guided_link(decision_id, person_id, face_id, extra_faces)
                linked = len(extra_faces)
            response = self.guided_next(preferred_face=face_id if answer == "no" else None)
        self._index = None
        return {"linked": linked, **response}

    def _apply_guided_link(self, decision_id, person_id, face_id, extra_faces):
        self._db.executemany(
            """INSERT INTO guided_members(decision_id, face_id, previous_person_id,
                previous_reviewed, previous_anchor, previous_provisional, previous_merge_id)
            SELECT ?, id, person_id, reviewed, anchor, guided_provisional, assigned_merge_id
            FROM visible_faces WHERE id = ?""",
            ((decision_id, member_id) for member_id in (face_id, *extra_faces)),
        )
        self._db.execute(
            """UPDATE faces SET person_id = ?, assigned_merge_id = NULL, anchor = 0,
                reviewed = (id = ?), guided_provisional = (id != ?)
            WHERE id IN (SELECT face_id FROM guided_members WHERE decision_id = ?)""",
            (person_id, face_id, face_id, decision_id),
        )

    def guided_undo(self, decision_id: int) -> dict:
        with self._write():
            decision = self._last_guided_decision()
            if decision is None or decision["id"] != decision_id:
                raise ValueError("The latest guided decision changed. Refresh and try again.")
            if decision["answer"] == "yes":
                self._undo_guided_link(decision)
            self._db.execute("UPDATE guided_decisions SET undone = 1 WHERE id = ?", (decision_id,))
            response = self.guided_next(preferred_face=decision["face_id"])
        self._index = None
        return response

    def _undo_guided_link(self, decision):
        members = self._db.execute(
            """SELECT guided_members.*, faces.person_id, faces.reviewed, faces.anchor,
                      faces.guided_provisional, faces.assigned_merge_id, merges.undone,
                      EXISTS (
                          SELECT 1 FROM faces AS tag
                          WHERE tag.photo_id = faces.photo_id AND tag.active = 1 AND tag.manual = 1
                              AND tag.person_id = guided_members.previous_person_id
                              AND faces.active = 1 AND faces.ignored = 0
                      ) AS tag_conflict
            FROM guided_members JOIN faces ON faces.id = guided_members.face_id
            LEFT JOIN merges ON merges.id = previous_merge_id
            WHERE decision_id = ?""",
            (decision["id"],),
        ).fetchall()
        if any(member["tag_conflict"] for member in members):
            raise ValueError(_UNDO_TAG_CONFLICT)
        for member in members:
            confirmed = member["face_id"] == decision["face_id"]
            if (member["person_id"] != decision["person_id"] or member["assigned_merge_id"] is not None
                    or member["reviewed"] != confirmed or member["anchor"] != 0
                    or member["guided_provisional"] != (not confirmed) or member["undone"]):
                raise ValueError("A linked face was edited after the guided decision. Those edits were kept.")
        self._db.executemany(
            """UPDATE faces SET person_id = ?, reviewed = ?, anchor = ?, guided_provisional = ?,
                assigned_merge_id = ? WHERE id = ?""",
            ((member["previous_person_id"], member["previous_reviewed"], member["previous_anchor"],
              member["previous_provisional"], member["previous_merge_id"], member["face_id"])
             for member in members),
        )

    @staticmethod
    def _photo_review_data(row):
        result = dict(row)
        result["checked"] = bool(result["checked"])
        return result

    def _photo_review_row(self, photo_id):
        row = self._db.execute(
            f"{_PHOTO_REVIEW_SELECT} AND photos.id = ? GROUP BY photos.id",
            (photo_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown photo {photo_id}")
        return row

    def photo_reviews(self) -> list[dict]:
        rows = self._db.execute(
            f"{_PHOTO_REVIEW_SELECT} GROUP BY photos.id ORDER BY photos.relpath COLLATE NOCASE, photos.id"
        )
        return [self._photo_review_data(row) for row in rows]

    def photo_review(self, photo_id: int) -> dict:
        with self.snapshot():
            result = self._photo_review_data(self._photo_review_row(photo_id))
            result["faces"] = []
            for row in self._db.execute(
                """SELECT faces.id, faces.person_id, people.name, faces.reviewed, faces.ignored,
                          faces.manual
                FROM faces JOIN people ON people.id = faces.person_id
                WHERE photo_id = ? AND active = 1 ORDER BY faces.manual, faces.id""",
                (photo_id,),
            ):
                face = dict(row)
                for flag in ("reviewed", "ignored", "manual"):
                    face[flag] = bool(face[flag])
                result["faces"].append(face)
            return result

    def _active_photo_face(self, face_id):
        row = self._db.execute(
            """SELECT faces.photo_id, faces.person_id, faces.ignored, faces.manual, faces.thumbnail
            FROM faces JOIN photos ON photos.id = faces.photo_id
            WHERE faces.id = ? AND faces.active = 1 AND photos.present = 1""",
            (face_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown face {face_id}")
        return row

    def set_face_ignored(self, face_id: int, ignored: bool):
        if type(ignored) is not bool:
            raise ValueError("Choose whether to ignore this detection.")
        with self._write():
            face = self._active_photo_face(face_id)
            if face["manual"]:
                raise ValueError("Remove a manual photo tag from photo review.")
            if not ignored and face["ignored"] and self._db.execute(
                """SELECT 1 FROM visible_faces
                WHERE photo_id = ? AND person_id = ? AND manual = 1 LIMIT 1""",
                (face["photo_id"], face["person_id"]),
            ).fetchone() is not None:
                raise ValueError("Remove this person's manual tag from the photo before restoring the detection.")
            self._db.execute("UPDATE faces SET ignored = ? WHERE id = ?", (ignored, face_id))
        self._index = None

    def confirm_face(self, face_id: int, person_id: int | None = None):
        with self._write():
            face = self._active_photo_face(face_id)
            if person_id is not None and face["person_id"] != person_id:
                raise ValueError("This face changed groups. Refresh and review it again.")
            if face["ignored"] or face["manual"]:
                raise ValueError("Choose an active face detection to confirm.")
            self._db.execute(
                "UPDATE faces SET reviewed = 1, guided_provisional = 0 WHERE id = ?", (face_id,)
            )
        self._index = None

    def tag_photo(self, photo_id: int, person_id: int | None, name: str | None,
                  thumbnail: bytes) -> dict:
        if not isinstance(thumbnail, (bytes, bytearray)) or not thumbnail:
            raise ValueError("The photo tag requires a thumbnail.")
        with self._write():
            self._photo_review_row(photo_id)
            if person_id is None:
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("Enter a name for the new person.")
                current_names = self._db.execute(
                    """SELECT DISTINCT people.name FROM visible_faces
                    JOIN people ON people.id = person_id WHERE photo_id = ?""",
                    (photo_id,),
                )
                normalized = self._normalized_name(name)
                if any(self._normalized_name(row["name"]) == normalized for row in current_names):
                    raise ValueError("A person with that name is already associated with this photo.")
                person_id = self._db.execute(
                    "INSERT INTO people(name) VALUES (?)", (name.strip(),)
                ).lastrowid
            else:
                self._person_row(person_id)
                if self._db.execute(
                    "SELECT 1 FROM visible_faces WHERE photo_id = ? AND person_id = ? LIMIT 1",
                    (photo_id, person_id),
                ).fetchone() is not None:
                    raise ValueError("This person is already associated with the photo.")
            face_id = self._db.execute(
                """INSERT INTO faces(photo_id, person_id, embedding, thumbnail, reviewed, manual)
                VALUES (?, ?, ?, ?, 1, 1)""",
                (photo_id, person_id, b"", bytes(thumbnail)),
            ).lastrowid
        return {"face_id": face_id, "person_id": person_id}

    def remove_photo_tag(self, face_id: int):
        with self._write():
            face = self._active_photo_face(face_id)
            if not face["manual"]:
                raise ValueError("A detected face can be ignored from photo review.")
            self._db.execute(
                "UPDATE faces SET active = 0, assigned_merge_id = NULL WHERE id = ?", (face_id,)
            )

    def set_photo_checked(self, photo_id: int, checked: bool):
        if type(checked) is not bool:
            raise ValueError("Choose whether this photo has been checked.")
        with self._write():
            photo = self._photo_review_row(photo_id)
            if photo["detected"]:
                raise ValueError("Review the detected faces in this photo individually.")
            self._db.execute("UPDATE photos SET checked = ? WHERE id = ?", (checked, photo_id))

    def thumbnail(self, face_id: int) -> bytes:
        return self._active_photo_face(face_id)["thumbnail"]

    @staticmethod
    def _relative_path(relpath: str) -> str:
        path = PurePosixPath(relpath)
        if (path.is_absolute() or not path.parts or ".." in path.parts
                or "\\" in relpath or ":" in relpath or "\x00" in relpath):
            raise ValueError("Photo paths must be relative to the collection")
        return path.as_posix()

    def photo_path(self, photo_id: int) -> Path:
        row = self._db.execute("SELECT relpath FROM photos WHERE id = ? AND present = 1",
                               (photo_id,)).fetchone()
        root = self.root
        if row is None or root is None:
            raise KeyError(f"Unknown photo {photo_id}")
        path = (root / self._relative_path(row["relpath"])).resolve()
        if not path.is_relative_to(root):
            raise ValueError("Photo is outside the collection")
        return path

    def rename(self, person_id: int, name: str):
        if not isinstance(name, str):
            raise ValueError("Person name must be text")
        with self._write():
            self._person_row(person_id)
            self._db.execute(
                "UPDATE people SET name = ?, name_revision = name_revision + 1 WHERE id = ?",
                (name.strip(), person_id),
            )

    def confirm(self, person_id: int):
        with self._write():
            self._person_row(person_id)
            self._db.execute(
                """UPDATE faces SET reviewed = 1, guided_provisional = 0
                WHERE person_id = ? AND reviewed = 0 AND ignored = 0 AND manual = 0
                AND active = 1 AND photo_id IN (SELECT id FROM photos WHERE present = 1)""",
                (person_id,),
            )
        self._index = None

    def merge(self, keep_id: int, other_id: int):
        if keep_id == other_id:
            raise ValueError("Choose two different people to merge")
        with self._write():
            self._merge(keep_id, other_id)
        self._index = None

    def merge_matches(self, keep_id: int, groups: Iterable[dict]):
        """Recheck the reviewed selections and commit them as one transaction."""
        self._merge_matches(keep_id, groups)

    def merge_suggested_faces(self, keep_id: int, tier: str, groups: Iterable[dict]):
        """Commit only included faces from the reviewed suggestion tier."""
        if tier not in ("close", "weak"):
            raise ValueError("Choose the close or weak suggestion tier")
        self._merge_matches(keep_id, groups, tier=tier)

    @staticmethod
    def _selected_face_ids(face_ids):
        if (not isinstance(face_ids, (list, tuple)) or not face_ids
                or any(type(face_id) is not int or face_id <= 0 for face_id in face_ids)
                or len(set(face_ids)) != len(face_ids)):
            raise ValueError("Select one or more distinct face IDs")
        return set(face_ids)

    def _merge_matches(self, keep_id, groups, *, tier=None):
        if not isinstance(groups, Iterable):
            raise ValueError("Select groups with their reviewed face IDs")
        requested = {}
        for group in groups:
            if not isinstance(group, dict):
                raise ValueError("Select groups with their reviewed face IDs")
            person_id, face_ids = group.get("id"), group.get("face_ids")
            if (type(person_id) is not int or person_id <= 0 or person_id == keep_id
                    or person_id in requested):
                raise ValueError("Select distinct groups to merge")
            seen_faces = self._selected_face_ids(face_ids)
            included_faces = None
            if tier is not None:
                included_faces = self._selected_face_ids(group.get("included_face_ids"))
                if not included_faces <= seen_faces:
                    raise ValueError("Include only faces shown in the suggested group")
            requested[person_id] = seen_faces, included_faces
        if not requested:
            raise ValueError("Select at least one group to merge")

        with self._write():
            target = self._person_row(keep_id)
            suggestions = {match["id"]: match for match in self._matches(target, requested)}
            photo_ids = set()
            for person_id, (seen_faces, included_faces) in requested.items():
                match = suggestions.get(person_id)
                if (match is None or set(match["face_ids"]) != seen_faces
                        or (tier is not None and match["close"] != (tier == "close"))):
                    raise ValueError("The suggested groups changed. Refresh and review them again.")
                included_photos = match["photo_ids"]
                if included_faces is not None:
                    included_photos = [
                        photo_id for face_id, photo_id
                        in zip(match["face_ids"], match["face_photo_ids"], strict=True)
                        if face_id in included_faces
                    ]
                if (len(set(included_photos)) != len(included_photos)
                        or photo_ids.intersection(included_photos)):
                    raise ValueError("Selected groups include faces from the same photo.")
                photo_ids.update(included_photos)
            for person_id, (_, included_faces) in requested.items():
                self._merge(keep_id, person_id, included_faces, recognition_only=True)
        self._index = None

    def _merge(self, keep_id, other_id, face_ids=None, *, adopt_name=True, recognition_only=False):
        adopted_revision = None
        if adopt_name:
            keep = self._person_row(keep_id)
            other = self._person_row(other_id)
            if not keep["name"] and other["name"]:
                adopted_revision = self._db.execute(
                    "SELECT name_revision + 1 FROM people WHERE id = ?", (keep_id,),
                ).fetchone()[0]
                self._db.execute("UPDATE people SET name = ?, name_revision = ? WHERE id = ?",
                                 (other["name"], adopted_revision, keep_id))
        merge_id = self._db.execute(
            "INSERT INTO merges(keep_id, other_id, adopted_name_revision) VALUES (?, ?, ?)",
            (keep_id, other_id, adopted_revision),
        ).lastrowid
        if face_ids is None:
            self._db.execute(
                """INSERT INTO merge_members(merge_id, face_id, previous_merge_id)
                SELECT ?, id, assigned_merge_id FROM faces WHERE person_id = ?
                    AND (manual = 0 OR active = 1)
                    AND (NOT ? OR (manual = 0 AND ignored = 0))""",
                (merge_id, other_id, recognition_only),
            )
        else:
            self._db.executemany(
                """INSERT INTO merge_members(merge_id, face_id, previous_merge_id)
                SELECT ?, id, assigned_merge_id FROM visible_faces WHERE person_id = ? AND id = ?""",
                ((merge_id, other_id, face_id) for face_id in face_ids),
            )
        self._db.execute(
            """UPDATE faces SET person_id = ?, assigned_merge_id = ?
            WHERE id IN (SELECT face_id FROM merge_members WHERE merge_id = ?)""",
            (keep_id, merge_id, merge_id),
        )
        return merge_id

    def _last_merge(self):
        return self._db.execute(
            "SELECT * FROM merges WHERE undone = 0 ORDER BY id DESC LIMIT 1"
        ).fetchone()

    def undo_merge(self) -> int:
        with self._write():
            merge = self._last_merge()
            if merge is None:
                raise ValueError("There are no merges to undo")
            if merge["regroup_batch_id"] is None:
                self._undo_merge(merge)
            else:
                self._undo_regroup_batch(merge["regroup_batch_id"])
        self._index = None
        return merge["keep_id"]

    def _undo_merge(self, merge):
        guided_dependency = self._db.execute(
            """SELECT 1 FROM guided_members
            JOIN guided_decisions ON guided_decisions.id = decision_id
            WHERE previous_merge_id = ? AND undone = 0 LIMIT 1""",
            (merge["id"],),
        ).fetchone()
        if guided_dependency is not None:
            raise ValueError("Undo the related guided decision before undoing this merge.")
        tag_conflict = self._db.execute(
            """SELECT 1 FROM faces AS moved
            JOIN faces AS existing ON existing.photo_id = moved.photo_id AND existing.person_id = ?
            WHERE moved.person_id = ? AND moved.assigned_merge_id = ?
                AND moved.active = 1 AND moved.ignored = 0
                AND existing.active = 1 AND existing.ignored = 0
                AND (moved.manual = 1 OR existing.manual = 1)
            LIMIT 1""",
            (merge["other_id"], merge["keep_id"], merge["id"]),
        ).fetchone()
        if tag_conflict is not None:
            raise ValueError(_UNDO_TAG_CONFLICT)
        self._db.execute(
            """
            UPDATE faces SET person_id = ?, assigned_merge_id = (
                SELECT previous_merge_id FROM merge_members
                WHERE merge_id = ? AND face_id = faces.id
            ) WHERE person_id = ? AND assigned_merge_id = ?
            """,
            (merge["other_id"], merge["id"], merge["keep_id"], merge["id"]),
        )
        revision = merge["adopted_name_revision"]
        if revision is not None:
            self._db.execute(
                "UPDATE people SET name = '', name_revision = ? WHERE id = ? AND name_revision = ?",
                (revision - 1, merge["keep_id"], revision),
            )
        self._db.execute("UPDATE merges SET undone = 1 WHERE id = ?", (merge["id"],))

    def _undo_regroup_batch(self, batch_id):
        members = self._db.execute(
            """SELECT merge_members.*, merges.keep_id, faces.person_id, faces.assigned_merge_id,
                      faces.reviewed, faces.anchor, faces.guided_provisional
            FROM merges JOIN merge_members ON merge_members.merge_id = merges.id
            JOIN faces ON faces.id = face_id WHERE regroup_batch_id = ? AND merges.undone = 0""",
            (batch_id,),
        ).fetchall()
        if any(member["person_id"] != member["keep_id"]
               or member["assigned_merge_id"] != member["merge_id"]
               or member["reviewed"] or member["anchor"] or not member["guided_provisional"]
               for member in members):
            raise ValueError("A regrouped face was edited after the run. Those edits were kept.")
        merges = self._db.execute(
            "SELECT * FROM merges WHERE regroup_batch_id = ? AND undone = 0 ORDER BY id DESC",
            (batch_id,),
        ).fetchall()
        for merge in merges:
            self._undo_merge(merge)
        self._db.executemany(
            "UPDATE faces SET anchor = ?, guided_provisional = ? WHERE id = ?",
            ((member["previous_anchor"], member["previous_provisional"], member["face_id"])
             for member in members),
        )

    def separate(self, face_id: int) -> int:
        with self._write():
            face = self._db.execute("SELECT manual FROM visible_faces WHERE id = ?",
                                    (face_id,)).fetchone()
            if face is None:
                raise KeyError(f"Unknown face {face_id}")
            if face["manual"]:
                raise ValueError("Remove a manual photo tag from photo review.")
            person_id = self._separate_face(face_id)
        self._index = None
        return person_id

    def separate_faces(self, person_id: int, face_ids: list[int]) -> dict:
        selected = self._selected_face_ids(face_ids)
        with self._write():
            current = {row["id"]: row["manual"] for row in self._db.execute(
                "SELECT id, manual FROM visible_faces WHERE person_id = ?", (person_id,)
            )}
            if not selected.issubset(current):
                raise ValueError("Some selected faces are no longer in this group. Refresh and select them again.")
            if any(current[face_id] for face_id in selected):
                raise ValueError("Remove manual photo tags from photo review.")
            for face_id in face_ids:
                self._separate_face(face_id)
        self._index = None
        return {"separated_count": len(selected), "source_remaining": len(current) - len(selected)}

    def _separate_face(self, face_id: int) -> int:
        self._db.execute(
            """INSERT OR IGNORE INTO regroup_exclusions(face_id, person_id)
            SELECT id, person_id FROM faces WHERE id = ?""",
            (face_id,),
        )
        person_id = self._db.execute("INSERT INTO people DEFAULT VALUES").lastrowid
        self._db.execute(
            """UPDATE faces SET person_id = ?, assigned_merge_id = NULL,
            anchor = 1, reviewed = 0, guided_provisional = 0 WHERE id = ?""",
            (person_id, face_id),
        )
        return person_id

    def report(self, kind: str) -> tuple[list[str], list[tuple]]:
        if kind == "people":
            headers = ["person_id", "name", "review_status", "face_count", "photo_count",
                       "reviewed_face_count", "photo_percentage"]
            with self.snapshot():
                photo_total = self._db.execute(
                    "SELECT COUNT(*) FROM photos WHERE present = 1"
                ).fetchone()[0]
                rows = [
                    (person["id"], person["name"], self._review_status(person["reviewed"]),
                     person["face_count"], person["photo_count"], person["reviewed_face_count"],
                     round(100 * person["photo_count"] / photo_total, 2))
                    for person in self.people()
                ]
            return headers, rows
        if kind == "appearances":
            headers = ["person_id", "name", "review_status", "photo_path", "face_count",
                       "reviewed_face_count"]
            rows = self._db.execute(
                f"""SELECT people.id, people.name, relpath, COUNT(*) AS face_count,
                    SUM(reviewed) AS reviewed_face_count
                    FROM people JOIN visible_faces ON visible_faces.person_id = people.id
                    GROUP BY people.id, photo_id
                    {_PERSON_ORDER}, relpath COLLATE NOCASE, relpath"""
            )
            return headers, [
                (row["id"], row["name"],
                 self._review_status(row["face_count"] == row["reviewed_face_count"]),
                 row["relpath"], row["face_count"], row["reviewed_face_count"])
                for row in rows
            ]
        raise ValueError(f"Unknown report: {kind}")

    @staticmethod
    def _review_status(reviewed):
        return "reviewed" if reviewed else "provisional"
