"""Exercise correction history and photo distribution without downloaded models."""

import csv
import io
import tempfile
import unittest
from pathlib import Path

import numpy as np

from organizer.catalog import Catalog
from organizer.library import report_bytes


def face(axis):
    return (np.eye(3, dtype=np.float32)[axis], b"thumbnail", (0.1, 0.1, 0.4, 0.4))


class LibraryWorkflow(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = self.root / "catalog.sqlite3"
        self.catalog = Catalog(self.db)
        self.addCleanup(self.catalog.close)
        self.catalog.bind_root(self.root)

    def add(self, path, *axes):
        self.catalog.save_photo(path, 123, 1000, [face(axis) for axis in axes])

    def test_age_groups_review_and_rescan(self):
        self.add("early.jpg", 0)
        self.add("later.jpg", 1)
        self.add("together.jpg", 1, 2)
        self.add("landscape.jpg")
        younger, older, relative = [p["id"] for p in self.catalog.people()]
        self.catalog.rename(younger, "Alex")
        self.catalog.merge(younger, older)
        self.catalog.confirm(younger)
        # Scan using a fresh connection, as a later launch would.
        second = Catalog(self.db)
        try:
            self.assertTrue(second.unchanged("early.jpg", 123, 1000))
            second.save_photo("new.jpg", 200, 2000, [face(1)])
            person = second.person(younger)
            self.assertEqual((person["photo_count"], person["reviewed_face_count"]), (4, 3))
            self.assertFalse(person["reviewed"])
            self.assertEqual(second.summary()["no_face_photos"], 1)
            report = csv.DictReader(io.StringIO(report_bytes(second, "people").decode("utf-8-sig")))
            alex = next(row for row in report if row["name"] == "Alex")
            self.assertEqual(float(alex["photo_percentage"]), 80)
            report = csv.DictReader(io.StringIO(report_bytes(second, "appearances").decode("utf-8-sig")))
            shared = {int(row["person_id"]) for row in report if row["photo_path"] == "together.jpg"}
            self.assertEqual(shared, {younger, relative})
            # Undo only the historical merge. A newer automatic assignment remains reviewable.
            second.undo_merge()
            self.assertEqual(second.person(older)["photo_count"], 2)
            self.assertEqual(second.person(younger)["photo_count"], 2)
        finally:
            second.close()

    def test_distinct_photos_and_separated_faces(self):
        self.add("group.jpg", 0, 0)
        first, second = [person["id"] for person in self.catalog.people()]
        self.catalog.merge(first, second)
        merged = self.catalog.person(first)
        self.assertEqual((merged["photo_count"], merged["face_count"]), (1, 2))
        moved = self.catalog.separate(merged["faces"][-1]["id"])
        self.catalog.undo_merge()
        self.assertEqual(self.catalog.person(moved)["face_count"], 1)
        self.catalog.finish_scan(set())
        self.assertEqual(self.catalog.summary()["photos"], 0)


if __name__ == "__main__":
    unittest.main()
