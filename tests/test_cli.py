import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageCms

from lumen import __version__
from lumen.catalog import Catalog
from lumen.cli import main
from lumen.config import Settings
from lumen.diagnostics import doctor_report
from lumen.library import Library
from lumen.omlx import AstroTriage, BurstCritique, Caption, OmlxError
from lumen.pipelines import DarktablePipeline, PipelineResult
from lumen.previews import fingerprint_file
from lumen.tools import ToolStatus

try:
    from tests.test_astro import FAKE_SIRIL, SIRIL
    from tests.test_catalog import seed_filter_photos
    from tests.test_geonames import write_fixture as write_geonames_fixture
    from tests.test_previews import write_fake_darktable
except ModuleNotFoundError:  # discovered with -s tests
    from test_astro import FAKE_SIRIL, SIRIL
    from test_catalog import seed_filter_photos
    from test_geonames import write_fixture as write_geonames_fixture
    from test_previews import write_fake_darktable


class CliTests(unittest.TestCase):
    def test_import_command_returns_machine_readable_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "photo.jpg"
            Image.new("RGB", (100, 80), (100, 120, 140)).save(source)
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(["--library", str(root / "library"), "import", str(source), "--json"])

        self.assertEqual(0, code)
        payload = json.loads(output.getvalue())
        self.assertEqual(1, payload["result"]["imported"])
        self.assertEqual(0, payload["result"]["failed"])

    def run_json(self, library_dir, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--library", str(library_dir), *args, "--json"])
        return code, json.loads(output.getvalue())

    def test_map_region_writes_into_the_library_and_prints_a_relative_path(self):
        body = json.dumps({"elements": [{"type": "way", "tags": {"highway": "track"},
                                         "geometry": [{"lat": -24.6, "lon": 26.1}, {"lat": -24.9, "lon": 26.5}]}]}).encode()
        response = unittest.mock.MagicMock(status=200)
        response.read.return_value = body
        response.__enter__.return_value = response
        with tempfile.TemporaryDirectory() as directory, \
                patch("lumen.mapdata.urllib.request.urlopen", return_value=response) as urlopen:
            library_dir = Path(directory) / "library"
            code, payload = self.run_json(library_dir, "map-region", "madikwe", "--bbox", "-24.95,26.05,-24.55,26.55")
            self.assertTrue((library_dir / "map" / "regions" / "madikwe.geojson").is_file())
            refused, error = self.run_json(library_dir, "map-region", "big", "--bbox", "-26,25,-23,27")
        self.assertEqual((0, {"path": "map/regions/madikwe.geojson", "features": 1}), (code, payload))
        self.assertEqual((2, {"error": "bounding box larger than 4 square degrees"}), (refused, error))
        self.assertEqual(1, urlopen.call_count)

    def test_ingest_command_exit_code_follows_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            card = root / "CARD" / "DCIM"
            card.mkdir(parents=True)
            for index in range(2):
                Image.new("RGB", (60, 40), (index * 90, 20, 20)).save(card / f"DSC000{index}.JPG")
            primary, mirror = root / "primary", root / "mirror"
            primary.mkdir()
            mirror.mkdir()
            separate_volumes = patch("lumen.ingest._device", side_effect=str)  # tests share one temp volume
            separate_volumes.start()
            self.addCleanup(separate_volumes.stop)
            code, verified = self.run_json(root / "library", "ingest", str(root / "CARD"), "--to", str(primary), "--mirror", str(mirror))
            from lumen import ingest

            def mirror_fails(source, destination, **kwargs):
                if destination.is_relative_to(mirror.resolve()):
                    raise ingest.IngestVerifyError("mirror copy did not verify")
                return real(source, destination, **kwargs)

            real = ingest.copy_verified
            for path in list(mirror.rglob("*.JPG")):
                path.unlink()
            with patch("lumen.ingest.copy_verified", side_effect=mirror_fails):
                failed_code, failed = self.run_json(root / "library", "ingest", str(root / "CARD"), "--to", str(primary), "--mirror", str(mirror))
            missing_code, missing = self.run_json(root / "library", "ingest", str(root / "missing"), "--to", str(primary))

        self.assertEqual((0, "succeeded", "ingest"), (code, verified["status"], verified["kind"]))
        self.assertEqual((True, 2), (verified["ingest"]["card_verified_everywhere"], verified["ingest"]["verified"]))
        self.assertEqual(2, failed_code)
        self.assertEqual((False, 2, 0), (failed["ingest"]["card_verified_everywhere"], failed["ingest"]["failed"], failed["ingest"]["verified"]))
        self.assertEqual(2, missing_code)
        self.assertIn("error", missing)
        for payload in (verified, failed, missing):
            self.assertNotIn(str(root), json.dumps(payload))

    def test_job_commands_explain_a_catalog_held_by_lumen_serve(self):
        from lumen.jobs import LocalJobRunner

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            library = root / "library"
            (root / "CARD").mkdir()
            (root / "primary").mkdir()
            runner = LocalJobRunner(Settings(library_dir=library).database_path)  # what `lumen serve` holds
            self.addCleanup(runner.shutdown)
            separate_volumes = patch("lumen.ingest._device", side_effect=str)  # tests share one temp volume
            separate_volumes.start()
            self.addCleanup(separate_volumes.stop)
            live = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
            loaded_model = patch("lumen.library.get_server_status", return_value=live)  # tag reaches tagger_for before the lock
            loaded_model.start()
            self.addCleanup(loaded_model.stop)
            darktable = patch("lumen.library.find_tool", return_value=Path("/opt/darktable-cli"))  # refine checks the tool before the lock
            darktable.start()
            self.addCleanup(darktable.stop)
            for args in (["import", str(root / "CARD")], ["tag", "--all"], ["refine-previews", "--all"],
                         ["ingest", str(root / "CARD"), "--to", str(root / "primary")]):
                with self.subTest(command=args[0]):
                    code, payload = self.run_json(library, *args)
                    self.assertEqual(2, code)
                    self.assertEqual({"error": "the catalog is in use by lumen serve: stop the server or use the web page"}, payload)

    def test_import_include_cleared_flag_imports_ledger_frames(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "Card"
            folder.mkdir()
            Image.new("RGB", (60, 40), (90, 20, 20)).save(folder / "DSC0001.jpg")
            with Library(Settings(library_dir=root / "library")) as library:
                library.catalog.record_cleared([fingerprint_file(folder / "DSC0001.jpg")], "2026-10-24T00:00:00+00:00")
            _, skipped = self.run_json(root / "library", "import", str(folder))
            code, included = self.run_json(root / "library", "import", str(folder), "--include-cleared")

        self.assertEqual((0, 1), (skipped["result"]["imported"], skipped["result"]["previously_cleared"]))
        self.assertEqual((0, 1, 0), (code, included["result"]["imported"], included["result"]["previously_cleared"]))

    def test_import_waits_for_job_and_reports_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "Card"
            folder.mkdir()
            for index in range(2):
                Image.new("RGB", (60, 40), (index * 90, 20, 20)).save(folder / f"DSC000{index}.jpg")
            code, first = self.run_json(root / "library", "import", str(folder))
            again_code, again = self.run_json(root / "library", "import", str(folder))
            missing_code, missing = self.run_json(root / "library", "import", str(root / "missing"))

        self.assertEqual((0, "succeeded", "import"), (code, first["status"], first["kind"]))
        self.assertEqual({"discovered": 2, "imported": 2, "updated": 0, "skipped": 0, "failed": 0, "previously_cleared": 0, "restored": 0}, first["result"])
        self.assertEqual((2, 2), (first["processed"], first["total"]))
        self.assertEqual((0, 2), (again_code, again["result"]["skipped"]))
        self.assertEqual(2, missing_code)
        self.assertIn("does not exist", missing["error"])
        for payload in (first, again, missing):
            self.assertNotIn(str(root), json.dumps(payload))

    def test_tag_all_retag_jobs_and_cancel_commands(self):
        from lumen.omlx import TagResult

        class FakeTagger:
            calls = 0

            def __init__(self, *args, **kwargs):
                self.model, self.role = "test-vlm", kwargs.get("role")

            def tag(self, preview, *, vocabulary=None, place=None):
                FakeTagger.calls += 1
                return TagResult("A frame", ["frame"], "room", [], 0.9, "{}")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            library_dir = root / "library"
            source = root / "photo.jpg"
            Image.new("RGB", (60, 40), (1, 2, 3)).save(source)
            self.run_json(library_dir, "import", str(source))
            live = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
            with patch("lumen.library.OmlxTagger", FakeTagger), patch("lumen.library.get_server_status", return_value=live):
                tag_code, tagged = self.run_json(library_dir, "tag", "--all")
                skip_code, skipped = self.run_json(library_dir, "tag", "--all")
                retag_code, retagged = self.run_json(library_dir, "tag", "--all", "--retag")
            jobs_code, jobs = self.run_json(library_dir, "jobs")
            with Library(Settings(library_dir=library_dir)) as library:
                queued = library.catalog.create_job(kind="tag", manifest_path="/q/manifest.json", log_path="/q/job.log")
            cancel_code, cancelled = self.run_json(library_dir, "cancel", str(queued.id))
            done_code, done = self.run_json(library_dir, "cancel", str(tagged["job_id"]))
            missing_code, missing = self.run_json(library_dir, "cancel", "999")

        self.assertEqual((0, "tag", {"tagged": 1, "skipped": 0, "failed": 0}), (tag_code, tagged["kind"], tagged["result"]))
        self.assertEqual((0, {"tagged": 0, "skipped": 1, "failed": 0}), (skip_code, skipped["result"]))
        self.assertEqual((0, {"tagged": 1, "skipped": 0, "failed": 0}), (retag_code, retagged["result"]))
        self.assertEqual(2, FakeTagger.calls)
        self.assertEqual(0, jobs_code)
        self.assertEqual([retagged["job_id"], skipped["job_id"], tagged["job_id"]], [job["job_id"] for job in jobs["jobs"][:3]])
        self.assertEqual((0, "cancelled"), (cancel_code, cancelled["status"]))
        self.assertEqual((2, "succeeded"), (done_code, done["status"]))
        self.assertEqual(2, missing_code)
        self.assertIn("error", missing)
        self.assertNotIn(str(root), json.dumps(jobs))

    def test_settings_read_map_dir_from_the_environment(self):
        with patch.dict(os.environ, {"LUMEN_MAP_DIR": "/tmp/maps"}):
            settings = Settings.from_environment()
        self.assertEqual(Path("/tmp/maps"), settings.map_dir)
        self.assertEqual(settings.library_dir / "cache" / "map.sqlite", settings.map_index_path)
        self.assertEqual(settings.library_dir / "map" / "overlays", settings.map_overlays_dir)
        self.assertIsNone(Settings(library_dir=Path("/x")).map_dir)

    def test_doctor_reports_required_and_optional_capabilities(self):
        with tempfile.TemporaryDirectory() as directory:
            geonames = Path(directory) / "geonames"
            write_geonames_fixture(geonames)
            maps = Path(directory) / "map"
            maps.mkdir()
            (maps / "coastline.geojson").write_text('{"type": "FeatureCollection", "features": []}')
            output = io.StringIO()
            with patch.dict(os.environ, {"LUMEN_GEONAMES_DIR": str(geonames), "LUMEN_GEOCODE_ONLINE": "Yes",
                                         "LUMEN_MAP_DIR": str(maps)}), \
                    redirect_stdout(output):
                code = main(["--library", str(Path(directory) / "library"), "doctor", "--json"])

        self.assertIn(code, (0, 2))
        payload = json.loads(output.getvalue())
        self.assertEqual("Qwen3.8-27B-4bit", payload["omlx_model"]["name"])
        self.assertIn("exiftool", payload["tools"])
        self.assertIn("darktable-cli", payload["tools"])
        self.assertEqual({"dir": str(geonames), "files": 2, "places": 7, "online": True}, payload["geonames"])
        self.assertEqual({"dir": str(maps), "layers": 1}, payload["map"])
        self.assertIn("vision_analyzer", payload)
        self.assertEqual(__version__, payload["version"])
        self.assertTrue(payload["raw_developer"]["path"].endswith("cache/bin/raw_developer"))

    def test_doctor_reports_a_missing_helper_in_helper_dir(self):
        missing = ToolStatus(name="tool", available=False, path=None, version=None)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("raw_developer", "vision_analyzer"):  # present in the library, absent from the helper dir
                make = root / "library" / "cache" / "bin" / name
                make.parent.mkdir(parents=True, exist_ok=True)
                make.write_text("#!/bin/sh\n")
            (root / "helpers").mkdir()
            output = io.StringIO()
            with patch("lumen.diagnostics.get_server_status", side_effect=OmlxError("offline")), \
                    patch("lumen.diagnostics.tool_status", return_value=missing), \
                    patch("lumen.diagnostics._find_model", return_value=None), \
                    patch.dict(os.environ, {"LUMEN_HELPER_DIR": str(root / "helpers")}), redirect_stdout(output):
                main(["--library", str(root / "library"), "doctor", "--json"])
        report = json.loads(output.getvalue())
        self.assertFalse(report["raw_developer"]["available"])
        self.assertFalse(report["vision_analyzer"]["available"])
        self.assertEqual(str(root / "helpers" / "raw_developer"), report["raw_developer"]["path"])

    def test_python_dash_m_lumen_prints_the_version(self):
        result = subprocess.run([sys.executable, "-m", "lumen", "--version"], capture_output=True, text=True, timeout=30)
        self.assertIn(__version__, result.stdout)

    def test_package_version_matches_pyproject(self):
        pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
        self.assertIn(f'version = "{__version__}"', pyproject)

    def test_version_flag_prints_the_package_version(self):
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as exit_info:
            main(["--version"])
        self.assertEqual(0, exit_info.exception.code)
        self.assertEqual(f"lumen {__version__}\n", output.getvalue())

    def test_siril_command_runs_managed_script_hook(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "library" / "outputs" / "stack.ssf"
            script.parent.mkdir(parents=True)
            script.write_text("requires 1.4.0\n")

            class FakeSiril:
                def run(self, path):
                    return PipelineResult(True, 0, path, ("siril-cli", "-s", str(path)), "ok")

            output = io.StringIO()
            with patch("lumen.cli.PipelineRegistry.siril", return_value=FakeSiril()):
                with redirect_stdout(output):
                    code = main(["--library", str(root / "library"), "siril", str(script), "--json"])

        self.assertEqual(0, code)
        self.assertTrue(json.loads(output.getvalue())["success"])

    def test_saved_settings_reach_the_library(self):
        with tempfile.TemporaryDirectory() as directory:
            library_dir = Path(directory) / "library"
            with Catalog(library_dir / "catalog.sqlite3") as catalog:
                catalog.set_preference("setting.near_duplicate_distance", "8")
            env = {k: v for k, v in os.environ.items() if k != "LUMEN_NEAR_DUP_DISTANCE"}
            with patch.dict(os.environ, env, clear=True), patch("lumen.cli.Library") as library, \
                    redirect_stdout(io.StringIO()):
                library.return_value.__enter__.return_value.list_job_status.return_value = []
                code = main(["--library", str(library_dir), "jobs", "--json"])

        self.assertEqual(0, code)
        self.assertEqual(8, library.call_args.args[0].near_duplicate_distance)

    def test_doctor_recommendation_does_not_advertise_missing_flag(self):
        missing = ToolStatus(name="tool", available=False, path=None, version=None)
        with tempfile.TemporaryDirectory() as directory, patch(
            "lumen.diagnostics._find_model", return_value=None
        ), patch("lumen.diagnostics.tool_status", return_value=missing):
            report = doctor_report(Settings(library_dir=Path(directory)))

        self.assertNotIn("--vision-test", report["omlx_model"]["recommendation"])
        self.assertEqual({"dir": None, "files": 0, "places": 0, "online": False}, report["geonames"])
        self.assertEqual({"dir": None, "layers": 0}, report["map"])

    def test_doctor_never_runs_swiftc_when_the_helpers_are_prebuilt(self):
        # /usr/bin/swiftc is a shim that pops the developer-tools installer on a Mac without them.
        found = ToolStatus(name="tool", available=True, path="/usr/bin/tool", version="1")
        for helper_dir, probed in ((Path("/nonexistent/helpers"), False), (None, True)):
            with tempfile.TemporaryDirectory() as directory, \
                    patch("lumen.diagnostics._find_model", return_value=None), \
                    patch("lumen.diagnostics.get_server_status", side_effect=OmlxError("offline")), \
                    patch("lumen.diagnostics.probe_siril", side_effect=RuntimeError), \
                    patch("lumen.diagnostics.tool_status", return_value=found) as status:
                report = doctor_report(Settings(library_dir=Path(directory), helper_dir=helper_dir))
            self.assertEqual(probed, "swiftc" in [call.args[0] for call in status.call_args_list], helper_dir)
            swiftc = report["tools"]["swiftc"]
            self.assertEqual({"available", "path", "version", "required"}, set(swiftc) - {"needed"})
            if not probed:
                self.assertEqual({"available": False, "path": None, "version": None, "required": False, "needed": False}, swiftc)

    def test_doctor_distinguishes_loaded_model_from_lumen_target(self):
        missing = ToolStatus(name="tool", available=False, path=None, version=None)
        live = {
            "version": "0.7.2",
            "default_model": "Qwen3.6-35B-A3B-4bit",
            "loaded_models": ["Qwen3.5-9B-4bit"],
        }
        with tempfile.TemporaryDirectory() as directory, patch(
            "lumen.diagnostics._find_model", return_value=None
        ), patch("lumen.diagnostics.tool_status", return_value=missing), patch(
            "lumen.diagnostics.get_server_status", return_value=live, create=True
        ):
            report = doctor_report(Settings(library_dir=Path(directory)))

        self.assertIn("omlx_live", report)
        self.assertTrue(report["omlx_live"]["online"])
        self.assertEqual(["Qwen3.5-9B-4bit"], report["omlx_live"]["loaded_models"])
        self.assertFalse(report["omlx_live"]["target_loaded"])
        self.assertEqual(
            "Loaded: Qwen3.5-9B-4bit · Lumen target: Qwen3.8-27B-4bit",
            report["omlx_live"]["summary"],
        )

    def test_process_refuses_to_overwrite_any_catalog_original(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.jpg"
            second = root / "second.jpg"
            Image.new("RGB", (40, 40), (1, 2, 3)).save(first)
            Image.new("RGB", (40, 40), (4, 5, 6)).save(second)
            library_dir = root / "library"
            main(["--library", str(library_dir), "import", str(first), "--json"])
            main(["--library", str(library_dir), "import", str(second), "--json"])

            original_bytes = second.read_bytes()
            with self.assertRaisesRegex(ValueError, "catalog original"):
                main(
                    [
                        "--library",
                        str(library_dir),
                        "process",
                        "1",
                        "--output",
                        str(second),
                    ]
                )
            self.assertEqual(original_bytes, second.read_bytes())


    def test_groups_filter_flags_narrow_output(self):
        with tempfile.TemporaryDirectory() as directory:
            library_dir = Path(directory) / "library"
            with Library(Settings(library_dir=library_dir)) as library:
                ids, _ = seed_filter_photos(library.catalog)
            names = {photo_id: name for name, photo_id in ids.items()}

            def shown(*flags):
                code, payload = self.run_json(library_dir, "groups", *flags)
                self.assertEqual(0, code, payload)
                return sorted(names[photo["id"]] for group in payload["groups"] for photo in group["photos"])

            self.assertEqual(["a1", "a2", "b2", "c1"], shown())
            self.assertEqual(["a1", "a2", "a3", "b1", "b2", "c1"], shown("--show-rejected"))
            self.assertEqual(["b2"], shown("--from", "2026-10-22", "--to", "2026-10-22"))
            self.assertEqual(["b2", "c1"], shown("--camera", "B"))
            self.assertEqual(["a3", "b1"], shown("--decision", "reject"))
            self.assertEqual(["a1", "b2"], shown("--min-rating", "3"))
            self.assertEqual(["a1", "a2", "c1"], shown("--keepers"))
            self.assertEqual(["a1", "b2"], shown("--tagged"))
            self.assertEqual(["b2"], shown("--text", "heron"))
            self.assertEqual(["a1", "a2"], shown("--camera", "A", "--keepers", "--from", "2026-10-21"))
            self.assertEqual(["a1", "b2"], shown("--ids", f"{ids['a1']},{ids['b2']},{ids['a3']}"))
            self.assertEqual((2, {"error": "invalid filter: ids"}), self.run_json(library_dir, "groups", "--ids", "1,1"))
            code, payload = self.run_json(library_dir, "groups", "--from", "2026-10-22", "--to", "2026-10-21")
            self.assertEqual((2, {"error": "invalid filter: date_to"}), (code, payload))
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(["--library", str(library_dir), "groups", "--decision", "maybe"])


    def test_refine_previews_command_waits_and_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "Card"
            folder.mkdir()
            for index in range(2):
                Image.new("RGB", (60, 40), (index * 90, 20, 20)).save(folder / f"DSC000{index}.jpg")
            library_dir = root / "library"
            self.run_json(library_dir, "import", str(folder))
            with Library(Settings(library_dir=library_dir)) as library:
                group_id = library.list_groups()[0]["id"]
                library.set_rating(library.list_groups()[0]["photos"][0]["id"], 4)
            darktable = write_fake_darktable(root)
            with patch("lumen.library.find_tool", return_value=darktable):
                code, grouped = self.run_json(library_dir, "refine-previews", "--group", str(group_id))
                filtered_code, filtered = self.run_json(library_dir, "refine-previews", "--min-rating", "4")
                all_code, everything = self.run_json(library_dir, "refine-previews", "--all")
                for flags in ((), ("--all", "--group", "1"), ("--all", "--min-rating", "4"), ("--group", "1", "--camera", "A")):
                    with self.subTest(flags=flags):
                        if flags[:2] == ("--all", "--group"):
                            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                                main(["--library", str(library_dir), "refine-previews", *flags])
                        else:
                            bad_code, bad = self.run_json(library_dir, "refine-previews", *flags)
                            self.assertEqual(2, bad_code)
                            self.assertIn("exactly one", bad["error"])
            with patch("lumen.library.find_tool", return_value=None):
                missing_code, missing = self.run_json(library_dir, "refine-previews", "--all")
            with Library(Settings(library_dir=library_dir)) as library:
                kinds = {photo.preview_kind for photo in library.catalog.list_photos()}
                fingerprints = [photo.fingerprint for photo in library.catalog.list_photos()]

        self.assertEqual((0, "succeeded", "refine_previews"), (code, grouped["status"], grouped["kind"]))
        self.assertEqual({"refined": grouped["total"], "skipped": 0, "failed": 0}, grouped["result"])
        self.assertEqual((0, 1), (filtered_code, filtered["total"]))
        self.assertEqual((0, {"refined": 2, "skipped": 0, "failed": 0}), (all_code, everything["result"]))
        self.assertEqual({"refined"}, kinds)
        self.assertEqual((2, {"error": "darktable-cli is not installed"}), (missing_code, missing))
        for payload in (grouped, filtered, everything):
            self.assertNotIn(str(root), json.dumps(payload))
            for fingerprint in fingerprints:
                self.assertNotIn(fingerprint, json.dumps(payload))
    def test_review_rejects_command_runs_job_and_reports_summary(self):
        from lumen.omlx import RejectReview

        class FakeTagger:
            def __init__(self, *args, **kwargs): self.model, self.role = "fast-model", kwargs.get("role", "review")
            def review_rejects(self, preview):
                return RejectReview([], False, 0.7, "{}")

        live = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            Image.new("RGB", (120, 90)).save(root / "p.jpg")
            with redirect_stdout(io.StringIO()):
                main(["--library", str(root / "library"), "import", str(root)])
            output = io.StringIO()
            with patch("lumen.library.OmlxTagger", FakeTagger), patch("lumen.library.get_server_status", return_value=live), redirect_stdout(output):
                code = main(["--library", str(root / "library"), "review-rejects", "--json"])
        self.assertEqual(0, code)
        # job_status exposes the manifest summary as result (see the tag --keepers test).
        self.assertEqual({"reviewed": 1, "skipped": 0, "failed": 0, "suggested": 0}, json.loads(output.getvalue())["result"])

    def test_assist_keepers_runs_the_combined_job(self):
        from lumen.omlx import Caption, RejectReview, TagResult

        class FakeTagger:
            calls = []
            def __init__(self, *args, **kwargs): self.model, self.role = "m", kwargs.get("role")
            def tag(self, preview, *, vocabulary=None, place=None): FakeTagger.calls.append("tag"); return TagResult("d", [], "", [], 0.9, "{}", species=[], conditions=[])
            def review_rejects(self, preview): FakeTagger.calls.append("review"); return RejectReview([], False, 0.8, "{}")
            def caption(self, preview, *, place=None): FakeTagger.calls.append("caption"); return Caption("c", "a", "{}")

        live = {"version": "0.7.2", "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit", "Qwen3.8-27B-4bit"]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            Image.new("RGB", (120, 90)).save(root / "p.jpg")
            with redirect_stdout(io.StringIO()):
                main(["--library", str(root / "library"), "import", str(root)])
            output = io.StringIO()
            with patch("lumen.library.OmlxTagger", FakeTagger), patch("lumen.library.get_server_status", return_value=live), redirect_stdout(output):
                code = main(["--library", str(root / "library"), "assist", "--keepers", "--json"])
            with patch("lumen.library.OmlxTagger", FakeTagger), patch("lumen.library.get_server_status", return_value=live), redirect_stdout(io.StringIO()):
                redo = main(["--library", str(root / "library"), "assist", "--keepers", "--redo", "--json"])
            self.assertEqual((0, 0), (code, redo))
            self.assertEqual(["tag", "review", "caption"] * 2, FakeTagger.calls, "--redo repeats finished work")
            self.assertEqual("succeeded", json.loads(output.getvalue())["status"])

    def test_serve_starts_review_on_the_fast_model_when_the_full_model_is_not_loaded(self):
        from lumen.cli import serve_settings
        from lumen.config import Settings
        from lumen.omlx import OmlxError
        base = Settings(library_dir=Path("/tmp/unused"))
        with patch("lumen.omlx.get_server_status", return_value={"loaded_models": [base.omlx_fast_model]}):
            self.assertEqual(base.omlx_fast_model, serve_settings(base).review_model)
        with patch("lumen.omlx.get_server_status", return_value={"loaded_models": [base.omlx_fast_model, base.omlx_model]}):
            self.assertEqual(base.omlx_model, serve_settings(base).review_model)
        with patch("lumen.omlx.get_server_status", side_effect=OmlxError("offline")):
            self.assertEqual(base.omlx_model, serve_settings(base).review_model)
        chosen = Settings(library_dir=Path("/tmp/unused"), omlx_review_model="picked")
        with patch("lumen.omlx.get_server_status") as status:  # an explicit LUMEN_OMLX_REVIEW_MODEL is never second-guessed
            self.assertEqual("picked", serve_settings(chosen).review_model)
            status.assert_not_called()

    def test_serve_exits_when_its_parent_closes_stdin(self):
        # No shell LUMEN_* reaches the child; oMLX points at a closed loopback port, so the startup probe goes nowhere.
        env = {key: value for key, value in os.environ.items() if not key.startswith("LUMEN_")}
        env.update(PYTHONPATH="src", LUMEN_OMLX_URL="http://127.0.0.1:9/v1")
        with tempfile.TemporaryDirectory() as library:
            process = subprocess.Popen(
                [sys.executable, "-m", "lumen", "--library", library, "serve", "--port", "0", "--exit-with-parent"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env)
            try:
                self.assertRegex(process.stdout.readline(), r"^Lumen is running at http://127\.0\.0\.1:\d+$")
                process.stdin.close()
                self.assertEqual(0, process.wait(timeout=15))
            finally:
                process.kill()
                process.wait()
                process.stdin.close()
                process.stdout.close()

    def test_serve_settings_leaves_a_remote_engine_alone(self):
        from lumen.cli import serve_settings
        remote = Settings(library_dir=Path("/tmp/unused"), ai_engine="base", base_url="http://pc.local:11434/v1")
        with patch("lumen.omlx.get_server_status") as status:
            self.assertIs(remote, serve_settings(remote))
        status.assert_not_called()

    def test_doctor_names_the_engine(self):
        from lumen import omlx
        omlx.reset_usage()
        self.addCleanup(omlx.reset_usage)
        missing = ToolStatus(name="tool", available=False, path=None, version=None)
        with tempfile.TemporaryDirectory() as directory, patch("lumen.diagnostics._find_model", return_value=None), \
                patch("lumen.diagnostics.tool_status", return_value=missing), \
                patch("lumen.diagnostics.get_server_status", side_effect=OmlxError("offline")), \
                patch("lumen.omlx.list_models", side_effect=AssertionError("doctor never calls Base")), \
                patch.dict(os.environ, {"LUMEN_GEONAMES_DIR": str(Path(directory) / "none"), "LUMEN_MAP_DIR": str(Path(directory) / "none")}):
            library_dir = Path(directory) / "library"
            output = io.StringIO()
            with redirect_stdout(output):
                main(["--library", str(library_dir), "doctor"])
            self.assertIn("AI engine: This Mac\n", output.getvalue())
            with Catalog(library_dir / "catalog.sqlite3") as catalog:
                catalog.set_preference("setting.ai_engine", '"base"')
                catalog.set_preference("setting.base_url", '"http://pc.local:11434/v1"')
            output = io.StringIO()
            with redirect_stdout(output):
                main(["--library", str(library_dir), "doctor"])
            self.assertIn("AI engine: Base (pc.local:11434)\n", output.getvalue())
            report = doctor_report(Settings(library_dir=library_dir, ai_engine="base", base_url="http://pc.local:11434/v1"))
        self.assertEqual(("base", "pc.local:11434", False, {}), (report["ai_engine"], report["ai_engine_host"],
                                                             report["ai_engine_reachable"], report["ai_usage"]))
        self.assertEqual({"model": "", "loaded": False}, report["omlx_roles"]["fast"])

    def test_tag_keepers_runs_job_and_doctor_reports_both_roles(self):
        from lumen.omlx import TagResult

        class FakeTagger:
            calls = 0
            def __init__(self, *args, **kwargs):
                self.model, self.role = "fast-model", kwargs.get("role", "review")
            def tag(self, preview, *, vocabulary=None, place=None):
                FakeTagger.calls += 1
                return TagResult("d", ["ice"], "", [], 0.9, "{}", species=[], conditions=[])

        live = {"version": "0.7.2", "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(2):
                Image.new("RGB", (120, 90), (index, 0, 0)).save(root / f"p{index}.jpg")
            with redirect_stdout(io.StringIO()):
                main(["--library", str(root / "library"), "import", str(root)])
            output = io.StringIO()
            with patch("lumen.library.OmlxTagger", FakeTagger), patch("lumen.library.get_server_status", return_value=live), redirect_stdout(output):
                code = main(["--library", str(root / "library"), "tag", "--keepers", "--json"])
            self.assertEqual(0, code)
            self.assertEqual(2, FakeTagger.calls)
            self.assertEqual({"tagged": 2, "skipped": 0, "failed": 0}, json.loads(output.getvalue())["result"])  # job_status exposes the manifest summary as result
            output = io.StringIO()
            with patch("lumen.diagnostics.get_server_status", return_value=live), patch("lumen.diagnostics.tool_status", return_value=ToolStatus("t", False, None, None)), patch("lumen.diagnostics._find_model", return_value=None), patch.dict(os.environ, {"LUMEN_GEONAMES_DIR": str(root / "none")}), redirect_stdout(output):
                main(["--library", str(root / "library"), "doctor", "--json"])
            roles = json.loads(output.getvalue())["omlx_roles"]
            self.assertEqual({"fast": {"model": "Qwen3-VL-8B-Instruct-4bit", "loaded": True}, "review": {"model": "Qwen3.8-27B-4bit", "loaded": False}}, roles)
            output = io.StringIO()
            with patch("lumen.diagnostics.get_server_status", return_value=live), patch("lumen.diagnostics.tool_status", return_value=ToolStatus("t", False, None, None)), patch("lumen.diagnostics._find_model", return_value=None), patch.dict(os.environ, {"LUMEN_GEONAMES_DIR": str(root / "none")}), redirect_stdout(output):
                main(["--library", str(root / "library"), "doctor"])
            self.assertIn("fast: Qwen3-VL-8B-Instruct-4bit (loaded)", output.getvalue())
            self.assertIn("review: Qwen3.8-27B-4bit (not loaded)", output.getvalue())

    def test_triage_command_runs_job_and_prints_lights(self):
        class FakeTagger:
            def __init__(self, *args, **kwargs): self.model, self.role = "fast-model", kwargs.get("role", "review")
            def triage_astro(self, preview):
                return AstroTriage("aurora", 0.8, [], "{}")

        live = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(2):
                image = Image.new("RGB", (120, 90)); exif = Image.Exif(); exif[36867] = f"2026:10:22 22:00:{index * 10:02d}"; exif[33434] = 15
                image.save(root / f"l{index}.jpg", exif=exif)
            with redirect_stdout(io.StringIO()):
                main(["--library", str(root / "library"), "import", str(root)])
            output = io.StringIO()
            with patch("lumen.library.OmlxTagger", FakeTagger), patch("lumen.library.get_server_status", return_value=live), redirect_stdout(output):
                code = main(["--library", str(root / "library"), "triage", "1", "--json"])
        self.assertEqual(0, code)
        payload = json.loads(output.getvalue())
        self.assertEqual((2, True), (len(payload["lights"]), payload["astro_cue"]))

    def test_caption_command_prints_caption_and_alt_text(self):
        class FakeTagger:
            def __init__(self, *args, **kwargs): self.model, self.role = "review-model", kwargs.get("role", "review")
            def caption(self, preview, *, place=None):
                return Caption("A caption.", "Alt text.", "{}")

        live = {"version": None, "default_model": None, "loaded_models": ["Qwen3.8-27B-4bit"]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); Image.new("RGB", (120, 90)).save(root / "p.jpg")
            with redirect_stdout(io.StringIO()):
                main(["--library", str(root / "library"), "import", str(root / "p.jpg")])
            output = io.StringIO()
            with patch("lumen.library.OmlxTagger", FakeTagger), patch("lumen.library.get_server_status", return_value=live), redirect_stdout(output):
                code = main(["--library", str(root / "library"), "caption", "1", "--json"])
        self.assertEqual((0, "Alt text."), (code, json.loads(output.getvalue())["alt_text"]))

    def test_digest_command_writes_file_and_requires_overwrite_flag(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = Image.new("RGB", (120, 90)); exif = Image.Exif(); exif[36867] = "2026:10:22 10:00:00"; image.save(root / "d.jpg", exif=exif)
            with redirect_stdout(io.StringIO()):
                main(["--library", str(root / "library"), "import", str(root / "d.jpg")])
            offline = {"version": None, "default_model": None, "loaded_models": []}
            output = io.StringIO()
            with patch("lumen.library.get_server_status", return_value=offline), redirect_stdout(output):
                code = main(["--library", str(root / "library"), "digest", "2026-10-22", "--json"])
            self.assertEqual((0, False), (code, json.loads(output.getvalue())["narrative"]))
            self.assertTrue((root / "library" / "digests" / "2026-10-22.md").exists())
            output = io.StringIO()
            with patch("lumen.library.get_server_status", return_value=offline), redirect_stdout(output):
                code = main(["--library", str(root / "library"), "digest", "2026-10-22", "--json"])
            self.assertEqual((2, "digest exists; confirm overwrite"), (code, json.loads(output.getvalue())["error"]))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(2, main(["--library", str(root / "library"), "digest", "22-10-2026", "--json"]))

    def test_critique_command_prints_suggestion_and_exits_two_on_failure(self):
        class FakeTagger:
            def __init__(self, *args, **kwargs): self.model, self.role = "review-model", kwargs.get("role", "review")
            def critique_burst(self, frames):
                return BurstCritique(frames[0][0], "Sharpest.", 0.8, "{}")

        live = {"version": None, "default_model": None, "loaded_models": ["Qwen3.8-27B-4bit"]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(2):
                image = Image.new("RGB", (120, 90), (index * 30, 0, 0)); exif = Image.Exif(); exif[36867] = f"2026:10:22 20:00:0{index}"
                image.save(root / f"b{index}.jpg", exif=exif)
            with redirect_stdout(io.StringIO()):
                main(["--library", str(root / "library"), "import", str(root)])
            output = io.StringIO()
            with patch("lumen.library.OmlxTagger", FakeTagger), patch("lumen.library.get_server_status", return_value=live), redirect_stdout(output):
                code = main(["--library", str(root / "library"), "critique", "1", "--json"])
            self.assertEqual(0, code)
            self.assertEqual("Sharpest.", json.loads(output.getvalue())["rationale"])
            output = io.StringIO()
            with patch("lumen.library.get_server_status", return_value={"version": None, "default_model": None, "loaded_models": []}), redirect_stdout(output):
                code = main(["--library", str(root / "library"), "critique", "1", "--json"])
            self.assertEqual((2, "review model Qwen3.8-27B-4bit is not loaded in oMLX"), (code, json.loads(output.getvalue())["error"]))


class RemoteBatchCliTests(unittest.TestCase):
    def test_cli_batch_on_remote_engine_needs_yes(self):
        from lumen import omlx, preferences
        omlx.reset_models()
        self.addCleanup(omlx.reset_models)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ), \
                patch("lumen.library.keychain") as keychain, \
                patch("lumen.omlx.list_models", side_effect=AssertionError("asking never reaches Base")):
            for variable in filter(None, preferences.SAVED.values()):
                os.environ.pop(variable, None)
            keychain.get_key.return_value = None
            root = Path(directory)
            settings = Settings(library_dir=root / "library")
            with Library(settings) as library:
                for index in range(3):
                    Image.new("RGB", (120, 90), (index * 60, 0, 0)).save(root / f"p{index}.jpg")
                    library.import_path(root / f"p{index}.jpg")
                group_id = library.list_groups()[0]["id"]
                preferences.save(library.catalog, {"base_url": "http://pc.local:11434", "ai_engine": "base"})
            for arguments, frames in ((["tag", "--keepers"], 3), (["tag", "--all", "--retag"], 3), (["assist"], 3),
                                      (["review-rejects", "--all"], 3), (["triage", str(group_id)], 1)):
                with self.subTest(arguments=arguments):
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        code = main(["--library", str(root / "library"), *arguments])
                    self.assertEqual((2, f"This sends {frames} frames to Base. Run again with --yes to continue.\n", ""),
                                     (code, err.getvalue(), out.getvalue()))
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err), patch("lumen.omlx.list_models", return_value=["small"]):
                code = main(["--library", str(root / "library"), "tag", "--keepers", "--yes", "--json"])  # past the ask
            self.assertEqual((2, ""), (code, err.getvalue()))
            self.assertEqual({"error": "choose a fast model for Base in Settings"}, json.loads(out.getvalue()))
            with Library(settings) as library:
                self.assertEqual([], library.list_job_status())


class ExportCleanupCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.settings = Settings(library_dir=self.root / "library")
        self.source = self.root / "photo.jpg"
        Image.new("RGB", (40, 30), "red").save(self.source)
        with Library(self.settings) as library:
            library.import_path(self.source)
            self.photo_id = library.catalog.list_photos()[0].id
            self.group_id = library.list_groups()[0]["id"]

    def run_command(self, *arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--library", str(self.settings.library_dir), *arguments, "--json"])
        return code, json.loads(output.getvalue())

    def render(self, command, **kwargs):
        if command[1:] == ["--version"]:
            return subprocess.CompletedProcess(command, 0, "darktable test", "")
        if command[0].endswith("exiftool"):
            return subprocess.CompletedProcess(command, 0, "", "")
        Image.new("RGB", (40, 30), "red").save(
            command[-8], format="TIFF",
            icc_profile=ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes(),
        )
        return subprocess.CompletedProcess(command, 0, "", "")

    def test_export_current_and_keepers_return_artifacts_and_distinct_paths(self):
        profile = self.root / "profile.xmp"
        profile.write_text("<xmp/>")
        pipeline = DarktablePipeline("darktable-cli", self.settings.output_dir)
        with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch(
            "lumen.pipelines.subprocess.run", side_effect=self.render
        ):
            first_code, first = self.run_command("export", "--photo", str(self.photo_id), "--profile", str(profile))
            first_bytes = Path(first["results"][0]["output"]).read_bytes()
            second_code, second = self.run_command("export", "--keepers")
        self.assertEqual((0, 0), (first_code, second_code))
        one, two = first["results"][0], second["results"][0]
        self.assertEqual(self.photo_id, one["photo_id"])
        self.assertTrue(one["success"])
        self.assertEqual("photo-lumen.jpg", Path(one["output"]).name)
        self.assertEqual("photo-lumen-1.jpg", Path(two["output"]).name)
        self.assertEqual(first_bytes, Path(one["output"]).read_bytes())
        self.assertEqual(one["output"], one["artifact"]["path"])
        self.assertEqual(str(profile.resolve()), one["artifact"]["settings"]["profile"])
        datetime.fromisoformat(one["artifact"]["created_at"])

    def test_export_preset_flag(self):
        pipeline = DarktablePipeline("darktable-cli", self.settings.output_dir)
        with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch(
            "lumen.pipelines.subprocess.run", side_effect=self.render
        ):
            share_code, share = self.run_command("export", "--photo", str(self.photo_id), "--preset", "share")
            full_code, full = self.run_command("export", "--photo", str(self.photo_id))
        self.assertEqual((0, 0), (share_code, full_code))
        self.assertEqual("photo-lumen-share.jpg", Path(share["results"][0]["output"]).name)
        self.assertEqual("share", share["results"][0]["artifact"]["settings"]["preset"])
        self.assertEqual("photo-lumen.jpg", Path(full["results"][0]["output"]).name)
        self.assertEqual("full", full["results"][0]["artifact"]["settings"]["preset"])
        with self.assertRaises(SystemExit) as caught:
            self.run_command("export", "--photo", str(self.photo_id), "--preset", "x")
        self.assertEqual(2, caught.exception.code)

    def test_export_web_preset_with_watermark(self):
        pipeline = DarktablePipeline("darktable-cli", self.settings.output_dir)
        with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch(
            "lumen.pipelines.subprocess.run", side_effect=self.render
        ):
            code, payload = self.run_command("export", "--keepers", "--preset", "web", "--watermark", "x")
            bad_code, bad = self.run_command("export", "--keepers", "--preset", "web", "--watermark", "  ")
        self.assertEqual(0, code, payload)
        settings = payload["results"][0]["artifact"]["settings"]
        self.assertEqual(("web", True), (settings["preset"], settings["watermark"]))
        self.assertEqual("photo-lumen-web.jpg", Path(payload["results"][0]["output"]).name)
        self.assertEqual((2, {"error": "watermark must be 1 to 80 printable characters"}), (bad_code, bad))

    def test_export_requires_exactly_one_selection(self):
        for arguments in (("export",), ("export", "--photo", "1", "--keepers")):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit) as caught:
                self.run_command(*arguments)
            self.assertEqual(2, caught.exception.code)

    def test_export_unknown_photo_returns_json_error_and_exit_two(self):
        code, payload = self.run_command("export", "--photo", "99999")
        self.assertEqual(2, code)
        self.assertIn("unknown photo ID", payload["error"])
        self.assertFalse(self.settings.jpeg_output_dir.exists())

    def test_export_out_of_sqlite_range_photo_ids_return_json_without_export_effects(self):
        before = self.source.read_bytes()
        with patch("lumen.library.PipelineRegistry.darktable", side_effect=AssertionError("render attempted")):
            for photo_id in (9223372036854775808, -9223372036854775809):
                with self.subTest(photo_id=photo_id):
                    code, payload = self.run_command("export", "--photo", str(photo_id))
                    self.assertEqual(2, code)
                    self.assertEqual({"error"}, set(payload))
                    self.assertIsInstance(payload["error"], str)
                    self.assertTrue(payload["error"])
        self.assertFalse(self.settings.jpeg_output_dir.exists())
        self.assertEqual(before, self.source.read_bytes())
        with Library(self.settings) as library:
            self.assertEqual([], library.catalog.list_artifacts())
            self.assertFalse(any(event.kind == "exported" for event in library.catalog.events_for(self.photo_id)))

    def test_export_unavailable_darktable_reports_failed_item(self):
        with patch("lumen.library.PipelineRegistry.darktable", side_effect=RuntimeError("darktable-cli is unavailable")):
            code, payload = self.run_command("export", "--keepers")
        self.assertEqual(2, code)
        self.assertIn("darktable-cli", payload["error"])

    def test_keepers_reports_success_when_another_item_fails(self):
        second = self.root / "second.jpg"
        Image.new("RGB", (40, 30), "blue").save(second)
        with Library(self.settings) as library:
            library.import_path(second)
        pipeline = DarktablePipeline("darktable-cli", self.settings.output_dir)
        def render(command, **kwargs):
            if command[0].endswith("exiftool") and any(Path(arg).name == "photo.jpg" for arg in command):
                return subprocess.CompletedProcess(command, 3, "", "bad transplant")
            return self.render(command, **kwargs)
        with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch(
            "lumen.pipelines.subprocess.run", side_effect=render
        ):
            code, payload = self.run_command("export", "--keepers")
        self.assertEqual(2, code)
        self.assertEqual([False, True], [item["success"] for item in payload["results"]])
        self.assertIsNone(payload["results"][0]["output"])
        self.assertIsNone(payload["results"][0]["artifact"])
        self.assertTrue(Path(payload["results"][1]["output"]).is_file())

    def test_decide_and_rate_commands_persist_and_report_json(self):
        photo, group = self.photo_id, self.group_id
        self.assertEqual((0, {"photo_id": photo, "decision": "reject", "rating": 0, "group_id": group, "automatic_pick_id": photo}),
                         self.run_command("decide", str(photo), "--reject"))
        self.assertEqual((0, {"photo_id": photo, "decision": "reject", "rating": 4, "group_id": group, "automatic_pick_id": photo}),
                         self.run_command("rate", str(photo), "4"))
        self.assertEqual("flag", self.run_command("decide", str(photo), "--flag")[1]["decision"])
        self.assertEqual("none", self.run_command("decide", str(photo), "--clear")[1]["decision"])
        with Library(self.settings) as library:
            stored = library.catalog.get_photo(photo)
            kinds = [event.kind for event in library.catalog.events_for(photo) if event.kind.endswith("_changed")]
        self.assertEqual(("none", 4), (stored.decision, stored.rating))
        self.assertEqual(["decision_changed", "rating_changed", "decision_changed", "decision_changed"], kinds)
        code, payload = self.run_command("decide", "99999", "--flag")
        self.assertEqual((2, {"error": "unknown photo ID: 99999"}), (code, payload))
        for arguments in (("decide", str(photo)), ("decide", str(photo), "--flag", "--reject"), ("rate", str(photo), "6"), ("rate", str(photo), "-1")):
            with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                self.run_command(*arguments)
            self.assertEqual(2, caught.exception.code)

    def test_remove_reports_recovery_paths_and_preserves_original(self):
        before = self.source.read_bytes()
        code, payload = self.run_command("remove", str(self.group_id))
        self.assertEqual(0, code)
        self.assertEqual(1, payload["photos_removed"])
        self.assertGreater(payload["files_removed"], 0)
        self.assertTrue(Path(payload["trash_path"]).is_dir())
        self.assertTrue(Path(payload["snapshot_path"]).is_file())
        self.assertEqual(before, self.source.read_bytes())
        with Library(self.settings) as library:
            self.assertEqual([], library.list_groups())

    def test_clear_requires_exact_confirmation_before_removing_photos(self):
        for confirmation in ("clear", "CLEAR "):
            with self.subTest(confirmation=confirmation):
                code, payload = self.run_command("clear", confirmation)
                self.assertEqual(2, code)
                self.assertIn("CLEAR", payload["error"])
                with Library(self.settings) as library:
                    self.assertEqual(1, len(library.catalog.list_photos()))
        code, payload = self.run_command("clear", "CLEAR")
        self.assertEqual(0, code)
        self.assertEqual(1, payload["photos_removed"])
        self.assertTrue(Path(payload["snapshot_path"]).is_file())

    def test_cleared_reports_counts_and_remove_removes_ledger_frames(self):
        with Library(self.settings) as library:
            library.catalog.record_cleared([library.catalog.get_photo(self.photo_id).fingerprint], "2026-10-23T00:00:00+00:00")
        code, payload = self.run_command("cleared")
        self.assertEqual((0, 1, 1), (code, payload["frames"], payload["batches"]))
        code, payload = self.run_command("cleared", "--remove")
        self.assertEqual((0, 1), (code, payload["photos_removed"]))
        self.assertTrue(Path(payload["snapshot_path"]).is_file())
        code, payload = self.run_command("cleared", "--remove")
        self.assertEqual((2, {"error": "no previously cleared frames in the catalog"}), (code, payload))

    def test_merge_joins_groups_into_the_earliest_and_rejects_single_ids(self):
        second = self.root / "second.jpg"
        Image.new("RGB", (40, 30), "blue").save(second)
        with Library(self.settings) as library:
            library.import_path(second)
            self.assertEqual(2, len(library.list_groups()))
        code, payload = self.run_command("merge", "2", "1")
        self.assertEqual(0, code)
        self.assertEqual((1, [2], 2), (payload["group_id"], payload["merged_group_ids"], payload["photo_count"]))
        with Library(self.settings) as library:
            self.assertEqual(1, len(library.list_groups()))
        code, payload = self.run_command("merge", "1")
        self.assertEqual(2, code)
        self.assertIn("error", payload)
        code, payload = self.run_command("split", "2")
        self.assertEqual(0, code)
        self.assertEqual((2, 1), (payload["photo_id"], payload["from_group_id"]))
        with Library(self.settings) as library:
            self.assertEqual(2, len(library.list_groups()))
        code, payload = self.run_command("split", "2")
        self.assertEqual((2, "photo 2 is already in a burst of its own"), (code, payload["error"]))

    def test_remove_unknown_group_returns_json_error(self):
        code, payload = self.run_command("remove", "99999")
        self.assertEqual(2, code)
        self.assertIn("does not exist", payload["error"])

    def test_cleanup_sqlite_delete_failure_returns_json_and_restores_workspace(self):
        output = self.settings.output_dir / "completed.jpg"
        output.write_bytes(b"completed export")
        protected = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (self.source, output)}
        with Library(self.settings) as library:
            photo = library.catalog.get_photo(self.photo_id)
            library.catalog.save_artifact(photo.id, self.source.name, photo.fingerprint, "jpeg", str(output), {}, "output")
            managed = {path: path.read_bytes() for path in (Path(photo.preview_path), *library.sidecars.paths(photo))}
            library.catalog.connection.execute("CREATE TRIGGER fail_cleanup AFTER DELETE ON photos BEGIN SELECT RAISE(ABORT, 'cleanup deletion failed'); END")
            library.catalog.connection.commit()
        for arguments in (("remove", str(self.group_id)), ("clear", "CLEAR")):
            with self.subTest(arguments=arguments):
                code, payload = self.run_command(*arguments)
                self.assertEqual(2, code)
                self.assertIn("cleanup deletion failed", payload["error"])
                self.assertTrue(payload["recovery_complete"])
                self.assertEqual([], payload["restoration_errors"])
                recovery = Path(payload["recovery_path"])
                self.assertTrue(recovery.is_dir())
                self.assertEqual(recovery / "catalog.sqlite3", Path(payload["snapshot_path"]))
                self.assertTrue(Path(payload["snapshot_path"]).is_file())
                self.assertEqual(managed, {path: path.read_bytes() for path in managed})
                with Library(self.settings) as library:
                    self.assertIsNotNone(library.get_photo(photo.id)["metrics"])
                    self.assertEqual([photo.id], library.keeper_ids())
                    self.assertEqual(photo.id, library.catalog.list_artifacts()[0].photo_id)
        self.assertEqual(protected, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in protected})

    def test_cleanup_compound_move_restore_failure_reports_surviving_recovery_files(self):
        with Library(self.settings) as library:
            photo = library.catalog.get_photo(self.photo_id)
            preview = Path(photo.preview_path)
            sidecar = library.sidecars.paths(photo)[0]
        before = preview.read_bytes()
        rename = Path.rename
        def fail_move_and_restore(path, target):
            if path.resolve() == sidecar.resolve():
                raise OSError("staging move failed")
            if Path(target).resolve() == preview.resolve():
                raise OSError("preview restore failed")
            return rename(path, target)
        with patch.object(Path, "rename", fail_move_and_restore):
            code, payload = self.run_command("remove", str(self.group_id))
        self.assertEqual(2, code)
        self.assertIn("staging move failed", payload["error"])
        self.assertFalse(payload["recovery_complete"])
        self.assertTrue(any("preview restore failed" in error for error in payload["restoration_errors"]))
        recovery = Path(payload["recovery_path"])
        self.assertEqual(before, (recovery / "files" / "previews" / preview.name).read_bytes())
        self.assertTrue(Path(payload["snapshot_path"]).is_file())
        self.assertTrue(sidecar.is_file())
        with Library(self.settings) as library:
            self.assertIsNotNone(library.get_photo(photo.id)["metrics"])


if __name__ == "__main__":
    unittest.main()


class AstroCliTests(unittest.TestCase):
    def setUp(self):
        import sys
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)
        night = self.root / "Night"
        night.mkdir()
        for index in range(3):
            exif = Image.Exif()
            exif[34665] = {36867: f"2026:10:21 22:00:0{index}"}
            Image.new("RGB", (64, 48), (index, 0, 0)).save(night / f"light{index}.tif", exif=exif.tobytes())
        self.library_dir = self.root / "library"
        with Library(Settings(library_dir=self.library_dir)) as library:
            library.import_path(night)
            self.group = library.list_groups()[0]
        self.scenario = "success"
        real_popen = subprocess.Popen
        for target, kwargs in (
            ("lumen.library.find_tool", {"return_value": SIRIL.executable}),
            ("lumen.library.probe_siril", {"return_value": SIRIL}),
            ("lumen.astro.find_tool", {"return_value": None}),  # exiftool would run through the patched Popen
            ("lumen.astrodebrief.find_tool", {"return_value": None}),
            ("lumen.astro.subprocess.Popen", {"side_effect": lambda command, **kw: real_popen(
                [sys.executable, "-c", FAKE_SIRIL, self.scenario], **kw)}),
        ):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--library", str(self.library_dir), "astro", *args, "--json"])
        return code, json.loads(output.getvalue())

    def test_prepare_requires_confirm_flag_and_reports_safe_status(self):
        code, payload = self.run_cli("prepare", str(self.group["id"]))
        self.assertEqual(2, code)
        self.assertIn("confirmation", payload["error"])
        empty = self.root / "darks"
        empty.mkdir()
        photo_id = self.group["photos"][0]["id"]
        code, payload = self.run_cli("prepare", str(self.group["id"]), "--confirm", "--exclude", str(photo_id), "--darks", str(empty))
        self.assertEqual(0, code)
        self.assertEqual(("queued", 2, 1), (payload["status"], payload["lights"], payload["excluded_lights"]))
        self.assertTrue(any("darks" in warning for warning in payload["warnings"]))
        self.assertNotIn(str(self.root), json.dumps(payload))
        code, status = self.run_cli("status", str(payload["job_id"]))
        self.assertEqual((0, payload), (code, status))

    def test_prepare_passes_the_recipe_through(self):
        code, payload = self.run_cli("prepare", str(self.group["id"]), "--recipe", "untracked", "--confirm")
        self.assertEqual((0, "untracked"), (code, payload["recipe"]))
        script = Settings(library_dir=self.library_dir).output_dir / "astro" / str(payload["job_id"]) / "stack.ssf"
        self.assertIn("register light -2pass\nseqapplyreg light -framing=min\n", script.read_text())
        _, payload = self.run_cli("prepare", str(self.group["id"]), "--confirm")
        self.assertEqual("tracked", payload["recipe"])

    def test_prepare_takes_the_white_balance_and_foreground_flags(self):
        unread = "No white balance could be read"
        code, payload = self.run_cli("prepare", str(self.group["id"]), "--confirm")
        self.assertEqual((0, False), (code, payload["foreground"]))
        self.assertTrue(any(unread in warning for warning in payload["warnings"]))  # on by default; TIFFs have none
        code, payload = self.run_cli("prepare", str(self.group["id"]), "--confirm", "--no-white-balance", "--foreground")
        self.assertEqual((0, True), (code, payload["foreground"]))
        self.assertFalse(any(unread in warning for warning in payload["warnings"]))
        job_dir = Settings(library_dir=self.library_dir).output_dir / "astro" / str(payload["job_id"])
        self.assertTrue((job_dir / "blend.ssf").exists())

    def test_prepare_takes_the_brightness(self):
        code, payload = self.run_cli("prepare", str(self.group["id"]), "--confirm")
        self.assertEqual((0, "normal"), (code, payload["brightness"]))
        code, payload = self.run_cli("prepare", str(self.group["id"]), "--confirm", "--brightness", "darker")
        self.assertEqual((0, "darker"), (code, payload["brightness"]))
        script = Settings(library_dir=self.library_dir).output_dir / "astro" / str(payload["job_id"]) / "stack.ssf"
        self.assertIn("autostretch -linked -1.5 0.14\n", script.read_text())

    def test_run_waits_for_completion_and_status_reports_result(self):
        _, prepared = self.run_cli("prepare", str(self.group["id"]), "--confirm")
        code, finished = self.run_cli("run", str(prepared["job_id"]))
        self.assertEqual(0, code)
        self.assertEqual(("succeeded", 1.0, "2026-10-21_2200_ILCE-7CM2_28mm_f4_3x15s_ISO3200.tif"),
                         (finished["status"], finished["progress"], finished["result"]["name"]))
        self.assertNotIn(str(self.root), json.dumps(finished))
        code, again = self.run_cli("run", str(prepared["job_id"]))
        self.assertEqual(2, code)
        self.assertIn("error", again)

    def test_failed_run_exits_two_and_cancel_handles_queued_jobs(self):
        self.scenario = "nonzero"
        _, prepared = self.run_cli("prepare", str(self.group["id"]), "--confirm")
        code, finished = self.run_cli("run", str(prepared["job_id"]))
        self.assertEqual(2, code)
        self.assertEqual("failed", finished["status"])
        self.assertIn("exit code 3", finished["error"])
        _, queued = self.run_cli("prepare", str(self.group["id"]), "--confirm")
        code, cancelled = self.run_cli("cancel", str(queued["job_id"]))
        self.assertEqual((0, "cancelled"), (code, cancelled["status"]))
        code, missing = self.run_cli("cancel", "999")
        self.assertEqual(2, code)
        self.assertIn("error", missing)
        with patch("lumen.library.find_tool", return_value=None):
            code, payload = self.run_cli("prepare", str(self.group["id"]), "--confirm")
        self.assertEqual(2, code)
        self.assertIn("siril-cli", payload["error"])
