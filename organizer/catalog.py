"""Persistent photo, face, and identity catalog."""

from collections.abc import Iterable
from contextlib import contextmanager
import json
from pathlib import Path, PurePosixPath
import sqlite3

import numpy as np


# These conservative SFace cosine thresholds favor an extra provisional
# group over assigning a face to the wrong person.
_MATCH_THRESHOLD = 0.52
_MATCH_MARGIN = 0.08
_RESCAN_THRESHOLD = 0.80
_RESCAN_MARGIN = 0.05

_SCHEMA = """
BEGIN IMMEDIATE;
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
PRAGMA user_version = 1;
COMMIT;
"""

_PERSON_SELECT = """
    SELECT people.id, people.name,
        COUNT(visible_faces.id) AS face_count,
        COUNT(DISTINCT photo_id) AS photo_count,
        SUM(reviewed) AS reviewed_face_count,
        COALESCE(MIN(CASE WHEN reviewed = 1 THEN visible_faces.id END),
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
        self._db = sqlite3.connect(db_path, timeout=15)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys = ON")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                self._db.execute("PRAGMA journal_mode = WAL")
                self._db.executescript(_SCHEMA)
            elif version != 1:
                raise ValueError(f"Unsupported catalog schema version {version}")
        except BaseException:
            self._db.close()
            raise
        self._index = None
        self._index_version = None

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
                WHERE anchor = 1 OR reviewed = 1
                   OR id IN (
                        SELECT MIN(id) FROM visible_faces
                        GROUP BY person_id HAVING MAX(anchor OR reviewed) = 0
                   )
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
                    "SELECT id, person_id, embedding FROM faces WHERE photo_id = ? AND active = 1",
                    (photo_id,),
                ).fetchall()
                restored = self._restore_faces(previous, prepared)
                self._db.execute(
                    "UPDATE photos SET size = ?, mtime_ns = ?, present = 1 WHERE id = ?",
                    (size, mtime_ns, photo_id),
                )
                self._db.execute("UPDATE faces SET active = 0 WHERE photo_id = ?", (photo_id,))
                for index, row in restored.items():
                    vector, thumbnail, bbox = prepared[index]
                    self._db.execute(
                        """UPDATE faces SET active = 1, embedding = ?, thumbnail = ?, bbox = ?
                        WHERE id = ?""",
                        (vector.tobytes(), thumbnail, bbox, row["id"]),
                    )
                self._index = None

            used_people = {row["person_id"] for row in restored.values()}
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
            """
            SELECT
                (SELECT COUNT(*) FROM photos WHERE present = 1) AS photos,
                COUNT(*) AS faces,
                COUNT(DISTINCT person_id) AS people,
                COUNT(DISTINCT CASE WHEN people.name = '' THEN person_id END) AS unnamed,
                (SELECT COUNT(*) FROM photos WHERE present = 1) - COUNT(DISTINCT photo_id)
                    AS no_face_photos,
                COUNT(DISTINCT CASE WHEN reviewed = 0 THEN photo_id END)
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
                """SELECT id, photo_id, relpath, reviewed, bbox FROM visible_faces
                WHERE person_id = ? ORDER BY relpath COLLATE NOCASE, id""",
                (person_id,),
            ):
                face = dict(row)
                face["reviewed"] = bool(face["reviewed"])
                face["bbox"] = json.loads(face["bbox"]) if face["bbox"] is not None else None
                result["faces"].append(face)
        return result

    def thumbnail(self, face_id: int) -> bytes:
        row = self._db.execute("SELECT thumbnail FROM visible_faces WHERE id = ?",
                               (face_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown face {face_id}")
        return row["thumbnail"]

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
                """UPDATE faces SET reviewed = 1 WHERE person_id = ? AND reviewed = 0
                AND active = 1 AND photo_id IN (SELECT id FROM photos WHERE present = 1)""",
                (person_id,),
            )
        self._index = None

    def merge(self, keep_id: int, other_id: int):
        if keep_id == other_id:
            raise ValueError("Choose two different people to merge")
        with self._write():
            keep = self._person_row(keep_id)
            other = self._person_row(other_id)
            adopted_revision = None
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
            self._db.execute(
                """INSERT INTO merge_members(merge_id, face_id, previous_merge_id)
                SELECT ?, id, assigned_merge_id FROM faces WHERE person_id = ?""",
                (merge_id, other_id),
            )
            self._db.execute("UPDATE faces SET person_id = ?, assigned_merge_id = ? "
                             "WHERE person_id = ?", (keep_id, merge_id, other_id))
        self._index = None

    def undo_merge(self) -> int:
        with self._write():
            merge = self._db.execute(
                "SELECT * FROM merges WHERE undone = 0 ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if merge is None:
                raise ValueError("There are no merges to undo")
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
        self._index = None
        return merge["keep_id"]

    def separate(self, face_id: int) -> int:
        with self._write():
            face = self._db.execute("SELECT person_id FROM visible_faces WHERE id = ?",
                                    (face_id,)).fetchone()
            if face is None:
                raise KeyError(f"Unknown face {face_id}")
            person_id = self._db.execute("INSERT INTO people DEFAULT VALUES").lastrowid
            self._db.execute(
                """UPDATE faces SET person_id = ?, assigned_merge_id = NULL,
                anchor = 1, reviewed = 0 WHERE id = ?""",
                (person_id, face_id),
            )
        self._index = None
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
