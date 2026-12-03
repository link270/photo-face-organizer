"""Exercise correction history and photo distribution without downloaded models."""

import csv
import io
import tempfile
import unittest
from contextlib import closing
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

    def add_vectors(self, path, *vectors):
        self.catalog.save_photo(path, 123, 1000, [(vector, b"crop") for vector in vectors])

    def photo(self, path):
        review = next(item for item in self.catalog.photo_reviews() if item["relpath"] == path)
        return self.catalog.photo_review(review["id"])

    def answer(self, card, answer):
        return self.catalog.guided_decide(
            card["face_id"], card["person_id"], card["source_id"], card["token"], answer,
        )

    def test_guided_no_remembers_face_and_tries_the_next_person(self):
        self.add_vectors("a.jpg", [1, 0, 0])
        self.add_vectors("b.jpg", [0, 1, 0])
        self.add_vectors("unknown.jpg", [0.50, 0.47, 0.72])
        a, b, unknown = [p["id"] for p in self.catalog.people()]
        self.catalog.rename(a, "Alex")
        self.catalog.rename(b, "Blair")
        first = self.catalog.guided_next()["card"]
        self.assertEqual((first["person_id"], first["source_id"]), (a, unknown))
        result = self.answer(first, "no")
        self.assertEqual(result["card"]["face_id"], first["face_id"])
        self.assertEqual(result["card"]["person_id"], b)
        with self.assertRaises(ValueError):
            self.answer(first, "yes")
        reopened = Catalog(self.db)
        try:
            self.assertEqual(reopened.guided_next()["card"]["person_id"], b)
            self.assertEqual(reopened.matches(a), [])
            self.assertEqual(reopened.person(unknown)["face_count"], 1)
        finally:
            reopened.close()
        end = self.answer(result["card"], "no")
        self.assertIsNone(end["card"])
        self.assertEqual(self.catalog.guided_undo(end["last_decision_id"])["card"]["person_id"], b)
        self.assertEqual(self.catalog.guided_undo(result["last_decision_id"])["card"]["person_id"], a)

    def test_guided_yes_adds_a_reference_and_only_direct_strong_matches(self):
        self.add_vectors("seed.jpg", [1, 0, 0])
        for path in ("later.jpg", "similar.jpg"):
            self.add_vectors(path, [0.48, 0.88, 0])
        self.add_vectors("other.jpg", [0, 0, 1])
        seed, source, other = [p["id"] for p in self.catalog.people()]
        self.catalog.rename(seed, "Alex")
        self.catalog.confirm(seed)
        before = self.catalog.person(source)
        card = self.catalog.guided_next()["card"]
        self.assertEqual(card["extra_count"], 1)
        result = self.answer(card, "yes")
        self.assertEqual(result["linked"], 1)
        self.assertEqual(self.catalog.person(seed)["reviewed_face_count"], 2)
        self.assertEqual(self.catalog.person(seed)["face_count"], 3)
        self.assertEqual(self.catalog.person(other)["face_count"], 1)
        self.add_vectors("new-scan.jpg", [0.48, 0.88, 0])
        self.assertEqual(self.catalog.person(seed)["face_count"], 4)
        self.catalog.guided_undo(result["last_decision_id"])
        self.assertEqual(self.catalog.person(source), before)
        self.assertEqual(self.catalog.person(seed)["face_count"], 2)

    def test_guided_card_rechecks_its_cohort_and_does_not_chain(self):
        def vector(degrees):
            radians = np.deg2rad(degrees)
            return [np.cos(radians), np.sin(radians)]

        self.add_vectors("seed.jpg", vector(0))
        self.catalog.rename(self.catalog.people()[0]["id"], "Alex")
        self.add_vectors("to-review.jpg", vector(60))
        initial = self.catalog.guided_next()["card"]
        self.assertEqual(initial["extra_count"], 0)
        self.add_vectors("two-similar-faces.jpg", vector(95), vector(95))
        self.add_vectors("near-only-the-extra.jpg", vector(130))
        with self.assertRaises(ValueError):
            self.answer(initial, "yes")
        card = self.catalog.guided_next()["card"]
        self.assertEqual(card["extra_count"], 1)
        result = self.answer(card, "yes")
        self.assertEqual(result["linked"], 1)
        self.assertIsNone(result["card"])
        self.assertEqual(self.catalog.person(card["person_id"])["photo_count"], 3)

    def test_find_and_merge_existing_groups_across_ages(self):
        self.add_vectors("seed.jpg", [1, 0, 0, 0])
        self.add_vectors("child.jpg", [0.51, 0.86, 0, 0])
        self.add_vectors("adult.jpg", [0.38, 0, 0.92, 0])
        self.add_vectors("younger.jpg", [0, 0.50, 0, 0.87])
        seed, child, adult, younger = [p["id"] for p in self.catalog.people()]
        self.catalog.rename(seed, "Alex")
        self.catalog.confirm(seed)
        matches = self.catalog.matches(seed)
        self.assertEqual([m["id"] for m in matches], [child, adult])
        self.assertEqual([m["close"] for m in matches], [True, False])
        self.assertEqual(self.catalog.summary()["people"], 4)
        self.catalog.merge_matches(seed, matches)
        self.assertEqual(self.catalog.person(seed)["photo_count"], 3)
        self.assertEqual([m["id"] for m in self.catalog.matches(seed)], [younger])
        with self.assertRaises(ValueError):
            self.catalog.merge_matches(seed, matches)
        self.catalog.undo_merge()
        self.catalog.undo_merge()
        self.assertEqual(self.catalog.person(seed)["photo_count"], 1)
        self.assertEqual(self.catalog.person(seed)["name"], "Alex")
        self.assertTrue(self.catalog.person(seed)["reviewed"])

    def test_selected_matches_rechecked_before_any_memberships_change(self):
        self.add_vectors("seed.jpg", [1, 0, 0])
        self.add_vectors("two.jpg", [0.45, 0.89, 0], [0.40, 0, 0.92])
        seed, first, second = [p["id"] for p in self.catalog.people()]
        self.catalog.rename(seed, "Alex")
        matches = self.catalog.matches(seed)
        self.assertEqual([m["id"] for m in matches], [first, second])
        with self.assertRaises(ValueError):
            self.catalog.merge_matches(seed, matches)
        self.assertFalse(self.catalog.summary()["can_undo"])
        self.catalog.rename(second, "Someone else")
        self.assertEqual([m["id"] for m in self.catalog.matches(seed)], [first])
        with self.assertRaises(ValueError):
            self.catalog.merge_matches(seed, matches)
        self.assertEqual(self.catalog.person(seed)["photo_count"], 1)
        self.catalog.merge_matches(seed, matches[:1])
        self.catalog.rename(second, "")
        self.assertEqual(self.catalog.matches(seed), [])

    def test_bulk_face_merge_preserves_exclusions_hidden_faces_and_undo(self):
        self.add_vectors("seed.jpg", [1, 0, 0])
        similar = [0.51, 0.86, 0]
        for path in ("accept.jpg", "exclude.jpg", "offline.jpg"):
            self.add_vectors(path, similar)
        self.add_vectors("weak.jpg", [0.38, 0, 0.92])
        seed, source, weak = [p["id"] for p in self.catalog.people()]
        self.catalog.rename(seed, "Alex")
        self.catalog.confirm(source)
        original = self.catalog.person(source)["faces"]
        self.catalog.finish_scan({"seed.jpg", "accept.jpg", "exclude.jpg", "weak.jpg"})
        close, wider = self.catalog.matches(seed)
        self.assertEqual((close["id"], wider["id"]), (source, weak))
        accepted = next(face["id"] for face in original if face["relpath"] == "accept.jpg")
        selection = dict(close, included_face_ids=[accepted])
        for wrong_tier in ("weak", "all"):
            with self.assertRaises(ValueError):
                self.catalog.merge_suggested_faces(seed, wrong_tier, [selection])
        with self.assertRaises(ValueError):
            self.catalog.merge_suggested_faces(seed, "close", [dict(selection, included_face_ids=[9999])])
        self.assertFalse(self.catalog.summary()["can_undo"])
        self.catalog.merge_suggested_faces(seed, "close", [selection])
        self.assertEqual(self.catalog.person(seed)["face_count"], 2)
        self.assertEqual([f["relpath"] for f in self.catalog.person(source)["faces"]], ["exclude.jpg"])
        with self.assertRaises(ValueError):
            self.catalog.merge_suggested_faces(seed, "close", [selection])
        self.add_vectors("offline.jpg", similar)
        self.assertEqual(self.catalog.person(source)["face_count"], 2)
        self.catalog.merge_suggested_faces(seed, "weak", [dict(wider, included_face_ids=wider["face_ids"])])
        self.assertEqual(self.catalog.person(seed)["face_count"], 3)
        self.catalog.undo_merge()
        self.catalog.undo_merge()
        self.assertEqual(self.catalog.person(source)["faces"], original)
        self.assertEqual(self.catalog.person(seed)["photo_count"], 1)

    def test_bulk_face_merge_checks_shared_photos_only_for_included_faces(self):
        self.add_vectors("seed.jpg", [1, 0, 0])
        left, right = [0.41, 0.91, 0], [0.38, 0, 0.92]
        self.add_vectors("together.jpg", left, right)
        self.add_vectors("another.jpg", right)
        seed, _, second = [p["id"] for p in self.catalog.people()]
        candidates = self.catalog.matches(seed)
        selections = [dict(m, included_face_ids=m["face_ids"]) for m in candidates]
        with self.assertRaises(ValueError):
            self.catalog.merge_suggested_faces(seed, "weak", selections)
        self.assertFalse(self.catalog.summary()["can_undo"])
        second_faces = self.catalog.person(second)["faces"]
        by_id = {f["id"]: f for f in second_faces}
        selected = next(m for m in selections if m["id"] == second)
        self.assertEqual(selected["face_photo_ids"], [by_id[f]["photo_id"] for f in selected["face_ids"]])
        selected["included_face_ids"] = [f["id"] for f in second_faces if f["relpath"] == "another.jpg"]
        self.catalog.merge_suggested_faces(seed, "weak", selections)
        self.assertEqual(self.catalog.person(seed)["photo_count"], 3)
        self.assertEqual(self.catalog.person(second)["faces"][0]["relpath"], "together.jpg")
        self.assertEqual(self.catalog.summary()["people"], 2)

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

    def test_regroup_uses_new_confirmations_without_rescanning_and_undoes_batch(self):
        # Each singleton originally resembled two unnamed seed groups equally.
        self.add_vectors("early.jpg", [1, 0, 0, 0])
        self.add_vectors("adult.jpg", [0, 1, 0, 0])
        self.add_vectors("seed-a.jpg", [0, 0, 1, 0])
        self.add_vectors("seed-b.jpg", [0, 0, 0, 1])
        self.add_vectors("fragment-a.jpg", [0, 0.7, 0.7, 0])
        self.add_vectors("fragment-b.jpg", [0, 0.7, 0, 0.7])
        early, adult, _, _, frag_a, frag_b = [p["id"] for p in self.catalog.people()]
        self.assertEqual(self.catalog.regroup_preview()["moves"], [])
        self.catalog.rename(early, "Alex")
        self.catalog.merge(early, adult)
        self.catalog.confirm(early)
        plan = self.catalog.regroup_preview()
        self.assertEqual((plan["reference_count"], plan["target_count"]), (2, 1))
        self.assertEqual({m["source_id"] for m in plan["moves"]}, {frag_a, frag_b})
        self.assertTrue(all(m["person_id"] == early for m in plan["moves"]))
        self.assertEqual(self.catalog.person(early)["face_count"], 2)
        self.assertEqual(self.catalog.regroup_apply(plan["token"])["moved"], 2)
        applied = self.catalog.person(early)
        self.assertEqual((applied["face_count"], applied["reviewed_face_count"]), (4, 2))
        self.assertEqual(self.catalog.regroup_preview()["moves"], [])
        with self.assertRaises(ValueError):
            self.catalog.regroup_apply(plan["token"])
        self.catalog.undo_merge()
        self.assertEqual(self.catalog.person(early)["face_count"], 2)
        self.assertEqual(self.catalog.person(frag_a)["face_count"], 1)
        self.assertEqual(self.catalog.person(frag_b)["face_count"], 1)
        plan = self.catalog.regroup_preview()
        excluded = plan["moves"][0]
        self.assertEqual(self.catalog.regroup_apply(plan["token"], [excluded["face_id"]])["moved"], 1)
        self.assertEqual(self.catalog.person(excluded["source_id"])["face_count"], 1)

    def test_regroup_protects_reviewed_faces_and_respects_separation(self):
        self.add("a.jpg", 0)
        self.add("b.jpg", 0)
        self.add("c.jpg", 0)
        source = self.catalog.people()[0]["id"]
        self.catalog.confirm(source)
        face_id = self.catalog.person(source)["faces"][0]["id"]
        detached = self.catalog.separate(face_id)
        plan = self.catalog.regroup_preview()
        self.assertEqual(plan["reference_count"], 2)
        self.assertEqual(plan["moves"], [])
        self.assertEqual(self.catalog.person(detached)["face_count"], 1)

    def test_separate_multiple_from_confirmed_person(self):
        for path in ("first.jpg", "second.jpg", "third.jpg"):
            self.add(path, 0)
        person_id = self.catalog.people()[0]["id"]
        self.catalog.rename(person_id, "Alex")
        self.catalog.confirm(person_id)
        original = self.catalog.person(person_id)["faces"]
        selected = [face["id"] for face in original[1:]]
        result = self.catalog.separate_faces(person_id, selected)
        self.assertEqual(result, {"separated_count": 2, "source_remaining": 1})
        retained = self.catalog.person(person_id)
        self.assertEqual((retained["name"], retained["faces"]), ("Alex", original[:1]))
        self.assertTrue(retained["reviewed"])
        moved = [p for p in self.catalog.people() if p["id"] != person_id]
        self.assertEqual(len(moved), 2)
        self.assertTrue(all(p["name"] == "" and p["face_count"] == 1 and not p["reviewed"] for p in moved))
        self.assertEqual({p["thumbnail_id"] for p in moved}, set(selected))
        self.assertEqual(self.catalog.summary()["photos"], 3)
        # Retrying the same submission must not create more groups.
        with self.assertRaises(ValueError):
            self.catalog.separate_faces(person_id, selected)
        self.assertEqual(self.catalog.summary()["people"], 3)

    def test_separate_multiple_rejects_stale_batch_before_any_move(self):
        for path in ("one.jpg", "two.jpg", "three.jpg"):
            self.add(path, 0)
        source = self.catalog.people()[0]["id"]
        first, second, third = [f["id"] for f in self.catalog.person(source)["faces"]]
        self.catalog.separate(third)
        for invalid in ([first, third], [first, first], [False], []):
            with self.assertRaises(ValueError):
                self.catalog.separate_faces(source, invalid)
            self.assertEqual(self.catalog.person(source)["face_count"], 2)
        self.assertEqual(self.catalog.separate_faces(source, [first, second])["source_remaining"], 0)
        self.assertEqual(self.catalog.summary()["people"], 3)

    def test_photo_review_ignores_detections_and_restores_their_review_state(self):
        self.add("mixed.jpg", 0, 1)
        self.add("another.jpg", 0)
        mixed = self.photo("mixed.jpg")
        repeated_person = self.photo("another.jpg")["faces"][0]["person_id"]
        confirmed = next(item for item in mixed["faces"] if item["person_id"] == repeated_person)
        pending = next(item for item in mixed["faces"] if item["person_id"] != repeated_person)
        self.assertEqual((mixed["detected"], mixed["pending"], mixed["ignored"]), (2, 2, 0))
        self.catalog.confirm_face(confirmed["id"])
        self.assertEqual(self.photo("another.jpg")["pending"], 1)
        self.catalog.set_face_ignored(pending["id"], True)

        self.catalog.save_photo("mixed.jpg", 200, 2000, [face(0), face(1)])
        mixed = self.photo("mixed.jpg")
        faces = {item["id"]: item for item in mixed["faces"]}
        self.assertTrue(faces[confirmed["id"]]["reviewed"])
        self.assertTrue(faces[pending["id"]]["ignored"])
        self.assertFalse(faces[pending["id"]]["reviewed"])
        self.assertEqual((mixed["detected"], mixed["pending"], mixed["ignored"]), (2, 0, 1))
        report = csv.DictReader(io.StringIO(report_bytes(self.catalog, "appearances").decode("utf-8-sig")))
        self.assertEqual({(row["photo_path"], int(row["person_id"])) for row in report},
                         {("mixed.jpg", confirmed["person_id"]), ("another.jpg", confirmed["person_id"])})
        self.assertEqual(self.catalog.regroup_preview()["reference_count"], 1)

        self.catalog.set_face_ignored(confirmed["id"], True)
        self.assertEqual(self.catalog.regroup_preview()["reference_count"], 0)
        self.assertEqual(self.catalog.summary()["faces"], 1)
        self.catalog.set_face_ignored(confirmed["id"], False)
        self.catalog.set_face_ignored(pending["id"], False)
        mixed = self.photo("mixed.jpg")
        faces = {item["id"]: item for item in mixed["faces"]}
        self.assertTrue(faces[confirmed["id"]]["reviewed"])
        self.assertFalse(faces[pending["id"]]["reviewed"])
        self.assertEqual((mixed["detected"], mixed["pending"], mixed["ignored"]), (2, 1, 0))

        self.catalog.set_face_ignored(pending["id"], True)
        self.add("resembles-ignored.jpg", 1)
        new_person = self.photo("resembles-ignored.jpg")["faces"][0]["person_id"]
        self.assertNotEqual(new_person, pending["person_id"])

    def test_photo_review_reopens_checked_empty_photos_and_invalidates_changed_photos(self):
        self.add("landscape.jpg")
        self.add("unseen.jpg")
        landscape = self.photo("landscape.jpg")
        self.assertEqual((landscape["detected"], landscape["pending"], landscape["faces"]), (0, 0, []))
        self.assertFalse(landscape["checked"])
        self.catalog.set_photo_checked(landscape["id"], True)
        self.assertEqual(self.catalog.summary()["unreviewed_photos"], 1)

        with closing(Catalog(self.db)) as reopened:
            self.assertEqual({item["relpath"]: item["checked"] for item in reopened.photo_reviews()},
                             {"landscape.jpg": True, "unseen.jpg": False})
            reopened.save_photo("landscape.jpg", 123, 1000, [])
            self.assertTrue(reopened.photo_review(landscape["id"])["checked"])
            reopened.set_photo_checked(landscape["id"], False)
            self.assertFalse(reopened.photo_review(landscape["id"])["checked"])
            reopened.set_photo_checked(landscape["id"], True)
            reopened.save_photo("landscape.jpg", 200, 2000, [])
            changed = reopened.photo_review(landscape["id"])
            self.assertFalse(changed["checked"])
            self.assertEqual(changed["faces"], [])
            self.assertEqual(reopened.summary()["unreviewed_photos"], 2)

    def test_manual_photo_tags_affect_reports_without_training_the_matcher(self):
        self.add("portrait.jpg", 0)
        self.add("empty.jpg")
        portrait = self.photo("portrait.jpg")
        detection = portrait["faces"][0]
        alex = detection["person_id"]
        self.catalog.rename(alex, "Alex")
        self.catalog.confirm_face(detection["id"])
        empty_id = self.photo("empty.jpg")["id"]

        with self.assertRaises(ValueError):
            self.catalog.tag_photo(portrait["id"], alex, None, b"whole photo")
        self.catalog.tag_photo(empty_id, alex, None, b"whole photo")
        self.catalog.tag_photo(empty_id, None, "Blair", b"whole photo")
        tagged = self.catalog.photo_review(empty_id)
        self.assertEqual((tagged["manual"], tagged["detected"], tagged["pending"]), (2, 0, 0))
        tags = {item["name"]: item for item in tagged["faces"]}
        self.assertEqual(set(tags), {"Alex", "Blair"})
        self.assertTrue(all(item["manual"] and item["reviewed"] for item in tags.values()))
        self.assertEqual(tags["Alex"]["person_id"], alex)
        with self.assertRaises(ValueError):
            self.catalog.tag_photo(empty_id, alex, None, b"whole photo")
        with self.assertRaises(ValueError):
            self.catalog.tag_photo(empty_id, None, " alex ", b"whole photo")

        people = csv.DictReader(io.StringIO(report_bytes(self.catalog, "people").decode("utf-8-sig")))
        self.assertEqual({row["name"]: int(row["photo_count"]) for row in people}, {"Alex": 2, "Blair": 1})
        appearances = csv.DictReader(io.StringIO(report_bytes(self.catalog, "appearances").decode("utf-8-sig")))
        self.assertEqual({(row["photo_path"], int(row["person_id"])) for row in appearances},
                         {("portrait.jpg", alex), ("empty.jpg", alex), ("empty.jpg", tags["Blair"]["person_id"])})
        training = self.catalog.regroup_preview()
        self.assertEqual((training["reference_count"], training["target_count"]), (1, 1))

        self.catalog.save_photo("empty.jpg", 200, 2000, [face(0)])
        rescanned = self.catalog.photo_review(empty_id)
        self.assertEqual((rescanned["manual"], rescanned["detected"]), (2, 1))
        assignments = [item["person_id"] for item in rescanned["faces"] if not item["ignored"]]
        self.assertEqual(len(assignments), len(set(assignments)))
        self.assertTrue({item["id"] for item in tags.values()} <= {item["id"] for item in rescanned["faces"]})
        self.catalog.remove_photo_tag(tags["Blair"]["id"])
        after = self.catalog.photo_review(empty_id)
        self.assertEqual((after["manual"], after["detected"]), (1, 1))
        self.assertNotIn(tags["Blair"]["id"], {item["id"] for item in after["faces"]})
        people = csv.DictReader(io.StringIO(report_bytes(self.catalog, "people").decode("utf-8-sig")))
        self.assertNotIn("Blair", {row["name"] for row in people})

    def test_manual_tag_occupies_photo_for_guided_and_regroup_suggestions(self):
        self.add("alex.jpg", 0)
        self.add("other.jpg", 1)
        self.add_vectors("together.jpg", [0.7, 0.7, 0])
        alex_face = self.photo("alex.jpg")["faces"][0]
        alex = alex_face["person_id"]
        self.catalog.rename(alex, "Alex")
        self.catalog.confirm_face(alex_face["id"])
        together = self.photo("together.jpg")
        candidate = together["faces"][0]["id"]
        self.assertEqual(self.catalog.guided_next()["card"]["face_id"], candidate)
        self.assertEqual([move["face_id"] for move in self.catalog.regroup_preview()["moves"]], [candidate])

        self.catalog.tag_photo(together["id"], alex, None, b"whole photo")
        self.assertIsNone(self.catalog.guided_next()["card"])
        self.assertEqual(self.catalog.regroup_preview()["moves"], [])

    def test_restoring_detection_checks_for_a_new_manual_tag_for_that_person(self):
        self.add("reference.jpg", 0)
        self.add("photo.jpg", 0)
        photo = self.photo("photo.jpg")
        detection = photo["faces"][0]
        person_id = detection["person_id"]
        self.catalog.rename(person_id, "Alex")
        self.catalog.set_face_ignored(detection["id"], True)
        tag = self.catalog.tag_photo(photo["id"], person_id, None, b"whole photo")
        with self.assertRaises(ValueError):
            self.catalog.set_face_ignored(detection["id"], False)
        unchanged = self.catalog.photo_review(photo["id"])
        self.assertEqual((unchanged["ignored"], unchanged["manual"]), (1, 1))

        self.catalog.remove_photo_tag(tag["face_id"])
        self.catalog.set_face_ignored(detection["id"], False)
        restored = self.catalog.photo_review(photo["id"])
        self.assertEqual((restored["ignored"], restored["manual"]), (0, 0))
        self.assertEqual(restored["faces"][0]["person_id"], person_id)


if __name__ == "__main__":
    unittest.main()
