import tempfile
import fcntl
import io
import json
import os
import shutil
from dataclasses import replace
from datetime import date, datetime, timezone
import sqlite3
import subprocess
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from lumen.config import Settings
from lumen.vocabulary import load_blocked as load_vocabulary_blocked, load_vocabulary
from lumen.catalog import GroupFilters
from lumen.library import ASTRO_MIN_EXPOSURE_SECONDS, Library, _stable_key
from lumen.previews import preview_version
from lumen.omlx import AstroTriage, BurstCritique, BurstResponseError, Caption, CaptionResponseError, DigestNarrative
from lumen import geonames as geonames_module
from lumen import library as library_module
from lumen import ingest as ingest_module
from lumen.pipelines import DarktablePipeline, JpegExportResult
from PIL import ImageCms
from lumen.analysis import RegionObservation, SubjectRegions
from lumen.composition import CropRect
from lumen.domain import DevelopSettings, Photo, PhotoEdit
from lumen.omlx import DevelopAdvice
from lumen.rawdevelop import DevelopRender
from lumen.mapdata import MapIndex
from lumen.omlx import CompositionResponseError, CompositionReview, OmlxError, RejectReview, TagResult
from lumen.omlx import AstroResponseError, TagResponseError, parse_composition_response, parse_tag_response
from lumen.catalog import GroupFilters

try:
    from tests.test_previews import write_fake_darktable
    from tests.test_geonames import write_fixture as write_geonames_fixture
    from tests.test_pipelines import render_raw_stub
except ModuleNotFoundError:  # discovered with -s tests
    from test_previews import write_fake_darktable
    from test_geonames import write_fixture as write_geonames_fixture
    from test_pipelines import render_raw_stub


class LibraryTests(unittest.TestCase):
    def test_composition_review_records_original_recommendation_without_selecting_crop(self):
        class FakeTagger:
            model = "test-vlm"
            role = "review"

            def review_composition(self, original, candidates):
                self.original = original
                self.candidates = tuple(candidates)
                self.original_was_file = original.is_file()
                return CompositionReview("crop-original", "Keep the environmental context.", 0.88)

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "large.jpg"
            Image.new("RGB", (4000, 3000), "gray").save(source)
            regions = SubjectRegions(4000, 3000, (RegionObservation(.4, .25, .1, .2),), ())
            tagger = FakeTagger()
            with Library(Settings(library_dir=Path(directory) / "library")) as library:
                library.import_path(source)
                photo = library.catalog.list_photos()[0]
                with patch("lumen.library.analyze_subject_regions", return_value=regions):
                    before = library.crop_candidates(photo.id)
                    result = library.review_composition(photo.id, tagger)
                    after = library.crop_candidates(photo.id)
                active = library.catalog.get_crop(photo.id)
                event = library.catalog.events_for(photo.id)[-1]
                sidecar = json.loads(library.sidecars.paths(photo)[0].read_text())

        self.assertEqual("crop-original", result.candidate_id)
        self.assertEqual(before, after)
        self.assertIsNone(active)
        self.assertEqual("composition_reviewed", event.kind)
        self.assertEqual([candidate.id for candidate in before], event.details["candidate_ids"])
        self.assertEqual("crop-original", event.details["candidate_id"])
        self.assertEqual("test-vlm", event.details["model"])
        self.assertEqual("review", event.details["role"])
        self.assertEqual("composition_reviewed", sidecar["provenance"][-1]["kind"])
        self.assertTrue(tagger.original_was_file)
        self.assertTrue(all(not path.exists() for _, path in tagger.candidates if path != tagger.original))

    def test_import_stores_the_feature_print_from_the_vision_helper(self):
        vision = {"face_count": 0, "face_quality": None, "eye_quality": None, "feature_print": b"\x00\x00\x80?"}
        for feature_print, expected in ((b"\x00\x00\x80?", {b"\x00\x00\x80?"}), (None, set())):
            with self.subTest(feature_print=feature_print), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "frame.jpg"
                Image.new("RGB", (64, 48), "gray").save(source)
                with Library(Settings(library_dir=Path(directory) / "library")) as library, \
                        patch("lumen.library.analyze_faces", return_value=vision | {"feature_print": feature_print}):
                    library.import_path(source)
                    photo_id = library.catalog.list_photos()[0].id
                    stored = library.catalog.feature_prints_for([photo_id])
                self.assertEqual({photo_id: value for value in expected}, stored)

    def test_composition_review_does_not_replace_an_active_crop(self):
        class FakeTagger:
            model = "test-vlm"

            def review_composition(self, original, candidates):
                return CompositionReview("crop-original", "The existing frame is strongest.", 0.7)

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "large.jpg"
            Image.new("RGB", (4000, 3000), "gray").save(source)
            regions = SubjectRegions(4000, 3000, (RegionObservation(.4, .25, .1, .2),), ())
            with Library(Settings(library_dir=Path(directory) / "library")) as library:
                library.import_path(source)
                photo = library.catalog.list_photos()[0]
                with patch("lumen.library.analyze_subject_regions", return_value=regions):
                    candidate = next(item for item in library.crop_candidates(photo.id) if item.kind != "original")
                    library.choose_crop(photo.id, candidate.id)
                    before = library.catalog.get_crop(photo.id)
                    library.review_composition(photo.id, FakeTagger())
                    after = library.catalog.get_crop(photo.id)

        self.assertEqual(before, after)

    def test_manual_crop_is_stored_with_the_photographer_as_author_and_refuses_tiny_rects(self):
        class FakeTagger:
            model = "test-vlm"

            def review_composition(self, original, candidates):
                self.ids = [item[0] for item in candidates]
                return CompositionReview("crop-original", "The existing frame is strongest.", 0.7)

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "large.jpg"
            Image.new("RGB", (6000, 4000)).save(source, quality=50)
            with Library(Settings(library_dir=Path(directory) / "library")) as library, patch(
                "lumen.library.analyze_subject_regions", return_value=None
            ):
                library.import_path(source)
                photo = library.catalog.list_photos()[0]
                edit = library.choose_crop(photo.id, "crop-manual",
                                           rect={"left": .1, "top": .1, "width": .8, "height": .8}, aspect="free")
                self.assertEqual(("crop-manual", "photographer", "drawn by the photographer", "free"),
                                 (edit.candidate_id, edit.author, edit.rationale, edit.aspect))
                self.assertEqual(CropRect(.1, .1, .8, .8), library.catalog.get_crop(photo.id).rect)
                tight = library.choose_crop(photo.id, "crop-manual",
                                            rect={"left": .1, "top": .1, "width": .3, "height": .3})  # 3.2 MP: the photographer's call
                self.assertEqual(CropRect(.1, .1, .3, .3), library.catalog.get_crop(photo.id).rect)
                edit = tight
                with self.assertRaises(ValueError):
                    library.choose_crop(photo.id, "crop-manual",
                                        rect={"left": .1, "top": .1, "width": .8, "height": .8}, aspect="7:3")
                with self.assertRaises(ValueError):
                    library.choose_crop(photo.id, "crop-manual",
                                        rect={"left": .5, "top": .1, "width": .6, "height": .8})
                with self.assertRaises(ValueError):
                    library.choose_crop(photo.id, "crop-manual")
                self.assertEqual(edit, library.catalog.get_crop(photo.id))
                tagger = FakeTagger()
                result = library.review_composition(photo.id, tagger)
                self.assertEqual("crop-original", result.candidate_id)
                self.assertNotIn("crop-manual", tagger.ids)
                self.assertEqual(edit, library.catalog.get_crop(photo.id))
                library.clear_crop(photo.id)
                self.assertIsNone(library.catalog.get_crop(photo.id))

    def test_failed_composition_review_preserves_raw_response_candidates_and_temp_cleanup(self):
        class BrokenTagger:
            model = "broken-vlm"

            def review_composition(self, original, candidates):
                self.original = original
                self.candidates = tuple(candidates)
                return parse_composition_response("not model json", {item[0] for item in candidates})

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "large.jpg"
            Image.new("RGB", (4000, 3000), "gray").save(source)
            regions = SubjectRegions(4000, 3000, (RegionObservation(.4, .25, .1, .2),), ())
            tagger = BrokenTagger()
            with Library(Settings(library_dir=Path(directory) / "library")) as library:
                library.import_path(source)
                photo = library.catalog.list_photos()[0]
                with patch("lumen.library.analyze_subject_regions", return_value=regions):
                    before = library.crop_candidates(photo.id)
                    with self.assertRaisesRegex(Exception, "valid JSON"):
                        library.review_composition(photo.id, tagger)
                    after = library.crop_candidates(photo.id)
                event = library.catalog.events_for(photo.id)[-1]

        self.assertEqual(before, after)
        self.assertEqual("composition_review_failed", event.kind)
        self.assertIsNone(event.details["role"])
        self.assertEqual("not model json", event.details["raw_response"])
        self.assertEqual([candidate.id for candidate in before], event.details["candidate_ids"])
        self.assertTrue(all(not path.exists() for _, path in tagger.candidates if path != tagger.original))

    def test_composition_review_rejects_unknown_returned_id_at_library_boundary(self):
        class UntrustedTagger:
            model = "untrusted-vlm"

            def review_composition(self, original, candidates):
                return CompositionReview("crop-invented", "Invented selection.", 0.5)

        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            before = library.crop_candidates(photo_id)
            with self.assertRaisesRegex(ValueError, "candidate"):
                library.review_composition(photo_id, UntrustedTagger())
            after = library.crop_candidates(photo_id)
            event = library.catalog.events_for(photo_id)[-1]

        self.assertEqual(before, after)
        self.assertEqual("composition_review_failed", event.kind)
        self.assertIsNone(event.details["raw_response"])

    def test_composition_review_keeps_model_error_primary_when_sidecar_write_also_fails(self):
        class BrokenTagger:
            model = "broken-vlm"

            def review_composition(self, original, candidates):
                raise CompositionResponseError("model response failed", "bad model response")

        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            with patch.object(library, "_write_sidecar", side_effect=OSError("sidecar disk full")):
                with self.assertRaises(CompositionResponseError) as raised:
                    library.review_composition(photo_id, BrokenTagger())
            event = library.catalog.events_for(photo_id)[-1]

        self.assertEqual("model response failed", str(raised.exception))
        self.assertEqual("bad model response", event.details["raw_response"])
        self.assertTrue(any("sidecar disk full" in note for note in raised.exception.__notes__))

    def test_crop_candidates_of_a_straightened_frame_use_the_straightened_size(self):
        from lumen.composition import straightened_size
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "large.jpg"
            Image.new("RGB", (4000, 3000), "gray").save(source)
            regions = SubjectRegions(4000, 3000, (RegionObservation(.4, .25, .1, .2),), ())
            with Library(Settings(library_dir=Path(directory) / "library")) as library:
                library.import_path(source)
                photo = library.catalog.list_photos()[0]
                with patch("lumen.library.analyze_subject_regions", return_value=regions) as analyze:
                    plain = library.crop_candidates(photo.id)
                    library.catalog.save_develop(photo.id, DevelopSettings({"exposure_ev": 0.5}), photo.fingerprint)
                    self.assertEqual(plain, library.crop_candidates(photo.id), "other develop keys change nothing")
                    calls = analyze.call_count
                    library.catalog.save_develop(photo.id, DevelopSettings({"straighten_deg": 2.0}), photo.fingerprint)
                    turned = library.crop_candidates(photo.id)
                self.assertEqual((0, 0, 4000, 3000), plain[0].pixel_box)
                self.assertTrue(any(item.kind == "subject-in-scene" for item in plain))
                self.assertEqual((0, 0, *straightened_size(4000, 3000, 2.0)), turned[0].pixel_box)
                self.assertEqual(calls, analyze.call_count, "regions measured on the unturned frame are not used")
                self.assertFalse(any(item.kind == "subject-in-scene" for item in turned))

    def test_crop_selection_uses_candidate_id_and_writes_edit_to_sidecars(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "large.jpg"
            Image.new("RGB", (4000, 3000), "gray").save(source)
            regions = SubjectRegions(4000, 3000, (RegionObservation(.4, .25, .1, .2),), ())
            with Library(Settings(library_dir=Path(directory) / "library")) as library:
                library.import_path(source)
                photo = library.catalog.list_photos()[0]
                with patch("lumen.library.analyze_subject_regions", return_value=regions):
                    candidates = library.crop_candidates(photo.id)
                    candidate = next(item for item in candidates if item.kind != "original")
                    edit = library.choose_crop(photo.id, candidate.id)
                self.assertEqual(candidate.id, edit.candidate_id)
                self.assertEqual("manual", edit.author)
                self.assertEqual(candidate.rect, edit.rect)
                current_photo = library.catalog.get_photo(photo.id)
                data = json.loads(library.sidecars.paths(current_photo)[0].read_text())
                self.assertEqual(candidate.id, data["active_crop"]["candidate_id"])
                self.assertEqual(candidate.rationale, data["active_crop"]["rationale"])
                self.assertEqual("manual", data["active_crop"]["author"])
                xmp = library.sidecars.paths(photo)[1].read_text()
                self.assertIn("crop", xmp)
                self.assertIn(candidate.id, xmp)
                self.assertIn("cropProvenance", xmp)

    def test_crop_selection_rejects_stale_or_original_candidate_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "large.jpg"
            Image.new("RGB", (4000, 3000), "gray").save(source)
            regions = SubjectRegions(4000, 3000, (RegionObservation(.4, .25, .1, .2),), ())
            with Library(Settings(library_dir=Path(directory) / "library")) as library:
                library.import_path(source)
                photo = library.catalog.list_photos()[0]
                with patch("lumen.library.analyze_subject_regions", return_value=regions):
                    for invalid in ("missing", "crop-original"):
                        with self.subTest(candidate=invalid), self.assertRaises(ValueError):
                            library.choose_crop(photo.id, invalid)
                self.assertIsNone(library.catalog.get_crop(photo.id))

    def test_clear_crop_sidecar_failure_compensates_edit_and_event(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "large.jpg"
            Image.new("RGB", (4000, 3000), "gray").save(source)
            regions = SubjectRegions(4000, 3000, (RegionObservation(.4, .25, .1, .2),), ())
            with Library(Settings(library_dir=Path(directory) / "library")) as library:
                library.import_path(source)
                photo = library.catalog.list_photos()[0]
                with patch("lumen.library.analyze_subject_regions", return_value=regions):
                    candidate = next(item for item in library.crop_candidates(photo.id) if item.kind != "original")
                    library.choose_crop(photo.id, candidate.id)
                before = library.catalog.get_crop(photo.id)
                original_write = library.sidecars.write
                calls = 0
                def fail_once(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        raise OSError("injected sidecar failure")
                    return original_write(*args, **kwargs)
                with patch.object(library.sidecars, "write", side_effect=fail_once), self.assertRaisesRegex(OSError, "injected"):
                    library.clear_crop(photo.id)
                self.assertEqual(before, library.catalog.get_crop(photo.id))
                self.assertEqual(["imported", "crop_selected"], [event.kind for event in library.catalog.events_for(photo.id)])
                self.assertGreaterEqual(calls, 2)

    def test_source_replacement_invalidates_crop_before_sidecars_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "large.jpg"
            Image.new("RGB", (4000, 3000), "gray").save(source)
            regions = SubjectRegions(4000, 3000, (RegionObservation(.4, .25, .1, .2),), ())
            with Library(Settings(library_dir=Path(directory) / "library")) as library:
                library.import_path(source)
                photo = library.catalog.list_photos()[0]
                with patch("lumen.library.analyze_subject_regions", return_value=regions):
                    candidate = next(item for item in library.crop_candidates(photo.id) if item.kind != "original")
                    library.choose_crop(photo.id, candidate.id)
                old_sidecars = library.sidecars.paths(photo)
                self.assertTrue(all(path.exists() for path in old_sidecars))
                Image.new("RGB", (4000, 3000), "blue").save(source)
                library.import_path(source)
                self.assertIsNone(library.catalog.get_crop(photo.id))
                self.assertIn("crop_invalidated_source_replaced", [event.kind for event in library.catalog.events_for(photo.id)])
                self.assertTrue(all(not path.exists() for path in old_sidecars))
                current_photo = library.catalog.get_photo(photo.id)
                data = json.loads(library.sidecars.paths(current_photo)[0].read_text())
                self.assertIsNone(data["active_crop"])

    def test_source_replacement_invalidates_crop_before_upsert_can_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "large.jpg"
            Image.new("RGB", (4000, 3000), "gray").save(source)
            regions = SubjectRegions(4000, 3000, (RegionObservation(.4, .25, .1, .2),), ())
            with Library(Settings(library_dir=Path(directory) / "library")) as library:
                library.import_path(source)
                photo = library.catalog.list_photos()[0]
                with patch("lumen.library.analyze_subject_regions", return_value=regions):
                    candidate = next(item for item in library.crop_candidates(photo.id) if item.kind != "original")
                    library.choose_crop(photo.id, candidate.id)
                Image.new("RGB", (4000, 3000), "blue").save(source)
                with patch.object(library.catalog, "upsert_photo", side_effect=OSError("injected upsert failure")):
                    failed = library.import_path(source)

                self.assertEqual(1, failed.failed)
                self.assertIsNone(library.catalog.get_crop(photo.id))
                self.assertEqual(photo.fingerprint, library.catalog.get_photo(photo.id).fingerprint)
                self.assertIn(
                    "crop_invalidated_source_replaced",
                    [event.kind for event in library.catalog.events_for(photo.id)],
                )

                pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
                with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch(
                    "lumen.pipelines.subprocess.run", side_effect=self.export_runner
                ) as run:
                    blocked = library.export_jpegs(
                        library_module.ExportRequest((photo.id,), None)
                    )[0]

                self.assertFalse(blocked.success)
                self.assertIsNone(blocked.output)
                self.assertIsNone(blocked.artifact)
                self.assertEqual([], library.catalog.list_artifacts())
                run.assert_not_called()

                completed = library.import_path(source)
                self.assertEqual(1, completed.updated)
                self.assertIsNone(library.catalog.get_crop(photo.id))
                with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch(
                    "lumen.pipelines.subprocess.run", side_effect=self.export_runner
                ):
                    result = library.export_jpegs(library_module.ExportRequest((photo.id,), None))[0]

                self.assertTrue(result.success, result.message)
                self.assertIsNone(result.artifact.settings["crop"])

    def test_export_applies_and_records_the_active_crop_everywhere(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "large.tif"
            Image.new("RGB", (4000, 3000), "gray").save(source)
            before = source.read_bytes()
            regions = SubjectRegions(4000, 3000, (RegionObservation(.4, .25, .1, .2),), ())
            with Library(Settings(library_dir=Path(directory) / "library")) as library:
                library.import_path(source)
                photo = library.catalog.list_photos()[0]
                with patch("lumen.library.analyze_subject_regions", return_value=regions):
                    candidate = next(item for item in library.crop_candidates(photo.id) if item.kind != "original")
                    library.choose_crop(photo.id, candidate.id)
                pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
                with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch(
                    "lumen.pipelines.subprocess.run", side_effect=self.export_runner
                ):
                    result = library.export_jpegs(library_module.ExportRequest((photo.id,), None))[0]
                self.assertTrue(result.success, result.message)
                artifact = result.artifact
                self.assertEqual(candidate.id, artifact.settings["crop"]["candidate_id"])
                self.assertEqual(photo.fingerprint, artifact.settings["crop"]["source_fingerprint"])
                event = next(event for event in library.catalog.events_for(photo.id) if event.kind == "exported")
                self.assertEqual(artifact.settings["crop"], event.details["crop"])
                with Image.open(result.output) as image:
                    self.assertEqual(
                        round(320 * artifact.settings["crop"]["width"]), image.width
                    )
                    self.assertEqual(
                        round(240 * artifact.settings["crop"]["height"]), image.height
                    )
                    self.assertEqual(candidate.id, json.loads(
                        image.info["xmp"].decode("utf-8").split("<lumen:crop>")[1].split("</lumen:crop>")[0]
                    )["candidate_id"])
                data = json.loads(library.sidecars.paths(photo)[0].read_text())
                self.assertEqual(candidate.id, data["active_crop"]["candidate_id"])
            self.assertEqual(before, source.read_bytes())

    def test_cleanup_rejects_canonical_original_and_artifact_aliases_before_mutation(self):
        for operation in ("group", "workspace"):
            for protected_kind in ("original", "artifact"):
                for alias_kind in ("symlink", "parent"):
                    with self.subTest(operation=operation, protected=protected_kind, alias=alias_kind), tempfile.TemporaryDirectory() as directory:
                        with Library(Settings(library_dir=Path(directory) / "library")) as library:
                            library.import_path(self.image_path)
                            photo = library.catalog.list_photos()[0]
                            preview = Path(photo.preview_path)
                            if alias_kind == "symlink":
                                alias = Path(directory) / "protected-alias"
                                alias.symlink_to(preview.parent, target_is_directory=True)
                                protected_path = alias / preview.name
                            else:
                                child = preview.parent / "child"
                                child.mkdir()
                                protected_path = child / ".." / preview.name
                            if protected_kind == "original":
                                library.catalog.connection.execute("UPDATE photos SET path = ? WHERE id = ?", (str(protected_path), photo.id))
                                library.catalog.connection.commit()
                            else:
                                library.catalog.save_artifact(photo.id, "completed.jpg", photo.fingerprint, "jpeg", str(protected_path), {}, "output")
                            before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (self.image_path, protected_path, library.settings.database_path)}
                            with self.assertRaises(ValueError):
                                library.remove_group(photo.group_id) if operation == "group" else library.clear_workspace("CLEAR")
                            self.assertEqual(before, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before})
                            self.assertIsNotNone(library.get_photo(photo.id)["metrics"])
                            self.assertEqual([], list(library.settings.trash_dir.iterdir()))

    def test_cleanup_rejects_managed_root_and_nested_directory_symlinks(self):
        for operation in ("group", "workspace"):
            for managed_name in ("previews", "sidecars", "trash", "nested"):
                with self.subTest(operation=operation, managed=managed_name), tempfile.TemporaryDirectory() as directory:
                    with Library(Settings(library_dir=Path(directory) / "library")) as library:
                        library.import_path(self.image_path)
                        photo = library.catalog.list_photos()[0]
                        if managed_name == "nested":
                            alias = library.settings.preview_dir / "nested"
                        else:
                            alias = library.settings.library_dir / managed_name
                            alias.rename(alias.with_name(f"saved-{managed_name}"))
                        alias.symlink_to(library.settings.preview_dir if managed_name == "nested" else library.settings.library_dir, target_is_directory=True)
                        if managed_name in ("previews", "nested"):
                            candidate = alias / (Path(photo.preview_path).name if managed_name == "nested" else "catalog.sqlite3")
                            library.catalog.connection.execute("UPDATE photos SET preview_path = ? WHERE id = ?", (str(candidate), photo.id))
                            library.catalog.connection.commit()
                        database = library.settings.database_path
                        before = (database.read_bytes(), database.stat().st_mtime_ns)
                        trash_before = set(library.settings.trash_dir.iterdir())
                        with self.assertRaises(ValueError):
                            library.remove_group(photo.group_id) if operation == "group" else library.clear_workspace("CLEAR")
                        self.assertEqual(before, (database.read_bytes(), database.stat().st_mtime_ns))
                        self.assertIsNotNone(library.get_photo(photo.id)["metrics"])
                        self.assertEqual(trash_before, set(library.settings.trash_dir.iterdir()))

    def test_cleanup_explicitly_protects_database_and_existing_recovery_paths(self):
        class NestedDatabaseSettings(Settings):
            @property
            def database_path(self):
                return self.preview_dir / "catalog.sqlite3"
        class NestedTrashSettings(Settings):
            @property
            def trash_dir(self):
                return self.preview_dir / "recovery"
        for settings_type in (NestedDatabaseSettings, NestedTrashSettings):
            for operation in ("group", "workspace"):
                with self.subTest(settings=settings_type.__name__, operation=operation), tempfile.TemporaryDirectory() as directory:
                    with Library(settings_type(library_dir=Path(directory))) as library:
                        library.import_path(self.image_path)
                        photo = library.catalog.list_photos()[0]
                        protected_path = library.settings.database_path
                        if settings_type is NestedTrashSettings:
                            protected_path = library.settings.trash_dir / "previous-snapshot.sqlite3"
                            protected_path.write_bytes(b"existing recovery data")
                        library.catalog.connection.execute("UPDATE photos SET preview_path = ? WHERE id = ?", (str(protected_path), photo.id))
                        library.catalog.connection.commit()
                        before = (protected_path.read_bytes(), protected_path.stat().st_mtime_ns)
                        trash_before = set(library.settings.trash_dir.iterdir())
                        with self.assertRaises(ValueError):
                            library.remove_group(photo.group_id) if operation == "group" else library.clear_workspace("CLEAR")
                        self.assertEqual(before, (protected_path.read_bytes(), protected_path.stat().st_mtime_ns))
                        self.assertEqual(trash_before, set(library.settings.trash_dir.iterdir()))
                        self.assertIsNotNone(library.get_photo(photo.id)["metrics"])

    def test_staging_collision_restores_prior_moves_and_preserves_recovery_metadata(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo = library.catalog.list_photos()[0]
            paths = [Path(photo.preview_path), *library.sidecars.paths(photo)]
            before = {path: path.read_bytes() for path in paths}
            rename = Path.rename
            metadata = {}
            collisions = []
            def collide_after_first_move(path, target):
                value = rename(path, target)
                if path.resolve() == paths[0].resolve():
                    recovery = next(library.settings.trash_dir.iterdir())
                    for name in ("catalog.sqlite3", "manifest.json"):
                        metadata[recovery / name] = (recovery / name).read_bytes()
                    manifest = json.loads((recovery / "manifest.json").read_text())
                    second_target = Path(next(item["staged"] for item in manifest["files"] if item["source"] == str(paths[1].resolve())))
                    second_target.write_bytes(b"existing staging destination")
                    collisions.append(second_target)
                return value
            with patch.object(Path, "rename", collide_after_first_move), self.assertRaises(library_module.CleanupError):
                library.remove_group(photo.group_id)
            self.assertEqual(before, {path: path.read_bytes() for path in paths})
            self.assertEqual(metadata, {path: path.read_bytes() for path in metadata})
            self.assertEqual(b"existing staging destination", collisions[0].read_bytes())
            self.assertIsNotNone(library.get_photo(photo.id)["metrics"])
            with closing(sqlite3.connect(next(path for path in metadata if path.name == "catalog.sqlite3"))) as snapshot:
                self.assertEqual(1, snapshot.execute("SELECT COUNT(*) FROM photos").fetchone()[0])

    def test_import_stores_gps_and_a_later_import_backfills_unchanged_files(self):
        base = {"captured_at": None, "camera_id": "ILCE-7CM2:1", "exposure_seconds": None, "raw_warning": None,
                "latitude": None, "longitude": None, "altitude": None}
        with Library(Settings(library_dir=self.library_dir)) as library:
            with patch("lumen.library.read_metadata", return_value=base):
                library.import_path(self.image_path)
            photo = library.catalog.list_photos()[0]
            self.assertIsNone(photo.latitude)
            fix = base | {"latitude": -24.1234, "longitude": 31.5678, "altitude": 312.0}
            with patch("lumen.library.read_metadata", return_value=fix):  # e.g. location was linked after the first import
                library.wait_for_job(library.start_import_job(self.image_path).id)
            photo = library.catalog.get_photo(photo.id)
            self.assertEqual((-24.1234, 31.5678, 312.0), (photo.latitude, photo.longitude, photo.altitude), "an unchanged file still gains its fix")
            self.assertEqual((-24.1234, 31.5678), (library.get_photo(photo.id)["photo"].latitude, library.get_photo(photo.id)["photo"].longitude))

    def test_import_resolves_place_from_the_local_index_and_backfills_unchanged_files(self):
        geonames = self.library_dir.parent / "geonames"
        write_geonames_fixture(geonames)
        base = {"captured_at": None, "camera_id": "ILCE-7CM2:1", "exposure_seconds": None, "raw_warning": None,
                "latitude": -24.74351, "longitude": 26.25732, "altitude": None}
        nowhere = self.image_path.with_name("DSC0002.jpg")
        shutil.copyfile(self.image_path, nowhere)
        nowhere.write_bytes(nowhere.read_bytes() + b"distinct")
        settings = Settings(library_dir=self.library_dir, geonames_dir=geonames)
        with Library(settings) as library:
            def metadata(path):
                return base | ({"latitude": 0.0, "longitude": 0.0} if path.name == "DSC0002.jpg" else {})
            with patch("lumen.library.read_metadata", side_effect=metadata):
                library.import_path(self.image_path.parent)
            madikwe = library.catalog.photo_by_path(str(self.image_path.resolve()))
            self.assertEqual(("Madikwe Game Reserve", "South Africa"), (madikwe.place, madikwe.place_country))
            self.assertEqual((madikwe.place, madikwe.place_country),
                             (library.get_photo(madikwe.id)["photo"].place, library.get_photo(madikwe.id)["photo"].place_country))
            resolved = [event.details for event in library.catalog.events_for(madikwe.id) if event.kind == "place_resolved"]
            self.assertEqual([("Madikwe Game Reserve", "South Africa", False)], [(d["name"], d["country"], d["near"]) for d in resolved])
            empty = library.catalog.photo_by_path(str(nowhere.resolve()))
            self.assertEqual((None, None), (empty.place, empty.place_country), "no place near (0, 0) is no error")
            library.catalog.connection.execute("UPDATE photos SET place = NULL, place_country = NULL WHERE id = ?", (madikwe.id,))
            library.catalog.connection.commit()
            with patch("lumen.library.read_metadata", side_effect=metadata):
                library.wait_for_job(library.start_import_job(self.image_path.parent).id)
            self.assertEqual("Madikwe Game Reserve", library.catalog.get_photo(madikwe.id).place, "an unchanged file gains its place")
            with patch("lumen.library.read_metadata", side_effect=metadata), \
                    patch("lumen.geonames.PlaceIndex.lookup", side_effect=AssertionError("re-resolved")) as lookup:
                library.wait_for_job(library.start_import_job(self.image_path).id)
            lookup.assert_not_called()

    def test_set_place_covers_burst_and_remembers_the_fix(self):
        geonames = self.library_dir.parent / "geonames"
        write_geonames_fixture(geonames)
        self.image_path.unlink()
        for name, stamp in (("c0", "20:00:00"), ("c1", "20:00:01")):
            exif = Image.Exif(); exif[36867] = f"2026:10:22 {stamp}"
            Image.new("RGB", (120, 90), "gray").save(self.source_dir / f"{name}.jpg", exif=exif)
        with Library(Settings(library_dir=self.library_dir, geonames_dir=geonames)) as library:
            library.import_path(self.source_dir)
            photos = {Path(photo.path).stem: photo.id for photo in library.catalog.list_photos()}
            first, second = photos["c0"], photos["c1"]
            library.catalog.update_location(first, latitude=-24.745, longitude=26.257, altitude=None)
            library.catalog.update_place(first, place="Madikwe Game Reserve", country="South Africa")
            library.catalog.save_tags(first, {"subjects": ["lion", "Madikwe Game Reserve", "South Africa"], "suggested": []}, "fast-model")
            result = library.set_place(first, " Our camp ", "South Africa", scope="burst", remember=True)
            self.assertEqual(["lion", "South Africa"], library.catalog.get_tags(first)["data"]["subjects"], "the old place word goes")
            self.assertEqual(sorted([first, second]), sorted(result["photo_ids"]))
            self.assertEqual(("Our camp", "South Africa", True), (result["name"], result["country"], result["remembered"]))
            for photo_id in (first, second):
                photo = library.catalog.get_photo(photo_id)
                self.assertEqual(("Our camp", "South Africa"), (photo.place, photo.place_country))
                edited = [event.details for event in library.catalog.events_for(photo_id) if event.kind == "place_edited"]
                self.assertEqual([{"name": "Our camp", "country": "South Africa", "scope": "burst", "remember": True}], edited)
                self.assertIn("Our camp", library.sidecars.paths(photo)[1].read_text())
            self.assertEqual("manual", library.places.lookup(-24.745, 26.257).source)
            alone = library.set_place(second, "Hide", " ", scope="frame", remember=True)
            self.assertEqual(([second], None, False), (alone["photo_ids"], alone["country"], alone["remembered"]))
            self.assertEqual("Our camp", library.catalog.get_photo(first).place, "a frame edit leaves the burst alone")
            for bad in ({"scope": "all"}, {"name": " "}, {"name": "x" * 81}, {"country": "y" * 61}, {"photo_id": 999}):
                args = {"photo_id": first, "name": "Camp", "country": "", "scope": "frame"} | bad
                with self.assertRaises(ValueError, msg=bad):
                    library.set_place(args.pop("photo_id"), args.pop("name"), args.pop("country"), remember=False, **args)

    def test_set_place_nearby_covers_every_burst_within_the_radius(self):
        geonames = self.library_dir.parent / "geonames"
        write_geonames_fixture(geonames)
        self.image_path.unlink()
        for name, stamp in (("c0", "20:00:00"), ("c1", "20:00:01"), ("c2", "21:00:00"), ("c3", "22:00:00"), ("c4", "23:00:00")):
            exif = Image.Exif(); exif[36867] = f"2026:10:22 {stamp}"
            Image.new("RGB", (120, 90), "gray").save(self.source_dir / f"{name}.jpg", exif=exif)
        with Library(Settings(library_dir=self.library_dir, geonames_dir=geonames)) as library:
            library.import_path(self.source_dir)
            photos = {Path(photo.path).stem: photo.id for photo in library.catalog.list_photos()}
            fixes = {"c0": (-62.0, -58.0), "c1": (-62.0, -58.0), "c2": (-62.03, -58.02), "c3": (-62.1, -58.0)}
            for name, (lat, lon) in fixes.items():
                library.catalog.update_location(photos[name], latitude=lat, longitude=lon, altitude=None)
            result = library.set_place(photos["c2"], "Deception Island", "Antarctica", scope="nearby", remember=False)
            self.assertEqual(sorted(photos[name] for name in ("c0", "c1", "c2")), sorted(result["photo_ids"]),
                             "the default 5 km, across bursts; the 8 km fix and the frame without one stay out")
            for name in ("c0", "c1", "c2"):
                photo = library.catalog.get_photo(photos[name])
                self.assertEqual(("Deception Island", "Antarctica"), (photo.place, photo.place_country))
                self.assertEqual([{"name": "Deception Island", "country": "Antarctica", "scope": "nearby",
                                   "remember": False, "radius_km": 5.0}],
                                 [event.details for event in library.catalog.events_for(photos[name]) if event.kind == "place_edited"])
            self.assertIsNone(library.catalog.get_photo(photos["c3"]).place, "8 km away keeps its own place")
            wider = library.set_place(photos["c2"], "Deception Island", "Antarctica", scope="nearby", remember=False, radius_km=12.0)
            self.assertEqual(sorted(photos[name] for name in ("c0", "c1", "c2", "c3")), sorted(wider["photo_ids"]),
                             "a wider radius reaches the next anchorage")
            with self.assertRaises(ValueError, msg="no fix on this frame"):
                library.set_place(photos["c4"], "Nowhere", "", scope="nearby", remember=False)
            for bad in (0.9, 21.0):
                with self.assertRaises(ValueError, msg=bad):
                    library.set_place(photos["c2"], "Nowhere", "", scope="nearby", remember=False, radius_km=bad)

    def test_set_place_day_fills_same_day_frames_without_gps_or_place(self):
        self.image_path.unlink()
        for name, stamp in (("d0", "2026:10:22 08:00:00"), ("d1", "2026:10:22 17:00:00"), ("d2", "2026:10:22 18:00:00"),
                            ("d3", "2026:10:22 19:00:00"), ("d4", "2026:10:23 08:00:00")):
            exif = Image.Exif(); exif[36867] = stamp
            Image.new("RGB", (120, 90), "gray").save(self.source_dir / f"{name}.jpg", exif=exif)
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            photos = {Path(photo.path).stem: photo.id for photo in library.catalog.list_photos()}
            library.catalog.update_location(photos["d2"], latitude=-62.0, longitude=-58.0, altitude=None)
            library.catalog.update_place(photos["d3"], place="Typed earlier", country=None)
            result = library.set_place(photos["d0"], "Hide", "Botswana", scope="day", remember=False)
            self.assertEqual(sorted([photos["d0"], photos["d1"]]), sorted(result["photo_ids"]),
                             "same day, no GPS, no place; a fix, a typed name and the next day stay out")
            self.assertEqual("Hide", library.catalog.get_photo(photos["d1"]).place)
            self.assertEqual("Typed earlier", library.catalog.get_photo(photos["d3"]).place)
            self.assertIsNone(library.catalog.get_photo(photos["d4"]).place)
            self.assertEqual(["day"], [event.details["scope"] for event in library.catalog.events_for(photos["d1"])
                                       if event.kind == "place_edited"])
            again = library.set_place(photos["d0"], "Hide 2", "", scope="day", remember=False)
            self.assertEqual([photos["d0"]], again["photo_ids"], "this frame is always renamed; filled frames are no longer blank")

    def test_set_location_fills_only_frames_without_a_fix_and_names_only_unnamed_ones(self):
        self.image_path.unlink()
        for name, stamp in (("d0", "2026:10:22 08:00:00"), ("d1", "2026:10:22 08:00:01"), ("d2", "2026:10:22 08:00:02"),
                            ("d3", "2026:10:22 17:00:00"), ("d4", "2026:10:23 08:00:00")):
            exif = Image.Exif(); exif[36867] = stamp
            Image.new("RGB", (120, 90), "gray").save(self.source_dir / f"{name}.jpg", exif=exif)
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            photos = {Path(photo.path).stem: photo.id for photo in library.catalog.list_photos()}
            library.catalog.update_location(photos["d2"], latitude=-62.0, longitude=-58.0, altitude=None)
            library.catalog.update_place(photos["d1"], place="Typed earlier", country=None)
            with patch.object(Library, "_resolve_place") as resolve:
                result = library.set_location(photos["d0"], "33°55.2'S 18°25.2'E", scope="burst")
            self.assertEqual(sorted([photos["d0"], photos["d1"]]), sorted(result["photo_ids"]),
                             "the burst's frames without a fix; the camera's fix stays")
            self.assertAlmostEqual(-33.92, result["latitude"])
            self.assertEqual((-62.0, -58.0), (library.catalog.get_photo(photos["d2"]).latitude, library.catalog.get_photo(photos["d2"]).longitude))
            self.assertAlmostEqual(18.42, library.catalog.get_photo(photos["d1"]).longitude)
            self.assertEqual([photos["d0"]], [call.args[0] for call in resolve.call_args_list], "a typed place name is kept")
            self.assertEqual(["burst"], [event.details["scope"] for event in library.catalog.events_for(photos["d1"])
                                         if event.kind == "location_set"])
            day = library.set_location(photos["d3"], "-33.9, 18.4", scope="day")
            self.assertEqual([photos["d3"]], day["photo_ids"], "the rest of the day already has positions")
            self.assertIsNone(library.catalog.get_photo(photos["d4"]).latitude)
            for photo_id, position, scope, message in (
                    (photos["d2"], "-33.9, 18.4", "frame", "already has a GPS fix"),
                    (photos["d4"], "here", "frame", "^position "),
                    (photos["d4"], "-33.9, 18.4", "nearby", "^scope must be frame, burst or day"),
                    (9999, "-33.9, 18.4", "frame", "unknown photo")):
                with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                    library.set_location(photo_id, position, scope=scope)

    def capture_time_library(self):
        """A library holding `plain.png` (no capture time) and `shot.jpg` (14:30:00 from the camera)."""
        self.image_path.unlink()
        Image.new("RGB", (120, 90), "gray").save(self.source_dir / "plain.png")
        exif = Image.Exif(); exif[36867] = "2026:11:26 14:30:00"
        Image.new("RGB", (120, 90), "navy").save(self.source_dir / "shot.jpg", exif=exif)
        library = Library(Settings(library_dir=self.library_dir))
        self.addCleanup(library.close)
        library.import_path(self.source_dir)
        return library, {Path(photo.path).stem: photo.id for photo in library.catalog.list_photos()}

    def test_set_captured_at_stores_a_typed_time_and_marks_it_typed(self):
        library, ids = self.capture_time_library()
        self.assertIsNone(library.catalog.get_photo(ids["plain"]).captured_at)
        result = library.set_captured_at(ids["plain"], " 2026-11-26 14:30 ")
        photo = library.catalog.get_photo(ids["plain"])
        self.assertEqual({"photo_id": ids["plain"], "captured_at": "2026-11-26T14:30:00", "captured_at_typed": True}, result)
        self.assertEqual(datetime(2026, 11, 26, 14, 30), photo.captured_at)
        self.assertTrue(library.captured_at_typed(photo))
        last = library.catalog.events_for(ids["plain"])[-1]
        self.assertEqual(("captured_at_set", {"captured_at": "2026-11-26T14:30:00"}), (last.kind, last.details))
        library.set_captured_at(ids["plain"], "2026-11-26T14:30:05")  # a typed time can be corrected
        self.assertEqual(datetime(2026, 11, 26, 14, 30, 5), library.catalog.get_photo(ids["plain"]).captured_at)

    def test_set_captured_at_refuses_a_camera_time_and_a_malformed_one(self):
        library, ids = self.capture_time_library()
        with self.assertRaisesRegex(ValueError, "already has a capture time from the camera"):
            library.set_captured_at(ids["shot"], "2026-11-27 09:00")
        shot = library.catalog.get_photo(ids["shot"])
        self.assertEqual((datetime(2026, 11, 26, 14, 30), False), (shot.captured_at, library.captured_at_typed(shot)))
        for text in ("2026-02-30 10:00", "2026-11-26", "2026-11-26 14:30:00+02:00", "2026-11-26T14:30:00Z", "", "yesterday",
                     "2026-11-26 25:00"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "2026-11-26 14:30:00"):
                library.set_captured_at(ids["plain"], text)
        self.assertIsNone(library.catalog.get_photo(ids["plain"]).captured_at)
        with self.assertRaisesRegex(ValueError, "unknown photo ID"):
            library.set_captured_at(999, "2026-11-26 14:30")

    def test_a_typed_capture_time_joins_the_burst_its_time_puts_it_in(self):
        library, ids = self.capture_time_library()
        together = lambda: any({ids["plain"], ids["shot"]} <= {photo["id"] for photo in group["photos"]}
                               for group in library.list_groups())
        self.assertFalse(together())
        library.set_captured_at(ids["plain"], "2026-11-26 14:30:01")
        self.assertTrue(together())

    def test_a_reimport_keeps_a_typed_capture_time_until_the_file_has_one(self):
        library, ids = self.capture_time_library()
        library.set_captured_at(ids["plain"], "2026-11-26 14:30")
        library.import_path(self.source_dir)
        photo = library.catalog.get_photo(ids["plain"])
        self.assertEqual((datetime(2026, 11, 26, 14, 30), True), (photo.captured_at, library.captured_at_typed(photo)))
        read = library_module.read_metadata
        with patch("lumen.library.read_metadata",
                   side_effect=lambda path: read(path) | {"captured_at": "2026-01-02T03:04:05"}):
            library.import_path(self.source_dir)
        photo = library.catalog.get_photo(ids["plain"])
        self.assertEqual((datetime(2026, 1, 2, 3, 4, 5), False), (photo.captured_at, library.captured_at_typed(photo)))

    def test_export_hands_the_pipeline_a_capture_time_only_when_it_was_typed(self):
        library, ids = self.capture_time_library()
        library.set_captured_at(ids["plain"], "2026-11-27 09:00")
        handed = {}

        class Recorder:
            def export_jpeg(self, source, profile=None, **kwargs):
                handed[source.stem] = kwargs["captured_at"]
                raise ValueError("recorded")

        with patch("lumen.library.PipelineRegistry.darktable", return_value=Recorder()):
            library.export_jpegs(library_module.ExportRequest((ids["plain"], ids["shot"]), None))
        self.assertEqual({"plain": datetime(2026, 11, 27, 9, 0), "shot": None}, handed,
                         "a camera's time is the file's to carry; a renderer's stamp must never pass for it")

    def test_a_typed_position_can_be_corrected_where_it_was_typed_and_a_camera_fix_cannot(self):
        self.image_path.unlink()
        for name, stamp in (("d0", "2026:10:22 08:00:00"), ("d1", "2026:10:22 08:00:01"), ("d2", "2026:10:22 08:00:02"),
                            ("d3", "2026:10:22 17:00:00")):
            exif = Image.Exif(); exif[36867] = stamp
            Image.new("RGB", (120, 90), "gray").save(self.source_dir / f"{name}.jpg", exif=exif)
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            photos = {Path(photo.path).stem: photo.id for photo in library.catalog.list_photos()}
            fix = lambda name: (library.catalog.get_photo(photos[name]).latitude, library.catalog.get_photo(photos[name]).longitude)
            library.catalog.update_location(photos["d2"], latitude=-62.0, longitude=-58.0, altitude=None)
            with patch.object(Library, "_resolve_place"):
                library.set_location(photos["d0"], "-1, 1", scope="burst")
                library.set_location(photos["d3"], "-5, 5", scope="frame")
                library.catalog.update_place(photos["d1"], place="Typed earlier", country=None)
                self.assertEqual([True, True, False, True], [library.location_typed(library.catalog.get_photo(photos[name]))
                                                             for name in ("d0", "d1", "d2", "d3")])
                with patch.object(Library, "_resolve_place") as resolve:
                    result = library.set_location(photos["d1"], "-2, 2", scope="day")
            self.assertEqual(sorted([photos["d0"], photos["d1"]]), sorted(result["photo_ids"]),
                             "the wrong position is replaced where it was typed; another typed spot and the camera's stay")
            self.assertEqual([(-2.0, 2.0), (-2.0, 2.0), (-62.0, -58.0), (-5.0, 5.0)], [fix(name) for name in ("d0", "d1", "d2", "d3")])
            self.assertEqual([photos["d0"]], [call.args[0] for call in resolve.call_args_list], "a typed place name is kept")
            with self.assertRaisesRegex(ValueError, "already has a GPS fix from the camera"):
                library.set_location(photos["d2"], "-2, 2", scope="frame")

    def test_online_place_lookup_is_opt_in_and_cached_into_the_index(self):
        geonames = self.library_dir.parent / "geonames"
        write_geonames_fixture(geonames)
        base = {"captured_at": None, "camera_id": "ILCE-7CM2:1", "exposure_seconds": None, "raw_warning": None,
                "latitude": 0.0, "longitude": 0.0, "altitude": None}
        with Library(Settings(library_dir=self.library_dir, geonames_dir=geonames)) as library, \
                patch("lumen.library.read_metadata", return_value=base), \
                patch("urllib.request.urlopen", side_effect=AssertionError("network used while opted out")) as urlopen:
            library.import_path(self.image_path)
            self.assertIsNone(library.catalog.photo_by_path(str(self.image_path.resolve())).place)
        urlopen.assert_not_called()

        def answer(request, timeout):
            return io.BytesIO(json.dumps({"name": "Kaapsehoop", "address": {"country": "South Africa"}}).encode())
        second = self.image_path.with_name("DSC0002.jpg")
        shutil.copyfile(self.image_path, second)
        second.write_bytes(second.read_bytes() + b"distinct")
        settings = Settings(library_dir=self.library_dir, geonames_dir=geonames, geocode_online=True)
        with Library(settings) as library, patch.object(geonames_module, "_last_online_call", None), \
                patch("lumen.geonames.time.sleep"):
            with patch("lumen.library.read_metadata", return_value=base | {"latitude": 10.0, "longitude": 10.0}), \
                    patch("urllib.request.urlopen", side_effect=answer) as urlopen:
                library.import_path(self.image_path)
            urlopen.assert_called_once()
            first = library.catalog.photo_by_path(str(self.image_path.resolve()))
            self.assertEqual(("Kaapsehoop", "South Africa"), (first.place, first.place_country))
            with patch("lumen.library.read_metadata", return_value=base | {"latitude": 10.018, "longitude": 10.0}), \
                    patch("urllib.request.urlopen", side_effect=AssertionError("cached place not reused")) as urlopen:
                library.import_path(second)
            urlopen.assert_not_called()
            self.assertEqual("Kaapsehoop", library.catalog.photo_by_path(str(second.resolve())).place)

    def test_unsupported_raw_is_flagged_at_import_and_the_flag_clears_on_reimport(self):
        warning = "Sony reduced-size lossless raw; darktable cannot decode it"
        metadata = {"captured_at": None, "camera_id": "ILCE-7CM2:1", "exposure_seconds": None, "raw_warning": warning}
        with Library(Settings(library_dir=self.library_dir)) as library:
            with patch("lumen.library.read_metadata", return_value=metadata):
                library.import_path(self.image_path)
            photo = library.catalog.list_photos()[0]
            imported = next(event for event in library.catalog.events_for(photo.id) if event.kind == "imported")
            self.assertEqual(warning, imported.details["raw_warning"])
            self.assertEqual([warning], library.get_photo(photo.id)["warnings"])
            with patch("lumen.library.read_metadata", return_value=metadata | {"raw_warning": None}):
                library.import_path(self.image_path)  # a later decoder fix clears the flag on reimport
            self.assertEqual([], library.get_photo(photo.id)["warnings"])

    def test_split_photo_gives_one_frame_its_own_burst_and_survives_reimport(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            self.burst(library, raw=False)
            (burst,) = library.list_groups()
            ids = [photo["id"] for photo in burst["photos"]]
            for bad in (0, "1", True, 99999):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    library.split_photo(bad)

            result = library.split_photo(ids[1])

            groups = library.list_groups()
            self.assertEqual(2, len(groups))
            alone = next(group for group in groups if [photo["id"] for photo in group["photos"]] == [ids[1]])
            self.assertEqual({"photo_id": ids[1], "group_id": alone["id"], "from_group_id": burst["id"]}, result)
            self.assertEqual(ids[1], alone["automatic_pick_id"])
            self.assertEqual(sorted(ids[:1] + ids[2:]), sorted(photo["id"] for group in groups if group is not alone for photo in group["photos"]))
            events = [event.details for event in library.catalog.events_for(ids[1]) if event.kind == "burst_split"]
            self.assertEqual([{"group_id": alone["id"], "from_group_id": burst["id"]}], events)
            with self.assertRaises(ValueError):
                library.split_photo(ids[1])

            library.import_path(self.source_dir)  # automatic regrouping must honour the split
            after = library.list_groups()
            self.assertEqual(sorted([[ids[1]], sorted(ids[:1] + ids[2:])]), sorted(sorted(photo["id"] for photo in group["photos"]) for group in after))

            library.merge_groups([group["id"] for group in after])  # a merge undoes the split
            self.assertEqual(1, len(library.list_groups()))

    def test_merge_groups_moves_photos_into_earliest_group_and_survives_reimport(self):
        for name in ("DSC0002.jpg", "DSC0003.jpg"):
            Image.new("RGB", (320, 240), (90, 90, 90)).save(self.source_dir / name, quality=95)
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            groups = library.list_groups()
            self.assertEqual(3, len(groups))
            first, second, third = (group["id"] for group in groups)
            third_photo = groups[2]["photos"][0]["id"]
            library.set_pick(third_photo)
            for bad in ([first], [first, first], [first, 99999], [first, "2"], [first, True]):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    library.merge_groups(bad)
            self.assertEqual(3, len(library.list_groups()))

            result = library.merge_groups([third, first, second])

            merged = library.list_groups()
            self.assertEqual([first], [group["id"] for group in merged])
            self.assertEqual({"group_id": first, "merged_group_ids": [second, third], "photo_count": 3,
                              "automatic_pick_id": third_photo}, result)
            self.assertEqual(third_photo, merged[0]["automatic_pick_id"], "the manual pick is kept")
            for item in merged[0]["photos"]:
                events = [event for event in library.catalog.events_for(item["id"]) if event.kind == "groups_merged"]
                self.assertEqual([{"group_id": first, "merged_group_ids": [second, third]}], [event.details for event in events])
                sidecar = json.loads(library.sidecars.paths(library.catalog.get_photo(item["id"]))[0].read_text())
                self.assertEqual(item["id"] == third_photo, sidecar["selection"]["best_in_group"])

            library.import_path(self.source_dir)  # automatic regrouping must honour the manual merge
            after = library.list_groups()
            self.assertEqual([first], [group["id"] for group in after])
            self.assertEqual(3, len(after[0]["photos"]))
            self.assertEqual(third_photo, after[0]["automatic_pick_id"])

    def test_move_photo_joins_another_burst_and_survives_reimport(self):
        seconds = (0, 1, 2, 40, 41)  # bursts A and B at a 20 s gap
        self.write_timed_frames(seconds)
        with Library(Settings(library_dir=self.library_dir, near_duplicate_distance=0)) as library:
            library.import_path(self.source_dir)
            library.set_burst_gap(20)
            source, target = self.group_holding(library, 0), self.group_holding(library, 40)
            moved = library.catalog.photo_by_path(str((self.source_dir / "T01.jpg").resolve())).id
            library.set_pick(moved)

            result = library.move_photo(moved, target)

            self.assertEqual([[0, 2], [1, 40, 41]], self.bursts_of(library, seconds))
            self.assertEqual(target, self.group_holding(library, 1))
            pick = next(group["automatic_pick_id"] for group in library.list_groups() if group["id"] == target)
            self.assertEqual({"photo_id": moved, "group_id": target, "from_group_id": source, "automatic_pick_id": pick}, result)
            self.assertFalse(library.catalog.get_photo(moved).manual_pick)
            events = [event.details for event in library.catalog.events_for(moved) if event.kind == "frame_moved"]
            self.assertEqual([{"group_id": target, "from_group_id": source}], events)

            library.import_path(self.source_dir)  # automatic regrouping must honour the move
            self.assertEqual([[0, 2], [1, 40, 41]], self.bursts_of(library, seconds))

    def test_move_photo_keeps_the_old_burst_together_when_the_frame_bridged_a_gap(self):
        seconds = (0, 15, 30, 59)  # 15 bridges 0 and 30 at a 20 s gap; 59 is a burst of its own
        self.write_timed_frames(seconds)
        with Library(Settings(library_dir=self.library_dir, near_duplicate_distance=0)) as library:
            library.import_path(self.source_dir)
            library.set_burst_gap(20)
            self.assertEqual([[0, 15, 30], [59]], self.bursts_of(library, seconds))
            moved = library.catalog.photo_by_path(str((self.source_dir / "T15.jpg").resolve())).id

            library.move_photo(moved, self.group_holding(library, 59))

            self.assertEqual([[0, 30], [15, 59]], self.bursts_of(library, seconds))
            library.import_path(self.source_dir)
            self.assertEqual([[0, 30], [15, 59]], self.bursts_of(library, seconds))

    def test_move_photo_of_the_anchor_frame_leaves_the_rest_together(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library, raw=False)  # every other frame is merged into the first
            Image.new("RGB", (320, 240), (90, 90, 90)).save(self.source_dir / "DSC0005.jpg", quality=95)
            library.import_path(self.source_dir)
            other = next(group["id"] for group in library.list_groups() if ids[0] not in {p["id"] for p in group["photos"]})

            library.move_photo(ids[0], other)

            shape = sorted(sorted(photo["id"] for photo in group["photos"]) for group in library.list_groups())
            self.assertIn(sorted(ids[1:]), shape)
            self.assertEqual(2, len(shape))
            library.import_path(self.source_dir)
            self.assertEqual(shape, sorted(sorted(photo["id"] for photo in group["photos"]) for group in library.list_groups()))

    def test_move_photo_of_the_last_frame_removes_the_old_burst(self):
        seconds = (0, 40, 41)
        self.write_timed_frames(seconds)
        with Library(Settings(library_dir=self.library_dir, near_duplicate_distance=0)) as library:
            library.import_path(self.source_dir)
            library.set_burst_gap(20)
            source, target = self.group_holding(library, 0), self.group_holding(library, 40)
            moved = library.catalog.photo_by_path(str((self.source_dir / "T00.jpg").resolve())).id

            library.move_photo(moved, target)

            self.assertEqual([[0, 40, 41]], self.bursts_of(library, seconds))
            self.assertNotIn(source, [group["id"] for group in library.list_groups()])

    def test_move_photo_rejects_bad_input(self):
        seconds = (0, 1, 40)
        self.write_timed_frames(seconds)
        with Library(Settings(library_dir=self.library_dir, near_duplicate_distance=0)) as library:
            library.import_path(self.source_dir)
            library.set_burst_gap(20)
            own, other = self.group_holding(library, 0), self.group_holding(library, 40)
            photo = library.catalog.photo_by_path(str((self.source_dir / "T00.jpg").resolve())).id
            before = self.bursts_of(library, seconds)
            for bad_photo, bad_group in ((0, other), ("1", other), (True, other), (99999, other),
                                         (photo, 0), (photo, "2"), (photo, True), (photo, 99999)):
                with self.subTest(photo=bad_photo, group=bad_group), self.assertRaises(ValueError):
                    library.move_photo(bad_photo, bad_group)
            with self.assertRaisesRegex(ValueError, f"photo {photo} is already in burst {own}"):
                library.move_photo(photo, own)
            self.assertEqual(before, self.bursts_of(library, seconds))
            self.assertEqual([], [event for event in library.catalog.events_for(photo) if event.kind == "frame_moved"])

    def write_timed_frames(self, seconds):
        for second in seconds:
            exif = Image.Exif(); exif[36867] = f"2026:10:21 12:00:{second:02d}"
            Image.new("RGB", (320, 240), (90, 90, 90)).save(self.source_dir / f"T{second:02d}.jpg", exif=exif, quality=95)

    def bursts_of(self, library, seconds):
        """Each burst holding any of these frames, as the sorted capture seconds it holds."""
        second_of = {library.catalog.photo_by_path(str((self.source_dir / f"T{s:02d}.jpg").resolve())).id: s for s in seconds}
        return sorted(sorted(second_of[photo["id"]] for photo in group["photos"] if photo["id"] in second_of)
                      for group in library.list_groups() if {photo["id"] for photo in group["photos"]} & set(second_of))

    def group_holding(self, library, second):
        photo_id = library.catalog.photo_by_path(str((self.source_dir / f"T{second:02d}.jpg").resolve())).id
        return next(group["id"] for group in library.list_groups() if photo_id in {photo["id"] for photo in group["photos"]})

    def test_merge_survives_a_wider_burst_gap_that_moves_the_target_start(self):
        seconds = (0, 1, 4, 5, 20, 21)  # bursts A0, A and B at a 2 s gap
        self.write_timed_frames(seconds)
        with Library(Settings(library_dir=self.library_dir, near_duplicate_distance=0)) as library:
            library.import_path(self.source_dir)
            self.assertEqual([[0, 1], [4, 5], [20, 21]], self.bursts_of(library, seconds))
            library.merge_groups([self.group_holding(library, 4), self.group_holding(library, 20)])

            library.set_burst_gap(4)  # A joins A0, so A's first frame is no longer the burst's first
            self.assertEqual([[0, 1, 4, 5, 20, 21]], self.bursts_of(library, seconds))
            library.set_burst_gap(2)
            self.assertEqual([[0, 1], [4, 5, 20, 21]], self.bursts_of(library, seconds))

    def test_chained_merges_survive_a_regroup(self):
        seconds = (0, 1, 4, 5, 20, 21, 40, 41)  # bursts A0, A, B and C at a 2 s gap
        self.write_timed_frames(seconds)
        with Library(Settings(library_dir=self.library_dir, near_duplicate_distance=0)) as library:
            library.import_path(self.source_dir)
            library.merge_groups([self.group_holding(library, 20), self.group_holding(library, 40)])  # C into B
            library.merge_groups([self.group_holding(library, 4), self.group_holding(library, 20)])  # B into A
            # merge_groups rewrites every frame of B, C's included, to A's key; point C back at B's first
            # frame, the chain a merge onto a burst whose own target vanished leaves behind.
            b_first = library.catalog.photo_by_path(str((self.source_dir / "T20.jpg").resolve()))
            c_ids = [library.catalog.photo_by_path(str((self.source_dir / f"T{s}.jpg").resolve())).id for s in (40, 41)]
            library.catalog.connection.executemany("UPDATE photos SET merged_into = ? WHERE id = ?",
                                                   [(_stable_key(b_first), photo_id) for photo_id in c_ids])
            library.catalog.connection.commit()

            library.set_burst_gap(4)
            self.assertEqual([list(seconds)], self.bursts_of(library, seconds))

    def test_merge_into_a_split_frame_survives_a_burst_gap_round_trip(self):
        seconds = (0, 3, 6, 9, 30, 33)  # bursts A and B at a 10 s gap
        self.write_timed_frames(seconds)
        with Library(Settings(library_dir=self.library_dir, near_duplicate_distance=0)) as library:
            library.import_path(self.source_dir)
            library.set_burst_gap(10)
            split = library.catalog.photo_by_path(str((self.source_dir / "T06.jpg").resolve())).id
            library.split_photo(split)
            library.merge_groups([self.group_holding(library, 6), self.group_holding(library, 30)])  # B into the split frame
            shaped = [[0, 3, 9], [6, 30, 33]]
            self.assertEqual(shaped, self.bursts_of(library, seconds))
            for gap in (2, 30, 10):
                library.set_burst_gap(gap)
                self.assertIn([6, 30, 33], self.bursts_of(library, seconds), f"the merge holds at {gap} s")
            self.assertEqual(shaped, self.bursts_of(library, seconds), "back at 10 s, every burst is as it was left")

    def test_splitting_the_frame_a_merge_names_leaves_the_rest_of_the_burst_together(self):
        seconds = (0, 20, 40, 41)  # bursts X, Y and Z at a 2 s gap
        self.write_timed_frames(seconds)
        with Library(Settings(library_dir=self.library_dir, near_duplicate_distance=0)) as library:
            library.import_path(self.source_dir)
            library.merge_groups([self.group_holding(library, 0), self.group_holding(library, 20), self.group_holding(library, 40)])
            # The chain a photographer's merges leave behind: Y names X, and Z names Y (merged after X was once split off).
            frame = lambda second: library.catalog.photo_by_path(str((self.source_dir / f"T{second:02d}.jpg").resolve()))  # noqa: E731
            library.catalog.connection.executemany("UPDATE photos SET merged_into = ? WHERE id = ?",
                                                   [(_stable_key(frame(20)), frame(s).id) for s in (40, 41)])
            library.catalog.connection.commit()
            library.set_burst_gap(2)
            self.assertEqual([list(seconds)], self.bursts_of(library, seconds))

            library.split_photo(frame(0).id)
            self.assertEqual([[0], [20, 40, 41]], self.bursts_of(library, seconds), "the split frame leaves; the rest stay together")
            for gap in (10, 30, 2):
                library.set_burst_gap(gap)
                self.assertEqual([[0], [20, 40, 41]], self.bursts_of(library, seconds), f"and stay so at {gap} s")

    def test_remove_group_stages_only_its_managed_files_and_keeps_originals_and_exports(self):
        second = self.source_dir / "second.jpg"
        Image.new("RGB", (40, 30), "blue").save(second)
        originals = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (self.image_path, second)}
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            selected, retained = library.catalog.list_photos()
            managed = [Path(selected.preview_path), *library.sidecars.paths(selected)]
            before = {path: path.read_bytes() for path in managed}
            unrelated = library.settings.sidecar_dir / f"{selected.id}-unrelated.xmp"
            unrelated.write_bytes(b"unrelated")
            orphan = library.settings.preview_dir / "orphan.jpg"
            orphan.write_bytes(b"orphan")
            output = library.settings.output_dir / "completed.tiff"
            output.write_bytes(b"successful TIFF")
            library.catalog.save_artifact(selected.id, "DSC0001.jpg", selected.fingerprint, "tiff", str(output), {}, "output")

            result = library.remove_group(selected.group_id)

            self.assertIsInstance(result, library_module.CleanupResult)
            self.assertEqual((1, 3), (result.photos_removed, result.files_removed))
            self.assertEqual(library.settings.trash_dir, result.trash_path.parent)
            self.assertRegex(result.trash_path.name, r"^\d{8}T\d{6}\.\d{6}Z")
            self.assertEqual(result.trash_path / "catalog.sqlite3", result.snapshot_path)
            self.assertTrue(result.snapshot_path.is_file())
            with closing(sqlite3.connect(result.snapshot_path)) as snapshot:
                self.assertEqual(2, snapshot.execute("SELECT COUNT(*) FROM photos").fetchone()[0])
            for path, content in before.items():
                self.assertFalse(path.exists())
                self.assertEqual(content, (result.trash_path / "files" / path.relative_to(library.settings.library_dir)).read_bytes())
            self.assertEqual([retained.id], [photo.id for photo in library.catalog.list_photos()])
            self.assertEqual([retained.group_id], [group["id"] for group in library.list_groups()])
            self.assertTrue(Path(retained.preview_path).is_file())
            self.assertTrue(all(path.is_file() for path in library.sidecars.paths(retained)))
            self.assertIsNone(library.catalog.list_artifacts()[0].photo_id)
            self.assertEqual(b"successful TIFF", output.read_bytes())
            self.assertEqual(b"unrelated", unrelated.read_bytes())
            self.assertEqual(b"orphan", orphan.read_bytes())
        self.assertEqual(originals, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in originals})

    def test_shared_preview_is_retained_until_last_reference_is_removed(self):
        second = self.source_dir / "copy.jpg"
        second.write_bytes(self.image_path.read_bytes())
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            first, last = library.catalog.list_photos()
            preview = Path(first.preview_path)
            self.assertEqual(first.preview_path, last.preview_path)
            before = preview.read_bytes()

            first_result = library.remove_group(first.group_id)

            self.assertEqual(2, first_result.files_removed)
            self.assertEqual(before, preview.read_bytes())
            self.assertIsNotNone(library.get_photo(last.id))
            last_result = library.remove_group(last.group_id)
            self.assertEqual(3, last_result.files_removed)
            self.assertEqual(before, (last_result.trash_path / "files" / "previews" / preview.name).read_bytes())
            self.assertFalse(preview.exists())

    def test_clear_workspace_removes_all_selected_rows_including_empty_groups_and_ungrouped_photos(self):
        second = self.source_dir / "second.jpg"
        Image.new("RGB", (40, 30), "blue").save(second)
        originals = {path: path.read_bytes() for path in (self.image_path, second)}
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            photos = library.catalog.list_photos()
            library.catalog.connection.execute("UPDATE photos SET group_id = NULL WHERE id = ?", (photos[1].id,))
            library.catalog.connection.commit()
            output = library.settings.output_dir / "completed.jpg"
            output.write_bytes(b"successful JPEG")
            library.catalog.save_artifact(photos[0].id, "DSC0001.jpg", photos[0].fingerprint, "jpeg", str(output), {}, "output")

            result = library.clear_workspace("CLEAR")

            self.assertEqual((2, 6), (result.photos_removed, result.files_removed))
            for table in ("photos", "photo_groups", "metrics", "tags", "provenance"):
                self.assertEqual(0, library.catalog.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            self.assertIsNone(library.catalog.list_artifacts()[0].photo_id)
            self.assertEqual(b"successful JPEG", output.read_bytes())
            empty = library.clear_workspace("CLEAR")
            self.assertEqual((0, 0), (empty.photos_removed, empty.files_removed))
            self.assertNotEqual(result.trash_path, empty.trash_path)
            self.assertTrue(empty.snapshot_path.is_file())
        self.assertEqual(originals, {path: path.read_bytes() for path in originals})

    def test_cleanup_records_cleared_fingerprints_in_the_ledger(self):
        Image.new("RGB", (40, 30), "blue").save(self.source_dir / "second.jpg")
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            selected, retained = library.catalog.list_photos()
            library.remove_group(selected.group_id)
            self.assertEqual({selected.fingerprint}, library.catalog.cleared_fingerprints())
            library.clear_workspace("CLEAR")
            self.assertEqual({selected.fingerprint, retained.fingerprint}, library.catalog.cleared_fingerprints())

    def test_seed_cleared_from_trash_reads_cleared_frames_and_skips_unreadable_snapshots(self):
        Image.new("RGB", (40, 30), "blue").save(self.source_dir / "second.jpg")
        with Library(Settings(library_dir=self.root / "other")) as other:
            other.import_path(self.source_dir)
            selected, retained = other.catalog.list_photos()
            partial = other.remove_group(selected.group_id)
            full = other.clear_workspace("CLEAR")
        with Library(Settings(library_dir=self.library_dir)) as library:
            trash = library.settings.trash_dir
            shutil.copytree(full.trash_path, trash / full.trash_path.name)
            (trash / "20261024T000000.000000Z-empty").mkdir()
            (trash / "20261024T000000.000000Z-empty" / "catalog.sqlite3").touch()
            legacy = trash / "20261024T000001.000000Z-legacy"
            legacy.mkdir()
            with closing(sqlite3.connect(legacy / "catalog.sqlite3")) as connection:
                connection.execute("CREATE TABLE photos (id INTEGER PRIMARY KEY, path TEXT)")
                connection.execute("INSERT INTO photos (id, path) VALUES (1, '/x.ARW')")
                connection.commit()
            (legacy / "manifest.json").write_text(json.dumps({"photo_ids": [1], "group_ids": [], "files": []}))

            self.assertEqual({"snapshots": 1, "skipped": 2, "added": 1}, library.seed_cleared_from_trash())
            self.assertEqual({retained.fingerprint}, library.catalog.cleared_fingerprints())
            cleared_at = library.catalog.connection.execute("SELECT cleared_at FROM cleared_fingerprints").fetchone()[0]
            self.assertEqual(full.trash_path.name.split("-", 1)[0], cleared_at)
            self.assertEqual({"snapshots": 1, "skipped": 2, "added": 0}, library.seed_cleared_from_trash())

            # A group removal snapshots the whole catalog; only the frames it removed count as cleared.
            shutil.copytree(partial.trash_path, trash / partial.trash_path.name)
            self.assertEqual({"snapshots": 2, "skipped": 2, "added": 1}, library.seed_cleared_from_trash())
            self.assertEqual({selected.fingerprint, retained.fingerprint}, library.catalog.cleared_fingerprints())

    def _two_bursts_half_cleared(self, library):
        """Burst A (2 frames) fully in the ledger, burst B (3 frames) with one frame in it; returns (A ids, B ids, cleared B id)."""
        self.image_path.unlink()
        for name, stamp in (("a0", "20:00:00"), ("a1", "20:00:01"), ("b0", "21:00:00"), ("b1", "21:00:01"), ("b2", "21:00:02")):
            exif = Image.Exif(); exif[36867] = f"2026:10:22 {stamp}"
            Image.new("RGB", (120, 90), "gray").save(self.source_dir / f"{name}.jpg", exif=exif)
        library.import_path(self.source_dir)
        photos = {Path(photo.path).stem: photo for photo in library.catalog.list_photos()}
        self.assertEqual(2, len(library.catalog.list_group_ids()))
        library.catalog.record_cleared([photos[name].fingerprint for name in ("a0", "a1", "b1")], "2026-10-23T00:00:00+00:00")
        return [photos["a0"].id, photos["a1"].id], [photos[name].id for name in ("b0", "b1", "b2")], photos["b1"].id

    def test_remove_cleared_removes_ledger_frames_and_reranks_partial_bursts(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            burst_a, burst_b, cleared_b = self._two_bursts_half_cleared(library)
            self.assertEqual({"frames": 3, "batches": 1, "seed": {"snapshots": 0, "skipped": 0, "added": 0}},
                             library.cleared_in_catalog())

            result = library.remove_cleared()

            self.assertEqual(3, result.photos_removed)
            self.assertTrue(result.snapshot_path.is_file())
            manifest = json.loads((result.trash_path / "manifest.json").read_text())
            self.assertEqual(sorted([*burst_a, cleared_b]), sorted(manifest["photo_ids"]))
            survivors = [photo_id for photo_id in burst_b if photo_id != cleared_b]
            self.assertEqual(survivors, sorted(photo.id for photo in library.catalog.list_photos()))
            (group_id,) = library.catalog.list_group_ids()
            self.assertEqual(survivors, sorted(library.catalog.group_photo_ids(group_id)))
            pick = library.catalog.connection.execute(
                "SELECT automatic_pick_id FROM photo_groups WHERE id = ?", (group_id,)).fetchone()[0]
            self.assertIn(pick, survivors)
            self.assertEqual({"frames": 0, "batches": 0}, {key: value for key, value in library.cleared_in_catalog().items() if key != "seed"})
            with self.assertRaisesRegex(ValueError, "no previously cleared frames in the catalog"):
                library.remove_cleared()

    def test_clear_requires_exact_confirmation_without_any_mutation(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            before = {path.relative_to(self.library_dir): path.read_bytes() for path in self.library_dir.rglob("*") if path.is_file()}
            for confirmation in ("", "clear", " CLEAR", "CLEAR\n", None, True):
                with self.subTest(confirmation=confirmation), self.assertRaises(ValueError):
                    library.clear_workspace(confirmation)
            self.assertEqual(before, {path.relative_to(self.library_dir): path.read_bytes() for path in self.library_dir.rglob("*") if path.is_file()})
            self.assertEqual([], list(library.settings.trash_dir.iterdir()))
            self.assertEqual(1, len(library.catalog.list_photos()))

    def test_missing_group_is_rejected_before_snapshot_or_file_changes(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            with self.assertRaises(ValueError):
                library.remove_group(99999)
            self.assertEqual([], list(library.settings.trash_dir.iterdir()))
            self.assertEqual(1, len(library.catalog.list_photos()))

    def test_cleanup_move_failure_restores_already_staged_files_and_usable_rows(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo = library.catalog.list_photos()[0]
            paths = [Path(photo.preview_path), *library.sidecars.paths(photo)]
            before = {path: path.read_bytes() for path in paths}
            rename = Path.rename
            def fail_second(path, target):
                if path.resolve() == paths[1].resolve():
                    raise OSError("injected move failure")
                return rename(path, target)
            with patch.object(Path, "rename", fail_second), self.assertRaisesRegex(library_module.CleanupError, "injected move failure"):
                library.remove_group(photo.group_id)
            self.assertEqual(before, {path: path.read_bytes() for path in paths})
            self.assertIsNotNone(library.get_photo(photo.id)["metrics"])
            self.assertEqual([photo.id], library.keeper_ids())
            self.assertTrue(next(library.settings.trash_dir.iterdir()).joinpath("catalog.sqlite3").is_file())

    def test_cleanup_database_failure_restores_all_staged_files_and_dependents(self):
        for operation in ("group", "workspace"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as directory:
                with Library(Settings(library_dir=Path(directory))) as library:
                    library.import_path(self.image_path)
                    photo = library.catalog.list_photos()[0]
                    library.catalog.save_tags(photo.id, {"subjects": ["bird"]}, "test")
                    library.catalog.connection.execute("CREATE TRIGGER fail_delete AFTER DELETE ON photos BEGIN SELECT RAISE(ABORT, 'injected database failure'); END")
                    library.catalog.connection.commit()
                    paths = [Path(photo.preview_path), *library.sidecars.paths(photo)]
                    before = {path: path.read_bytes() for path in paths}
                    with self.assertRaisesRegex(library_module.CleanupError, "injected database failure") as caught:
                        library.remove_group(photo.group_id) if operation == "group" else library.clear_workspace("CLEAR")
                    self.assertIsInstance(caught.exception.__cause__, sqlite3.IntegrityError)
                    self.assertTrue(caught.exception.recovery_complete)
                    self.assertEqual(before, {path: path.read_bytes() for path in paths})
                    self.assertIsNotNone(library.get_photo(photo.id)["metrics"])
                    self.assertEqual(["bird"], library.catalog.get_tags(photo.id)["data"]["subjects"])
                    self.assertEqual([photo.id], library.keeper_ids())

    def test_snapshot_failure_never_stages_files_or_deletes_rows(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo = library.catalog.list_photos()[0]
            paths = [Path(photo.preview_path), *library.sidecars.paths(photo)]
            before = {path: path.read_bytes() for path in paths}
            with patch.object(library.catalog, "backup", side_effect=OSError("snapshot unavailable"), create=True), self.assertRaisesRegex(library_module.CleanupError, "snapshot unavailable"):
                library.remove_group(photo.group_id)
            self.assertEqual(before, {path: path.read_bytes() for path in paths})
            self.assertIsNotNone(library.get_photo(photo.id))

    def test_cleanup_snapshot_database_failure_preserves_recovery_context(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo = library.catalog.list_photos()[0]
            managed = {path: path.read_bytes() for path in (Path(photo.preview_path), *library.sidecars.paths(photo))}
            failure = sqlite3.OperationalError("snapshot database unavailable")
            with patch.object(library.catalog, "backup", side_effect=failure), self.assertRaisesRegex(RuntimeError, "snapshot database unavailable") as caught:
                library.remove_group(photo.group_id)
            error = caught.exception
            self.assertIs(failure, error.__cause__)
            self.assertTrue(error.recovery_path.is_dir())
            self.assertIsNone(error.snapshot_path)
            self.assertTrue(error.recovery_complete)
            self.assertEqual(managed, {path: path.read_bytes() for path in managed})
            self.assertIsNotNone(library.get_photo(photo.id)["metrics"])

    def test_cleanup_reraises_interrupts_and_programming_errors_after_restoration(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo = library.catalog.list_photos()[0]
            managed = {path: path.read_bytes() for path in (Path(photo.preview_path), *library.sidecars.paths(photo))}
            for failure in (KeyboardInterrupt(), SystemExit(3), TypeError("programming defect"), sqlite3.ProgrammingError("invalid database operation")):
                with self.subTest(failure=type(failure).__name__), patch.object(library.catalog, "delete_photos", side_effect=failure), self.assertRaises(type(failure)) as caught:
                    library.remove_group(photo.group_id)
                self.assertIs(failure, caught.exception)
                self.assertEqual(managed, {path: path.read_bytes() for path in managed})
                self.assertIsNotNone(library.get_photo(photo.id)["metrics"])

    def test_cleanup_rejects_preview_outside_managed_directory(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo = library.catalog.list_photos()[0]
            library.catalog.connection.execute("UPDATE photos SET preview_path = ? WHERE id = ?", (str(self.image_path), photo.id))
            library.catalog.connection.commit()
            before = self.image_path.read_bytes()
            with self.assertRaises(ValueError):
                library.remove_group(photo.group_id)
            self.assertEqual(before, self.image_path.read_bytes())
            self.assertIsNotNone(library.get_photo(photo.id))
            self.assertEqual([], list(library.settings.trash_dir.iterdir()))

    def test_export_without_catalog_tags_keeps_rendered_xmp_description_and_keywords(self):
        rendered = self.source_dir / "rendered.tif"
        Image.new("RGB", (30, 20), "blue").save(rendered)
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(rendered)
            photo_id = library.catalog.list_photos()[0].id
            pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
            def render(command, **kwargs):
                if command[1:] == ["--version"]:
                    return self.export_runner(command, **kwargs)
                if command[0].endswith("exiftool"):
                    return subprocess.CompletedProcess(command, 0, "", "")
                packet = b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:description><rdf:Alt><rdf:li xml:lang="x-default">Rendered caption</rdf:li></rdf:Alt></dc:description><dc:subject><rdf:Bag><rdf:li>bird</rdf:li></rdf:Bag></dc:subject></rdf:Description></rdf:RDF>'
                Image.new("RGB", (30, 20), "blue").save(command[-8], format="TIFF", tiffinfo={700: packet}, icc_profile=ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
                return subprocess.CompletedProcess(command, 0, "", "")
            with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch("lumen.pipelines.subprocess.run", side_effect=render):
                result = library.export_jpegs(library_module.ExportRequest((photo_id,), None))[0]
            self.assertTrue(result.success, result.message)
            with Image.open(result.output) as image:
                self.assertEqual("Rendered caption", image.getexif()[270])
                self.assertEqual("bird\0", image.getexif()[40094].decode("utf-16le"))
                self.assertEqual(0, image.getexif()[18246], "the stored rating, not a keeper default")

    def test_export_cleanup_failure_removes_only_owned_collision_output(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            library.settings.jpeg_output_dir.mkdir()
            existing = library.settings.jpeg_output_dir / "DSC0001-lumen.jpg"
            existing.write_bytes(b"existing export")
            temporary_directory = tempfile.TemporaryDirectory
            workspaces = []
            register_cleanup = self.addCleanup
            class CleanupFailure(temporary_directory):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    workspaces.append(self)
                    register_cleanup(temporary_directory.cleanup, self)
                def cleanup(self):
                    raise OSError("injected workspace cleanup failure")
            pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
            with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch("lumen.pipelines.subprocess.run", side_effect=self.export_runner), patch("lumen.pipelines.tempfile.TemporaryDirectory", CleanupFailure):
                result = library.export_jpegs(library_module.ExportRequest((photo_id,), None))[0]
            self.assertFalse(result.success)
            self.assertIn("injected workspace cleanup failure", result.message)
            self.assertEqual(b"existing export", existing.read_bytes())
            self.assertEqual([existing], list(library.settings.jpeg_output_dir.rglob("*.jpg")))
            self.assertTrue(workspaces)
            self.assertTrue(all(not Path(work.name).exists() for work in workspaces))
            self.assertEqual([], library.catalog.list_artifacts())
            self.assertFalse(any(event.kind == "exported" for event in library.catalog.events_for(photo_id)))

    def export_runner(self, command, **kwargs):
        if command[1:] == ["--version"]:
            return subprocess.CompletedProcess(command, 0, "darktable 5.2", "")
        if command[0].endswith("exiftool"):
            return subprocess.CompletedProcess(command, 0, "", "")
        Image.new("RGB", (320, 240), "red").save(command[-8], format="TIFF", icc_profile=ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
        return subprocess.CompletedProcess(command, 0, "", "")

    def os_version_runner(self, command, **kwargs):
        """The raw-developer route probes the OS version and transplants the MakerNote and IPTC; nothing else."""
        if command[0].endswith("exiftool"):
            return subprocess.CompletedProcess(command, 0, "", "")
        self.assertTrue(command[0].endswith("sw_vers"), f"nothing but the OS probe may run: {command}")
        return subprocess.CompletedProcess(command, 0, "26.5.1", "")

    def raw_export_frame(self, library, develop=None):
        """Import the fixture, then let the catalog see it as the raw it stands in for: export routes on the suffix."""
        library.import_path(self.image_path)
        photo_id = library.catalog.list_photos()[0].id
        raw = self.image_path.rename(self.image_path.with_suffix(".ARW"))
        with library.catalog.connection:
            library.catalog.connection.execute("UPDATE photos SET path = ?, format = 'ARW' WHERE id = ?",
                                               (str(raw.resolve()), photo_id))
        if develop is not None:
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(photo_id, develop)
        return photo_id

    def install_raw_developer(self, library):
        """Stand in for what `scripts/bootstrap.sh` compiles; the render itself is patched out."""
        library.settings.raw_developer_path.parent.mkdir(parents=True, exist_ok=True)
        library.settings.raw_developer_path.touch()

    def raw_export(self, library, request, calls=None):
        pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir,
                                     raw_developer=library.settings.raw_developer_path)
        with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), \
                patch("lumen.pipelines.render_raw", side_effect=render_raw_stub([] if calls is None else calls)), \
                patch("lumen.pipelines.subprocess.run", side_effect=self.os_version_runner):
            return library.export_jpegs(request)

    def test_export_records_the_develop_settings_in_provenance(self):
        calls = []
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.raw_export_frame(library, DevelopSettings({"exposure_ev": 0.5, "contrast": 0.3}))
            self.install_raw_developer(library)
            result = self.raw_export(library, library_module.ExportRequest((photo_id,), None), calls)[0]
            self.assertTrue(result.success, result.message)
            self.assertEqual("coreimage", result.artifact.settings["decoder"])
            self.assertEqual({"exposure_ev": 0.5, "contrast": 0.3}, result.artifact.settings["develop"])
            self.assertEqual({"exposure_ev": 0.5, "contrast": 0.3}, calls[0]["settings"])
            exported = next(event for event in library.catalog.events_for(photo_id) if event.kind == "exported")
            self.assertEqual({"exposure_ev": 0.5, "contrast": 0.3}, exported.details["develop"])
            sidecar = json.loads(next(library.settings.sidecar_dir.glob("*.lumen.json")).read_text())
            self.assertEqual({"exposure_ev": 0.5, "contrast": 0.3}, sidecar["artifacts"][0]["settings"]["develop"])

    def test_keep_original_produces_two_outputs_with_distinct_names(self):
        self.assertFalse(library_module.ExportRequest((1,)).keep_original)
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.raw_export_frame(library, DevelopSettings({"exposure_ev": 0.5}))
            self.install_raw_developer(library)
            result = self.raw_export(library, library_module.ExportRequest((photo_id,), None, keep_original=True))[0]
            self.assertTrue(result.success, result.message)
            self.assertEqual({"DSC0001-lumen.jpg", "DSC0001-lumen-original.jpg"},
                             {path.name for path in library.settings.jpeg_output_dir.rglob("*.jpg")})
            self.assertEqual("DSC0001-lumen.jpg", Path(result.output).name)
            artifacts = library.catalog.list_artifacts()
            self.assertEqual([{"exposure_ev": 0.5}, None], [artifact.settings["develop"] for artifact in artifacts])
            exported = [event for event in library.catalog.events_for(photo_id) if event.kind == "exported"]
            self.assertEqual([artifact.id for artifact in artifacts],
                             [event.details["artifact_id"] for event in exported])

    def test_keep_original_names_the_companion_per_preset(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.raw_export_frame(library, DevelopSettings({"exposure_ev": 0.5}))
            self.install_raw_developer(library)
            request = library_module.ExportRequest((photo_id,), None, "web", keep_original=True)
            result = self.raw_export(library, request)[0]
            self.assertTrue(result.success, result.message)
            names = {path.name for path in library.settings.jpeg_output_dir.rglob("*.jpg")}
            self.assertIn("DSC0001-lumen-web-original.jpg", names)
            self.assertEqual({"DSC0001-lumen-web.jpg", "DSC0001-lumen-web-original.jpg"}, names)

    def test_keep_original_does_nothing_for_a_frame_with_no_develop_settings(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.raw_export_frame(library)
            self.install_raw_developer(library)
            photo = library.catalog.get_photo(photo_id)
            for stored in (None, DevelopSettings({})):  # Empty settings mean undeveloped, as everywhere else.
                with self.subTest(stored=stored):
                    if stored is not None:
                        library.catalog.save_develop(photo_id, stored, photo.fingerprint)
                    request = library_module.ExportRequest((photo_id,), None, keep_original=True)
                    result = self.raw_export(library, request)[0]
                    self.assertTrue(result.success, result.message)
                    self.assertEqual({"DSC0001-lumen.jpg"}, {path.name for path in library.settings.jpeg_output_dir.rglob("*.jpg")})
                    self.assertEqual([None], [artifact.settings["develop"] for artifact in library.catalog.list_artifacts()])
                    Path(result.output).unlink()  # The next pass must land on the same name, not a collision suffix.
                    library.catalog.discard_export(result.artifact.id)

    def test_export_refuses_with_an_actionable_message_when_raw_developer_is_missing(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.raw_export_frame(library)
            self.assertFalse(library.settings.raw_developer_path.exists())
            with patch("lumen.library.PipelineRegistry.darktable", side_effect=AssertionError("render attempted")):
                for start in (library.export_jpegs, library.start_export_job):
                    with self.subTest(start=start.__name__), self.assertRaises(ValueError) as refusal:
                        start(library_module.ExportRequest((photo_id,), None))
                    self.assertIn("scripts/bootstrap.sh", str(refusal.exception))
            self.assertFalse(library.settings.jpeg_output_dir.exists())

    @staticmethod
    def no_darktable(name):
        """`find_tool` on a Mac without darktable; exiftool's runs are faked by the runner."""
        return None if name == "darktable-cli" else f"/opt/fake/{name}"

    def test_export_without_darktable_renders_a_raw_and_a_camera_jpeg(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            raw_id = self.raw_export_frame(library)
            jpeg_path = self.source_dir / "DSC0002.jpg"
            Image.new("RGB", (30, 20), "blue").save(jpeg_path)
            library.import_path(jpeg_path)
            camera_id = next(photo.id for photo in library.catalog.list_photos() if photo.id != raw_id)
            self.install_raw_developer(library)
            with patch("lumen.pipelines.find_tool", side_effect=self.no_darktable), \
                    patch("lumen.pipelines.render_raw", side_effect=render_raw_stub([])), \
                    patch("lumen.pipelines.subprocess.run", side_effect=self.os_version_runner):
                results = library.export_jpegs(library_module.ExportRequest((raw_id, camera_id), None))
            self.assertTrue(all(result.success for result in results), [result.message for result in results])
            self.assertEqual(["coreimage", "camera"], [result.artifact.settings["decoder"] for result in results])

    def test_export_with_a_profile_and_no_darktable_says_how_to_add_it(self):
        profile = self.root / "look.xmp"
        profile.write_text("<x:xmpmeta/>")
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.raw_export_frame(library)
            with patch("lumen.pipelines.find_tool", side_effect=self.no_darktable), \
                    patch("lumen.pipelines.subprocess.run", side_effect=AssertionError("nothing may run")):
                result = library.export_jpegs(library_module.ExportRequest((photo_id,), profile))[0]
            self.assertFalse(result.success)
            self.assertEqual("this export needs darktable, which is not installed: add it from Set Up Lumen… in the "
                             "Lumen menu, or run scripts/bootstrap.sh in a checkout", result.message)
            self.assertEqual([], library.catalog.list_artifacts())

    def test_keepers_export_job_without_darktable_exports_a_camera_jpeg(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            library.set_rating(library.catalog.list_photos()[0].id, 4)
            with patch("lumen.pipelines.find_tool", side_effect=self.no_darktable), \
                    patch("lumen.pipelines.subprocess.run", side_effect=self.os_version_runner):
                job = library.start_export_job(library_module.ExportRequest(tuple(library.keeper_ids()), None))
                self.assertTrue(library.wait_for_job(job.id, 10))
            status = library.job_status(job.id)
            self.assertEqual(("succeeded", {"exported": 1, "failed": 0, "skipped": 0}), (status["status"], status["result"]))

    def test_export_records_artifact_and_sidecar_provenance(self):
        self.assertTrue(hasattr(library_module, "ExportRequest"), "ExportRequest is missing")
        before = (self.image_path.read_bytes(), self.image_path.stat().st_mtime_ns)
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo = library.catalog.list_photos()[0]
            self.assertEqual([photo.id], library.keeper_ids())
            pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
            with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch("lumen.pipelines.subprocess.run", side_effect=self.export_runner):
                results = library.export_jpegs(library_module.ExportRequest((photo.id,), None))
            self.assertTrue(results[0].success, results[0].message)
            artifacts = library.catalog.list_artifacts()
            self.assertEqual(1, len(artifacts))
            artifact = artifacts[0]
            self.assertTrue(Path(artifact.path).is_file())
            self.assertEqual("jpeg", artifact.kind)
            self.assertEqual(photo.fingerprint, artifact.source_fingerprint)
            self.assertEqual("lossless", artifact.settings["quality"], "a full export of a camera JPEG is the camera's bytes")
            self.assertEqual("sRGB", artifact.settings["color_space"])
            self.assertTrue(artifact.settings["include_gps"])
            self.assertEqual(("camera", f"Pillow {Image.__version__}", []),
                             (artifact.settings["decoder"], artifact.settings["tool_version"], artifact.settings["command"]))
            self.assertEqual(64, len(artifact.output_fingerprint))
            sidecar = json.loads(next(library.settings.sidecar_dir.glob("*.lumen.json")).read_text())
            self.assertEqual(artifact.path, sidecar["artifacts"][0]["path"])
            event = next(event for event in sidecar["provenance"] if event["kind"] == "exported")
            self.assertEqual(artifact.output_fingerprint, event["details"]["output_fingerprint"])
            self.assertEqual(artifact.settings["command"], event["details"]["command"])
        self.assertEqual(before, (self.image_path.read_bytes(), self.image_path.stat().st_mtime_ns))

    def test_export_records_preset_in_artifact_settings_sidecar_and_event(self):
        self.assertEqual("full", library_module.ExportRequest((1,)).preset)
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo = library.catalog.list_photos()[0]
            with patch("lumen.library.PipelineRegistry.darktable", side_effect=AssertionError("render attempted")):
                with self.assertRaises(ValueError):
                    library.export_jpegs(library_module.ExportRequest((photo.id,), None, "x"))
            pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
            with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch("lumen.pipelines.subprocess.run", side_effect=self.export_runner):
                result = library.export_jpegs(library_module.ExportRequest((photo.id,), None, "share"))[0]
            self.assertTrue(result.success, result.message)
            self.assertEqual(f"{self.image_path.stem}-lumen-share.jpg", Path(result.artifact.path).name)
            expected = {"preset": "share", "quality": 85, "long_edge": 2048, "include_gps": False}
            self.assertEqual(expected, {key: result.artifact.settings[key] for key in expected})
            sidecar = json.loads(next(library.settings.sidecar_dir.glob("*.lumen.json")).read_text())
            self.assertEqual(expected, {key: sidecar["artifacts"][0]["settings"][key] for key in expected})
            event = next(event for event in sidecar["provenance"] if event["kind"] == "exported")
            self.assertEqual(expected, {key: event["details"][key] for key in expected})

    def test_export_lands_in_a_folder_named_for_the_capture_date_unless_the_photographer_opts_out(self):
        self.assertTrue(library_module.ExportRequest((1,)).dated_folder)
        metadata = {"captured_at": "2026-10-18T19:04:11", "camera_id": "ILCE-7CM2:1", "exposure_seconds": None,
                    "raw_warning": None, "latitude": None, "longitude": None, "altitude": None}
        with Library(Settings(library_dir=self.library_dir)) as library:
            with patch("lumen.library.read_metadata", return_value=metadata):
                library.import_path(self.image_path)
            undated = self.source_dir / "DSC0002.jpg"
            Image.new("RGB", (320, 240), (90, 90, 90)).save(undated, quality=95)
            with patch("lumen.library.read_metadata", return_value=metadata | {"captured_at": None}):
                library.import_path(undated)
            taken, nowhere = sorted(library.catalog.list_photos(), key=lambda photo: photo.path)
            jpeg = library.settings.jpeg_output_dir.resolve()
            pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
            with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch("lumen.pipelines.subprocess.run", side_effect=self.export_runner):
                dated, unknown = library.export_jpegs(library_module.ExportRequest((taken.id, nowhere.id), None))
                loose = library.export_jpegs(library_module.ExportRequest((taken.id,), None, dated_folder=False))[0]
            self.assertTrue(all(result.success for result in (dated, unknown, loose)),
                            f"{dated.message}; {unknown.message}; {loose.message}")
            self.assertEqual(jpeg / "Oct-18-2026" / "DSC0001-lumen.jpg", dated.output, "the day it was taken, not today")
            self.assertEqual(jpeg / "Unknown-Date" / "DSC0002-lumen.jpg", unknown.output)
            self.assertEqual(jpeg / "DSC0001-lumen.jpg", loose.output)
            self.assertEqual(str(dated.output), library.catalog.list_artifacts()[0].path)
            with patch("lumen.library.PipelineRegistry.darktable", side_effect=AssertionError("render attempted")), \
                    self.assertRaisesRegex(ValueError, "dated_folder must be true or false"):
                library.export_jpegs(library_module.ExportRequest((taken.id,), None, dated_folder="yes"))

    def test_export_validates_watermark_before_any_job_and_passes_it_to_the_pipeline(self):
        self.assertIsNone(library_module.ExportRequest((1,)).watermark)
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo = library.catalog.list_photos()[0]
            with patch("lumen.library.PipelineRegistry.darktable", side_effect=AssertionError("render attempted")):
                for bad in ("   ", "x" * 81, "a\tb"):
                    with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "watermark must be 1 to 80 printable characters"):
                        library.start_export_job(library_module.ExportRequest((photo.id,), None, "web", bad))
                self.assertEqual([], library.catalog.list_jobs())
            pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
            with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch("lumen.pipelines.subprocess.run", side_effect=self.export_runner):
                result = library.export_jpegs(library_module.ExportRequest((photo.id,), None, "web", "\u00a9 N. David"))[0]
            self.assertTrue(result.success, result.message)
            self.assertEqual(f"{self.image_path.stem}-lumen-web.jpg", Path(result.artifact.path).name)
            self.assertEqual(("web", True), (result.artifact.settings["preset"], result.artifact.settings["watermark"]))
            self.assertNotIn("N. David", json.dumps(result.artifact.settings))

    def test_expand_search_puts_the_query_first_and_dedupes_terms(self):
        class FakeTagger:
            def expand_query(self, query, vocabulary):
                self.seen = (query, vocabulary)
                return ["Seabirds", "tern", "TERN", "gull"]

        tagger = FakeTagger()
        with Library(Settings(library_dir=self.library_dir)) as library:
            result = library.expand_search("  seabirds ", tagger)
            self.assertEqual({"query": "seabirds", "terms": ["tern", "gull"], "text": "seabirds | tern | gull"}, result)
            self.assertEqual(("seabirds", load_vocabulary(library.settings)), tagger.seen)
            for bad in ("", "   ", "x" * 81, None):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    library.expand_search(bad, tagger)

    def test_caption_is_advisory_editable_and_only_share_export_uses_it(self):
        class FakeTagger:
            model, role = "review-model", "review"
            def caption(self, preview, *, place=None):
                return Caption("Penguins porpoise beside the zodiac.", "Three penguins leaping from grey water.", '{"c":1}')

        rendered = self.source_dir / "rendered.tif"  # the darktable route, so Pillow writes the tags the test reads
        Image.new("RGB", (30, 20), "blue").save(rendered)
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(rendered)
            photo = library.catalog.list_photos()[0]
            library.catalog.save_tags(photo.id, {"description": "Original description", "subjects": ["ice"]}, "fast-model")
            result = library.caption_photo(photo.id, FakeTagger())
            self.assertEqual("Three penguins leaping from grey water.", result["alt_text"])
            event = [e for e in library.catalog.events_for(photo.id) if e.kind == "caption_written"][-1]
            self.assertEqual(("model", '{"c":1}'), (event.details["author"], event.details["raw_response"]))
            edited = library.set_caption(photo.id, caption="Porpoising gentoos.", alt_text=None)
            self.assertEqual(("Porpoising gentoos.", "Three penguins leaping from grey water."), (edited["caption"], edited["alt_text"]))
            self.assertEqual("photographer", [e for e in library.catalog.events_for(photo.id) if e.kind == "caption_written"][-1].details["author"])
            with self.assertRaises(ValueError):
                library.set_caption(photo.id, caption="#nope", alt_text=None)
            with self.assertRaises(ValueError):
                library.set_caption(photo.id, caption=None, alt_text="x" * 126)
            self.assertIn("AltTextAccessibility", library.sidecars.paths(photo)[1].read_text())
            pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
            with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch("lumen.pipelines.subprocess.run", side_effect=self.export_runner):
                sharing = [library.export_jpegs(library_module.ExportRequest((photo.id,), None, preset))[0] for preset in ("share", "web")]
                full = library.export_jpegs(library_module.ExportRequest((photo.id,), None, "full"))[0]
            for share in sharing:  # Web is a sharing preset too.
                with self.subTest(preset=share.artifact.settings["preset"]), Image.open(share.output) as image:
                    self.assertEqual("Porpoising gentoos.", image.getexif()[270])
                    self.assertIn("Three penguins leaping from grey water.", image.info["xmp"].decode())
                    self.assertTrue(share.artifact.settings["caption_used"])
            with Image.open(full.output) as image:
                self.assertEqual("Original description", image.getexif()[270])
                self.assertNotIn("AltTextAccessibility", image.info["xmp"].decode())
            self.assertFalse(full.artifact.settings["caption_used"])
            cleared = library.set_caption(photo.id, caption="", alt_text="")
            self.assertEqual((None, None), (cleared["caption"], cleared["alt_text"]))
            self.assertNotIn("AltTextAccessibility", library.sidecars.paths(photo)[1].read_text())

    def test_caption_failure_records_raw_response_and_reraises(self):
        class BadTagger:
            model, role = "review-model", "review"
            def caption(self, preview, *, place=None):
                raise CaptionResponseError("bad caption", "#raw")

        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo = library.catalog.list_photos()[0]
            with self.assertRaises(CaptionResponseError):
                library.caption_photo(photo.id, BadTagger())
            event = [e for e in library.catalog.events_for(photo.id) if e.kind == "caption_failed"][-1]
            self.assertEqual(("review", "#raw"), (event.details["role"], event.details["raw_response"]))
            self.assertIsNone(library.catalog.get_tags(photo.id))

    def test_digest_writes_facts_first_and_narrative_only_when_the_model_answers(self):  # Review Focus
        RAW_DIGEST = json.dumps({"narrative": "A calm day with gentoos."})

        class FakeTagger:
            model, role = "review-model", "review"
            def __init__(self, fail=False): self.fail = fail; self.prompt = None
            def write_digest(self, facts_markdown):
                self.prompt = facts_markdown
                if self.fail: raise OmlxError("Local oMLX request failed: boom")
                return DigestNarrative("A calm day with gentoos.", RAW_DIGEST)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(2):
                image = Image.new("RGB", (120, 90), (index * 40, 0, 0)); exif = Image.Exif(); exif[36867] = f"2026:10:22 10:00:0{index}"
                image.save(root / f"d{index}.jpg", exif=exif)
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                tagger = FakeTagger()
                result = library.digest_day(date(2026, 10, 22), tagger)
                path = library.settings.digest_dir / "2026-10-22.md"
                text = path.read_text()
                self.assertTrue(result["narrative"]); self.assertIn("| Frames | 2 |", text); self.assertLess(text.index("| Frames"), text.index("## Narrative"))
                self.assertIn("A calm day with gentoos.", text); self.assertIn("| Frames | 2 |", tagger.prompt)
                with self.assertRaises(FileExistsError):
                    library.digest_day(date(2026, 10, 22), tagger)
                result = library.digest_day(date(2026, 10, 22), FakeTagger(fail=True), overwrite=True)
                text = path.read_text()
                self.assertFalse(result["narrative"]); self.assertIn("| Frames | 2 |", text); self.assertIn("Narrative unavailable: Local oMLX request failed: boom", text)
                result = library.digest_day(date(2026, 10, 22), None, overwrite=True, unavailable_reason="review model Qwen3.8-27B-4bit is not loaded in oMLX")
                self.assertIn("Narrative unavailable: review model Qwen3.8-27B-4bit is not loaded in oMLX", path.read_text())
                empty = library.digest_day(date(2026, 10, 23), FakeTagger(fail=True))
                self.assertEqual((0, False), (empty["frames"], empty["narrative"]))
                self.assertIn("No frames were imported for this day.", (library.settings.digest_dir / "2026-10-23.md").read_text())
                events = [e for e in library.catalog.events_for(None) if e.kind == "digest_written"]
                self.assertEqual(4, len(events)); self.assertEqual("2026-10-22.md", events[0].details["path_name"]); self.assertNotIn("/", events[0].details["path_name"])
                self.assertEqual([RAW_DIGEST, None, None, None], [event.details["raw_response"] for event in events])

    def test_export_validates_all_ids_before_starting(self):
        self.assertTrue(hasattr(library_module, "ExportRequest"), "ExportRequest is missing")
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo = library.catalog.list_photos()[0]
            with patch("lumen.library.PipelineRegistry.darktable") as factory:
                with self.assertRaises(ValueError):
                    library.export_jpegs(library_module.ExportRequest((photo.id, 9999), None))
                factory.assert_not_called()
            self.assertEqual([], library.catalog.list_artifacts())

    def test_export_failure_does_not_record_success_and_next_item_runs(self):
        self.assertTrue(hasattr(library_module, "ExportRequest"), "ExportRequest is missing")
        second = self.source_dir / "second.jpg"
        Image.new("RGB", (30, 20), "blue").save(second)
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            ids = tuple(photo.id for photo in library.catalog.list_photos())
            pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
            def runner(command, **kwargs):
                if command[0].endswith("exiftool") and any(Path(arg).name == "DSC0001.jpg" for arg in command):
                    return subprocess.CompletedProcess(command, 3, "", "bad transplant")
                return self.export_runner(command, **kwargs)
            with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch("lumen.pipelines.subprocess.run", side_effect=runner):
                results = library.export_jpegs(library_module.ExportRequest(ids, None))
            self.assertEqual([False, True], [result.success for result in results])
            self.assertEqual(1, len(library.catalog.list_artifacts()))
            self.assertFalse(any(event.kind == "exported" for event in library.catalog.events_for(ids[0])))
            self.assertEqual(1, len(list(library.settings.jpeg_output_dir.rglob("*.jpg"))))

    def test_export_names_a_full_disk_and_the_failed_filter_lists_the_frame_until_it_exports(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            ids = tuple(photo.id for photo in library.catalog.list_photos())
            pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
            failed = lambda: [photo["id"] for group in library.catalog.list_groups(GroupFilters(export_failed_only=True))
                              for photo in group["photos"]]
            full = shutil._ntuple_diskusage(10**12, 10**12 - 200 * 2**20, 200 * 2**20)
            def no_room(command, **kwargs):
                if command[1:] == ["--version"]:
                    return self.export_runner(command, **kwargs)
                return subprocess.CompletedProcess(command, 3, "", "write failed")
            with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline):
                with patch("lumen.pipelines.subprocess.run", side_effect=no_room), \
                        patch("lumen.pipelines.shutil.disk_usage", return_value=full):
                    [result] = library.export_jpegs(library_module.ExportRequest(ids, None))
                self.assertFalse(result.success)
                self.assertIn("disk holding the Lumen library is full (200 MB free)", result.message)
                self.assertEqual(list(ids), failed())
                with patch("lumen.pipelines.subprocess.run", side_effect=self.export_runner):
                    [result] = library.export_jpegs(library_module.ExportRequest(ids, None))
            self.assertTrue(result.success, result.message)
            self.assertEqual([], failed(), "a successful export takes the frame out of the failed filter")

    def test_export_job_counts_outcomes_logs_failures_by_name_and_reports_progress(self):
        second = self.source_dir / "second.jpg"
        Image.new("RGB", (30, 20), "blue").save(second)
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            ids = tuple(photo.id for photo in library.catalog.list_photos())
            pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
            def runner(command, **kwargs):
                if command[0].endswith("exiftool") and any(Path(arg).name == "DSC0001.jpg" for arg in command):
                    return subprocess.CompletedProcess(command, 3, "", "bad transplant")
                return self.export_runner(command, **kwargs)
            with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch("lumen.pipelines.subprocess.run", side_effect=runner):
                with self.assertRaises(ValueError):  # validated before any job row exists
                    library.start_export_job(library_module.ExportRequest(ids + (9999,), None))
                self.assertEqual([], library.catalog.list_jobs())
                job = library.start_export_job(library_module.ExportRequest(ids, None, "share"))
                self.assertTrue(library.wait_for_job(job.id, 10))
            status = library.job_status(job.id)
            self.assertEqual(("export", "succeeded", 2, 2), (status["kind"], status["status"], status["processed"], status["total"]))
            self.assertEqual({"exported": 1, "failed": 1, "skipped": 0}, status["result"])
            self.assertEqual(1, len(status["log_tail"]))
            self.assertTrue(status["log_tail"][0].startswith("DSC0001.jpg: "))
            self.assertNotIn(str(self.root), json.dumps(status))
            artifacts = library.catalog.list_artifacts()
            self.assertEqual([(ids[1], "share")], [(artifact.photo_id, artifact.settings["preset"]) for artifact in artifacts])
            manifest = json.loads(Path(library.catalog.get_job(job.id).manifest_path).read_text())
            self.assertEqual(("share", False), (manifest["preset"], manifest["keep_original"]))

    def test_a_failed_untouched_companion_withdraws_the_developed_jpeg_too(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.raw_export_frame(library, DevelopSettings({"exposure_ev": 0.5}))
            self.install_raw_developer(library)
            pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir,
                                        raw_developer=library.settings.raw_developer_path)
            render_one = pipeline.export_jpeg

            def export_jpeg(*args, **kwargs):
                if kwargs.get("stem_suffix") == "original":  # The second render of the pair fails.
                    return JpegExportResult(False, 1, Path("unused"), (), "the raw developer could not develop it", {}, "")
                return render_one(*args, **kwargs)

            with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), \
                    patch.object(pipeline, "export_jpeg", side_effect=export_jpeg), \
                    patch("lumen.pipelines.render_raw", side_effect=render_raw_stub([])), \
                    patch("lumen.pipelines.subprocess.run", side_effect=self.os_version_runner):
                result = library.export_jpegs(library_module.ExportRequest((photo_id,), None, keep_original=True))[0]
            self.assertFalse(result.success)
            self.assertIn("the developed JPEG was withdrawn", result.message)
            self.assertIn("the raw developer could not develop it", result.message)
            self.assertEqual([], library.catalog.list_artifacts())
            self.assertEqual([], [event for event in library.catalog.events_for(photo_id) if event.kind == "exported"])
            self.assertEqual([], list(library.settings.jpeg_output_dir.rglob("*.jpg")))
            sidecar = json.loads(next(library.settings.sidecar_dir.glob("*.lumen.json")).read_text())
            self.assertEqual([], sidecar["artifacts"])

    def test_export_bookkeeping_failure_compensates_and_continues(self):
        for failure in ("artifact", "event", "sidecar"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                second = self.source_dir / "second.jpg"
                Image.new("RGB", (30, 20), "blue").save(second)
                with Library(Settings(library_dir=Path(directory))) as library:
                    library.import_path(self.source_dir)
                    ids = tuple(photo.id for photo in library.catalog.list_photos())
                    before = {path: path.read_bytes() for path in library.settings.sidecar_dir.iterdir() if path.name.startswith(f"{ids[0]}-")}
                    pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
                    target, method = (library.catalog, "save_artifact") if failure == "artifact" else (library.catalog, "append_event") if failure == "event" else (library, "_write_sidecar")
                    original = getattr(target, method)
                    def write_then_fail(*args, **kwargs):
                        if failure == "artifact" and args[0] == ids[0]:
                            raise OSError("injected artifact failure before insertion")
                        value = original(*args, **kwargs)
                        if args[0] == ids[0]:
                            raise OSError(f"injected {failure} failure after write")
                        return value
                    with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch("lumen.pipelines.subprocess.run", side_effect=self.export_runner), patch.object(target, method, side_effect=write_then_fail):
                        results = library.export_jpegs(library_module.ExportRequest(ids, None))
                    self.assertEqual([False, True], [result.success for result in results])
                    self.assertIn(f"injected {failure} failure", results[0].message)
                    self.assertEqual([ids[1]], [artifact.photo_id for artifact in library.catalog.list_artifacts()])
                    self.assertFalse(any(event.kind == "exported" for event in library.catalog.events_for(ids[0])))
                    self.assertEqual(1, len(list(library.settings.jpeg_output_dir.rglob("*.jpg"))))
                    self.assertEqual(before, {path: path.read_bytes() for path in before})

    def test_export_reports_compensation_failure_without_reporting_success(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
            with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch("lumen.pipelines.subprocess.run", side_effect=self.export_runner), patch.object(library, "_write_sidecar", side_effect=OSError("sidecar unavailable")), patch.object(library.catalog, "discard_export", side_effect=OSError("catalog unavailable"), create=True):
                result = library.export_jpegs(library_module.ExportRequest((photo_id,), None))[0]
            self.assertFalse(result.success)
            self.assertIn("sidecar unavailable", result.message)
            self.assertIn("catalog unavailable", result.message)
            self.assertEqual([], list(library.settings.jpeg_output_dir.rglob("*.jpg")))

    def belongs_fixture(self, stamps: dict[str, str | None]) -> tuple[Library, dict[str, int], dict[str, int]]:
        """Single-frame bursts named by stem; returns the open library, {stem: photo_id}, {stem: group_id}."""
        self.image_path.unlink()
        for index, (name, stamp) in enumerate(stamps.items()):
            exif = Image.Exif()
            if stamp:
                exif[36867] = f"2026:10:22 {stamp}"
            Image.new("RGB", (60, 40), (index * 40, 90, 200 - index * 30)).save(self.source_dir / f"{name}.jpg", exif=exif)
        library = Library(Settings(library_dir=self.library_dir, near_duplicate_distance=0))
        library.import_path(self.source_dir)
        photos = {Path(photo.path).stem: photo.id for photo in library.catalog.list_photos()}
        groups = {Path(photo["path"]).stem: group["id"] for group in library.list_groups() for photo in group["photos"]}
        return library, photos, groups

    @staticmethod
    def vector(*values: float) -> bytes:
        from array import array
        return array("f", values).tobytes()

    def test_belongs_with_orders_nearby_bursts_by_feature_print_distance(self):
        library, photos, groups = self.belongs_fixture({
            "focus": "12:05:00", "a": "12:00:00", "b": "12:02:00", "c": "12:08:00", "d": "12:15:00", "far": "12:16:00"})
        with library:
            for name, values in {"focus": (0, 0), "a": (3, 0), "b": (1, 0), "c": (0, 2), "d": (4, 0), "far": (0.1, 0)}.items():
                library.catalog.save_feature_print(photos[name], self.vector(*values))
            with patch("lumen.library.feature_prints", side_effect=AssertionError("every print was stored")):
                result = library.belongs_with(photos["focus"])
        self.assertEqual({"photo_id": photos["focus"], "group_ids": [groups[n] for n in ("b", "c", "a", "d")]}, result)

    def test_belongs_with_respects_filters(self):
        library, photos, groups = self.belongs_fixture({"focus": "12:05:00", "a": "12:00:00", "b": "12:02:00"})
        with library:
            for name, values in {"focus": (0, 0), "a": (3, 0), "b": (1, 0)}.items():
                library.catalog.save_feature_print(photos[name], self.vector(*values))
            library.catalog.set_decision(photos["b"], "reject")
            library.catalog.set_rating(photos["b"], 3)
            self.assertEqual([groups["b"], groups["a"]], library.belongs_with(photos["focus"])["group_ids"],
                             "rejects are candidates whatever the view hides")
            self.assertEqual([groups["b"]], library.belongs_with(photos["focus"], GroupFilters(min_rating=3))["group_ids"])

    def test_belongs_with_computes_missing_prints_in_one_batch_and_stores_them(self):
        library, photos, groups = self.belongs_fixture({"focus": "12:05:00", "a": "12:00:00", "b": "12:02:00"})
        with library:
            previews = {Path(library.catalog.get_photo(photo_id).preview_path): name for name, photo_id in photos.items()}
            values = {"focus": (0, 0), "a": (1, 0), "b": (2, 0)}
            calls = []

            def helper(paths, executable):
                calls.append((sorted(paths), executable))
                return {path: self.vector(*values[previews[path]]) for path in paths}

            with patch("lumen.library.feature_prints", side_effect=helper):
                result = library.belongs_with(photos["focus"])
            self.assertEqual([(sorted(previews), library.settings.vision_analyzer_path)], calls)
            self.assertEqual([groups["a"], groups["b"]], result["group_ids"])
            self.assertEqual({photos[name]: self.vector(*v) for name, v in values.items()},
                             library.catalog.feature_prints_for(photos.values()))

    def test_belongs_with_refuses_when_the_helper_cannot_batch(self):
        library, photos, _ = self.belongs_fixture({"focus": "12:05:00", "a": "12:00:00"})
        with library, patch("lumen.library.feature_prints", return_value=None):
            with self.assertRaisesRegex(ValueError, "scripts/bootstrap.sh"):
                library.belongs_with(photos["focus"])

    def test_belongs_with_refuses_when_the_helper_returns_no_print(self):
        library, photos, _ = self.belongs_fixture({"focus": "12:05:00", "a": "12:00:00"})
        with library, patch("lumen.library.feature_prints", return_value={}):
            # Can happen in the app too, where the helper is never missing, so it names both routes.
            with self.assertRaisesRegex(ValueError, "reinstall Lumen.app, or in a checkout run scripts/bootstrap.sh"):
                library.belongs_with(photos["focus"])

    def test_belongs_with_skips_a_frame_the_helper_could_not_read(self):
        library, photos, groups = self.belongs_fixture({"focus": "12:05:00", "a": "12:00:00", "b": "12:02:00"})
        with library:
            unreadable = Path(library.catalog.get_photo(photos["a"]).preview_path)
            with patch("lumen.library.feature_prints",
                       side_effect=lambda paths, _: {path: self.vector(1, 0) for path in paths if path != unreadable}):
                self.assertEqual([groups["b"]], library.belongs_with(photos["focus"])["group_ids"])

    def test_belongs_with_compares_naive_and_aware_capture_times(self):
        library, photos, groups = self.belongs_fixture({"focus": "12:05:00", "a": "12:00:00"})
        with library:
            library.catalog.connection.execute("UPDATE photos SET captured_at = ? WHERE id = ?",
                                               ("2026-10-22T12:00:00+00:00", photos["a"]))
            for name in ("focus", "a"):
                library.catalog.save_feature_print(photos[name], self.vector(0, 0))
            self.assertEqual([groups["a"]], library.belongs_with(photos["focus"])["group_ids"])

    def test_belongs_with_is_empty_without_a_capture_time(self):
        library, photos, _ = self.belongs_fixture({"focus": None, "a": "12:00:00"})
        with library, patch("lumen.library.feature_prints", side_effect=AssertionError("nothing to compare")):
            self.assertEqual({"photo_id": photos["focus"], "group_ids": []}, library.belongs_with(photos["focus"]))

    def test_belongs_with_skips_prints_of_another_length(self):
        library, photos, groups = self.belongs_fixture({"focus": "12:05:00", "a": "12:00:00", "b": "12:02:00"})
        with library:
            for name, values in {"focus": (0, 0), "a": (1, 0, 0), "b": (2, 0)}.items():
                library.catalog.save_feature_print(photos[name], self.vector(*values))
            self.assertEqual([groups["b"]], library.belongs_with(photos["focus"])["group_ids"])

    def test_belongs_with_rejects_unknown_ids(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            for bad in (0, "1", True, 99999):
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "unknown photo ID"):
                    library.belongs_with(bad)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source_dir = self.root / "source"
        self.source_dir.mkdir()
        self.library_dir = self.root / "library"
        self.image_path = self.source_dir / "DSC0001.jpg"
        Image.new("RGB", (320, 240), (118, 118, 118)).save(self.image_path, quality=95)
        (self.source_dir / "notes.txt").write_text("not a photo")

    def tearDown(self):
        self.tmp.cleanup()

    def test_import_is_idempotent_and_preserves_source(self):
        source_bytes = self.image_path.read_bytes()
        source_mtime = self.image_path.stat().st_mtime_ns
        with Library(Settings(library_dir=self.library_dir)) as library:
            first = library.import_path(self.source_dir)
            second = library.import_path(self.source_dir)
            photos = library.catalog.list_photos()
            groups = library.list_groups()

        self.assertEqual(1, first.imported)
        self.assertEqual(0, first.failed)
        self.assertEqual(0, second.imported)
        self.assertEqual(1, second.updated)
        self.assertEqual(1, len(photos))
        self.assertEqual(1, len(groups))
        self.assertEqual(source_bytes, self.image_path.read_bytes())
        self.assertEqual(source_mtime, self.image_path.stat().st_mtime_ns)
        self.assertEqual(1, len(list((self.library_dir / "previews").glob("*.jpg"))))
        self.assertEqual(1, len(list((self.library_dir / "sidecars").glob("*.lumen.json"))))

    def test_unsupported_path_reports_failure_without_catalog_entry(self):
        text_path = self.source_dir / "only.txt"
        text_path.write_text("not a photograph")
        with Library(Settings(library_dir=self.library_dir)) as library:
            result = library.import_path(text_path)
            self.assertEqual([], library.catalog.list_photos())
        self.assertEqual(1, result.failed)
        self.assertIn("Unsupported", result.errors[0])

    def test_missing_path_reports_failure(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            result = library.import_path(self.source_dir / "missing.ARW")
        self.assertEqual(1, result.failed)
        self.assertIn("does not exist", result.errors[0])

    def test_local_tags_are_persisted_and_written_to_sidecar(self):
        class FakeTagger:
            model = "test-vlm"

            def tag(self, preview, *, vocabulary=None, place=None):
                return TagResult("A red bird", ["bird", "red"], "garden", ["sharp"], 0.9, "{}")

        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            result = library.tag_photo(photo_id, FakeTagger())
            stored = library.catalog.get_tags(photo_id)

        self.assertEqual("A red bird", result.description)
        self.assertEqual("test-vlm", stored["model"])
        sidecar = next((self.library_dir / "sidecars").glob("*.lumen.json")).read_text()
        self.assertIn("A red bird", sidecar)
        self.assertIn('"bird"', sidecar)

    def test_place_is_stated_to_the_model_and_applied_as_keywords(self):
        class FakeTagger:
            model = "test-vlm"
            calls = []

            def tag(self, preview, *, vocabulary=None, place=None):
                self.calls.append(("tag", place))
                return TagResult("A lion", ["lion"], "", [], 0.9, "{}")

            def caption(self, preview, *, place=None):
                self.calls.append(("caption", place))
                return Caption("Lion.", "A lion.", "{}")

        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            library.tag_photo(photo_id, FakeTagger())
            placeless = library.catalog.get_tags(photo_id)["data"]["subjects"]
            library.catalog.update_place(photo_id, place="Madikwe Game Reserve", country="South Africa")
            library.tag_photo(photo_id, FakeTagger())
            library.caption_photo(photo_id, FakeTagger())
            subjects = library.catalog.get_tags(photo_id)["data"]["subjects"]
        vocabulary = json.loads((self.library_dir / "vocabulary.json").read_text())

        self.assertEqual(["lion"], placeless)
        self.assertEqual([("tag", None), ("tag", "Madikwe Game Reserve, South Africa"),
                          ("caption", "Madikwe Game Reserve, South Africa")], FakeTagger.calls)
        self.assertIn("Madikwe Game Reserve", subjects)
        self.assertIn("South Africa", subjects)
        self.assertEqual({"madikwe game reserve", "south africa"}, {word.casefold() for word in vocabulary["categories"]["places"]})

    def test_manual_pick_becomes_group_winner_and_survives_reimport(self):
        exif = Image.Exif()
        exif[36867] = "2026:10:21 12:00:00"
        second = self.source_dir / "DSC0002.jpg"
        Image.new("RGB", (320, 240), (20, 20, 20)).save(second, exif=exif)
        Image.new("RGB", (320, 240), (118, 118, 118)).save(self.image_path, exif=exif)

        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            photos = library.catalog.list_photos()
            chosen_id = next(photo.id for photo in photos if photo.path.endswith("DSC0002.jpg"))
            library.set_pick(chosen_id)
            library.import_path(self.source_dir)
            group = library.list_groups()[0]
            chosen = library.catalog.get_photo(chosen_id)

        self.assertEqual(chosen_id, group["automatic_pick_id"])
        self.assertTrue(chosen.manual_pick)

    def write_scene_change_burst(self):
        """Three frames 1 s apart; the third is an inverted gradient, a different scene."""
        gradient = Image.new("L", (320, 240))
        gradient.putdata([255 - x * 255 // 319 for _ in range(240) for x in range(320)])
        for index, frame in enumerate((gradient, gradient.point(lambda value: min(255, value + 4)), gradient.transpose(Image.Transpose.FLIP_LEFT_RIGHT))):
            exif = Image.Exif(); exif[36867] = f"2026:10:21 12:00:0{index}"
            frame.convert("RGB").save(self.source_dir / f"S{index}.jpg", exif=exif, quality=95)
        return [(self.source_dir / f"S{index}.jpg").resolve() for index in range(3)]

    def test_burst_gap_is_a_catalog_preference_that_regroups_and_keeps_hand_work(self):
        """Frames 1 s apart; a 0.5 s gap splits them, 2 s (the default) joins them, and the choice survives a reopen."""
        paths = self.write_scene_change_burst()
        with Library(Settings(library_dir=self.library_dir, near_duplicate_distance=0)) as library:
            library.import_path(self.source_dir)
            ids = [library.catalog.photo_by_path(str(path)).id for path in paths]
            self.assertEqual(2.0, library.burst_gap_seconds)
            timed = lambda: [{photo["id"] for photo in group["photos"]} for group in library.list_groups()  # noqa: E731
                             if {photo["id"] for photo in group["photos"]} & set(ids)]
            self.assertEqual([set(ids)], timed())
            for bad in (0, 0.4, 30.5, "2", True, None, float("nan")):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    library.set_burst_gap(bad)
            library.set_pick(ids[1])

            self.assertEqual({"burst_gap_seconds": 0.5, "groups": 4}, library.set_burst_gap(0.5))  # plus the untimed base frame
            self.assertEqual([{ids[0]}, {ids[1]}, {ids[2]}], timed())
            self.assertEqual({"burst_gap_seconds": 30, "groups": 2}, library.set_burst_gap(30))  # the top of the range
            self.assertEqual({"burst_gap_seconds": 10, "groups": 2}, library.set_burst_gap(10))
            (burst,) = [group for group in library.list_groups() if len(group["photos"]) == 3]
            self.assertEqual(ids[1], burst["automatic_pick_id"], "a hand pick survives regrouping")
            library.import_path(self.source_dir)  # an import regroups at the chosen gap, not the default
            self.assertEqual([set(ids)], timed())
        with Library(Settings(library_dir=self.library_dir, near_duplicate_distance=0)) as library:
            self.assertEqual(10.0, library.burst_gap_seconds)

    def test_scene_change_inside_a_burst_splits_into_clusters_each_with_its_pick(self):
        paths = self.write_scene_change_burst()
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            ids = [library.catalog.photo_by_path(str(path)).id for path in paths]
            groups = [group for group in library.list_groups() if {photo["id"] for photo in group["photos"]} & set(ids)]
            self.assertEqual([{ids[0], ids[1]}, {ids[2]}], [{photo["id"] for photo in group["photos"]} for group in groups])
            self.assertIn(groups[0]["automatic_pick_id"], {ids[0], ids[1]})
            self.assertEqual(ids[2], groups[1]["automatic_pick_id"])

            other = ({ids[0], ids[1]} - {groups[0]["automatic_pick_id"]}).pop()
            library.set_pick(other)
            library.set_decision(ids[2], "flag")
            library.import_path(self.source_dir)
            after = [group for group in library.list_groups() if {photo["id"] for photo in group["photos"]} & set(ids)]
            self.assertEqual(2, len(after))
            self.assertEqual(other, after[0]["automatic_pick_id"], "a manual pick survives the split")
            self.assertTrue(library.catalog.get_photo(other).manual_pick)
            self.assertEqual("flag", library.catalog.get_photo(ids[2]).decision)

    def test_unchanged_reimport_backfills_missing_hashes_and_splits_the_burst(self):
        paths = self.write_scene_change_burst()
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            ids = {library.catalog.photo_by_path(str(path)).id for path in paths}
            members = lambda: [group for group in library.list_groups() if {photo["id"] for photo in group["photos"]} & ids]
            library.catalog.connection.execute("UPDATE metrics SET dhash = NULL")
            library.catalog.connection.commit()
            library._regroup_and_write_sidecars()
            self.assertEqual(1, len(members()), "a burst without hashes stays whole")

            library.wait_for_job(library.start_import_job(self.source_dir).id)  # every file is unchanged and skipped
            hashes = [row[0] for row in library.catalog.connection.execute("SELECT dhash FROM metrics")]
            self.assertTrue(hashes and all(isinstance(value, str) and len(value) == 16 for value in hashes), hashes)
            self.assertEqual(2, len(members()))

    def test_near_duplicate_distance_zero_keeps_the_time_burst_whole(self):
        paths = self.write_scene_change_burst()
        with Library(Settings(library_dir=self.library_dir, near_duplicate_distance=0)) as library:
            library.import_path(self.source_dir)
            ids = {library.catalog.photo_by_path(str(path)).id for path in paths}
            groups = [group for group in library.list_groups() if {photo["id"] for photo in group["photos"]} & ids]
        self.assertEqual([ids], [{photo["id"] for photo in group["photos"]} for group in groups])

    def test_near_duplicate_distance_reads_environment_and_rejects_bad_values(self):
        with patch.dict(os.environ, {"LUMEN_NEAR_DUP_DISTANCE": "5"}):
            self.assertEqual(5, Settings.from_environment().near_duplicate_distance)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LUMEN_NEAR_DUP_DISTANCE", None)
            self.assertEqual(12, Settings.from_environment().near_duplicate_distance)
        for bad in ("-1", "twelve", "1.5", ""):
            with self.subTest(bad=bad), patch.dict(os.environ, {"LUMEN_NEAR_DUP_DISTANCE": bad}), self.assertRaises(ValueError):
                Settings.from_environment()

    def import_burst(self, library, levels):
        """Import a dated burst beside the undated DSC0001 singleton; return burst IDs best-first."""
        exif = Image.Exif()
        exif[36867] = "2026:10:21 12:00:00"
        for index, level in enumerate(levels, start=2):
            Image.new("RGB", (320, 240), (level, level, level)).save(self.source_dir / f"DSC000{index}.jpg", exif=exif)
        library.import_path(self.source_dir)
        burst = next(group for group in library.list_groups() if len(group["photos"]) > 1)
        single = next(group for group in library.list_groups() if len(group["photos"]) == 1)
        return [int(photo["id"]) for photo in burst["photos"]], int(single["photos"][0]["id"])

    def group_of(self, library, photo_id):
        return next(group for group in library.list_groups() if any(photo["id"] == photo_id for photo in group["photos"]))

    def test_keepers_are_unrejected_flagged_or_group_best_including_single_frames(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            (best, alternate, worst), single = self.import_burst(library, (118, 70, 30))
            self.assertEqual({best, single}, set(library.keeper_ids()), "a single frame is best in its own burst")
            library.set_decision(alternate, "flag")
            self.assertEqual({best, alternate, single}, set(library.keeper_ids()), "a flagged alternate keeps beside the pick")
            library.set_decision(single, "reject")
            self.assertEqual({best, alternate}, set(library.keeper_ids()), "a rejected single frame is not a keeper")
            library.set_decision(single, "none")
            library.set_decision(alternate, "none")
            self.assertEqual({best, single}, set(library.keeper_ids()))
            self.assertNotIn(worst, library.keeper_ids())

    def test_rejecting_the_pick_promotes_next_unrejected_frame_and_manual_pick_clears_rejection(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            (best, alternate, worst), _ = self.import_burst(library, (118, 70, 30))
            result = library.set_decision(best, "reject")
            group = self.group_of(library, best)
            self.assertEqual({"photo_id": best, "decision": "reject", "rating": 0, "group_id": group["id"],
                              "automatic_pick_id": alternate}, result)
            self.assertEqual(alternate, group["automatic_pick_id"])
            self.assertEqual(alternate, library.set_decision(worst, "reject")["automatic_pick_id"], "rejecting an alternate keeps the pick")
            rejected = library.catalog.get_photo(best)
            json_path, xmp_path = library.sidecars.paths(rejected)
            sidecar = json.loads(json_path.read_text())
            self.assertEqual(("reject", False), (sidecar["decision"], sidecar["selection"]["best_in_group"]))
            self.assertEqual({"previous": "none", "next": "reject"},
                             next(event for event in sidecar["provenance"] if event["kind"] == "decision_changed")["details"])
            self.assertIn('xmp:Rating="-1"', xmp_path.read_text())
            promoted = json.loads(library.sidecars.paths(library.catalog.get_photo(alternate))[0].read_text())
            self.assertTrue(promoted["selection"]["best_in_group"])

            library.set_pick(best)
            restored = library.catalog.get_photo(best)
            self.assertEqual(("none", True), (restored.decision, restored.manual_pick))
            self.assertEqual(best, self.group_of(library, best)["automatic_pick_id"])
            cleared = [event.details for event in library.catalog.events_for(best) if event.kind == "decision_changed"][-1]
            self.assertEqual({"previous": "reject", "next": "none", "reason": "manual_pick"}, cleared)
            self.assertIn('xmp:Rating="0"', library.sidecars.paths(restored)[1].read_text())
            self.assertEqual("reject", library.catalog.get_photo(worst).decision, "picking one frame leaves other rejections")

    def test_all_rejected_burst_has_no_keeper_and_pick_restores_one(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            (best, alternate), single = self.import_burst(library, (118, 30))
            library.set_decision(best, "reject")
            library.set_decision(alternate, "reject")
            group = self.group_of(library, best)
            self.assertEqual(best, group["automatic_pick_id"], "an all-rejected burst still records its best frame")
            self.assertEqual([single], library.keeper_ids())
            library.import_path(self.source_dir)  # regrouping keeps decisions and the same rule
            self.assertEqual(best, self.group_of(library, best)["automatic_pick_id"])
            self.assertEqual([single], library.keeper_ids())
            self.assertEqual(("reject", "reject"), (library.catalog.get_photo(best).decision, library.catalog.get_photo(alternate).decision))
            library.set_pick(alternate)
            self.assertEqual({alternate, single}, set(library.keeper_ids()))
            self.assertEqual(alternate, self.group_of(library, best)["automatic_pick_id"])
            self.assertEqual("reject", library.catalog.get_photo(best).decision)

    def test_keepers_export_uses_new_definition_and_stored_rating(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            (best, alternate, worst), single = self.import_burst(library, (118, 70, 30))
            library.set_rating(best, 3)
            library.set_decision(alternate, "flag")
            library.set_rating(alternate, 5)
            library.set_decision(single, "reject")
            library.set_rating(single, 2)
            self.assertEqual({best, alternate}, set(library.keeper_ids()))
            self.assertEqual(["rating_changed"], [event.kind for event in library.catalog.events_for(best) if event.kind.endswith("_changed")])
            pipeline = DarktablePipeline("darktable-cli", library.settings.output_dir)
            with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch("lumen.pipelines.subprocess.run", side_effect=self.export_runner):
                # Share re-encodes, so Pillow writes the tags read below; a full export of a JPEG leaves them to exiftool.
                results = library.export_jpegs(library_module.ExportRequest(tuple(library.keeper_ids()) + (single,), None, "share"))
            self.assertTrue(all(result.success for result in results), [result.message for result in results])
            ratings = {}
            for result in results:
                with Image.open(result.output) as image:
                    rating = image.info["xmp"].decode("utf-8").split('xmp:Rating="')[1].split('"')[0]
                    ratings[result.photo_id] = (image.getexif()[18246], rating)
            self.assertEqual({best: (3, "3"), alternate: (5, "5"), single: (0, "-1")}, ratings)

    def test_recursive_import_excludes_the_managed_library(self):
        library_dir = self.source_dir / "Lumen Library"
        with Library(Settings(library_dir=library_dir)) as library:
            first = library.import_path(self.source_dir)
            second = library.import_path(self.source_dir)
            photos = library.catalog.list_photos()

        self.assertEqual(1, first.imported)
        self.assertEqual(1, second.discovered)
        self.assertEqual(1, len(photos))

    def test_changed_source_invalidates_old_tags(self):
        class FakeTagger:
            model = "test-vlm"

            def tag(self, preview, *, vocabulary=None, place=None):
                return TagResult("Old image", ["old"], "room", [], 0.8, "{}")

        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            library.tag_photo(photo_id, FakeTagger())
            Image.new("RGB", (320, 240), (10, 20, 30)).save(self.image_path, quality=95)
            library.import_path(self.image_path)
            tags = library.catalog.get_tags(photo_id)

        self.assertIsNone(tags)

    def test_external_tool_timeout_does_not_abort_remaining_batch_finalization(self):
        second = self.source_dir / "DSC0002.jpg"
        Image.new("RGB", (320, 240), (20, 20, 20)).save(second)
        original = Library._import_one

        def timeout_second(library, source, *args, **kwargs):
            if source.name == "DSC0002.jpg":
                raise subprocess.TimeoutExpired("exiftool", 30)
            return original(library, source, *args, **kwargs)

        with patch.object(Library, "_import_one", timeout_second):
            with Library(Settings(library_dir=self.library_dir)) as library:
                result = library.import_path(self.source_dir)
                groups = library.list_groups()

        self.assertEqual(1, result.imported)
        self.assertEqual(1, result.failed)
        self.assertEqual(1, len(groups))
        self.assertEqual(1, len(list((self.library_dir / "sidecars").glob("*.lumen.json"))))

    def test_failed_tagging_is_recorded_without_replacing_tags(self):
        class BrokenTagger:
            model = "broken-vlm"

            def tag(self, preview, *, vocabulary=None, place=None):
                raise TagResponseError("invalid response")

        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            with self.assertRaises(TagResponseError):
                library.tag_photo(photo_id, BrokenTagger())
            events = library.catalog.events_for(photo_id)
            tags = library.catalog.get_tags(photo_id)

        self.assertIsNone(tags)
        self.assertEqual("tag_failed", events[-1].kind)
        self.assertIn("invalid response", events[-1].details["error"])

    def test_malformed_tag_response_is_preserved_in_failure_provenance(self):
        class BrokenTagger:
            model = "broken-vlm"

            def tag(self, preview, *, vocabulary=None, place=None):
                return parse_tag_response("not model json")

        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            with self.assertRaises(TagResponseError):
                library.tag_photo(photo_id, BrokenTagger())
            event = library.catalog.events_for(photo_id)[-1]

        self.assertEqual("not model json", event.details["raw_response"])

    def test_failed_import_is_retained_in_global_provenance(self):
        corrupt = self.source_dir / "corrupt.jpg"
        corrupt.write_bytes(b"not an image")
        with Library(Settings(library_dir=self.library_dir)) as library:
            result = library.import_path(corrupt)
            events = library.catalog.events_for(None)

        self.assertEqual(1, result.failed)
        self.assertEqual("import_failed", events[-1].kind)
        self.assertEqual(str(corrupt.resolve()), events[-1].details["source"])

    def test_workspace_photo_count_includes_failed_analysis_until_clear(self):
        failed = self.source_dir / "analysis-failed.jpg"
        Image.new("RGB", (40, 30), "red").save(failed)
        with Library(Settings(library_dir=self.library_dir)) as library:
            self.assertEqual(1, library.import_path(self.image_path).imported)
            with patch("lumen.library.measure_image", side_effect=ValueError("analysis failed after upsert")):
                self.assertEqual(1, library.import_path(failed).failed)
            photos = library.catalog.list_photos()
            self.assertEqual(2, len(photos))
            ungrouped = next(photo for photo in photos if photo.path == str(failed.resolve()))
            self.assertIsNone(ungrouped.group_id)
            self.assertTrue(Path(ungrouped.preview_path).is_file())
            self.assertEqual(1, sum(len(group["photos"]) for group in library.list_groups()))
            self.assertTrue(callable(getattr(library, "photo_count", None)), "Library must expose the authoritative catalog photo count")
            self.assertEqual(2, library.photo_count())
            self.assertEqual(2, library.clear_workspace("CLEAR").photos_removed)
            self.assertEqual(0, library.photo_count())

    def run_job(self, library, job):
        self.assertTrue(library.wait_for_job(job.id, 10))
        return library.job_status(job.id)

    def refine(self, library, sharp=(), **selector):
        darktable = write_fake_darktable(self.root, sharp)
        with patch("lumen.library.find_tool", return_value=darktable):
            return self.run_job(library, library.start_refine_job(**selector))

    def test_remove_group_and_refine_prune_stale_thumbnails(self):
        from lumen.previews import thumbnail_for
        with Library(Settings(library_dir=self.library_dir)) as library:
            (best, alternate, worst), single = self.import_burst(library, (118, 70, 30))
            cache = library.settings.cache_dir / "thumbs"
            thumb = lambda photo_id: thumbnail_for(Path(library.catalog.get_photo(photo_id).preview_path), cache)
            embedded = {photo_id: thumb(photo_id) for photo_id in (best, alternate, worst, single)}

            status = self.refine(library, group_id=self.group_of(library, best)["id"])

            self.assertIn("thumbnails pruned: 3", Path(library.catalog.get_job(status["job_id"]).log_path).read_text())
            self.assertFalse(any(embedded[photo_id].exists() for photo_id in (best, alternate, worst)))
            refined = thumb(best)
            library.remove_group(self.group_of(library, single)["id"])
            self.assertFalse(embedded[single].exists(), "the removed photo's thumbnail goes with it")
            self.assertTrue(refined.is_file(), "a live refined thumbnail survives")

    def test_refine_job_changes_sharpness_reranks_group_and_keeps_pick_decision_and_rating(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            (best, alternate, worst), single = self.import_burst(library, (118, 70, 30))
            library.set_rating(best, 3)
            library.set_rating(alternate, 2)
            library.set_decision(worst, "flag")
            group_id = self.group_of(library, best)["id"]
            state = lambda: {photo_id: (photo.manual_pick, photo.decision, photo.rating)
                             for photo_id in (best, alternate, worst) if (photo := library.catalog.get_photo(photo_id))}
            choices = lambda: [(event.photo_id, event.kind) for photo_id in (best, alternate, worst)
                               for event in library.catalog.events_for(photo_id)
                               if event.kind in {"manual_pick", "decision_changed", "rating_changed"}]
            before, choices_before = state(), choices()
            embedded = {photo_id: Path(library.catalog.get_photo(photo_id).preview_path) for photo_id in (best, alternate, worst)}

            status = self.refine(library, ("DSC0003",), group_id=group_id)

            self.assertEqual(("succeeded", "refine_previews"), (status["status"], status["kind"]))
            self.assertEqual({"refined": 3, "skipped": 0, "failed": 0}, status["result"])
            self.assertEqual((3, 3), (status["processed"], status["total"]))
            self.assertRegex(status["label"], r"^DSC000[234]\.jpg$")
            self.assertEqual(alternate, self.group_of(library, best)["automatic_pick_id"], "the sharper refined frame now ranks first")
            self.assertEqual(before, state(), "manual pick, decision, and rating are never written")
            self.assertEqual(choices_before, choices())
            for photo_id in (best, alternate, worst):
                photo = library.catalog.get_photo(photo_id)
                self.assertEqual(("refined", f"{photo.fingerprint}-2048.jpg"), (photo.preview_kind, Path(photo.preview_path).name))
                with Image.open(photo.preview_path) as preview:
                    self.assertEqual(2048, max(preview.size))
                self.assertFalse(embedded[photo_id].exists(), "an unshared embedded preview is removed")
                event = [item for item in library.catalog.events_for(photo_id) if item.kind == "preview_refined"][-1]
                self.assertEqual((status["job_id"], "refined"), (event.details["job_id"], event.details["preview_kind"]))
                self.assertEqual(library.catalog.get_metrics(photo_id).sharpness, event.details["metrics"]["sharpness"])
                sidecar = json.loads(library.sidecars.paths(photo)[0].read_text())
                self.assertEqual(("refined", photo_id == alternate), (sidecar["preview_kind"], sidecar["selection"]["best_in_group"]))
                self.assertEqual("preview_refined", sidecar["provenance"][-1]["kind"])
            self.assertGreater(library.catalog.get_metrics(alternate).sharpness, 0.9)
            self.assertEqual("embedded", library.catalog.get_photo(single).preview_kind, "other groups are untouched")

            library.set_pick(worst)
            before = state()
            again = self.refine(library, ("DSC0003",), all_photos=True)
            self.assertEqual({"refined": 4, "skipped": 0, "failed": 0}, again["result"])
            self.assertEqual(worst, self.group_of(library, best)["automatic_pick_id"], "a manual pick is honoured after re-rank")
            self.assertEqual(before, state())
            self.assertTrue(library.catalog.get_photo(worst).manual_pick)

    def test_refine_job_skips_changed_sources_and_retains_shared_embedded_previews(self):
        (self.source_dir / "copy.jpg").write_bytes(self.image_path.read_bytes())
        changed = self.source_dir / "DSC0005.jpg"
        Image.new("RGB", (320, 240), (10, 200, 10)).save(changed)
        Image.new("RGB", (320, 240), (200, 10, 10)).save(self.source_dir / "DSC_FAIL.jpg")
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            by_name = lambda: {Path(photo.path).name: photo for photo in library.catalog.list_photos()}
            first, copy = by_name()["DSC0001.jpg"], by_name()["copy.jpg"]
            embedded = Path(first.preview_path)
            self.assertEqual(first.preview_path, copy.preview_path)
            changed_preview = by_name()["DSC0005.jpg"].preview_path
            Image.new("RGB", (320, 240), (11, 201, 11)).save(changed)

            status = self.refine(library, group_id=first.group_id)
            self.assertEqual({"refined": 1, "skipped": 0, "failed": 0}, status["result"])
            self.assertTrue(embedded.is_file(), "the copy still shows the shared embedded preview")
            self.assertEqual(("refined", "embedded"), (by_name()["DSC0001.jpg"].preview_kind, by_name()["copy.jpg"].preview_kind))
            self.assertEqual(str(embedded), by_name()["copy.jpg"].preview_path)

            status = self.refine(library, all_photos=True)
            self.assertEqual("succeeded", status["status"])
            self.assertEqual({"refined": 2, "skipped": 1, "failed": 1}, status["result"])
            self.assertFalse(embedded.exists(), "removed once no photo references it")
            skipped = by_name()["DSC0005.jpg"]
            self.assertEqual(("embedded", changed_preview), (skipped.preview_kind, skipped.preview_path))
            self.assertTrue(Path(changed_preview).is_file())
            self.assertEqual("embedded", by_name()["DSC_FAIL.jpg"].preview_kind)
            log = Path(library.catalog.get_job(status["job_id"]).log_path).read_text()
            self.assertIn("DSC0005.jpg", log)
            self.assertIn("DSC_FAIL.jpg", log)
            self.assertNotIn(str(self.root), log)
            self.assertNotIn(str(self.root), json.dumps(status))
            leftovers = [path.name for path in (self.library_dir / "previews").iterdir()
                         if path.name.startswith(".") or path.suffix != ".jpg"]
            self.assertEqual([], leftovers, "failed renders leave no temporary files")

    def test_refine_job_scopes_group_filtered_and_all(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            (best, alternate, worst), single = self.import_burst(library, (118, 70, 30))
            library.set_rating(alternate, 4)
            kinds = lambda: {photo.id: photo.preview_kind for photo in library.catalog.list_photos()}
            with patch("lumen.library.find_tool", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "^darktable-cli is not installed$"):
                    library.start_refine_job(all_photos=True)
            darktable = write_fake_darktable(self.root)
            with patch("lumen.library.find_tool", return_value=darktable):
                for selector in ({}, {"group_id": 1, "all_photos": True}, {"filters": GroupFilters(), "group_id": 1},
                                 {"group_id": 999}, {"group_id": "1"}, {"all_photos": 1}):
                    with self.subTest(selector=selector), self.assertRaises(ValueError):
                        library.start_refine_job(**selector)
            self.assertEqual([], library.catalog.list_jobs(), "rejected selectors never create a job")

            status = self.refine(library, filters=GroupFilters(min_rating=4))
            self.assertEqual((1, 1), (status["processed"], status["total"]))
            self.assertEqual({alternate}, {photo_id for photo_id, kind in kinds().items() if kind == "refined"})
            status = self.refine(library, group_id=self.group_of(library, single)["id"])
            self.assertEqual({alternate, single}, {photo_id for photo_id, kind in kinds().items() if kind == "refined"})
            status = self.refine(library, all_photos=True)
            self.assertEqual((4, 4), (status["processed"], status["total"]))
            self.assertEqual({"refined"}, set(kinds().values()))
            manifest = json.loads(Path(library.catalog.get_job(status["job_id"]).manifest_path).read_text())
            self.assertEqual(("refine_previews", "all"), (manifest["kind"], manifest["scope"]))

    def develop_render(self, calls, *, noisy=True, fails=False, before_render=lambda: None):
        """Stand-in for the native helper: records the request and writes a JPEG. Never runs Core Image."""
        def render(source, destination, executable, *, settings=None, long_edge=0,
                   image_format="tiff16", histogram=False, runner=None):
            calls.append({"source": Path(source), "destination": Path(destination),
                          "executable": Path(executable), "settings": settings,
                          "long_edge": long_edge, "format": image_format})
            before_render()
            if fails:
                raise library_module.DevelopError(f"The raw developer could not develop {Path(source).name}.")
            image = (Image.effect_noise((2048, 1536), 64).convert("RGB") if noisy
                     else Image.new("RGB", (2048, 1536), (118, 118, 118)))
            image.save(destination, format="JPEG", quality=95)
            return DevelopRender(path=Path(destination), width=image.width, height=image.height,
                                 histogram={}, defaults={}, supported={"lens_correction": False}, neutral_temperature=5500.0, neutral_tint=0.0)
        return render

    def test_save_develop_refuses_empty_settings(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                with self.assertRaises(ValueError):
                    library.save_develop(photo_id, DevelopSettings({}))
            self.assertIsNone(library.develop_for(photo_id))
            self.assertNotEqual("developed", library.catalog.get_photo(photo_id).preview_kind)

    def test_save_develop_rerenders_the_preview_and_marks_it_developed(self):
        calls = []
        settings = DevelopSettings({"exposure_ev": 0.5, "contrast": 0.3})
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            embedded = Path(library.catalog.get_photo(photo_id).preview_path)
            with patch("lumen.library.render_raw", side_effect=self.develop_render(calls)):
                saved = library.save_develop(photo_id, settings)
            photo = library.catalog.get_photo(photo_id)
            stored = library.develop_for(photo_id)
            sidecar = json.loads(library.sidecars.paths(photo)[0].read_text())
            events = library.catalog.events_for(photo_id)
            kinds = [event.kind for event in events]
            changed = [event for event in events if event.kind == "develop_changed"][-1]
            metrics = library.catalog.get_metrics(photo_id)

        self.assertEqual(settings, saved)
        self.assertEqual(settings, stored)
        self.assertEqual("developed", photo.preview_kind)
        self.assertEqual(f"{photo.fingerprint}-2048.jpg", Path(photo.preview_path).name)
        with Image.open(photo.preview_path) as preview:
            self.assertEqual(2048, max(preview.size))
        self.assertFalse(embedded.exists(), "the unshared embedded preview goes with the cleanup rule")
        self.assertEqual(1, len(calls))
        self.assertEqual(self.image_path.resolve(), calls[0]["source"])
        self.assertEqual({"exposure_ev": 0.5, "contrast": 0.3}, calls[0]["settings"])
        self.assertEqual(("jpeg", 2048), (calls[0]["format"], calls[0]["long_edge"]))
        self.assertTrue(calls[0]["destination"].is_relative_to(self.library_dir), "every render stays in the library")
        self.assertIn("develop_changed", kinds)
        self.assertEqual("developed", sidecar["preview_kind"])
        self.assertEqual({"exposure_ev": 0.5, "contrast": 0.3}, changed.details["settings"])
        self.assertEqual("developed", changed.details["preview_kind"])
        self.assertEqual(sorted(("sharpness", "exposure", "clipping", "face_quality", "eye_quality")),
                         sorted(changed.details["metrics"]))
        self.assertEqual(metrics.sharpness, changed.details["metrics"]["sharpness"])

    def burst(self, library, names=("DSC0002.jpg", "DSC0003.jpg", "DSC0004.jpg"), raw=True):
        """Import the base frame plus `names`, merge them into one burst, and (by default) mark all as raw."""
        for name in names:
            Image.new("RGB", (320, 240), (90, 90, 90)).save(self.source_dir / name, quality=95)
        library.import_path(self.source_dir)
        library.merge_groups([group["id"] for group in library.list_groups()])
        ids = [photo.id for photo in library.catalog.list_photos()]
        if raw:
            with library.catalog.connection:
                library.catalog.connection.execute("UPDATE photos SET format = 'ARW'")
        return ids

    def run_group_job(self, library, source_id, calls=None):
        with patch("lumen.library.render_raw", side_effect=self.develop_render([] if calls is None else calls)):
            job = library.start_develop_group_job(source_id)
            self.assertTrue(library.wait_for_job(job.id, 10))
        return library.job_status(job.id)

    def test_apply_to_group_writes_the_settings_to_every_frame_in_the_group(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"exposure_ev": 0.5}))
                library.save_develop(ids[1], DevelopSettings({"contrast": 0.9}))  # overwritten
            status = self.run_group_job(library, ids[0])
            stored = [library.develop_for(i).to_dict() for i in ids]

        self.assertEqual(("develop_group", "succeeded"), (status["kind"], status["status"]))
        self.assertEqual({"applied": 3, "skipped_non_raw": 0, "skipped_offline": 0, "failed": 0}, status["result"])
        self.assertEqual([{"exposure_ev": 0.5}] * 4, stored)
        self.assertNotIn(str(self.root), json.dumps(status))

    def test_apply_to_group_leaves_each_frames_straighten_angle_alone(self):
        """The angle is set per frame: targets keep their own (or none) and gain everything else."""
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"exposure_ev": 0.5, "straighten_deg": 2.0}))
                library.save_develop(ids[1], DevelopSettings({"contrast": 0.9, "straighten_deg": -3.5}))
            status = self.run_group_job(library, ids[0])
            stored = [library.develop_for(i).to_dict() for i in ids]

        self.assertEqual({"applied": 3, "skipped_non_raw": 0, "skipped_offline": 0, "failed": 0}, status["result"])
        self.assertEqual({"exposure_ev": 0.5, "straighten_deg": 2.0}, stored[0], "the source is untouched")
        self.assertEqual({"exposure_ev": 0.5, "straighten_deg": -3.5}, stored[1])
        self.assertEqual([{"exposure_ev": 0.5}] * 2, stored[2:])

    def test_apply_to_group_refuses_a_source_with_only_a_straighten_angle(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"straighten_deg": 2.0}))
            with self.assertRaisesRegex(ValueError, "^this frame has only a straighten angle, which is set per "
                                                    "frame; there is nothing to apply$"):
                library.start_develop_group_job(ids[0])
            self.assertEqual([], library.catalog.list_jobs())

    def test_apply_to_group_fails_each_frame_when_the_source_becomes_angle_only_mid_job(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library, names=("DSC0002.jpg",))
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"exposure_ev": 0.5, "straighten_deg": 2.0}))
            fingerprint = library.catalog.get_photo(ids[0]).fingerprint
            real = library.catalog.group_photo_ids

            def narrow(group_id):  # runs at start, before the job: the source becomes angle-only
                library.catalog.save_develop(ids[0], DevelopSettings({"straighten_deg": 2.0}), fingerprint)
                return real(group_id)

            renders = []
            with patch.object(library.catalog, "group_photo_ids", side_effect=narrow):
                status = self.run_group_job(library, ids[0], renders)
            stored = library.develop_for(ids[1])

        self.assertEqual("succeeded", status["status"])
        self.assertEqual((0, 1), (status["result"]["applied"], status["result"]["failed"]))
        self.assertEqual(["DSC0002.jpg: the source frame has only a straighten angle now; there is nothing to apply"],
                         status["log_tail"])
        self.assertIsNone(stored)
        self.assertEqual([], renders, "nothing was saved, so nothing was rendered")

    def test_apply_to_group_includes_rejected_frames(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"exposure_ev": 0.5}))
            library.catalog.connection.execute("UPDATE photos SET decision = 'reject' WHERE id = ?", (ids[2],))
            library.catalog.connection.commit()
            self.run_group_job(library, ids[0])
            stored = library.develop_for(ids[2])

        self.assertEqual({"exposure_ev": 0.5}, stored.to_dict())

    def test_apply_to_group_skips_and_counts_non_raw_members(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"exposure_ev": 0.5}))
            library.catalog.connection.execute("UPDATE photos SET format = 'JPG' WHERE id = ?", (ids[1],))
            library.catalog.connection.commit()
            summary = self.run_group_job(library, ids[0])["result"]
            stored = library.develop_for(ids[1])

        self.assertEqual((1, 2), (summary["skipped_non_raw"], summary["applied"]))
        self.assertIsNone(stored)

    def test_develop_copy_reaches_a_nef_burst_mate(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"exposure_ev": 0.5}))
            library.catalog.connection.execute("UPDATE photos SET format = 'NEF' WHERE id = ?", (ids[1],))
            library.catalog.connection.commit()
            summary = self.run_group_job(library, ids[0])["result"]
            stored = library.develop_for(ids[1])

        self.assertEqual((0, 3), (summary["skipped_non_raw"], summary["applied"]))
        self.assertEqual({"exposure_ev": 0.5}, stored.to_dict())

    def test_apply_to_group_skips_and_counts_frames_whose_original_is_missing(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"exposure_ev": 0.5}))
            (self.source_dir / "DSC0003.jpg").unlink()
            status = self.run_group_job(library, ids[0])
            summary = status["result"]

        self.assertEqual("succeeded", status["status"])
        self.assertEqual((1, 2, 0), (summary["skipped_offline"], summary["applied"], summary["failed"]))

    def test_apply_to_group_counts_a_failed_render_and_logs_it_by_name(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library, names=("DSC0002.jpg",))
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"exposure_ev": 0.5}))
            before = library.catalog.get_photo(ids[1])
            with patch("lumen.library.render_raw", side_effect=self.develop_render([], fails=True)):
                job = library.start_develop_group_job(ids[0])
                library.wait_for_job(job.id, 10)
            status = library.job_status(job.id)
            after = library.catalog.get_photo(ids[1])
            stored = library.develop_for(ids[1])

        self.assertIsNone(stored)
        self.assertEqual((before.preview_kind, before.preview_path), (after.preview_kind, after.preview_path))
        self.assertEqual(1, status["result"]["failed"])
        self.assertTrue(status["log_tail"][0].startswith("DSC0002.jpg: "))

    def test_copy_to_burst_reports_a_frame_whose_decoder_refuses_a_setting(self):
        """A monochrome mate's decoder has no sharpness control: that one fails by name, the rest are copied."""
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"sharpness": 0.6}))
            render = self.develop_render([])

            def refuse_one(source, *args, **kwargs):
                if Path(source).name == "DSC0003.jpg":
                    raise library_module.DevelopError(
                        "The raw developer could not develop DSC0003.jpg: this file's decoder has no sharpness control.")
                return render(source, *args, **kwargs)

            with patch("lumen.library.render_raw", side_effect=refuse_one):
                job = library.start_develop_group_job(ids[0])
                self.assertTrue(library.wait_for_job(job.id, 10))
            status = library.job_status(job.id)
            copied = {photo_id: library.develop_for(photo_id) for photo_id in ids[1:]}
            refused = library.catalog.photo_by_path(str((self.source_dir / "DSC0003.jpg").resolve())).id

        self.assertEqual((2, 1), (status["result"]["applied"], status["result"]["failed"]))
        self.assertEqual(["DSC0003.jpg: The raw developer could not develop DSC0003.jpg: "
                          "this file's decoder has no sharpness control."], status["log_tail"])
        self.assertIsNone(copied.pop(refused))
        self.assertEqual([{"sharpness": 0.6}] * 2, [stored.to_dict() for stored in copied.values()])

    def test_apply_to_group_records_one_develop_applied_to_group_event(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"exposure_ev": 0.5}))
            self.run_group_job(library, ids[0])
            events = [e for e in library.catalog.events_for(ids[0]) if e.kind == "develop_applied_to_group"]
            elsewhere = [e for i in ids[1:] for e in library.catalog.events_for(i) if e.kind == "develop_applied_to_group"]

        self.assertEqual([], elsewhere)
        self.assertEqual(1, len(events))
        self.assertEqual({"source_photo_id": ids[0], "photo_ids": ids[1:]}, events[0].details)

    def test_apply_to_group_refuses_when_the_source_frame_has_no_develop_settings(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library)
            with self.assertRaises(ValueError):
                library.start_develop_group_job(ids[0])
            with self.assertRaises(ValueError):
                library.start_develop_group_job(9999)
            self.assertEqual([], library.catalog.list_jobs())

    def test_apply_to_group_reports_progress_per_frame(self):
        seen = []
        from lumen.jobs import JobContext
        original = JobContext.update_progress
        def spy(context, progress, **kwargs):
            seen.append((kwargs.get("processed"), kwargs.get("total"), progress))
            return original(context, progress, **kwargs)
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"exposure_ev": 0.5}))
            with patch.object(JobContext, "update_progress", spy):
                status = self.run_group_job(library, ids[0])

        self.assertEqual([(1, 3, 1 / 3), (2, 3, 2 / 3), (3, 3, 1.0)], seen)
        self.assertEqual((3, 3, 1.0), (status["processed"], status["total"], status["progress"]))

    def test_apply_to_group_never_touches_frames_outside_the_burst(self):
        outsider = self.source_dir / "DSC0009.jpg"
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library, names=("DSC0002.jpg",))
            Image.new("RGB", (320, 240), (10, 10, 10)).save(outsider, quality=95)
            library.import_path(outsider)
            other = max(photo.id for photo in library.catalog.list_photos())
            with library.catalog.connection:
                library.catalog.connection.execute("UPDATE photos SET format = 'ARW'")
            self.assertNotEqual(library.catalog.get_photo(ids[0]).group_id, library.catalog.get_photo(other).group_id)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"exposure_ev": 0.5}))
            status = self.run_group_job(library, ids[0])

            self.assertIsNone(library.develop_for(other))
        self.assertEqual({"applied": 1, "skipped_non_raw": 0, "skipped_offline": 0, "failed": 0}, status["result"])

    def test_apply_to_group_stops_when_cancelled_and_records_only_what_was_written(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"exposure_ev": 0.5}))
            holder, known = [], threading.Event()  # the worker may render before the job id is known
            def cancel_once_known():
                self.assertTrue(known.wait(10))
                library.job_runner.cancel(holder[0])
            with patch("lumen.library.render_raw", side_effect=self.develop_render([], before_render=cancel_once_known)):
                job = library.start_develop_group_job(ids[0])
                holder.append(job.id)
                known.set()
                library.wait_for_job(job.id, 10)
            stored = [library.develop_for(i) for i in ids[1:]]
            events = [e for e in library.catalog.events_for(ids[0]) if e.kind == "develop_applied_to_group"]

        self.assertEqual(1, sum(item is not None for item in stored), "the remaining frames were not written")
        self.assertEqual([{"source_photo_id": ids[0], "photo_ids": [ids[1]]}], [e.details for e in events])

    def test_apply_to_group_records_the_frames_written_even_when_the_job_crashes(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"exposure_ev": 0.5}))
            good, calls = self.develop_render([]), []
            def crash_on_third(*args, **kwargs):
                calls.append(1)
                if len(calls) == 3:
                    raise RuntimeError("disk on fire")
                return good(*args, **kwargs)
            with patch("lumen.library.render_raw", side_effect=crash_on_third):
                job = library.start_develop_group_job(ids[0])
                library.wait_for_job(job.id, 10)
            events = [e for e in library.catalog.events_for(ids[0]) if e.kind == "develop_applied_to_group"]
            status = library.job_status(job.id)

        self.assertEqual("failed", status["status"])
        self.assertEqual([{"source_photo_id": ids[0], "photo_ids": ids[1:3]}], [e.details for e in events])

    def test_apply_to_group_counts_and_logs_a_frame_that_vanished_mid_job(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            ids = self.burst(library, names=("DSC0002.jpg",))
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(ids[0], DevelopSettings({"exposure_ev": 0.5}))
            real = library.catalog.group_photo_ids
            with patch.object(library.catalog, "group_photo_ids", side_effect=lambda g: real(g) + [9999]):
                status = self.run_group_job(library, ids[0])

        self.assertEqual((1, 1), (status["result"]["applied"], status["result"]["failed"]))
        self.assertEqual(["photo 9999: removed since the job started"], status["log_tail"])

    def test_save_develop_remeasures_metrics(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            before = library.catalog.get_metrics(photo_id)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(photo_id, DevelopSettings({"contrast": 0.9}))
            after = library.catalog.get_metrics(photo_id)

        self.assertNotEqual(before.sharpness, after.sharpness)
        self.assertGreater(after.sharpness, 0.9)

    def vision(self, horizon_deg, face_quality=None):
        return {"face_count": 0, "face_quality": face_quality, "eye_quality": None, "feature_print": None, "horizon_deg": horizon_deg}

    def test_import_stores_the_horizon_and_straighten_auto_levels_it_within_the_usable_band(self):
        for horizon, expected in ((-2.875, 2.9), (3.125, -3.1), (0.2, None), (9.0, None), (None, None)):
            with self.subTest(horizon=horizon), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "frame.jpg"
                Image.new("RGB", (64, 48), "gray").save(source)
                with Library(Settings(library_dir=Path(directory) / "library")) as library, \
                        patch("lumen.library.analyze_faces", return_value=self.vision(horizon)):
                    library.import_path(source)
                    photo_id = library.catalog.list_photos()[0].id
                    self.assertEqual(horizon, library.catalog.horizon_for(photo_id))
                    self.assertEqual(expected, library.straighten_auto(photo_id))

    def test_straighten_auto_is_none_for_an_astro_frame(self):
        with Library(Settings(library_dir=self.library_dir)) as library, \
                patch("lumen.library.analyze_faces", return_value=self.vision(-2.0)):
            (first, second, third), single = self.import_burst(library, (118, 70, 30))
            library.catalog.save_tags(first, {"sky": {"class": "milky_way", "confidence": 0.9}}, "fast-model")
            library.catalog.save_tags(second, {"sky": {"class": "cloud", "confidence": 0.9}}, "fast-model")
            library.catalog.append_event(third, "astro_stacked", {"job_id": 1})
            self.assertEqual([None, 2.0, None, 2.0], [library.straighten_auto(photo_id) for photo_id in (first, second, third, single)])

    def test_a_straightened_preview_never_replaces_the_horizon_measurement(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            with patch("lumen.library.analyze_faces", return_value=self.vision(-2.0)):
                library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])), \
                    patch("lumen.library.analyze_faces", return_value=self.vision(0.1, face_quality=0.6)):
                library.save_develop(photo_id, DevelopSettings({"exposure_ev": 0.5, "straighten_deg": 2.0}))
                self.assertEqual(-2.0, library.catalog.horizon_for(photo_id), "measured on a turned frame: kept")
                self.assertEqual(0.6, library.catalog.get_metrics(photo_id).face_quality, "the rest is re-measured as before")
                library.save_develop(photo_id, DevelopSettings({"exposure_ev": 0.5}))
                self.assertEqual(0.1, library.catalog.horizon_for(photo_id), "with the angle cleared it is measured again")
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])), \
                    patch("lumen.library.analyze_faces", return_value=self.vision(-1.5)):
                library.clear_develop(photo_id)
            self.assertEqual(-1.5, library.catalog.horizon_for(photo_id))
            self.assertEqual(1.5, library.straighten_auto(photo_id))

    def test_refine_previews_measures_the_horizon_of_an_old_frame(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            with patch("lumen.library.analyze_faces", return_value=None):  # imported before the helper measured it
                library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            self.assertIsNone(library.straighten_auto(photo_id))
            with patch("lumen.library.analyze_faces", return_value=self.vision(-2.0)):
                self.refine(library, all_photos=True)
            self.assertEqual(2.0, library.straighten_auto(photo_id))

    def old_frame(self, library, horizon=None):
        """One frame imported before the helper measured horizons, so the catalog holds `horizon`."""
        with patch("lumen.library.analyze_faces", return_value=self.vision(horizon)):
            library.import_path(self.image_path)
        return library.catalog.list_photos()[0].id

    def test_measure_horizon_uses_a_stored_measurement_without_the_helper(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.old_frame(library, -2.0)
            with patch("lumen.library.analyze_faces") as helper, patch("lumen.library.render_raw") as render:
                self.assertEqual(2.0, library.measure_horizon(photo_id))
            helper.assert_not_called()
            render.assert_not_called()

    def test_measure_horizon_measures_the_stored_preview_of_an_undeveloped_frame(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.old_frame(library)
            preview = library.catalog.get_photo(photo_id).preview_path
            with patch("lumen.library.analyze_faces", return_value=self.vision(3.125)) as helper, \
                    patch("lumen.library.render_raw") as render:
                self.assertEqual(-3.1, library.measure_horizon(photo_id))
            self.assertEqual(Path(preview), Path(helper.call_args.args[0]))
            render.assert_not_called()
            self.assertEqual(3.125, library.catalog.horizon_for(photo_id))

    def test_measure_horizon_renders_a_straightened_frame_without_its_angle_and_changes_nothing_else(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.old_frame(library)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(photo_id, DevelopSettings({"exposure_ev": 0.5, "straighten_deg": -7.1}))
            photo = library.catalog.get_photo(photo_id)
            before = (photo.preview_path, photo.preview_kind, Path(photo.preview_path).read_bytes(),
                      library.catalog.get_metrics(photo_id), library.develop_for(photo_id).to_dict(),
                      [(e.kind, e.details) for e in library.catalog.events_for(photo_id)])
            calls, measured = [], []

            def helper(path, executable):
                measured.append((Path(path), Path(path).is_file()))
                return self.vision(-2.0, face_quality=0.9)
            with patch("lumen.library.render_raw", side_effect=self.develop_render(calls)), \
                    patch("lumen.library.analyze_faces", side_effect=helper):
                self.assertEqual(2.0, library.measure_horizon(photo_id))
            photo = library.catalog.get_photo(photo_id)
            after = (photo.preview_path, photo.preview_kind, Path(photo.preview_path).read_bytes(),
                     library.catalog.get_metrics(photo_id), library.develop_for(photo_id).to_dict(),
                     [(e.kind, e.details) for e in library.catalog.events_for(photo_id)])

        self.assertEqual([{"exposure_ev": 0.5}], [call["settings"] for call in calls], "the angle is left out, the rest kept")
        self.assertEqual(library.previews.max_size, calls[0]["long_edge"])
        self.assertNotEqual(Path(photo.preview_path), measured[0][0], "never the turned stored preview")
        self.assertTrue(measured[0][1])
        self.assertFalse(measured[0][0].exists(), "the temporary render is removed")
        self.assertEqual(before, after)

    def test_measure_horizon_stores_nothing_when_the_helper_has_no_answer(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.old_frame(library)
            with patch("lumen.library.analyze_faces", return_value=None):
                self.assertIsNone(library.measure_horizon(photo_id))
            self.assertIsNone(library.catalog.horizon_for(photo_id))
            with patch("lumen.library.analyze_faces", return_value=self.vision(None)):
                self.assertIsNone(library.measure_horizon(photo_id), "no horizon found is measured again next time")

    def test_measure_horizon_never_overwrites_a_measurement(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.old_frame(library, 9.0)
            with patch("lumen.library.analyze_faces", return_value=None) as helper:
                self.assertIsNone(library.measure_horizon(photo_id), "outside the band: no angle")
            helper.assert_not_called()
            self.assertEqual(9.0, library.catalog.horizon_for(photo_id))

    def test_measure_horizon_stores_a_measurement_outside_the_band_but_offers_no_angle(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.old_frame(library)
            with patch("lumen.library.analyze_faces", return_value=self.vision(9.0)):
                self.assertIsNone(library.measure_horizon(photo_id))
            self.assertEqual(9.0, library.catalog.horizon_for(photo_id))

    def test_measure_horizon_offers_no_angle_on_an_astro_frame(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.old_frame(library)
            library.catalog.save_tags(photo_id, {"sky": {"class": "milky_way", "confidence": 0.9}}, "fast-model")
            with patch("lumen.library.analyze_faces", return_value=self.vision(-2.0)):
                self.assertIsNone(library.measure_horizon(photo_id))
            self.assertEqual(-2.0, library.catalog.horizon_for(photo_id))

    def test_measure_horizon_answers_none_without_a_preview_and_refuses_an_unknown_frame(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            photo_id = self.old_frame(library)
            Path(library.catalog.get_photo(photo_id).preview_path).unlink()
            with patch("lumen.library.analyze_faces") as helper:
                self.assertIsNone(library.measure_horizon(photo_id))
            helper.assert_not_called()
            with self.assertRaises(ValueError):
                library.measure_horizon(9999)

    def test_save_develop_leaves_the_group_pick_untouched(self):
        """The decisive test: developing a frame must never move the Best badge."""
        with Library(Settings(library_dir=self.library_dir)) as library:
            (best, alternate, worst), _ = self.import_burst(library, (118, 70, 30))
            group_id = self.group_of(library, best)["id"]
            pick_before = library.catalog.connection.execute(
                "SELECT automatic_pick_id FROM photo_groups WHERE id = ?", (group_id,)).fetchone()[0]
            self.assertEqual(best, pick_before)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(worst, DevelopSettings({"sharpness": 1.0}))
            pick_after = library.catalog.connection.execute(
                "SELECT automatic_pick_id FROM photo_groups WHERE id = ?", (group_id,)).fetchone()[0]
            developed = library.catalog.get_metrics(worst).sharpness
            picked = library.catalog.get_metrics(best).sharpness

        self.assertEqual(pick_before, pick_after)
        self.assertGreater(developed, picked, "the developed frame would have won a re-rank")

    def test_clear_develop_rerenders_with_no_settings_and_marks_it_refined(self):
        calls = []
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            with patch("lumen.library.render_raw", side_effect=self.develop_render(calls)):
                library.save_develop(photo_id, DevelopSettings({"exposure_ev": 1.0}))
                library.clear_develop(photo_id)
                library.clear_develop(photo_id)  # nothing saved any more: no second render
            photo = library.catalog.get_photo(photo_id)
            stored = library.develop_for(photo_id)
            events = library.catalog.events_for(photo_id)
            kinds = [event.kind for event in events]
            cleared = [event for event in events if event.kind == "develop_cleared"][-1]

        self.assertEqual(2, len(calls))
        self.assertEqual({}, calls[1]["settings"])
        self.assertEqual("refined", photo.preview_kind)
        self.assertTrue(Path(photo.preview_path).is_file())
        self.assertIsNone(stored)
        self.assertIn("develop_cleared", kinds)
        self.assertEqual({"exposure_ev": 1.0}, cleared.details["settings"])
        self.assertEqual("refined", cleared.details["preview_kind"])
        self.assertIn("sharpness", cleared.details["metrics"])

    def test_refine_previews_skips_a_developed_frame(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            photo_id = library.catalog.list_photos()[0].id
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(photo_id, DevelopSettings({"exposure_ev": 0.25}))
            developed = Path(library.catalog.get_photo(photo_id).preview_path).read_bytes()

            status = self.refine(library, ("DSC0001",), all_photos=True)

            photo = library.catalog.get_photo(photo_id)
            log = Path(library.catalog.get_job(status["job_id"]).log_path).read_text()

        self.assertEqual({"refined": 0, "skipped": 1, "failed": 0}, status["result"])
        self.assertEqual("developed", photo.preview_kind)
        self.assertEqual(developed, Path(photo.preview_path).read_bytes(), "refine never overwrites a developed preview")
        self.assertIn("DSC0001.jpg", log)
        self.assertNotIn(str(self.root), log)

    def test_save_develop_invalidates_when_the_source_fingerprint_changed(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(photo_id, DevelopSettings({"exposure_ev": 0.5}))
            Image.new("RGB", (320, 240), (10, 200, 10)).save(self.image_path, quality=95)
            calls = []
            with patch("lumen.library.render_raw", side_effect=self.develop_render(calls)):
                with self.assertRaises(library_module.DevelopError) as caught:
                    library.save_develop(photo_id, DevelopSettings({"contrast": 0.4}))
            stored = library.develop_for(photo_id)
            kinds = [event.kind for event in library.catalog.events_for(photo_id)]

        self.assertEqual([], calls, "a changed source is never developed")
        self.assertIsNone(stored)
        self.assertEqual("develop_invalidated_source_replaced", kinds[-1])
        self.assertIn("DSC0001.jpg", str(caught.exception))
        self.assertNotIn(str(self.image_path), str(caught.exception))

    def test_save_develop_refuses_a_source_swapped_during_the_render(self):
        """The render reads the file itself: bytes that change while it runs would be committed as this frame."""
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            embedded = Path(library.catalog.get_photo(photo_id).preview_path)
            swap = lambda: Image.new("RGB", (320, 240), (10, 200, 10)).save(self.image_path, quality=95)
            developed = library.settings.preview_dir / f"{library.catalog.get_photo(photo_id).fingerprint}-2048.jpg"
            with patch("lumen.library.render_raw", side_effect=self.develop_render([], before_render=swap)):
                with self.assertRaises(library_module.DevelopError) as caught:
                    library.save_develop(photo_id, DevelopSettings({"exposure_ev": 0.5}))
            photo = library.catalog.get_photo(photo_id)
            stored = library.develop_for(photo_id)

        self.assertIn("DSC0001.jpg", str(caught.exception))
        self.assertNotIn(str(self.image_path), str(caught.exception))
        self.assertEqual(("embedded", str(embedded)), (photo.preview_kind, photo.preview_path))
        self.assertTrue(embedded.is_file())
        self.assertFalse(developed.exists(), "a render of other bytes is never published")
        self.assertIsNone(stored)

    def test_clear_develop_recovers_a_frame_whose_settings_were_invalidated(self):
        """An invalidated frame stays `developed` with nothing saved, and refine will not touch it; clearing is
        the only way back, so it must re-render even with no settings to drop."""
        original = self.image_path.read_bytes()
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(photo_id, DevelopSettings({"exposure_ev": 0.5}))
            Image.new("RGB", (320, 240), (10, 200, 10)).save(self.image_path, quality=95)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                with self.assertRaises(library_module.DevelopError):
                    library.save_develop(photo_id, DevelopSettings({"contrast": 0.4}))
            stuck = (library.catalog.get_photo(photo_id).preview_kind, library.develop_for(photo_id))
            skipped = self.refine(library, all_photos=True)["result"]

            self.image_path.write_bytes(original)  # the photographer puts the file back
            calls = []
            with patch("lumen.library.render_raw", side_effect=self.develop_render(calls)):
                library.clear_develop(photo_id)
            photo = library.catalog.get_photo(photo_id)
            preview = Path(photo.preview_path).read_bytes()

        self.assertEqual(("developed", None), stuck, "the invalidated frame is stuck on a developed preview")
        self.assertEqual({"refined": 0, "skipped": 1, "failed": 0}, skipped, "refine leaves a developed frame alone")
        self.assertEqual({}, calls[0]["settings"])
        self.assertEqual("refined", photo.preview_kind)
        self.assertTrue(preview.startswith(b"\xff\xd8"), "a fresh JPEG preview was rendered")

    def test_save_develop_takes_the_mutation_lock(self):
        locked = []
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            lock_path = library.settings.library_dir.resolve() / library.settings.mutation_lock_path.name

            def probe():
                with lock_path.open("a+b") as handle:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        locked.append(True)
                    else:
                        fcntl.flock(handle, fcntl.LOCK_UN)
                        locked.append(False)

            render = self.develop_render([], before_render=probe)
            with patch("lumen.library.render_raw", side_effect=render):
                library.save_develop(photo_id, DevelopSettings({"tint": 10}))

        self.assertEqual([True], locked, "the whole develop save runs under the library mutation lock")

    def test_save_develop_surfaces_a_public_message_when_the_helper_fails(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            with patch("lumen.library.render_raw", side_effect=self.develop_render([], fails=True)):
                with self.assertRaises(library_module.DevelopError) as caught:
                    library.save_develop(photo_id, DevelopSettings({"exposure_ev": 0.5}))
            message = str(caught.exception)
            photo = library.catalog.get_photo(photo_id)
            stored = library.develop_for(photo_id)

        self.assertIn("DSC0001.jpg", message)
        self.assertNotIn(str(self.image_path), message)
        self.assertNotIn(str(self.root), message)
        self.assertEqual("embedded", photo.preview_kind, "a failed render never changes the preview kind")
        self.assertIsNone(stored, "a failed render never stores settings")

    def test_save_develop_leaves_the_old_preview_in_place_when_the_render_fails(self):
        first = DevelopSettings({"exposure_ev": 0.5})
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                library.save_develop(photo_id, first)
            preview = Path(library.catalog.get_photo(photo_id).preview_path)
            bytes_before, metrics_before = preview.read_bytes(), library.catalog.get_metrics(photo_id)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([], noisy=False, fails=True)):
                with self.assertRaises(library_module.DevelopError):
                    library.save_develop(photo_id, DevelopSettings({"contrast": 0.9}))
            photo = library.catalog.get_photo(photo_id)
            metrics_after, stored = library.catalog.get_metrics(photo_id), library.develop_for(photo_id)
            leftovers = sorted(path.name for path in library.settings.preview_dir.iterdir()
                               if path.name.startswith(".") or path.suffix != ".jpg")

        self.assertEqual(bytes_before, preview.read_bytes())
        self.assertEqual(metrics_before, metrics_after)
        self.assertEqual(("developed", str(preview)), (photo.preview_kind, photo.preview_path))
        self.assertEqual(first, stored, "the saved settings still describe the shown preview")
        self.assertEqual([], leftovers, "a failed render leaves no temporary file behind")

    def test_import_skips_frames_in_the_cleared_ledger_unless_included(self):
        cleared = self.source_dir / "a.jpg"
        Image.new("RGB", (320, 240), (200, 40, 40)).save(cleared)
        fingerprint = library_module.fingerprint_file(cleared)
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.catalog.record_cleared([fingerprint], "2026-10-24T00:00:00+00:00")
            skipped = library.import_path(self.source_dir)
            paths_after_skip = {photo.path for photo in library.catalog.list_photos()}
            included = library.import_path(self.source_dir, include_cleared=True)
            paths_after_include = {photo.path for photo in library.catalog.list_photos()}
            ledger = library.catalog.cleared_fingerprints()

        self.assertEqual((2, 1, 1, 0), (skipped.discovered, skipped.imported, skipped.previously_cleared, skipped.failed))
        self.assertNotIn(str(cleared.resolve()), paths_after_skip)
        self.assertEqual((1, 1, 0), (included.imported, included.updated, included.previously_cleared))
        self.assertIn(str(cleared.resolve()), paths_after_include)
        self.assertIn(fingerprint, ledger)

    def test_import_with_include_cleared_restores_the_work_from_the_newest_trash_snapshot(self):
        from lumen.domain import CropRect, DevelopSettings, PhotoEdit
        backup = self.root / "backup"
        backup.mkdir()
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            photo = library.catalog.list_photos()[0]
            library.catalog.set_rating(photo.id, 4)
            library.catalog.set_decision(photo.id, "flag")
            library.catalog.set_manual_pick(photo.id)
            library.catalog.save_tags(photo.id, {"description": "Lion at dusk", "subjects": ["lion"]}, "fast-model")
            library.catalog.save_develop(photo.id, DevelopSettings({"exposure_ev": 0.5}), photo.fingerprint)
            library.catalog.save_crop(PhotoEdit(
                photo_id=photo.id, candidate_id="crop-0123456789abcdef", rect=CropRect(0.25, 0.1, 0.5, 0.8),
                aspect="4:5", source_width=320, source_height=240, author="manual", rationale="Padded face",
                selected_at=datetime.now(timezone.utc)))
            library.set_location(photo.id, "-24.5 26.3", scope="frame")
            library.set_place(photo.id, "Our camp", "South Africa", scope="frame", remember=False)
            library.clear_workspace("CLEAR")
            shutil.copy2(self.image_path, backup / "DSC0001.ARW.jpg")
            self.assertEqual(1, library.import_path(backup).previously_cleared)
            summary = library.import_path(backup, include_cleared=True)
            restored = library.catalog.list_photos()[0]
            crop = library.catalog.get_crop(restored.id)
            develop = library.catalog.get_develop(restored.id)
            tags = library.catalog.get_tags(restored.id)
            typed = library.location_typed(restored)
            ledger = library.catalog.cleared_fingerprints()
            again = library.import_path(backup)

        self.assertEqual((1, 1, 0), (summary.imported, summary.restored, summary.previously_cleared))
        self.assertEqual((4, "flag", True, "Our camp", "South Africa", -24.5, 26.3),
                         (restored.rating, restored.decision, restored.manual_pick, restored.place,
                          restored.place_country, restored.latitude, restored.longitude))
        self.assertTrue(typed)
        self.assertEqual("crop-0123456789abcdef", crop.candidate_id)
        self.assertEqual({"exposure_ev": 0.5}, develop.to_dict())
        self.assertEqual("Lion at dusk", tags["data"]["description"])
        self.assertEqual(set(), ledger)
        self.assertEqual((0, 1, 0), (again.imported, again.updated, again.previously_cleared))

    def test_import_with_include_cleared_restores_merged_bursts_from_the_same_path_or_a_backup(self):
        shots = self.root / "shots"
        shots.mkdir()
        for name, hour in (("a.jpg", 10), ("b.jpg", 12), ("c.jpg", 14)):  # three bursts, hours apart
            exif = Image.Exif(); exif[36867] = f"2026:10:22 {hour}:00:00"
            Image.new("RGB", (120, 90), (hour * 10, 0, 0)).save(shots / name, exif=exif)
        backup = self.root / "backup"
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(shots)
            groups = library.catalog.list_groups()
            library.merge_groups([groups[0]["id"], groups[1]["id"]])  # a and b become one burst; c stays alone

            def bursts():
                return sorted(sorted(Path(photo["path"]).name for photo in group["photos"])
                              for group in library.catalog.list_groups())

            merged = bursts()
            library.clear_workspace("CLEAR")
            library.import_path(shots, include_cleared=True)
            same_path = bursts()
            library.clear_workspace("CLEAR")
            shutil.copytree(shots, backup)
            library.import_path(backup, include_cleared=True)
            moved_drive = bursts()
        self.assertEqual([["a.jpg", "b.jpg"], ["c.jpg"]], merged)
        self.assertEqual(merged, same_path, "a resume from the same path keeps the merge")
        self.assertEqual(merged, moved_drive, "a resume from a backup re-aims the merge at the anchor's new path")

    def test_import_job_reports_previously_cleared_and_can_include_them(self):
        cleared = self.source_dir / "a.jpg"
        Image.new("RGB", (320, 240), (200, 40, 40)).save(cleared)
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.catalog.record_cleared([library_module.fingerprint_file(cleared)], "2026-10-24T00:00:00+00:00")
            status = self.run_job(library, library.start_import_job(self.source_dir))
            rows = len(library.catalog.list_photos())
            included = self.run_job(library, library.start_import_job(self.source_dir, include_cleared=True))

        self.assertEqual({"discovered": 2, "imported": 1, "updated": 0, "skipped": 0, "failed": 0, "previously_cleared": 1,
                          "restored": 0}, status["result"])
        self.assertEqual(1, rows)
        self.assertEqual({"discovered": 2, "imported": 1, "updated": 0, "skipped": 1, "failed": 0, "previously_cleared": 0,
                          "restored": 0}, included["result"])

    def test_import_job_skips_cataloged_matching_photos_without_preview_work(self):
        second = self.source_dir / "DSC0002.jpg"
        Image.new("RGB", (320, 240), (20, 20, 20)).save(second)
        settings = Settings(library_dir=self.library_dir)
        with Library(settings) as library:
            library.import_path(self.source_dir)
            events_before = len(library.catalog.events_for(library.catalog.list_photos()[0].id))
            added = self.source_dir / "DSC0003.jpg"
            Image.new("RGB", (320, 240), (200, 20, 20)).save(added)
            real = library_module.ExifToolPreviewProvider.create_preview
            with patch.object(library_module.ExifToolPreviewProvider, "create_preview", autospec=True, side_effect=real) as preview, \
                    patch("lumen.library.measure_image", wraps=library_module.measure_image) as measure:
                status = self.run_job(library, library.start_import_job(self.source_dir))
            photos = library.catalog.list_photos()
            events_after = len(library.catalog.events_for(photos[0].id))

        self.assertEqual("succeeded", status["status"])
        self.assertEqual("import", status["kind"])
        self.assertEqual([added.resolve()], [call.args[1] for call in preview.call_args_list])
        self.assertEqual(1, measure.call_count)
        self.assertEqual({"discovered": 3, "imported": 1, "updated": 0, "skipped": 2, "failed": 0, "previously_cleared": 0, "restored": 0}, status["result"])
        self.assertEqual((3, 3), (status["processed"], status["total"]))
        self.assertEqual(3, len(photos))
        self.assertEqual(events_before, events_after)
        manifest = json.loads((self.library_dir / "outputs" / "jobs" / str(status["job_id"]) / "manifest.json").read_text())
        self.assertEqual(("import", str(self.source_dir.resolve())), (manifest["kind"], manifest["path"]))
        self.assertTrue((self.library_dir / "outputs" / "jobs" / str(status["job_id"]) / "job.log").is_file())

    def test_import_job_cancel_between_files_regroups_and_keeps_imported_rows(self):
        for index in (2, 3):
            Image.new("RGB", (320, 240), (index * 40, 20, 20)).save(self.source_dir / f"DSC000{index}.jpg")
        original = Library._import_one
        holder = {}

        def import_then_cancel(library, source, *args, **kwargs):
            photo_id = original(library, source, *args, **kwargs)
            holder["library"].cancel_job(holder["job"].id)
            return photo_id

        with Library(Settings(library_dir=self.library_dir)) as library:
            holder["library"] = library
            with patch.object(Library, "_import_one", import_then_cancel):
                holder["job"] = library.start_import_job(self.source_dir)
                status = self.run_job(library, holder["job"])
            photos = library.catalog.list_photos()
            groups = library.list_groups()

        self.assertEqual("cancelled", status["status"])
        self.assertEqual(["DSC0001.jpg"], [Path(photo.path).name for photo in photos])
        self.assertIsNotNone(photos[0].group_id)
        self.assertEqual(1, len(groups))
        self.assertEqual(1, len(list((self.library_dir / "sidecars").glob("*.lumen.json"))))

    def test_import_job_records_source_replaced_mid_job_and_continues(self):
        second = self.source_dir / "DSC0002.jpg"
        Image.new("RGB", (320, 240), (20, 20, 20)).save(second)
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            prior = library.catalog.photo_by_path(str(second.resolve())).fingerprint
            Image.new("RGB", (320, 240), (90, 20, 20)).save(second)
            hashed = library_module.fingerprint_file(second)
            added = self.source_dir / "DSC0003.jpg"
            Image.new("RGB", (320, 240), (20, 90, 20)).save(added)
            real = library_module.ExifToolPreviewProvider.create_preview
            swapped = []

            def swap_between_hash_and_preview(provider, source, destination):
                if source.name == "DSC0002.jpg" and not swapped:
                    Image.new("RGB", (320, 240), (5, 5, 200)).save(second)
                    swapped.append(source)
                return real(provider, source, destination)

            with patch.object(library_module.ExifToolPreviewProvider, "create_preview", autospec=True,
                              side_effect=swap_between_hash_and_preview):
                status = self.run_job(library, library.start_import_job(self.source_dir))
            changed = library.catalog.photo_by_path(str(second.resolve()))
            failure = library.catalog.events_for(changed.id)[-1]
            new_photo = library.catalog.photo_by_path(str(added.resolve()))
            imported = library.catalog.events_for(new_photo.id)[-1]
            photo_count = library.photo_count()

        self.assertEqual("succeeded", status["status"])
        self.assertEqual({"discovered": 3, "imported": 1, "updated": 0, "skipped": 1, "failed": 1, "previously_cleared": 0, "restored": 0}, status["result"])
        self.assertEqual(prior, changed.fingerprint, "the row keeps its prior identity, never mismatched content")
        self.assertEqual("import_failed", failure.kind)
        self.assertIn("source changed during import", failure.details["error"])
        self.assertEqual(library_module.fingerprint_file(second), failure.details["source_fingerprint"])
        self.assertEqual(status["job_id"], failure.details["job_id"])
        self.assertFalse((self.library_dir / "previews" / f"{hashed}.jpg").exists())
        self.assertEqual(("imported", status["job_id"]), (imported.kind, imported.details["job_id"]))
        self.assertEqual(3, photo_count)

    def test_import_job_label_is_basename_only(self):
        nested = self.source_dir / "private trip folder"
        nested.mkdir()
        long_name = "a" * 226 + ".jpg"
        Image.new("RGB", (320, 240), (20, 20, 20)).save(nested / long_name)
        self.image_path.unlink()
        Image.new("RGB", (320, 240), (20, 90, 20)).save(nested / "zz.jpg")
        with Library(Settings(library_dir=self.library_dir)) as library:
            labels = []
            original = Library._import_one

            def record_label(worker, source, *args, **kwargs):
                labels.append(worker.catalog.get_job(job_ids[0]).label)
                return original(worker, source, *args, **kwargs)

            job_ids = []
            with patch.object(Library, "_import_one", record_label):
                job = library.start_import_job(self.source_dir)
                job_ids.append(job.id)
                status = self.run_job(library, job)
            job = library.catalog.get_job(job.id)

        self.assertEqual([None, long_name[:200]], labels)
        self.assertEqual("zz.jpg", job.label)
        self.assertEqual("zz.jpg", status["label"])
        text = json.dumps(status)
        self.assertNotIn("private trip folder", text)
        self.assertNotIn(str(self.root), text)

    def test_tag_job_skips_tagged_unless_retag_and_records_failures_without_stopping(self):
        for index in (2, 3):
            Image.new("RGB", (320, 240), (index * 40, 20, 20)).save(self.source_dir / f"DSC000{index}.jpg")

        class FlakyTagger:
            model = "test-vlm"

            def __init__(self, failing):
                self.failing = failing
                self.calls = []

            def tag(self, preview, *, vocabulary=None, place=None):
                self.calls.append(preview)
                if preview == self.failing:
                    raise TagResponseError(f"bad response for {preview}")
                return TagResult("A frame", ["frame"], "room", [], 0.9, "{}")

        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.source_dir)
            first, second, third = library.catalog.list_photos()
            library.tag_photo(first.id, FlakyTagger(None))
            tagger = FlakyTagger(Path(second.preview_path))
            status = self.run_job(library, library.start_tag_job(tagger, scope="all"))
            manifest = json.loads((self.library_dir / "outputs" / "jobs" / str(status["job_id"]) / "manifest.json").read_text())
            second_kinds = library.catalog.events_for(second.id)
            third_event = library.catalog.events_for(third.id)[-1]
            third_tags = library.catalog.get_tags(third.id)
            retagger = FlakyTagger(None)
            retag_status = self.run_job(library, library.start_tag_job(retagger, scope="all", retag=True))
            with self.assertRaises(ValueError):
                library.start_tag_job(retagger, retag="yes")

        self.assertEqual("succeeded", status["status"])
        self.assertEqual("tag", status["kind"])
        self.assertEqual([Path(second.preview_path), Path(third.preview_path)], tagger.calls)
        self.assertEqual({"kind": "tag", "retag": False, "failed_photo_ids": [second.id]}, {key: manifest[key] for key in ("kind", "retag", "failed_photo_ids")})
        self.assertEqual({"tagged": 1, "skipped": 1, "failed": 1}, status["result"])
        self.assertEqual("tag_failed", second_kinds[-1].kind)
        self.assertEqual(status["job_id"], second_kinds[-1].details["job_id"])
        self.assertEqual(status["job_id"], third_event.details["job_id"])
        self.assertEqual("A frame", third_tags["data"]["description"])
        self.assertTrue(status["log_tail"])
        self.assertNotIn(str(self.root), json.dumps(status))
        self.assertEqual(3, len(retagger.calls))
        self.assertEqual({"tagged": 3, "skipped": 0, "failed": 0}, retag_status["result"])

    def test_interrupted_import_job_completes_on_rerun_of_same_folder(self):
        for index in (2, 3):
            Image.new("RGB", (320, 240), (index * 40, 20, 20)).save(self.source_dir / f"DSC000{index}.jpg")
        settings = Settings(library_dir=self.library_dir)
        with Library(settings) as library:
            library.import_path(self.image_path)
            stale = library.catalog.create_job(kind="import", manifest_path="/stale/manifest.json", log_path="/stale/job.log")
            library.catalog.update_job(stale.id, status="running", label="DSC0001.jpg", processed=1, total=3)
        with Library(settings) as library:
            library.job_runner
            self.assertEqual("interrupted", library.job_status(stale.id)["status"])
            status = self.run_job(library, library.start_import_job(self.source_dir))
            paths = [photo.path for photo in library.catalog.list_photos()]

        self.assertEqual("succeeded", status["status"])
        self.assertEqual({"discovered": 3, "imported": 2, "updated": 0, "skipped": 1, "failed": 0, "previously_cleared": 0, "restored": 0}, status["result"])
        self.assertEqual(3, len(paths))
        self.assertEqual(len(paths), len(set(paths)))

    def test_import_job_rejects_missing_and_unsupported_paths_before_creating_a_job(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            for path in (self.source_dir / "missing.ARW", self.source_dir / "notes.txt"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    library.start_import_job(path)
            self.assertEqual([], library.catalog.list_jobs())

    def make_card(self, count=2, video=False):
        separate_volumes = patch("lumen.ingest._device", side_effect=str)  # tests share one temp volume
        separate_volumes.start()
        self.addCleanup(separate_volumes.stop)
        card = self.root / "CARD"
        (card / "DCIM" / "100MSDCF").mkdir(parents=True)
        if video:
            clip = card / "PRIVATE" / "M4ROOT" / "CLIP" / "C0001.MP4"
            clip.parent.mkdir(parents=True)
            clip.write_bytes(b"\x00\x00\x00\x18ftypXAVC video bytes")
            os.utime(clip, (datetime(2026, 10, 20, 12).timestamp(),) * 2)
        for index in range(1, count + 1):
            path = card / "DCIM" / "100MSDCF" / f"DSC0000{index}.JPG"
            Image.new("RGB", (320, 240), (index * 70, 20, 20)).save(path)
            os.utime(path, (datetime(2026, 10, 20, 12, 0, index).timestamp(),) * 2)
        self.primary = self.root / "primary"
        self.mirror = self.root / "mirror"
        self.primary.mkdir()
        self.mirror.mkdir()
        return card

    def failing_copy(self, root, name):
        real = ingest_module.copy_verified

        def copy(source, destination, **kwargs):
            if destination.is_relative_to(root.resolve()) and source.name == name:
                raise ingest_module.IngestVerifyError(f"copy of {source.name} did not verify")
            return real(source, destination, **kwargs)
        return patch("lumen.ingest.copy_verified", side_effect=copy)

    def test_ingest_job_imports_primary_copies_not_card_and_records_mirror_path(self):
        card = self.make_card(video=True)
        with Library(Settings(library_dir=self.library_dir)) as library:
            status = self.run_job(library, library.start_ingest_job(card, self.primary, self.mirror))
            photos = library.catalog.list_photos()
            job = library.catalog.get_job(status["job_id"])
            events = {photo.id: library.catalog.events_for(photo.id) for photo in photos}
            sidecars = {photo.id: [path.read_text() for path in library.sidecars.paths(photo)] for photo in photos}

        self.assertEqual("succeeded", status["status"])
        self.assertEqual("ingest", status["kind"])
        snapshot = status["ingest"].pop("snapshot")
        self.assertEqual({"copied": 3, "verified": 3, "already_present": 0, "failed": 0, "files": 3, "skipped": 0,
                          "unreadable": 0, "card_verified_everywhere": True, "manifest": "manifest.json"}, status["ingest"])
        for root in (self.primary, self.mirror):
            clip = root / "2026-10-20" / "PRIVATE" / "M4ROOT" / "CLIP" / "C0001.MP4"
            self.assertEqual((card / "PRIVATE" / "M4ROOT" / "CLIP" / "C0001.MP4").read_bytes(), clip.read_bytes(),
                             "videos are copied and verified, though never imported")
        self.assertRegex(snapshot, r"^\d{8}T\d{6}Z\.sqlite3$")
        job_dir = self.library_dir / "outputs" / "ingest" / str(job.id)
        self.assertEqual(str(job_dir / "manifest.json"), job.result_path)
        self.assertTrue((job_dir / "ingest.log").is_file())
        self.assertEqual("DSC00002.JPG", status["label"])
        relative = Path("2026-10-20") / "DCIM" / "100MSDCF"
        self.assertEqual([str(self.primary.resolve() / relative / f"DSC0000{index}.JPG") for index in (1, 2)],
                         sorted(photo.path for photo in photos))
        for photo in photos:
            name = Path(photo.path).name
            self.assertEqual(str(self.mirror.resolve() / relative / name), photo.mirror_path)
            kinds = [event.kind for event in events[photo.id]]
            self.assertIn("imported", kinds)
            ingested = next(event for event in events[photo.id] if event.kind == "ingested")
            self.assertEqual({"job_id": job.id, "destination": "primary", "mirror": True}, {
                key: ingested.details[key] for key in ("job_id", "destination", "mirror")})
            sidecar, xmp = sidecars[photo.id]
            self.assertEqual(photo.mirror_path, json.loads(sidecar)["source"]["mirror_path"])
            self.assertIn("ingested", xmp)
        manifest = json.loads((job_dir / "manifest.json").read_text())
        self.assertEqual(1, manifest["schema_version"])
        self.assertEqual(str(card.resolve()), manifest["card"])
        self.assertEqual([str(self.primary.resolve()), str(self.mirror.resolve())], manifest["destinations"])
        self.assertTrue(manifest["finished_at"])
        self.assertEqual(snapshot, manifest["snapshot"])
        self.assertEqual(3, len(manifest["files"]))
        self.assertEqual({"discovered": 2, "imported": 2, "updated": 0, "skipped": 0, "failed": 0, "previously_cleared": 0}, manifest["import"])
        self.assertNotIn(str(self.root), json.dumps(status))

    def test_ingest_job_cancel_between_files_leaves_no_partial_or_final_half_file(self):
        card = self.make_card(3)
        real = ingest_module.copy_verified
        holder = {}

        def copy_then_cancel(source, destination, **kwargs):
            digest = real(source, destination, **kwargs)
            holder["library"].cancel_job(holder["job"].id)
            return digest

        with Library(Settings(library_dir=self.library_dir)) as library:
            holder["library"] = library
            with patch("lumen.ingest.copy_verified", side_effect=copy_then_cancel):
                holder["job"] = library.start_ingest_job(card, self.primary, self.mirror)
                status = self.run_job(library, holder["job"])
            photo_count = library.photo_count()

        self.assertEqual("cancelled", status["status"])
        self.assertFalse(status["ingest"]["card_verified_everywhere"])
        self.assertEqual(0, photo_count, "a cancelled ingest imports nothing")
        copies = [path for root in (self.primary, self.mirror) for path in root.rglob("*") if path.is_file()]
        self.assertEqual([], [path for path in copies if "lumen-partial" in path.name])
        self.assertEqual(2, len(copies), "the file in progress finishes on every destination, then the job stops")
        for path in copies:
            self.assertEqual((card / path.relative_to(path.parents[3]).relative_to("2026-10-20")).read_bytes(), path.read_bytes())
        self.assertFalse((self.primary / "lumen-catalog-backups").exists())
        manifest = json.loads((self.library_dir / "outputs" / "ingest" / str(status["job_id"]) / "manifest.json").read_text())
        self.assertEqual(1, len(manifest["files"]))
        self.assertEqual(3, manifest["summary"]["files"])

    def test_ingest_job_mirror_failure_blocks_card_verified_everywhere_but_still_imports_primary(self):
        card = self.make_card()
        with Library(Settings(library_dir=self.library_dir)) as library, self.failing_copy(self.mirror, "DSC00002.JPG"):
            status = self.run_job(library, library.start_ingest_job(card, self.primary, self.mirror))
            photos = {Path(photo.path).name: photo for photo in library.catalog.list_photos()}
            second_ingested = next(event for event in library.catalog.events_for(photos["DSC00002.JPG"].id) if event.kind == "ingested")

        self.assertEqual("succeeded", status["status"])
        self.assertEqual((False, 1, 1), (status["ingest"]["card_verified_everywhere"], status["ingest"]["failed"], status["ingest"]["verified"]))
        self.assertEqual(["DSC00001.JPG", "DSC00002.JPG"], sorted(photos))
        self.assertIsNotNone(photos["DSC00001.JPG"].mirror_path)
        self.assertIsNone(photos["DSC00002.JPG"].mirror_path)
        self.assertFalse(second_ingested.details["mirror"])
        self.assertTrue(any("did not verify" in line for line in status["log_tail"]))
        self.assertIsNotNone(status["ingest"]["snapshot"])

    def test_ingest_job_writes_catalog_snapshot_beside_primary_copies(self):
        card = self.make_card()
        real_fcntl = fcntl.fcntl
        synced = []

        def record(descriptor, command, *args):
            if command == fcntl.F_FULLFSYNC:
                synced.append(Path(real_fcntl(descriptor, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0").decode()).name)
            return real_fcntl(descriptor, command, *args)

        with Library(Settings(library_dir=self.library_dir)) as library, patch("lumen.ingest.fcntl.fcntl", side_effect=record):
            status = self.run_job(library, library.start_ingest_job(card, self.primary))
        backups = self.primary / "lumen-catalog-backups"
        self.assertIn(f".{status['ingest']['snapshot']}.partial", synced, "the snapshot is flushed to the media before its rename")
        self.assertEqual("lumen-catalog-backups", synced[-1])
        self.assertEqual([status["ingest"]["snapshot"]], [path.name for path in backups.iterdir()])
        with closing(sqlite3.connect(backups / status["ingest"]["snapshot"])) as snapshot:
            self.assertEqual(2, snapshot.execute("SELECT COUNT(*) FROM photos").fetchone()[0])
        self.assertTrue(status["ingest"]["card_verified_everywhere"], "one destination is every requested destination")

    def test_ingest_job_copies_cleared_frames_but_does_not_import_them(self):
        card = self.make_card()
        cleared = card / "DCIM" / "100MSDCF" / "DSC00001.JPG"
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.catalog.record_cleared([library_module.fingerprint_file(cleared)], "2026-10-24T00:00:00+00:00")
            status = self.run_job(library, library.start_ingest_job(card, self.primary))
            names = [Path(photo.path).name for photo in library.catalog.list_photos()]
            job = library.catalog.get_job(status["job_id"])

        self.assertEqual("succeeded", status["status"])
        self.assertEqual(cleared.read_bytes(), next(self.primary.rglob("DSC00001.JPG")).read_bytes(), "ingest never drops a file")
        self.assertEqual(["DSC00002.JPG"], names)
        manifest = json.loads(Path(job.result_path).read_text())
        self.assertEqual({"discovered": 2, "imported": 1, "updated": 0, "skipped": 0, "failed": 0, "previously_cleared": 1},
                         manifest["import"])

    def test_ingest_job_with_primary_failure_skips_import_and_snapshot(self):
        card = self.make_card()
        with Library(Settings(library_dir=self.library_dir)) as library, self.failing_copy(self.primary, "DSC00001.JPG"):
            status = self.run_job(library, library.start_ingest_job(card, self.primary, self.mirror))
            photo_count = library.photo_count()
            job = library.catalog.get_job(status["job_id"])

        self.assertEqual("succeeded", status["status"])
        self.assertFalse(status["ingest"]["card_verified_everywhere"])
        self.assertIsNone(status["ingest"]["snapshot"])
        self.assertEqual(0, photo_count)
        self.assertFalse((self.primary / "lumen-catalog-backups").exists())
        self.assertEqual(str(self.library_dir / "outputs" / "ingest" / str(job.id) / "manifest.json"), job.result_path)

    def test_ingest_job_rejects_unsafe_destinations_before_creating_a_job(self):
        card = self.make_card()
        with Library(Settings(library_dir=self.library_dir)) as library:
            for primary, mirror in ((self.library_dir, None), (self.primary, self.primary), (card / "DCIM", None)):
                with self.subTest(primary=primary, mirror=mirror), self.assertRaises(ValueError):
                    library.start_ingest_job(card, primary, mirror)
            self.assertEqual([], library.catalog.list_jobs())


    def test_tagger_for_refuses_roles_whose_model_is_not_loaded(self):
        live = {"version": "0.7.2", "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
        with tempfile.TemporaryDirectory() as directory, patch("lumen.library.get_server_status", return_value=live):
            with Library(Settings(library_dir=Path(directory))) as library:
                self.assertEqual(("fast", "Qwen3-VL-8B-Instruct-4bit"), (library.tagger_for("fast").role, library.tagger_for("fast").model))
                with self.assertRaisesRegex(RuntimeError, "review model Qwen3.8-27B-4bit is not loaded in oMLX"):
                    library.tagger_for("review")
                with self.assertRaises(ValueError):
                    library.tagger_for("judge")
        with tempfile.TemporaryDirectory() as directory, patch("lumen.library.get_server_status", side_effect=OmlxError("down")):
            with Library(Settings(library_dir=Path(directory))) as library:
                with self.assertRaisesRegex(RuntimeError, "fast model .* is not loaded in oMLX; oMLX is offline"):
                    library.tagger_for("fast")

    def remote_tagger(self, role="fast", *, key=None, listing=("small", "big"), **fields):
        """tagger_for on a remote engine with a fake Keychain, a fake listing and a fake tagger class."""
        from lumen import omlx
        omlx.reset_models()
        self.addCleanup(omlx.reset_models)
        fields = {"ai_engine": "base", "base_url": "http://pc.local:11434", "base_fast_model": "small"} | fields
        listing = {"side_effect": listing} if isinstance(listing, Exception) else {"return_value": list(listing)}
        with tempfile.TemporaryDirectory() as directory, patch("lumen.library.keychain") as keychain, \
                patch("lumen.omlx.list_models", **listing) as models, patch("lumen.library.OmlxTagger") as tagger, \
                patch("lumen.library.get_server_status", side_effect=AssertionError("oMLX is not asked on a remote engine")):
            keychain.get_key.return_value = key
            with Library(Settings(library_dir=Path(directory), **fields)) as library:
                library.tagger_for(role)
        return tagger, models

    def test_tagger_for_base_builds_a_base_tagger(self):
        tagger, models = self.remote_tagger()
        tagger.assert_called_once_with("http://pc.local:11434", "small", api_key=None, role="fast", engine="base")
        models.assert_called_once()
        tagger, _ = self.remote_tagger("review", key="sk-abc12345", ai_engine="online", online_url="https://api.example.com/v1",
                                       online_review_model="big")
        tagger.assert_called_once_with("https://api.example.com/v1", "big", api_key="sk-abc12345", role="review", engine="online")

    def test_tagger_for_a_held_listing_does_not_ask_again(self):
        from lumen import omlx
        with patch("lumen.omlx.list_models", return_value=["small"]):
            omlx.refresh_models("base", "http://pc.local:11434", None)
        self.addCleanup(omlx.reset_models)
        with tempfile.TemporaryDirectory() as directory, patch("lumen.library.keychain") as keychain, \
                patch("lumen.omlx.list_models", side_effect=AssertionError("already held")), patch("lumen.library.OmlxTagger"):
            keychain.get_key.return_value = None
            settings = Settings(library_dir=Path(directory), ai_engine="base", base_url="http://pc.local:11434", base_fast_model="small")
            with Library(settings) as library:
                library.tagger_for("fast")

    def test_tagger_for_without_an_address_says_so(self):
        with self.assertRaisesRegex(RuntimeError, "^Base has no address: add one in Settings$"):
            self.remote_tagger(base_url="")

    def test_tagger_for_online_without_a_key_says_so(self):
        with self.assertRaisesRegex(RuntimeError, "^Online has no key: add one in Settings$"):
            self.remote_tagger("review", ai_engine="online", online_url="https://api.example.com/v1", online_review_model="big")

    def test_tagger_for_unreachable_base_says_it_did_not_answer(self):
        with self.assertRaisesRegex(RuntimeError, "^Base did not answer: Base request failed: timed out$"):
            self.remote_tagger(listing=OmlxError("Base request failed: timed out"))

    def test_tagger_for_a_refused_listing_gives_the_reason_once(self):
        with self.assertRaisesRegex(RuntimeError, "^Base did not answer: <urlopen error refused>$"):
            self.remote_tagger(listing=OmlxError("Base model list request failed: <urlopen error refused>"))

    def test_tagger_for_names_a_missing_or_unoffered_model(self):
        with self.assertRaisesRegex(RuntimeError, "^choose a fast model for Base in Settings$"):
            self.remote_tagger(base_fast_model="")
        with self.assertRaisesRegex(RuntimeError, "^fast model gone is not offered by Base$"):
            self.remote_tagger(base_fast_model="gone")
        tagger, _ = self.remote_tagger(base_fast_model="typed", listing=())  # no listing: the typed name is used as it is
        self.assertEqual("typed", tagger.call_args.args[1])

    def test_tagger_for_never_puts_the_key_in_a_refusal(self):
        import urllib.error
        from lumen import omlx
        omlx.reset_models()
        self.addCleanup(omlx.reset_models)
        body = io.BytesIO(json.dumps({"error": {"message": "bad key sk-abc12345"}}).encode())
        refused = urllib.error.HTTPError("http://pc.local:11434/v1/models", 401, "Unauthorized", {}, body)
        fields = {"ai_engine": "base", "base_url": "http://pc.local:11434", "base_fast_model": "small"}
        with tempfile.TemporaryDirectory() as directory, patch("lumen.library.keychain") as keychain, \
                patch("lumen.omlx.urllib.request.build_opener") as opener:  # the real listing, a refusing service
            opener.return_value.open.side_effect = refused
            keychain.get_key.return_value = "sk-abc12345"
            with Library(Settings(library_dir=Path(directory), **fields)) as library, self.assertRaises(RuntimeError) as refusal:
                library.tagger_for("fast")
        self.assertEqual("Base did not answer: HTTP Error 401: Unauthorized: bad key <key>", str(refusal.exception))

    def test_tag_job_keepers_scope_applies_vocabulary_and_high_confidence_species_only(self):
        class FakeTagger:
            model, role = "fast-model", "fast"
            calls = []

            def tag(self, preview, *, vocabulary=None, place=None):
                FakeTagger.calls.append(sorted(vocabulary))
                return TagResult("Penguins", ["Gentoo Penguin", "snow", "krill"], "ice", [], 0.9, '{"raw": true}',
                                 species=[{"name": "gentoo penguin", "confidence": 0.82}, {"name": "chinstrap penguin", "confidence": 0.4}],
                                 conditions=["overcast", "spindrift"])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(3):
                Image.new("RGB", (120, 90), (index, 0, 0)).save(root / f"p{index}.jpg")
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                photos = library.catalog.list_photos()
                library.set_decision(photos[2].id, "reject")  # three single-frame bursts: two keepers, one rejected
                job = library.start_tag_job(FakeTagger(), scope="keepers")
                library.wait_for_job(job.id)
                status = library.job_status(job.id)
                data = library.catalog.get_tags(photos[0].id)["data"]
                event = [e for e in library.catalog.events_for(photos[0].id) if e.kind == "tagged"][-1]
                sidecar = json.loads(library.sidecars.paths(photos[0])[0].read_text())
                xmp = library.sidecars.paths(photos[0])[1].read_text()
                self.assertIsNone(library.catalog.get_tags(photos[2].id))
                learned = load_vocabulary(library.settings)
                learn_event = [e for e in library.catalog.events_for(photos[0].id) if e.kind == "vocabulary_learned"][-1]
        self.assertEqual("succeeded", status["status"])
        self.assertEqual(2, status["processed"])
        # The vocabulary learns from the model: free-text words become keywords and join <library>/vocabulary.json;
        # only a weak species (< 0.6) stays a suggestion.
        self.assertEqual(["gentoo penguin", "ice", "overcast", "snow", "krill", "spindrift"], data["subjects"])
        self.assertEqual(["chinstrap penguin"], data["suggested"])
        self.assertEqual(["snow", "krill", "spindrift"], learned["learned"])
        self.assertNotIn("chinstrap penguin", learn_event.details["words"], "a weak species teaches nothing")
        self.assertEqual(["snow", "krill", "spindrift"], learn_event.details["words"])
        self.assertEqual("fast", event.details["role"])
        self.assertEqual('{"raw": true}', event.details["raw_response"])
        self.assertEqual(["gentoo penguin", "ice", "overcast", "snow", "krill", "spindrift"], sidecar["keywords"])
        self.assertIn("<rdf:li>gentoo penguin</rdf:li>", xmp)
        self.assertIn("<rdf:li>krill</rdf:li>", xmp)
        self.assertEqual(2, len(FakeTagger.calls))
        self.assertIn("wildlife", FakeTagger.calls[0])

    @patch("lumen.library.is_raw", new=lambda path: True)  # the JPEGs stand in for raws
    def test_batch_frame_count_matches_what_the_job_sends(self):
        class FakeTagger:
            model, role = "fast-model", "fast"
            def __init__(self): self.sent = []
            def tag(self, preview, *, vocabulary=None, place=None):
                self.sent.append(preview)
                return TagResult("d", ["ice"], "", [], 0.9, "{}", species=[], conditions=[])
            def review_rejects(self, preview):
                self.sent.append(preview)
                return RejectReview([], False, 0.8, "{}")
            def caption(self, preview, *, place=None):
                self.sent.append(preview)
                return Caption("Cap.", "Alt.", "{}")
            def triage_astro(self, preview, *args, **kwargs):
                self.sent.append(preview)
                return AstroTriage("night_sky", 0.9, [], "{}")

        def sent(start, **options):
            tagger = FakeTagger()
            job = start(tagger, **options)
            self.assertEqual("succeeded", self.run_job(library, job)["status"])
            return len(set(tagger.sent))  # a frame sent for several steps counts once

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(3):
                Image.new("RGB", (120, 90), (index * 60, 0, 0)).save(root / f"p{index}.jpg")
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                photos = library.catalog.list_photos()
                library.set_decision(photos[2].id, "reject")  # two keepers, one reject
                library.tag_photo(photos[0].id, FakeTagger())  # one keeper already tagged
                self.assertEqual(2, library.batch_frame_count("cull"))  # two lone keepers, neither advised yet
                for kind, start, options in (
                        ("tag", library.start_tag_job, {"scope": "keepers"}),
                        ("tag", library.start_tag_job, {"scope": "all", "retag": True}),
                        ("review_rejects", library.start_reject_review_job, {"scope": "all"}),
                        ("assist", lambda tagger, **o: library.start_assist_job(tagger, tagger, **o), {"scope": "keepers"}),
                        ("assist", lambda tagger, **o: library.start_assist_job(tagger, tagger, **o), {"scope": "keepers", "redo": True}),
                        ("triage", library.start_triage_job, {"group_id": library.list_groups()[0]["id"]})):
                    with self.subTest(kind=kind, options=options):
                        count = library.batch_frame_count(kind, **options)
                        self.assertEqual(count, sent(start, **options))
                        self.assertGreater(count, 0)
                self.assertEqual(0, library.batch_frame_count("assist", scope="keepers"))  # everything done now

    def test_tag_job_explicit_ids_validate_and_keyword_add_remove_round_trip(self):
        class FakeTagger:
            model, role = "fast-model", "fast"
            def tag(self, preview, *, vocabulary=None, place=None):
                return TagResult("d", ["ice"], "", [], 0.9, "{}", species=[], conditions=[])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            Image.new("RGB", (120, 90)).save(root / "p.jpg")
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root / "p.jpg")
                photo_id = library.catalog.list_photos()[0].id
                with self.assertRaisesRegex(ValueError, "unknown photo ID: 99"):
                    library.start_tag_job(FakeTagger(), scope=[photo_id, 99])
                with self.assertRaises(ValueError):
                    library.start_tag_job(FakeTagger(), scope=[])
                job = library.start_tag_job(FakeTagger(), scope=[photo_id])
                library.wait_for_job(job.id)
                library.catalog.save_tags(photo_id, library.catalog.get_tags(photo_id)["data"] | {"suggested": ["krill"]}, "fast-model")
                added = library.add_keyword(photo_id, "krill")
                self.assertEqual((["ice", "krill"], []), (added["subjects"], added["suggested"]))
                self.assertIn("krill", load_vocabulary(library.settings)["learned"], "a hand-accepted keyword teaches the vocabulary")
                removed = library.remove_keyword(photo_id, "ice")
                self.assertEqual((["krill"], ["ice"]), (removed["subjects"], removed["suggested"]))
                with self.assertRaisesRegex(ValueError, "already applied"):
                    library.add_keyword(photo_id, "KRILL")
                kinds = [e.kind for e in library.catalog.events_for(photo_id)]
                self.assertEqual(["keyword_added", "vocabulary_learned", "keyword_removed"], kinds[-3:])

    def test_typed_keyword_is_applied_learned_and_recorded_as_the_photographers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            Image.new("RGB", (120, 90)).save(root / "p.jpg")
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root / "p.jpg")
                photo_id = library.catalog.list_photos()[0].id
                added = library.add_keyword(photo_id, " Lion ")
                self.assertEqual({"photo_id": photo_id, "subjects": ["Lion"], "suggested": []}, added)
                tags = library.catalog.get_tags(photo_id)
                self.assertEqual(("photographer", ""), (tags["model"], tags["data"]["description"]))
                self.assertEqual((["Lion"], ["Lion"]), (tags["data"]["photographer"], tags["data"]["typed"]))
                self.assertIn("Lion", load_vocabulary(library.settings)["learned"])
                for bad in ("lion", "#bad", "", "   ", "x" * 41):
                    with self.subTest(bad=bad), self.assertRaises(ValueError):
                        library.add_keyword(photo_id, bad)
                with self.assertRaisesRegex(ValueError, "unknown photo ID"):
                    library.add_keyword(99, "zebra")
                library.catalog.save_tags(photo_id, library.catalog.get_tags(photo_id)["data"] | {"suggested": ["krill"]}, "fast-model")
                added = library.add_keyword(photo_id, "krill")
                self.assertEqual((["Lion", "krill"], []), (added["subjects"], added["suggested"]))
                self.assertEqual(["Lion", "krill"], library.catalog.get_tags(photo_id)["data"]["photographer"])
                removed = library.remove_keyword(photo_id, "Lion")
                self.assertEqual((["krill"], []), (removed["subjects"], removed["suggested"]), "a typed word is dropped, not suggested")
                data = library.catalog.get_tags(photo_id)["data"]
                self.assertEqual((["krill"], []), (data["photographer"], data["typed"]))
                removed = library.remove_keyword(photo_id, "krill")
                self.assertEqual(([], ["krill"]), (removed["subjects"], removed["suggested"]))
                self.assertEqual([], library.catalog.get_tags(photo_id)["data"]["photographer"])
                events = [(e.kind, e.details) for e in library.catalog.events_for(photo_id)
                          if e.kind in ("keyword_added", "vocabulary_learned", "keyword_removed")]
                self.assertEqual([("keyword_added", {"keyword": "Lion", "typed": True}), ("vocabulary_learned", {"words": ["Lion"]}),
                                  ("keyword_added", {"keyword": "krill", "typed": False}), ("vocabulary_learned", {"words": ["krill"]}),
                                  ("keyword_removed", {"keyword": "Lion"}), ("keyword_removed", {"keyword": "krill"})], events)
                library.catalog.save_tags(photo_id, library.catalog.get_tags(photo_id)["data"] | {"suggested": ["seal"]}, "fast-model")
                self.assertEqual([], library.add_keyword(photo_id, "Seal")["suggested"], "a typed word takes a case-matching suggestion")

    def test_retag_keeps_photographer_keywords_first_and_adds_model_words(self):
        class FakeTagger:
            model, role = "fast-model", "fast"
            subjects = ["ice"]
            def tag(self, preview, *, vocabulary=None, place=None):
                return TagResult("d", list(self.subjects), "", [], 0.9, "{}", species=[], conditions=[])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            Image.new("RGB", (120, 90)).save(root / "p.jpg")
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root / "p.jpg")
                photo_id = library.catalog.list_photos()[0].id
                library.tag_photo(photo_id, FakeTagger())
                library.add_keyword(photo_id, "Lion")
                library.remove_keyword(photo_id, "ice")
                FakeTagger.subjects = ["ice", "sea"]
                library.tag_photo(photo_id, FakeTagger())
                data = library.catalog.get_tags(photo_id)["data"]
                self.assertEqual(["Lion", "ice", "sea"], data["subjects"], "a removed model word is not protected and may return")
                self.assertEqual((["Lion"], ["Lion"]), (data["photographer"], data["typed"]))
                library.remove_keyword(photo_id, "sea")
                library.add_keyword(photo_id, "Sea")
                library.tag_photo(photo_id, FakeTagger())
                data = library.catalog.get_tags(photo_id)["data"]
                self.assertEqual(["Lion", "Sea", "ice"], data["subjects"], "the photographer's casing wins")
                self.assertEqual((["Lion", "Sea"], ["Lion", "Sea"]), (data["photographer"], data["typed"]))
                library.forget_keyword("lion")
                library.tag_photo(photo_id, FakeTagger())
                self.assertNotIn("Lion", library.catalog.get_tags(photo_id)["data"]["subjects"], "a forgotten word stays gone after a retag")

    def _two_tagged_photos(self, root: Path, library: Library) -> tuple[int, int]:
        for index in range(2):
            Image.new("RGB", (120 + index, 90), (index * 40, 0, 0)).save(root / f"k{index}.jpg")
        library.import_path(root)
        a, b = sorted(photo.id for photo in library.catalog.list_photos())
        library.catalog.save_tags(a, {"subjects": ["ice", "bay"], "suggested": []}, "fast-model")
        library.catalog.save_tags(b, {"subjects": ["Ice"], "suggested": []}, "fast-model")
        return a, b

    def test_forget_keyword_strips_every_photo_and_rewrites_sidecars(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with Library(Settings(library_dir=root / "library")) as library:
                a, b = self._two_tagged_photos(root, library)
                result = library.forget_keyword("ice")
                self.assertEqual({"word": "ice", "removed_from": 2}, result)
                self.assertEqual(["bay"], library.catalog.get_tags(a)["data"]["subjects"])
                self.assertEqual([], library.catalog.get_tags(b)["data"]["subjects"])
                sidecar = json.loads(library.sidecars.paths(library.catalog.get_photo(a))[0].read_text())
                self.assertEqual(["bay"], sidecar["keywords"])
                event = [e for e in library.catalog.events_for(None) if e.kind == "keyword_forgotten"][-1]
                self.assertEqual({"word": "ice", "removed_from": 2}, event.details)
                self.assertIn("ice", load_vocabulary_blocked(library.settings))
                self.assertEqual({"word": "ice", "removed_from": 0}, library.forget_keyword("ice"))

    def test_vocabulary_report_counts_photos_per_word(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with Library(Settings(library_dir=root / "library")) as library:
                self._two_tagged_photos(root, library)
                report = library.vocabulary_report()
                self.assertEqual(2, report["counts"]["ice"])
                self.assertEqual(1, report["counts"]["bay"])
                self.assertEqual([], report["blocked"])
                self.assertIn("gentoo penguin", report["categories"]["wildlife"])

    def test_add_suggested_species_learns_as_wildlife(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with Library(Settings(library_dir=root / "library")) as library:
                a, _ = self._two_tagged_photos(root, library)
                library.catalog.save_tags(a, {"subjects": [], "suggested": ["skua chick"],
                                              "species": [{"name": "Skua Chick", "confidence": 0.4}]}, "fast-model")
                library.add_keyword(a, "skua chick")
                vocab = load_vocabulary(library.settings)
                self.assertIn("skua chick", vocab["wildlife"])
                self.assertNotIn("skua chick", vocab.get("learned", []))

    def test_reject_review_job_stores_problems_and_never_changes_decisions(self):
        class FakeTagger:
            model, role = "fast-model", "fast"
            def review_rejects(self, preview):
                blurry = preview.stat().st_size % 2 == 0  # deterministic per generated preview
                return RejectReview([{"kind": "motion_blur", "confidence": 0.84}] if blurry else [], blurry, 0.8, '{"r":1}')

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(4):
                Image.new("RGB", (120 + index, 90), (index * 20, 0, 0)).save(root / f"p{index}.jpg")
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                job = library.start_reject_review_job(FakeTagger(), scope="all")
                library.wait_for_job(job.id)
                photos = library.catalog.list_photos()
                self.assertTrue(all(photo.decision == "none" for photo in photos))
                suggestions = library.reject_suggestions()
                self.assertEqual(sorted(s["photo_id"] for s in suggestions),
                                 sorted(p.id for p in photos if library.catalog.get_tags(p.id)["data"]["problems"]["suggest_reject"]))
                first = photos[0].id
                event = [e for e in library.catalog.events_for(first) if e.kind == "reject_suggested"][-1]
                self.assertEqual(("fast", '{"r":1}'), (event.details["role"], event.details["raw_response"]))
                self.assertEqual("succeeded", library.job_status(job.id)["status"])

    def test_batch_job_sends_frames_side_by_side_on_online_and_one_at_a_time_otherwise(self):
        class FakeTagger:
            model, role = "fast-model", "fast"
            def __init__(self):
                self.lock, self.active, self.peak = threading.Lock(), 0, 0
            def review_rejects(self, preview):
                with self.lock:
                    self.active += 1
                    self.peak = max(self.peak, self.active)
                threading.Event().wait(0.05)
                with self.lock:
                    self.active -= 1
                return RejectReview([], False, 0.8, "{}")

        for engine, peak in (("online", library_module.ONLINE_PARALLEL), ("base", 1), ("mac", 1)):
            with self.subTest(engine=engine), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for index in range(8):
                    Image.new("RGB", (120 + index, 90), (index * 20, 0, 0)).save(root / f"p{index}.jpg")
                with Library(Settings(library_dir=root / "library", ai_engine=engine)) as library:
                    library.import_path(root)
                    tagger = FakeTagger()
                    job = library.start_reject_review_job(tagger, scope="all")
                    library.wait_for_job(job.id)
                    self.assertEqual("succeeded", library.job_status(job.id)["status"])
                    self.assertEqual(peak, tagger.peak)
                    self.assertTrue(all("problems" in library.catalog.get_tags(photo.id)["data"]
                                        for photo in library.catalog.list_photos()))
                    self.assertEqual(8, library.job_status(job.id)["processed"])

    def test_apply_reject_suggestions_uses_ids_not_counts_and_keep_dismisses(self):  # Review Focus
        class FakeTagger:
            model, role = "fast-model", "fast"
            def review_rejects(self, preview):
                return RejectReview([{"kind": "misfire", "confidence": 0.9}], True, 0.9, "{}")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(3):
                Image.new("RGB", (120, 90), (index, 0, 0)).save(root / f"p{index}.jpg")
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                library.wait_for_job(library.start_reject_review_job(FakeTagger(), scope="all").id)
                a, b, c = [s["photo_id"] for s in library.reject_suggestions()]
                library.set_decision(c, "reject")  # decided elsewhere while the list was on screen
                with self.assertRaisesRegex(ValueError, f"photo {c} is not a current reject suggestion"):
                    library.apply_reject_suggestions([a, c], "reject")
                self.assertEqual("none", library.catalog.get_photo(a).decision)
                result = library.apply_reject_suggestions([a], "reject")
                self.assertEqual(([a], ["reject"], 1), ([d["photo_id"] for d in result["decided"]], [d["decision"] for d in result["decided"]], result["remaining"]))
                self.assertEqual({"photo_id", "decision", "rating", "group_id", "automatic_pick_id"}, set(result["decided"][0]))
                self.assertEqual("reject", library.catalog.get_photo(a).decision)
                result = library.apply_reject_suggestions([b], "keep")
                self.assertEqual(([b], ["none"], 0), ([d["photo_id"] for d in result["decided"]], [d["decision"] for d in result["decided"]], result["remaining"]))
                self.assertEqual("none", library.catalog.get_photo(b).decision)
                self.assertIn("dismissed_at", library.catalog.get_tags(b)["data"]["problems"])
                with self.assertRaises(ValueError):
                    library.apply_reject_suggestions([b], "maybe")

    def test_reject_review_merges_into_existing_tags_and_records_failures(self):
        class FakeTagger:
            model, role = "fast-model", "fast"
            def review_rejects(self, preview):
                raise OmlxError("offline")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            Image.new("RGB", (120, 90)).save(root / "p.jpg")
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                photo_id = library.catalog.list_photos()[0].id
                library.catalog.save_tags(photo_id, {"subjects": ["ice"]}, "other")
                job = library.start_reject_review_job(FakeTagger(), scope=[photo_id])
                library.wait_for_job(job.id)
                self.assertEqual({"reviewed": 0, "skipped": 0, "failed": 1, "suggested": 0}, library.job_status(job.id)["result"])
                self.assertEqual("reject_review_failed", library.catalog.events_for(photo_id)[-1].kind)
                FakeTagger.review_rejects = lambda self, preview: RejectReview([], False, 0.7, "{}")
                library.wait_for_job(library.start_reject_review_job(FakeTagger(), scope=[photo_id]).id)
                data = library.catalog.get_tags(photo_id)["data"]
                self.assertEqual((["ice"], False, []), (data["subjects"], data["problems"]["suggest_reject"], data["problems"]["kinds"]))

    def test_tag_job_still_tags_a_photo_that_only_has_reject_problems(self):
        class FakeTagger:
            model, role = "fast-model", "fast"
            def review_rejects(self, preview):
                return RejectReview([], False, 0.7, "{}")
            def tag(self, preview, vocabulary=None, place=None):
                return TagResult("ice", ["ice"], "", [], 0.9, "{}")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            Image.new("RGB", (120, 90)).save(root / "p.jpg")
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                library.wait_for_job(library.start_reject_review_job(FakeTagger(), scope="all").id)
                job = library.start_tag_job(FakeTagger(), scope="all")
                library.wait_for_job(job.id)
                self.assertEqual(1, library.job_status(job.id)["result"]["tagged"])
                self.assertIn("problems", library.catalog.get_tags(library.catalog.list_photos()[0].id)["data"])

    def test_assist_job_tags_reviews_and_captions_keepers_and_skips_finished_work(self):
        from lumen.omlx import RejectReview, TagResult

        class FakeFast:
            model, role, tags, reviews = "fast-model", "fast", 0, 0
            def tag(self, preview, *, vocabulary=None, place=None):
                FakeFast.tags += 1
                return TagResult("A lion", ["lion"], "savanna", [], 0.9, "{}", species=[{"name": "lion", "confidence": 0.95}], conditions=[])
            def review_rejects(self, preview):
                FakeFast.reviews += 1
                return RejectReview([], False, 0.8, "{}")

        class FakeReview:
            model, role, captions = "review-model", "review", 0
            def caption(self, preview, *, place=None):
                FakeReview.captions += 1
                return Caption("Lion at rest.", "A lion lying in dry grass.", "{}")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(3):
                Image.new("RGB", (120, 90), (index * 40, 0, 0)).save(root / f"p{index}.jpg")
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                photos = library.catalog.list_photos()
                library.set_caption(photos[0].id, caption="Mine.", alt_text="My alt.")  # photographer's words are never replaced
                job = library.start_assist_job(FakeFast(), FakeReview(), scope="keepers")
                library.wait_for_job(job.id)
                status = library.job_status(job.id)
                data = [library.catalog.get_tags(photo.id)["data"] for photo in photos]
                again = library.start_assist_job(FakeFast(), FakeReview(), scope="keepers")
                library.wait_for_job(again.id)
                rerun = library.job_status(again.id)
                redo = library.start_assist_job(FakeFast(), FakeReview(), scope="keepers", redo=True)
                library.wait_for_job(redo.id)
                redone = library.job_status(redo.id)
                redone_captions = [library.catalog.get_tags(photo.id)["data"]["caption"] for photo in photos]
        self.assertEqual(("assist", "succeeded", 3), (status["kind"], status["status"], status["processed"]))
        self.assertEqual({"tagged": 3, "reviewed": 3, "captioned": 2, "skipped": 0, "failed": 0, "suggested": 0}, status["result"])
        self.assertTrue(all(item["description"] == "A lion" and "problems" in item for item in data))
        self.assertEqual(["Mine.", "Lion at rest.", "Lion at rest."], [item["caption"] for item in data])
        self.assertEqual({"tagged": 0, "reviewed": 0, "captioned": 0, "skipped": 3, "failed": 0, "suggested": 0}, rerun["result"], "a rerun does no model work")
        self.assertEqual({"tagged": 3, "reviewed": 3, "captioned": 2, "skipped": 0, "failed": 0, "suggested": 0}, redone["result"], "redo repeats model work")
        self.assertEqual(["Mine.", "Lion at rest.", "Lion at rest."], redone_captions, "redo never replaces the photographer's caption")
        self.assertEqual((6, 6, 4), (FakeFast.tags, FakeFast.reviews, FakeReview.captions))

    @patch("lumen.library.is_raw", new=lambda path: True)  # the JPEGs stand in for raws
    def test_cull_job_picks_each_burst_with_the_review_model_and_develops_the_pick(self):
        from lumen.omlx import DevelopAdvice

        class FakeReview:
            model, role, critiques, advice = "review-model", "review", 0, 0
            def critique_burst(self, frames):
                FakeReview.critiques += 1
                return BurstCritique(frames[-1][0], "Best timing.", 0.72, "{}")
            def suggest_develop(self, render, *, settings, feedback=None, histogram_note=None):
                FakeReview.advice += 1
                return DevelopAdvice({"exposure_ev": 0.3}, "Lift the shadows.", "{}")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); self._burst(root)
            Image.new("RGB", (120, 90)).save(root / "lone.jpg")  # a one-frame burst: no critique, still developed
            calls = []
            with patch("lumen.library.render_raw", side_effect=self.develop_render(calls)), \
                    Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                burst = next(group for group in library.list_groups() if len(group["photos"]) == 3)
                last = burst["photos"][-1]["id"]
                self.assertNotEqual(last, burst["automatic_pick_id"])
                job = library.start_cull_job(FakeReview())
                library.wait_for_job(job.id)
                status = library.job_status(job.id)
                burst = next(group for group in library.list_groups() if len(group["photos"]) == 3)
                self.assertEqual(last, burst["automatic_pick_id"], "the model's frame becomes the pick")
                kinds = [event.kind for event in library.catalog.events_for(last)]
                self.assertIn("model_pick", kinds)
                self.assertNotIn("manual_pick", kinds, "the model's pick is never recorded as the photographer's")
                self.assertTrue(library.catalog.get_photo(last).model_pick)
                self.assertEqual({"exposure_ev": 0.3}, library.latest_develop_advice(last)["settings"])
                self.assertEqual({"exposure_ev": 0.3}, library.develop_for(last).to_dict(), "the pick is developed")
                self.assertEqual("developed", library.catalog.get_photo(last).preview_kind)
                lone = next(group for group in library.list_groups() if len(group["photos"]) == 1)["photos"][0]["id"]
                self.assertEqual({"exposure_ev": 0.3}, library.develop_for(lone).to_dict(), "a lone frame is developed too")
                library.clear_develop(lone)  # the photographer undoes the job's develop
                library.set_pick(burst["photos"][0]["id"])  # the photographer overrules the model
                again = library.start_cull_job(FakeReview())
                library.wait_for_job(again.id)
                rerun = library.job_status(again.id)["result"]
                burst = next(group for group in library.list_groups() if len(group["photos"]) == 3)
                self.assertEqual(burst["photos"][0]["id"], burst["automatic_pick_id"], "a rerun keeps the hand pick")
                self.assertIsNone(library.develop_for(lone), "a rerun never redoes a develop the photographer cleared")
                redo = library.start_cull_job(FakeReview(), redo=True)
                library.wait_for_job(redo.id)
                redone = library.job_status(redo.id)["result"]
                burst = next(group for group in library.list_groups() if len(group["photos"]) == 3)
                self.assertEqual(burst["photos"][0]["id"], burst["automatic_pick_id"], "redo never replaces a hand pick")
        self.assertEqual(("cull", "succeeded", 2), (status["kind"], status["status"], status["processed"]))
        self.assertEqual({"picked": 1, "advised": 2, "developed": 2, "skipped": 0, "failed": 0}, status["result"])
        self.assertEqual({"picked": 0, "advised": 1, "developed": 1, "skipped": 1, "failed": 0}, rerun,
                         "a rerun critiques nothing; it advises and develops only the hand pick, which had no advice yet")
        self.assertEqual({"picked": 0, "advised": 2, "developed": 1, "skipped": 0, "failed": 0}, redone,
                         "redo develops the cleared lone frame again but never overwrites the hand pick's settings")
        self.assertEqual((1, 5), (FakeReview.critiques, FakeReview.advice), "a hand-picked burst is never critiqued")
        self.assertEqual(5 + 4 + 1, len(calls), "one render per advice, per develop, and for the clear")

    @patch("lumen.library.is_raw", new=lambda path: True)  # the JPEGs stand in for raws
    def test_cull_job_logs_a_burst_that_changed_and_carries_on(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); self._burst(root)
            for index in range(3):
                exif = Image.Exif(); exif[36867] = f"2026:10:22 21:00:0{index}"
                Image.new("RGB", (120, 90), (0, index * 30, 0)).save(root / f"c{index}.jpg", exif=exif)
            Image.new("RGB", (120, 90)).save(root / "lone.jpg")
            settings = Settings(library_dir=root / "library")

            class FakeReview:
                model, role, calls, target = "review-model", "review", 0, None
                def critique_burst(self, frames):
                    FakeReview.calls += 1
                    if FakeReview.calls == 1:  # another window un-rejects X while the job runs
                        with Library(settings) as other:
                            other.set_decision(FakeReview.target, "none")
                        return BurstCritique(frames[-1][0], "Best timing.", 0.72, "{}")
                    return BurstCritique(str(FakeReview.target), "X is best.", 0.72, "{}")
                def suggest_develop(self, render, *, settings, feedback=None, histogram_note=None):
                    return DevelopAdvice({"exposure_ev": 0.3}, "Lift the shadows.", "{}")

            with patch("lumen.library.render_raw", side_effect=self.develop_render([])), Library(settings) as library:
                library.import_path(root)
                second = next(group for group in library.list_groups()
                              if Path(group["photos"][0]["path"]).name.startswith("c"))
                FakeReview.target = second["photos"][-1]["id"]
                library.set_decision(FakeReview.target, "reject")
                lone = next(group for group in library.list_groups() if len(group["photos"]) == 1)["photos"][0]["id"]
                job = library.start_cull_job(FakeReview())
                library.wait_for_job(job.id)
                status = library.job_status(job.id)
                log = Path(library.catalog.get_job(job.id).log_path).read_text()
                lone_advice = library.latest_develop_advice(lone)
        self.assertEqual("succeeded", status["status"], (log, status))
        self.assertEqual(1, status["result"]["failed"], status["result"])
        self.assertIsNotNone(lone_advice, "the lone frame after the changed burst is still advised")
        self.assertIn("changed", log)

    def test_cull_job_does_not_regroup_the_catalog(self):
        from unittest.mock import Mock

        class FakeReview:
            model, role = "review-model", "review"
            def critique_burst(self, frames):
                return BurstCritique(frames[-1][0], "Best timing.", 0.72, "{}")
            def suggest_develop(self, render, *, settings, feedback=None, histogram_note=None):
                return DevelopAdvice({"exposure_ev": 0.3}, "Lift the shadows.", "{}")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); self._burst(root)
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])), \
                    Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                regroup = Mock()
                with patch.object(Library, "_regroup_and_write_sidecars", regroup):
                    job = library.start_cull_job(FakeReview())
                    library.wait_for_job(job.id)
                status = library.job_status(job.id)
        self.assertEqual("succeeded", status["status"])
        regroup.assert_not_called()

    def cull_raws(self, root, review, *, lone=("lone",), jpegs=(), burst=True, before=lambda library, ids: None,
                  render=None):
        """Import a three-frame burst (b0-b2) and one-frame bursts, each measured 2 degrees off level, let the catalog
        see all but `jpegs` as the raws they stand in for, then run the cull job. Answers (status, ids, library)."""
        if burst:
            self._burst(root)
        for index, name in enumerate((*lone, *jpegs)):
            exif = Image.Exif(); exif[36867] = f"2026:10:23 {10 + index}:00:00"
            Image.new("RGB", (120, 90), (0, 40 * index, 90)).save(root / f"{name}.jpg", exif=exif)
        library = Library(Settings(library_dir=root / "library"))
        self.addCleanup(library.close)
        turning = self.develop_render([])
        render = render or (lambda *args, **kwargs: replace(turning(*args, **kwargs),
                                                            supported={"lens_correction": False, "straighten": True}))
        with patch("lumen.library.analyze_faces", return_value=self.vision(-2.0)):
            library.import_path(root)
            ids = {}
            for photo in library.catalog.list_photos():
                path = Path(photo.path)
                if path.stem not in jpegs:
                    path = path.rename(path.with_suffix(".ARW"))
                    with library.catalog.connection:
                        library.catalog.connection.execute("UPDATE photos SET path = ?, format = 'ARW' WHERE id = ?",
                                                           (str(path), photo.id))
                ids[path.stem] = photo.id
            with patch("lumen.library.render_raw", side_effect=render):
                before(library, ids)
                job = library.start_cull_job(review)
                library.wait_for_job(job.id)
        return library.job_status(job.id), ids, library

    def develop_events(self, library, photo_id):
        return [event.details for event in library.catalog.events_for(photo_id) if event.kind == "develop_changed"]

    def test_cull_job_saves_an_advised_angle_and_angle_only_advice_on_each_pick(self):
        for returned in ({"exposure_ev": 0.3, "straighten_deg": 2.0}, {"straighten_deg": 2.0}):
            class FakeReview:
                model, role = "review-model", "review"
                def critique_burst(self, frames):
                    return BurstCritique(frames[-1][0], "Best timing.", 0.72, "{}")
                def suggest_develop(self, render, *, settings, feedback=None, histogram_note=None, **kwargs):
                    return DevelopAdvice(dict(returned), "Level it.", "{}")

            with self.subTest(returned=returned), tempfile.TemporaryDirectory() as directory:
                status, ids, library = self.cull_raws(Path(directory), FakeReview())
                self.assertEqual({"picked": 1, "advised": 2, "developed": 2, "skipped": 0, "failed": 0}, status["result"])
                pick = next(group for group in library.list_groups() if len(group["photos"]) == 3)["automatic_pick_id"]
                for photo_id in (pick, ids["lone"]):
                    self.assertEqual(returned, library.develop_for(photo_id).to_dict())
                    self.assertNotIn("source", self.develop_events(library, photo_id)[-1], "advice is not vision")

    def test_cull_job_without_an_engine_levels_the_measured_horizon_alone(self):
        class FakeReview:
            model, role = "review-model", "review"
            def critique_burst(self, frames):
                return BurstCritique(frames[-1][0], "Best timing.", 0.72, "{}")

        with tempfile.TemporaryDirectory() as directory:
            status, ids, library = self.cull_raws(Path(directory), None)
            burst = next(group for group in library.list_groups() if len(group["photos"]) == 3)
            first_pick = burst["automatic_pick_id"]
            self.assertEqual({"picked": 0, "advised": 0, "developed": 1, "skipped": 1, "failed": 0}, status["result"],
                             "a burst that needs a critique is skipped; the lone keeper is levelled")
            self.assertTrue(all(library.develop_for(ids[name]) is None for name in ("b0", "b1", "b2")))
            self.assertFalse(library.catalog.get_photo(first_pick).model_pick, "the pick is untouched")
            self.assertEqual({"straighten_deg": 2.0}, library.develop_for(ids["lone"]).to_dict())
            self.assertEqual("vision", self.develop_events(library, ids["lone"])[-1]["source"])
            self.assertIsNone(library.latest_develop_advice(ids["lone"]), "no model was asked")
            chosen = library.critique_burst(burst["id"], FakeReview())["photo_id"]  # reused without an engine
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])), \
                    patch("lumen.library.analyze_faces", return_value=self.vision(-2.0)):
                again = library.start_cull_job(None)
                library.wait_for_job(again.id)
            burst = next(group for group in library.list_groups() if len(group["photos"]) == 3)
            self.assertEqual({"picked": 0, "advised": 0, "developed": 1, "skipped": 1, "failed": 0},
                             library.job_status(again.id)["result"])
            self.assertNotEqual(first_pick, chosen)
            self.assertEqual(chosen, burst["automatic_pick_id"])
            pick = [event.details for event in library.catalog.events_for(chosen) if event.kind == "model_pick"][-1]
            self.assertEqual((again.id, None, None), (pick["job_id"], pick["model"], pick["role"]))
            self.assertEqual({"straighten_deg": 2.0}, library.develop_for(chosen).to_dict())
            self.assertEqual({"straighten_deg": 2.0}, library.develop_for(ids["lone"]).to_dict(), "levelled once")

    def test_cull_job_levels_the_horizon_when_advice_failed_but_never_after_advice_declined_it(self):
        def failing(self, render, **kwargs):
            raise OmlxError("model went away")

        for advise, expected, counts in (
                (failing, {"straighten_deg": 2.0}, {"advised": 0, "developed": 1, "failed": 1}),
                (lambda self, render, **kwargs: DevelopAdvice({"exposure_ev": 0.3}, "Bright.", "{}"),
                 {"exposure_ev": 0.3}, {"advised": 1, "developed": 1, "failed": 0}),
                (lambda self, render, **kwargs: DevelopAdvice({}, "Leave it.", "{}"), None,
                 {"advised": 1, "developed": 0, "failed": 0})):
            FakeReview = type("FakeReview", (), {"model": "review-model", "role": "review", "suggest_develop": advise})
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                status, ids, library = self.cull_raws(Path(directory), FakeReview(), burst=False)
                self.assertEqual({"picked": 0, "skipped": 0, **counts}, status["result"])
                develop = library.develop_for(ids["lone"])
                self.assertEqual(expected, develop and develop.to_dict())

    def test_cull_job_never_levels_a_touched_astro_or_camera_jpeg_frame(self):
        def touch(library, ids):
            library.save_develop(ids["kept"], DevelopSettings({"exposure_ev": 0.5}))
            library.save_develop(ids["cleared"], DevelopSettings({"exposure_ev": 0.5}))
            library.clear_develop(ids["cleared"])
            library.catalog.save_tags(ids["stars"], {"sky": {"class": "milky_way", "confidence": 0.9}}, "fast-model")

        with tempfile.TemporaryDirectory() as directory:
            status, ids, library = self.cull_raws(Path(directory), None, burst=False, lone=("kept", "cleared", "stars"),
                                                  jpegs=("plain",), before=touch)
            self.assertEqual({"picked": 0, "advised": 0, "developed": 0, "skipped": 4, "failed": 0}, status["result"])
            self.assertEqual({"exposure_ev": 0.5}, library.develop_for(ids["kept"]).to_dict())
            self.assertEqual([None] * 3, [library.develop_for(ids[name]) for name in ("cleared", "stars", "plain")])

    def test_cull_job_never_advises_or_develops_a_pick_that_is_not_a_raw(self):
        from lumen.omlx import DevelopAdvice

        class FakeReview:
            model, role = "review-model", "review"
            def suggest_develop(self, render, **kwargs):
                return DevelopAdvice({"exposure_ev": 0.3}, "Lift the shadows.", "{}")

        with tempfile.TemporaryDirectory() as directory:
            status, ids, library = self.cull_raws(Path(directory), FakeReview(), burst=False, jpegs=("plain",))
            self.assertEqual({"picked": 0, "advised": 1, "developed": 1, "skipped": 1, "failed": 0}, status["result"])
            self.assertIsNotNone(library.develop_for(ids["lone"]))
            self.assertIsNone(library.latest_develop_advice(ids["plain"]), "the export could not honour it")
            self.assertIsNone(library.develop_for(ids["plain"]))
            self.assertEqual(1, library.batch_frame_count("cull", redo=True), "only the raw would be sent")

    def test_cull_job_logs_a_frame_whose_levelling_fails_and_carries_on(self):
        render = self.develop_render([])

        def refuse_first(source, *args, **kwargs):
            if Path(source).stem == "first":
                raise library_module.DevelopError("This raw developer cannot straighten; run scripts/bootstrap.sh.")
            return render(source, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            status, ids, library = self.cull_raws(Path(directory), None, burst=False, lone=("first", "second"),
                                                  render=refuse_first)
            self.assertEqual("succeeded", status["status"])
            self.assertIn("first.ARW: develop DevelopError: This raw developer cannot straighten", "\n".join(status["log_tail"]))
            self.assertEqual({"picked": 0, "advised": 0, "developed": 1, "skipped": 0, "failed": 1}, status["result"])
            self.assertIsNone(library.develop_for(ids["first"]))
            self.assertEqual({"straighten_deg": 2.0}, library.develop_for(ids["second"]).to_dict())

    def test_low_confidence_species_named_in_subjects_stays_suggested(self):
        class FakeTagger:
            model, role = "fast-model", "fast"
            def tag(self, preview, *, vocabulary=None, place=None):
                return TagResult("d", ["Chinstrap Penguin", "ice"], "", [], 0.9, "{}",
                                 species=[{"name": "chinstrap penguin", "confidence": 0.4}], conditions=[])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            Image.new("RGB", (120, 90)).save(root / "p.jpg")
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root / "p.jpg")
                photo_id = library.catalog.list_photos()[0].id
                library.tag_photo(photo_id, FakeTagger())
                data = library.catalog.get_tags(photo_id)["data"]
        self.assertEqual(["ice"], data["subjects"])
        self.assertEqual(1, [word.casefold() for word in data["suggested"]].count("chinstrap penguin"))

    def _lights(self, root, count=4, exposure="15"):
        for index in range(count):
            image = Image.new("RGB", (120, 90), (0, 0, index * 20)); exif = Image.Exif()
            exif[36867] = f"2026:10:22 22:00:{index * 10:02d}"; exif[33434] = int(exposure)  # one rational; a (15, 1) tuple is two values
            image.save(root / f"l{index}.jpg", exif=exif)

    def test_tag_job_triages_long_exposures_and_triage_job_covers_a_group(self):
        class FakeTagger:
            model, role = "fast-model", "fast"
            triaged = []
            def tag(self, preview, *, vocabulary=None, place=None):
                return TagResult("stars", [], "", [], 0.9, "{}", species=[], conditions=[])
            def triage_astro(self, preview):
                FakeTagger.triaged.append(preview.name)
                cloudy = len(FakeTagger.triaged) == 2
                return AstroTriage("cloud" if cloudy else "night_sky", 0.9, ["cloud_band"] if cloudy else [], '{"t":1}')

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); self._lights(root)
            Image.new("RGB", (120, 90)).save(root / "day.jpg")  # no exposure → not triaged
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                self.assertTrue(all(p.exposure_seconds == 15.0 for p in library.catalog.list_photos() if p.path.endswith(".jpg") and "day" not in p.path))
                library.wait_for_job(library.start_tag_job(FakeTagger(), scope="all").id)
                self.assertEqual(4, len(FakeTagger.triaged))
                group = next(g for g in library.list_groups() if len(g["photos"]) == 4)
                triage = library.astro_triage(group["id"])
                self.assertTrue(triage["astro_cue"])
                self.assertEqual(1, sum(light["flagged"] for light in triage["lights"]))
                flagged = next(light for light in triage["lights"] if light["flagged"])
                self.assertEqual(("cloud", ["cloud_band"]), (flagged["sky"]["class"], flagged["issues"]))
                event = [e for e in library.catalog.events_for(flagged["photo_id"]) if e.kind == "astro_triaged"][-1]
                self.assertEqual('{"t":1}', event.details["raw_response"])
                self.assertNotIn("raw_response", json.dumps(triage))
                FakeTagger.triaged.clear()
                library.wait_for_job(library.start_triage_job(FakeTagger(), group_id=group["id"]).id)
                self.assertEqual(4, len(FakeTagger.triaged))
                self.assertEqual(sorted(l["photo_id"] for l in triage["lights"]), sorted(p["id"] for p in group["photos"]))

    def test_tag_job_counts_triage_failure_separately_and_keeps_the_tag(self):
        class FakeTagger:
            model, role = "fast-model", "fast"
            def tag(self, preview, *, vocabulary=None, place=None):
                return TagResult("stars", [], "", [], 0.9, "{}", species=[], conditions=[])
            def triage_astro(self, preview):
                raise AstroResponseError("bad sky", '{"sky":"day"}')

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); self._lights(root, 2)
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                job = library.start_tag_job(FakeTagger(), scope="all")
                library.wait_for_job(job.id)
                status = library.job_status(job.id)
                self.assertEqual("succeeded", status["status"])
                self.assertEqual({"tagged": 2, "skipped": 0, "failed": 0, "triage_failed": 2}, status["result"])
                photo = library.catalog.list_photos()[0]
                self.assertEqual("stars", library.catalog.get_tags(photo.id)["data"]["description"])
                self.assertIn("astro_triage_failed", [e.kind for e in library.catalog.events_for(photo.id)])
                with self.assertRaises(ValueError):
                    library.start_triage_job(FakeTagger(), group_id=999)

    def test_astro_triage_flags_from_metrics_without_a_model_and_cue_needs_a_majority(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); self._lights(root, 3, exposure="0")  # short frames: only triage could make the cue
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                group = library.list_groups()[0]
                photo = group["photos"][0]
                metrics = library.catalog.get_metrics(photo["id"])
                library.catalog.save_metrics(photo["id"], replace(metrics, astro=metrics.astro | {"trailing_warning": True}), photo["total_score"])
                triage = library.astro_triage(group["id"])
                self.assertFalse(triage["astro_cue"])
                self.assertEqual([photo["id"]], [l["photo_id"] for l in triage["lights"] if l["flagged"]])
                self.assertIsNone(triage["lights"][0]["sky"])

    def _astro_burst(self, root, library, count=2, exposure="5"):
        self._lights(root, count, exposure)
        library.import_path(root)
        group = next(group for group in library.list_groups() if len(group["photos"]) == count)
        return sorted(photo["id"] for photo in group["photos"])

    def _set_exposure(self, library, photo_id, seconds):
        library.catalog.connection.execute("UPDATE photos SET exposure_seconds = ? WHERE id = ?", (seconds, photo_id))
        library.catalog.connection.commit()

    def test_burst_of_long_exposures_looks_astro_without_triage(self):
        with tempfile.TemporaryDirectory() as directory, Library(Settings(library_dir=Path(directory) / "library")) as library:
            ids = self._astro_burst(Path(directory), library)
            self.assertTrue(library.astro_cue(ids))
            self.assertEqual(1.0, ASTRO_MIN_EXPOSURE_SECONDS)

    def test_one_short_frame_or_missing_exposure_is_not_astro(self):
        with tempfile.TemporaryDirectory() as directory, Library(Settings(library_dir=Path(directory) / "library")) as library:
            first, second = self._astro_burst(Path(directory), library)
            for seconds in (0.5, None):
                with self.subTest(seconds=seconds):
                    self._set_exposure(library, second, seconds)
                    self.assertFalse(library.astro_cue([first, second]))

    def test_single_long_exposure_is_not_astro(self):
        with tempfile.TemporaryDirectory() as directory, Library(Settings(library_dir=Path(directory) / "library")) as library:
            ids = self._astro_burst(Path(directory), library, count=1, exposure="20")
            self.assertFalse(library.astro_cue(ids))

    def test_stack_frame_is_ignored_by_the_rule(self):
        with tempfile.TemporaryDirectory() as directory, Library(Settings(library_dir=Path(directory) / "library")) as library:
            stack, first, second = self._astro_burst(Path(directory), library, count=3)
            library.catalog.append_event(stack, "stack_catalogued", {"job_id": 1})
            self.assertEqual({stack}, library.stack_photo_ids())
            self.assertFalse(library.astro_cue([stack, first]), "a stack and one light are not a sequence")
            self._set_exposure(library, stack, None)
            self.assertTrue(library.astro_cue([stack, first, second]), "the stack's own exposure is never read")
            self.assertTrue(library.looks_astro(library.catalog.list_photos()))

    def test_group_payload_carries_ended_at_and_is_stack(self):
        with tempfile.TemporaryDirectory() as directory, Library(Settings(library_dir=Path(directory) / "library")) as library:
            stack, first, second = self._astro_burst(Path(directory), library, count=3)
            library.catalog.append_event(stack, "stack_catalogued", {"job_id": 1})
            group = library.list_groups()[0]
            self.assertEqual(max(photo["captured_at"] for photo in group["photos"]), group["ended_at"])
            self.assertEqual({stack: True, first: False, second: False},
                             {photo["id"]: photo["is_stack"] for photo in group["photos"]})

    def test_straighten_auto_is_none_for_a_frame_in_an_astro_burst(self):
        with tempfile.TemporaryDirectory() as directory, Library(Settings(library_dir=Path(directory) / "library")) as library, \
                patch("lumen.library.analyze_faces", return_value=self.vision(-2.0)):
            first, second = self._astro_burst(Path(directory), library)
            self.assertEqual([None, None], [library.straighten_auto(photo_id) for photo_id in (first, second)])
            self._set_exposure(library, second, 0.5)
            self.assertEqual([2.0, 2.0], [library.straighten_auto(photo_id) for photo_id in (first, second)])

    def _night(self, root, library, bursts):
        """bursts: (start "HH:MM:SS", frames 10 s apart, exposure); returns the group ids in start order."""
        night = root / "night"; night.mkdir()
        for burst, (start, count, exposure) in enumerate(bursts):
            for index in range(count):
                image = Image.new("RGB", (120, 90), (0, 0, 40)); exif = Image.Exif()
                hour, minute, second = map(int, start.split(":"))
                exif[36867] = f"2026:10:22 {hour:02d}:{minute:02d}:{second + index * 10:02d}"; exif[33434] = exposure
                image.save(night / f"s{burst}_{index}.jpg", exif=exif)
        library.import_path(night)
        groups = sorted(library.list_groups(), key=lambda group: group["started_at"])
        self.assertEqual([count for _, count, _ in bursts], [len(group["photos"]) for group in groups])
        return [group["id"] for group in groups]

    def _job(self, library, light_ids, status="succeeded", fingerprints=None):
        job = library.catalog.create_job(kind="astro", manifest_path="pending", log_path="pending")
        library.catalog.update_job(job.id, status="running")
        library.catalog.update_job(job.id, status=status, progress=1.0, error=None if status == "succeeded" else "boom")
        if fingerprints is None:
            fingerprints = [library.catalog.get_photo(light_id).fingerprint for light_id in light_ids]
        library.catalog.save_artifact(None, f"astro-job-{job.id}", "x", "astro_tiff", f"/nowhere/{job.id}.tif",
                                      {"job_id": job.id, "light_photo_ids": light_ids, "light_fingerprints": fingerprints}, "y")
        return job.id

    def test_sequences_match_a_job_by_its_lights_content_not_reused_photo_ids(self):
        # Photo ids are reused after Clear: an older session's job names ids that now belong to another night's frames.
        with tempfile.TemporaryDirectory() as directory, Library(Settings(library_dir=Path(directory) / "library")) as library:
            early, late = self._night(Path(directory), library, [("22:00:00", 2, 5), ("23:00:00", 2, 5)])
            self._job(library, sorted(library.catalog.group_photo_ids(early)), fingerprints=["gone-1", "gone-2"])
            self.assertEqual({late: None, early: None},
                             {item["group_id"]: item["job_id"] for item in library.astro_sequences()})

    def test_sequences_lists_astro_bursts_newest_first_with_spans(self):
        with tempfile.TemporaryDirectory() as directory, Library(Settings(library_dir=Path(directory) / "library")) as library:
            short, early, late = self._night(Path(directory), library, [("21:00:00", 1, 5), ("22:00:00", 3, 5), ("23:00:00", 2, 5)])
            stack = max(library.catalog.group_photo_ids(early))
            library.catalog.append_event(stack, "stack_catalogued", {"job_id": 1})
            sequences = library.astro_sequences()
            self.assertEqual([late, early], [item["group_id"] for item in sequences])
            first = sequences[1]
            self.assertEqual({"group_id", "started_at", "ended_at", "light_count", "exposure_seconds", "iso", "aperture",
                              "focal_length", "job_id", "previous", "next"}, set(first))
            self.assertEqual((2, 5.0, None, None, None, None, None, None),
                             (first["light_count"], first["exposure_seconds"], first["iso"], first["aperture"],
                              first["focal_length"], first["job_id"], first["previous"], first["next"]))
            self.assertEqual(("22:00:00", "22:00:10"), (first["started_at"][11:19], first["ended_at"][11:19]),
                             "the stack frame is not part of the span")

    def test_sequences_names_the_newest_succeeded_job_for_a_burst(self):
        with tempfile.TemporaryDirectory() as directory, Library(Settings(library_dir=Path(directory) / "library")) as library:
            early, late = self._night(Path(directory), library, [("22:00:00", 2, 5), ("23:00:00", 2, 5)])
            first, second = sorted(library.catalog.group_photo_ids(early))
            self._job(library, [first, second])
            newest = self._job(library, [second])  # the stack itself may lie in a burst of its own: lights find it
            self._job(library, [first], status="failed")
            self.assertEqual({late: None, early: newest},
                             {item["group_id"]: item["job_id"] for item in library.astro_sequences()})

    def test_sequences_offers_neighbours_within_the_window_same_camera(self):
        with tempfile.TemporaryDirectory() as directory, Library(Settings(library_dir=Path(directory) / "library")) as library:
            one, two, three = self._night(Path(directory), library, [("22:00:00", 2, 5), ("22:01:00", 3, 5), ("22:12:00", 2, 5)])
            middle = next(item for item in library.astro_sequences() if item["group_id"] == two)
            self.assertIsNone(middle["next"], "an 11 minute gap is too far")
            previous = middle["previous"]
            self.assertEqual({"group_id": one, "light_count": 2, "same_settings": True},
                             {key: previous[key] for key in ("group_id", "light_count", "same_settings")})
            self.assertEqual(("22:00:00", "22:00:10"), (previous["started_at"][11:19], previous["ended_at"][11:19]))
            library.catalog.connection.execute("UPDATE photos SET camera_id = 'another body' WHERE group_id = ?", (one,))
            library.catalog.connection.commit()
            self.assertIsNone(next(item for item in library.astro_sequences() if item["group_id"] == two)["previous"])

    def test_sequences_includes_the_selected_burst_when_not_astro(self):
        with tempfile.TemporaryDirectory() as directory, Library(Settings(library_dir=Path(directory) / "library")) as library:
            short, astro = self._night(Path(directory), library, [("21:00:00", 1, 5), ("22:00:00", 2, 5)])
            self.assertEqual([astro], [item["group_id"] for item in library.astro_sequences()])
            self.assertEqual([astro, short], [item["group_id"] for item in library.astro_sequences(short)])
            self.assertEqual(1, library.astro_sequences(short)[1]["light_count"])

    def test_sequences_neighbour_reports_same_settings_false_on_exposure_change(self):
        # ISO and aperture are not stored on a frame, so exposure is the setting that can be compared.
        with tempfile.TemporaryDirectory() as directory, Library(Settings(library_dir=Path(directory) / "library")) as library:
            one, two = self._night(Path(directory), library, [("22:00:00", 2, 5), ("22:01:00", 2, 5)])
            library.catalog.connection.execute("UPDATE photos SET exposure_seconds = 8 WHERE group_id = ?", (one,))
            library.catalog.connection.commit()
            later = next(item for item in library.astro_sequences() if item["group_id"] == two)
            self.assertFalse(later["previous"]["same_settings"])

    def _burst(self, root, count=3):
        for index in range(count):
            image = Image.new("RGB", (120, 90), (index * 30, 0, 0))
            exif = Image.Exif(); exif[36867] = f"2026:10:22 20:00:0{index}"
            image.save(root / f"b{index}.jpg", exif=exif)

    def test_burst_critique_records_suggestion_without_changing_the_pick(self):
        class FakeTagger:
            model, role = "review-model", "review"
            def critique_burst(self, frames):
                self.frames = list(frames)
                return BurstCritique(frames[-1][0], "Best timing.", 0.72, '{"r":1}')

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); self._burst(root)
            tagger = FakeTagger()
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                group = library.list_groups()[0]
                self.assertEqual(3, len(group["photos"]))
                pick_before = group["automatic_pick_id"]
                result = library.critique_burst(group["id"], tagger)
                group_after = library.list_groups()[0]
                self.assertEqual(pick_before, group_after["automatic_pick_id"])
                self.assertEqual(int(tagger.frames[-1][0]), result["photo_id"])
                self.assertEqual([str(p["id"]) for p in group["photos"]], [fid for fid, _ in tagger.frames])
                event = [e for e in library.catalog.events_for(result["photo_id"]) if e.kind == "burst_reviewed"][-1]
                self.assertEqual(("review", '{"r":1}', group["id"]), (event.details["role"], event.details["raw_response"], event.details["group_id"]))
                self.assertEqual(result | {"raw_response": None}, (library.latest_critique(group["id"]) or {}) | {"raw_response": None})
                self.assertNotIn("raw_response", result)
                library.set_decision(result["photo_id"], "reject")
                self.assertIsNone(library.latest_critique(group["id"]), "a critique of a since-rejected frame is not offered")
                library.set_decision(result["photo_id"], "none")
                library.set_decision(group["photos"][1]["id"], "reject")
                library.set_decision(group["photos"][2]["id"], "reject")
                with self.assertRaisesRegex(ValueError, "at least two frames"):
                    library.critique_burst(group["id"], tagger)

    def test_burst_critique_caps_at_eight_frames_ranked_and_fails_cleanly_when_burst_changes(self):  # Review Focus
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); self._burst(root, 10)
            with Library(Settings(library_dir=root / "library")) as library:
                library.import_path(root)
                group = library.list_groups()[0]
                last = group["photos"][-1]["id"]  # ranked last, so outside the 8-frame cap

                class ChangingTagger:
                    model, role = "review-model", "review"
                    def critique_burst(self, frames):
                        self.frames = list(frames)
                        return BurstCritique(str(last), "ok", 0.5, '{"r":2}')  # a member of the burst but not of the supplied set

                tagger = ChangingTagger()
                with self.assertRaises((ValueError, BurstResponseError)):
                    library.critique_burst(group["id"], tagger)
                self.assertEqual([str(p["id"]) for p in group["photos"][:8]], [fid for fid, _ in tagger.frames])
                failed = [e for e in library.catalog.events_for(None) if e.kind == "burst_review_failed"][-1]
                self.assertEqual(([p["id"] for p in group["photos"][:8]], '{"r":2}'), (failed.details["candidate_ids"], failed.details["raw_response"]))

                class RemovingTagger:
                    model, role = "review-model", "review"
                    def critique_burst(self, frames):
                        chosen = int(frames[0][0])
                        with Library(Settings(library_dir=root / "library")) as other:  # the photographer rejects that frame mid-call
                            other.set_decision(chosen, "reject")
                            self.pick_after_reject = other.list_groups()[0]["automatic_pick_id"]
                        return BurstCritique(frames[0][0], "ok", 0.5, "{}")

                removing = RemovingTagger()
                with self.assertRaisesRegex(ValueError, "burst changed during review"):
                    library.critique_burst(group["id"], removing)
                self.assertEqual("burst_review_failed", [e for e in library.catalog.events_for(None)][-1].kind)
                # Rejecting the top frame legitimately reranks; the failed critique leaves that pick alone.
                self.assertEqual(removing.pick_after_reject, library.list_groups()[0]["automatic_pick_id"])

                for photo in group["photos"][1:4]:  # with the mid-call reject, 4 of 10 rejected
                    library.set_decision(photo["id"], "reject")

                class RecordingTagger:
                    model, role = "review-model", "review"
                    def critique_burst(self, frames):
                        self.frames = list(frames)
                        return BurstCritique(frames[0][0], "ok", 0.5, "{}")

                recording = RecordingTagger()
                library.critique_burst(group["id"], recording)
                kept = [p["id"] for p in library.list_groups()[0]["photos"] if p["decision"] != "reject"]
                self.assertEqual(kept, [int(fid) for fid, _ in recording.frames])  # never padded with rejected frames
                self.assertEqual(6, len(kept))

    def test_suggest_develop_advises_without_saving_anything(self):
        calls = []
        histogram = {"y": [0.75] + [0.0] * 254 + [0.25], "r": [1.0], "g": [1.0], "b": [1.0]}

        class AdvisingTagger:
            model, role = "review-model", "review"

            def suggest_develop(self, preview, *, settings, histogram_note, feedback=None):
                self.seen = {"preview": Path(preview), "settings": settings,
                             "note": histogram_note, "feedback": feedback}
                return DevelopAdvice({"exposure_ev": -0.4}, "A quarter of the frame is blown.", "{}")

        tagger = AdvisingTagger()
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            render = self.develop_render(calls)

            def with_histogram(*args, **kwargs):
                return replace(render(*args, **kwargs), histogram=histogram)

            with patch("lumen.library.render_raw", side_effect=with_histogram):
                advice = library.suggest_develop(photo_id, tagger,
                                                 settings=DevelopSettings({"contrast": 0.6}),
                                                 feedback="too warm")
            saved = library.develop_for(photo_id)
            photo = library.catalog.get_photo(photo_id)

        self.assertEqual({"exposure_ev": -0.4}, advice.settings)
        self.assertEqual("A quarter of the frame is blown.", advice.rationale)
        self.assertIsNone(saved, "advice is advisory: nothing reaches photo_develop")
        self.assertEqual("embedded", photo.preview_kind, "the frame's own preview is untouched")
        # The model reads the render of what the sliders say now, not the frame as imported.
        self.assertEqual({"contrast": 0.6}, calls[0]["settings"])
        self.assertEqual({"contrast": 0.6}, tagger.seen["settings"])
        self.assertEqual("too warm", tagger.seen["feedback"])
        self.assertIn("25.0% are blown at white", tagger.seen["note"])
        self.assertTrue(tagger.seen["preview"].is_relative_to(self.library_dir), "every render stays in the library")

    def test_develop_advice_drops_lens_correction_for_a_file_without_a_profile(self):
        class LensTagger:
            model, role = "review-model", "review"
            def suggest_develop(self, preview, *, settings, histogram_note, feedback=None):
                return DevelopAdvice({"exposure_ev": 0.3, "lens_correction": True}, "Lift it.", "{}")

        def refuse_lens(source, destination, executable, *, settings=None, **kwargs):
            if (settings or {}).get("lens_correction"):
                raise library_module.DevelopError("this file has no lens correction profile")
            return self.develop_render([])(source, destination, executable, settings=settings, **kwargs)

        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            with patch("lumen.library.render_raw", side_effect=refuse_lens):  # the fake reports no lens profile
                advice = library.suggest_develop(photo_id, LensTagger(), settings=DevelopSettings())
                stored = library.latest_develop_advice(photo_id)["settings"]
                # Advice stored before this fix still asks for it; the develop step saves the rest.
                library.catalog.append_event(photo_id, "develop_advised", {
                    "settings": {"exposure_ev": 0.3, "lens_correction": True}, "rationale": "Old."})
                developed = library._develop_from_advice(photo_id)
            saved = library.develop_for(photo_id)
        self.assertEqual({"exposure_ev": 0.3}, advice.settings)
        self.assertEqual({"exposure_ev": 0.3}, stored, "the browser never parks a box it must disable")
        self.assertTrue(developed)
        self.assertEqual({"exposure_ev": 0.3}, saved.to_dict())

    def test_advice_drops_controls_the_decoder_lacks(self):
        class SharpTagger:
            model, role = "review-model", "review"
            def suggest_develop(self, preview, *, settings, histogram_note, feedback=None):
                return DevelopAdvice({"sharpness": 0.6, "exposure_ev": 0.3}, "Crisp it.", "{}")

        render = self.develop_render([])

        def monochrome(*args, **kwargs):
            return replace(render(*args, **kwargs), supported={"sharpness": False, "lens_correction": False})

        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            with patch("lumen.library.render_raw", side_effect=monochrome):
                advice = library.suggest_develop(photo_id, SharpTagger(), settings=DevelopSettings())
            stored = library.latest_develop_advice(photo_id)["settings"]
        self.assertEqual({"exposure_ev": 0.3}, advice.settings)
        self.assertEqual({"exposure_ev": 0.3}, stored)

    def straighten_advice(self, *, horizon, returned, settings=None, can_turn=True, sky=None):
        """Suggest develop on one frame whose horizon measured `horizon`; the model answers `returned`."""
        class TiltTagger:
            model, role = "review-model", "review"
            def suggest_develop(self, preview, *, settings, histogram_note, feedback=None, **kwargs):
                self.seen = kwargs
                return DevelopAdvice(dict(returned), "Level it.", "{}")

        render = self.develop_render([])

        def turning(*args, **kwargs):
            return replace(render(*args, **kwargs), supported={"lens_correction": False, "straighten": can_turn})

        tagger = TiltTagger()
        with Library(Settings(library_dir=self.library_dir)) as library:
            with patch("lumen.library.analyze_faces", return_value=self.vision(horizon)):
                library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            if sky:
                library.catalog.save_tags(photo_id, {"sky": {"class": sky, "confidence": 0.9}}, "fast-model")
            with patch("lumen.library.render_raw", side_effect=turning):
                advice = library.suggest_develop(photo_id, tagger, settings=DevelopSettings(settings or {}))
            stored = library.latest_develop_advice(photo_id)["settings"]
        self.assertEqual(advice.settings, stored)
        return tagger.seen, advice.settings

    def test_suggest_develop_offers_the_measured_angle_and_keeps_only_that_one(self):
        for horizon, note, corrective in (
                (-2.875, "The horizon detector measured this frame as tilted by 2.9 degrees, anticlockwise. "
                         "Setting straighten_deg to 2.9 would level it.", 2.9),
                (3.125, "The horizon detector measured this frame as tilted by 3.1 degrees, clockwise. "
                        "Setting straighten_deg to -3.1 would level it.", -3.1)):
            for returned, kept in ((corrective, corrective), (corrective + 0.04, corrective), (4.0, None)):
                with self.subTest(horizon=horizon, returned=returned):
                    seen, settings = self.straighten_advice(
                        horizon=horizon, returned={"exposure_ev": 0.3, "straighten_deg": returned})
                    self.assertEqual({"tilt_note": note, "offer_straighten": True}, seen)
                    expected = {"exposure_ev": 0.3} | ({} if kept is None else {"straighten_deg": kept})
                    self.assertEqual(expected, settings, "an invented angle is dropped and the rest kept")

    def test_suggest_develop_carries_an_angle_the_frame_already_has(self):
        for returned in ({"exposure_ev": 0.3}, {"exposure_ev": 0.3, "straighten_deg": 5.0}):
            with self.subTest(returned=returned):
                seen, settings = self.straighten_advice(horizon=-2.875, returned=returned,
                                                        settings={"straighten_deg": 2.0})
                self.assertEqual({"tilt_note": "This frame has already been straightened by 2.0 degrees; leave "
                                               "that alone.", "offer_straighten": False}, seen)
                self.assertEqual({"exposure_ev": 0.3, "straighten_deg": 2.0}, settings)

    def test_suggest_develop_drops_an_angle_it_never_offered(self):
        for case in ({"horizon": None}, {"horizon": 9.0}, {"horizon": -2.875, "can_turn": False},
                     {"horizon": -2.875, "sky": "milky_way"}):
            with self.subTest(**case):
                seen, settings = self.straighten_advice(returned={"exposure_ev": 0.3, "straighten_deg": 2.9}, **case)
                self.assertEqual({}, seen, "no usable measurement: today's call, today's prompt")
                self.assertEqual({"exposure_ev": 0.3}, settings)

    def test_develop_advice_stored_before_straightening_reads_back_unchanged(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            library.catalog.append_event(photo_id, "develop_advised", {
                "model": "review-model", "role": "review", "settings": {"exposure_ev": 0.3, "clarity": 0.2},
                "rationale": "Old.", "feedback": None})
            self.assertEqual({"settings": {"exposure_ev": 0.3, "clarity": 0.2}, "rationale": "Old."},
                             library.latest_develop_advice(photo_id))

    def test_suggest_develop_records_a_failure_and_refuses_an_offline_original(self):
        class FailingTagger:
            model, role = "review-model", "review"

            def suggest_develop(self, preview, *, settings, histogram_note, feedback=None):
                raise CaptionResponseError("oMLX did not return valid JSON", "not json")

        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            photo_id = library.catalog.list_photos()[0].id
            with patch("lumen.library.render_raw", side_effect=self.develop_render([])):
                with self.assertRaises(CaptionResponseError):
                    library.suggest_develop(photo_id, FailingTagger(), settings=DevelopSettings({}))
            failed = [event for event in library.catalog.events_for(photo_id) if event.kind == "develop_advice_failed"]
            self.assertEqual(1, len(failed))
            self.assertEqual("not json", failed[0].details["raw_response"])

            self.image_path.unlink()
            with self.assertRaises(library_module.DevelopError):
                library.suggest_develop(photo_id, FailingTagger(), settings=DevelopSettings({}))


    MAP_GPX = ('<?xml version="1.0" encoding="UTF-8"?>\n<gpx xmlns="http://www.topografix.com/GPX/1/1" version="1.1"><trk><name>Walk</name>'
               '<trkseg><trkpt lat="-33.0" lon="18.0"><ele>10</ele><time>2026-10-22T06:00:00Z</time></trkpt>'
               '<trkpt lat="-33.1" lon="18.2"><ele>20</ele><time>2026-10-22T06:00:10Z</time></trkpt></trkseg>'
               '<trkseg><trkpt lat="-34.0" lon="19.0"><time>2026-10-22T07:00:00Z</time></trkpt></trkseg></trk></gpx>')

    def _map_library(self, stamps: dict[str, str]) -> tuple[Library, dict[str, int]]:
        """A library of JPEGs shot at camera-local `stamps`, with the map GPX saved as overlay walk.gpx."""
        self.image_path.unlink()
        for name, stamp in stamps.items():
            exif = Image.Exif(); exif[36867] = stamp
            Image.new("RGB", (120, 90), "gray").save(self.source_dir / f"{name}.jpg", exif=exif)
        library = Library(Settings(library_dir=self.library_dir))
        self.addCleanup(library.close)
        library.import_path(self.source_dir)
        (library.settings.map_overlays_dir / "walk.gpx").write_text(self.MAP_GPX)
        return library, {Path(photo.path).stem: photo.id for photo in library.catalog.list_photos()}

    def test_add_overlay_copies_validates_and_lists(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            self.assertEqual([], library.list_overlays())
            added = library.add_overlay("walk.gpx", self.MAP_GPX)
            self.assertEqual({"name": "walk.gpx", "features": 1, "tracks": 1, "waypoints": 0,
                              "span": ["2026-10-22T06:00:00+00:00", "2026-10-22T07:00:00+00:00"]}, added)
            self.assertEqual("walk-2.gpx", library.add_overlay("walk.gpx", self.MAP_GPX)["name"])
            self.assertEqual("Dunes.gpx", library.add_overlay("Dunes.GPX", self.MAP_GPX)["name"])
            self.assertEqual(["Dunes.gpx", "walk-2.gpx", "walk.gpx"], sorted(o["name"] for o in library.list_overlays()))
            self.assertEqual(self.MAP_GPX, (library.settings.map_overlays_dir / "walk.gpx").read_text())
            for name, text, message in (("notes.txt", self.MAP_GPX, "overlay must be a .gpx or .geojson file"),
                                        ("bad.gpx", "<html/>", "GPX"), ("bad.geojson", "{}", "FeatureCollection")):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, message):
                    library.add_overlay(name, text)
            self.assertEqual(3, len(list(library.settings.map_overlays_dir.iterdir())), "nothing half written")
            features = library.map_features(-35, -32, 17, 20, zoom=8)["features"]
            self.assertEqual(["track"] * 3, [feature["kind"] for feature in features], "one track per overlay copy")

    def test_add_overlay_leaves_no_part_file_when_the_write_fails(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            with patch.object(Path, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
                library.add_overlay("walk.gpx", self.MAP_GPX)
            self.assertEqual([], list(library.settings.map_overlays_dir.iterdir()))

    def test_overlay_names_are_sanitised(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            self.assertEqual("x.gpx", library.add_overlay("../../x.gpx", self.MAP_GPX)["name"])
            self.assertEqual("hidden.gpx", library.add_overlay(".hidden.gpx", self.MAP_GPX)["name"])
            self.assertEqual(["hidden.gpx", "x.gpx"], sorted(path.name for path in library.settings.map_overlays_dir.iterdir()))
            self.assertFalse((self.library_dir.parent / "x.gpx").exists())

    def test_remove_overlay_refuses_paths(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.add_overlay("walk.gpx", self.MAP_GPX)
            for name in ("../../catalog.sqlite3", "../overlays/../../catalog.sqlite3", "missing.gpx", ""):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "^unknown overlay$"):
                    library.remove_overlay(name)
            self.assertTrue(library.settings.database_path.is_file())
            library.remove_overlay("walk.gpx")
            self.assertEqual([], library.list_overlays())

    def test_map_photos_omits_frames_without_a_fix_and_paths(self):
        library, photos = self._map_library({"d0": "2026:10:22 08:00:00", "d1": "2026:10:22 08:00:01", "d2": "2026:10:22 08:00:02"})
        library.catalog.update_location(photos["d0"], latitude=-33.5, longitude=18.5, altitude=None)
        library.catalog.update_location(photos["d2"], latitude=-34.5, longitude=19.5, altitude=None)
        library.set_decision(photos["d2"], "reject")
        d0 = library.catalog.get_photo(photos["d0"])
        version = preview_version(d0.fingerprint, d0.preview_kind, d0.preview_path)
        self.assertEqual([{"id": photos["d0"], "latitude": -33.5, "longitude": 18.5, "captured_at": "2026-10-22T08:00:00",
                           "place": None, "decision": "none", "rating": 0, "thumb_url": f"/thumb/{photos['d0']}?v={version}"}],
                         library.map_photos(None)["photos"])
        self.assertEqual(1, library.map_photos(None)["unfixed"], "d1 has no fix; the rejected d2 is hidden")
        everything = library.map_photos(GroupFilters(show_rejected=True))
        self.assertEqual([photos["d0"], photos["d2"]], [photo["id"] for photo in everything["photos"]])
        self.assertEqual(1, everything["unfixed"])
        rejects = library.map_photos(GroupFilters(decision="reject"))
        self.assertEqual(([photos["d2"]], 0), ([photo["id"] for photo in rejects["photos"]], rejects["unfixed"]))

    def test_map_thumb_url_changes_with_the_preview_file(self):
        """Photo ids are reused after a clear and re-import, so the map's thumb URL must carry the preview's version
        or the browser shows another frame's cached thumbnail."""
        library, photos = self._map_library({"d0": "2026:10:22 08:00:00", "d1": "2026:10:22 08:00:01"})
        for name in ("d0", "d1"):
            library.catalog.update_location(photos[name], latitude=-33.5, longitude=18.5, altitude=None)
        os.utime(library.catalog.get_photo(photos["d0"]).preview_path, ns=(1_000_000_000, 1_000_000_000))
        os.utime(library.catalog.get_photo(photos["d1"]).preview_path, ns=(2_000_000_000, 2_000_000_000))
        urls = [photo["thumb_url"] for photo in library.map_photos(None)["photos"]]
        versions = [url.split("?v=", 1)[1] for url in urls]
        self.assertEqual(2, len(set(versions)), urls)
        self.assertTrue(all(version.endswith(("-1000000000", "-2000000000")) for version in versions), versions)

    def test_terrain_for_names_the_regions_round_a_fix_once_the_index_exists(self):
        self.image_path.unlink()
        for name in ("fixed", "unfixed"):
            Image.new("RGB", (120, 90), "gray").save(self.source_dir / f"{name}.jpg")
        map_dir = self.library_dir.parent / "map"
        map_dir.mkdir()
        polygon = lambda kind, name, west, south, east, north: {
            "type": "Feature", "properties": {"kind": kind, "name": name}, "geometry": {"type": "Polygon", "coordinates": [
                [[west, south], [east, south], [east, north], [west, north], [west, south]]]}}
        (map_dir / "terrain.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": [
            polygon("mountain", "Waterberg", 27, -25, 28, -24), polygon("plain", "Bushveld", 25, -27, 30, -22)]}))
        library = Library(Settings(library_dir=self.library_dir, map_dir=map_dir))
        self.addCleanup(library.close)
        library.import_path(self.source_dir)
        ids = {Path(photo.path).stem: photo.id for photo in library.catalog.list_photos()}
        library.catalog.update_location(ids["fixed"], latitude=-24.5, longitude=27.5, altitude=None)
        photo, unfixed_photo = (library.catalog.get_photo(ids[name]) for name in ("fixed", "unfixed"))
        self.assertIsNone(library.terrain_for(photo), "no index file yet, and none is built")
        self.assertFalse(library.settings.map_index_path.exists())
        library.map_features(-25, -24, 27, 28, zoom=10)
        self.assertEqual(["Waterberg", "Bushveld"], library.terrain_for(photo))
        self.assertIsNone(library.terrain_for(unfixed_photo))
        with patch.object(MapIndex, "terrain_at", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertIsNone(library.terrain_for(photo), "a build on another connection is not an error")

    def _terrain_library(self, features):
        """A library with one fixed frame at (-24.5, 27.5) and `features` as an overlay; the index not yet built."""
        self.image_path.unlink()
        Image.new("RGB", (120, 90), "gray").save(self.source_dir / "fixed.jpg")
        library = Library(Settings(library_dir=self.library_dir))
        self.addCleanup(library.close)
        library.settings.map_overlays_dir.mkdir(parents=True, exist_ok=True)
        (library.settings.map_overlays_dir / "terrain.geojson").write_text(
            json.dumps({"type": "FeatureCollection", "features": features}))
        library.import_path(self.source_dir)
        photo_id = library.catalog.list_photos()[0].id
        library.catalog.update_location(photo_id, latitude=-24.5, longitude=27.5, altitude=None)
        return library, library.catalog.get_photo(photo_id)

    def test_terrain_for_swallows_a_broken_polygon(self):
        square = [[27, -25, 1200], [28, -25, 1200], [28, -24, 1200], [27, -24, 1200], [27, -25, 1200]]
        region = lambda coordinates: {"type": "Feature", "properties": {"kind": "region", "name": "Waterberg"},
                                      "geometry": {"type": "Polygon", "coordinates": coordinates}}
        library, photo = self._terrain_library([region([square])])
        library.map_features(-25, -24, 27, 28, zoom=10)
        self.assertEqual(["Waterberg"], library.terrain_for(photo), "3-D positions are read as lon, lat")
        (library.settings.map_overlays_dir / "terrain.geojson").write_text(json.dumps(
            {"type": "FeatureCollection", "features": [region([square, [27.2, -24.8]])]}))  # a hole that is one position
        library.map_index.ensure()
        self.assertIsNone(library.terrain_for(photo), "a malformed ring is no terrain, not a failed frame detail")

    def test_terrain_for_is_none_while_the_index_is_empty(self):
        library, photo = self._terrain_library([])
        library.map_index._db  # creates the file with empty tables, as a format wipe leaves it
        self.assertTrue(library.settings.map_index_path.exists())
        self.assertIsNone(library.terrain_for(photo))
        library.map_features(-25, -24, 27, 28, zoom=10)
        self.assertEqual([], library.terrain_for(photo), "a built index with no terrain names nothing")

    def _trash_snapshot(self, library, stamp, frames):
        """A cleanup snapshot holding `frames` ({fingerprint: (latitude, rating, with_preview)}), as cleanup leaves it."""
        from lumen.catalog import Catalog
        folder = library.settings.trash_dir / stamp
        (folder / "files" / "previews").mkdir(parents=True)
        snapshot = Catalog(folder / "catalog.sqlite3")
        for fingerprint, (latitude, rating, with_preview) in frames.items():
            photo_id = snapshot.upsert_photo(Photo(path=f"/gone/{fingerprint}.ARW", fingerprint=fingerprint,
                                                   captured_at=datetime(2026, 10, 1, 9, tzinfo=timezone.utc), camera_id="A"))
            snapshot.set_rating(photo_id, rating)
            if latitude is not None:
                snapshot.update_location(photo_id, latitude=latitude, longitude=20.0, altitude=None)
            if with_preview:
                Image.new("RGB", (120, 90), "teal").save(folder / "files" / "previews" / f"{fingerprint}.jpg")
        snapshot.close()

    @staticmethod
    def _cleared_key(fingerprint):
        import hashlib
        return hashlib.sha256(fingerprint.encode()).hexdigest()[:16]

    def test_map_cleared_without_preview_has_no_thumb(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            self.assertEqual([], library.map_cleared(), "no trash, nothing cleared")
            self._trash_snapshot(library, "20261020T080000Z-1", {"f" * 16: (-33.0, 2, False), "g" * 16: (-34.0, 3, True),
                                                                 "h" * 16: (None, 5, True)})
            (library.settings.trash_dir / "20261021T080000Z-1").mkdir()
            (library.settings.trash_dir / "20261021T080000Z-1" / "catalog.sqlite3").write_text("not a database")
            cleared = library.map_cleared()
            self.assertEqual([{"key": self._cleared_key("f" * 16), "latitude": -33.0, "longitude": 20.0,
                               "captured_at": "2026-10-01T09:00:00+00:00", "place": None, "decision": "none", "rating": 2,
                               "thumb_url": None},
                              {"key": self._cleared_key("g" * 16), "latitude": -34.0, "longitude": 20.0,
                               "captured_at": "2026-10-01T09:00:00+00:00", "place": None, "decision": "none", "rating": 3,
                               "thumb_url": f"/thumb/cleared/{self._cleared_key('g' * 16)}"}],
                             sorted(cleared, key=lambda row: row["latitude"], reverse=True),
                             "h has no fix; the unreadable snapshot is skipped")
            self.assertIsNone(library.cleared_thumb(self._cleared_key("f" * 16)))
            self.assertIsNone(library.cleared_thumb("0" * 16))
            thumb = library.cleared_thumb(self._cleared_key("g" * 16))
            self.assertEqual(library.settings.cache_dir / "thumbs", thumb.parent)
            self.assertTrue(thumb.is_file())

    def test_map_cleared_dedupes_by_fingerprint_newest_wins(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            self._trash_snapshot(library, "20261020T080000Z-1", {"f" * 16: (-33.0, 1, True)})
            self._trash_snapshot(library, "20261025T080000Z-1", {"f" * 16: (-33.0, 4, False)})
            self.assertEqual([(4, None)], [(row["rating"], row["thumb_url"]) for row in library.map_cleared()],
                             "the newest snapshot's row wins, preview and all")
            self.assertIsNone(library.cleared_thumb(self._cleared_key("f" * 16)))

    def test_map_cleared_scans_the_trash_once_until_a_snapshot_is_added(self):
        settings = Settings(library_dir=self.library_dir)
        with Library(settings) as library:
            self._trash_snapshot(library, "20261020T080000Z-1", {"f" * 16: (-33.0, 1, True)})
        with patch.object(library_module, "_scan_trash", wraps=library_module._scan_trash) as scan:
            for _ in range(2):
                with Library(settings) as library:
                    self.assertEqual(1, len(library.map_cleared()))
                    self.assertIsNotNone(library.cleared_thumb(self._cleared_key("f" * 16)))
            self.assertEqual(1, scan.call_count, "two libraries over the same trash scan it once")
            with Library(settings) as library:
                self._trash_snapshot(library, "20261025T080000Z-1", {"g" * 16: (-34.0, 1, False)})
                self.assertEqual(2, len(library.map_cleared()))
            self.assertEqual(2, scan.call_count, "a new snapshot invalidates the cache")

    def test_map_cleared_skips_frames_back_in_the_catalog(self):
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(self.image_path)
            live = library.catalog.list_photos()[0].fingerprint
            self._trash_snapshot(library, "20261020T080000Z-1", {live: (-33.0, 1, True), "f" * 16: (-34.0, 1, True)})
            self.assertEqual([self._cleared_key("f" * 16)], [row["key"] for row in library.map_cleared()])
            self.assertIsNone(library.cleared_thumb(self._cleared_key(live)))

    def test_geotag_dry_run_counts_and_writes_nothing(self):
        library, photos = self._map_library({"d0": "2026:10:22 08:00:05", "d1": "2026:10:22 08:05:00",
                                             "d2": "2026:10:22 08:30:00", "d3": "2026:10:23 08:00:00"})
        library.catalog.update_location(photos["d3"], latitude=1.0, longitude=2.0, altitude=None)
        result = library.geotag_from_track("walk.gpx", filters=None, offset="+02:00")
        self.assertEqual({"offset": "+02:00", "placed": 2, "out_of_span": 1, "skipped": 1,
                          "photo_ids": [photos["d0"], photos["d1"]], "dry_run": True}, result)
        self.assertEqual([None, None, None], [library.catalog.get_photo(photos[n]).latitude for n in ("d0", "d1", "d2")])
        self.assertFalse(any(event.kind == "location_set" for n in photos for event in library.catalog.events_for(photos[n])))

    def test_geotag_places_frames_by_interpolation_and_resolves_place(self):
        library, photos = self._map_library({"d0": "2026:10:22 08:00:05", "d1": "2026:10:22 09:00:00"})
        with patch.object(Library, "_resolve_place") as resolve:
            result = library.geotag_from_track("walk.gpx", filters=None, offset="+02:00", dry_run=False)
        self.assertEqual(2, result["placed"])
        self.assertFalse(result["dry_run"])
        midway = library.catalog.get_photo(photos["d0"])
        self.assertAlmostEqual(-33.05, midway.latitude)
        self.assertAlmostEqual(18.1, midway.longitude)
        self.assertAlmostEqual(15.0, midway.altitude)
        self.assertIsNone(library.catalog.get_photo(photos["d1"]).altitude, "the matched point has no elevation")
        self.assertTrue(library.location_typed(midway))
        event = [event for event in library.catalog.events_for(photos["d0"]) if event.kind == "location_set"][-1]
        self.assertEqual({"scope": "track", "overlay": "walk.gpx"}, {key: event.details[key] for key in ("scope", "overlay")})
        self.assertEqual(sorted([photos["d0"], photos["d1"]]), sorted(call.args[0] for call in resolve.call_args_list))

    def test_geotag_skips_frames_in_a_segment_gap(self):
        library, photos = self._map_library({"d0": "2026:10:22 08:05:00", "d1": "2026:10:22 08:30:00", "d2": "2026:10:22 08:52:00"})
        with patch.object(Library, "_resolve_place"):
            result = library.geotag_from_track("walk.gpx", filters=None, offset="+02:00", dry_run=False)
        self.assertEqual([photos["d0"], photos["d2"]], result["photo_ids"])
        self.assertEqual(1, result["out_of_span"])
        self.assertEqual((-33.1, 18.2), (library.catalog.get_photo(photos["d0"]).latitude, library.catalog.get_photo(photos["d0"]).longitude),
                         "five minutes after the segment's last point: that point, not a line across the gap")
        self.assertIsNone(library.catalog.get_photo(photos["d1"]).latitude)
        self.assertEqual(-34.0, library.catalog.get_photo(photos["d2"]).latitude)
        wide = library.geotag_from_track("walk.gpx", filters=None, offset="+02:00", max_gap_minutes=60, replace=True)
        self.assertIn(photos["d1"], wide["photo_ids"], "a wider gap allowance interpolates across it")

    def test_geotag_never_touches_a_camera_fix_and_replaces_typed_only_when_asked(self):
        library, photos = self._map_library({"d0": "2026:10:22 08:00:05", "d1": "2026:10:22 08:00:06"})
        library.catalog.update_location(photos["d0"], latitude=-62.0, longitude=-58.0, altitude=None)
        with patch.object(Library, "_resolve_place"):
            library.set_location(photos["d1"], "-1, 1", scope="frame")
            kept = library.geotag_from_track("walk.gpx", filters=None, offset="+02:00", dry_run=False)
            self.assertEqual((0, 2), (kept["placed"], kept["skipped"]))
            self.assertEqual(-1.0, library.catalog.get_photo(photos["d1"]).latitude)
            replaced = library.geotag_from_track("walk.gpx", filters=None, offset="+02:00", dry_run=False, replace=True)
        self.assertEqual([photos["d1"]], replaced["photo_ids"])
        self.assertNotEqual(-1.0, library.catalog.get_photo(photos["d1"]).latitude)
        self.assertEqual((-62.0, -58.0), (library.catalog.get_photo(photos["d0"]).latitude, library.catalog.get_photo(photos["d0"]).longitude))

    def test_geotag_rejects_bad_offset_and_untimed_tracks(self):
        library, _ = self._map_library({"d0": "2026:10:22 08:00:05"})
        for offset in ("2", "+2:00", "02:00", "+02:00 ", "+15:00", "+02:60"):
            with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, "^offset must look like \\+02:00$"):
                library.geotag_from_track("walk.gpx", filters=None, offset=offset)
        library.add_overlay("plan.gpx", self.MAP_GPX.replace("<time>", "<desc>").replace("</time>", "</desc>"))
        with self.assertRaisesRegex(ValueError, "^track has no timestamps$"):
            library.geotag_from_track("plan.gpx", filters=None, offset="+02:00")
        with self.assertRaisesRegex(ValueError, "^unknown overlay$"):
            library.geotag_from_track("../catalog.sqlite3", filters=None, offset="+02:00")

    def test_default_clock_offset_falls_back_to_the_local_zone(self):
        library, photos = self._map_library({"d0": "2026:10:22 08:00:05"})
        frames = library.catalog.list_photos()
        with patch("shutil.which", return_value=None), patch("subprocess.run") as run:
            self.assertRegex(library.default_clock_offset(frames), r"^[+-]\d\d:\d\d$")
        run.assert_not_called()
        answer = subprocess.CompletedProcess([], 0, stdout="+05:30\n", stderr="")
        with patch("shutil.which", return_value="/usr/local/bin/exiftool"), patch("subprocess.run", return_value=answer) as run:
            self.assertEqual("+05:30", library.default_clock_offset(frames))
        self.assertEqual(["/usr/local/bin/exiftool", "-s3", "-OffsetTimeOriginal", frames[0].path], run.call_args.args[0])
        with patch("shutil.which", return_value=None):
            self.assertRegex(library.geotag_from_track("walk.gpx", filters=None, offset=None)["offset"], r"^[+-]\d\d:\d\d$")

if __name__ == "__main__":
    unittest.main()
