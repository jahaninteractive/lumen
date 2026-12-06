import dataclasses
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from lumen.astro import (
    SirilCapabilities, UnsupportedSirilVersion, blend_script, load_manifest, prepare_siril_job, probe_siril,
    read_white_balance, siril_script,
)
from lumen.pipelines import SirilPipeline

SIRIL = SirilCapabilities("/Apps/Siril.app/Contents/MacOS/siril-cli", (1, 4, 4))

FULL_SCRIPT = """requires 1.4.0 1.5.0
cd biases
convert bias -out=../process
cd ../process
stack bias rej w 3 3 -nonorm -out=../masters/bias_stacked
cd ..
cd flats
convert flat -out=../process
cd ../process
calibrate flat -bias=../masters/bias_stacked
stack pp_flat rej w 3 3 -norm=mul -out=../masters/pp_flat_stacked
cd ..
cd darks
convert dark -out=../process
cd ../process
stack dark rej w 3 3 -nonorm -out=../masters/dark_stacked
cd ..
cd lights
convert light -out=../process
cd ../process
calibrate light -dark=../masters/dark_stacked -flat=../masters/pp_flat_stacked -cc=dark -cfa -equalize_cfa -debayer
register pp_light
stack r_pp_light rej w 3 3 -norm=addscale -output_norm -rgb_equal -filter-wfwhm=3k -filter-round=3k -out=result
load result
mirrorx -bottomup
savetif ../result
autostretch -linked -1.5 0.20
satu 1 0
savejpg ../preview 90
cd ..
close
"""

LIGHTS_ONLY_SCRIPT = """requires 1.4.0 1.5.0
cd lights
convert light -debayer -out=../process
cd ../process
register light
stack r_light rej w 3 3 -norm=addscale -output_norm -rgb_equal -filter-wfwhm=3k -filter-round=3k -out=result
load result
mirrorx -bottomup
savetif ../result
autostretch -linked -1.5 0.20
satu 1 0
savejpg ../preview 90
cd ..
close
"""


class AstroPreparationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.outputs = self.root / "Lumen Library ✨" / "outputs"
        self.outputs.mkdir(parents=True)
        self.night = self.root / "Night sky ✨ 2026"
        self.night.mkdir()
        self.lights = [self.frame(self.night / f"frame 0{index} é.ARW", f"light {index}") for index in range(1, 5)]

    def frame(self, path: Path, content: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode())
        return path

    def calibration(self, name: str, count: int) -> Path:
        folder = self.root / f"{name} frames ü"
        for index in range(count):
            self.frame(folder / f"{name} {index}.ARW", f"{name} {index}")
        return folder

    def prepare(self, **overrides):
        options = {"output_root": self.outputs, "job_id": 7, "lights": self.lights, "siril": SIRIL}
        return prepare_siril_job(**(options | overrides))

    def test_dng_and_nef_lights_are_accepted(self):
        lights = [self.frame(self.night / "L1000001.dng", "leica"), self.frame(self.night / "DSC_0001.NEF", "nikon"),
                  self.frame(self.night / "IMG_0001.CR2", "canon"), self.frame(self.night / "IMG_0002.cr3", "canon r")]
        manifest = self.prepare(lights=lights)
        self.assertTrue(manifest.job_dir)

    def test_job_is_self_contained_under_managed_astro_directory(self):
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in self.lights]
        manifest = self.prepare()
        job = self.outputs / "astro" / "7"
        self.assertEqual(str(job), manifest.job_dir)
        self.assertEqual(
            [SIRIL.executable, "-d", str(job), "-i", str(job / "siril.config"), "-o", "-s", str(job / "stack.ssf")],
            list(manifest.command),
        )
        for path in job.rglob("*"):
            self.assertTrue(path.absolute().is_relative_to(job))
        self.assertTrue((job / "manifest.json").is_file())
        self.assertEqual("", (job / "siril.config").read_text())
        links = sorted((job / "lights").iterdir())
        self.assertEqual([f"light_0000{index}.arw" for index in range(1, 5)], [link.name for link in links])
        self.assertEqual(self.lights, [link.resolve() for link in links])
        self.assertEqual(before, [(path.read_bytes(), path.stat().st_mtime_ns) for path in self.lights])

    def test_manifest_records_source_fingerprints(self):
        manifest = self.prepare()
        for frame, source in zip(manifest.lights.frames, self.lights):
            self.assertEqual(str(source), frame.source)
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), frame.fingerprint)
            self.assertEqual(source.stat().st_size, frame.size)
            self.assertEqual(source.stat().st_mtime_ns, frame.mtime_ns)
            self.assertEqual("light", frame.kind)

    def test_unicode_and_space_paths_round_trip_and_never_enter_the_script(self):
        manifest = self.prepare(darks=self.calibration("dark", 2))
        job = Path(manifest.job_dir)
        raw = (job / "manifest.json").read_bytes()
        self.assertIn("Night sky ✨ 2026/frame 01 é.ARW".encode(), raw)
        self.assertEqual(manifest, load_manifest(job / "manifest.json", self.outputs))
        script = (job / "stack.ssf").read_bytes()
        script.decode("ascii")
        for forbidden in (b"Night", b"Library", b"frames", b"/"):
            if forbidden == b"/":
                self.assertFalse(any(line.startswith(b"/") or b" /" in line for line in script.splitlines()))
            else:
                self.assertNotIn(forbidden, script)

    def test_excluded_lights_are_recorded_but_not_linked(self):
        manifest = self.prepare(excluded=[self.lights[1]])
        self.assertEqual([str(path) for path in (self.lights[0], *self.lights[2:])], [frame.source for frame in manifest.lights.frames])
        self.assertEqual((str(self.lights[1]),), manifest.excluded_lights)
        self.assertEqual(3, len(list((Path(manifest.job_dir) / "lights").iterdir())))

    def test_invalid_light_selection_is_rejected_without_leaving_a_job(self):
        for options in (
            {"excluded": [self.root / "elsewhere.ARW"]},
            {"excluded": self.lights[1:]},
            {"lights": [self.lights[0], self.lights[0]]},
            {"lights": [self.night]},
            {"lights": [self.lights[0], self.root / "missing.ARW"]},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.prepare(**options)
            self.assertFalse((self.outputs / "astro" / "7").exists())

    def test_optional_calibration_folders_use_only_supported_frames_in_name_order(self):
        darks = self.calibration("dark", 2)
        (darks / ".DS_Store").write_bytes(b"finder")
        (darks / "notes.txt").write_text("log")
        (darks / "nested").mkdir()
        self.frame(darks / "nested" / "deep.ARW", "nested")
        manifest = self.prepare(darks=darks)
        self.assertEqual(str(darks), manifest.darks.folder)
        self.assertEqual([str(darks / "dark 0.ARW"), str(darks / "dark 1.ARW")], [frame.source for frame in manifest.darks.frames])
        self.assertEqual(["darks/dark_00001.arw", "darks/dark_00002.arw"], [frame.link for frame in manifest.darks.frames])
        self.assertIsNone(manifest.flats.folder)
        self.assertEqual((), manifest.flats.frames)
        script = (Path(manifest.job_dir) / "stack.ssf").read_text()
        self.assertIn("calibrate light -dark=../masters/dark_stacked -cc=dark -cfa -debayer\n", script)
        self.assertNotIn("flat", script)

    def test_missing_or_empty_calibration_warns_without_blocking(self):
        empty = self.root / "empty flats"
        empty.mkdir()
        manifest = self.prepare(flats=empty)
        self.assertEqual(
            (
                "No dark frames: thermal noise and hot pixels will not be subtracted.",
                f"Flat folder {empty.name} contains no supported frames.",
                "No flat frames: vignetting and dust shadows will not be corrected.",
                "No bias frames: read-noise offset will not be subtracted.",
            ),
            manifest.warnings,
        )
        self.assertEqual(LIGHTS_ONLY_SCRIPT, (Path(manifest.job_dir) / "stack.ssf").read_text())
        with self.assertRaises(ValueError):
            self.prepare(job_id=8, darks=self.root / "no such folder")

    def test_single_frame_calibration_is_skipped_with_a_warning(self):
        # Siril 1.4.4 builds no sequence from one converted frame, so its master stack would fail the run.
        darks = self.calibration("dark", 1)
        manifest = self.prepare(darks=darks, flats=self.calibration("flat", 2), biases=self.calibration("bias", 2))
        self.assertEqual(
            (f"Dark folder {darks.name} has only one frame; at least two are needed to build a master.",
             "No dark frames: thermal noise and hot pixels will not be subtracted."),
            manifest.warnings,
        )
        self.assertEqual((), manifest.darks.frames)
        self.assertEqual(str(darks), manifest.darks.folder)
        self.assertFalse((Path(manifest.job_dir) / "darks").exists())
        self.assertNotIn("dark", (Path(manifest.job_dir) / "stack.ssf").read_text())

    def test_trailing_lights_warn_and_excluded_lights_do_not(self):
        metrics = {self.lights[2]: {"trailing_warning": True}, self.lights[3]: {"trailing_warning": True}, self.lights[0]: {"trailing_warning": False}}
        manifest = self.prepare(excluded=[self.lights[3]], astro_metrics=metrics, darks=self.calibration("dark", 2),
                                flats=self.calibration("flat", 2), biases=self.calibration("bias", 2))
        self.assertEqual(("Light frame 03 é.ARW shows star trailing.",), manifest.warnings)

    def test_full_calibration_generates_the_validated_script(self):
        manifest = self.prepare(darks=self.calibration("dark", 3), flats=self.calibration("flat", 3), biases=self.calibration("bias", 3))
        self.assertEqual(FULL_SCRIPT, (Path(manifest.job_dir) / "stack.ssf").read_text())
        self.assertEqual(hashlib.sha256(FULL_SCRIPT.encode()).hexdigest(), manifest.script_sha256)

    def test_recipes_tracked_is_unchanged_and_untracked_uses_two_pass_min_framing(self):
        self.assertEqual(FULL_SCRIPT, siril_script(SIRIL, darks=True, flats=True, biases=True, recipe="tracked"))
        self.assertEqual(LIGHTS_ONLY_SCRIPT, siril_script(SIRIL, darks=False, flats=False, biases=False))
        untracked = siril_script(SIRIL, darks=False, flats=False, biases=False, recipe="untracked")
        self.assertEqual(LIGHTS_ONLY_SCRIPT.replace(
            "register light\n", "register light -2pass\nseqapplyreg light -framing=min\n"), untracked)
        self.assertIn("register pp_light -2pass\nseqapplyreg pp_light -framing=min\nstack r_pp_light ",
                      siril_script(SIRIL, darks=True, flats=True, biases=True, recipe="untracked"))
        with self.assertRaisesRegex(ValueError, "unknown recipe"):
            siril_script(SIRIL, darks=False, flats=False, biases=False, recipe="x")
        with self.assertRaisesRegex(ValueError, "unknown recipe"):
            self.prepare(recipe="x")
        self.assertFalse((self.outputs / "astro" / "7").exists())

    def test_manifest_records_recipe_and_older_manifests_load_as_tracked(self):
        manifest = self.prepare(recipe="untracked")
        job = Path(manifest.job_dir)
        self.assertEqual("untracked", manifest.recipe)
        self.assertIn("seqapplyreg light -framing=min\n", (job / "stack.ssf").read_text())
        payload = json.loads((job / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual("untracked", payload["recipe"])
        self.assertEqual(manifest, load_manifest(job / "manifest.json", self.outputs))
        (job / "manifest.json").chmod(0o644)
        (job / "manifest.json").write_text(json.dumps(payload | {"recipe": "fast"}), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_manifest(job / "manifest.json", self.outputs)
        older = self.prepare(job_id=8)
        self.assertEqual("tracked", older.recipe)
        path = Path(older.job_dir) / "manifest.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        del payload["recipe"]
        path.chmod(0o644)
        path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertEqual("tracked", load_manifest(path, self.outputs).recipe)

    def test_bias_without_darks_calibrates_lights_and_flats_without_bias_stack_plainly(self):
        script = siril_script(SIRIL, darks=False, flats=False, biases=True)
        self.assertIn("calibrate light -bias=../masters/bias_stacked -debayer\nregister pp_light\n", script)
        script = siril_script(SIRIL, darks=True, flats=False, biases=True)
        self.assertIn("calibrate light -dark=../masters/dark_stacked -cc=dark -cfa -debayer\n", script)
        self.assertIn("stack bias rej w 3 3 -nonorm -out=../masters/bias_stacked\n", script)
        script = siril_script(SIRIL, darks=True, flats=True, biases=False)
        self.assertIn("stack flat rej w 3 3 -norm=mul -out=../masters/pp_flat_stacked\n", script)
        self.assertIn("calibrate light -dark=../masters/dark_stacked -flat=../masters/pp_flat_stacked -cc=dark -cfa -equalize_cfa -debayer\n", script)
        script = siril_script(SIRIL, darks=False, flats=True, biases=False)
        self.assertIn("convert flat -out=../process\ncd ../process\nstack flat rej w 3 3 -norm=mul", script)
        self.assertIn("calibrate light -flat=../masters/pp_flat_stacked -equalize_cfa -debayer\n", script)

    def test_script_generation_is_version_gated(self):
        for version in ((1, 3, 6), (1, 5, 0), (2, 0, 0)):
            with self.subTest(version=version), self.assertRaises(UnsupportedSirilVersion):
                siril_script(SirilCapabilities(SIRIL.executable, version), darks=True, flats=True, biases=True)
        self.assertTrue(siril_script(SirilCapabilities(SIRIL.executable, (1, 4, 0)), darks=False, flats=False, biases=False).startswith("requires 1.4.0 1.5.0\n"))
        with self.assertRaises(UnsupportedSirilVersion):
            self.prepare(siril=SirilCapabilities(SIRIL.executable, (1, 2, 6)))
        self.assertFalse((self.outputs / "astro" / "7").exists())

    def test_metrics_for_missing_unselected_photos_do_not_block(self):
        metrics = {self.root / "deleted elsewhere.ARW": {"trailing_warning": True}, self.lights[0]: {"trailing_warning": True}}
        manifest = self.prepare(astro_metrics=metrics, darks=self.calibration("dark", 2), flats=self.calibration("flat", 2), biases=self.calibration("bias", 2))
        self.assertEqual(("Light frame 01 é.ARW shows star trailing.",), manifest.warnings)

    def test_excluded_lights_cannot_be_reused_as_calibration(self):
        folder = self.root / "mixed"
        folder.mkdir()
        lights = [self.frame(folder / f"frame {index}.ARW", f"mixed {index}") for index in range(3)]
        self.frame(folder / "other.ARW", "other")
        with self.assertRaises(ValueError):
            self.prepare(lights=[*self.lights[:2], *lights], excluded=lights, darks=folder)
        self.assertFalse((self.outputs / "astro" / "7").exists())

    def test_unsupported_light_types_are_rejected(self):
        for name in ("preview.jpg", "no suffix"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.prepare(lights=[*self.lights[:2], self.frame(self.night / name, "x")])

    def test_source_changing_while_fingerprinted_is_rejected(self):
        def touch_then_hash(path):
            path.write_bytes(path.read_bytes() + b"!")
            return "0" * 64
        with patch("lumen.astro.fingerprint_file", side_effect=touch_then_hash), self.assertRaisesRegex(ValueError, "changed"):
            self.prepare()
        self.assertFalse((self.outputs / "astro" / "7").exists())

    def test_failure_mid_preparation_removes_only_the_new_job(self):
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in self.lights]
        real_symlink = __import__("os").symlink
        calls = []
        def flaky(source, link):
            calls.append(link)
            if len(calls) == 3:
                raise OSError("disk full")
            real_symlink(source, link)
        with patch("lumen.astro.os.symlink", side_effect=flaky), self.assertRaises(OSError):
            self.prepare()
        self.assertFalse((self.outputs / "astro" / "7").exists())
        self.assertTrue((self.outputs / "astro").is_dir())
        self.assertEqual(before, [(path.read_bytes(), path.stat().st_mtime_ns) for path in self.lights])

    def test_load_manifest_rejects_tampered_jobs(self):
        manifest = self.prepare(darks=self.calibration("dark", 2))
        job = Path(manifest.job_dir)
        original = (job / "manifest.json").read_text(encoding="utf-8")
        payload = json.loads(original)
        tampered = {
            "script hash": lambda data: data | {"script_sha256": "0" * 64},
            "foreign job dir": lambda data: data | {"job_dir": str(self.root)},
            "escaping link": lambda data: data | {"lights": data["lights"] | {"frames": [data["lights"]["frames"][0] | {"link": "../../../evil.arw"}]}},
            "foreign command": lambda data: data | {"command": ["/bin/sh", "-c", "true"]},
            "duplicate link": lambda data: data | {"lights": data["lights"] | {"frames": [data["lights"]["frames"][0]] * 2}},
            "relative source": lambda data: data | {"lights": data["lights"] | {"frames": [data["lights"]["frames"][0] | {"source": "frame.ARW"}]}},
            "text size": lambda data: data | {"lights": data["lights"] | {"frames": [data["lights"]["frames"][0] | {"size": "7"}]}},
            "numeric source": lambda data: data | {"lights": data["lights"] | {"frames": [data["lights"]["frames"][0] | {"source": 7}]}},
            "numeric link": lambda data: data | {"lights": data["lights"] | {"frames": [data["lights"]["frames"][0] | {"link": 7}]}},
            "text job id": lambda data: data | {"job_id": "7"},
        }
        (job / "manifest.json").chmod(0o644)
        for name, change in tampered.items():
            with self.subTest(name=name):
                (job / "manifest.json").write_text(json.dumps(change(json.loads(original))), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_manifest(job / "manifest.json", self.outputs)
        (job / "manifest.json").write_text(original, encoding="utf-8")
        self.assertEqual(manifest, load_manifest(job / "manifest.json", self.outputs))
        (job / "stack.ssf").chmod(0o644)
        (job / "stack.ssf").write_text("requires 1.4.0 1.5.0\nshell rm -rf ~\n")
        with self.assertRaises(ValueError):
            load_manifest(job / "manifest.json", self.outputs)

    def test_load_manifest_requires_the_configured_library(self):
        manifest = self.prepare()
        other = self.root / "Other Library" / "outputs"
        with self.assertRaises(ValueError):
            load_manifest(Path(manifest.job_dir) / "manifest.json", other)
        copied = other / "astro" / "7"
        copied.parent.mkdir(parents=True)
        __import__("shutil").copytree(manifest.job_dir, copied, symlinks=True)
        with self.assertRaises(ValueError):
            load_manifest(copied / "manifest.json", self.outputs)

    def test_prepared_jobs_are_immutable(self):
        manifest = self.prepare()
        job = Path(manifest.job_dir)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            manifest.warnings = ()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            manifest.lights.frames[0].fingerprint = "0" * 64
        self.assertIsInstance(manifest.lights.frames, tuple)
        for name in ("manifest.json", "stack.ssf"):
            self.assertEqual(0, (job / name).stat().st_mode & 0o222)
        with self.assertRaises(FileExistsError):
            self.prepare()
        self.assertEqual(manifest, load_manifest(job / "manifest.json", self.outputs))

    def test_job_paths_cannot_escape_managed_outputs(self):
        for job_id in (0, -1, True, "7", 7.0):
            with self.subTest(job_id=job_id), self.assertRaises(ValueError):
                self.prepare(job_id=job_id)
        outside = self.root / "outside"
        outside.mkdir()
        (self.outputs / "astro").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual([], list(outside.iterdir()))

    def test_manifest_json_is_versioned_and_complete(self):
        manifest = self.prepare(darks=self.calibration("dark", 2))
        payload = json.loads((Path(manifest.job_dir) / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(1, payload["schema"])
        self.assertEqual(7, payload["job_id"])
        self.assertEqual({"executable": SIRIL.executable, "version": "1.4.4"}, payload["siril"])
        self.assertEqual(("stack.ssf", "siril.log", "result.tif"), (payload["script"], payload["log"], payload["result"]))
        self.assertEqual(["lights", "darks", "flats", "biases"], [key for key in payload if key in {"lights", "darks", "flats", "biases"}])

    def test_white_balance_is_read_from_the_first_selected_light_into_the_script(self):
        read = []
        manifest = self.prepare(excluded=[self.lights[0]], white_balance=True,
                                wb_reader=lambda path: read.append(path) or (2.0, 1.5, 512.0))
        self.assertEqual([self.lights[1]], read)
        self.assertEqual((2.0, 1.5, 512.0), manifest.white_balance)
        script = (Path(manifest.job_dir) / "stack.ssf").read_text()
        self.assertIn('pm "($sky_r$ - 0.0078126) * 2.0000 + 0.0078126"\n', script)
        self.assertIn('pm "($sky_b$ - 0.0078126) * 1.5000 + 0.0078126"\n', script)
        self.assertNotIn("No white balance", " ".join(manifest.warnings))

    def test_unreadable_white_balance_warns_and_leaves_colour_unbalanced(self):
        for foreground in (False, True):
            with self.subTest(foreground=foreground):
                manifest = self.prepare(job_id=7 + foreground, white_balance=True, foreground=foreground, wb_reader=lambda path: None)
                self.assertIsNone(manifest.white_balance)
                self.assertEqual(siril_script(SIRIL, darks=False, flats=False, biases=False, foreground=foreground),
                                 (Path(manifest.job_dir) / "stack.ssf").read_text())
                self.assertIn(f"No white balance could be read from {self.lights[0].name}; colour was left unbalanced.", manifest.warnings)

    def test_foreground_writes_a_hashed_read_only_blend_script(self):
        manifest = self.prepare(foreground=True)
        job = Path(manifest.job_dir)
        self.assertTrue(manifest.foreground)
        self.assertEqual(blend_script(SIRIL), (job / "blend.ssf").read_text())
        self.assertEqual(hashlib.sha256((job / "blend.ssf").read_bytes()).hexdigest(), manifest.blend_sha256)
        self.assertEqual(0, (job / "blend.ssf").stat().st_mode & 0o222)
        plain = self.prepare(job_id=8)
        self.assertFalse((Path(plain.job_dir) / "blend.ssf").exists())
        self.assertIsNone(plain.blend_sha256)
        self.assertFalse(plain.foreground)
        self.assertIsNone(plain.white_balance)

    def test_manifest_round_trips_colour_and_foreground_and_old_manifests_load(self):
        manifest = self.prepare(foreground=True, white_balance=True, wb_reader=lambda path: (2.0518, 2.0029, 512.0))
        job = Path(manifest.job_dir)
        path = job / "manifest.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([2.0518, 2.0029, 512.0], payload["white_balance"])
        self.assertEqual(manifest, load_manifest(path, self.outputs))
        self.assertEqual((2.0518, 2.0029, 512.0), load_manifest(path, self.outputs).white_balance)
        path.chmod(0o644)
        path.write_text(json.dumps(payload | {"blend_sha256": None}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "malformed"):
            load_manifest(path, self.outputs)
        path.write_text(json.dumps(payload), encoding="utf-8")
        (job / "blend.ssf").chmod(0o644)
        (job / "blend.ssf").write_text("requires 1.4.0 1.5.0\nshell rm -rf ~\n")
        with self.assertRaisesRegex(ValueError, "Siril script no longer matches its manifest"):
            load_manifest(path, self.outputs)
        older = self.prepare(job_id=8)
        path = Path(older.job_dir) / "manifest.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        for key in ("white_balance", "foreground", "blend_sha256", "brightness"):
            del payload[key]
        path.chmod(0o644)
        path.write_text(json.dumps(payload), encoding="utf-8")
        loaded = load_manifest(path, self.outputs)
        self.assertEqual((None, False, None, None), (loaded.white_balance, loaded.foreground, loaded.blend_sha256, loaded.brightness))
        path.write_text(json.dumps(payload | {"brightness": "dazzling"}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unknown brightness"):
            load_manifest(path, self.outputs)

    def test_brightness_is_written_into_the_scripts_and_the_manifest(self):
        manifest = self.prepare(foreground=True, brightness="darker")
        job = Path(manifest.job_dir)
        self.assertEqual("darker", manifest.brightness)
        self.assertEqual(manifest, load_manifest(job / "manifest.json", self.outputs))
        self.assertIn("autostretch -linked -1.5 0.14\n", (job / "blend.ssf").read_text())
        self.assertEqual("normal", self.prepare(job_id=8).brightness)
        with self.assertRaisesRegex(ValueError, "unknown brightness"):
            self.prepare(job_id=9, brightness="dazzling")


ENDING = "load sky\nmirrorx -bottomup\nsavetif ../result\nautostretch -linked -1.5 0.20\nsatu 1 0\nsavejpg ../preview 90\ncd ..\nclose\n"
PREVIEWS = ("load sky\nautostretch -linked\nsavejpg sky_preview 90\n"
            "load ground\nautostretch -linked\nsavejpg ground_preview 90\ncd ..\nclose\n")


class AstroColourForegroundScriptTests(unittest.TestCase):
    def test_brightness_sets_the_jpegs_stretch_target_only(self):
        for brightness, target in (("darker", "0.14"), ("normal", "0.20"), ("brighter", "0.25")):
            with self.subTest(brightness=brightness):
                stretch = f"savetif ../result\nautostretch -linked -1.5 {target}\nsatu 1 0\nsavejpg ../preview 90\n"
                self.assertIn(stretch, siril_script(SIRIL, darks=False, flats=False, biases=False, brightness=brightness))
                self.assertIn(stretch, siril_script(SIRIL, darks=False, flats=False, biases=False,
                                                    white_balance=(2, 2, 512), brightness=brightness))
                self.assertIn(stretch, blend_script(SIRIL, brightness=brightness))
                self.assertTrue(siril_script(SIRIL, darks=False, flats=False, biases=False, foreground=True,
                                             brightness=brightness).endswith(PREVIEWS))
        with self.assertRaisesRegex(ValueError, "unknown brightness"):
            siril_script(SIRIL, darks=False, flats=False, biases=False, brightness="dazzling")

    def test_white_balance_drops_equalising_and_balances_red_and_blue_above_black(self):
        script = siril_script(SIRIL, darks=False, flats=False, biases=False, white_balance=(2.0518, 2.0029, 512))
        self.assertNotIn("-rgb_equal", script)
        self.assertNotIn("-output_norm", script)
        self.assertIn("register light\nstack r_light rej w 3 3 -norm=addscale -filter-wfwhm=3k -filter-round=3k -out=sky_raw\n"
                      "load sky_raw\nsplit sky_r sky_g sky_b\n"
                      'pm "($sky_r$ - 0.0078126) * 2.0518 + 0.0078126"\nsave sky_r\n'
                      'pm "($sky_b$ - 0.0078126) * 2.0029 + 0.0078126"\nsave sky_b\n'
                      "rgbcomp sky_r sky_g sky_b -out=sky\n" + ENDING, script)
        self.assertTrue(script.endswith(ENDING))
        self.assertNotIn("ground", script)

    def test_white_balance_after_calibration_has_no_black_offset(self):
        for options in ({"darks": True, "biases": False}, {"darks": False, "biases": True}):
            with self.subTest(options=options):
                script = siril_script(SIRIL, flats=False, white_balance=(2.0518, 2.0029, 512), **options)
                self.assertIn('pm "($sky_r$ - 0.0000000) * 2.0518 + 0.0000000"\n', script)
        self.assertIn('pm "($sky_r$ - 0.0078126) * 2.0518 + 0.0078126"\n',
                      siril_script(SIRIL, darks=False, flats=True, biases=False, white_balance=(2.0518, 2.0029, 512)))

    def test_foreground_stacks_the_ground_before_registering_and_saves_two_previews(self):
        script = siril_script(SIRIL, darks=False, flats=False, biases=False, foreground=True)
        self.assertIn("cd ../process\nstack light rej w 3 3 -norm=addscale -rgb_equal -out=ground\nregister light\n"
                      "stack r_light rej w 3 3 -norm=addscale -rgb_equal -filter-wfwhm=3k -filter-round=3k -out=sky\n" + PREVIEWS, script)
        self.assertTrue(script.endswith(PREVIEWS))
        self.assertNotIn("savetif", script)
        self.assertNotIn("-output_norm", script)
        calibrated = siril_script(SIRIL, darks=True, flats=True, biases=True, foreground=True)
        self.assertIn("stack pp_light rej w 3 3 -norm=addscale -rgb_equal -out=ground\nregister pp_light\n", calibrated)

    def test_foreground_on_untracked_keeps_the_reference_framing(self):
        script = siril_script(SIRIL, darks=False, flats=False, biases=False, recipe="untracked", foreground=True)
        self.assertIn("-out=ground\nregister light -2pass\nseqapplyreg light -framing=current\nstack r_light ", script)
        self.assertNotIn("-framing=min", script)
        balanced = siril_script(SIRIL, darks=False, flats=False, biases=False, recipe="untracked", white_balance=(2, 2, 512))
        self.assertIn("seqapplyreg light -framing=min\n", balanced)

    def test_both_options_balance_sky_then_ground(self):
        script = siril_script(SIRIL, darks=False, flats=False, biases=False, white_balance=(2.0518, 2.0029, 512), foreground=True)
        self.assertIn("stack light rej w 3 3 -norm=addscale -out=ground_raw\nregister light\n", script)
        self.assertIn("-out=sky_raw\nload sky_raw\n", script)
        self.assertIn("rgbcomp sky_r sky_g sky_b -out=sky\nload ground_raw\nsplit ground_r ground_g ground_b\n"
                      'pm "($ground_r$ - 0.0078126) * 2.0518 + 0.0078126"\nsave ground_r\n'
                      'pm "($ground_b$ - 0.0078126) * 2.0029 + 0.0078126"\nsave ground_b\n'
                      "rgbcomp ground_r ground_g ground_b -out=ground\n" + PREVIEWS, script)
        self.assertNotIn("-rgb_equal", script)

    def test_blend_script_mixes_sky_and_ground_by_the_mask(self):
        self.assertEqual("""requires 1.4.0 1.5.0
cd process
load mask
save maskf
load sky
split sky_r sky_g sky_b
load ground
split ground_r ground_g ground_b
pm "$sky_r$ * $maskf$ + ($ground_r$ + med($sky_r$) - med($ground_r$)) * (1 - $maskf$)"
save blend_r
pm "$sky_g$ * $maskf$ + ($ground_g$ + med($sky_g$) - med($ground_g$)) * (1 - $maskf$)"
save blend_g
pm "$sky_b$ * $maskf$ + ($ground_b$ + med($sky_b$) - med($ground_b$)) * (1 - $maskf$)"
save blend_b
rgbcomp blend_r blend_g blend_b -out=result
load result
mirrorx -bottomup
savetif ../result
autostretch -linked -1.5 0.20
satu 1 0
savejpg ../preview 90
cd ..
close
""", blend_script(SIRIL))
        with self.assertRaises(UnsupportedSirilVersion):
            blend_script(SirilCapabilities(SIRIL.executable, (1, 5, 0)))

    def test_job_command_names_only_the_two_job_scripts(self):
        with tempfile.TemporaryDirectory() as directory:
            outputs = Path(directory).resolve()
            job = outputs / "astro" / "3"
            pipeline = SirilPipeline(SIRIL.executable, outputs)
            self.assertEqual(str(job / "blend.ssf"), pipeline.job_command(job, "blend.ssf")[-1])
            self.assertEqual(str(job / "stack.ssf"), pipeline.job_command(job)[-1])
            for name in ("other.ssf", "../stack.ssf", "process/blend.ssf"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    pipeline.job_command(job, name)


class ReadWhiteBalanceTests(unittest.TestCase):
    def read(self, tags=None, *, returncode=0, stdout=None, error=None):
        calls = []

        def runner(command, **kwargs):
            calls.append(command)
            if error:
                raise error
            return subprocess.CompletedProcess(command, returncode, json.dumps([{"SourceFile": "x"} | (tags or {})]) if stdout is None else stdout, "")

        with patch("lumen.astro.find_tool", return_value="/bin/exiftool"):
            result = read_white_balance(Path("/card/light 1.ARW"), runner=runner)
        self.assertEqual("/bin/exiftool", calls[0][0])
        self.assertEqual("/card/light 1.ARW", calls[0][-1])
        return result

    def assertBalance(self, expected, actual):
        self.assertEqual(3, len(actual))
        for want, got in zip(expected, actual):
            self.assertAlmostEqual(want, got, places=4)

    def test_makers_tags_give_multipliers_relative_to_green_and_black(self):
        self.assertBalance((2.0518, 2.0029, 512.0), self.read({"WB_RGGBLevels": "2101 1024 1024 2051", "BlackLevel": "512 512 512 512"}))
        self.assertBalance((1.8515625, 1.42578125, 1008.0), self.read({"WB_RBLevels": "1.8515625 1.42578125 1 1", "BlackLevel": "1008 1008 1008 1008"}))
        self.assertBalance((1 / 0.3164400494, 1 / 0.5079365079, 1023.0), self.read({"AsShotNeutral": "0.3164400494 1 0.5079365079", "BlackLevel": 1023}))
        self.assertBalance((2.0, 1.5, 2048.0), self.read({"WB_RGGBLevels": "2048 1024 1024 1536", "PerChannelBlackLevel": "2048 2048 2048 2048"}))

    def test_anything_unreadable_gives_none(self):
        for tags in ({}, {"BlackLevel": "512"}, {"WB_RGGBLevels": "2101 1024 1024 2051"},
                     {"WB_RGGBLevels": "2101 1024", "BlackLevel": "512"}, {"WB_RGGBLevels": "a b c d", "BlackLevel": "512"},
                     {"WB_RGGBLevels": "-2101 1024 1024 2051", "BlackLevel": "512"}, {"WB_RBLevels": "0 1.4 1 1", "BlackLevel": "512"},
                     {"AsShotNeutral": "0 1 0.5", "BlackLevel": "512"}, {"WB_RBLevels": "nan 1.4 1 1", "BlackLevel": "512"}):
            with self.subTest(tags=tags):
                self.assertIsNone(self.read(tags))
        self.assertIsNone(self.read({"WB_RGGBLevels": "2101 1024 1024 2051", "BlackLevel": "512"}, returncode=1))
        self.assertIsNone(self.read(stdout="not json"))
        self.assertIsNone(self.read(error=OSError("gone")))
        self.assertIsNone(self.read(error=subprocess.TimeoutExpired("exiftool", 30)))
        with patch("lumen.astro.find_tool", return_value=None):
            self.assertIsNone(read_white_balance(Path("/card/light.ARW"), runner=lambda *a, **k: self.fail("ran exiftool")))


class SirilProbeTests(unittest.TestCase):
    def test_probe_parses_macos_banner_with_argument_array(self):
        calls = []

        def runner(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "Siril is started as macOS application\nsiril 1.4.4\n", "")

        capabilities = probe_siril("/Apps/My Siril ✨/siril-cli", runner=runner)
        self.assertEqual([["/Apps/My Siril ✨/siril-cli", "--version"]], calls)
        self.assertEqual((1, 4, 4), capabilities.version)
        self.assertEqual("1.4.4", capabilities.version_text)
        self.assertTrue(capabilities.supported)

    def test_probe_rejects_unrecognized_or_failed_output(self):
        for completed in (
            subprocess.CompletedProcess([], 0, "Siril is started as macOS application\n", ""),
            subprocess.CompletedProcess([], 1, "siril 1.4.4\n", ""),
        ):
            with self.subTest(completed=completed), self.assertRaises(RuntimeError):
                probe_siril("siril-cli", runner=lambda command, **kwargs: completed)

    def test_doctor_reports_parsed_siril_version_and_support(self):
        from lumen.config import Settings
        from lumen.diagnostics import doctor_report
        from lumen.tools import ToolStatus

        def status(name, arguments):
            return ToolStatus(name, name == "siril-cli", "/Apps/siril-cli" if name == "siril-cli" else None,
                              "Siril is started as macOS application" if name == "siril-cli" else None)

        with tempfile.TemporaryDirectory() as directory, patch("lumen.diagnostics.tool_status", side_effect=status), patch(
            "lumen.diagnostics.probe_siril", return_value=SirilCapabilities("/Apps/siril-cli", (1, 4, 4))
        ), patch("lumen.diagnostics.get_server_status", side_effect=ValueError("offline")):
            report = doctor_report(Settings(library_dir=Path(directory)))
        self.assertEqual("1.4.4", report["tools"]["siril-cli"]["version"])
        self.assertTrue(report["tools"]["siril-cli"]["supported"])
        with tempfile.TemporaryDirectory() as directory, patch("lumen.diagnostics.tool_status", side_effect=status), patch(
            "lumen.diagnostics.probe_siril", side_effect=RuntimeError("no version")
        ), patch("lumen.diagnostics.get_server_status", side_effect=ValueError("offline")):
            report = doctor_report(Settings(library_dir=Path(directory)))
        self.assertFalse(report["tools"]["siril-cli"]["supported"])


class AstroMetadataTests(unittest.TestCase):
    def manifest(self, job: Path):
        from lumen.astro import AstroFrame, AstroFrameSet
        frames = tuple(AstroFrame("light", f"/card/{n}.ARW", f"lights/light_0000{n}.arw", "f", 1, 1) for n in (1, 2, 3))
        return SimpleNamespace(job_dir=str(job), lights=AstroFrameSet("light", None, frames))

    def test_copies_the_reference_frames_exif_onto_each_output(self):
        from lumen.astro import copy_metadata
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory)
            for name in ("result.tif", "preview.jpg"):
                (job / name).write_bytes(b"x")
            with patch("lumen.astro.find_tool", return_value="/bin/exiftool"):
                outcome = copy_metadata(self.manifest(job), [job / "result.tif", job / "preview.jpg", job / "missing.jpg"],
                                        runner=lambda command, **kwargs: calls.append(command) or SimpleNamespace(returncode=0, stderr=""))
        self.assertEqual("copied camera metadata from light_00001.arw to result.tif, preview.jpg", outcome)
        command = calls[0]
        self.assertEqual("/bin/exiftool", command[0])
        description = command.index("-ImageDescription=Siril stack of 3 lights; exposure tags are the reference frame's")
        self.assertLess(description, command.index("-TagsFromFile"), "Lumen's tags precede -TagsFromFile")
        self.assertEqual(str(job / "lights" / "light_00001.arw"), command[command.index("-TagsFromFile") + 1])
        for excluded in ("--ImageDescription", "--PreviewImage", "--ThumbnailImage", "--JpgFromRaw"):
            self.assertIn(excluded, command)
        self.assertEqual([str(job / "result.tif"), str(job / "preview.jpg")], command[-2:])

    def test_reports_rather_than_fails(self):
        from lumen.astro import copy_metadata
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory)
            (job / "result.tif").write_bytes(b"x")
            with patch("lumen.astro.find_tool", return_value=None):
                self.assertIn("exiftool not found", copy_metadata(self.manifest(job), [job / "result.tif"]))
            with patch("lumen.astro.find_tool", return_value="/bin/exiftool"):
                outcome = copy_metadata(self.manifest(job), [job / "result.tif"],
                                        runner=lambda command, **kwargs: SimpleNamespace(returncode=1, stderr="bad"))
            self.assertIn("could not copy camera metadata: bad", outcome)


class RestretchPreviewTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.job = Path(directory.name)
        (self.job / "siril.config").touch()
        (self.job / "stack_9x20s.tif").write_bytes(b"linear")
        Image.new("RGB", (8, 6), 20).save(self.job / "stack_9x20s.jpg")
        self.calls = []

    def siril(self, write=True, returncode=0):
        def run(command, **kwargs):
            self.calls.append((command, kwargs))
            if command[0] == SIRIL.executable:
                script = Path(command[command.index("-s") + 1]).read_text()
                self.scripts.append(script)
                if write:
                    stem = script.split("savejpg ")[1].split()[0]
                    Image.new("RGB", (8, 6), (90, 90, 90)).save(self.job / f"{stem}.jpg")
            return SimpleNamespace(returncode=returncode, stdout="", stderr="log: oops")
        self.scripts = []
        return run

    def restretch(self, runner, brightness="brighter"):
        from lumen.astro import restretch_preview
        restretch_preview(self.job, "stack_9x20s.tif", "stack_9x20s.jpg", brightness,
                          executable=SIRIL.executable, runner=runner)

    def test_stretches_the_tiff_into_the_jpeg_and_leaves_the_tiff(self):
        with patch("lumen.astro.find_tool", return_value=None):
            self.restretch(self.siril())
        [script] = self.scripts
        stem = script.split("savejpg ")[1].split()[0]
        self.assertEqual(f"requires 1.4.0 1.5.0\nload stack_9x20s.tif\nautostretch -linked -1.5 0.25\nsatu 1 0\n"
                         f"savejpg {stem} 90\nclose\n", script)
        command, kwargs = self.calls[0]
        self.assertEqual([SIRIL.executable, "-d", str(self.job), "-i", str(self.job / "siril.config"), "-o", "-s"], command[:7])
        self.assertEqual(120, kwargs["timeout"])
        self.assertEqual(b"linear", (self.job / "stack_9x20s.tif").read_bytes())
        with Image.open(self.job / "stack_9x20s.jpg") as image:
            self.assertGreater(image.convert("L").getpixel((0, 0)), 60)
        self.assertEqual({"siril.config", "stack_9x20s.tif", "stack_9x20s.jpg"}, {path.name for path in self.job.iterdir()})

    def test_copies_the_old_jpegs_metadata_onto_the_new_one(self):
        with patch("lumen.astro.find_tool", return_value="/bin/exiftool"):
            self.restretch(self.siril())
        command = next(command for command, _ in self.calls if command[0] == "/bin/exiftool")
        self.assertEqual(str(self.job / "stack_9x20s.jpg"), command[command.index("-TagsFromFile") + 1])
        self.assertTrue(command[-1].endswith(".jpg") and command[-1] != str(self.job / "stack_9x20s.jpg"))

    def test_a_failed_run_keeps_the_old_jpeg(self):
        before = (self.job / "stack_9x20s.jpg").read_bytes()
        for runner in (self.siril(returncode=1), self.siril(write=False)):
            with self.subTest(), patch("lumen.astro.find_tool", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "Siril could not re-stretch"):
                    self.restretch(runner)
                self.assertEqual(before, (self.job / "stack_9x20s.jpg").read_bytes())
                self.assertEqual({"siril.config", "stack_9x20s.tif", "stack_9x20s.jpg"}, {path.name for path in self.job.iterdir()})
        with self.assertRaisesRegex(ValueError, "unknown brightness"):
            self.restretch(self.siril(), brightness="dazzling")


if __name__ == "__main__":
    unittest.main()


FAKE_SIRIL = """
import sys, time
from pathlib import Path
from types import SimpleNamespace
from PIL import Image
scenario = sys.argv[1]
print("log: Welcome to siril 1.4.4 for macos (aarch64) - CLI", flush=True)
print("log: Running command: convert", flush=True)
cards = ["SIMPLE  =                    T", "EXPTIME =                  15.", "APERTURE=                   4.",
         "ISOSPEED=                3200.", "FOCALLEN=                  28.", "XPIXSZ  =     5.07000017166138",
         "INSTRUME= 'Sony ILCE-7CM2'", "END"]
Path("process").mkdir()
for index, _ in enumerate(sorted(Path("lights").iterdir()), 1):
    date = "DATE-OBS= '2026-10-21T20:00:0%d'" % index
    Path("process", "light_%05d.fit" % index).write_bytes("".join(card.ljust(80) for card in [date] + cards).ljust(2880).encode())
Path("process", "r_light_00001.fit").write_bytes(b"registered")
print("log: Running command: calibrate", flush=True)
print("log: Running command: register", flush=True)
if scenario == "hang":
    Image.new("I;16", (8, 6)).save("result.tif")
    time.sleep(60)
print("log: Running command: savetif", flush=True)
if scenario == "stacked_two":
    print("log: 2 images have been stacked", flush=True)
if scenario in ("success", "stacked_two", "bright"):
    Image.new("I;16", (8, 6)).save("result.tif")
    Image.new("RGB", (8, 6), (200, 200, 200) if scenario == "bright" else 0).save("preview.jpg")
elif scenario == "eight_bit":
    Image.new("RGB", (8, 6)).save("result.tif")
elif scenario == "nonzero":
    print("log: Error in line 5 ('stack'): invalid arguments.", flush=True)
    sys.exit(3)
print("log: Script execution finished successfully.", flush=True)
"""


class AstroJobTests(unittest.TestCase):
    def setUp(self):
        from PIL import Image
        from lumen.config import Settings
        from lumen.library import Library

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.night = self.root / "Night ✨"
        self.night.mkdir()
        for index in range(3):
            exif = Image.Exif()
            exif[34665] = {36867: f"2026:10:21 22:00:0{index}"}
            Image.new("RGB", (64, 48), (index, 0, 0)).save(self.night / f"light {index} é.tif", exif=exif.tobytes())
        self.lights = sorted(self.night.iterdir())
        self.settings = Settings(library_dir=self.root / "Lumen Library ✨")
        self.library = Library(self.settings)
        self.addCleanup(self.library.close)
        self.library.import_path(self.night)
        self.group = self.library.list_groups()[0]
        self.photo_ids = [photo["id"] for photo in self.group["photos"]]
        self.launches = []
        self.scenario = "success"
        self.real_popen = subprocess.Popen  # patching lumen.astro.subprocess.Popen patches the global name too
        patcher = patch("lumen.library.find_tool", return_value=SIRIL.executable)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("lumen.library.probe_siril", return_value=SIRIL)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("lumen.astro.subprocess.Popen", side_effect=self.fake_popen)
        patcher.start()
        self.addCleanup(patcher.stop)
        for target in ("lumen.astro.find_tool", "lumen.astrodebrief.find_tool"):
            patcher = patch(target, return_value=None)  # no exiftool: the stack still succeeds
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_popen(self, command, **kwargs):
        import sys
        if command[0] != SIRIL.executable:  # the stack's import reads its JPEG with exiftool
            return self.real_popen(command, **kwargs)
        self.launches.append(list(command))
        return self.real_popen([sys.executable, "-c", FAKE_SIRIL, self.scenario], **kwargs)

    def snapshot(self):
        return [(path.read_bytes(), path.stat().st_mtime_ns) for path in self.lights]

    def prepare(self, **overrides):
        options = {"confirmed": True}
        return self.library.prepare_astro_job(self.group["id"], **(options | overrides))

    def run_and_wait(self, job_id, **options):
        self.library.run_astro_job(job_id, **options)
        self.assertTrue(self.library.wait_for_job(job_id, timeout=10))
        return self.library.catalog.get_job(job_id)

    def test_prepare_creates_queued_job_whose_directory_matches_its_id(self):
        job = self.prepare(excluded_photo_ids=[self.photo_ids[2]])
        job_dir = self.settings.output_dir / "astro" / str(job.id)
        self.assertEqual(("astro", "queued", 0.0), (job.kind, job.status, job.progress))
        self.assertEqual(str(job_dir / "manifest.json"), job.manifest_path)
        self.assertEqual(str(job_dir / "siril.log"), job.log_path)
        manifest = load_manifest(job_dir / "manifest.json", self.settings.output_dir)
        self.assertEqual([str(path) for path in self.lights[:2]], [frame.source for frame in manifest.lights.frames])
        self.assertEqual((str(self.lights[2]),), manifest.excluded_lights)
        self.assertEqual([job.id], [item.id for item in self.library.catalog.list_jobs()])

    def test_prepare_requires_confirmation_and_valid_selection(self):
        for options in ({"confirmed": False}, {"excluded_photo_ids": [999]}, {"excluded_photo_ids": self.photo_ids[:2]}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.prepare(**options)
        with self.assertRaises(ValueError):
            self.library.prepare_astro_job(999, confirmed=True)
        self.assertEqual([], self.library.catalog.list_jobs())
        self.assertFalse((self.settings.output_dir / "astro").exists() and any((self.settings.output_dir / "astro").iterdir()))

    def test_cancel_during_preparation_leaves_no_prepared_job(self):
        from lumen import library as library_module

        def cancel_midway(**options):
            manifest = prepare_siril_job(**options)
            self.library.catalog.update_job(manifest.job_id, status="cancelled")
            return manifest

        with patch.object(library_module, "prepare_siril_job", side_effect=cancel_midway), self.assertRaisesRegex(ValueError, "cancelled during preparation"):
            self.prepare()
        jobs = self.library.catalog.list_jobs()
        self.assertEqual(["cancelled"], [job.status for job in jobs])
        self.assertEqual("pending", jobs[0].manifest_path)

    def test_prepare_passes_both_options_through_and_reports_them(self):
        from lumen import library as library_module

        def balanced(**options):
            return prepare_siril_job(**options, wb_reader=lambda path: (2.0, 1.5, 512.0))

        self.assertEqual((False, False), tuple(self.library.job_status(self.prepare().id)[key] for key in ("white_balance", "foreground")))
        with patch.object(library_module, "prepare_siril_job", side_effect=balanced):
            job = self.prepare(white_balance=True, foreground=True)
        status = self.library.job_status(job.id)
        self.assertEqual((True, True), (status["white_balance"], status["foreground"]))
        self.assertTrue((self.settings.output_dir / "astro" / str(job.id) / "blend.ssf").exists())
        unread = self.library.job_status(self.prepare(white_balance=True).id)  # no exiftool: nothing to balance with
        self.assertEqual((False, False), (unread["white_balance"], unread["foreground"]))
        self.assertTrue(any("No white balance could be read" in warning for warning in unread["warnings"]))

    def test_prepare_refuses_lights_changed_since_import(self):
        self.lights[0].write_bytes(self.lights[0].read_bytes() + b"!")
        with self.assertRaisesRegex(ValueError, "since import"):
            self.prepare()
        self.assertEqual([], self.library.catalog.list_jobs())

    def test_failed_preparation_leaves_no_job_row_or_directory(self):
        with patch("lumen.library.probe_siril", return_value=SirilCapabilities(SIRIL.executable, (1, 2, 6))):
            with self.assertRaises(UnsupportedSirilVersion):
                self.prepare()
        with patch("lumen.library.find_tool", return_value=None), self.assertRaisesRegex(RuntimeError, "siril-cli"):
            self.prepare()
        self.assertEqual([], self.library.catalog.list_jobs())
        self.assertFalse(any((self.settings.output_dir / "astro").glob("*")))

    def test_successful_run_streams_log_and_catalogs_tiff_with_provenance(self):
        before = self.snapshot()
        job = self.prepare(excluded_photo_ids=[self.photo_ids[2]])
        finished = self.run_and_wait(job.id)
        self.assertEqual(("succeeded", 1.0, None), (finished.status, finished.progress, finished.error))
        stem = "2026-10-21_2200_ILCE-7CM2_28mm_f4_2x15s_ISO3200"
        result = Path(job.manifest_path).parent / f"{stem}.tif"
        self.assertEqual(str(result), finished.result_path)
        self.assertEqual({f"{stem}.tif", f"{stem}.jpg"}, {path.name for path in result.parent.glob(f"{stem}.*")})
        self.assertFalse((result.parent / "result.tif").exists())
        self.assertEqual(1, len(self.launches))
        self.assertEqual(load_manifest(Path(job.manifest_path), self.settings.output_dir).command, tuple(self.launches[0]))
        log = Path(job.log_path).read_text(encoding="utf-8")
        self.assertIn("log: Running command: register", log)
        self.assertIn("Script execution finished successfully", log)
        artifacts = self.library.catalog.list_artifacts()
        self.assertEqual(1, len(artifacts))
        artifact = artifacts[0]
        self.assertEqual(("astro_tiff", None, str(result)), (artifact.kind, artifact.photo_id, artifact.path))
        self.assertEqual(hashlib.sha256(result.read_bytes()).hexdigest(), artifact.output_fingerprint)
        self.assertEqual(job.id, artifact.settings["job_id"])
        self.assertEqual(self.photo_ids[:2], artifact.settings["light_photo_ids"])
        self.assertEqual("1.4.4", artifact.settings["siril_version"])
        self.assertEqual(0, artifact.settings["exit_code"])
        self.assertEqual((16,), tuple(artifact.settings["bits_per_sample"]))
        self.assertEqual(f"{stem}.jpg", artifact.settings["preview"])
        self.assertEqual({"artifact_id": artifact.id, "name": f"{stem}.tif", "preview": f"{stem}.jpg",
                          "tiff_bytes": result.stat().st_size}, self.library.job_status(job.id)["result"])
        for photo_id in self.photo_ids[:2]:
            events = [event for event in self.library.catalog.events_for(photo_id) if event.kind == "astro_stacked"]
            self.assertEqual(1, len(events))
            self.assertEqual(artifact.id, events[0].details["artifact_id"])
            sidecar = json.loads(self.library.sidecars.paths(self.library.catalog.get_photo(photo_id))[0].read_text())
            self.assertIn("astro_stacked", [event["kind"] for event in sidecar["provenance"]])
        self.assertEqual([], [event for event in self.library.catalog.events_for(self.photo_ids[2]) if event.kind == "astro_stacked"])
        self.assertEqual(1, len([event for event in self.library.catalog.events_for(None) if event.kind == "astro_stacked"]))
        self.assertEqual(before, self.snapshot())

    def test_execute_job_writes_frames_and_removes_process(self):
        for scenario, status in (("success", "succeeded"), ("nonzero", "failed")):
            with self.subTest(scenario=scenario):
                self.scenario = scenario
                job = self.prepare()
                self.assertEqual(status, self.run_and_wait(job.id).status)
                job_dir = Path(job.manifest_path).parent
                self.assertFalse((job_dir / "process").exists())
                self.assertTrue((job_dir / "lights").is_dir())
                record = json.loads((job_dir / "frames.json").read_text(encoding="utf-8"))
                self.assertEqual([1, 2, 3], [frame["position"] for frame in record["frames"]])
                self.assertEqual(("light_00001.tif", 15.0, "Sony ILCE-7CM2"), tuple(
                    record["frames"][0][key] for key in ("name", "exposure", "instrument")))
                self.assertFalse(record["originals_online"])
                log = Path(job.log_path).read_text(encoding="utf-8")
                self.assertIn("lumen: wrote frames.json (3 frames", log)
                self.assertIn("lumen: removed Siril's process/ folder", log)

    def test_changed_or_missing_frames_block_launch(self):
        original = self.lights[1].read_bytes()
        for name, damage in (("changed", lambda path: path.write_bytes(original + b"!")), ("missing", lambda path: path.unlink())):
            with self.subTest(name=name):
                job = self.prepare()
                damage(self.lights[1])
                finished = self.run_and_wait(job.id)
                self.assertEqual("failed", finished.status)
                self.assertIn(name, finished.error)
                self.assertEqual([], self.launches)
                self.assertEqual([], self.library.catalog.list_artifacts())
                self.assertIn(name, Path(job.log_path).read_text(encoding="utf-8"))
                self.lights[1].write_bytes(original)

    def test_bookkeeping_failure_after_a_good_stack_leaves_no_artifact_or_events(self):
        job = self.prepare()
        with patch.object(self.library.sidecars, "write", side_effect=OSError("disk full")):
            finished = self.run_and_wait(job.id)
        self.assertEqual("failed", finished.status)
        self.assertIn("disk full", finished.error)
        self.assertIsNone(finished.result_path)
        job_dir = Path(job.manifest_path).parent  # the rename is undone, so the folder reads as a failed stack
        self.assertTrue((job_dir / "result.tif").is_file() and (job_dir / "preview.jpg").is_file())
        self.assertEqual([], [path.name for path in job_dir.glob("2026-*")])
        self.assertIn("lumen: put Siril's names back", Path(job.log_path).read_text(encoding="utf-8"))
        self.assertEqual([], self.library.catalog.list_artifacts())
        for photo_id in self.photo_ids:
            self.assertEqual([], [event for event in self.library.catalog.events_for(photo_id) if event.kind == "astro_stacked"])
            sidecar = json.loads(self.library.sidecars.paths(self.library.catalog.get_photo(photo_id))[0].read_text())
            self.assertNotIn("astro_stacked", [event["kind"] for event in sidecar["provenance"]])
        self.assertEqual([], [event for event in self.library.catalog.events_for(None) if event.kind == "astro_stacked"])

    def test_process_stays_when_frames_json_cannot_be_written(self):
        job = self.prepare()
        with patch("lumen.astro.write_frames_json", side_effect=OSError("disk full")):
            self.assertEqual("succeeded", self.run_and_wait(job.id).status)
        job_dir = Path(job.manifest_path).parent
        self.assertTrue((job_dir / "process" / "light_00001.fit").is_file())
        self.assertIn("could not write frames.json: disk full; kept process/", Path(job.log_path).read_text(encoding="utf-8"))

    def test_status_of_an_older_stack_finds_preview_on_disk(self):
        job = self.prepare()
        self.run_and_wait(job.id)
        [artifact] = self.library.catalog.list_artifacts()
        job_dir = Path(job.manifest_path).parent
        (job_dir / artifact.settings["preview"]).rename(job_dir / "preview.jpg")
        older = {key: value for key, value in artifact.settings.items() if key != "preview"}
        with patch.object(self.library.catalog, "list_artifacts", return_value=[dataclasses.replace(artifact, settings=older)]):
            self.assertEqual("preview.jpg", self.library.job_status(job.id)["result"]["preview"])
            (job_dir / "preview.jpg").unlink()
            self.assertNotIn("preview", self.library.job_status(job.id)["result"])

    def review_tagger(self, outcome):
        test = self

        class Tagger:
            model, role = "local-vision", "review"

            def review_stack(self, preview, debrief_text, timeout=240):
                test.assertTrue(preview.is_file())
                self.seen = (preview.name, debrief_text)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

        return Tagger()

    def review_events(self, kind):
        return [json.loads(row["details_json"]) for row in self.library.catalog.connection.execute(
            "SELECT details_json FROM provenance WHERE kind = ? ORDER BY id", (kind,))]

    def test_review_astro_stack_stores_and_reads_back(self):
        from lumen.omlx import StackReview
        job = self.prepare()
        self.run_and_wait(job.id)
        [artifact] = self.library.catalog.list_artifacts()
        self.assertIsNone(self.library.latest_astro_review(job.id))
        tagger = self.review_tagger(StackReview(["Cloud on the left."], '{"secret": 1}'))
        review = self.library.review_astro_stack(job.id, tagger, place="ship")
        self.assertEqual(["Cloud on the left."], review.notes)
        name, text = tagger.seen
        self.assertEqual(artifact.settings["preview"], name)
        rules = self.library.astro_debrief(job.id, "ship")
        for line in (*rules["happened"], *rules["try_now"], rules["next_time"]["settings"], *rules["next_time"]["reasons"]):
            self.assertIn(line, text)
        [event] = self.review_events("astro_reviewed")
        self.assertEqual({"job_id": job.id, "place": "ship", "notes": ["Cloud on the left."], "model": "local-vision",
                          "role": "review"}, event)
        self.assertEqual({"notes": ["Cloud on the left."]}, self.library.latest_astro_review(job.id))
        self.assertEqual({"notes": ["Cloud on the left."]}, self.library.astro_debrief(job.id, "city")["review"])
        self.assertIsNone(self.library.latest_astro_review(job.id + 1))

    def test_review_failure_leaves_debrief_intact(self):
        from lumen.omlx import StackReviewResponseError
        job = self.prepare()
        self.run_and_wait(job.id)
        before = self.library.astro_debrief(job.id, "ship")
        with self.assertRaises(StackReviewResponseError):
            self.library.review_astro_stack(job.id, self.review_tagger(StackReviewResponseError("bad", "nonsense")), place="ship")
        [event] = self.review_events("astro_review_failed")
        self.assertEqual({"job_id": job.id, "place": "ship", "model": "local-vision", "role": "review", "error": "bad",
                          "raw_response": "nonsense"}, event)
        self.assertEqual([], self.review_events("astro_reviewed"))
        self.assertEqual(before, self.library.astro_debrief(job.id, "ship"))
        self.assertIsNone(before["review"])

    def test_review_needs_a_preview(self):
        from lumen.omlx import StackReview
        job = self.prepare()
        self.run_and_wait(job.id)
        [artifact] = self.library.catalog.list_artifacts()
        (Path(artifact.path).parent / artifact.settings["preview"]).unlink()
        tagger = self.review_tagger(StackReview(["x"], "{}"))
        with self.assertRaisesRegex(ValueError, "this stack has no preview to look at"):
            self.library.review_astro_stack(job.id, tagger, place="ship")
        older = {key: value for key, value in artifact.settings.items() if key != "preview"}
        Image.new("RGB", (8, 6)).save(Path(artifact.path).parent / "preview.jpg")
        with patch.object(self.library.catalog, "list_artifacts", return_value=[dataclasses.replace(artifact, settings=older)]):
            self.library.review_astro_stack(job.id, tagger, place="ship")
        self.assertEqual("preview.jpg", tagger.seen[0])
        unrun = self.prepare()
        with self.assertRaises(ValueError):
            self.library.review_astro_stack(unrun.id, tagger, place="ship")

    def test_the_stem_counts_the_lights_siril_stacked(self):
        self.scenario = "stacked_two"
        job = self.prepare()
        self.assertEqual("succeeded", self.run_and_wait(job.id).status)
        [artifact] = self.library.catalog.list_artifacts()
        self.assertEqual("2026-10-21_2200_ILCE-7CM2_28mm_f4_2x15s_ISO3200.tif", Path(artifact.path).name)

    def test_a_taken_stem_keeps_siril_names(self):
        job = self.prepare()
        job_dir = Path(job.manifest_path).parent
        (job_dir / "2026-10-21_2200_ILCE-7CM2_28mm_f4_3x15s_ISO3200.tif").write_bytes(b"taken")
        finished = self.run_and_wait(job.id)
        self.assertEqual(("succeeded", str(job_dir / "result.tif")), (finished.status, finished.result_path))
        [artifact] = self.library.catalog.list_artifacts()
        self.assertEqual(("result.tif", "preview.jpg"), (Path(artifact.path).name, artifact.settings["preview"]))
        self.assertIn("lumen: kept Siril's names:", Path(job.log_path).read_text(encoding="utf-8"))

    def test_existing_outputs_block_launch(self):
        job = self.prepare()
        (Path(job.manifest_path).parent / "result.tif").write_bytes(b"stale")
        finished = self.run_and_wait(job.id)
        self.assertEqual("failed", finished.status)
        self.assertIn("already contains", finished.error)
        self.assertEqual([], self.launches)
        with self.assertRaisesRegex(ValueError, "no debrief until the stack has run"):
            self.library.astro_debrief(job.id, "ship")  # Siril never launched: the log holds only the refusal

    def test_timeout_fails_the_job_and_reaps_the_process(self):
        self.scenario = "hang"
        before = self.snapshot()
        job = self.prepare()
        finished = self.run_and_wait(job.id, timeout_seconds=0.5)
        self.assertEqual(before, self.snapshot())
        self.assertEqual("failed", finished.status)
        self.assertIn("timed out", finished.error)
        self.assertIsNone(finished.result_path)
        self.assertEqual([], self.library.catalog.list_artifacts())

    def test_nonzero_exit_fails_without_artifact(self):
        self.scenario = "nonzero"
        before = self.snapshot()
        job = self.prepare()
        finished = self.run_and_wait(job.id)
        self.assertEqual(before, self.snapshot())
        self.assertEqual("failed", finished.status)
        self.assertIn("exit code 3", finished.error)
        self.assertIn("invalid arguments", Path(job.log_path).read_text(encoding="utf-8"))
        self.assertEqual([], self.library.catalog.list_artifacts())

    def test_zero_exit_without_declared_tiff_or_with_wrong_depth_fails(self):
        for scenario, message in (("no_tiff", "did not produce"), ("eight_bit", "16-bit")):
            with self.subTest(scenario=scenario):
                self.scenario = scenario
                job = self.prepare()
                finished = self.run_and_wait(job.id)
                self.assertEqual("failed", finished.status)
                self.assertIn(message, finished.error)
                self.assertIsNone(finished.result_path)
        self.assertEqual([], self.library.catalog.list_artifacts())

    def test_cancellation_stops_only_the_owned_process_and_never_succeeds(self):
        import time
        self.scenario = "hang"
        job = self.prepare()
        self.library.run_astro_job(job.id)
        deadline = time.monotonic() + 10
        log_path = Path(job.log_path)
        while not log_path.exists() or "Running command: register" not in log_path.read_text(encoding="utf-8", errors="replace"):
            self.assertLess(time.monotonic(), deadline, "fake Siril never started")
            time.sleep(0.05)
        from lumen.library import Library
        with Library(self.settings) as other:  # Another Library in this process does not own the runner.
            with self.assertRaisesRegex(RuntimeError, "another job runner"):
                other.cancel_job(job.id)
        before = self.snapshot()
        self.assertTrue(self.library.cancel_job(job.id))
        self.assertTrue(self.library.wait_for_job(job.id, timeout=10))
        finished = self.library.catalog.get_job(job.id)
        self.assertEqual(("cancelled", None, None), (finished.status, finished.result_path, finished.error))
        self.assertEqual(before, self.snapshot())
        self.assertEqual([], self.library.catalog.list_artifacts())
        self.assertIn("Running command: register", Path(job.log_path).read_text(encoding="utf-8"))
        self.assertTrue(Path(job.manifest_path).is_file())
        with self.assertRaises(ValueError):
            self.library.run_astro_job(job.id)

    def test_queued_job_can_be_cancelled_without_starting_a_runner(self):
        import threading
        job = self.prepare()
        self.assertTrue(self.library.cancel_job(job.id))
        self.assertEqual("cancelled", self.library.catalog.get_job(job.id).status)
        self.assertNotIn("lumen-local-job-runner", [thread.name for thread in threading.enumerate()])
        self.assertTrue(self.library.cancel_job(job.id))
        with self.assertRaises(ValueError):
            self.library.cancel_job(job.id + 100)

    def stack(self, **options):
        job = self.prepare(**options)
        self.assertEqual("succeeded", self.run_and_wait(job.id).status)
        artifact = next(item for item in self.library.catalog.list_artifacts() if item.settings["job_id"] == job.id)
        return job, Path(artifact.path).parent / artifact.settings["preview"]

    def lights_group(self):
        return self.library.catalog.get_photo(self.photo_ids[0]).group_id

    def pick_id(self, group_id=None):
        group_id = self.lights_group() if group_id is None else group_id
        return next(group for group in self.library.list_groups() if group["id"] == group_id)["automatic_pick_id"]

    def test_new_stack_joins_its_lights_burst_as_the_manual_pick(self):
        lights_before = self.library.catalog.group_photo_ids(self.lights_group())
        triage_before = len(self.library.astro_triage(self.lights_group())["lights"])
        job, jpeg = self.stack()
        frame = self.library.catalog.photo_by_path(str(jpeg))
        self.assertIsNotNone(frame)
        self.assertEqual("JPG", frame.format)
        self.assertEqual(self.lights_group(), frame.group_id)
        self.assertEqual(sorted(lights_before + [frame.id]), sorted(self.library.catalog.group_photo_ids(frame.group_id)))
        self.assertTrue(frame.manual_pick)
        self.assertEqual(frame.id, self.pick_id())
        self.assertEqual([frame.id], self.library.keeper_ids())
        self.assertEqual([{"job_id": job.id}], [event.details for event in self.library.catalog.events_for(frame.id)
                                                if event.kind == "stack_catalogued"])
        self.assertEqual(triage_before, len(self.library.astro_triage(self.lights_group())["lights"]))
        self.assertTrue(jpeg.is_file() and jpeg.with_suffix(".tif").is_file())
        self.assertIsNone(self.library.catalog.photo_by_path(str(jpeg.with_suffix(".tif"))))

    def test_restack_of_same_lights_leaves_a_hand_pick_alone(self):
        self.stack()
        self.library.set_pick(self.photo_ids[1])
        self.scenario = "bright"
        _, jpeg = self.stack()
        frame = self.library.catalog.photo_by_path(str(jpeg))
        self.assertEqual(self.lights_group(), frame.group_id)
        self.assertEqual(self.photo_ids[1], self.pick_id())

    def test_restack_moves_an_own_burst_stack_into_the_lights_burst(self):
        from lumen.catalog import Catalog
        _, jpeg = self.stack()
        frame = self.library.catalog.photo_by_path(str(jpeg))
        self.library.catalog.set_merged_into([(frame.id, Catalog.SPLIT_KEY)])  # where stacks went before this change
        self.library.set_burst_gap(self.library.burst_gap_seconds)  # regroups
        self.library.set_pick(self.photo_ids[0])
        self.assertNotEqual(self.lights_group(), self.library.catalog.get_photo(frame.id).group_id)
        self.scenario = "bright"
        _, jpeg = self.stack()
        restacked = self.library.catalog.photo_by_path(str(jpeg))
        self.assertEqual((frame.id, self.lights_group()), (restacked.id, restacked.group_id))
        self.assertEqual(frame.id, self.pick_id())

    def test_stack_of_other_lights_in_the_burst_becomes_the_pick(self):
        first, _ = self.stack()
        second, _ = self.stack(excluded_photo_ids=[self.photo_ids[2]])
        older, newer = self.library.catalogue_stack(first.id), self.library.catalogue_stack(second.id)
        self.assertNotEqual(older, newer)
        self.assertEqual(self.lights_group(), self.library.catalog.get_photo(older).group_id)
        self.assertEqual(self.lights_group(), self.library.catalog.get_photo(newer).group_id)
        self.assertEqual(newer, self.pick_id())

    def test_stack_with_no_catalogued_light_keeps_a_burst_of_its_own(self):
        job = self.prepare()
        self.library.remove_group(self.group["id"])
        self.assertEqual("succeeded", self.run_and_wait(job.id).status)
        [artifact] = self.library.catalog.list_artifacts()
        frame = self.library.catalog.photo_by_path(str(Path(artifact.path).parent / artifact.settings["preview"]))
        self.assertEqual(frame.id, self.library.catalogue_stack(job.id))
        self.assertEqual([frame.id], [photo.id for photo in self.library.catalog.list_photos()])
        self.assertEqual("split", frame.merged_into)

    def test_prepare_astro_job_and_triage_skip_stack_frames(self):
        _, jpeg = self.stack()
        from lumen.library import fingerprint_file
        stack_id = self.library.catalog.photo_by_path(str(jpeg)).id
        self.assertNotIn(stack_id, [light["photo_id"] for light in self.library.astro_triage(self.lights_group())["lights"]])
        with patch("lumen.library.fingerprint_file", wraps=fingerprint_file) as fingerprints:
            job = self.prepare()
        self.assertNotIn(jpeg, [Path(call.args[0]) for call in fingerprints.call_args_list])
        manifest = load_manifest(Path(job.manifest_path), self.settings.output_dir)
        self.assertEqual([str(path) for path in self.lights], [frame.source for frame in manifest.lights.frames])
        with self.assertRaises(ValueError):  # a stack is not a light, so it cannot be left out as one
            self.prepare(excluded_photo_ids=[stack_id])

    def test_cull_plan_and_critique_never_offer_a_stack_frame(self):
        _, jpeg = self.stack()
        stack_id = self.library.catalog.photo_by_path(str(jpeg)).id
        group = self.library._group(self.lights_group())
        kept, chosen, _ = self.library._cull_plan(group, redo=True)
        self.assertEqual(stack_id, chosen["id"])  # the stack picked on catalogue stays the pick
        self.library.catalog.set_manual_pick(self.photo_ids[0], by_model=True)  # a model's pick is not a hand pick
        group = self.library._group(self.lights_group())
        kept, chosen, _ = self.library._cull_plan(group, redo=True)
        self.assertIsNone(chosen)
        self.assertNotIn(stack_id, [photo["id"] for photo in kept])
        self.assertEqual(set(self.photo_ids), self.library._cull_frames(group, redo=True))
        sent = []

        class Tagger:
            def critique_burst(self, frames):
                sent.extend(int(frame_id) for frame_id, _ in frames)
                raise RuntimeError("no model in tests")
        with self.assertRaises(RuntimeError):
            self.library.critique_burst(self.lights_group(), Tagger())
        self.assertEqual(sorted(self.photo_ids), sorted(sent))

    def test_catalogue_stack_is_idempotent(self):
        job, _ = self.stack()
        count = len(self.library.catalog.list_photos())
        first = self.library.catalogue_stack(job.id)
        self.assertEqual(first, self.library.catalogue_stack(job.id))
        self.assertEqual(count, len(self.library.catalog.list_photos()))

    def test_a_restack_of_the_same_lights_keeps_the_frame_and_its_tags(self):
        from datetime import datetime, timezone
        from lumen.domain import CropRect, PhotoEdit
        first, _ = self.stack()
        frame_id = self.library.catalogue_stack(first.id)
        self.library.catalog.save_tags(frame_id, {"subjects": ["milky way"]}, "fast-model")
        self.library.set_caption(frame_id, caption="The core over the lighthouse", alt_text=None)
        self.library.catalog.save_crop(PhotoEdit(
            photo_id=frame_id, candidate_id="crop-manual", rect=CropRect(0.1, 0.1, 0.5, 0.5), aspect="1:1",
            source_width=8, source_height=6, author="manual", rationale="tight", selected_at=datetime.now(timezone.utc)))
        tags = self.library.catalog.get_tags(frame_id)["data"]
        count = len(self.library.catalog.list_photos())
        self.scenario = "bright"  # the new stack's bytes differ, as a real restack's would
        second, jpeg = self.stack()
        self.assertEqual(frame_id, self.library.catalogue_stack(second.id))
        frame = self.library.catalog.get_photo(frame_id)
        self.assertEqual(str(jpeg), frame.path)
        self.assertEqual(tags, self.library.catalog.get_tags(frame_id)["data"])
        self.assertEqual("The core over the lighthouse", tags["caption"])
        self.assertEqual(count, len(self.library.catalog.list_photos()))
        self.assertIsNone(self.library.catalog.get_crop(frame_id))
        kinds = [event.kind for event in self.library.catalog.events_for(frame_id)]
        self.assertIn("crop_invalidated_source_replaced", kinds)
        self.assertEqual(2, kinds.count("stack_catalogued"))

    def test_the_stack_takes_a_typed_position_and_place_from_its_first_light(self):
        self.library.set_location(self.photo_ids[0], "-33.5, 151.25", scope="frame")
        self.library.set_place(self.photo_ids[0], "Smoky Cape", "Australia", scope="frame", remember=False)
        light = self.library.catalog.get_photo(self.photo_ids[0])
        _, jpeg = self.stack()
        frame = self.library.catalog.photo_by_path(str(jpeg))
        self.assertEqual((light.latitude, light.longitude, light.place, light.place_country),
                         (frame.latitude, frame.longitude, frame.place, frame.place_country))
        self.scenario = "bright"  # a restack re-reads the file, which has no fix; the typed one comes back
        _, jpeg = self.stack()
        restacked = self.library.catalog.photo_by_path(str(jpeg))
        self.assertEqual((frame.id, light.latitude, light.longitude, light.place),
                         (restacked.id, restacked.latitude, restacked.longitude, restacked.place))
        self.scenario = "success"
        from lumen import library as library_module
        real = library_module.read_metadata

        def fixed(path):
            return real(path) | ({"latitude": -30.0, "longitude": 153.0} if path.suffix == ".jpg" else {})
        with patch.object(library_module, "read_metadata", side_effect=fixed):
            _, jpeg = self.stack(excluded_photo_ids=[self.photo_ids[2]])
        frame = self.library.catalog.photo_by_path(str(jpeg))
        self.assertEqual((-30.0, 153.0), (frame.latitude, frame.longitude))

    def test_a_missing_jpeg_is_refused(self):
        with patch("lumen.library.Library.catalogue_stack"):  # the job's own call is not under test here
            job, jpeg = self.stack()
        jpeg.unlink()
        count = len(self.library.catalog.list_photos())
        with self.assertRaises(ValueError) as caught:
            self.library.catalogue_stack(job.id)
        self.assertEqual("this stack has no JPEG to open", str(caught.exception))
        self.assertEqual(count, len(self.library.catalog.list_photos()))
        for unknown in (job.id + 100, self.library.catalog.create_job(kind="export", manifest_path="/x/m.json", log_path="/x/l.log").id):
            with self.assertRaises(LookupError):
                self.library.catalogue_stack(unknown)

    def test_a_catalogue_failure_does_not_fail_the_stack(self):
        with patch("lumen.library.Library._import_one", side_effect=RuntimeError("disk full at /Volumes/Secret/x.jpg")):
            job, jpeg = self.stack()
        log = Path(job.log_path).read_text(encoding="utf-8")
        self.assertIn("lumen: could not add the stack to the catalog: disk full at <path>", log)
        self.assertNotIn("/Volumes/Secret", log)
        self.assertIsNone(self.library.catalog.photo_by_path(str(jpeg)))
        self.assertEqual(self.library.catalogue_stack(job.id), self.library.catalog.photo_by_path(str(jpeg)).id)

    def test_a_catalogue_cut_short_after_the_import_is_finished_on_the_next_call(self):
        with patch("lumen.library.Library._regroup_and_write_sidecars", side_effect=OSError("disk full")):
            job, jpeg = self.stack()
        self.assertIsNotNone(self.library.catalog.photo_by_path(str(jpeg)))
        frame_id = self.library.catalogue_stack(job.id)
        self.assertEqual(self.lights_group(), self.library.catalog.get_photo(frame_id).group_id)
        self.assertEqual(frame_id, self.pick_id())

    def test_removing_the_stack_frame_keeps_the_jpeg(self):
        _, jpeg = self.stack()
        frame = self.library.catalog.photo_by_path(str(jpeg))
        self.library.remove_group(frame.group_id)
        self.assertIsNone(self.library.catalog.photo_by_path(str(jpeg)))
        self.assertTrue(jpeg.is_file() and jpeg.with_suffix(".tif").is_file())

    def test_prepare_passes_the_brightness_through_and_reports_it(self):
        self.assertEqual("normal", self.library.job_status(self.prepare().id)["brightness"])
        job = self.prepare(brightness="brighter")
        self.assertEqual("brighter", self.library.job_status(job.id)["brightness"])
        self.assertIn("autostretch -linked -1.5 0.25\n", (Path(job.manifest_path).parent / "stack.ssf").read_text())

    def fake_restretch(self, calls):
        def run(job_dir, tiff, preview, brightness, *, executable, **kwargs):
            calls.append((Path(job_dir), tiff, preview, brightness, executable))
            Image.new("RGB", (8, 6), (90, 90, 90)).save(Path(job_dir) / preview)
        return run

    def test_restretch_replaces_the_jpeg_and_the_catalogued_frame_follows(self):
        from datetime import datetime, timezone
        from lumen.domain import CropRect, PhotoEdit
        job, jpeg = self.stack()
        tiff = jpeg.with_suffix(".tif")
        tiff_bytes = tiff.read_bytes()
        frame = self.library.catalog.photo_by_path(str(jpeg))
        self.library.catalog.save_tags(frame.id, {"subjects": ["milky way"]}, "fast-model")
        self.library.set_caption(frame.id, caption="The core over the lighthouse", alt_text=None)
        self.library.catalog.save_crop(PhotoEdit(
            photo_id=frame.id, candidate_id="crop-manual", rect=CropRect(0.1, 0.1, 0.5, 0.5), aspect="1:1",
            source_width=8, source_height=6, author="manual", rationale="tight", selected_at=datetime.now(timezone.utc)))
        tags = self.library.catalog.get_tags(frame.id)["data"]
        count = len(self.library.catalog.list_photos())
        calls = []
        with patch("lumen.library.restretch_preview", side_effect=self.fake_restretch(calls)):
            self.assertEqual({"brightness": "brighter", "photo_id": frame.id}, self.library.restretch_stack(job.id, "brighter"))
        self.assertEqual([(tiff.parent, tiff.name, jpeg.name, "brighter", SIRIL.executable)], calls)
        self.assertEqual(tiff_bytes, tiff.read_bytes())
        after = self.library.catalog.get_photo(frame.id)
        self.assertNotEqual(frame.fingerprint, after.fingerprint)
        self.assertEqual(tags, self.library.catalog.get_tags(frame.id)["data"])
        self.assertIsNone(self.library.catalog.get_crop(frame.id))
        self.assertEqual(count, len(self.library.catalog.list_photos()))
        self.assertEqual("brighter", self.library.job_status(job.id)["brightness"])
        self.assertEqual([{"job_id": job.id, "brightness": "brighter"}], [
            event.details for event in self.library.catalog.events_for(frame.id) if event.kind == "stack_restretched"])

    def test_restretch_of_an_uncatalogued_stack_changes_only_the_jpeg(self):
        with patch("lumen.library.Library.catalogue_stack"):
            job, jpeg = self.stack()
        with patch("lumen.library.restretch_preview", side_effect=self.fake_restretch([])):
            self.assertEqual({"brightness": "darker", "photo_id": None}, self.library.restretch_stack(job.id, "darker"))
        self.assertIsNone(self.library.catalog.photo_by_path(str(jpeg)))
        self.assertEqual("darker", self.library.job_status(job.id)["brightness"])

    def test_restretch_refusals(self):
        job, jpeg = self.stack()
        other = self.library.catalog.create_job(kind="export", manifest_path="/x/m.json", log_path="/x/l.log")
        for unknown in (job.id + 100, other.id):
            with self.assertRaisesRegex(LookupError, "astro job is unavailable"):
                self.library.restretch_stack(unknown, "normal")
        with self.assertRaisesRegex(ValueError, "brightness must be darker, normal or brighter"):
            self.library.restretch_stack(job.id, "dazzling")
        with self.assertRaisesRegex(ValueError, "only a finished stack"):
            self.library.restretch_stack(self.prepare().id, "normal")
        with patch("lumen.library.find_tool", return_value=None), self.assertRaisesRegex(ValueError, "siril-cli is not installed"):
            self.library.restretch_stack(job.id, "normal")
        with patch("lumen.library.restretch_preview", side_effect=RuntimeError("Siril could not re-stretch the stack: boom")):
            with self.assertRaisesRegex(ValueError, "Siril could not re-stretch the stack: boom"):
                self.library.restretch_stack(job.id, "normal")
        self.assertEqual("normal", self.library.job_status(job.id)["brightness"])
        jpeg.unlink()
        with self.assertRaisesRegex(ValueError, "this stack has no TIFF and JPEG to re-stretch"):
            self.library.restretch_stack(job.id, "normal")

    def tiff_removals(self):
        return [event.details for event in self.library.catalog.events_for(None) if event.kind == "stack_tiff_removed"]

    def test_remove_stack_tiff_deletes_only_the_tiff(self):
        before = self.snapshot()
        job, jpeg = self.stack()
        tiff = jpeg.with_suffix(".tif")
        size = tiff.stat().st_size
        frame = self.library.catalog.photo_by_path(str(jpeg))
        others = sorted(path for path in jpeg.parent.rglob("*") if path != tiff)
        self.assertEqual({"job_id": job.id, "removed_bytes": size}, self.library.remove_stack_tiff(job.id))
        self.assertFalse(tiff.exists())
        self.assertEqual(others, sorted(jpeg.parent.rglob("*")))
        self.assertEqual(before, self.snapshot())
        self.assertEqual(frame.id, self.library.catalog.photo_by_path(str(jpeg)).id)
        self.assertEqual(jpeg, self.library.astro_preview(job.id))
        self.assertEqual(frame.id, self.library.catalogue_stack(job.id))
        self.assertEqual("normal", self.library.job_status(job.id)["brightness"])
        self.assertEqual([{"job_id": job.id, "bytes": size}], self.tiff_removals())

    def test_remove_stack_tiff_twice_answers_zero(self):
        job, jpeg = self.stack()
        self.library.remove_stack_tiff(job.id)
        self.assertEqual({"job_id": job.id, "removed_bytes": 0}, self.library.remove_stack_tiff(job.id))
        self.assertEqual(1, len(self.tiff_removals()))
        self.scenario = "bright"
        other, jpeg = self.stack(excluded_photo_ids=[self.photo_ids[2]])
        jpeg.with_suffix(".tif").unlink()  # deleted in Finder
        self.assertEqual({"job_id": other.id, "removed_bytes": 0}, self.library.remove_stack_tiff(other.id))
        self.assertEqual(1, len(self.tiff_removals()))

    def test_remove_stack_tiff_refuses_a_running_job(self):
        job = self.prepare()
        with self.assertRaisesRegex(ValueError, "the stack is still running"):
            self.library.remove_stack_tiff(job.id)
        self.library.catalog.update_job(job.id, status="running")
        with self.assertRaisesRegex(ValueError, "the stack is still running"):
            self.library.remove_stack_tiff(job.id)
        other = self.library.catalog.create_job(kind="export", manifest_path="/x/m.json", log_path="/x/l.log")
        for unknown in (job.id + 100, other.id):
            with self.assertRaisesRegex(LookupError, "astro job is unavailable"):
                self.library.remove_stack_tiff(unknown)

    def test_remove_stack_tiff_leaves_a_tiff_outside_the_output_folder(self):
        job, jpeg = self.stack()
        outside = self.root / "elsewhere.tif"
        outside.write_bytes(b"not ours")
        self.library.catalog.connection.execute("UPDATE artifacts SET path = ? WHERE kind = 'astro_tiff'", (str(outside),))
        self.library.catalog.connection.commit()
        with self.assertRaises(ValueError):
            self.library.remove_stack_tiff(job.id)
        self.assertTrue(outside.is_file())

    def test_job_status_reports_tiff_bytes_then_none(self):
        job, jpeg = self.stack()
        size = jpeg.with_suffix(".tif").stat().st_size
        result = self.library.job_status(job.id)["result"]
        self.assertEqual((jpeg.with_suffix(".tif").name, size, jpeg.name), (result["name"], result["tiff_bytes"], result["preview"]))
        self.library.remove_stack_tiff(job.id)
        result = self.library.job_status(job.id)["result"]
        self.assertEqual((None, None, jpeg.name), (result["name"], result["tiff_bytes"], result["preview"]))
        self.assertIn("artifact_id", result)

    def test_restretch_after_removal_is_refused(self):
        job, _ = self.stack()
        self.library.remove_stack_tiff(job.id)
        with self.assertRaisesRegex(ValueError, "this stack has no TIFF and JPEG to re-stretch"):
            self.library.restretch_stack(job.id, "brighter")

    def test_run_rejects_non_astro_or_tampered_jobs(self):
        job = self.prepare()
        (Path(job.manifest_path).parent / "stack.ssf").chmod(0o644)
        (Path(job.manifest_path).parent / "stack.ssf").write_text("requires 1.4.0 1.5.0\nclose\n")
        with self.assertRaises(ValueError):
            self.library.run_astro_job(job.id)
        self.assertEqual("queued", self.library.catalog.get_job(job.id).status)
        other = self.library.catalog.create_job(kind="export", manifest_path="/x/m.json", log_path="/x/l.log")
        with self.assertRaises(ValueError):
            self.library.run_astro_job(other.id)
        self.assertEqual([], self.launches)


class StageProgressTests(unittest.TestCase):
    def test_coarse_stages_are_monotonic_and_ignore_noise(self):
        from lumen.astro import stage_progress
        self.assertIsNone(stage_progress("log: Reading FITS: file light_00001.fit"))
        self.assertIsNone(stage_progress("progress: Rejection stacking in progress..., 0.00%"))
        stages = [stage_progress(f"log: Running command: {command}") for command in ("cd", "convert", "calibrate", "register", "stack", "savetif")]
        self.assertEqual([None, None, 0.3, 0.5, None, 0.9], stages)


class ExecuteJobCancellationTests(unittest.TestCase):
    def test_cancellation_after_a_clean_exit_still_records_no_result(self):
        import sys
        from lumen.astro import execute_job

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            night = root / "night"
            night.mkdir()
            lights = [(night / f"l{index}.tif", (night / f"l{index}.tif").write_bytes(b"light"))[0] for index in range(2)]
            outputs = root / "outputs"
            outputs.mkdir()
            manifest = prepare_siril_job(output_root=outputs, job_id=3, lights=lights, siril=SIRIL)
            real_popen = subprocess.Popen

            class Context:
                # Cancellation arrives while the process is still running, but the process then exits 0 with a result.
                cancelled = False

                def wait_for_cancel(self, timeout):
                    self.cancelled = True
                    return True

                def update_progress(self, progress):
                    pass

                def register_process(self, process):
                    pass

                def clear_process(self, process):
                    pass

            def popen(command, **kwargs):
                return real_popen([sys.executable, "-c", FAKE_SIRIL, "success"], **kwargs)

            with patch("lumen.astrodebrief.find_tool", return_value=None):
                execution = execute_job(Context(), manifest, output_root=outputs, popen=popen)
            self.assertIsNone(execution)
            self.assertTrue((Path(manifest.job_dir) / "result.tif").is_file())
            self.assertFalse((Path(manifest.job_dir) / "process").exists(), "Siril stopped, so its intermediates go")
            self.assertTrue((Path(manifest.job_dir) / "frames.json").is_file())
            self.assertIn("cancelled by the photographer", (Path(manifest.job_dir) / "siril.log").read_text())


def starry_scene(directory, *, sky_to=0.6, tower=True, patch=False, pole=False, smeared=False):
    """Writes sky_preview.jpg and ground_preview.jpg: jittered stars over the top, darker ground below."""
    import random
    from PIL import ImageDraw
    width, height = 1760, 1176
    rng = random.Random(7)
    sky = Image.new("L", (width, height), 60)
    draw = ImageDraw.Draw(sky)
    for y in range(0, int(height * sky_to), 16):
        for x in range(0, width, 16):
            if not (patch and x < 320 and y < 240):  # a star-free patch in the top-left corner
                px, py = x + rng.randrange(-4, 5), y + rng.randrange(-4, 5)
                draw.rectangle((px, py, px + 2, py + 2), fill=255)
    if sky_to < 1:
        draw.rectangle((0, int(height * sky_to), width, height), fill=25)
    if tower and not smeared:  # 60 px wide, from the ground up to 30% of the height
        draw.rectangle((800, int(height * 0.3), 859, height), fill=35)
    ground = sky.copy()
    if smeared:  # The sky moved further than the tower is wide: stars cross it in the aligned stack, and only the
        # unaligned stack holds its outline, 240 px wide, a little darker than a wall the sky's own brightness.
        top = int(height * 0.3)
        ImageDraw.Draw(ground).rectangle((800, top, 1039, height), fill=50)
        ImageDraw.Draw(ground).rectangle((840, top + 40, 999, height), fill=60)
    if pole:  # 4 px wide, 48 px above the ground; the aligned stack smears it away
        ImageDraw.Draw(ground).rectangle((1300, int(height * sky_to) - 48, 1303, height), fill=5)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    sky.save(directory / "sky_preview.jpg", quality=90)
    ground.save(directory / "ground_preview.jpg", quality=90)
    return directory / "sky_preview.jpg", directory / "ground_preview.jpg"


class ForegroundMaskTests(unittest.TestCase):
    def mask(self, **scene):
        from lumen.astro import foreground_mask
        with tempfile.TemporaryDirectory() as directory:
            return foreground_mask(*starry_scene(directory, **scene))

    def test_sky_is_white_and_ground_and_tower_black(self):
        mask = self.mask()
        self.assertEqual(("L", (1760, 1176)), (mask.mode, mask.size))
        self.assertEqual((255, 0, 0, 255, 255), tuple(mask.getpixel(point) for point in (
            (400, 150), (400, 1100), (830, 450), (680, 450), (980, 450))))  # sky, ground, tower, a tower-width either side

    def test_a_tower_the_stars_crossed_is_found_by_its_outline_in_the_ground_stack(self):
        mask = self.mask(smeared=True)
        self.assertEqual((0, 0, 255, 255, 255), tuple(mask.getpixel(point) for point in (
            (920, 700), (920, 400), (920, 200), (500, 450), (1340, 450))))  # wall, top of the wall, sky above and beside

    def test_a_star_free_corner_not_touching_the_bottom_stays_sky(self):
        self.assertEqual(255, self.mask(patch=True).getpixel((100, 100)))

    def test_stars_over_the_whole_frame_mean_no_ground(self):
        self.assertIsNone(self.mask(sky_to=1.0, tower=False))

    def test_a_thin_dark_pole_in_the_ground_preview_joins_the_ground(self):
        point = (1301, int(1176 * 0.6) - 30)
        self.assertLess(self.mask(pole=True).getpixel(point), 128)
        self.assertGreaterEqual(self.mask().getpixel(point), 128)


class ForegroundExecuteJobTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        (root / "night").mkdir()
        lights = [root / "night" / f"l{index}.tif" for index in range(2)]
        for light in lights:
            light.write_bytes(b"light")
        self.outputs = root / "outputs"
        self.outputs.mkdir()
        self.manifest = prepare_siril_job(output_root=self.outputs, job_id=4, lights=lights, siril=SIRIL, foreground=True)
        self.job = Path(self.manifest.job_dir)
        self.launches, self.masks, self.scene, self.first_exit = [], [], {}, 0
        patcher = patch("lumen.astrodebrief.find_tool", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def popen(self, command, **kwargs):
        import sys
        self.launches.append(Path(command[-1]).name)
        process = self.job / "process"
        if len(self.launches) == 1:
            starry_scene(process, **self.scene)
            code = self.first_exit
        else:
            mask = process / "mask.tif"
            if mask.is_file():
                with Image.open(mask) as image:
                    self.masks.append((image.mode, image.getextrema()))
            Image.new("I;16", (8, 6)).save(self.job / "result.tif")
            Image.new("RGB", (8, 6)).save(self.job / "preview.jpg")
            code = 0
        return subprocess.Popen([sys.executable, "-c", f"print('log: Running command: savetif'); raise SystemExit({code})"], **kwargs)

    def execute(self, cancel=False):
        from lumen.astro import execute_job

        class Context:
            cancelled = False

            def wait_for_cancel(self, timeout):
                self.cancelled = cancel
                return cancel

            def update_progress(self, progress):
                pass

            def register_process(self, process):
                pass

            def clear_process(self, process):
                pass

        return execute_job(Context(), self.manifest, output_root=self.outputs, popen=self.popen)

    def log(self):
        return (self.job / "siril.log").read_text(encoding="utf-8")

    def test_stacks_then_masks_then_blends(self):
        execution = self.execute()
        self.assertEqual(["stack.ssf", "blend.ssf"], self.launches)
        self.assertEqual(self.job / "result.tif", execution.result)
        self.assertEqual("L", self.masks[0][0])
        self.assertEqual((0, 255), self.masks[0][1])
        self.assertIn("lumen: foreground mask: ground covers ", self.log())
        self.assertFalse((self.job / "process").exists())

    def test_sky_only_previews_blend_with_an_all_white_mask(self):
        self.scene = {"sky_to": 1.0, "tower": False}
        self.assertIsNotNone(self.execute())
        self.assertEqual(["stack.ssf", "blend.ssf"], self.launches)
        self.assertEqual([("L", (255, 255))], self.masks)
        self.assertIn("lumen: No ground was found; the stack was left as it was.", self.log())

    def test_a_failed_first_pass_never_blends(self):
        self.first_exit = 1
        with self.assertRaisesRegex(RuntimeError, r"^Siril failed with exit code 1; see siril.log$"):
            self.execute()
        self.assertEqual(["stack.ssf"], self.launches)
        self.assertFalse((self.job / "process").exists())

    def test_cancel_in_the_first_pass_never_blends(self):
        self.assertIsNone(self.execute(cancel=True))
        self.assertEqual(["stack.ssf"], self.launches)

    def test_missing_previews_fail(self):
        def popen(command, **kwargs):
            import sys
            self.launches.append(Path(command[-1]).name)
            (self.job / "process").mkdir(exist_ok=True)
            return subprocess.Popen([sys.executable, "-c", "pass"], **kwargs)

        self.popen = popen
        with self.assertRaisesRegex(RuntimeError, "did not produce the foreground previews"):
            self.execute()
        self.assertEqual(["stack.ssf"], self.launches)
