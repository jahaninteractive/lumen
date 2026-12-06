import contextlib
import io
import json
import os
import socket
import struct
import subprocess
from io import BytesIO
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from html.parser import HTMLParser
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageCms

from lumen import omlx, preferences
from lumen.config import Settings
from lumen.domain import DEVELOP_FLAGS, DEVELOP_RANGES, DevelopSettings
from lumen.library import Library
from lumen.omlx import DevelopAdvice
from lumen.previews import PreviewError
from lumen.rawdevelop import DevelopRender
from lumen.omlx import CompositionReview, OmlxError
from lumen.pipelines import DarktablePipeline
from lumen.web import _refresh_models_quietly, make_server

try:
    from tests.test_astro import FAKE_SIRIL, SIRIL
    from tests.test_catalog import seed_filter_photos
    from tests.test_previews import write_fake_darktable
except ModuleNotFoundError:  # discovered with -s tests
    from test_astro import FAKE_SIRIL, SIRIL
    from test_catalog import seed_filter_photos
    from test_previews import write_fake_darktable


REVIEW_LOADED = {"version": None, "default_model": None, "loaded_models": ["Qwen3.8-27B-4bit"]}


class LandmarkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []
        self.labels = 0
        self.nodes = []
        self.stack = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        if tag == "label":
            self.labels += 1
        node = {"tag": tag, "attrs": dict(attrs), "parents": list(self.stack), "text": ""}
        self.nodes.append(node)
        if tag not in {"input", "img", "meta", "link", "br", "hr"}:
            self.stack.append(node)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index]["tag"] == tag:
                self.stack = self.stack[:index]
                break

    def handle_data(self, data):
        for node in self.stack:
            node["text"] += data


class WebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ)  # the shell's saved-setting variables would fix those settings; restored on cleanup
        env.start()
        self.addCleanup(env.stop)
        for variable in filter(None, preferences.SAVED.values()):
            os.environ.pop(variable, None)
        keys = patch("lumen.web.keychain")  # no test reaches the real Keychain
        self.keychain = keys.start()
        self.addCleanup(keys.stop)
        self.keychain.get_key.return_value = None
        library_keys = patch("lumen.library.keychain", self.keychain)  # the same fake behind Library.tagger_for
        library_keys.start()
        self.addCleanup(library_keys.stop)
        omlx.reset_models()
        self.addCleanup(omlx.reset_models)
        omlx.reset_usage()
        self.addCleanup(omlx.reset_usage)
        settings = Settings(library_dir=self.root / "library", map_dir=self.root / "map")
        source = self.root / "photo.jpg"
        Image.new("RGB", (120, 90), (80, 100, 120)).save(source)
        with Library(settings) as library:
            library.import_path(source)
        self.server = make_server(settings, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def test_a_cancelled_request_does_not_print_a_stack_trace(self):
        """Moving a slider aborts the render in flight, which leaves a dead socket mid-reply.

        That is routine, not a fault. It used to reach socketserver as an unhandled
        BrokenPipeError and print two stack traces per cancelled render, which buried real
        errors in the log.
        """
        captured = io.StringIO()
        with contextlib.redirect_stderr(captured):
            client = socket.create_connection(("127.0.0.1", self.server.server_port), timeout=3)
            # app.js is far larger than the socket buffer, so closing without reading a byte
            # guarantees the server's write fails rather than racing it.
            client.sendall(b"GET /app.js HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            # SO_LINGER with a zero timeout makes close() send RST rather than FIN, so the
            # server's write fails outright instead of filling a buffer nobody drains.
            client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            client.close()
            # The next request proves the server survived, and gives the failing thread time
            # to have printed anything it was going to print.
            self.assertEqual(200, self.get_json("/api/status")[0])
        self.assertNotIn("Traceback", captured.getvalue())
        self.assertNotIn("BrokenPipe", captured.getvalue())

    def post_json(self, path, payload, headers=None, raw=None):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode() if raw is None else raw,
            headers={"Content-Type": "application/json", **(headers or {})},
            method="POST",
        )
        try:
            response = urllib.request.urlopen(request, timeout=3)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            self.assertIn("application/json", response.headers.get("Content-Type", ""), f"{path} must return JSON (HTTP {response.code})")
            return response.code, json.load(response)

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

    def get_json(self, path, headers=None):
        try:
            response = urllib.request.urlopen(urllib.request.Request(self.base + path, headers=headers or {}), timeout=3)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            self.assertIn("application/json", response.headers.get("Content-Type", ""))
            return response.code, json.load(response)

    def wait_job(self, job_id, timeout=10):
        import time
        deadline = time.monotonic() + timeout
        while True:
            code, payload = self.get_json(f"/api/jobs/{job_id}")
            self.assertEqual(200, code, payload)
            if payload["status"] not in ("queued", "running"):
                return payload
            self.assertLess(time.monotonic(), deadline, f"job stayed {payload['status']}")
            time.sleep(0.05)

    MAP_GPX = ('<?xml version="1.0" encoding="UTF-8"?>\n<gpx xmlns="http://www.topografix.com/GPX/1/1" version="1.1"><trk><name>Walk</name>'
               '<trkseg><trkpt lat="-33.0" lon="18.0"><time>2026-10-22T06:00:00Z</time></trkpt>'
               '<trkpt lat="-33.1" lon="18.2"><time>2026-10-22T06:00:10Z</time></trkpt></trkseg></trk></gpx>')

    def delete_json(self, path, headers=None):
        try:
            response = urllib.request.urlopen(urllib.request.Request(self.base + path, headers=headers or {}, method="DELETE"), timeout=3)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            body = response.read()
            return response.code, json.loads(body) if "application/json" in response.headers.get("Content-Type", "") else None

    def write_base_map(self):
        folder = self.root / "map"
        folder.mkdir(exist_ok=True)
        line = lambda coords: {"type": "Feature", "properties": {"kind": "coastline"}, "geometry": {"type": "LineString", "coordinates": coords}}
        (folder / "coast.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": [
            line([[18.0, -34.0], [18.5, -33.5]]), line([[150.0, 10.0], [151.0, 11.0]])]}))

    def test_map_features_returns_viewport_features_only(self):
        self.write_base_map()
        code, payload = self.get_json("/api/map/features?bbox=-35,17,-32,20&zoom=8")
        self.assertEqual(200, code, payload)
        self.assertEqual(["coastline"], [feature["kind"] for feature in payload["features"]])
        self.assertEqual({"features": []}, self.get_json("/api/map/features?bbox=40,0,50,10&zoom=8")[1])

    def test_map_features_frees_the_build_lock_before_it_answers(self):
        # The next viewport request can arrive the moment the answer does; it must not be told "building".
        import threading, time
        from lumen import web

        class SlowRelease:
            def __init__(self): self.lock = threading.Lock()
            def acquire(self, blocking=True): return self.lock.acquire(blocking)
            def locked(self): return self.lock.locked()
            def release(self):
                time.sleep(0.3)
                self.lock.release()

        self.write_base_map()
        with patch.object(web, "_MAP_BUILD_LOCK", SlowRelease()):
            self.assertIn("features", self.get_json("/api/map/features?bbox=-35,17,-32,20&zoom=8")[1])
            self.assertEqual({"features": []}, self.get_json("/api/map/features?bbox=40,0,50,10&zoom=8")[1])

    def test_photo_detail_carries_terrain_only_when_known(self):
        folder = self.root / "map"
        folder.mkdir(exist_ok=True)
        polygon = lambda kind, name, west, south, east, north: {
            "type": "Feature", "properties": {"kind": kind, "name": name}, "geometry": {"type": "Polygon", "coordinates": [
                [[west, south], [east, south], [east, north], [west, north], [west, south]]]}}
        (folder / "terrain.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": [
            polygon("mountain", "Waterberg", 27, -25, 28, -24), polygon("plain", "Bushveld", 25, -27, 30, -22)]}))
        with Library(Settings(library_dir=self.root / "library", map_dir=folder)) as library:
            library.catalog.update_location(1, latitude=-24.5, longitude=27.5, altitude=None)
        code, payload = self.get_json("/api/photos/1")
        self.assertEqual(200, code, payload)
        self.assertNotIn("terrain", payload["photo"], "no index has been built yet")
        self.assertEqual(200, self.get_json("/api/map/features?bbox=-25,27,-24,28&zoom=10")[0])
        photo = self.get_json("/api/photos/1")[1]["photo"]
        self.assertEqual(["Waterberg", "Bushveld"], photo["terrain"])
        for key in ("path", "fingerprint", "preview_path", "mirror_path"):
            self.assertNotIn(key, photo)
        from lumen import web
        with web._MAP_BUILD_LOCK:
            self.assertNotIn("terrain", self.get_json("/api/photos/1")[1]["photo"], "a build in progress is not waited on")

    def test_map_features_rejects_bad_bbox(self):
        for query in ("bbox=-32,17,-35,20&zoom=8", "bbox=-35,17,-32&zoom=8", "bbox=-95,17,-32,20&zoom=8",
                      "bbox=-35,17,-32,190&zoom=8", "bbox=a,b,c,d&zoom=8", "bbox=nan,17,-32,20&zoom=8", "zoom=8"):
            with self.subTest(query=query):
                self.assertEqual((400, {"error": "bbox must be S,W,N,E in degrees"}), self.get_json(f"/api/map/features?{query}"))
        for zoom in ("21", "-1", "x", "nan", ""):
            with self.subTest(zoom=zoom):
                self.assertEqual(400, self.get_json(f"/api/map/features?bbox=-35,17,-32,20&zoom={zoom}")[0])

    def test_map_features_answers_building_while_another_request_builds(self):
        from lumen import web
        with web._MAP_BUILD_LOCK:
            self.assertEqual((200, {"building": True}), self.get_json("/api/map/features?bbox=-35,17,-32,20&zoom=8"))

    def test_map_photos_with_no_fixes_counts_the_unfixed_frame(self):
        self.assertEqual((200, {"photos": [], "count": 0, "unfixed": 1, "cleared": []}), self.get_json("/api/map/photos"))
        self.assertEqual((200, {"photos": [], "count": 0, "unfixed": 1, "cleared": []}),
                         self.get_json("/api/map/photos?show_rejected=1"))
        self.assertEqual(400, self.get_json("/api/map/photos?bogus=1")[0])

    def test_map_photos_thumb_url_is_versioned_and_served(self):
        with Library(Settings(library_dir=self.root / "library", map_dir=self.root / "map")) as library:
            library.catalog.update_location(1, latitude=-33.5, longitude=18.5, altitude=None)
        code, payload = self.get_json("/api/map/photos")
        self.assertEqual(200, code, payload)
        self.assertEqual(1, len(payload["photos"]))
        for photo in payload["photos"]:
            self.assertRegex(photo["thumb_url"], r"^/thumb/\d+\?v=.+")
            with urllib.request.urlopen(self.base + photo["thumb_url"], timeout=3) as response:
                self.assertEqual((200, "image/jpeg"), (response.status, response.headers["Content-Type"]))

    def test_map_photos_ids_filter_and_its_400s(self):
        self.assertEqual(1, self.get_json("/api/map/photos?ids=1")[1]["unfixed"])
        self.assertEqual(0, self.get_json("/api/map/photos?ids=2,3")[1]["unfixed"])
        for bad in ("x", "1,1", "1,,2", "0", "-1", "1.5", "%201", "01", "1" * 19, ",".join(str(n) for n in range(1, 202))):
            with self.subTest(ids=bad):
                self.assertEqual((400, {"error": "invalid filter: ids"}), self.get_json(f"/api/map/photos?ids={bad}"))
        for bad in ("0", "yes", "", "1&include_cleared=1"):
            with self.subTest(include_cleared=bad):
                self.assertEqual((400, {"error": "invalid filter: include_cleared"}),
                                 self.get_json(f"/api/map/photos?include_cleared={bad}"))

    def test_map_photos_include_cleared_and_its_thumb(self):
        import hashlib
        from lumen.catalog import Catalog
        from lumen.domain import Photo
        folder = self.root / "library" / "trash" / "20261020T080000Z-1"
        (folder / "files" / "previews").mkdir(parents=True)
        snapshot = Catalog(folder / "catalog.sqlite3")
        photo_id = snapshot.upsert_photo(Photo(path=str(self.root / "gone.ARW"), fingerprint="ab" * 32, captured_at=None, camera_id="A"))
        snapshot.update_location(photo_id, latitude=-33.0, longitude=18.0, altitude=None)
        snapshot.close()
        Image.new("RGB", (120, 90), "teal").save(folder / "files" / "previews" / f"{'ab' * 32}.jpg")
        key = hashlib.sha256(("ab" * 32).encode()).hexdigest()[:16]
        self.assertEqual([], self.get_json("/api/map/photos")[1]["cleared"])
        code, payload = self.get_json("/api/map/photos?include_cleared=1&show_rejected=1")
        self.assertEqual(200, code, payload)
        self.assertEqual([{"key": key, "latitude": -33.0, "longitude": 18.0, "captured_at": None, "place": None,
                           "decision": "none", "rating": 0, "thumb_url": f"/thumb/cleared/{key}"}], payload["cleared"])
        text = json.dumps(payload)
        for secret in ("ab" * 32, str(self.root), "20261020T080000Z", "trash"):
            self.assertNotIn(secret, text)
        with urllib.request.urlopen(self.base + f"/thumb/cleared/{key}", timeout=3) as response:
            self.assertEqual(("image/jpeg", "public, max-age=86400"),
                             (response.headers["Content-Type"], response.headers["Cache-Control"]))
            self.assertEqual("JPEG", Image.open(BytesIO(response.read())).format)
        for bad in ("0" * 16, key[:15], key + "0", key.upper(), "../catalog.sqlite3"):
            with self.subTest(key=bad), self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(self.base + f"/thumb/cleared/{bad}", timeout=3)
            self.assertEqual(404, caught.exception.code)
            caught.exception.close()

    def test_map_overlay_round_trip_and_cross_origin_refusal(self):
        body = {"name": "walk.gpx", "text": self.MAP_GPX}
        self.assertEqual(403, self.post_json("/api/map/overlays", body, headers={"Origin": "http://evil"})[0])
        self.assertEqual((200, {"overlays": []}), self.get_json("/api/map/overlays"))
        code, added = self.post_json("/api/map/overlays", body)
        self.assertEqual(201, code, added)
        self.assertEqual("walk.gpx", added["name"])
        self.assertEqual(["walk.gpx"], [overlay["name"] for overlay in self.get_json("/api/map/overlays")[1]["overlays"]])
        for bad in ({"name": "walk.gpx"}, {"name": 1, "text": self.MAP_GPX}, {"name": "walk.gpx", "text": None},
                    {"name": "walk.gpx", "text": self.MAP_GPX, "extra": 1}, {"name": "notes.txt", "text": self.MAP_GPX}):
            with self.subTest(bad=bad):
                self.assertEqual(400, self.post_json("/api/map/overlays", bad)[0])
        self.assertEqual(403, self.delete_json("/api/map/overlays/walk.gpx", headers={"Origin": "http://evil"})[0])
        self.assertEqual((404, {"error": "unknown overlay"}), self.delete_json("/api/map/overlays/..%2Fx"))
        self.assertEqual((404, {"error": "unknown overlay"}), self.delete_json("/api/map/overlays/missing.gpx"))
        self.assertEqual((200, {"removed": "walk.gpx"}), self.delete_json("/api/map/overlays/walk.gpx"))
        self.assertEqual((200, {"overlays": []}), self.get_json("/api/map/overlays"))

    def test_map_overlay_rejects_oversized_text(self):
        code, payload = self.post_json("/api/map/overlays", {"name": "big.gpx", "text": " " * 20_000_001})
        self.assertEqual((400, {"error": "overlay larger than 20 MB"}), (code, payload))

    def test_geotag_route_validates_and_returns_counts(self):
        self.assertEqual(201, self.post_json("/api/map/overlays", {"name": "walk.gpx", "text": self.MAP_GPX})[0])
        good = {"query": "", "offset": "+02:00", "max_gap_minutes": 10, "dry_run": True, "replace": False}
        code, result = self.post_json("/api/map/overlays/walk.gpx/geotag", good)
        self.assertEqual(200, code, result)
        self.assertEqual({"offset", "placed", "out_of_span", "skipped", "photo_ids", "dry_run"}, result.keys())
        self.assertEqual(("+02:00", True, 0), (result["offset"], result["dry_run"], result["placed"]))
        self.assertEqual(403, self.post_json("/api/map/overlays/walk.gpx/geotag", good, headers={"Origin": "http://evil"})[0])
        for change, message in (({"offset": "2"}, "offset must look like +02:00"), ({"max_gap_minutes": 0}, None),
                                ({"max_gap_minutes": 121}, None), ({"max_gap_minutes": True}, None), ({"max_gap_minutes": 1.5}, None),
                                ({"dry_run": 1}, None), ({"replace": "no"}, None), ({"query": None}, None), ({"offset": 2}, None),
                                ({"query": "bogus=1"}, "invalid filter: bogus")):
            with self.subTest(change=change):
                code, payload = self.post_json("/api/map/overlays/walk.gpx/geotag", good | change)
                self.assertEqual(400, code, payload)
                if message:
                    self.assertEqual(message, payload["error"])
        self.assertEqual(400, self.post_json("/api/map/overlays/walk.gpx/geotag", {k: v for k, v in good.items() if k != "replace"})[0])
        self.assertEqual((400, {"error": "unknown overlay"}), self.post_json("/api/map/overlays/missing.gpx/geotag", good))
        self.assertEqual(200, self.post_json("/api/map/overlays/walk.gpx/geotag", good | {"offset": None, "query": "show_rejected=1"})[0])
        self.assertEqual((400, {"error": "run the preview first so the clock offset is shown"}),
                         self.post_json("/api/map/overlays/walk.gpx/geotag", good | {"offset": None, "dry_run": False}))

    def test_map_responses_carry_no_paths(self):
        self.write_base_map()
        self.post_json("/api/map/overlays", {"name": "walk.gpx", "text": self.MAP_GPX})
        (self.root / "library" / "map" / "overlays" / "broken.gpx").write_text("<html/>")
        (self.root / "library" / "map" / "overlays" / "dir.gpx").mkdir()
        payloads = [self.get_json("/api/map/features?bbox=-90,-180,90,180&zoom=20")[1], self.get_json("/api/map/overlays")[1],
                    self.get_json("/api/map/photos?show_rejected=1")[1],
                    self.post_json("/api/map/overlays/walk.gpx/geotag", {"query": "", "offset": "+02:00", "max_gap_minutes": 10,
                                                                         "dry_run": True, "replace": False})[1]]
        self.assertEqual(3, len(payloads[1]["overlays"]))
        self.assertIn("error", next(o for o in payloads[1]["overlays"] if o["name"] == "dir.gpx"))
        for payload in payloads:
            text = json.dumps(payload)
            self.assertNotIn(str(self.root), text)
            self.assertNotIn("/Users", text)
            self.assertNotIn("/private", text)

    def test_import_include_cleared_must_be_a_bool_and_reaches_the_job(self):
        Image.new("RGB", (60, 40), (90, 20, 20)).save(self.root / "DSC0009.jpg")
        code, body = self.post_json("/api/import", {"path": str(self.root / "DSC0009.jpg"), "include_cleared": "yes"})
        self.assertEqual((400, True), (code, "include_cleared" in body["error"]))
        real = Library.start_import_job
        with patch.object(Library, "start_import_job", autospec=True, side_effect=real) as start:
            code, started = self.post_json("/api/import", {"path": str(self.root / "DSC0009.jpg"), "include_cleared": True})
            self.wait_job(started["job_id"])
            self.post_json("/api/import", {"path": str(self.root / "DSC0009.jpg")})
        self.assertEqual(202, code)
        self.assertEqual([True, False], [call.kwargs["include_cleared"] for call in start.call_args_list])

    def test_import_returns_job_and_jobs_routes_never_expose_paths_or_fingerprints(self):
        folder = self.root / "Card Folder"
        folder.mkdir()
        for index in range(2):
            Image.new("RGB", (60, 40), (index * 90, 20, 20)).save(folder / f"DSC000{index}.jpg")
        (self.root / "notes.txt").write_text("not a photo")
        for payload in ({}, {"path": ""}, {"path": 5}, {"path": str(folder), "extra": 1},
                        {"path": str(self.root / "missing")}, {"path": str(self.root / "notes.txt")}):
            with self.subTest(payload=payload):
                code, body = self.post_json("/api/import", payload)
                self.assertEqual(400, code)
                self.assertNotIn(str(self.root), json.dumps(body))
        code, started = self.post_json("/api/import", {"path": str(folder)})
        self.assertEqual(202, code)
        self.assertEqual(("import", None), (started["kind"], started["result"]))
        self.assertIn(started["status"], ("queued", "running", "succeeded"))
        finished = self.wait_job(started["job_id"])
        self.assertEqual("succeeded", finished["status"])
        self.assertEqual({"discovered": 2, "imported": 2, "updated": 0, "skipped": 0, "failed": 0, "previously_cleared": 0, "restored": 0}, finished["result"])
        self.assertEqual((2, 2, "DSC0001.jpg"), (finished["processed"], finished["total"], finished["label"]))
        code, listing = self.get_json("/api/jobs")
        self.assertEqual(200, code)
        self.assertEqual(finished, listing["jobs"][0])
        self.assertEqual((404, True), (self.get_json("/api/jobs/999")[0], "error" in self.get_json("/api/jobs/999")[1]))
        with Library(Settings(library_dir=self.root / "library")) as library:
            secrets = [str(self.root), "fingerprint", "manifest_path", "log_path", "result_path"]
            secrets += [photo.fingerprint for photo in library.catalog.list_photos()]
        for body in (started, finished, listing):
            text = json.dumps(body)
            for secret in secrets:
                self.assertNotIn(secret, text)
        self.assertEqual(3, json.load(urllib.request.urlopen(self.base + "/api/groups", timeout=3))["photo_count"])

    def test_ingest_route_validates_fields_and_never_returns_paths_or_fingerprints(self):
        card = self.root / "CARD" / "DCIM"
        card.mkdir(parents=True)
        for index in range(2):
            Image.new("RGB", (60, 40), (index * 90, 20, 20)).save(card / f"DSC000{index}.JPG")
        primary, mirror = self.root / "primary", self.root / "mirror"
        primary.mkdir()
        mirror.mkdir()
        valid = {"card": str(self.root / "CARD"), "primary": str(primary), "mirror": str(mirror)}
        self.assertEqual(400, self.post_json("/api/ingest", valid)[0], "one temp volume: destinations share the card's volume")
        separate_volumes = patch("lumen.ingest._device", side_effect=str)
        separate_volumes.start()
        self.addCleanup(separate_volumes.stop)
        for payload in ({}, {"card": valid["card"]}, {"card": "", "primary": str(primary)}, {"card": 5, "primary": str(primary)},
                        {**valid, "extra": 1}, {**valid, "mirror": 5}, {**valid, "mirror": ""}, {**valid, "card": str(self.root / "missing")},
                        {**valid, "primary": str(self.root / "library")}, {**valid, "mirror": str(primary)}):
            with self.subTest(payload=payload):
                code, body = self.post_json("/api/ingest", payload)
                self.assertEqual(400, code)
                self.assertNotIn(str(self.root), json.dumps(body))
        self.assertEqual(403, self.post_json("/api/ingest", valid, headers={"Origin": "https://attacker.example"})[0])
        code, started = self.post_json("/api/ingest", valid)
        self.assertEqual((202, "ingest"), (code, started["kind"]))
        finished = self.wait_job(started["job_id"])
        self.assertEqual("succeeded", finished["status"])
        self.assertEqual((True, 2, "manifest.json"), (finished["ingest"]["card_verified_everywhere"], finished["ingest"]["verified"], finished["ingest"]["manifest"]))
        code, status = self.get_json("/api/status")
        self.assertEqual(str((self.root / "library" / "outputs" / "ingest").resolve()), status["ingest_output_dir"])
        _, groups = self.get_json("/api/groups")
        photo_ids = [photo["id"] for group in groups["groups"] for photo in group["photos"]]
        self.assertEqual(3, len(photo_ids))
        photos = [self.get_json(f"/api/photos/{photo_id}")[1] for photo_id in photo_ids]
        with Library(Settings(library_dir=self.root / "library")) as library:
            secrets = [str(self.root), str(self.root.resolve()), "mirror_path", "fingerprint", "manifest_path"]
            secrets += [photo.fingerprint for photo in library.catalog.list_photos()]
            self.assertEqual(2, sum(photo.mirror_path is not None for photo in library.catalog.list_photos()))
        for body in (started, finished, groups, *photos, self.get_json("/api/jobs")[1]):
            text = json.dumps(body)
            for secret in secrets:
                self.assertNotIn(secret, text)

    def test_ingest_log_tail_never_shows_destination_paths_after_failures(self):
        card = self.root / "CARD" / "DCIM"
        card.mkdir(parents=True)
        for index in range(2):
            Image.new("RGB", (60, 40), (index * 90, 20, 20)).save(card / f"DSC000{index}.JPG")
        primary, mirror = self.root / "primary drive", self.root / "mirror drive"
        primary.mkdir()
        mirror.mkdir()
        from lumen import ingest
        real_copy = ingest.copy_verified

        def mirror_full(source, destination, **kwargs):
            if "mirror drive" in str(destination):
                raise OSError(28, "No space left on device", str(destination))
            return real_copy(source, destination, **kwargs)

        def import_fails(library, source, *args, **kwargs):
            raise OSError(5, f"Input/output error: '{source}'")

        with patch("lumen.ingest._device", side_effect=str), patch("lumen.ingest.copy_verified", side_effect=mirror_full), \
                patch.object(Library, "_import_one", import_fails):
            code, started = self.post_json("/api/ingest", {"card": str(self.root / "CARD"), "primary": str(primary), "mirror": str(mirror)})
            self.assertEqual(202, code)
            finished = self.wait_job(started["job_id"])
        self.assertEqual("succeeded", finished["status"])
        self.assertFalse(finished["ingest"]["card_verified_everywhere"])
        tail = "\n".join(finished["log_tail"])
        self.assertIn("No space left on device", tail)
        self.assertIn("[Errno 5]", tail)
        for secret in (str(self.root), str(self.root.resolve()), "primary drive", "mirror drive", "/2026-"):
            self.assertNotIn(secret, tail)

    def test_ingest_panel_has_labeled_pickers_and_honest_format_copy(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        panel = by_id["ingest-panel"]
        self.assertIn(by_id["add-panel"], panel["parents"], "Ingest is one source in the Add photos tab")
        for kind in ("card", "primary", "mirror"):
            browse = by_id[f"browse-ingest-{kind}"]
            self.assertEqual(("button", "button"), (browse["tag"], browse["attrs"].get("type")))
            self.assertIn(panel, browse["parents"])
            path = by_id[f"ingest-{kind}-path"]
            self.assertEqual("path", path["attrs"].get("class"))
            self.assertTrue(by_id[path["attrs"]["aria-labelledby"]]["text"].strip())
        self.assertEqual(("button", "button"), (by_id["start-ingest"]["tag"], by_id["start-ingest"]["attrs"].get("type")))
        self.assertEqual("Start ingest", by_id["start-ingest"]["text"].strip())
        self.assertIn("disabled", by_id["start-ingest"]["attrs"])
        self.assertEqual("polite", by_id["ingest-status"]["attrs"].get("aria-live"))
        self.assertTrue(by_id[by_id["ingest-manifest"]["attrs"]["aria-labelledby"]]["text"].strip())
        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        self.assertIn("Every file verified on every destination.", javascript)
        self.assertIn("Do not format the card: ", javascript)
        self.assertNotRegex(javascript.lower(), r"safe to (format|erase|wipe)|card is safe")
        self.assertNotRegex(javascript, r"ingest[^\n]*\.innerHTML")
        fold = next(node for node in parser.nodes if node["tag"] == "details" and node["parents"][-1] is panel)
        self.assertEqual("how", fold["attrs"].get("class"), "the explanation folds under How this works")
        copy = " ".join(fold["text"].split())
        for text in ("Copy.", "Verify.", "Import.", "never writes to or erases it", "Every file verified on every destination."):
            self.assertIn(text, copy)

    def test_javascript_ingest_tab_starts_polls_and_reports_verification(self):
        self.run_javascript_cleanup_regression("ingest")

    def test_tag_all_conflicts_with_active_job_and_cancel_is_same_origin_only(self):
        release = threading.Event()
        self.addCleanup(release.set)
        original = Library._import_one

        def held(library, source, *args, **kwargs):
            release.wait(5)
            return original(library, source, *args, **kwargs)

        class FakeTagger:
            model = "test-vlm"

            def __init__(self, *args, **kwargs):
                pass

            def tag(self, preview, *, vocabulary=None, place=None):
                from lumen.omlx import TagResult
                return TagResult("A frame", ["frame"], "room", [], 0.9, "{}")

        changed = self.root / "photo.jpg"
        Image.new("RGB", (120, 90), (1, 2, 3)).save(changed)
        live = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
        with patch.object(Library, "_import_one", held), patch("lumen.library.OmlxTagger", FakeTagger), patch(
                "lumen.library.get_server_status", return_value=live):
            code, started = self.post_json("/api/import", {"path": str(changed)})
            self.assertEqual(202, code)
            code, body = self.post_json("/api/photos/tag-all", {})
            self.assertEqual((409, {"error": "another heavy job is already active"}), (code, body))
            code, body = self.post_json("/api/import", {"path": str(changed)})
            self.assertEqual(409, code)
            for payload in ({"retag": "yes"}, {"retag": 1}, {"all": True}):
                with self.subTest(payload=payload):
                    self.assertEqual(400, self.post_json("/api/photos/tag-all", payload)[0])
            cancel = f"/api/jobs/{started['job_id']}/cancel"
            for header in ({"Origin": "https://attacker.example"}, {"Host": f"attacker.example:{self.server.server_port}"}):
                with self.subTest(header=header):
                    self.assertEqual(403, self.post_json(cancel, {}, headers=header)[0])
            self.assertEqual(400, self.post_json(cancel, {"why": "x"})[0])
            self.assertIn(self.get_json(f"/api/jobs/{started['job_id']}")[1]["status"], ("queued", "running"))
            code, cancelled = self.post_json(cancel, {})
            self.assertEqual((200, "cancelled"), (code, cancelled["status"]))
            release.set()
            self.assertTrue(self.server.job_runner().wait(started["job_id"], 5), "the worker finishes its current item")
            self.assertEqual("cancelled", self.wait_job(started["job_id"])["status"])
            self.assertEqual(400, self.post_json(cancel, {})[0])
            code, tagging = self.post_json("/api/photos/tag-all", {"retag": True})
            self.assertEqual((202, "tag"), (code, tagging["kind"]))
            finished = self.wait_job(tagging["job_id"])
        self.assertEqual(("succeeded", {"tagged": 1, "skipped": 0, "failed": 0}), (finished["status"], finished["result"]))
        self.assertNotIn(str(self.root), json.dumps(finished))

    def test_job_strip_has_progress_status_and_cancel_controls(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        strip = by_id["job-strip"]
        self.assertTrue(strip["attrs"].get("aria-label"))
        self.assertEqual("progress", by_id["job-progress"]["tag"])
        self.assertEqual("job-label", by_id["job-progress"]["attrs"].get("aria-labelledby"))
        self.assertEqual(("status", "polite"), (by_id["job-status"]["attrs"].get("role"), by_id["job-status"]["attrs"].get("aria-live")))
        self.assertEqual(("button", "button"), (by_id["cancel-job"]["tag"], by_id["cancel-job"]["attrs"].get("type")))
        for name in ("job-label", "job-progress", "job-status", "cancel-job"):
            self.assertIn(strip, by_id[name]["parents"])
            self.assertNotIn(by_id["main-content"], by_id[name]["parents"])
        self.assertEqual(("button", "button", "Tag every untagged frame"), (by_id["tag-all"]["tag"], by_id["tag-all"]["attrs"].get("type"), by_id["tag-all"]["text"].strip()))
        self.assertEqual(("input", "checkbox"), (by_id["retag-all"]["tag"], by_id["retag-all"]["attrs"].get("type")))
        retag_label = next(node for node in parser.nodes if node["tag"] == "label" and node["attrs"].get("for") == "retag-all")
        self.assertEqual("Re-tag already tagged", retag_label["text"].strip())
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertRegex(styles, r"#cancel-job\s*\{[^}]*min-width:\s*44px")
        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        for word in ("finished", "failed", "cancelled", "interrupted"):
            self.assertIn(word, javascript)
        self.assertNotRegex(javascript, r"job[^\n]*\.innerHTML")

    def test_footer_strip_holds_availability_activity_and_jobs_and_the_rail_holds_model_selects(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        footer = next(node for node in parser.nodes if node["tag"] == "footer")
        header = next(node for node in parser.nodes if node["tag"] == "header")
        for name in ("ai-availability", "ai-status", "job-strip"):
            self.assertIn(footer, by_id[name]["parents"], name)
            self.assertNotIn(header, by_id[name]["parents"], name)
        self.assertIn(by_id["rail-header"], by_id["role-model-pair"]["parents"], "the model selects sit at the top of the rail, above Batches")
        self.assertNotIn(footer, by_id["role-model-pair"]["parents"])
        order = [node["attrs"]["id"] for node in parser.nodes
                 if node["attrs"].get("id") in {"ai-availability", "ai-status", "job-strip"}]
        self.assertEqual(["ai-availability", "ai-status", "job-strip"], order)
        self.assertIn("hidden", by_id["job-strip"]["attrs"])
        self.assertEqual("quiet", by_id["ai-availability"]["attrs"].get("class"))

    def test_rail_strip_offers_models_and_batches(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        rail, strip = by_id["batch-rail"], by_id["rail-strip"]
        self.assertIn(rail, strip["parents"], "the collapsed strip lives in the rail")
        for name in ("rail-show-models", "rail-show-batches"):
            self.assertIn(strip, by_id[name]["parents"], name)
            self.assertEqual("button", by_id[name]["tag"])
            self.assertEqual("batch-rail", by_id[name]["attrs"].get("aria-controls"))
            self.assertEqual("false", by_id[name]["attrs"].get("aria-expanded"))
        self.assertIn(rail, by_id["role-model-pair"]["parents"], "the model selects stay in the rail")

    def test_settings_view_is_the_last_workflow_tab_with_vertical_sections(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        workflow = next(node for node in parser.nodes if node["attrs"].get("aria-label") == "Workflow")
        tab = by_id["settings-tab"]
        self.assertIn(workflow, tab["parents"])
        self.assertEqual("settings-panel", tab["attrs"].get("aria-controls"))
        self.assertEqual("Settings", tab["text"].strip().split()[-1])
        workflow_tabs = [node["attrs"]["id"] for node in parser.nodes if workflow in node["parents"] and node["attrs"].get("role") == "tab"]
        self.assertEqual("settings-tab", workflow_tabs[-1], "Settings sits at the right end of the tab row")
        self.assertEqual("tabpanel", by_id["settings-panel"]["attrs"].get("role"))
        sections = by_id["settings-sections"]
        self.assertEqual("tablist", sections["attrs"].get("role"))
        self.assertEqual("vertical", sections["attrs"].get("aria-orientation"))
        self.assertIn(by_id["settings-panel"], sections["parents"])
        for name, label in (("ai", "AI engine"), ("library", "Library"), ("places", "Places and map"), ("server", "Server")):
            section_tab = by_id[f"settings-{name}-tab"]
            self.assertIn(sections, section_tab["parents"])
            self.assertEqual(label, section_tab["text"].strip())
            panel = by_id[section_tab["attrs"]["aria-controls"]]
            self.assertEqual("tabpanel", panel["attrs"].get("role"))
            self.assertEqual(f"settings-{name}-tab", panel["attrs"].get("aria-labelledby"))
        self.assertEqual("select", by_id["ai-engine"]["tag"])
        self.assertIn(by_id["role-model-pair"], by_id["ai-engine"]["parents"], "the engine switch sits with the model selects")
        self.assertEqual("dialog", by_id["remote-confirm"]["tag"])
        for engine in ("base", "online"):
            key = by_id[f"{engine}-key"]
            self.assertEqual("password", key["attrs"].get("type"))
            self.assertEqual("off", key["attrs"].get("autocomplete"))
        self.assertEqual("select", by_id["online-service"]["tag"])
        self.assertIn("Previews and prompts leave this Mac on Base and Online. Originals never do.", html)
        self.assertIn("Your own server's address, usually http://&lt;your PC&gt;:11434/v1", html)
        self.assertIn("The API address from your service's documentation", html)
        for lead in ("A key is optional on Base.", "Online needs a key."):
            self.assertIn(f"{lead} Add key and Remove act at once; the key is kept in the macOS Keychain and never shown. "
                          "Test saves the address above, then asks it for its models.", html)
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertRegex(styles, r"\.setting-row \.applies \{[^}]*color: var\(--muted\)", "when a setting applies is plain text, not link-cyan")

    def test_javascript_header_reports_health_without_model_names(self):
        self.run_javascript_cleanup_regression("status-health")

    def test_javascript_batch_on_a_remote_engine_asks_and_resends_confirmed(self):
        self.run_javascript_cleanup_regression("remote-confirm")

    def test_javascript_job_strip_polls_import_disables_actions_and_refreshes_once(self):
        self.run_javascript_cleanup_regression("job-strip")

    def test_export_current_and_keepers_return_artifacts_without_overwrite(self):
        profile = self.root / "profile.xmp"
        profile.write_text("<xmp/>")
        pipeline = DarktablePipeline("darktable-cli", self.root / "library" / "outputs")
        with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch(
            "lumen.pipelines.subprocess.run", side_effect=self.render
        ):
            code, first = self.post_json("/api/export", {"scope": "current", "photo_id": 1, "profile": str(profile)})
            self.assertEqual(200, code, first)
            first_bytes = Path(first["results"][0]["output"]).read_bytes()
            code, second = self.post_json("/api/export", {"scope": "keepers", "profile": None})
            self.assertEqual((202, "export"), (code, second["kind"]), second)
            finished = self.wait_job(second["job_id"])
        self.assertEqual(("succeeded", {"exported": 1, "failed": 0, "skipped": 0}), (finished["status"], finished["result"]))
        self.assertNotIn(str(self.root), json.dumps(finished))
        one = first["results"][0]
        self.assertEqual(1, one["photo_id"])
        self.assertTrue(one["success"])
        self.assertEqual("photo-lumen.jpg", Path(one["output"]).name)
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertEqual(["photo-lumen.jpg", "photo-lumen-1.jpg"], [Path(artifact.path).name for artifact in library.catalog.list_artifacts()])
        self.assertEqual(first_bytes, Path(one["output"]).read_bytes())
        # The reply carries only what the browser reads: no artifact record, so no source fingerprint,
        # profile path or render command leaves the server (AGENTS.md: no source paths or fingerprints).
        self.assertEqual({"photo_id", "success", "output", "message"}, set(one))
        self.assertNotIn(str(profile.resolve()), json.dumps(first))
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertNotIn(library.catalog.list_artifacts()[0].source_fingerprint, json.dumps(first))

    def test_export_filtered_renders_the_frames_the_contact_sheet_filters_show(self):
        pipeline = DarktablePipeline("darktable-cli", self.root / "library" / "outputs")
        with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch(
            "lumen.pipelines.subprocess.run", side_effect=self.render
        ):
            code, job = self.post_json("/api/export", {"scope": "filtered", "profile": None, "preset": "web", "min_rating": "0"})
            self.assertEqual((202, "export"), (code, job["kind"]), job)
            finished = self.wait_job(job["job_id"])
        self.assertEqual(("succeeded", {"exported": 1, "failed": 0, "skipped": 0}), (finished["status"], finished["result"]))
        with patch("lumen.library.PipelineRegistry.darktable", side_effect=AssertionError("render attempted")):
            for payload, error in (({"scope": "filtered", "decision": "flag"}, "no frames match these filters"),
                                   ({"scope": "filtered", "min_rating": 3}, "filter values must be strings"),
                                   ({"scope": "filtered", "colour": "red"}, "invalid filter: colour"),
                                   ({"scope": "filtered", "photo_id": "1"}, "invalid filter: photo_id")):
                with self.subTest(payload=payload):
                    self.assertEqual((400, {"error": error}), self.post_json("/api/export", payload))

    def test_export_rejects_invalid_or_ambiguous_payload_before_render(self):
        payloads = [
            {}, {"scope": "all"}, {"scope": "current"},
            *({"scope": "current", "photo_id": value} for value in (None, "1", True, 1.0, [], {})),
            {"scope": "current", "photo_id": 99999},
            {"scope": "current", "photo_id": 1, "profile": 42},
            {"scope": "keepers", "profile": []},
            {"scope": "keepers", "photo_id": 1},
            {"scope": "current", "photo_id": 1, "photo_ids": [1]},
            {"scope": "current", "photo_id": 1, "keepers": True},
            {"scope": "keepers", "all": True},
        ]
        with patch("lumen.library.PipelineRegistry.darktable", side_effect=AssertionError("render attempted")):
            for payload in payloads:
                with self.subTest(payload=payload):
                    code, result = self.post_json("/api/export", payload)
                    self.assertEqual(400, code)
                    self.assertIn("error", result)
        self.assertFalse((self.root / "library" / "outputs" / "jpeg").exists())

    def test_export_passes_keep_original_through_and_refuses_a_non_boolean(self):
        with patch("lumen.library.PipelineRegistry.darktable", side_effect=AssertionError("render attempted")):
            for value in ("yes", 1, None, []):
                with self.subTest(value=value):
                    code, result = self.post_json("/api/export", {"scope": "current", "photo_id": 1, "keep_original": value})
                    self.assertEqual((400, "keep_original must be true or false"), (code, result.get("error")))
        requests = []
        with patch("lumen.library.Library.export_jpegs", new=lambda _self, request: requests.append(request) or []):
            for payload in ({"scope": "current", "photo_id": 1, "keep_original": True},
                            {"scope": "current", "photo_id": 1}):
                with self.subTest(payload=payload):
                    code, _ = self.post_json("/api/export", payload)
                    self.assertEqual(200, code)
        self.assertEqual([True, False], [request.keep_original for request in requests])

    def test_export_defaults_to_a_dated_folder_and_refuses_a_non_boolean(self):
        with patch("lumen.library.PipelineRegistry.darktable", side_effect=AssertionError("render attempted")):
            for value in ("yes", 1, None, []):
                with self.subTest(value=value):
                    code, result = self.post_json("/api/export", {"scope": "current", "photo_id": 1, "dated_folder": value})
                    self.assertEqual((400, "dated_folder must be true or false"), (code, result.get("error")))
        requests = []
        with patch("lumen.library.Library.export_jpegs", new=lambda _self, request: requests.append(request) or []):
            for payload in ({"scope": "current", "photo_id": 1}, {"scope": "current", "photo_id": 1, "dated_folder": False}):
                with self.subTest(payload=payload):
                    code, _ = self.post_json("/api/export", payload)
                    self.assertEqual(200, code)
        self.assertEqual([True, False], [request.dated_folder for request in requests])
        markup = (Path(__file__).parent.parent / "src/lumen/static/index.html").read_text()
        self.assertIn('id="export-dated-folder" checked', markup)
        self.assertIn('id="loupe-dated-folder" checked', markup)

    def test_export_accepts_known_presets_only_and_ui_has_labeled_preset_radios(self):
        with patch("lumen.library.PipelineRegistry.darktable", side_effect=AssertionError("render attempted")):
            for payload in ({"scope": "current", "photo_id": 1, "preset": "x"}, {"scope": "keepers", "preset": 2},
                            {"scope": "keepers", "preset": None}, {"scope": "current", "photo_id": 1, "preset": ["share"]}):
                with self.subTest(payload=payload):
                    code, result = self.post_json("/api/export", payload)
                    self.assertEqual(400, code)
                    self.assertIn("error", result)
        pipeline = DarktablePipeline("darktable-cli", self.root / "library" / "outputs")
        with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch(
            "lumen.pipelines.subprocess.run", side_effect=self.render
        ):
            code, share = self.post_json("/api/export", {"scope": "current", "photo_id": 1, "preset": "share"})
            self.assertEqual(200, code, share)
            code, full = self.post_json("/api/export", {"scope": "keepers", "preset": "full"})
            self.assertEqual(202, code, full)
            self.assertEqual("succeeded", self.wait_job(full["job_id"])["status"])
        self.assertEqual("photo-lumen-share.jpg", Path(share["results"][0]["output"]).name)
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertEqual("share", library.catalog.list_artifacts()[0].settings["preset"])
            full_artifact = library.catalog.list_artifacts()[-1]
        self.assertEqual(("photo-lumen.jpg", "full"), (Path(full_artifact.path).name, full_artifact.settings["preset"]))
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        radios = [node for node in parser.nodes if node["tag"] == "input" and node["attrs"].get("name") == "export-preset"]
        self.assertEqual([("radio", "full"), ("radio", "share"), ("radio", "web")], [(node["attrs"].get("type"), node["attrs"].get("value")) for node in radios])
        self.assertIn("checked", radios[0]["attrs"])
        for radio, label in zip(radios, ("Full resolution (quality 92, keeps GPS)", "Share (2048 px long edge, quality 85, no GPS)",
                                         "Web (1600 px long edge, quality 82, no GPS)"), strict=True):
            self.assertTrue(any(node["tag"] == "label" and label in " ".join(node["text"].split()) for node in radio["parents"]))
            self.assertTrue(any(node["tag"] == "fieldset" and "Size" in " ".join(node["text"].split()) for node in radio["parents"]))
        self.assertNotIn("Quality 92 · sRGB · Full resolution", html)
        for text in ('<label for="export-watermark">Watermark text (optional)</label>',
                     '<input type="text" id="export-watermark" maxlength="80" autocomplete="off">'):
            self.assertIn(text, html)
        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        self.assertIn('input[name="export-preset"]:checked', javascript)
        self.assertIn("Used only by the Share and Web exports.", javascript)
        self.assertRegex(javascript, r"payload = \{ scope, profile: state.profile, preset \}")

    def test_export_accepts_web_preset_with_watermark_and_rejects_bad_ones(self):
        with patch("lumen.library.PipelineRegistry.darktable", side_effect=AssertionError("render attempted")):
            code, result = self.post_json("/api/export", {"scope": "keepers", "preset": "x"})
            self.assertEqual((400, "preset must be full, share, or web"), (code, result["error"]))
            for watermark in ("  ", "x" * 81, 7, "a\nb"):
                with self.subTest(watermark=watermark):
                    code, result = self.post_json("/api/export", {"scope": "keepers", "preset": "web", "watermark": watermark})
                    self.assertEqual((400, "watermark must be 1 to 80 printable characters"), (code, result["error"]))
        pipeline = DarktablePipeline("darktable-cli", self.root / "library" / "outputs")
        with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch(
            "lumen.pipelines.subprocess.run", side_effect=self.render
        ):
            code, current = self.post_json("/api/export", {"scope": "current", "photo_id": 1, "preset": "web", "watermark": "\u00a9 N. David"})
            self.assertEqual(200, code, current)
            code, job = self.post_json("/api/export", {"scope": "keepers", "preset": "web", "watermark": "\u00a9 N. David"})
            self.assertEqual(202, code, job)
            self.assertEqual("succeeded", self.wait_job(job["job_id"])["status"])
        self.assertEqual("photo-lumen-web.jpg", Path(current["results"][0]["output"]).name)
        self.assertNotIn("N. David", json.dumps(current))
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertEqual(("web", True), (library.catalog.list_artifacts()[-1].settings["preset"], library.catalog.list_artifacts()[-1].settings["watermark"]))

    def test_export_unavailable_darktable_returns_bad_request(self):
        with patch("lumen.library.PipelineRegistry.darktable", side_effect=RuntimeError("darktable-cli is unavailable")):
            code, payload = self.post_json("/api/export", {"scope": "keepers", "profile": None})
        self.assertEqual(400, code)
        self.assertIn("darktable-cli", payload["error"])

    def test_export_out_of_sqlite_range_photo_ids_return_json_without_export_effects(self):
        source = self.root / "photo.jpg"
        before = source.read_bytes()
        with patch("lumen.library.PipelineRegistry.darktable", side_effect=AssertionError("render attempted")):
            for photo_id in (9223372036854775808, -9223372036854775809):
                with self.subTest(photo_id=photo_id):
                    code, payload = self.post_json("/api/export", {"scope": "current", "photo_id": photo_id, "profile": None})
                    self.assertEqual(400, code)
                    self.assertEqual({"error"}, set(payload))
                    self.assertIsInstance(payload["error"], str)
                    self.assertTrue(payload["error"])
        self.assertFalse((self.root / "library" / "outputs" / "jpeg").exists())
        self.assertEqual(before, source.read_bytes())
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertEqual([], library.catalog.list_artifacts())
            self.assertFalse(any(event.kind == "exported" for event in library.catalog.events_for(1)))

    def test_export_batch_failure_reports_successful_item(self):
        second = self.root / "second.jpg"
        Image.new("RGB", (40, 30), "blue").save(second)
        with Library(Settings(library_dir=self.root / "library")) as library:
            library.import_path(second)
        pipeline = DarktablePipeline("darktable-cli", self.root / "library" / "outputs")
        def render(command, **kwargs):
            if command[0].endswith("exiftool") and any(Path(arg).name == "photo.jpg" for arg in command):
                return subprocess.CompletedProcess(command, 3, "", "bad transplant")
            return self.render(command, **kwargs)
        with patch("lumen.library.PipelineRegistry.darktable", return_value=pipeline), patch(
            "lumen.pipelines.subprocess.run", side_effect=render
        ):
            code, payload = self.post_json("/api/export", {"scope": "keepers", "profile": None})
            self.assertEqual(202, code, payload)
            finished = self.wait_job(payload["job_id"])
        self.assertEqual(("succeeded", {"exported": 1, "failed": 1, "skipped": 0}), (finished["status"], finished["result"]))
        self.assertEqual(1, len(finished["log_tail"]))
        self.assertTrue(finished["log_tail"][0].startswith("photo.jpg: "), finished["log_tail"])
        self.assertNotIn(str(self.root), json.dumps(finished))
        with Library(Settings(library_dir=self.root / "library")) as library:
            artifacts = library.catalog.list_artifacts()
        self.assertEqual(1, len(artifacts))
        self.assertTrue(Path(artifacts[0].path).is_file())

    def test_remove_group_returns_recovery_counts_and_preserves_original(self):
        source = self.root / "photo.jpg"
        before = source.read_bytes()
        code, payload = self.post_json("/api/groups/1/remove", {})
        self.assertEqual(200, code, payload)
        self.assertEqual(1, payload["photos_removed"])
        self.assertGreater(payload["files_removed"], 0)
        self.assertTrue(Path(payload["trash_path"]).is_dir())
        self.assertTrue(Path(payload["snapshot_path"]).is_file())
        self.assertEqual(before, source.read_bytes())
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertEqual([], library.list_groups())

    def test_photo_details_carry_import_warnings(self):
        code, payload = self.get_json("/api/photos/1")
        self.assertEqual(200, code)
        self.assertEqual([], payload["warnings"])
        with Library(Settings(library_dir=self.root / "library")) as library:
            library.catalog.append_event(1, "imported", {"raw_warning": "Sony reduced-size lossless raw; darktable cannot decode it"})
        self.assertEqual(["Sony reduced-size lossless raw; darktable cannot decode it"], self.get_json("/api/photos/1")[1]["warnings"])

    def test_javascript_burst_times_show_seconds_and_the_end_time(self):
        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        self.assertIn("second: '2-digit'", javascript)
        self.assertIn("group.ended_at", javascript)

    def test_javascript_astro_lights_leave_out_stack_frames(self):
        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        self.assertIn("(group?.photos || []).filter(photo => !photo.is_stack)", javascript)

    def test_javascript_inspector_explains_rank_within_burst(self):
        self.run_javascript_cleanup_regression("rank-explain")

    def test_javascript_inspector_shows_import_warnings(self):
        self.run_javascript_cleanup_regression("raw-warning")

    def test_split_route_moves_one_frame_into_its_own_burst(self):
        second = self.root / "second.jpg"
        Image.new("RGB", (40, 30), "blue").save(second)
        with Library(Settings(library_dir=self.root / "library")) as library:
            library.import_path(second)
            library.merge_groups([group["id"] for group in library.list_groups()])
            self.assertEqual(1, len(library.list_groups()))
        for path, payload in (("/api/photos/2/split", {"photo_id": 2}), ("/api/photos/99999/split", {})):
            with self.subTest(path=path, payload=payload):
                code, result = self.post_json(path, payload)
                self.assertEqual(400, code, result)
                self.assertIn("error", result)
                self.assertNotIn(str(self.root), result["error"])
        code, result = self.post_json("/api/photos/2/split", {})
        self.assertEqual(200, code, result)
        self.assertEqual({"photo_id": 2, "group_id": result["group_id"], "from_group_id": 1}, result)
        with Library(Settings(library_dir=self.root / "library")) as library:
            groups = library.list_groups()
            self.assertEqual([[1], [2]], sorted([photo["id"] for photo in group["photos"]] for group in groups))
        code, result = self.post_json("/api/photos/2/split", {})
        self.assertEqual((400, "photo 2 is already in a burst of its own"), (code, result["error"]))

    def import_two_bursts(self) -> dict[str, int]:
        """Frames 2 and 3, a minute apart in bursts of their own, with stored feature prints; returns {stem: group_id}."""
        from array import array
        for name, stamp in (("near1", "12:00:00"), ("near2", "12:01:00")):
            exif = Image.Exif(); exif[36867] = f"2026:10:21 {stamp}"
            Image.new("RGB", (40, 30), "blue" if name == "near1" else "red").save(self.root / f"{name}.jpg", exif=exif)
        with Library(Settings(library_dir=self.root / "library", near_duplicate_distance=0)) as library:
            for name in ("near1", "near2"):
                library.import_path(self.root / f"{name}.jpg")
            for photo_id in (2, 3):
                library.catalog.save_feature_print(photo_id, array("f", [photo_id, 0]).tobytes())
            return {Path(photo["path"]).stem: group["id"] for group in library.list_groups() for photo in group["photos"]}

    def test_belongs_with_route_returns_group_ids_only(self):
        groups = self.import_two_bursts()
        code, result = self.get_json("/api/photos/2/belongs-with?show_rejected=1")
        self.assertEqual(200, code, result)
        self.assertEqual({"photo_id": 2, "group_ids": [groups["near2"]]}, result)
        self.assertNotIn(str(self.root), json.dumps(result))
        code, result = self.get_json("/api/photos/2/belongs-with?nope=1")
        self.assertEqual(400, code, result)
        self.assertIn("error", result)
        code, result = self.get_json("/api/photos/99999/belongs-with")
        self.assertEqual((400, "unknown photo ID: 99999"), (code, result["error"]))

    def test_move_route_validates_and_moves(self):
        groups = self.import_two_bursts()
        target = groups["near2"]
        for path, payload in (("/api/photos/2/move", {}), ("/api/photos/2/move", {"group_id": str(target)}),
                              ("/api/photos/2/move", {"group_id": target, "x": 1}), ("/api/photos/2/move", {"group_id": 99999}),
                              ("/api/photos/99999/move", {"group_id": target})):
            with self.subTest(path=path, payload=payload):
                code, result = self.post_json(path, payload)
                self.assertEqual(400, code, result)
                self.assertIn("error", result)
                self.assertNotIn(str(self.root), result["error"])
        self.assertEqual(403, self.post_json("/api/photos/2/move", {"group_id": target}, headers={"Origin": "https://attacker.example"})[0])
        code, result = self.post_json("/api/photos/2/move", {"group_id": target})
        self.assertEqual(200, code, result)
        self.assertEqual({"photo_id", "group_id", "from_group_id", "automatic_pick_id"}, set(result))
        self.assertEqual((2, target, groups["near1"]), (result["photo_id"], result["group_id"], result["from_group_id"]))

    def test_burst_gap_route_validates_and_regroups(self):
        for index in (1, 2):  # three frames 1 s apart including the fixture frame's sibling
            exif = Image.Exif(); exif[36867] = f"2026:10:21 12:00:0{index}"
            Image.new("RGB", (40, 30), (80, 100, 120)).save(self.root / f"t{index}.jpg", exif=exif)
        with Library(Settings(library_dir=self.root / "library", near_duplicate_distance=0)) as library:
            library.import_path(self.root)
        self.assertEqual(2.0, self.get_json("/api/groups")[1]["burst_gap_seconds"])
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        self.assertIn('id="burst-gap" min="0.5" max="30"', html, "the slider travels the server's whole range")
        for payload in ({}, {"seconds": "2"}, {"seconds": 0}, {"seconds": 31}, {"seconds": 2, "extra": 1}):
            with self.subTest(payload=payload):
                self.assertEqual(400, self.post_json("/api/burst-gap", payload)[0])
        self.assertEqual(403, self.post_json("/api/burst-gap", {"seconds": 1}, headers={"Origin": "https://attacker.example"})[0])
        code, result = self.post_json("/api/burst-gap", {"seconds": 0.5})
        self.assertEqual((200, 0.5), (code, result["burst_gap_seconds"]), result)
        groups = self.get_json("/api/groups")[1]
        self.assertEqual(0.5, groups["burst_gap_seconds"])
        self.assertEqual(result["groups"], len(groups["groups"]))
        self.assertTrue(all(len(group["photos"]) == 1 for group in groups["groups"] if any(photo["name"].startswith("t") for photo in group["photos"])))
        self.assertEqual(200, self.post_json("/api/burst-gap", {"seconds": 5})[0])
        groups = self.get_json("/api/groups")[1]
        timed = [group for group in groups["groups"] if any(photo["name"].startswith("t") for photo in group["photos"])]
        self.assertEqual(1, len(timed))
        self.assertEqual(2, len(timed[0]["photos"]))

    def test_merge_route_validates_ids_and_merges_into_earliest_group(self):
        second = self.root / "second.jpg"
        Image.new("RGB", (40, 30), "blue").save(second)
        with Library(Settings(library_dir=self.root / "library")) as library:
            library.import_path(second)
        for payload in ({}, {"group_ids": [1]}, {"group_ids": [1, 1]}, {"group_ids": [1, "2"]}, {"group_ids": [1, True]},
                        {"group_ids": [1, 99999]}, {"group_ids": [1, 2], "extra": 1}, {"group_ids": "1,2"}, {"group_ids": [1, 0]}):
            with self.subTest(payload=payload):
                code, result = self.post_json("/api/groups/merge", payload)
                self.assertEqual(400, code, result)
                self.assertIn("error", result)
                self.assertNotIn(str(self.root), result["error"])
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertEqual(2, len(library.list_groups()))
        code, result = self.post_json("/api/groups/merge", {"group_ids": [2, 1]})
        self.assertEqual(200, code, result)
        self.assertEqual({"group_id": 1, "merged_group_ids": [2], "photo_count": 2, "automatic_pick_id": 1}, result)
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertEqual([[1, 2]], [sorted(photo["id"] for photo in group["photos"]) for group in library.list_groups()])

    def test_cleanup_rejects_unknown_group_and_nonempty_remove_payload(self):
        for path, payload in (("/api/groups/99999/remove", {}), ("/api/groups/1/remove", {"confirmation": "CLEAR"})):
            with self.subTest(path=path, payload=payload):
                code, result = self.post_json(path, payload)
                self.assertEqual(400, code)
                self.assertIn("error", result)
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertEqual(1, len(library.catalog.list_photos()))

    def test_cleanup_sqlite_delete_failure_returns_json_and_restores_workspace(self):
        settings = Settings(library_dir=self.root / "library")
        source = self.root / "photo.jpg"
        output = settings.output_dir / "completed.jpg"
        output.write_bytes(b"completed export")
        protected = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (source, output)}
        with Library(settings) as library:
            photo = library.catalog.get_photo(1)
            library.catalog.save_artifact(photo.id, source.name, photo.fingerprint, "jpeg", str(output), {}, "output")
            managed = {path: path.read_bytes() for path in (Path(photo.preview_path), *library.sidecars.paths(photo))}
            library.catalog.connection.execute("CREATE TRIGGER fail_cleanup AFTER DELETE ON photos BEGIN SELECT RAISE(ABORT, 'cleanup deletion failed'); END")
            library.catalog.connection.commit()
        for route, body in (("/api/groups/1/remove", {}), ("/api/library/clear", {"confirmation": "CLEAR"})):
            with self.subTest(route=route):
                code, payload = self.post_json(route, body)
                self.assertEqual(400, code)
                self.assertIn("cleanup deletion failed", payload["error"])
                self.assertTrue(payload["recovery_complete"])
                self.assertEqual([], payload["restoration_errors"])
                recovery = Path(payload["recovery_path"])
                self.assertTrue(recovery.is_dir())
                self.assertEqual(recovery / "catalog.sqlite3", Path(payload["snapshot_path"]))
                self.assertTrue(Path(payload["snapshot_path"]).is_file())
                self.assertEqual(managed, {path: path.read_bytes() for path in managed})
                with Library(settings) as library:
                    self.assertIsNotNone(library.get_photo(photo.id)["metrics"])
                    self.assertEqual([photo.id], library.keeper_ids())
                    self.assertEqual(photo.id, library.catalog.list_artifacts()[0].photo_id)
        self.assertEqual(protected, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in protected})

    def test_cleanup_compound_move_restore_failure_returns_json_recovery_context(self):
        settings = Settings(library_dir=self.root / "library")
        with Library(settings) as library:
            photo = library.catalog.get_photo(1)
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
            code, payload = self.post_json("/api/library/clear", {"confirmation": "CLEAR"})
        self.assertEqual(400, code)
        self.assertIn("staging move failed", payload["error"])
        self.assertFalse(payload["recovery_complete"])
        self.assertTrue(any("preview restore failed" in error for error in payload["restoration_errors"]))
        recovery = Path(payload["recovery_path"])
        self.assertEqual(before, (recovery / "files" / "previews" / preview.name).read_bytes())
        self.assertTrue(Path(payload["snapshot_path"]).is_file())
        self.assertTrue(sidecar.is_file())
        with Library(settings) as library:
            self.assertIsNotNone(library.get_photo(photo.id)["metrics"])

    def test_cleared_routes_count_and_remove_previously_cleared_frames(self):
        self.assertEqual((200, {"frames": 0, "batches": 0, "seed": {"snapshots": 0, "skipped": 0, "added": 0}}),
                         self.get_json("/api/library/cleared"))
        self.assertEqual(400, self.post_json("/api/library/remove-cleared", {})[0])
        with Library(Settings(library_dir=self.root / "library")) as library:
            fingerprint = library.catalog.get_photo(1).fingerprint
            library.catalog.record_cleared([fingerprint], "2026-10-23T00:00:00+00:00")
        code, payload = self.get_json("/api/library/cleared")
        self.assertEqual((200, {"frames": 1, "batches": 1}), (code, {key: payload[key] for key in ("frames", "batches")}))
        self.assertNotIn(fingerprint, json.dumps(payload))
        code, result = self.post_json("/api/library/remove-cleared", {"x": 1})
        self.assertEqual(400, code, result)
        code, result = self.post_json("/api/library/remove-cleared", {})
        self.assertEqual(200, code, result)
        self.assertEqual(1, result["photos_removed"])
        self.assertTrue(Path(result["snapshot_path"]).is_file())
        code, result = self.post_json("/api/library/remove-cleared", {})
        self.assertEqual((400, "no previously cleared frames in the catalog"), (code, result["error"]))
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertEqual([], library.catalog.list_photos())

    def test_clear_requires_exact_confirmation_then_returns_recovery_paths(self):
        for payload in ({}, {"confirmation": "clear"}, {"confirmation": "CLEAR "}, {"confirmation": None}, {"confirmation": True}, {"confirmation": ["CLEAR"]}):
            with self.subTest(payload=payload):
                code, result = self.post_json("/api/library/clear", payload)
                self.assertEqual(400, code)
                self.assertIn("error", result)
                with Library(Settings(library_dir=self.root / "library")) as library:
                    self.assertEqual(1, len(library.catalog.list_photos()))
        code, payload = self.post_json("/api/library/clear", {"confirmation": "CLEAR"})
        self.assertEqual(200, code)
        self.assertEqual(1, payload["photos_removed"])
        self.assertTrue(Path(payload["snapshot_path"]).is_file())

    def test_new_mutations_reject_cross_origin_and_host_before_reading_body(self):
        routes = (
            "/api/export", "/api/groups/1/remove", "/api/library/clear", "/api/browse-xmp",
            "/api/outputs/reveal", "/api/photos/1/crop", "/api/photos/1/crop/clear",
            "/api/photos/1/composition-review", "/api/astro/jobs", "/api/astro/jobs/1/run", "/api/astro/jobs/1/cancel",
            "/api/import", "/api/photos/tag-all", "/api/jobs/1/cancel", "/api/groups/merge", "/api/groups/1/triage", "/api/photos/assist",
            "/api/vocabulary/forget", "/api/search/expand", "/api/library/remove-cleared", "/api/photos/1/place",
            "/api/photos/1/develop/suggest", "/api/photos/1/location", "/api/photos/1/split", "/api/photos/1/straighten-auto",
        )
        headers = ({"Origin": "https://attacker.example"}, {"Host": f"attacker.example:{self.server.server_port}"})
        with patch("lumen.web.subprocess.run", side_effect=AssertionError("macOS tool invoked")):
            for route in routes:
                for header in headers:
                    with self.subTest(route=route, header=header):
                        code, payload = self.post_json(route, None, headers=header, raw=b"invalid json")
                        self.assertEqual(403, code)
                        self.assertIn("cross-origin", payload["error"])
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertEqual(1, len(library.catalog.list_photos()))
            self.assertEqual([], library.catalog.list_artifacts())

    def test_new_mutations_reject_nonobject_and_malformed_json(self):
        for route in (
            "/api/export", "/api/groups/1/remove", "/api/library/clear", "/api/browse-xmp",
            "/api/outputs/reveal", "/api/photos/1/crop", "/api/photos/1/crop/clear",
            "/api/photos/1/composition-review", "/api/astro/jobs", "/api/astro/jobs/1/run", "/api/astro/jobs/1/cancel",
            "/api/import", "/api/photos/tag-all", "/api/jobs/1/cancel", "/api/groups/merge", "/api/groups/1/triage", "/api/photos/assist",
            "/api/vocabulary/forget", "/api/search/expand", "/api/library/remove-cleared", "/api/photos/1/place",
            "/api/photos/1/develop/suggest", "/api/photos/1/location", "/api/photos/1/split", "/api/photos/1/straighten-auto",
        ):
            for raw in (b"[]", b"null", b"{", b""):
                with self.subTest(route=route, raw=raw):
                    code, payload = self.post_json(route, None, raw=raw)
                    self.assertEqual(400, code)
                    self.assertIn("error", payload)

    def test_finishing_tabs_have_accessible_controls_and_separate_cleanup(self):
        with urllib.request.urlopen(self.base + "/", timeout=3) as response:
            parser = LandmarkParser()
            parser.feed(response.read().decode())
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        tabs = [node for node in parser.nodes if node["attrs"].get("role") == "tab" and by_id["loupe"] not in node["parents"] and by_id["settings-panel"] not in node["parents"]]
        self.assertEqual(["Add photos", "Review", "Assist", "Astro", "Map", "Export", "Clear", "⚙ Settings"], [node["text"].strip() for node in tabs], "tabs follow the workflow, Settings set apart at the end")
        self.assertTrue(any(node["attrs"].get("role") == "tablist" and node["attrs"].get("aria-label") for node in parser.nodes))
        for tab in tabs:
            self.assertEqual("button", tab["tag"])
            default = tab["text"].strip() == "Add photos"  # the markup default; the first load folds it away when the catalog has frames
            self.assertEqual(str(default).lower(), tab["attrs"]["aria-selected"])
            self.assertEqual("0" if default else "-1", tab["attrs"].get("tabindex"))
            panel = by_id[tab["attrs"]["aria-controls"]]
            self.assertEqual("tabpanel", panel["attrs"].get("role"))
            self.assertEqual(tab["attrs"]["id"], panel["attrs"].get("aria-labelledby"))
            self.assertEqual(not default, "hidden" in panel["attrs"])
        assist_ids = ["assist-keepers", "tag-keepers", "redo-keepers", "tag-all", "retag-all", "vocabulary-panel", "write-digest", "digest-result"]
        self.assertEqual(assist_ids, [node["attrs"]["id"] for node in parser.nodes if node["attrs"].get("id") in assist_ids], "Assist holds them in this order")
        for name in assist_ids:
            self.assertIn(by_id["assist-panel"], by_id[name]["parents"], f"{name} lives in the Assist tab")
            self.assertNotIn(by_id["export-panel"], by_id[name]["parents"], f"{name} left the Export tab")
        for name in ("ingest-panel", "import-panel"):
            self.assertIn(by_id["add-panel"], by_id[name]["parents"])
            self.assertNotIn("role", by_id[name]["attrs"], "the add-source radios, not the tablist, show these sections")
        self.assertEqual(("fieldset", "segmented"), (by_id["add-source"]["tag"], by_id["add-source"]["attrs"].get("class")))
        radios = [node for node in parser.nodes if node["attrs"].get("name") == "add-source"]
        self.assertEqual([("ingest", False), ("import", True)], [(node["attrs"]["value"], "checked" in node["attrs"]) for node in radios])
        for radio, label in zip(radios, ("Still on the memory card", "Already on a drive")):
            self.assertTrue(any(node["tag"] == "label" and node["text"].strip() == label for node in radio["parents"]), label)
        self.assertEqual((True, False), ("hidden" in by_id["ingest-panel"]["attrs"], "hidden" in by_id["import-panel"]["attrs"]))
        for node in parser.nodes:
            if node["tag"] == "button":
                self.assertIn(node["attrs"].get("type"), {"button", "submit"})
        field = by_id["clear-confirmation"]
        self.assertEqual("input", field["tag"])
        self.assertTrue(any(node["tag"] == "label" and node["attrs"].get("for") == "clear-confirmation" and node["text"].strip() for node in parser.nodes))
        self.assertTrue(by_id[field["attrs"]["aria-describedby"]]["text"].strip())
        for name in ("system-status", "compose-status", "export-status", "astro-status", "clear-status", "import-status"):
            self.assertEqual("polite", by_id[name]["attrs"].get("aria-live"))
        self.assertEqual("assertive", by_id["announcer"]["attrs"].get("aria-live"))
        export = by_id["export-controls"]
        for name in ("remove-group", "remove-cleared", "clear-workspace"):
            self.assertNotIn(export, by_id[name]["parents"])
            self.assertIn(by_id["clear-panel"], by_id[name]["parents"])

    def test_map_tab_has_a_panel_canvas_and_status(self):
        with urllib.request.urlopen(self.base + "/", timeout=3) as response:
            parser = LandmarkParser()
            parser.feed(response.read().decode())
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        self.assertTrue(any(node["attrs"].get("role") == "tab" and node["attrs"].get("aria-controls") == "map-panel" for node in parser.nodes))
        self.assertEqual("tabpanel", by_id["map-panel"]["attrs"].get("role"))
        self.assertEqual(("canvas", "img"), (by_id["map-canvas"]["tag"], by_id["map-canvas"]["attrs"].get("role")))
        self.assertEqual("status", by_id["map-status"]["attrs"].get("role"))
        for name in ("map-canvas", "map-status", "map-overlays", "map-overlay-file", "map-unfixed", "map-geotag-form", "map-frames",
                     "map-show-all", "map-card", "map-style"):
            self.assertIn(by_id["map-panel"], by_id[name]["parents"])
        self.assertEqual("select", by_id["map-style"]["tag"])
        styles = [node["attrs"].get("value") for node in parser.nodes if node["tag"] == "option" and by_id["map-style"] in node["parents"]]
        self.assertEqual(["workbench", "natural-dark", "natural-light"], styles)
        show_all = by_id["map-show-all"]
        self.assertEqual(("button", "button", True), (show_all["tag"], show_all["attrs"].get("type"), "hidden" in show_all["attrs"]))
        card = by_id["map-card"]
        self.assertEqual(("dialog", "false", True), (card["attrs"].get("role"), card["attrs"].get("aria-modal"), "hidden" in card["attrs"]))
        self.assertTrue(any(node["tag"] == "button" and card in node["parents"] for node in parser.nodes))
        scopes = [node for node in parser.nodes if node["tag"] == "input" and node["attrs"].get("name") == "map-scope"]
        self.assertEqual(["shown", "all", "ever"], [node["attrs"]["value"] for node in scopes])
        self.assertTrue(any(node["tag"] == "label" and node["text"].strip() == "Everything ever imported" for node in scopes[2]["parents"]))

    def test_refine_route_scope_validation_and_unavailable_darktable_reason(self):
        with patch("lumen.library.find_tool", return_value=None):
            self.assertEqual((400, {"error": "darktable-cli is unavailable"}), self.post_json("/api/previews/refine", {"scope": "all"}))
        with patch("lumen.library.find_tool", return_value=write_fake_darktable(self.root)):
            for payload in ({}, {"scope": "everything"}, {"scope": "group"}, {"scope": "group", "group_id": "1"},
                            {"scope": "group", "group_id": True}, {"scope": "group", "group_id": 1, "extra": 1},
                            {"scope": "group", "group_id": 999}, {"scope": "all", "group_id": 1},
                            {"scope": "filtered", "bogus": "1"}, {"scope": "filtered", "min_rating": 3},
                            {"scope": "filtered", "min_rating": "9"}, {"scope": "filtered", "date_from": "2026-13-01"},
                            {"scope": "filtered", "group_id": 1}):
                with self.subTest(payload=payload):
                    code, body = self.post_json("/api/previews/refine", payload)
                    self.assertEqual(400, code, body)
                    self.assertIsInstance(body["error"], str)
                    self.assertNotIn(str(self.root), json.dumps(body))
            self.assertEqual(400, self.post_json("/api/previews/refine", None, raw=b"[]")[0])
            self.assertEqual(403, self.post_json("/api/previews/refine", {"scope": "all"}, headers={"Origin": "http://evil.example"})[0])
            self.assertEqual([], self.get_json("/api/jobs")[1]["jobs"], "rejected requests never create a job")
            code, started = self.post_json("/api/previews/refine", {"scope": "filtered", "camera": "nobody"})
            self.assertEqual((202, "refine_previews"), (code, started["kind"]))
            self.assertEqual({"refined": 0, "skipped": 0, "failed": 0}, self.wait_job(started["job_id"])["result"])
            code, started = self.post_json("/api/previews/refine", {"scope": "all"})
            self.assertEqual(202, code, started)
            finished = self.wait_job(started["job_id"])
        self.assertEqual(("succeeded", {"refined": 1, "skipped": 0, "failed": 0}), (finished["status"], finished["result"]))
        with Library(Settings(library_dir=self.root / "library")) as library:
            fingerprint = library.catalog.list_photos()[0].fingerprint
        for body in (started, finished):
            self.assertNotIn(str(self.root), json.dumps(body))
            self.assertNotIn(fingerprint, json.dumps(body))

    def preview_version(self, kind):
        with Library(Settings(library_dir=self.root / "library")) as library:
            photo = library.catalog.list_photos()[0]
            return f"{photo.fingerprint[:16]}-{kind}-{Path(photo.preview_path).stat().st_mtime_ns}"

    def test_preview_url_version_changes_after_refinement_and_cards_show_refined_mark(self):
        with Library(Settings(library_dir=self.root / "library")) as library:
            version = self.preview_version("embedded")
            group_id = library.list_groups()[0]["id"]
        before = self.get_json("/api/groups")[1]["groups"][0]["photos"][0]
        self.assertEqual((f"/preview/1?v={version}", "embedded"), (before["preview_url"], before["preview_kind"]))
        with patch("lumen.library.find_tool", return_value=write_fake_darktable(self.root)):
            code, started = self.post_json("/api/previews/refine", {"scope": "group", "group_id": group_id})
            self.assertEqual(202, code, started)
            self.assertEqual("succeeded", self.wait_job(started["job_id"])["status"])
        refined_url = f"/preview/1?v={self.preview_version('refined')}"
        after = self.get_json("/api/groups")[1]["groups"][0]["photos"][0]
        self.assertEqual((refined_url, "refined"), (after["preview_url"], after["preview_kind"]))
        photo = self.get_json("/api/photos/1")[1]["photo"]
        self.assertEqual((refined_url, "refined"), (photo["preview_url"], photo["preview_kind"]))
        with patch("lumen.library.read_image_dimensions", return_value=(4000, 3000)), patch(
            "lumen.library.analyze_subject_regions", return_value=None
        ):
            self.assertEqual(refined_url, self.get_json("/api/photos/1/crops")[1]["preview_url"])
        with urllib.request.urlopen(self.base + refined_url, timeout=3) as response:
            with Image.open(BytesIO(response.read())) as preview:
                self.assertEqual(2048, max(preview.size))
        self.run_javascript_cleanup_regression("refine")

    def test_preview_url_changes_after_a_develop_save(self):
        """A second develop save keeps the fingerprint and the kind, so only the file's mtime can bust the tile."""
        def render(source, destination, executable, *, settings=None, long_edge=0,
                   image_format="tiff16", histogram=False, runner=None):
            Image.effect_noise((2048, 1536), 64).convert("RGB").save(destination, format="JPEG", quality=95)
            return DevelopRender(path=Path(destination), width=2048, height=1536, histogram={}, defaults={}, supported={"lens_correction": False},
                                 neutral_temperature=5500.0, neutral_tint=0.0)

        seen = []
        with Library(Settings(library_dir=self.root / "library")) as library:
            photo_id = library.catalog.list_photos()[0].id
            with patch("lumen.library.render_raw", side_effect=render):
                for exposure in (0.5, 1.0):
                    library.save_develop(photo_id, DevelopSettings({"exposure_ev": exposure}))
                    tile = self.get_json("/api/groups")[1]["groups"][0]["photos"][0]
                    frame = self.get_json("/api/photos/1")[1]["photo"]
                    self.assertEqual(tile["preview_url"], frame["preview_url"], "sheet and inspector agree")
                    seen.append(tile["preview_url"])

        keys = [url.split("?v=")[1].split("-") for url in seen]
        self.assertEqual([key[:2] for key in keys[:1]], [key[:2] for key in keys[1:]],
                         "fingerprint and kind are identical, so only the mtime can bust the tile")
        self.assertEqual(["developed", "developed"], [key[1] for key in keys])
        self.assertGreater(int(keys[1][2]), int(keys[0][2]), "the preview file's mtime advanced")
        self.assertNotEqual(seen[0], seen[1], "the second save of an already-developed frame still busts the tile")

    def test_crop_api_returns_safe_candidates_and_active_edit(self):
        with patch("lumen.library.read_image_dimensions", return_value=(4000, 3000)), patch(
            "lumen.library.analyze_subject_regions", return_value=None
        ):
            with urllib.request.urlopen(self.base + "/api/photos/1/crops", timeout=3) as response:
                payload = json.load(response)
            self.assertEqual(1, payload["photo_id"])
            self.assertRegex(payload["preview_url"], r"^/preview/1\?v=[0-9a-f]{16}-embedded-\d+$")
            self.assertIsNone(payload["active_crop"])
            self.assertGreaterEqual(len(payload["candidates"]), 2)
            self.assertEqual("original", payload["candidates"][0]["kind"])
            self.assertEqual("centered-fallback", payload["candidates"][1]["kind"])
            self.assertEqual("8.003241 MP remaining; below 12 MP", payload["candidates"][1]["resolution_warning"])
            self.assertNotIn("path", json.dumps(payload))
            self.assertNotIn("fingerprint", json.dumps(payload))
            candidate = next(item for item in payload["candidates"] if item["kind"] != "original")
            code, chosen = self.post_json("/api/photos/1/crop", {"candidate_id": candidate["id"]})
            self.assertEqual(200, code, chosen)
            self.assertEqual(candidate["id"], chosen["candidate_id"])
            with urllib.request.urlopen(self.base + "/api/photos/1/crops", timeout=3) as response:
                refreshed = json.load(response)
            self.assertEqual(candidate["id"], refreshed["active_crop"]["candidate_id"])
            code, cleared = self.post_json("/api/photos/1/crop/clear", {})
            self.assertEqual((200, {"photo_id": 1, "active_crop": None, "preview_url": payload["preview_url"]}), (code, cleared))

    def test_manual_crop_route_accepts_rect_and_rejects_bad_shapes(self):
        with patch("lumen.library.read_image_dimensions", return_value=(6000, 4000)), patch(
            "lumen.library.analyze_subject_regions", return_value=None
        ):
            payload = self.get_json("/api/photos/1/crops")[1]
            self.assertEqual((6000, 4000), (payload["source_width"], payload["source_height"]))
            self.assertIs(int, type(payload["source_width"]))
            rect = {"left": .1, "top": .1, "width": .8, "height": .8}
            invalid = (
                {"candidate_id": "crop-manual", "rect": {"left": .1, "top": .1, "width": .8}, "aspect": "free"},
                {"candidate_id": "crop-manual", "rect": {**rect, "width": "0.8"}, "aspect": "free"},
                {"candidate_id": "crop-manual", "rect": {**rect, "width": True}, "aspect": "free"},
                {"candidate_id": "crop-manual", "rect": rect, "aspect": "7:3"},
                {"candidate_id": "crop-manual", "rect": rect, "aspect": "free", "author": "vision"},
                {"candidate_id": "crop-manual", "rect": {**rect, "depth": 1}, "aspect": "free"},
                {"candidate_id": "crop-manual", "rect": rect},
                {"candidate_id": "crop-manual"},
            )
            for body in invalid:
                with self.subTest(body=body):
                    code, result = self.post_json("/api/photos/1/crop", body)
                    self.assertEqual(400, code, result)
                    self.assertIn("error", result)
            code, result = self.post_json("/api/photos/1/crop", {"candidate_id": "crop-manual", "rect": {**rect, "width": .3, "height": .3}, "aspect": "free"})
            self.assertEqual(200, code, result)  # a tight crop is the photographer's call; no resolution floor
            code, chosen = self.post_json("/api/photos/1/crop", {"candidate_id": "crop-manual", "rect": rect, "aspect": "4:5"})
            self.assertEqual(200, code, chosen)
            self.assertEqual(("crop-manual", "photographer", "4:5"), (chosen["candidate_id"], chosen["author"], chosen["aspect"]))
            active = self.get_json("/api/photos/1/crops")[1]["active_crop"]
            self.assertEqual("crop-manual", active["candidate_id"])
            self.assertEqual(rect, active["rect"])
            generated = next(item for item in payload["candidates"] if item["kind"] != "original")
            code, chosen = self.post_json("/api/photos/1/crop", {"candidate_id": generated["id"]})
            self.assertEqual((200, generated["id"]), (code, chosen["candidate_id"]))

    def test_a_selected_crop_versions_the_preview_url_and_crops_the_thumbnail(self):
        """The contact sheet shows what export will bake in: the thumb follows the crop and its URL busts the cache."""
        def thumb_size(url):
            with urllib.request.urlopen(self.base + url.replace("/preview/", "/thumb/"), timeout=3) as response:
                with Image.open(BytesIO(response.read())) as image:
                    return image.size

        before = self.get_json("/api/groups")[1]["groups"][0]["photos"][0]["preview_url"]
        whole = thumb_size(before)
        with patch("lumen.library.read_image_dimensions", return_value=(6000, 4000)), patch(
            "lumen.library.analyze_subject_regions", return_value=None
        ):
            code, chosen = self.post_json("/api/photos/1/crop", {"candidate_id": "crop-manual", "aspect": "free",
                                                                 "rect": {"left": .25, "top": 0, "width": .5, "height": 1}})
        self.assertEqual(200, code, chosen)
        after = self.get_json("/api/groups")[1]["groups"][0]["photos"][0]["preview_url"]
        self.assertNotEqual(before, after)
        self.assertEqual(after, chosen["preview_url"])
        self.assertEqual(after, self.get_json("/api/photos/1")[1]["photo"]["preview_url"])
        width, height = thumb_size(after)
        self.assertAlmostEqual(whole[0] / 2 / whole[1], width / height, places=1)
        code, cleared = self.post_json("/api/photos/1/crop/clear", {})
        self.assertEqual((200, before), (code, cleared["preview_url"]))
        self.assertEqual(whole, thumb_size(before))

    def test_manual_crop_route_snaps_edge_overshoot_rounds_halves_up_and_rejects_nan(self):
        with patch("lumen.library.read_image_dimensions", return_value=(4096, 3999)), patch(
            "lumen.library.analyze_subject_regions", return_value=None
        ):
            flush = {"left": .5, "top": 0, "width": .5 + 2 ** -52, "height": 1}  # an edge-flush drag one float step past 1
            self.assertEqual(1 + 2 ** -52, flush["left"] + flush["width"])
            code, chosen = self.post_json("/api/photos/1/crop", {"candidate_id": "crop-manual", "rect": flush, "aspect": "free"})
            self.assertEqual(200, code, chosen)
            self.assertEqual(.5, self.get_json("/api/photos/1/crops")[1]["active_crop"]["rect"]["width"])
            # 2000.5 x 3999 source px: half up, as the browser's Math.round, keeps 2001 x 3999 = 8,001,999 px.
            half = {"left": 0, "top": 0, "width": 2000.5 / 4096, "height": 1}
            code, chosen = self.post_json("/api/photos/1/crop", {"candidate_id": "crop-manual", "rect": half, "aspect": "free"})
            self.assertEqual(200, code, chosen)
            for value in ("NaN", "Infinity"):
                with self.subTest(value=value):
                    raw = ('{"candidate_id": "crop-manual", "rect": {"left": 0, "top": 0, "width": %s, "height": 1}, "aspect": "free"}' % value).encode()
                    code, result = self.post_json("/api/photos/1/crop", None, raw=raw)
                    self.assertEqual(400, code, result)
                    self.assertIn("error", result)

    def test_crop_mutations_reject_invalid_stale_original_and_extra_fields_without_change(self):
        with patch("lumen.library.read_image_dimensions", return_value=(4000, 3000)) as dimensions, patch(
            "lumen.library.analyze_subject_regions", return_value=None
        ):
            with urllib.request.urlopen(self.base + "/api/photos/1/crops", timeout=3) as response:
                candidate = next(item for item in json.load(response)["candidates"] if item["kind"] != "original")
            self.assertEqual(200, self.post_json("/api/photos/1/crop", {"candidate_id": candidate["id"]})[0])
            invalid = (
                {}, {"candidate_id": None}, {"candidate_id": 1}, {"candidate_id": "crop-original"},
                {"candidate_id": "crop-0000000000000000"},
                {"candidate_id": candidate["id"], "author": "omlx-assisted"},
            )
            for payload in invalid:
                with self.subTest(payload=payload):
                    code, result = self.post_json("/api/photos/1/crop", payload)
                    self.assertEqual(400, code)
                    self.assertIn("error", result)
            dimensions.return_value = (5000, 3000)
            code, result = self.post_json("/api/photos/1/crop", {"candidate_id": candidate["id"]})
            self.assertEqual(400, code, result)
            self.assertIn("error", result)
            dimensions.return_value = (4000, 3000)
            for route, payload in (
                ("/api/photos/1/crop/clear", {"candidate_id": candidate["id"]}),
                ("/api/photos/1/composition-review", {"candidate_id": candidate["id"]}),
            ):
                code, result = self.post_json(route, payload)
                self.assertEqual(400, code)
                self.assertIn("error", result)
            with Library(Settings(library_dir=self.root / "library")) as library:
                self.assertEqual(candidate["id"], library.catalog.get_crop(1).candidate_id)

    def test_composition_review_is_advisory_and_never_exposes_raw_response(self):
        class Tagger:
            model = "local-vision"

            def review_composition(self, original, candidates):
                return CompositionReview(candidates[0][0], "The original keeps useful context.", 0.75)

        with patch("lumen.library.OmlxTagger", return_value=Tagger()), patch("lumen.library.get_server_status", return_value=REVIEW_LOADED):
            code, payload = self.post_json("/api/photos/1/composition-review", {})
        self.assertEqual(200, code, payload)
        self.assertEqual({"candidate_id", "rationale", "confidence"}, set(payload))
        self.assertEqual("crop-original", payload["candidate_id"])
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertIsNone(library.catalog.get_crop(1))

    def test_crops_payload_carries_the_stored_review_only_while_its_candidate_exists(self):
        class Tagger:
            model = "local-vision"

            def review_composition(self, original, candidates):
                return CompositionReview(candidates[0][0], "The original keeps useful context.", 0.75)

        code, crops = self.get_json("/api/photos/1/crops")
        self.assertEqual(200, code, crops)
        self.assertIsNone(crops["review"])
        with patch("lumen.library.OmlxTagger", return_value=Tagger()), patch("lumen.library.get_server_status", return_value=REVIEW_LOADED):
            self.assertEqual(200, self.post_json("/api/photos/1/composition-review", {})[0])
        code, crops = self.get_json("/api/photos/1/crops")
        self.assertEqual({"candidate_id": "crop-original", "rationale": "The original keeps useful context.",
                          "confidence": 0.75}, crops["review"])
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertIsNone(library.latest_composition_review(1, ["nope"]))

    def test_composition_review_failure_is_json_and_preserves_active_crop(self):
        class BrokenTagger:
            model = "local-vision"

            def review_composition(self, original, candidates):
                raise OmlxError("vision model unavailable")

        with patch("lumen.library.read_image_dimensions", return_value=(4000, 3000)), patch(
            "lumen.library.analyze_subject_regions", return_value=None
        ):
            with urllib.request.urlopen(self.base + "/api/photos/1/crops", timeout=3) as response:
                candidate = next(item for item in json.load(response)["candidates"] if item["kind"] != "original")
            self.assertEqual(200, self.post_json("/api/photos/1/crop", {"candidate_id": candidate["id"]})[0])
            with patch("lumen.library.OmlxTagger", return_value=BrokenTagger()), patch("lumen.library.get_server_status", return_value=REVIEW_LOADED):
                code, payload = self.post_json("/api/photos/1/composition-review", {})
        self.assertEqual(400, code, payload)
        self.assertEqual("local composition review is unavailable for this photo", payload["error"])
        self.assertNotIn("raw_response", payload)
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertEqual(candidate["id"], library.catalog.get_crop(1).candidate_id)

    def test_develop_suggest_is_advisory_and_validates_its_payload(self):
        class Tagger:
            model, role = "local-vision", "review"

            def suggest_develop(self, preview, *, settings, histogram_note, feedback=None):
                self.feedback = feedback
                return DevelopAdvice({"exposure_ev": 0.4}, "Nothing in the frame reaches white.", '{"secret": 1}')

        tagger = Tagger()
        render = lambda source, destination, executable, **kwargs: (
            Image.new("RGB", (64, 48), (90, 90, 90)).save(destination, format="JPEG"),
            DevelopRender(path=Path(destination), width=64, height=48, histogram={}, defaults={},
                          supported={"lens_correction": False}, neutral_temperature=5500.0, neutral_tint=0.0))[1]
        with patch("lumen.library.render_raw", side_effect=render), patch(
                "lumen.library.OmlxTagger", return_value=tagger), patch(
                "lumen.library.get_server_status", return_value=REVIEW_LOADED):
            code, payload = self.post_json("/api/photos/1/develop/suggest",
                                           {"settings": {"contrast": 0.6}, "feedback": "too warm"})
            self.assertEqual(200, code, payload)
            self.assertEqual({"settings", "rationale"}, set(payload), "no raw model output reaches the browser")
            self.assertEqual({"exposure_ev": 0.4}, payload["settings"])
            self.assertEqual("too warm", tagger.feedback)

            for bad in ({"settings": {}}, {"feedback": None}, {"settings": {}, "feedback": 3},
                        {"settings": {}, "feedback": "x" * 201}, {"settings": {"vibrance": 1}, "feedback": None},
                        {"settings": [], "feedback": None}, {"settings": {}, "feedback": None, "long_edge": 512}):
                with self.subTest(bad=bad):
                    code, result = self.post_json("/api/photos/1/develop/suggest", bad)
                    self.assertEqual(400, code, result)
                    self.assertIn("error", result)

        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertIsNone(library.develop_for(1), "a suggestion saves nothing")

    def test_photo_payload_carries_the_last_develop_advice(self):
        class Tagger:
            model, role = "local-vision", "review"

            def suggest_develop(self, preview, *, settings, histogram_note, feedback=None):
                return DevelopAdvice({"exposure_ev": 0.5}, "lift", '{"secret": 1}')

        render = lambda source, destination, executable, **kwargs: (
            Image.new("RGB", (64, 48), (90, 90, 90)).save(destination, format="JPEG"),
            DevelopRender(path=Path(destination), width=64, height=48, histogram={}, defaults={},
                          supported={"lens_correction": False}, neutral_temperature=5500.0, neutral_tint=0.0))[1]
        self.assertIsNone(self.get_json("/api/photos/1")[1]["advice"])
        with patch("lumen.library.render_raw", side_effect=render), patch(
                "lumen.library.OmlxTagger", return_value=Tagger()), patch(
                "lumen.library.get_server_status", return_value=REVIEW_LOADED):
            code, payload = self.post_json("/api/photos/1/develop/suggest", {"settings": {}, "feedback": None})
        self.assertEqual(200, code, payload)
        advice = self.get_json("/api/photos/1")[1]["advice"]
        self.assertEqual({"settings": {"exposure_ev": 0.5}, "rationale": "lift"}, advice)

    def test_develop_suggest_failure_is_json_without_the_model_text(self):
        class BrokenTagger:
            model, role = "local-vision", "review"

            def suggest_develop(self, preview, *, settings, histogram_note, feedback=None):
                raise OmlxError("oMLX did not return valid JSON: Expecting value")

        render = lambda source, destination, executable, **kwargs: (
            Image.new("RGB", (64, 48), (90, 90, 90)).save(destination, format="JPEG"),
            DevelopRender(path=Path(destination), width=64, height=48, histogram={}, defaults={},
                          supported={"lens_correction": False}, neutral_temperature=5500.0, neutral_tint=0.0))[1]
        with patch("lumen.library.render_raw", side_effect=render), patch(
                "lumen.library.OmlxTagger", return_value=BrokenTagger()), patch(
                "lumen.library.get_server_status", return_value=REVIEW_LOADED):
            code, payload = self.post_json("/api/photos/1/develop/suggest", {"settings": {}, "feedback": None})
        self.assertEqual(400, code, payload)
        self.assertNotIn("raw_response", payload)
        self.assertNotIn(str(self.root), payload["error"])

    def test_crop_routes_report_unknown_photos_as_json(self):
        for method, path, payload in (
            ("GET", "/api/photos/999/crops", None),
            ("POST", "/api/photos/999/crop", {"candidate_id": "crop-0000000000000000"}),
            ("POST", "/api/photos/999/crop/clear", {}),
            ("POST", "/api/photos/999/composition-review", {}),
        ):
            with self.subTest(path=path):
                if method == "GET":
                    request = urllib.request.Request(self.base + path)
                    try:
                        response = urllib.request.urlopen(request, timeout=3)
                    except urllib.error.HTTPError as error:
                        response = error
                    with response:
                        self.assertEqual(400, response.code)
                        self.assertIn("error", json.load(response))
                else:
                    code, result = self.post_json(path, payload)
                    self.assertEqual(400, code)
                    self.assertIn("error", result)

    def test_crop_errors_never_expose_source_or_preview_paths(self):
        source = self.root / "photo.jpg"
        preview = None
        with patch("lumen.library.read_image_dimensions", return_value=(4000, 3000)), patch(
            "lumen.library.analyze_subject_regions", return_value=None
        ):
            with urllib.request.urlopen(self.base + "/api/photos/1/crops", timeout=3) as response:
                candidate = next(item for item in json.load(response)["candidates"] if item["kind"] != "original")
            self.assertEqual(200, self.post_json("/api/photos/1/crop", {"candidate_id": candidate["id"]})[0])
        with Library(Settings(library_dir=self.root / "library")) as library:
            preview = Path(library.catalog.get_photo(1).preview_path)
        source.unlink()

        requests = []
        try:
            requests.append(("GET", "/api/photos/1/crops", None, "crop choices are unavailable for this photo"))
            requests.append(("POST", "/api/photos/1/crop", {"candidate_id": candidate["id"]}, "crop could not be selected for this photo"))
            requests.append(("POST", "/api/photos/1/composition-review", {}, "local composition review is unavailable for this photo"))
            for method, path, body, message in requests:
                with self.subTest(path=path), patch("lumen.library.get_server_status", return_value=REVIEW_LOADED):
                    if method == "POST":
                        code, payload = self.post_json(path, body)
                    else:
                        try:
                            response = urllib.request.urlopen(self.base + path, timeout=3)
                        except urllib.error.HTTPError as error:
                            response = error
                        with response:
                            code, payload = response.code, json.load(response)
                    self.assertEqual(400, code)
                    self.assertEqual(message, payload["error"])
                    rendered = json.dumps(payload)
                    self.assertNotIn(source.name, rendered)
                    self.assertNotIn(str(source.parent), rendered)
                    self.assertNotIn(str(preview), rendered)

            with patch("lumen.web.Library.clear_crop", side_effect=OSError(str(preview))):
                code, payload = self.post_json("/api/photos/1/crop/clear", {})
            self.assertEqual(400, code)
            self.assertEqual("crop could not be cleared for this photo", payload["error"])
            self.assertNotIn(str(preview), json.dumps(payload))
        finally:
            Image.new("RGB", (120, 90), (80, 100, 120)).save(source)

    def test_frame_viewport_hugs_a_fitted_image(self):
        static = Path(__file__).resolve().parents[1] / "src" / "lumen" / "static"
        styles, javascript = (static / "styles.css").read_text(), (static / "app.js").read_text()
        # No dark band under a landscape frame: the viewport is only as tall as the fitted image, up to its cap.
        self.assertRegex(styles, r"#loupe \.loupe-viewport:has\(> img\.fit\)\s*\{[^}]*height:\s*auto[^}]*max-height:\s*var\(--loupe-h\)")
        self.assertRegex(styles, r"#loupe-viewport img\.fit\s*\{[^}]*max-height:\s*calc\(var\(--loupe-h\) - 2px\)")
        self.assertRegex(styles, r"@media \(max-width: 980px\) \{[^@]*#loupe \{ --loupe-h: 60vh; \}")
        # The box keeps its height while the next frame loads, so stepping does not make the panel jump.
        self.assertIn("viewport.style.minHeight", javascript)

    def test_compose_panel_has_native_controls_fallback_and_crop_treatment(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        self.assertIn(by_id["loupe"], by_id["compose-workspace"]["parents"])
        self.assertIn("the RAW stays untouched", by_id["loupe"]["text"])
        self.assertEqual("button", by_id["ask-composition-ai"]["tag"])
        self.assertEqual("button", by_id["ask-composition-ai"]["attrs"].get("type"))
        self.assertEqual("details", by_id["more-crop-shapes"]["tag"])
        self.assertEqual("polite", by_id["compose-status"]["attrs"].get("aria-live"))
        self.assertIn("Keep original", html)
        self.assertIn("Use this crop", html)
        self.assertIn("More crop shapes", html)

        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertIn("rule-of-thirds", javascript)
        self.assertIn(".rule-of-thirds", styles)
        self.assertRegex(styles, r"\.crop-card\.active\.recommended\s*\{[^}]*border-color:\s*var\(--amber\)[^}]*var\(--cyan\)")
        self.assertIn("resolution_warning", javascript)
        self.assertNotRegex(javascript, r"composition[^\n]*\.innerHTML|rationale[^\n]*\.innerHTML")
        self.assertIn("loadComposition", javascript)

    def test_tag_scope_route_gates_on_live_model_and_never_creates_a_job_when_refused(self):  # Review Focus
        class FakeTagger:
            model, role = "fast-model", "fast"
            def __init__(self, *args, **kwargs): self.role = kwargs.get("role", "review")
            def tag(self, preview, *, vocabulary=None, place=None):
                from lumen.omlx import TagResult
                return TagResult("A frame", ["ice"], "", [], 0.9, "{}", species=[], conditions=[])

        offline = {"version": None, "default_model": None, "loaded_models": []}
        with patch("lumen.library.get_server_status", return_value=offline):
            code, body = self.post_json("/api/photos/tag", {"scope": "keepers"})
            self.assertEqual((400, {"error": "fast model Qwen3-VL-8B-Instruct-4bit is not loaded in oMLX"}), (code, body))
            self.assertEqual([], self.get_json("/api/jobs")[1]["jobs"])
        loaded = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
        Image.new("RGB", (120, 90)).save(self.root / "photo.jpg")
        # /api/status reads oMLX through diagnostics; patch it too so the test never contacts a real server.
        with patch("lumen.library.get_server_status", return_value=loaded), patch("lumen.diagnostics.get_server_status", return_value=loaded), patch("lumen.library.OmlxTagger", FakeTagger):
            self.wait_job(self.post_json("/api/import", {"path": str(self.root / "photo.jpg")})[1]["job_id"])
            for payload in ({"scope": "some"}, {"scope": [1, 1]}, {"scope": ["1"]}, {"scope": "keepers", "extra": 1}, {}):
                with self.subTest(payload=payload):
                    self.assertEqual(400, self.post_json("/api/photos/tag", payload)[0])
            code, job = self.post_json("/api/photos/tag", {"scope": "keepers"})
            self.assertEqual(202, code)
            final = self.wait_job(job["job_id"])
            self.assertEqual("succeeded", final["status"])
            self.assertNotIn("raw_response", json.dumps(final))
            code, status = self.get_json("/api/status")
            self.assertEqual({"model": "Qwen3-VL-8B-Instruct-4bit", "loaded": True}, status["omlx_roles"]["fast"])
            self.assertFalse(status["omlx_roles"]["review"]["loaded"])
            code, vocab = self.get_json("/api/vocabulary")
            self.assertIn("wildlife", vocab["categories"])
            photo = self.get_json("/api/photos/1")[1]
            self.assertEqual(["ice"], photo["tags"]["data"]["subjects"])
            self.assertNotIn("raw_response", json.dumps(photo))
            self.assertEqual(403, self.post_json("/api/photos/1/keywords", {"action": "remove", "keyword": "ice"}, headers={"Origin": "https://attacker.example"})[0])
            self.assertEqual(400, self.post_json("/api/photos/1/keywords", {"action": "drop", "keyword": "ice"})[0])
            code, body = self.post_json("/api/photos/1/keywords", {"action": "remove", "keyword": "ice"})
            self.assertEqual((200, [], ["ice"]), (code, body["subjects"], body["suggested"]))
            code, body = self.post_json("/api/photos/1/keywords", {"action": "add", "keyword": "Lion"})
            self.assertEqual((200, ["Lion"], ["ice"]), (code, body["subjects"], body["suggested"]))
            self.assertEqual(400, self.post_json("/api/photos/1/keywords", {"action": "add", "keyword": "#bad"})[0])

    def test_vocabulary_reports_counts_and_forget_strips_keyword(self):
        with Library(Settings(library_dir=self.root / "library")) as library:
            photo_id = library.catalog.list_photos()[0].id
            library.catalog.save_tags(photo_id, {"subjects": ["Ice", "bay"], "suggested": []}, "fast-model")
        code, vocab = self.get_json("/api/vocabulary")
        self.assertEqual((200, 1, []), (code, vocab["counts"]["ice"], vocab["blocked"]))
        for payload in ({}, {"word": "  "}, {"word": 3}, {"word": "x", "extra": 1}):
            with self.subTest(payload=payload):
                self.assertEqual(400, self.post_json("/api/vocabulary/forget", payload)[0])
        code, body = self.post_json("/api/vocabulary/forget", {"word": "ICE"})
        self.assertEqual((200, {"word": "ice", "removed_from": 1}), (code, body))
        code, vocab = self.get_json("/api/vocabulary")
        self.assertEqual((["ice"], None), (vocab["blocked"], vocab["counts"].get("ice")))
        self.assertEqual(["bay"], self.get_json(f"/api/photos/{photo_id}")[1]["tags"]["data"]["subjects"])

    def test_fresh_visit_folds_the_panel_and_a_remembered_fold_survives_reload(self):
        # chooseDefaultTab runs after the first load; it must never undo a fold the photographer made before refreshing.
        js = (Path(__file__).parent.parent / "src/lumen/static/app.js").read_text()
        start = js.index("function collapsePanel(")
        functions = js[start:js.index("// Add photos holds two sections")]
        functions = functions[:functions.index("try {\n  const folded")] + functions[functions.index("function chooseDefaultTab"):]
        script = """
const panel = { hidden: false };
const document = { querySelector: () => panel };
const store = {};
const localStorage = { getItem: key => store[key] ?? null, setItem: (key, value) => { store[key] = value; }, removeItem: key => { delete store[key]; } };
const announce = () => {};
""" + functions + """
chooseDefaultTab(0);
console.log(JSON.stringify([panel.hidden, store]));
collapsePanel(true); chooseDefaultTab(0);
console.log(JSON.stringify([panel.hidden, store]));
delete store['lumen-panel-collapsed']; panel.hidden = false; store['lumen-tab'] = 'review-tab'; chooseDefaultTab(5);
console.log(JSON.stringify([panel.hidden, store]));
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        self.assertEqual(
            ['[true,{"lumen-panel-collapsed":"1"}]', '[true,{"lumen-panel-collapsed":"1"}]', '[false,{"lumen-tab":"review-tab"}]'],
            result.stdout.split(),
        )

    def test_burst_header_says_when_a_burst_has_no_location_or_capture_time(self):
        js = (Path(__file__).parent.parent / "src/lumen/static/app.js").read_text()
        start = js.index("function missingFacts(")
        script = js[start:js.index("\n}\n", start) + 3] + """
const frame = (extra = {}) => ({ latitude: null, longitude: null, place: null, captured_at: '2026-11-24T10:00:00', ...extra });
console.log(JSON.stringify([
  missingFacts({ photos: [frame(), frame()] }),
  missingFacts({ photos: [frame(), frame({ latitude: 0.5, longitude: 1 })] }),
  missingFacts({ photos: [frame({ place: 'Hobart' })] }),
  missingFacts({ photos: [frame({ captured_at: null })] }),
]));
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        self.assertEqual([["no location"], [], [], ["no location", "no capture time"]], json.loads(result.stdout))
        self.assertEqual(2, js.count("refreshBurstFacts();"), "a saved place and a saved position both refresh the headers")
        self.assertIn("await load();  // the contact sheet's frames and burst headers take the new fixes", js)

    def test_first_run_card_offers_ingest_and_import_under_the_pixel_mark(self):
        response = urllib.request.urlopen(self.base + "/static/mark.svg", timeout=3)
        self.assertEqual("image/svg+xml", response.headers["Content-Type"])
        svg = response.read().decode()
        self.assertIn('shape-rendering="crispEdges"', svg)
        self.assertEqual(svg, (Path(__file__).parent.parent / "src/lumen/static/mark.svg").read_text())
        js = (Path(__file__).parent.parent / "src/lumen/static/app.js").read_text()
        self.assertIn("/static/mark.svg", js)
        for phrase in ("Photos still on a memory card", "Photos already on a drive or folder", "Not sure?", "Don't show this again", "lumen-welcome-hidden", "Local AI", "scripts/bootstrap.sh"):
            self.assertIn(phrase, js)
        styles = (Path(__file__).parent.parent / "src/lumen/static/styles.css").read_text()
        self.assertIn(".first-run", styles)

    def test_assist_panel_has_keeper_tag_button_and_inspector_lists_keywords_with_add_remove(self):
        html = (Path(__file__).parent.parent / "src/lumen/static/index.html").read_text()
        self.assertIn('id="tag-keepers"', html)
        js = (Path(__file__).parent.parent / "src/lumen/static/app.js").read_text()
        self.assertIn("omlx_roles", js)
        self.assertIn("suggested-keywords", js)

    def test_reject_suggestion_routes_gate_validate_and_decide_by_ids(self):
        class FakeTagger:
            def __init__(self, *args, **kwargs): self.model, self.role = "fast-model", kwargs.get("role", "review")
            def review_rejects(self, preview):
                from lumen.omlx import RejectReview
                return RejectReview([{"kind": "misfire", "confidence": 0.9}], True, 0.9, "{}")

        loaded = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
        for index in range(2):
            Image.new("RGB", (120, 90), (index, 0, 0)).save(self.root / f"p{index}.jpg")
        with patch("lumen.library.get_server_status", return_value=loaded), patch("lumen.library.OmlxTagger", FakeTagger):
            self.wait_job(self.post_json("/api/import", {"path": str(self.root)})[1]["job_id"])
            code, job = self.post_json("/api/photos/review-rejects", {"scope": "keepers"})
            self.assertEqual(202, code)
            self.assertEqual("succeeded", self.wait_job(job["job_id"])["status"])
            code, body = self.get_json("/api/photos/reject-suggestions")
            self.assertEqual(3, body["count"])  # setUp's photo.jpg is a keeper too, beside the two new frames
            self.assertNotIn("raw_response", json.dumps(body))
            self.assertTrue(all(s["preview_url"].startswith("/preview/") for s in body["suggestions"]))
            ids = [s["photo_id"] for s in body["suggestions"]]
            self.assertEqual(403, self.post_json("/api/photos/reject-suggestions/decide", {"photo_ids": ids, "decision": "reject"}, headers={"Origin": "https://attacker.example"})[0])
            for payload in ({"photo_ids": ids}, {"photo_ids": [], "decision": "reject"}, {"photo_ids": ids, "decision": "reject", "count": 2}, {"photo_ids": [ids[0], 99], "decision": "reject"}):
                with self.subTest(payload=payload):
                    self.assertEqual(400, self.post_json("/api/photos/reject-suggestions/decide", payload)[0])
            self.assertEqual("none", self.get_json(f"/api/photos/{ids[0]}")[1]["photo"]["decision"])
            code, body = self.post_json("/api/photos/reject-suggestions/decide", {"photo_ids": ids, "decision": "reject"})
            self.assertEqual((200, sorted(ids), 0), (code, sorted(d["photo_id"] for d in body["decided"]), body["remaining"]))
            self.assertTrue(all(d["decision"] == "reject" and "automatic_pick_id" in d and "group_id" in d for d in body["decided"]))
        with patch("lumen.library.get_server_status", return_value={"version": None, "default_model": None, "loaded_models": []}):
            self.assertEqual(400, self.post_json("/api/photos/review-rejects", {"scope": "keepers"})[0])
            self.assertFalse(any(j["kind"] == "review_rejects" and j["status"] in ("queued", "running") for j in self.get_json("/api/jobs")[1]["jobs"]))

    def test_assist_route_runs_one_job_over_keepers_and_needs_both_roles(self):
        from lumen.omlx import Caption, RejectReview, TagResult

        class FakeTagger:
            def __init__(self, *args, **kwargs): self.model, self.role = kwargs.get("role") + "-model", kwargs.get("role")
            def tag(self, preview, *, vocabulary=None, place=None): return TagResult("d", ["ice"], "", [], 0.9, "{}", species=[], conditions=[])
            def review_rejects(self, preview): return RejectReview([], False, 0.8, "{}")
            def caption(self, preview, *, place=None): return Caption("Cap.", "Alt.", "{}")

        both = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit", "Qwen3.8-27B-4bit"]}
        with patch("lumen.library.get_server_status", return_value=both), patch("lumen.library.OmlxTagger", FakeTagger):
            for payload in ({}, {"scope": "keepers", "retag": True}, {"scope": "nope"}, {"scope": "keepers", "redo": "yes"}):
                with self.subTest(payload=payload):
                    self.assertEqual(400, self.post_json("/api/photos/assist", payload)[0])
            code, job = self.post_json("/api/photos/assist", {"scope": "keepers", "redo": True})
            self.assertEqual((202, "assist"), (code, job["kind"]))
            done = self.wait_job(job["job_id"])
            self.assertEqual("succeeded", done["status"])
            self.assertEqual({"tagged": 1, "reviewed": 1, "captioned": 1, "skipped": 0, "failed": 0, "suggested": 0}, done["result"])
            tags = self.get_json("/api/photos/1")[1]["tags"]["data"]
            self.assertEqual(("d", "Cap.", "Alt."), (tags["description"], tags["caption"], tags["alt_text"]))
        fast_only = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
        with patch("lumen.library.get_server_status", return_value=fast_only), patch("lumen.library.OmlxTagger", FakeTagger):
            code, body = self.post_json("/api/photos/assist", {"scope": "keepers"})
            self.assertEqual(400, code)
            self.assertIn("review model Qwen3.8-27B-4bit is not loaded", body["error"])
            self.assertFalse(any(j["kind"] == "assist" and j["status"] in ("queued", "running") for j in self.get_json("/api/jobs")[1]["jobs"]))

    @patch("lumen.library.is_raw", new=lambda path: True)  # the JPEGs stand in for raws
    def test_cull_route_runs_one_job_over_every_burst_with_the_review_model(self):
        from lumen.omlx import BurstCritique, DevelopAdvice

        class FakeTagger:
            def __init__(self, *args, **kwargs): self.model, self.role = kwargs.get("role") + "-model", kwargs.get("role")
            def critique_burst(self, frames): return BurstCritique(frames[0][0], "ok", 0.5, "{}")
            def suggest_develop(self, render, *, settings, feedback=None, histogram_note=None): return DevelopAdvice({}, "Fine as is.", "{}")

        def render(source, destination, executable, *, settings=None, long_edge=0, image_format="tiff16", histogram=False, runner=None):
            Image.new("RGB", (64, 48)).save(destination, format="JPEG")
            return DevelopRender(path=Path(destination), width=64, height=48, histogram={}, defaults={}, supported={"lens_correction": False},
                                 neutral_temperature=5500.0, neutral_tint=0.0)

        both = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit", "Qwen3.8-27B-4bit"]}
        with patch("lumen.library.get_server_status", return_value=both), patch("lumen.library.OmlxTagger", FakeTagger), \
                patch("lumen.library.render_raw", side_effect=render):
            for payload in ({"scope": "keepers"}, {"redo": "yes"}):
                with self.subTest(payload=payload):
                    self.assertEqual(400, self.post_json("/api/photos/cull", payload)[0])
            code, job = self.post_json("/api/photos/cull", {})
            self.assertEqual((202, "cull"), (code, job["kind"]))
            done = self.wait_job(job["job_id"])
            self.assertEqual(("succeeded", {"picked": 0, "advised": 1, "developed": 0, "skipped": 0, "failed": 0}), (done["status"], done["result"]))
            self.assertEqual("Fine as is.", self.get_json("/api/photos/1")[1]["advice"]["rationale"])
        fast_only = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
        with patch("lumen.library.get_server_status", return_value=fast_only), patch("lumen.library.OmlxTagger", FakeTagger):
            code, body = self.post_json("/api/photos/cull", {})
            self.assertEqual(400, code)
            self.assertIn("review model Qwen3.8-27B-4bit is not loaded", body["error"])
        html = (Path(__file__).parent.parent / "src/lumen/static/index.html").read_text()
        self.assertIn('id="cull-bursts"', html)
        js = (Path(__file__).parent.parent / "src/lumen/static/app.js").read_text()
        self.assertIn("'/api/photos/cull'", js)

    def test_review_panel_has_native_rows_keys_and_counted_confirmation(self):
        html = (Path(__file__).parent.parent / "src/lumen/static/index.html").read_text()
        for needle in ('id="review-tab"', 'id="review-panel"', 'id="scan-rejects"', 'id="reject-list"', 'id="reject-all-shown"', 'id="reject-all-confirm"'):
            self.assertIn(needle, html)
        js = (Path(__file__).parent.parent / "src/lumen/static/app.js").read_text()
        self.assertIn("Reject all ${", js)

    def test_javascript_learned_keywords_panel_lists_and_forgets(self):
        html = (Path(__file__).parent.parent / "src/lumen/static/index.html").read_text()
        for needle in ('<details id="vocabulary-panel">', 'id="vocabulary-count"', '<ul id="vocabulary-list" aria-label="Learned keywords">'):
            self.assertIn(needle, html)
        self.run_javascript_cleanup_regression("vocabulary")

    def test_javascript_review_panel_decides_rows_by_button_and_key_and_confirms_count(self):
        self.run_javascript_cleanup_regression("review-rejects")

    def test_busy_port_reports_the_bind_error(self):
        with self.assertRaises(OSError):  # not an AttributeError from server_close running before __init__ finished
            make_server(Settings(library_dir=self.root / "other"), port=self.server.server_address[1])

    def test_role_model_switch_moves_either_role_between_the_two_models_only(self):
        both = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit", "Qwen3.8-27B-4bit"]}
        with patch("lumen.diagnostics.get_server_status", return_value=both):
            status = self.get_json("/api/status")[1]
            self.assertEqual(["Qwen3.8-27B-4bit", "Qwen3-VL-8B-Instruct-4bit"], status["review_models"])
            self.assertEqual("Qwen3.8-27B-4bit", status["omlx_roles"]["review"]["model"])
            self.assertEqual("Qwen3-VL-8B-Instruct-4bit", status["omlx_roles"]["fast"]["model"])
            for payload in ({}, {"model": "Qwen3-VL-8B-Instruct-4bit"}, {"role": "review", "model": "Other-Model"},
                            {"role": "other", "model": "Qwen3-VL-8B-Instruct-4bit"},
                            {"role": "review", "model": "Qwen3-VL-8B-Instruct-4bit", "extra": 1}, {"role": "review", "model": 1}):
                with self.subTest(payload=payload):
                    self.assertEqual(400, self.post_json("/api/role-model", payload)[0])
            self.assertEqual(403, self.post_json("/api/role-model", {"role": "review", "model": "Qwen3-VL-8B-Instruct-4bit"},
                                                 headers={"Origin": "https://attacker.example"})[0])
            self.assertEqual((200, {"role": "review", "model": "Qwen3-VL-8B-Instruct-4bit"}),
                             self.post_json("/api/role-model", {"role": "review", "model": "Qwen3-VL-8B-Instruct-4bit"}))
            self.assertEqual((200, {"role": "fast", "model": "Qwen3.8-27B-4bit"}),
                             self.post_json("/api/role-model", {"role": "fast", "model": "Qwen3.8-27B-4bit"}))
            status = self.get_json("/api/status")[1]
            self.assertEqual("Qwen3-VL-8B-Instruct-4bit", status["omlx_roles"]["review"]["model"])
            self.assertEqual("Qwen3.8-27B-4bit", status["omlx_roles"]["fast"]["model"])
            self.assertEqual(["Qwen3.8-27B-4bit", "Qwen3-VL-8B-Instruct-4bit"], status["review_models"])  # the choice survives a switch
        with patch("lumen.library.get_server_status", return_value=both), patch("lumen.library.Library.caption_photo",
                                                                                  lambda self, photo_id, tagger: {"model": tagger.model}):
            self.assertEqual((200, {"model": "Qwen3-VL-8B-Instruct-4bit"}), self.post_json("/api/photos/1/caption", {}))

    def test_settings_round_trip_applies_to_the_running_server(self):
        self.assertFalse(self.get_json("/api/status")[1]["geonames"]["online"])
        status, body = self.post_json("/api/settings", {"geocode_online": True})
        self.assertEqual(200, status, body)
        row = next(r for r in body["settings"] if r["key"] == "geocode_online")
        self.assertEqual((True, "saved"), (row["value"], row["source"]))
        self.assertEqual({"base": False, "online": False}, body["keys"])
        self.assertEqual([{"name": p["name"], "url": p["url"]} for p in preferences.SERVICE_PRESETS], body["presets"])
        self.assertEqual({"fast": "Qwen3-VL-8B-Instruct-4bit", "review": "Qwen3.8-27B-4bit"}, body["mac_models"])
        markup = (Path(__file__).parent.parent / "src/lumen/static/index.html").read_text()
        self.assertIn('<p class="quiet" id="mac-models-hint" hidden></p>', markup)
        javascript = (Path(__file__).parent.parent / "src/lumen/static/app.js").read_text()
        self.assertIn("This Mac runs advice through oMLX. In oMLX, download ${fast} (needed for every AI feature).", javascript)
        self.assertIn(" With 32 GB of memory or more, also ${review} for better critique; with 16 GB, take only the first.", javascript)
        self.assertEqual((200, body), self.get_json("/api/settings"))
        self.assertTrue(self.get_json("/api/status")[1]["geonames"]["online"])  # the live server now uses it

    def test_settings_save_keeps_a_session_role_model_switch(self):
        both = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit", "Qwen3.8-27B-4bit"]}
        with patch("lumen.diagnostics.get_server_status", return_value=both):
            self.assertEqual(200, self.post_json("/api/role-model", {"role": "review", "model": "Qwen3-VL-8B-Instruct-4bit"})[0])
            self.assertEqual(200, self.post_json("/api/settings", {"near_duplicate_distance": 4})[0])
            self.assertEqual("Qwen3-VL-8B-Instruct-4bit", self.get_json("/api/status")[1]["omlx_roles"]["review"]["model"])

    def test_settings_refuses_unknown_empty_and_non_object(self):
        for payload in ({}, [], "geocode_online", {"geocode_online": 1}, {"near_duplicate_distance": True}):
            with self.subTest(payload=payload):
                self.assertEqual(400, self.post_json("/api/settings", payload)[0])
        self.assertEqual((400, {"error": "unknown setting: nope"}), self.post_json("/api/settings", {"nope": 1}))
        self.assertEqual(400, self.post_json("/api/settings", None, raw=b"not json")[0])
        rows = {row["key"]: row for row in self.get_json("/api/settings")[1]["settings"]}
        self.assertEqual("default", rows["geocode_online"]["source"])  # nothing was saved by a refusal
        self.assertEqual("default", rows["near_duplicate_distance"]["source"])

    def test_settings_post_is_refused_cross_origin(self):
        status, payload = self.post_json("/api/settings", {"geocode_online": True}, headers={"Origin": "https://attacker.example"})
        self.assertEqual(403, status)
        self.assertIn("cross-origin", payload["error"])
        rows = {row["key"]: row for row in self.get_json("/api/settings")[1]["settings"]}
        self.assertEqual("default", rows["geocode_online"]["source"])

    def test_settings_never_reports_a_key(self):
        self.assertNotIn("api_key", json.dumps(self.get_json("/api/settings")[1]))

    def test_settings_reports_which_keys_are_saved(self):
        self.keychain.get_key.side_effect = lambda engine: "sk-abc12345" if engine == "online" else None
        body = self.get_json("/api/settings")[1]
        self.assertEqual({"base": False, "online": True}, body["keys"])
        self.assertNotIn("sk-abc12345", json.dumps(body))

    def test_key_route_saves_and_never_echoes(self):
        status, body = self.post_json("/api/settings/key", {"engine": "online", "key": "sk-abc12345"})
        self.assertEqual((200, {"engine": "online", "key_saved": True}), (status, body))
        self.keychain.set_key.assert_called_once_with("online", "sk-abc12345")

    def test_key_route_refuses_extra_fields_and_mac(self):
        self.keychain.set_key.side_effect = ValueError("that does not look like an API key")
        for payload in ({"engine": "online"}, {"engine": "online", "key": "sk-abc12345", "extra": 1},
                        {"engine": "mac", "key": "sk-abc12345"}, {"engine": "online", "key": 12345678},
                        {"engine": "online", "key": "bad key here"}, []):
            with self.subTest(payload=payload):
                status, body = self.post_json("/api/settings/key", payload)
                self.assertEqual(400, status)
                self.assertNotIn("sk-abc12345", json.dumps(body))
                self.assertNotIn("bad key here", json.dumps(body))
        self.keychain.set_key.assert_called_once_with("online", "bad key here")  # only a well-formed body reaches set_key

    def test_key_route_failure_does_not_echo_the_key(self):
        self.keychain.set_key.side_effect = RuntimeError("could not save the key to the Keychain")
        status, body = self.post_json("/api/settings/key", {"engine": "base", "key": "sk-abc12345"})
        self.assertEqual((400, {"error": "could not save the key to the Keychain"}), (status, body))

    def test_delete_key_route_failure_is_a_400(self):
        self.keychain.delete_key.side_effect = RuntimeError("could not remove the key from the Keychain")
        self.assertEqual((400, {"error": "could not remove the key from the Keychain"}), self.delete_json("/api/settings/key/online"))

    def test_delete_key_route(self):
        self.assertEqual((200, {"engine": "base", "key_saved": False}), self.delete_json("/api/settings/key/base"))
        self.keychain.delete_key.assert_called_once_with("base")
        self.assertEqual(404, self.delete_json("/api/settings/key/mac")[0])
        self.keychain.delete_key.assert_called_once()

    def test_key_routes_are_refused_cross_origin(self):
        hostile = {"Origin": "https://attacker.example"}
        self.assertEqual(403, self.post_json("/api/settings/key", {"engine": "online", "key": "sk-abc12345"}, headers=hostile)[0])
        self.assertEqual(403, self.delete_json("/api/settings/key/online", headers=hostile)[0])
        self.keychain.set_key.assert_not_called()
        self.keychain.delete_key.assert_not_called()

    OFFLINE = {"side_effect": OmlxError("Local oMLX status request failed: offline")}

    def status(self):
        with patch("lumen.diagnostics.get_server_status", **self.OFFLINE):
            return self.get_json("/api/status")

    def restart(self, **listing):
        """A fresh server on the same library; `listing` patches the startup model refresh, which is joined."""
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        with patch("lumen.omlx.list_models", **(listing or {"side_effect": AssertionError("no refresh expected")})) as models:
            self.server = make_server(Settings(library_dir=self.root / "library", map_dir=self.root / "map"), port=0)
            if self.server.models_refresh is not None:
                self.server.models_refresh.join(timeout=5)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        return models

    def use_base(self, models=("small", "big")):
        self.assertEqual(200, self.post_json("/api/settings", {"base_url": "http://pc.local:11434"})[0])
        with patch("lumen.omlx.list_models", return_value=list(models)):
            status, body = self.post_json("/api/settings", {"ai_engine": "base"})
        self.assertEqual(200, status, body)

    def remote_with_three_keepers(self):
        for index in range(2):
            Image.new("RGB", (120, 90), (index * 90, 0, 0)).save(self.root / f"p{index}.jpg")
            with Library(Settings(library_dir=self.root / "library")) as library:
                library.import_path(self.root / f"p{index}.jpg")
        self.use_base()
        self.assertEqual(200, self.post_json("/api/settings", {"base_fast_model": "small", "base_review_model": "big"})[0])

    def test_remote_batch_without_confirmation_is_a_409_with_the_count(self):
        self.remote_with_three_keepers()
        with patch("lumen.omlx.list_models", side_effect=AssertionError("asking never reaches Base")), \
                patch("lumen.library.OmlxTagger", side_effect=AssertionError("no tagger before confirmation")):
            for payload in ({"scope": "keepers"}, {"scope": "keepers", "confirm_remote": False}):
                with self.subTest(payload=payload):
                    self.assertEqual((409, {"confirm_remote": {"engine": "base", "label": "Base", "frames": 3}}),
                                     self.post_json("/api/photos/tag", payload))
        self.assertEqual([], self.get_json("/api/jobs")[1]["jobs"])

    def test_remote_batch_with_confirmation_starts(self):
        from lumen.omlx import TagResult

        class FakeTagger:
            def __init__(self, *args, **kwargs): self.model, self.role = args[1], kwargs.get("role")
            def tag(self, preview, *, vocabulary=None, place=None): return TagResult("d", ["ice"], "", [], 0.9, "{}", species=[], conditions=[])

        self.remote_with_three_keepers()
        with patch("lumen.omlx.list_models", side_effect=AssertionError("the held listing is used")), \
                patch("lumen.library.OmlxTagger", FakeTagger):
            code, job = self.post_json("/api/photos/tag", {"scope": "keepers", "confirm_remote": True})
            self.assertEqual(202, code, job)
            done = self.wait_job(job["job_id"])
        self.assertEqual(("succeeded", 3), (done["status"], done["result"]["tagged"]))

    def test_confirm_remote_must_be_a_bool(self):
        for engine in ("mac", "base"):
            if engine == "base":
                self.remote_with_three_keepers()
            for value in ("yes", 1, None, [True]):
                with self.subTest(engine=engine, value=value):
                    self.assertEqual(400, self.post_json("/api/photos/tag", {"scope": "keepers", "confirm_remote": value})[0])
                    self.assertEqual(400, self.post_json(f"/api/groups/1/triage", {"confirm_remote": value})[0])
        self.assertEqual([], self.get_json("/api/jobs")[1]["jobs"])

    def test_mac_batches_need_no_confirmation(self):
        from lumen.omlx import TagResult

        class FakeTagger:
            def __init__(self, *args, **kwargs): self.model, self.role = args[1], kwargs.get("role")
            def tag(self, preview, *, vocabulary=None, place=None): return TagResult("d", ["ice"], "", [], 0.9, "{}", species=[], conditions=[])

        loaded = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
        with patch("lumen.library.get_server_status", return_value=loaded), patch("lumen.library.OmlxTagger", FakeTagger):
            for payload in ({"scope": "keepers"}, {"scope": "keepers", "retag": True, "confirm_remote": False}):
                with self.subTest(payload=payload):
                    code, job = self.post_json("/api/photos/tag", payload)
                    self.assertEqual(202, code, job)
                    self.assertEqual("succeeded", self.wait_job(job["job_id"])["status"])

    def test_one_burst_critique_never_asks(self):
        self.post_json("/api/settings", {"online_url": "https://api.example.com/v1"})
        self.keychain.get_key.side_effect = lambda engine: "sk-abc12345" if engine == "online" else None
        with patch("lumen.omlx.list_models", return_value=["small"]):
            self.assertEqual(200, self.post_json("/api/settings", {"ai_engine": "online"})[0])
        group_id = self.get_json("/api/groups")[1]["groups"][0]["id"]
        with patch("lumen.omlx.list_models", side_effect=AssertionError("no listing")):
            code, body = self.post_json(f"/api/groups/{group_id}/critique", {})
        self.assertEqual((400, {"error": "choose a review model for Online in Settings"}), (code, body))

    @patch("lumen.library.is_raw", new=lambda path: True)  # the JPEGs stand in for raws
    def test_every_batch_route_asks(self):
        self.remote_with_three_keepers()
        group_id = self.get_json("/api/groups")[1]["groups"][0]["id"]
        routes = (("/api/photos/tag", {"scope": "keepers"}, 3), ("/api/photos/tag-all", {}, 3),
                  ("/api/photos/assist", {"scope": "keepers", "redo": True}, 3), ("/api/photos/cull", {}, 3),
                  ("/api/photos/review-rejects", {"scope": "all"}, 3), (f"/api/groups/{group_id}/triage", {}, 1))
        with patch("lumen.omlx.list_models", side_effect=AssertionError("asking never reaches Base")), \
                patch("lumen.library.OmlxTagger", side_effect=AssertionError("no tagger before confirmation")):
            for path, payload, frames in routes:
                with self.subTest(path=path):
                    self.assertEqual((409, {"confirm_remote": {"engine": "base", "label": "Base", "frames": frames}}),
                                     self.post_json(path, payload))
                    self.assertEqual(400, self.post_json(path, payload | {"confirm_remote": "yes"})[0])
        self.assertEqual([], self.get_json("/api/jobs")[1]["jobs"])

    def test_mac_status_names_this_mac_and_makes_no_listing(self):
        with patch("lumen.omlx.list_models", side_effect=AssertionError("mac never lists")):
            body = self.status()[1]
        self.assertEqual(("mac", None, None), (body["ai_engine"], body["ai_engine_host"], body["ai_engine_reachable"]))
        self.assertEqual({}, body["ai_usage"])
        self.assertIsNone(self.server.models_refresh)  # no startup thread on this Mac

    def test_switching_to_an_unreachable_base_is_refused_and_keeps_the_engine(self):
        self.post_json("/api/settings", {"base_url": "http://pc.local:11434"})
        with patch("lumen.omlx.list_models", side_effect=OmlxError("Base request failed: timed out")):
            status, body = self.post_json("/api/settings", {"ai_engine": "base"})
        self.assertEqual((400, {"error": "Base did not answer: Base request failed: timed out"}), (status, body))
        self.assertEqual("mac", self.status()[1]["ai_engine"])
        rows = {row["key"]: row for row in self.get_json("/api/settings")[1]["settings"]}
        self.assertEqual(("mac", "default"), (rows["ai_engine"]["value"], rows["ai_engine"]["source"]))

    def test_switching_to_online_needs_a_url_and_a_key(self):
        with patch("lumen.omlx.list_models", side_effect=AssertionError("refused before any call")):
            self.assertEqual((400, {"error": "Online has no address: add one in Settings"}),
                             self.post_json("/api/settings", {"ai_engine": "online"}))
            self.assertEqual(200, self.post_json("/api/settings", {"online_url": "https://api.example.com/v1"})[0])
            self.assertEqual((400, {"error": "Online has no key: add one in Settings"}),
                             self.post_json("/api/settings", {"ai_engine": "online"}))
        self.assertEqual("mac", self.status()[1]["ai_engine"])
        self.keychain.get_key.side_effect = lambda engine: "sk-abc12345" if engine == "online" else None
        with patch("lumen.omlx.list_models", return_value=["big"]) as models:
            self.assertEqual(200, self.post_json("/api/settings", {"ai_engine": "online"})[0])
        models.assert_called_once_with("online", "https://api.example.com/v1", "sk-abc12345", 10)
        body = self.status()[1]
        self.assertEqual(("online", "api.example.com", True), (body["ai_engine"], body["ai_engine_host"], body["ai_engine_reachable"]))

    def test_changing_the_current_engine_address_is_checked_and_clearing_it_is_refused(self):
        self.use_base()
        with patch("lumen.omlx.list_models", side_effect=AssertionError("no call for a change that leaves the engine alone")):
            self.assertEqual(200, self.post_json("/api/settings", {"near_duplicate_distance": 4, "base_fast_model": "big"})[0])
            self.assertEqual((400, {"error": "Base is in use: switch engine first"}), self.post_json("/api/settings", {"base_url": ""}))
        with patch("lumen.omlx.list_models", side_effect=OmlxError("Base model list request failed: refused")):
            self.assertEqual(400, self.post_json("/api/settings", {"base_url": "http://other.local:11434"})[0])
        self.assertEqual("pc.local:11434", self.status()[1]["ai_engine_host"])  # the refused address was not saved
        with patch("lumen.omlx.list_models", side_effect=AssertionError("switching to this Mac lists nothing")):
            self.assertEqual(200, self.post_json("/api/settings", {"ai_engine": "mac", "base_url": ""})[0])
        self.assertEqual("mac", self.status()[1]["ai_engine"])

    def test_status_never_calls_the_remote_engine(self):
        self.use_base()
        with patch("lumen.omlx.list_models", side_effect=AssertionError("status must not call Base")):
            status, body = self.status()
        self.assertEqual(200, status)
        self.assertEqual((body["ai_engine"], body["ai_engine_host"]), ("base", "pc.local:11434"))
        self.assertTrue(body["ai_engine_reachable"])
        self.assertEqual(["small", "big"], body["review_models"])  # the held listing as the service gave it
        self.assertEqual({"model": "", "loaded": False}, body["omlx_roles"]["fast"])

    def test_started_server_with_unreachable_base_reports_it(self):
        self.use_base()
        models = self.restart(side_effect=OmlxError("Base model list request failed: timed out"))
        models.assert_called_once()
        status, body = self.status()
        self.assertEqual(200, status)
        self.assertEqual(("base", False), (body["ai_engine"], body["ai_engine_reachable"]))
        self.assertEqual([], body["review_models"])
        models = self.restart(return_value=["small"])  # a reachable Base is listed at startup
        self.assertTrue(self.status()[1]["ai_engine_reachable"])

    def test_test_route_lists_models_or_reports_the_reason(self):
        self.assertEqual((200, {"ok": False, "error": "Base has no address: add one in Settings"}),
                         self.post_json("/api/settings/test", {"engine": "base"}))
        self.post_json("/api/settings", {"base_url": "http://pc.local:11434"})
        with patch("lumen.omlx.list_models", return_value=["a", "b"]) as models:
            self.assertEqual((200, {"ok": True, "models": ["a", "b"]}), self.post_json("/api/settings/test", {"engine": "base"}))
        models.assert_called_once_with("base", "http://pc.local:11434/v1", None, 10)
        with patch("lumen.omlx.list_models", side_effect=OmlxError("Base model list request failed: refused")):
            self.assertEqual((200, {"ok": False, "error": "Base did not answer: refused"}),
                             self.post_json("/api/settings/test", {"engine": "base"}))
        self.assertEqual("mac", self.status()[1]["ai_engine"])  # a test never switches
        with patch("lumen.omlx.list_models", side_effect=AssertionError("refused before any call")):
            for payload in ({}, {"engine": "mac"}, {"engine": "base", "extra": 1}, {"engine": 1}, {"engine": ["base"]}):
                with self.subTest(payload=payload):
                    self.assertEqual(400, self.post_json("/api/settings/test", payload)[0])
            self.assertEqual(403, self.post_json("/api/settings/test", {"engine": "base"}, headers={"Origin": "https://attacker.example"})[0])

    def test_role_model_on_a_remote_engine_is_saved(self):
        self.use_base()
        self.assertEqual((200, {"role": "fast", "model": "small"}), self.post_json("/api/role-model", {"role": "fast", "model": "small"}))
        self.assertEqual((200, {"role": "review", "model": "big"}), self.post_json("/api/role-model", {"role": "review", "model": "big"}))
        self.assertEqual((400, {"error": "review model gone is not offered by Base"}),
                         self.post_json("/api/role-model", {"role": "review", "model": "gone"}))
        self.assertEqual(400, self.post_json("/api/role-model", {"role": "review", "model": 1})[0])
        self.restart(return_value=["small", "big"])
        roles = self.status()[1]["omlx_roles"]
        self.assertEqual(({"model": "small", "loaded": True}, {"model": "big", "loaded": True}), (roles["fast"], roles["review"]))
        rows = {row["key"]: row for row in self.get_json("/api/settings")[1]["settings"]}
        self.assertEqual(("big", "saved"), (rows["base_review_model"]["value"], rows["base_review_model"]["source"]))

    def test_a_service_without_a_model_listing_still_works(self):
        self.use_base(models=())
        self.assertEqual(200, self.post_json("/api/role-model", {"role": "review", "model": "typed"})[0])
        with patch("lumen.omlx.list_models", side_effect=AssertionError("the empty listing is held")), \
                patch("lumen.library.Library.caption_photo", lambda self, photo_id, tagger: {"model": tagger.model, "engine": tagger.engine}):
            self.assertEqual((200, {"model": "typed", "engine": "base"}), self.post_json("/api/photos/1/caption", {}))
        roles = self.status()[1]["omlx_roles"]  # what tagger_for accepts, status calls loaded
        self.assertEqual(({"model": "", "loaded": False}, {"model": "typed", "loaded": True}), (roles["fast"], roles["review"]))
        omlx.reset_models()  # not reachable: nothing is loaded
        self.assertFalse(self.status()[1]["omlx_roles"]["review"]["loaded"])

    def model_batch(self, kind="tag", status="queued"):
        with Library(Settings(library_dir=self.root / "library")) as library:
            job = library.catalog.create_job(kind=kind, manifest_path=str(self.root / "m.json"), log_path=str(self.root / "l.log"))
            if status != "queued":
                library.catalog.update_job(job.id, status=status)
        return job.id

    def test_an_engine_switch_waits_for_a_running_model_batch(self):
        self.use_base()
        with patch("lumen.omlx.list_models", side_effect=AssertionError("refused before any call")):
            for kind, status in (("tag", "queued"), ("assist", "running"), ("cull", "running"),
                                 ("review_rejects", "queued"), ("triage", "running")):
                job_id = self.model_batch(kind, status)
                with self.subTest(kind=kind):
                    for payload in ({"ai_engine": "mac"}, {"base_url": "http://other.local:11434"}):
                        self.assertEqual((400, {"error": "A batch is still running on Base: wait for it or cancel it first."}),
                                         self.post_json("/api/settings", payload))
                    self.assertEqual(200, self.post_json("/api/settings", {"near_duplicate_distance": 3})[0])  # other settings still save
                with Library(Settings(library_dir=self.root / "library")) as library:
                    library.catalog.update_job(job_id, status="cancelled")
        self.assertEqual("base", self.status()[1]["ai_engine"])
        self.model_batch("export", "running")  # not a model batch
        with patch("lumen.omlx.list_models", side_effect=AssertionError("switching to this Mac lists nothing")):
            self.assertEqual(200, self.post_json("/api/settings", {"ai_engine": "mac"})[0])

    def test_a_batch_on_this_mac_holds_the_switch_too(self):
        self.post_json("/api/settings", {"base_url": "http://pc.local:11434"})
        self.model_batch("tag", "running")
        with patch("lumen.omlx.list_models", side_effect=AssertionError("refused before any call")):
            self.assertEqual((400, {"error": "A batch is still running on This Mac: wait for it or cancel it first."}),
                             self.post_json("/api/settings", {"ai_engine": "base"}))
            self.assertEqual(200, self.post_json("/api/settings", {"base_url": "http://elsewhere.local:11434"})[0])  # not in use

    def test_a_saved_key_does_not_follow_a_new_host(self):
        self.assertEqual(200, self.post_json("/api/settings", {"online_url": "https://api.example.com/v1"})[0])
        self.keychain.get_key.side_effect = lambda engine: "sk-abc12345" if engine == "online" else None
        refusal = (400, {"error": "Online has a key saved for its current address: replace it with the new address's key, then save the address again."})
        for url in ("https://other.example.com/v1", "https://api.example.com:8443/v1"):
            with self.subTest(url=url):
                self.assertEqual(refusal, self.post_json("/api/settings", {"online_url": url}))
        rows = {row["key"]: row for row in self.get_json("/api/settings")[1]["settings"]}
        self.assertEqual("https://api.example.com/v1", rows["online_url"]["value"])
        self.assertEqual(200, self.post_json("/api/settings", {"online_url": "https://api.example.com/v2/compat"})[0])  # path only
        self.assertEqual(200, self.post_json("/api/settings", {"online_url": ""})[0])  # clearing
        self.assertEqual(200, self.post_json("/api/settings", {"online_url": "https://other.example.com/v1"})[0])  # no current address
        self.assertEqual(200, self.post_json("/api/settings", {"base_url": "http://pc.local:11434"})[0])
        self.assertEqual(200, self.post_json("/api/settings", {"base_url": "http://other.local:11434"})[0])  # Base has no key
        self.keychain.get_key.side_effect = lambda engine: "k-base-1234"
        self.assertEqual((400, {"error": "Base has a key saved for its current address: replace it with the new address's key, then save the address again."}),
                         self.post_json("/api/settings", {"base_url": "http://pc.local:11434"}))

    def test_a_replaced_key_may_follow_one_new_host(self):
        self.assertEqual(200, self.post_json("/api/settings", {"online_url": "https://api.example.com/v1"})[0])
        self.keychain.get_key.side_effect = lambda engine: "sk-abc12345" if engine == "online" else None
        refusal = (400, {"error": "Online has a key saved for its current address: replace it with the new address's key, then save the address again."})
        self.assertEqual(refusal, self.post_json("/api/settings", {"online_url": "https://other.example.com/v1"}))
        self.assertEqual(200, self.post_json("/api/settings/key", {"engine": "online", "key": "sk-new12345"})[0])
        self.assertEqual(200, self.post_json("/api/settings", {"online_url": "https://other.example.com/v1"})[0])
        self.assertEqual(refusal, self.post_json("/api/settings", {"online_url": "https://third.example.com/v1"}))  # once only

    def test_the_startup_listing_never_dies_with_a_traceback(self):
        import http.client
        settings = Settings(library_dir=self.root / "library", ai_engine="base", base_url="http://pc.local:11434/v1")
        omlx._models["base"] = ["stale"]  # held from an earlier listing
        for failure in (ConnectionResetError(54, "reset"), http.client.IncompleteRead(b""), RuntimeError("Keychain locked")):
            with self.subTest(failure=type(failure).__name__), patch("lumen.omlx.list_models", side_effect=failure):
                _refresh_models_quietly(settings)
                self.assertIsNone(omlx.held_models("base"))

    def test_key_route_refuses_an_unhashable_engine(self):
        self.assertEqual(400, self.post_json("/api/settings/key", {"engine": ["online"], "key": "sk-abc12345"})[0])
        self.keychain.set_key.assert_not_called()

    def test_status_and_settings_never_contain_the_key(self):
        self.keychain.get_key.side_effect = lambda engine: "sk-abc12345"
        self.use_base()
        with patch("lumen.omlx.list_models", return_value=["small"]):
            self.post_json("/api/settings/test", {"engine": "base"})
        for body in (self.status()[1], self.get_json("/api/settings")[1]):
            self.assertNotIn("sk-abc12345", json.dumps(body))
        body = json.dumps({"error": {"message": "bad key sk-abc12345"}}).encode()
        with patch("lumen.omlx.urllib.request.build_opener") as opener:  # the real listing, a service echoing the key
            opener.return_value.open.side_effect = lambda *a, **k: (_ for _ in ()).throw(
                urllib.error.HTTPError("http://pc.local:11434/v1/models", 401, "Unauthorized", {}, io.BytesIO(body)))
            for path, payload in (("/api/settings/test", {"engine": "base"}), ("/api/settings", {"base_url": "http://pc.local:11434/v2"})):
                reply = self.post_json(path, payload)[1]
                self.assertNotIn("sk-abc12345", json.dumps(reply))
                self.assertIn("<key>", json.dumps(reply))

    def test_saved_settings_are_loaded_when_the_server_starts(self):
        self.assertEqual(200, self.post_json("/api/settings", {"geocode_online": True})[0])
        self.server.shutdown()  # one server per library: stop this one, then start afresh (tearDown stops the new one)
        self.server.server_close()
        self.thread.join(timeout=2)
        self.server = make_server(Settings(library_dir=self.root / "library", map_dir=self.root / "map"), port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.assertTrue(self.get_json("/api/status")[1]["geonames"]["online"])  # loaded at startup, not only described
        row = next(r for r in self.get_json("/api/settings")[1]["settings"] if r["key"] == "geocode_online")
        self.assertEqual((True, "saved"), (row["value"], row["source"]))

    def test_critique_routes_gate_on_review_model_and_never_change_the_pick(self):
        class FakeTagger:
            def __init__(self, *args, **kwargs): self.model, self.role = "review-model", kwargs.get("role", "review")
            def critique_burst(self, frames):
                from lumen.omlx import BurstCritique
                return BurstCritique(frames[-1][0], "Best timing.", 0.72, "{}")

        for index in range(3):
            image = Image.new("RGB", (120, 90), (index * 30, 0, 0)); exif = Image.Exif(); exif[36867] = f"2026:10:22 20:00:0{index}"
            image.save(self.root / f"b{index}.jpg", exif=exif)
        fast_only = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
        both = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit", "Qwen3.8-27B-4bit"]}
        with patch("lumen.library.get_server_status", return_value=fast_only), patch("lumen.library.OmlxTagger", FakeTagger):
            self.wait_job(self.post_json("/api/import", {"path": str(self.root)})[1]["job_id"])
            group = self.get_json("/api/groups")[1]["groups"][0]
            self.assertEqual((400, {"error": "review model Qwen3.8-27B-4bit is not loaded in oMLX"}), self.post_json(f"/api/groups/{group['id']}/critique", {}))
            self.assertEqual({"critique": None}, self.get_json(f"/api/groups/{group['id']}/critique")[1])
        with patch("lumen.library.get_server_status", return_value=both), patch("lumen.library.OmlxTagger", FakeTagger):
            self.assertEqual(403, self.post_json(f"/api/groups/{group['id']}/critique", {}, headers={"Origin": "https://attacker.example"})[0])
            self.assertEqual(400, self.post_json(f"/api/groups/{group['id']}/critique", {"pick": True})[0])
            self.assertEqual(404, self.post_json("/api/groups/999/critique", {})[0])
            code, body = self.post_json(f"/api/groups/{group['id']}/critique", {})
            self.assertEqual(200, code)
            self.assertEqual({"group_id", "photo_id", "name", "rationale", "confidence", "candidate_ids"}, set(body))
            self.assertEqual(group["automatic_pick_id"], self.get_json("/api/groups")[1]["groups"][0]["automatic_pick_id"])
            self.assertEqual(body, self.get_json(f"/api/groups/{group['id']}/critique")[1]["critique"])

    def test_photo_payload_marks_a_model_pick(self):
        for index in range(2):
            image = Image.new("RGB", (120, 90), (index * 60, 0, 0)); exif = Image.Exif(); exif[36867] = f"2026:10:22 20:00:0{index}"
            image.save(self.root / f"m{index}.jpg", exif=exif)
        self.wait_job(self.post_json("/api/import", {"path": str(self.root)})[1]["job_id"])
        photo_id = self.get_json("/api/groups")[1]["groups"][0]["photos"][-1]["id"]
        with Library(Settings(library_dir=self.root / "library")) as library:
            library.set_pick(photo_id, by_model={"job_id": 1, "model": "secret-model-name", "role": "review"})
        for path in (f"/api/photos/{photo_id}", "/api/groups"):
            with urllib.request.urlopen(self.base + path, timeout=3) as response:
                self.assertNotIn("secret-model-name", response.read().decode())
        self.assertIs(True, self.get_json(f"/api/photos/{photo_id}")[1]["photo"]["model_pick"])
        grouped = {photo["id"]: photo for photo in self.get_json("/api/groups")[1]["groups"][0]["photos"]}
        self.assertIs(True, grouped[photo_id]["model_pick"])
        with Library(Settings(library_dir=self.root / "library")) as library:
            library.set_pick(photo_id)
        self.assertIs(False, self.get_json(f"/api/photos/{photo_id}")[1]["photo"]["model_pick"])
        grouped = {photo["id"]: photo for photo in self.get_json("/api/groups")[1]["groups"][0]["photos"]}
        self.assertIs(False, grouped[photo_id]["model_pick"])

    def test_triage_routes_and_groups_cue_never_switch_mode_or_change_exclusions(self):
        class FakeTagger:
            def __init__(self, *args, **kwargs): self.model, self.role = "fast-model", kwargs.get("role", "review")
            def triage_astro(self, preview):
                from lumen.omlx import AstroTriage
                return AstroTriage("night_sky", 0.9, [], "{}")

        for index in range(3):
            image = Image.new("RGB", (120, 90), (0, 0, index * 20)); exif = Image.Exif(); exif[36867] = f"2026:10:22 22:00:{index:02d}"  # no exposure: only triage makes the cue
            image.save(self.root / f"l{index}.jpg", exif=exif)
        loaded = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
        with patch("lumen.library.get_server_status", return_value=loaded), patch("lumen.library.OmlxTagger", FakeTagger):
            self.wait_job(self.post_json("/api/import", {"path": str(self.root)})[1]["job_id"])
            group = self.get_json("/api/groups")[1]["groups"][0]
            self.assertFalse(group["astro_cue"])
            self.assertEqual(403, self.post_json(f"/api/groups/{group['id']}/triage", {}, headers={"Origin": "https://attacker.example"})[0])
            self.assertEqual(400, self.post_json(f"/api/groups/{group['id']}/triage", {"all": True})[0])
            code, job = self.post_json(f"/api/groups/{group['id']}/triage", {})
            self.assertEqual(202, code)
            self.assertEqual("succeeded", self.wait_job(job["job_id"])["status"])
            self.assertTrue(self.get_json("/api/groups")[1]["groups"][0]["astro_cue"])
            code, triage = self.get_json(f"/api/groups/{group['id']}/triage")
            self.assertEqual(3, len(triage["lights"]))
            self.assertNotIn("raw_response", json.dumps(triage))
        with patch("lumen.library.get_server_status", return_value={"version": None, "default_model": None, "loaded_models": []}):
            code, body = self.post_json(f"/api/groups/{group['id']}/triage", {})
            self.assertEqual((400, "fast model Qwen3-VL-8B-Instruct-4bit is not loaded in oMLX"), (code, body["error"]))
            self.assertEqual(404, self.get_json("/api/groups/999/triage")[0])

    def test_astro_panel_has_triage_text_and_counted_exclude_confirmation(self):
        html = (Path(__file__).parent.parent / "src/lumen/static/index.html").read_text()
        for needle in ('id="triage-astro"', 'id="exclude-flagged"', 'id="exclude-confirm"'):
            self.assertIn(needle, html)

    def test_javascript_astro_triage_excludes_only_after_confirmation_and_cue_is_text(self):
        self.run_javascript_cleanup_regression("astro-triage")

    def test_javascript_advice_has_status_and_survives_leaving_the_frame(self):
        self.run_javascript_cleanup_regression("advice-status")

    def test_javascript_burst_critique_shows_advice_and_only_use_this_pick_changes_the_pick(self):
        self.run_javascript_cleanup_regression("critique")

    def test_search_expand_route_returns_terms_only_and_refuses_without_the_fast_model(self):
        class FakeTagger:
            def __init__(self, *args, **kwargs): self.model, self.role = "fast-model", kwargs.get("role", "review")
            def expand_query(self, query, vocabulary): return ["tern", "gull"]

        offline = {"version": None, "default_model": None, "loaded_models": []}
        with patch("lumen.library.get_server_status", return_value=offline):
            self.assertEqual((400, {"error": "fast model Qwen3-VL-8B-Instruct-4bit is not loaded in oMLX"}),
                             self.post_json("/api/search/expand", {"query": "seabirds"}))
            self.assertEqual([], self.get_json("/api/jobs")[1]["jobs"])
        loaded = {"version": None, "default_model": None, "loaded_models": ["Qwen3-VL-8B-Instruct-4bit"]}
        with patch("lumen.library.get_server_status", return_value=loaded), patch("lumen.library.OmlxTagger", FakeTagger):
            self.assertEqual((200, {"query": "seabirds", "terms": ["tern", "gull"], "text": "seabirds | tern | gull"}),
                             self.post_json("/api/search/expand", {"query": "seabirds"}))
            for payload in ({"query": ""}, {"query": "x" * 81}, {"query": "a", "extra": 1}, {}, {"query": 3}):
                with self.subTest(payload=payload):
                    self.assertEqual(400, self.post_json("/api/search/expand", payload)[0])
            self.assertEqual([], self.get_json("/api/jobs")[1]["jobs"])

    def test_caption_routes_gate_validate_and_inspector_has_native_inputs(self):
        class FakeTagger:
            def __init__(self, *args, **kwargs): self.model, self.role = "review-model", kwargs.get("role", "review")
            def caption(self, preview, *, place=None):
                from lumen.omlx import Caption
                return Caption("A caption.", "Alt text.", "{}")

        Image.new("RGB", (120, 90)).save(self.root / "p.jpg")
        both = {"version": None, "default_model": None, "loaded_models": ["Qwen3.8-27B-4bit"]}
        with patch("lumen.library.get_server_status", return_value=both), patch("lumen.library.OmlxTagger", FakeTagger):
            self.wait_job(self.post_json("/api/import", {"path": str(self.root / "p.jpg")})[1]["job_id"])
            self.assertEqual(403, self.post_json("/api/photos/1/caption", {}, headers={"Origin": "https://attacker.example"})[0])
            self.assertEqual(400, self.post_json("/api/photos/1/caption", {"style": "fun"})[0])
            self.assertEqual((200, {"photo_id": 1, "caption": "A caption.", "alt_text": "Alt text."}), self.post_json("/api/photos/1/caption", {}))
            for payload in ({"caption": "x" * 201, "alt_text": None}, {"caption": "a"}, {"caption": "a", "alt_text": "b", "tone": "x"}, {"caption": 1, "alt_text": None}):
                with self.subTest(payload=payload):
                    self.assertEqual(400, self.post_json("/api/photos/1/caption/edit", payload)[0])
            self.assertEqual("Edited.", self.post_json("/api/photos/1/caption/edit", {"caption": "Edited.", "alt_text": None})[1]["caption"])
            self.assertEqual("Edited.", self.get_json("/api/photos/1")[1]["tags"]["data"]["caption"])
        with patch("lumen.library.get_server_status", return_value={"version": None, "default_model": None, "loaded_models": []}):
            self.assertEqual((400, {"error": "review model Qwen3.8-27B-4bit is not loaded in oMLX"}), self.post_json("/api/photos/1/caption", {}))
        html = (Path(__file__).parent.parent / "src/lumen/static/index.html").read_text()
        js = (Path(__file__).parent.parent / "src/lumen/static/app.js").read_text()
        self.assertIn("caption-input", js); self.assertIn("alt-input", js); self.assertIn("maxLength = 125", js)

    def test_javascript_caption_inputs_save_and_never_trigger_culling_keys(self):
        self.run_javascript_cleanup_regression("caption")

    def test_javascript_keywords_add_and_remove_without_reload_and_tag_keepers_gates_on_role(self):
        self.run_javascript_cleanup_regression("keywords")

    def test_javascript_typed_keyword_posts_add_and_refuses_duplicates(self):
        self.run_javascript_cleanup_regression("keyword-typed")

    def test_javascript_tag_keepers_disabled_when_fast_model_unloaded(self):
        self.run_javascript_cleanup_regression("keywords-unloaded")

    def test_digest_route_confirms_overwrite_and_degrades_without_review_model(self):
        for index in range(2):
            image = Image.new("RGB", (120, 90), (index * 40, 0, 0)); exif = Image.Exif(); exif[36867] = f"2026:10:22 10:00:0{index}"
            image.save(self.root / f"d{index}.jpg", exif=exif)
        none = {"version": None, "default_model": None, "loaded_models": []}
        with patch("lumen.library.get_server_status", return_value=none):
            self.wait_job(self.post_json("/api/import", {"path": str(self.root)})[1]["job_id"])
            self.assertEqual(403, self.post_json("/api/digests", {"date": "2026-10-22"}, headers={"Origin": "https://attacker.example"})[0])
            for payload in ({"date": "22/10/2026"}, {"date": "2026-10-22", "overwrite": "yes"}, {}, {"date": "2026-10-22", "model": "x"}):
                with self.subTest(payload=payload):
                    self.assertEqual(400, self.post_json("/api/digests", payload)[0])
            code, body = self.post_json("/api/digests", {"date": "2026-10-22"})
            self.assertEqual((200, {"date": "2026-10-22", "file": "2026-10-22.md", "frames": 2, "narrative": False, "overwritten": False}), (code, body))
            self.assertEqual((409, True), (lambda r: (r[0], r[1]["exists"]))(self.post_json("/api/digests", {"date": "2026-10-22"})))
            self.assertTrue(self.post_json("/api/digests", {"date": "2026-10-22", "overwrite": True})[1]["overwritten"])
            self.assertIn("digest_dir", self.get_json("/api/status")[1])
            text = (self.root / "library" / "digests" / "2026-10-22.md").read_text()
            self.assertIn("Narrative unavailable: review model Qwen3.8-27B-4bit is not loaded in oMLX", text)

    def test_digest_route_strips_absolute_paths_from_os_errors(self):
        none = {"version": None, "default_model": None, "loaded_models": []}
        failure = OSError("/Users/someone/Pictures/Lumen Library/digests: permission denied")
        with patch("lumen.library.get_server_status", return_value=none), patch("lumen.library.Library.digest_day", side_effect=failure):
            code, body = self.post_json("/api/digests", {"date": "2026-10-22"})
        self.assertEqual(400, code)
        self.assertNotIn("/Users", body["error"])
        self.assertIn("<path>", body["error"])

    def test_javascript_digest_button_confirms_overwrite_and_announces_result(self):
        html = (Path(__file__).parent.parent / "src/lumen/static/index.html").read_text()
        for needle in ('id="write-digest"', '<p id="digest-result"', '<dialog id="digest-confirm"', 'id="digest-confirm-yes"'):
            self.assertIn(needle, html)
        self.run_javascript_cleanup_regression("digest")

    def run_javascript_cleanup_regression(self, scenario):
        script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const harness = String.raw`
class Element {
  constructor() {
    this.children = []; this.attrs = {}; this.dataset = {}; this.style = { setProperty(name, value) { this[name] = value; } }; this.listeners = {}; this.value = ''; this.className = '';
    this.classList = {
      add: name => { if (!this.className.split(' ').includes(name)) this.className = (this.className + ' ' + name).trim(); },
      contains: name => this.className.split(' ').includes(name),
      remove: name => { this.className = this.className.split(' ').filter(item => item !== name).join(' '); },
    };
  }
  append(...children) { children.forEach(child => { if (child && typeof child === 'object') { child.parent = this; child.detached = false; } }); this.children.push(...children); }
  // A replaced child leaves the document, so document.querySelector stops finding it or anything inside it.
  replaceChildren(...children) { this.children.forEach(child => { if (child && typeof child === 'object') { child.parent = null; child.detached = true; } }); this.children = []; this.append(...children); }
  contains(node) { for (; node; node = node.parent) if (node === this) return true; return false; }
  setAttribute(name, value) { this.attrs[name] = value; }
  getAttribute(name) { return this.attrs[name]; }
  removeAttribute(name) { delete this.attrs[name]; }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  querySelector(selector) { return element('#import-form ' + selector); }
  closest(selector) {
    const test = { '.crop-card': node => node.classList.contains('crop-card'), '.reject-row': node => node.classList.contains('reject-row'), 'input, textarea, select': node => ['INPUT', 'TEXTAREA', 'SELECT'].includes(node.tagName), dialog: node => node.tagName === 'DIALOG', 'dialog form': node => node.tagName === 'FORM' && Boolean(node.parent?.closest('dialog')) }[selector];
    for (let node = this; node; node = node.parent) if (test?.(node)) return node;
    return null;
  }
  focus(options) { focused = this; this.focusOptions = options; }
  // A scenario sets box for a displayed size; otherwise scale 1: the width/height attributes, else the natural size (a fitted img smaller than its viewport).
  getBoundingClientRect() { return this.box || { left: 0, top: 0, width: this.width ?? this.naturalWidth, height: this.height ?? this.naturalHeight }; }
  setPointerCapture() {}
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(child => child !== this); this.parent = null; }
  scrollIntoView(options) { scrolled.push([this, options]); }
  scrollTo(options) { scrolled.push([this, options]); }
}
let focused = null;
const scrolled = [];
const stored = {};
function inspectorRating() {
  const tree = node => [node, ...(node.children || []).flatMap(tree)];
  return tree(element('#inspection')).find(node => node.id === 'rating') || null;
}
const elements = new Map();
// Attribute selectors walk the rendered trees in DOM order (rail, sheet, inspector), so hooks shared by cards and controls collide here as they would in a browser.
function byData(selector) {
  const match = /^\[data-([a-z-]+)(?:="([^"]*)")?\]$/.exec(selector);
  if (!match) return null;
  const key = match[1].replace(/-([a-z])/g, (_, letter) => letter.toUpperCase());
  const tree = node => [node, ...(node.children || []).flatMap(tree)];
  return ['#batch-list', '#contact-sheet', '#inspection'].flatMap(name => tree(element(name)))
    .filter(node => node.dataset && key in node.dataset && (match[2] === undefined || String(node.dataset[key]) === match[2]));
}
// Radios in one group are exclusive in a browser; the fake elements need it done by hand.
function pickStatus(value) {
  ['all', 'keepers', 'flag', 'none', 'reject'].forEach(name => { element('#status-' + name).checked = name === value; });
  return element('#status-' + value);
}
function attached(node) {
  for (let at = node; at; at = at.parent) if (at.detached) return null;
  return node;
}
function element(selector) {
  if (!elements.has(selector)) elements.set(selector, new Element());
  return elements.get(selector);
}
const tabElements = ['add', 'review', 'assist', 'astro', 'export', 'clear'].map(name => {
  const tab = element('#' + name + '-tab');
  tab.id = name + '-tab';
  tab.setAttribute('aria-controls', name + '-panel');
  tab.setAttribute('aria-selected', String(name === 'add'));
  element('#' + name + '-panel').hidden = name !== 'add';  // as the markup ships it
  return tab;
});
const frameTabElements = ['frame', 'crop', 'develop', 'exif'].map((name, index) => {
  const tab = element('#' + name + '-tab');
  tab.id = name + '-tab';
  tab.setAttribute('aria-controls', name + '-panel');
  tab.setAttribute('aria-selected', String(index === 0));
  return tab;
});
const scope = new Element(); scope.value = 'current';
const presetRadios = ['full', 'share', 'web'].map((value, index) => Object.assign(new Element(), { value, checked: index === 0 }));
const webRadio = presetRadios[2];
const recipes = ['tracked', 'untracked'].map((value, index) => Object.assign(new Element(), { value, checked: index === 0 }));
const nrModes = ['auto', 'off', 'manual'].map((value, index) => Object.assign(new Element(), { value, checked: index === 0 }));
const addSources = ['ingest', 'import'].map(value => Object.assign(element('#add-source-' + value), { value, checked: value === 'import' }));
element('#ingest-panel').hidden = true;  // as the markup ships it
const document = {
  get activeElement() { return focused; },
  listeners: {},
  addEventListener(name, callback) { this.listeners[name] = callback; },
  createElement: tag => Object.assign(new Element(), { tagName: tag.toUpperCase() }),
  querySelector: selector => selector === 'input[name="export-scope"]:checked' ? scope : selector === 'input[name="astro-recipe"]:checked' ? recipes.find(input => input.checked) : selector === 'input[name="export-preset"]:checked' ? presetRadios.find(input => input.checked) : selector === '.burst-frames' ? (() => { const tree = node => [node, ...(node.children || []).flatMap(tree)]; return tree(element('#contact-sheet')).find(node => node.className === 'burst-frames') ?? null; })() : byData(selector) ? byData(selector)[0] ?? null
    : selector === '#rating' ? inspectorRating() : attached(element(selector)),
  querySelectorAll: selector => {
    if (selector === '.frame') { const tree = node => [node, ...(node.children || []).flatMap(tree)]; return tree(element('#contact-sheet')).filter(item => item.className === 'frame'); }
    if (selector === '.batch-button' || selector === '.batch-select') { const tree = node => [node, ...(node.children || []).flatMap(tree)]; return tree(element('#batch-list')).filter(node => node.className === selector.slice(1)); }
    if (selector === '.tab-row [role="tab"]') return tabElements;
    if (selector === '#frame-tabs [role="tab"]') return frameTabElements;
    if (selector === 'input[name="astro-recipe"]') return recipes;
    if (selector === 'input[name="export-preset"]') return presetRadios;
    if (selector === 'input[name="develop-nr-mode"]') return nrModes;
    if (selector === 'input[name="add-source"]') return addSources;
    if (selector === '#astro-lights input') return element('#astro-lights').children.map(label => label.children[0]);
    if (selector === '[data-crop-action]') return [element('#primary-crops'), element('#alternative-crops')].flatMap(grid => grid.children.map(card => card.children.at(-1)));
    return byData(selector) || [];
  },
};
// Intervals are recorded, never scheduled: scenarios advance them deterministically with tick().
let activeTimers = 0;
let nextTimer = 0;
const timers = new Map();
// The find scenario records timeouts so its debounce is real; elsewhere they run at once.
const timeouts = new Map();
let nextTimeout = 0;
const observers = [];  // [node, callback] for crop-draw, which resizes the frame viewport
const window = { ResizeObserver: scenario === 'crop-draw' ? class { constructor(callback) { this.callback = callback; } observe(node) { observers.push([node, this.callback]); } } : undefined, setTimeout: callback => (scenario === 'find' ? (timeouts.set(++nextTimeout, callback), nextTimeout) : callback()), clearTimeout: id => { timeouts.delete(id); }, setInterval: (callback, delay) => { if (delay === 5000) return 0; activeTimers += 1; timers.set(++nextTimer, callback); return nextTimer; }, clearInterval: id => { if (timers.delete(id)) activeTimers -= 1; }, matchMedia: () => ({ matches: true }), getComputedStyle: node => ({ gridTemplateColumns: scenario === 'rows' && node?.className === 'burst-frames' ? '224px 224px' : 'none' }) };
// pollJob returns its promise; setImmediate then flushes the fire-and-forget load() once the mocked-fetch microtasks drain.
async function tick() { for (const cb of [...timers.values()]) await cb(); await new Promise(setImmediate); }
async function settle() { for (let i = 0; i < 10 && activeTimers; i++) await tick(); }
const location = { search: '', pathname: '/' };
const history = { replaceState(_state, _title, url) { const at = url.indexOf('?'); location.search = at < 0 ? '' : url.slice(at); } };
const localStorage = { getItem: key => stored[key] ?? (scenario.startsWith('astro-resume') && key === 'lumen-astro-job' ? '7' : scenario === 'tabs-remembered' && key === 'lumen-tab' ? 'export-tab' : scenario === 'tabs-remembered' && key === 'lumen-add-source' ? 'ingest' : scenario === 'fold-remembered' && key === 'lumen-tab' ? 'export-tab' : scenario === 'fold-remembered' && key === 'lumen-panel-collapsed' ? '1' : scenario === 'frame-view' && key === 'lumen-tab' ? 'compose-tab' : scenario === 'tiles-remembered' && key === 'lumen-tile-size' ? 'small' : scenario === 'rail-remembered' && key === 'lumen-rail-hidden' ? '1' : null), setItem(key, value) { stored[key] = value; }, removeItem(key) { delete stored[key]; } };
const photo = id => ({ id, name: 'photo-' + id + '.jpg', total_score: 0.8, preview_url: '/preview/' + id, decision: 'none', rating: 0 });
const decisionPosts = [];
const decisions = { 1: 'none', 2: 'none' };
const ratings = { 1: 0, 2: 0 };
const group = (id, ids) => ({ id, automatic_pick_id: ids[0], frame_count: ids.length, rejected_count: 0, photos: ids.map(photo) });
const picks = [];
const splitPosts = [];
const belongsGets = [];
const movePosts = [];
let belongsIds = [2, 1];
let belongsError = null;
const critiqueRequests = [];
const captionPosts = [];
const expandPosts = [];
const digestPosts = [];
const digestBusy = [];
let deferCritique = false;
const pendingTags = [];
let deferGroups = false;
const pendingGroups = [];
const pendingCritiques = [];
const storedCritique = { group_id: 1, photo_id: 3, name: 'b2.jpg', rationale: 'Best timing.', confidence: 0.72, candidate_ids: [1, 2, 3] };
let groups = scenario === 'default-tab' ? [] : scenario === 'belongs-with' ? [group(1, [1]), group(2, [2]), group(3, [3, 4])] : scenario === 'merge-keys' ? [group(1, [1]), group(2, [2]), group(3, [3])] : scenario === 'merge' || scenario === 'merge-batches' || scenario === 'rail-visibility' ? [group(1, [1]), group(2, [2])] : scenario === 'astro-sequence' ? [group(1, [1, 2, 3]), group(2, [4, 5])] : scenario.startsWith('astro') || scenario === 'critique' || scenario === 'advice-status' || scenario === 'loupe-strip' ? [group(1, [1, 2, 3])] : [group(1, [1, 2])];
if (scenario === 'astro-triage') groups[0].astro_cue = true;
if (scenario === 'export-watermark') Object.assign(stored, { 'lumen-watermark': '\u00a9 N. David', 'lumen-export-preset': 'web' });  // remembered from an earlier visit
if (scenario === 'export-bad-preset') stored['lumen-export-preset'] = 'huge';
if (scenario.startsWith('resume')) {  // seeded before the startup load, which is the only one that resumes
  const range = (start, count) => Array.from({ length: count }, (_, index) => start + index);
  groups = [group(1, [...range(1000, 249), 2]), group(2, [1, 3])];  // photo 2 is the 250th frame, past the first page
  stored['lumen-selected'] = scenario === 'resume' ? '2' : '99';
}
const triageRequests = [];
const triagePayload = () => ({ group_id: 1, astro_cue: scenario === 'astro-triage', lights: [1, 2, 3].map(id => ({
  photo_id: id, name: 'photo-' + id + '.jpg', sky: { class: id === 2 ? 'cloud' : 'night_sky', confidence: 0.91 }, confidence: 0.91,
  issues: id === 2 ? ['cloud_band'] : [], star_count: 40, trailing_warning: false, flagged: scenario === 'astro-triage' && id === 2 })) });
const astroPosts = [];
const debriefGets = [];
const reviewPosts = [];
const cataloguePosts = [];
const brightnessPosts = [];
const sequenceGets = [];
const tiffPosts = [];
let tiffRemoved = false;
const sequence = (id, extra = {}) => ({ group_id: id, started_at: '2026-12-03T21:04:00', ended_at: '2026-12-03T21:09:30', light_count: groups.find(item => item.id === id)?.photos.length ?? 0, exposure_seconds: 5, iso: null, aperture: null, focal_length: null, job_id: null, previous: null, next: null, ...extra });
const sequencesPayload = () => scenario !== 'astro-sequence' ? [sequence(1)]
  : groups.length === 1 ? [sequence(1, { job_id: 7 })]
  : [sequence(2, { started_at: '2026-12-03T21:11:00', ended_at: '2026-12-03T21:13:00', previous: { group_id: 1, light_count: 3, started_at: '2026-12-03T21:04:00', ended_at: '2026-12-03T21:09:30', same_settings: true } }),
     sequence(1, { job_id: 7, next: { group_id: 2, light_count: 2, started_at: '2026-12-03T21:11:00', ended_at: '2026-12-03T21:13:00', same_settings: true } })];
let polls = 0;
let cancels = 0;
let runs = 0;
const statusWrites = [];
Object.defineProperty(element('#astro-status'), 'textContent', { get() { return this._text || ''; }, set(value) { this._text = value; statusWrites.push(value); } });
const jobPayload = (status, progress, extra = {}) => ({ job_id: 7, kind: 'astro', status, progress, error: null, result: null, log_tail: ['log: Running command: register'], warnings: ['No flat frames supplied; stacking without flats.'], lights: 2, excluded_lights: 1, darks: 0, flats: 0, biases: 0, created_at: '', updated_at: '', ...extra });
const importJob = (status, progress, extra = {}) => ({ job_id: 9, kind: 'import', status, progress, label: null, processed: null, total: null, error: null, result: null, log_tail: [], created_at: '', updated_at: '', ...extra });
const browsePaths = scenario === 'ingest' ? ['/Volumes/CARD', '/Volumes/Primary', '/Volumes/Mirror'] : [];
const ingestPosts = [];
let ingestPolls = 0;
let ingestOutcome = { copied: 3, already_present: 1, verified: 4, skipped: 2, card_verified_everywhere: true, snapshot: '20261022T120000Z.sqlite3' };
const ingestCounts = extra => ({ copied: 0, verified: 0, already_present: 0, failed: 0, files: 4, skipped: 0, unreadable: 0, card_verified_everywhere: false, manifest: 'manifest.json', snapshot: null, ...extra });
const ingestJob = (status, progress, extra = {}) => ({ job_id: 11, kind: 'ingest', status, progress, label: null, processed: null, total: null, error: null, result: null, log_tail: [], created_at: '', updated_at: '', ingest: ingestCounts(), ...extra });
let darktableReady = true;
let refineError = null;
const exportPosts = [];
let exportPolls = 0;
let exportCancels = 0;
const exportJob = (status, progress, extra = {}) => ({ job_id: 17, kind: 'export', status, progress, label: null, processed: null, total: null, error: null, result: null, log_tail: [], created_at: '', updated_at: '', ...extra });
const developPosts = [];
const suggestPosts = [];
let suggestCount = 0;
let developPolls = 0;
let developSaveError = null;
const straightenAutoPosts = [];
const straightenAutoReplies = [];  // each a number, null, or { error }
let developPreviewExtra = {};  // a scenario's own render fields, laid over the shared ones
const developPreview = () => ({ image: 'data:image/jpeg;base64,RENDER', histogram: { y: [0.1, 0.2, 0.4, 0.1], r: [0.1, 0.2, 0.2, 0.1], g: [0.1, 0.1, 0.2, 0.1], b: [0.8, 0.05, 0.1, 0.05] }, defaults: { contrast: 0, sharpness: 1, luminance_nr: 0.004, color_nr: 0.5 }, neutral_temperature: 5600, neutral_tint: 7, ...developPreviewExtra });
const developJob = (status, progress, extra = {}) => ({ job_id: 21, kind: 'develop_group', status, progress, label: null, processed: null, total: null, error: null, result: null, log_tail: [], created_at: '', updated_at: '', ...extra });
const refinePosts = [];
let refinePolls = 0;
const refineJob = (status, progress, extra = {}) => ({ job_id: 13, kind: 'refine_previews', status, progress, label: null, processed: null, total: null, error: null, result: null, log_tail: [], created_at: '', updated_at: '', ...extra });
let groupLoads = 0;
let lastGroupsUrl = null;
const photoDetailRequests = [];
// URLs listed here wait until the scenario runs their entry in heldReplies, so replies can arrive out of order.
const holdUrls = new Set();
let fullStatus = 404;  // what /full/<id> answers when the frame view asks why the image failed
const heldReplies = [];
const gapPosts = [];
let keeperOverride = null;
let groupsError = null;
let resumeJobs = [];
let importPolls = 0;
const importPosts = [];
const tagPosts = [];
const keyPosts = [];
let remoteUsage = {};
const assistPosts = [];
let tagPolls = 0;
const tagJob = (status, progress, extra = {}) => ({ job_id: 15, kind: 'tag', status, progress, label: null, processed: null, total: null, error: null, result: null, log_tail: [], created_at: '', updated_at: '', ...extra });
const suggestionRows = () => [1, 2].map(id => ({ photo_id: id, name: 'photo-' + id + '.jpg', group_id: 1, problems: [{ kind: 'motion_blur', confidence: 0.84 }, { kind: 'eyes_closed', confidence: 0.61 }], confidence: 0.9, preview_url: '/preview/' + id + '?v=x' }));
let rejectRows = suggestionRows();
const rejectPosts = [];
const keywordPosts = [];
const placePosts = [];
const locationPosts = [];
const keywordData = { subjects: ['ice'], suggested: ['krill', 'gentoo penguin'] };
const untaggedKeywords = { subjects: [], suggested: [] };
const vocabState = { categories: { wildlife: ['gentoo penguin'], learned: ['spindrift', 'krill'] }, counts: { spindrift: 3, krill: 1 }, blocked: [] };
const vocabularyPosts = [];
const removals = [];
let cleared = { frames: 3, batches: 1 };
let clearedLoads = 0;
const clearedPosts = [];
const mergePosts = [];
const compositionReviews = [];
const cropMutations = [];
const cropId = 'crop-1111111111111111';
let activeCrop = null;
let reviewMode = 'success';
let networkDown = false;  // the browser's fetch itself fails, as when lumen serve restarts mid-request
let routeMissing = false;  // the route is absent, so the stdlib answers with an HTML error page, not JSON
let cropLoads = 0;
const cropRequests = [];
const exifRequests = [];
let deferCropLoads = false;
let deferReviews = false;
const pendingCropLoads = [];
const pendingReviews = [];
function cropPayload(active = activeCrop) {
  return {
    photo_id: 2, preview_url: '/preview/2?v=test', active_crop: active, source_width: 6000, source_height: 4000,
    candidates: [
      { id: 'crop-original', kind: 'original', aspect: 'native', rect: { left: 0, top: 0, width: 1, height: 1 }, pixel_box: [0, 0, 120, 90], remaining_megapixels: 0.01, rationale: '', primary: true, revealable: false, resolution_warning: '0.010800 MP remaining; below 12 MP' },
      { id: cropId, kind: 'centered-fallback', aspect: '1:1', rect: { left: 0.125, top: 0, width: 0.75, height: 1 }, pixel_box: [15, 0, 105, 90], remaining_megapixels: 8.1, rationale: 'centered fallback', primary: true, revealable: false, resolution_warning: '8.100000 MP remaining; below 12 MP' },
    ],
  };
}
async function fetch(url, options = {}) {
  if (holdUrls.delete(url)) return new Promise(resolve => heldReplies.push(() => resolve(fetch(url, options))));
  if (networkDown) throw new TypeError('NetworkError when attempting to fetch resource.');
  if (url === '/static/mark.svg') return { ok: true, status: 200 };  // the server heartbeat
  if (routeMissing) return { ok: false, status: 404, json: async () => { throw new SyntaxError("Unexpected token '<', \"<!DOCTYPE \"... is not valid JSON"); } };
  if (url.startsWith('/full/')) return { ok: false, status: fullStatus, json: async () => ({}) };
  let payload;
  let ok = true;
  let status = 200;
  if (url === '/api/status' && scenario === 'status-skew') payload = { omlx_live: { summary: 'Ready' }, tools: {}, jpeg_output_dir: '/managed/outputs/jpeg' };  // an older server without omlx_roles
  else if (url === '/api/status' && scenario === 'stale-server') payload = { omlx_live: { summary: 'Ready' }, stale: ['This server is running code older than the files on disk. Restart it with lumen serve, then reload this page.'], omlx_roles: { fast: { model: 'm', loaded: true }, review: { model: 'm', loaded: true } }, tools: {}, jpeg_output_dir: '/managed/outputs/jpeg' };
  else if (url === '/api/status' && scenario === 'remote-confirm') payload = { omlx_live: { summary: 'Ready', online: true }, ai_engine: 'base', ai_engine_host: '127.0.0.1:9', ai_engine_reachable: false, ai_usage: remoteUsage, review_models: [], omlx_roles: { fast: { model: 'f', loaded: true }, review: { model: 'r', loaded: true } }, tools: {}, jpeg_output_dir: '/managed/outputs/jpeg' };
  else if (url === '/api/status') payload = { omlx_live: { summary: 'Ready', online: true }, omlx_roles: { fast: { model: 'Qwen3-VL-8B-Instruct-4bit', loaded: scenario !== 'keywords-unloaded' }, review: { model: 'Qwen3.8-27B-4bit', loaded: scenario !== 'keywords-unloaded' } }, tools: { omlx: { available: false }, 'darktable-cli': { available: darktableReady }, 'siril-cli': { available: true } }, jpeg_output_dir: '/managed/outputs/jpeg', astro_output_dir: '/managed/outputs/astro', ingest_output_dir: '/managed/outputs/ingest', digest_dir: '/managed/digests' };
  else if (scenario.startsWith('workspace')) return httpFetch(apiBase + url, options);
  else if (/^\/api\/groups\/\d+\/critique$/.test(url)) {
    critiqueRequests.push([url, options.method]);
    if (options.method === 'POST') assert.deepEqual(JSON.parse(options.body), {});
    if (options.method === 'POST' && deferCritique) return new Promise(resolve => pendingCritiques.push(() => resolve({ ok: true, json: async () => ({ ...storedCritique, rationale: 'Fresh look.' }) })));
    payload = options.method === 'POST' ? { ...storedCritique, rationale: 'Fresh look.' } : { critique: scenario === 'critique' ? storedCritique : null };
  }
  else if (/^\/api\/groups\/\d+\/triage$/.test(url)) { assert.notEqual(options.method, 'POST'); triageRequests.push(url); payload = triagePayload(); }
  else if (groupsError && url.startsWith('/api/groups')) { lastGroupsUrl = url; ok = false; payload = { error: groupsError }; groupsError = null; }
  else if (url === '/api/groups' || url.startsWith('/api/groups?')) {
    groupLoads += 1; lastGroupsUrl = url;
    const keepers = groups.reduce((count, item) => count + item.photos.filter(p => p.decision !== 'reject' && (p.decision === 'flag' || p.id === item.automatic_pick_id)).length, 0);
    const frames = groups.reduce((count, item) => count + item.photos.length, 0);
    payload = { groups, photo_count: groups.reduce((count, item) => count + item.frame_count, 0), rejected_count: groups.reduce((count, item) => count + item.rejected_count, 0), counts: { filtered: frames, total: frames }, cameras: ['ILCE-7M4:1', 'ILCE-7RV:2'], keeper_count: keeperOverride ?? keepers };
  }
  else if (/^\/api\/photos\/\d+\/split$/.test(url)) {
    assert.deepEqual(JSON.parse(options.body), {}); splitPosts.push(url);
    const id = Number(url.split('/')[3]);
    groups = [group(1, groups[0].photos.map(item => item.id).filter(item => item !== id)), group(9, [id])];
    payload = { photo_id: id, group_id: 9, from_group_id: 1 };
  }
  else if (/^\/api\/photos\/\d+\/belongs-with/.test(url)) {
    belongsGets.push(url);
    if (belongsError) { ok = false; payload = { error: belongsError }; }
    else payload = { photo_id: Number(url.split('/')[3]), group_ids: belongsIds };
  }
  else if (/^\/api\/photos\/\d+\/move$/.test(url)) {
    const body = JSON.parse(options.body);
    movePosts.push({ url, body });
    groups = [group(1, [1]), group(2, [2, 3]), group(3, [4])];
    payload = { photo_id: 3, group_id: 2, from_group_id: 3, automatic_pick_id: 2 };
  }
  else if (/^\/api\/photos\/\d+\/pick$/.test(url)) { assert.deepEqual(JSON.parse(options.body), {}); picks.push(url); payload = { photo_id: Number(url.split('/')[3]), manual_pick: true }; }
  else if (url === '/api/jobs') payload = { jobs: resumeJobs };
  else if (url === '/api/previews/refine') {
    assert.equal(options.method, 'POST'); refinePosts.push(JSON.parse(options.body));
    if (refineError) { ok = false; payload = { error: refineError }; } else payload = refineJob('queued', 0);
  }
  else if (url === '/api/jobs/13') {
    refinePolls += 1;
    if (refinePolls < 3) payload = refineJob('running', 0.5, { label: 'photo-1.jpg', processed: 1, total: 2 });
    else {
      groups.forEach(item => item.photos.forEach(entry => { entry.preview_kind = 'refined'; entry.preview_url = '/preview/' + entry.id + '?v=0123456789abcdef-refined'; }));
      payload = refineJob('succeeded', 1, { processed: 2, total: 2, result: { refined: 2, skipped: 0, failed: 0 } });
    }
  }
  else if (url === '/api/import') { importPosts.push(JSON.parse(options.body)); payload = importJob('queued', 0); }
  else if (url === '/api/photos/tag-all') { assert.equal(options.method, 'POST'); tagPosts.push(JSON.parse(options.body)); payload = tagJob('queued', 0); }
  else if (url === '/api/jobs/15') {
    tagPolls += 1;
    payload = tagPolls < 2 ? tagJob('running', 0.5) : tagJob('succeeded', 1, { result: { tagged: 2, skipped: 0, failed: 0 } });
  }
  else if (url === '/api/jobs/9') {
    importPolls += 1;
    payload = importPolls < 3 ? importJob('running', 0.5, { label: 'DSC0001.ARW', processed: 1, total: 2 })
      : importJob('succeeded', 1, { label: 'DSC0002.ARW', processed: 2, total: 2, result: { discovered: 2, imported: 1, updated: 0, skipped: 1, failed: 0 } });
  }
  else if (/^\/api\/photos\/\d+\/(decision|rating)$/.test(url)) {
    assert.equal(options.method, 'POST');
    const id = Number(url.split('/')[3]);
    const body = JSON.parse(options.body);
    decisionPosts.push({ url, body });
    if ('decision' in body) decisions[id] = body.decision; else ratings[id] = body.rating;
    payload = { photo_id: id, decision: decisions[id], rating: ratings[id], group_id: 1, automatic_pick_id: decisions[1] === 'reject' ? 2 : 1 };
  }
  else if (url === '/api/vocabulary') { assert.equal(options.method, undefined); payload = JSON.parse(JSON.stringify(vocabState)); }
  else if (url === '/api/vocabulary/forget') {
    assert.equal(options.method, 'POST');
    const body = JSON.parse(options.body);
    vocabularyPosts.push(body);
    vocabState.categories.learned = vocabState.categories.learned.filter(word => word !== body.word);
    payload = { word: body.word, removed_from: vocabState.counts[body.word] };
  }
  else if (url === '/api/photos/reject-suggestions') { assert.equal(options.method, undefined); payload = { suggestions: rejectRows.map(row => ({ ...row })), count: rejectRows.length }; }
  else if (url === '/api/photos/reject-suggestions/decide') {
    assert.equal(options.method, 'POST');
    const body = JSON.parse(options.body);
    rejectPosts.push(body);
    if (body.decision === 'reject') body.photo_ids.forEach(id => { decisions[id] = 'reject'; });
    rejectRows = rejectRows.filter(row => !body.photo_ids.includes(row.photo_id));
    payload = { decided: body.photo_ids.map(id => ({ photo_id: id, decision: decisions[id], rating: ratings[id], group_id: 1, automatic_pick_id: decisions[1] === 'reject' ? 2 : 1 })), remaining: rejectRows.length };
  }
  else if (url === '/api/settings/key') { keyPosts.push(JSON.parse(options.body)); payload = { engine: 'online', key_saved: true }; }
  else if (url === '/api/photos/tag') {
    assert.equal(options.method, 'POST');
    tagPosts.push(JSON.parse(options.body));
    if (scenario === 'remote-confirm' && !tagPosts.at(-1).confirm_remote) { ok = false; status = 409; payload = { confirm_remote: { engine: 'base', label: 'Base', frames: 2 } }; }
    else payload = tagJob('queued', 0);
  }
  else if (url === '/api/photos/assist') { assert.equal(options.method, 'POST'); assistPosts.push(JSON.parse(options.body)); payload = tagJob('queued', 0, { kind: 'assist' }); }
  else if (url === '/api/photos/1/tag') { assert.equal(options.method, 'POST'); return new Promise(resolve => pendingTags.push(() => resolve({ ok: true, json: async () => ({ photo_id: 1 }) }))); }
  else if (/^\/api\/photos\/[12]\/keywords$/.test(url)) {
    assert.equal(options.method, 'POST');
    const body = JSON.parse(options.body);
    const id = Number(url.split('/')[3]);
    keywordPosts.push(body);
    const words = id === 1 ? keywordData : untaggedKeywords;  // photo 2 was never tagged
    const [from, to] = body.action === 'add' ? [words.suggested, words.subjects] : [words.subjects, words.suggested];
    if (from.includes(body.keyword)) from.splice(from.indexOf(body.keyword), 1);  // a typed word was never suggested
    to.push(body.keyword);
    payload = { photo_id: id, subjects: [...words.subjects], suggested: [...words.suggested] };
  }
  else if (/^\/api\/photos\/[12]\/place$/.test(url)) {
    assert.equal(options.method, 'POST');
    const body = JSON.parse(options.body);
    placePosts.push(body);
    if (!body.name.trim()) { ok = false; payload = { error: 'place name must be 1-80 characters and country at most 60' }; }
    else payload = { photo_ids: body.scope === 'frame' ? [Number(url.split('/')[3])] : [1, 2], name: body.name, country: body.country || null, remembered: body.remember };  // radius_km rides along; the server decides who is near
  }
  else if (/^\/api\/photos\/[12]\/location$/.test(url)) {
    assert.equal(options.method, 'POST');
    const body = JSON.parse(options.body);
    locationPosts.push(body);
    payload = { photo_ids: [Number(url.split('/')[3])], latitude: -33.92, longitude: 18.42, place: 'Hide', country: null, location_typed: true };
  }
  else if (url === '/api/digests') {
    assert.equal(options.method, 'POST');
    const body = JSON.parse(options.body);
    digestPosts.push(body);
    digestBusy.push([state.busy, element('#write-digest').disabled]);
    if (body.overwrite === true) payload = { date: body.date, file: body.date + '.md', frames: 2, narrative: false, overwritten: true };
    else { ok = false; payload = { error: 'digest exists; confirm overwrite', exists: true }; }
  }
  else if (url === '/api/search/expand') {
    assert.equal(options.method, 'POST');
    expandPosts.push(JSON.parse(options.body));
    payload = { query: 'seabirds', terms: ['tern', 'gull'], text: 'seabirds | tern | gull' };
  }
  else if (/^\/api\/photos\/1\/caption(\/edit)?$/.test(url)) {
    const body = JSON.parse(options.body);
    captionPosts.push({ url, body });
    payload = url.endsWith('/edit') ? { photo_id: 1, ...body } : { photo_id: 1, caption: 'Drafted.', alt_text: 'Drafted alt.' };
  }
  else if (/^\/api\/photos\/\d+\/straighten-auto$/.test(url)) {
    straightenAutoPosts.push({ url, body: JSON.parse(options.body) });
    const reply = straightenAutoReplies.shift();
    if (reply?.error) { ok = false; payload = { error: reply.error }; }
    else payload = { photo_id: Number(url.split('/')[3]), straighten_auto: reply ?? null };
  }
  else if (/^\/api\/photos\/\d+\/develop\/suggest$/.test(url)) {
    suggestPosts.push(JSON.parse(options.body));
    suggestCount += 1;
    payload = suggestCount === 1
      ? { settings: { exposure_ev: 0.8, clarity: 0.2 }, rationale: 'The top of the histogram is empty, so nothing reaches white; +0.8 EV fills it.' }
      : { settings: { exposure_ev: 0.6 }, rationale: 'Pulled back and the warmth left alone.' };
    if (scenario === 'develop-straighten') payload.settings.straighten_deg = 1.4;  // the measured angle, accepted
  }
  else if (/^\/api\/photos\/\d+\/develop(\/preview|\/apply-to-group)?$/.test(url)) {
    assert.equal(options.method, 'POST');
    const body = JSON.parse(options.body);
    developPosts.push({ url, body, signal: options.signal });
    if (url.endsWith('/apply-to-group')) payload = developJob('queued', 0);
    else if (!url.endsWith('/preview')) {
      if (developSaveError) { ok = false; payload = { error: developSaveError }; }
      else payload = { photo_id: Number(url.split('/')[3]), develop: Object.keys(body.settings).length ? body.settings : null, preview_url: '/preview/1?v=saved-developed' };
    }
    else payload = developPreview();
  }
  else if (url === '/api/jobs/21') {
    developPolls += 1;
    payload = developPolls < 2 ? developJob('running', 0.5, { processed: 1, total: 2 })
      : developJob('succeeded', 1, { processed: 2, total: 2, result: { applied: 2, skipped_non_raw: 0, skipped_offline: 1, failed: 0 } });
  }
  else if (/^\/api\/photos\/[1-5]$/.test(url) && photoDetailRequests.push(url)) payload = { metrics: { sharpness: 0.8, exposure: 0.8, eye_quality: null },
    develop: scenario === 'develop' && url.endsWith('/1') ? { exposure_ev: 0.5 } : scenario === 'develop-straighten' && url.endsWith('/1') ? { exposure_ev: 0.5, straighten_deg: 2 } : null,
    advice: scenario === 'advice-status' && url.endsWith('/1') ? { settings: { exposure_ev: 0.5 }, rationale: 'lift' } : null,
    straighten_auto: scenario === 'develop-straighten' && url.endsWith('/1') ? 1.4 : null,
    photo: Object.assign({ format: 'ARW', is_raw: true, offline: scenario === 'develop-offline' },
      (scenario === 'place-line' || scenario === 'place-edit') && url.endsWith('/1') ? { latitude: -24.74351, longitude: 26.25732, altitude: null, place: 'Madikwe Game Reserve', place_country: 'South Africa' }
      : scenario === 'location' && url.endsWith('/1') ? { latitude: -24.1234, longitude: 31.5678, altitude: 312.4 } : { latitude: null, longitude: null, altitude: null }),
    tags: scenario === 'caption' && url.endsWith('/1') ? { model: 'review-model', data: { description: 'Penguins on ice', caption: 'Porpoising.', alt_text: 'Penguins leaping.' } }
      : scenario.startsWith('keyword') && url.endsWith('/1') ? { model: 'fast-model', data: { description: 'Penguins on ice', subjects: [...keywordData.subjects], suggested: [...keywordData.suggested], species: [{ name: 'gentoo penguin', confidence: 0.82 }] } } : null, warnings: scenario === 'raw-warning' && url.endsWith('/2') ? ['Sony reduced-size lossless raw; darktable cannot decode it'] : [] };
  else if (/^\/api\/photos\/\d+\/exif$/.test(url)) {
    exifRequests.push(url);
    const id = Number(url.split('/')[3]);
    payload = { photo_id: id, fields: scenario === 'astro-sequence'
      ? [{ label: 'Focal length', value: '28.0 mm' }, { label: 'Aperture', value: 'f/4.0' }, { label: 'Shutter speed', value: '5 s' }, { label: 'ISO', value: id >= 4 ? '6400' : '3200' }]
      : [{ label: 'Camera', value: 'ILCE-7CM2' }, { label: 'ISO', value: '100' }] };
  }
  else if (/^\/api\/photos\/\d+\/crops$/.test(url)) {
    cropLoads += 1;
    cropRequests.push(url);
    if (deferCropLoads) return new Promise(resolve => pendingCropLoads.push(value => resolve({ ok: true, json: async () => value })));
    const id = Number(url.split('/')[3]);
    payload = { ...cropPayload(activeCrop?.photo_id && activeCrop.photo_id !== id ? null : activeCrop), photo_id: id };  // a drawn crop belongs to its own frame
    if (scenario === 'advice-status') payload.review = { candidate_id: payload.candidates[0].id, rationale: 'tighter', confidence: 0.8 };
  }
  else if (/\/composition-review$/.test(url)) {
    compositionReviews.push(url);
    if (deferReviews) return new Promise(resolve => pendingReviews.push(value => resolve({ ok: true, json: async () => value })));
    if (reviewMode === 'failure') { ok = false; payload = { error: 'local composition review is unavailable for this photo' }; }
    else payload = { candidate_id: reviewMode === 'mismatch' ? 'crop-2222222222222222' : cropId, rationale: 'Keep the context.', confidence: 0.7 };
  } else if (/\/crop(?:\/clear)?$/.test(url)) {
    assert.equal(options.method, 'POST');
    const body = JSON.parse(options.body);
    cropMutations.push({ url, body });
    if (url.endsWith('/clear')) { assert.deepEqual(body, {}); activeCrop = null; payload = { photo_id: 2, active_crop: null }; }
    else if (body.candidate_id === 'crop-manual') { assert.deepEqual(Object.keys(body), ['candidate_id', 'rect', 'aspect']); activeCrop = { ...body, photo_id: Number(url.split('/')[3]) }; payload = activeCrop; }
    else { assert.deepEqual(body, { candidate_id: cropId }); activeCrop = { candidate_id: cropId }; payload = activeCrop; }
  }
  else if (url === '/api/groups/merge') {
    assert.equal(options.method, 'POST');
    mergePosts.push(JSON.parse(options.body));
    groups = scenario === 'astro-sequence' ? [group(1, [1, 2, 3, 4, 5])] : [group(1, [1, 2])];
    payload = { group_id: 1, merged_group_ids: [2], photo_count: groups[0].photos.length, automatic_pick_id: 1 };
  }
  else if (/^\/api\/groups\/\d+\/remove$/.test(url)) {
    assert.equal(options.method, 'POST');
    assert.deepEqual(JSON.parse(options.body), {});
    removals.push(url);
    const id = Number(url.split('/')[3]);
    const removed = groups.find(item => item.id === id);
    groups = groups.filter(item => item.id !== id);
    payload = { photos_removed: removed.photos.length, files_removed: 3, trash_path: '/managed/trash/recovery', snapshot_path: '/managed/trash/recovery/catalog.sqlite3' };
  } else if (url === '/api/library/cleared') {
    assert.equal(options.method, undefined);
    clearedLoads += 1;
    payload = { ...cleared, seed: { snapshots: 0, skipped: 0, added: 0 } };
  } else if (url === '/api/library/remove-cleared') {
    assert.equal(options.method, 'POST');
    clearedPosts.push(JSON.parse(options.body));
    payload = { photos_removed: cleared.frames, files_removed: 2, trash_path: '/managed/trash/recovery', snapshot_path: '/managed/trash/recovery/catalog.sqlite3' };
    cleared = { frames: 0, batches: 0 };
  } else if (url === '/api/browse') payload = { path: browsePaths.shift() || '/cal/darks', cancelled: false };
  else if (url === '/api/ingest') { ingestPosts.push(JSON.parse(options.body)); payload = ingestJob('queued', 0); }
  else if (url === '/api/jobs/11') {
    ingestPolls += 1;
    payload = ingestPolls < 3 ? ingestJob('running', 0.25, { label: 'DSC00001.ARW', processed: 1, total: 4, ingest: ingestCounts({ copied: 1, verified: 1 }) })
      : ingestJob('succeeded', 1, { label: 'DSC00004.ARW', processed: 4, total: 4, ingest: ingestCounts(ingestOutcome) });
  }
  else if (url === '/api/export') {
    assert.equal(options.method, 'POST'); exportPosts.push(JSON.parse(options.body));
    payload = exportPosts.at(-1).scope === 'current' ? { results: [{ photo_id: exportPosts.at(-1).photo_id, success: true, output: '/managed/outputs/jpeg/photo-2.jpg' }] } : exportJob('queued', 0);
  }
  else if (url === '/api/jobs/17/cancel') { assert.deepEqual(JSON.parse(options.body), {}); exportCancels += 1; payload = exportJob('cancelled', 0.5, { label: 'photo-1.jpg', processed: 1, total: 2, result: { exported: 1, failed: 0, skipped: 0 } }); }
  else if (url === '/api/jobs/17') {
    exportPolls += 1;
    payload = exportPolls < 3 || scenario === 'export-cancel' ? exportJob('running', 0.5, { label: 'photo-1.jpg', processed: 1, total: 2 })
      : exportJob('succeeded', 1, { label: 'photo-2.jpg', processed: 2, total: 2, result: { exported: 1, failed: 1, skipped: 0 }, log_tail: ['photo-2.jpg: bad render'] });
  }
  else if (url === '/api/burst-gap') { assert.equal(options.method, 'POST'); gapPosts.push(JSON.parse(options.body)); payload = { burst_gap_seconds: gapPosts.at(-1).seconds, groups: 1 }; }
  else if (url === '/api/astro/jobs') { assert.equal(options.method, 'POST'); astroPosts.push(JSON.parse(options.body)); payload = jobPayload('queued', 0, { recipe: astroPosts.at(-1).recipe, white_balance: astroPosts.at(-1).white_balance, foreground: astroPosts.at(-1).foreground, brightness: astroPosts.at(-1).brightness }); }
  else if (url === '/api/astro/jobs/7/brightness') { assert.equal(options.method, 'POST'); brightnessPosts.push(JSON.parse(options.body)); payload = { brightness: brightnessPosts.at(-1).brightness, photo_id: 2 }; }
  else if (url === '/api/astro/jobs/7/run') { assert.deepEqual(JSON.parse(options.body), {}); runs += 1; const { recipe, white_balance, foreground, brightness } = astroPosts.at(-1) || {}; payload = jobPayload('queued', 0, { recipe, white_balance, foreground, brightness }); }
  else if (url === '/api/astro/jobs/7/cancel') { assert.deepEqual(JSON.parse(options.body), {}); cancels += 1; payload = jobPayload('cancelled', 0.5); }
  else if (url.startsWith('/api/astro/jobs/7/debrief?place=')) { const place = url.split('=')[1]; debriefGets.push(place); payload = { place, happened: ['Frame 1 (a.ARW) trailed: ' + place + '.'], try_now: ['Exclude frame 1 and prepare again.'], next_time: { settings: place === 'ship' ? '1 s · f/2 · ISO 12800 · 40 lights' : '5 s · f/4 · ISO 6400 · 25 lights', reasons: ['Reason for ' + place + '.'] }, review: null }; }
  else if (url === '/api/astro/jobs/7/review') { assert.equal(options.method, 'POST'); reviewPosts.push(JSON.parse(options.body)); payload = { notes: ['Thin cloud low on the left.', 'The horizon tilts.'] }; }
  else if (url === '/api/astro/jobs/7/catalogue') { assert.equal(options.method, 'POST'); cataloguePosts.push(JSON.parse(options.body)); payload = { photo_id: 2 }; }
  else if (url.startsWith('/api/astro/sequences')) { assert.equal(options.method, undefined); sequenceGets.push(url); payload = { sequences: sequencesPayload() }; }
  else if (url === '/api/astro/jobs/7/remove-tiff') { assert.equal(options.method, 'POST'); tiffPosts.push(JSON.parse(options.body)); payload = { job_id: 7, removed_bytes: tiffRemoved ? 0 : 212000000 }; tiffRemoved = true; }
  else if (url === '/api/astro/jobs/7/reveal') { assert.deepEqual(JSON.parse(options.body), {}); payload = { path: '/managed/outputs/astro/7' }; }
  else if (url === '/api/astro/jobs/7' || url === '/api/jobs/7') {
    polls += 1;
    if ((polls < 3 && !['astro-resume-done', 'astro-sequence'].includes(scenario)) || scenario === 'astro-cancel') payload = jobPayload('running', polls === 1 ? 0.1 : 0.12);
    else if (scenario === 'astro-fail') payload = jobPayload('failed', 0.5, { error: 'Siril exited with exit code 3' });
    else payload = jobPayload('succeeded', 1, { result: { artifact_id: 1, name: tiffRemoved ? null : 'result.tif', preview: 'preview.jpg', tiff_bytes: tiffRemoved ? null : 212000000 }, brightness: brightnessPosts.at(-1)?.brightness ?? null });
  } else throw new Error('Unexpected request: ' + url);
  if (deferGroups && url.startsWith('/api/groups')) { const reply = { ok, json: async () => payload }; return new Promise(resolve => pendingGroups.push(() => resolve(reply))); }
  return { ok, status, json: async () => payload };
}
// Boxes the markup ships checked; the fake elements start unchecked.
element('#export-dated-folder').checked = true;
element('#loupe-dated-folder').checked = true;
`;
const regression = `
(async () => {
  await new Promise(setImmediate);
  if (scenario.startsWith('workspace')) {
    await load();
    const expected = scenario === 'workspace-mixed' ? 2 : 1;
    assert.equal(element('#workspace-cleanup-count').textContent, scenario === 'workspace-mixed' ? '1 batch · 2 frames' : '0 batches · 1 frame');
    assert.ok(element('#clear-help').textContent.includes('all ' + expected + ' frame'));
    assert.equal(element('#photo-count').textContent, scenario === 'workspace-mixed' ? '1 frame' : '0 frames');
    if (scenario === 'workspace-mixed') {
      await inspect(state.groups[0].photos[0]);
      assert.equal(element('#group-cleanup-count').textContent, 'Burst 1 · 1 frame');
    }
    assert.equal(element('#clear-workspace').disabled, true);
    const confirmation = element('#clear-confirmation');
    for (const value of ['clear', 'CLEAR ', 'CLEAR']) {
      confirmation.value = value;
      confirmation.listeners.input();
      assert.equal(element('#clear-workspace').disabled, value !== 'CLEAR');
    }
    await element('#clear-workspace').listeners.click();
    assert.ok(element('#clear-status').textContent.startsWith('Removed ' + expected + ' frame'));
    assert.equal(element('#workspace-cleanup-count').textContent, '0 batches · 0 frames');
    assert.ok(element('#clear-help').textContent.includes('all 0 frames'));
    assert.equal(element('#clear-workspace').disabled, true);
    assert.equal(confirmation.value, '');
    assert.equal(state.selectedId, null);
    assert.equal(state.selectedGroupId, null);
    return;
  }
  if (scenario === 'job-strip') {
    await load();
    const loadsBefore = groupLoads;
    element('#import-path').value = '/Volumes/Card';
    await element('#import-form').listeners.submit({ preventDefault() {}, currentTarget: element('#import-form') });
    assert.equal(state.job.status, 'queued');
    assert.equal(state.busy, true, 'a queued job keeps the workspace busy');
    assert.equal(activeTimers, 1, 'polling starts as soon as the import is accepted');
    assert.equal(element('#job-strip').hidden, false);
    assert.ok(element('#announcer').textContent.includes('Import'));
    for (const name of ['#import-form button[type="submit"]', '#browse-path', '#remove-group', '#browse-xmp']) assert.equal(element(name).disabled, true, name + ' is disabled during a job');
    assert.deepEqual([element('#cancel-job').disabled, element('#cancel-job').textContent, element('#cancel-job').className], [false, 'Cancel job', 'danger']);
    assert.equal(element('#tag-all').disabled, true, 'tag-all is structural: one job at a time');
    assert.equal(state.cullingBlocked, false, 'culling continues while an import runs');
    assert.equal(element('#open-compare').disabled, true, 'compare still needs two marked frames');
    await decide(state.groups[0].photos[1], 'decision', 'reject');
    assert.deepEqual(decisionPosts.at(-1), { url: '/api/photos/2/decision', body: { decision: 'reject' } }, 'a reject posts during an import');
    assert.ok(element('#announcer').textContent.includes('rejected'));
    assert.equal(state.busy, true, 'the import still holds structural actions');
    await tick();
    assert.equal(state.job.status, 'running');
    assert.ok(element('#job-label').textContent.includes('1 of 2'));
    assert.ok(element('#job-label').textContent.includes('DSC0001.ARW'));
    assert.equal(element('#job-progress').value, 50);
    assert.equal(element('#import-form button[type="submit"]').disabled, true);
    assert.equal(groupLoads, loadsBefore, 'groups are not refreshed while the job runs');
    await settle();
    assert.equal(activeTimers, 0, 'polling stops on a terminal state');
    assert.equal(state.job.status, 'succeeded');
    assert.equal(state.busy, false);
    assert.ok(element('#job-status').textContent.includes('finished'));
    assert.ok(element('#job-status').textContent.includes('1 skipped'));
    assert.ok(element('#announcer').textContent.includes('finished'));
    assert.equal(groupLoads, loadsBefore + 1, 'load() runs once when the job ends');
    assert.equal(element('#import-form button[type="submit"]').disabled, false);
    assert.deepEqual([element('#cancel-job').disabled, element('#cancel-job').textContent, element('#cancel-job').className], [false, 'Clear', 'secondary'], 'a finished job offers Clear');
    element('#cancel-job').listeners.click();
    assert.equal(element('#job-strip').hidden, true, 'Clear hides the strip');
    importPolls = 0;
    resumeJobs = [jobPayload('queued', 0), importJob('queued', 0)];
    await load();
    assert.equal(state.job.kind, 'import', 'a queued job from another tab is resumed; a prepared astro stack is not');
    assert.equal(state.job.status, 'queued');
    assert.equal(activeTimers, 1);
    resumeJobs = [];
    await settle();
    assert.equal(activeTimers, 0);
    assert.equal(state.job.status, 'succeeded');
    assert.equal(element('#tag-all').disabled, false);
    element('#retag-all').checked = true;
    await element('#tag-all').listeners.click();
    assert.deepEqual(tagPosts, [{ retag: true }]);
    assert.equal(state.job.kind, 'tag');
    assert.equal(activeTimers, 1, 'the accepted tag job is watched');
    assert.equal(element('#announcer').textContent, 'Tagging queued.');
    assert.equal(element('#tag-all').disabled, true);
    assert.equal(element('#retag-all').disabled, true);
    const posted = decisionPosts.length;
    await decide(state.groups[0].photos[1], 'decision', 'none');
    assert.equal(decisionPosts.length, posted, 'culling is refused while tagging runs');
    assert.equal(element('#announcer').textContent, 'Culling is paused while tagging runs.');
    assert.equal(element('#open-compare').disabled, true);
    await settle();
    assert.equal(state.job.status, 'succeeded');
    assert.equal(element('#job-status').textContent, 'Tagging finished. 2 tagged, 0 skipped, 0 failed.');
    assert.equal(element('#tag-all').disabled, false);
    await decide(state.groups[0].photos[1], 'decision', 'none');
    assert.equal(decisionPosts.length, posted + 1, 'culling resumes when the tag job ends');
    return;
  }
  if (scenario === 'decisions') {
    await load();
    element('#export-tab').listeners.click();
    const loadsBefore = groupLoads;
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const texts = id => tree(card(id)).map(node => node.textContent);
    const control = value => tree(element('#inspection')).find(node => node.dataset?.decisionControl === value);
    assert.equal(element('#keeper-count').textContent, '1 keeper');
    await inspect(state.groups[0].photos[1]);
    await control('flag').listeners.click();
    assert.deepEqual(decisionPosts.at(-1), { url: '/api/photos/2/decision', body: { decision: 'flag' } });
    assert.ok(texts(2).includes('Flagged'));
    assert.equal(element('#keeper-count').textContent, '2 keepers', 'a flagged alternate is a keeper');
    assert.equal(element('#announcer').textContent, 'photo-2 flagged');
    await inspect(state.groups[0].photos[0]);
    state.busy = true;
    updateWorkflow();
    assert.equal(control('reject').disabled, true, 'decision controls are disabled while busy');
    assert.ok(document.querySelectorAll('.frame').every(item => item.disabled !== true), 'frame cards stay usable while busy');
    state.busy = false;
    updateWorkflow();
    await control('reject').listeners.click();
    assert.deepEqual(decisionPosts.at(-1), { url: '/api/photos/1/decision', body: { decision: 'reject' } });
    assert.equal(focused, control('reject'), 'focus returns to the re-rendered Reject control, not a frame card');
    assert.ok(document.querySelectorAll('.frame').every(item => item.disabled !== true));
    assert.equal(groupLoads, loadsBefore, 'a decision updates cards in place without load()');
    assert.ok(texts(1).includes('Rejected'));
    assert.ok(card(1).getAttribute('aria-label').includes('rejected'));
    assert.ok(!texts(1).includes('Best'), 'the rejected pick loses its Best mark');
    assert.ok(texts(2).includes('Best'), 'the next frame is promoted in place');
    assert.equal(element('#keeper-count').textContent, '1 keeper');
    assert.equal(element('#announcer').textContent, 'photo-1 rejected');
    assert.ok(tree(element('#inspection')).some(node => node.textContent === 'Decision: Rejected · Rating 0'));
    const rating = tree(element('#inspection')).find(node => node.id === 'rating');
    assert.equal(rating.children.length, 6);
    rating.value = '3';
    await rating.listeners.change();
    assert.deepEqual(decisionPosts.at(-1), { url: '/api/photos/1/rating', body: { rating: 3 } });
    assert.ok(texts(1).includes('Rating 3'));
    assert.equal(focused.id, 'rating');
    assert.equal(element('#announcer').textContent, 'Rating 3 set for photo-1');
    await control('none').listeners.click();
    assert.equal(element('#announcer').textContent, 'photo-1 decision cleared');
    assert.ok(texts(2).includes('Flagged') && !texts(2).includes('Best'));
    assert.ok(texts(1).includes('Best') && !texts(1).includes('Rejected'));
    assert.equal(groupLoads, loadsBefore);
    await pickStatus('reject').listeners.change();
    assert.equal(groupLoads, loadsBefore + 1, 'choosing Rejected reloads with the rejected frames');
    assert.equal(lastGroupsUrl, '/api/groups?decision=reject');
    return;
  }
  if (scenario === 'keywords' || scenario === 'keywords-unloaded') {
    keeperOverride = 2;
    await load();
    const loaded = scenario === 'keywords';
    assert.equal(element('#tag-keepers').textContent, 'Tag keepers (2)');
    const state_ = loaded ? 'loaded' : 'not loaded';
    assert.equal(element('#system-status').textContent, 'Local AI online');
    assert.equal(element('#ai-availability').textContent, loaded ? '' : 'Fast model Qwen3-VL-8B-Instruct-4bit is not loaded in oMLX. Load it in oMLX, then reload this page.');
    assert.equal(element('#frame-ai-availability').textContent, element('#ai-availability').textContent, 'the frame view repeats the one line');
    assert.equal(element('#system-status').getAttribute('data-stale'), undefined, 'a current server carries no warning');
    const aiTree = node => [node, ...(node.children || []).flatMap(aiTree)];
    if (!loaded) {
      assert.equal(element('#assist-keepers').disabled, true, 'the combined run waits for both models');
      for (const id of ['#tag-keepers', '#tag-all']) {
        assert.equal(element(id).disabled, true, id + ' waits for the fast model');
      }
      await inspect(state.groups[0].photos[0]);
      const tagPhoto = aiTree(element('#inspection')).find(node => node.dataset?.tagPhoto === 'true');
      assert.equal(tagPhoto.disabled, true, 'the per-photo tag button waits for the fast model');
      assert.ok(!aiTree(element('#inspection')).some(node => node.id?.endsWith('-availability')), 'the frame-level line replaces per-block reasons');
      state.composition = { photo_id: state.selectedId };
      updateWorkflow();
      assert.equal(element('#ask-composition-ai').disabled, true, 'composition review waits for the review model');
      return;
    }
    assert.equal(element('#tag-all').disabled, false);
    assert.equal(element('#tag-keepers').disabled, false);
    const loadsBefore = groupLoads;
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const list = id => tree(element('#inspection')).find(node => node.id === id);
    const texts = id => tree(list(id)).map(node => node.textContent);
    const labelled = label => tree(element('#inspection')).find(node => node.getAttribute?.('aria-label') === label);
    await inspect(state.groups[0].photos[0]);
    assert.ok(texts('keywords').includes('ice'));
    assert.ok(texts('suggested-keywords').includes('krill'));
    assert.ok(texts('suggested-keywords').includes('gentoo penguin (species, 82%)'), 'a species below the vocabulary threshold stays a labelled suggestion');
    assert.ok(!texts('suggested-keywords').some(text => text?.startsWith('Species:')), 'no separate species line');
    assert.ok(labelled('Add keyword gentoo penguin'));
    await labelled('Add keyword krill').listeners.click();
    assert.deepEqual(keywordPosts, [{ action: 'add', keyword: 'krill' }]);
    assert.ok(texts('keywords').includes('krill'));
    assert.ok(!texts('suggested-keywords').includes('krill'));
    assert.equal(focused, labelled('Remove keyword krill'), 'focus moves to the undo control');
    assert.equal(element('#announcer').textContent, 'Keyword krill added to photo-1.jpg');
    await labelled('Remove keyword ice').listeners.click();
    assert.deepEqual(keywordPosts.at(-1), { action: 'remove', keyword: 'ice' });
    assert.ok(texts('suggested-keywords').includes('ice'));
    assert.equal(element('#announcer').textContent, 'Keyword ice removed from photo-1.jpg');
    assert.equal(groupLoads, loadsBefore, 'keyword changes re-render in place without load()');
    const control = value => tree(element('#inspection')).find(node => node.dataset?.decisionControl === value);
    const tagging = tree(element('#inspection')).find(node => node.dataset?.tagPhoto === 'true').listeners.click();
    await new Promise(setImmediate);
    assert.equal(state.busy, false, 'tagging one frame never sets busy');
    assert.equal(control('reject').disabled, false, 'culling continues while the fast model answers');
    assert.equal(tree(element('#inspection')).find(node => node.className === 'ai-task' && node.dataset.key === 'tag:1').textContent, 'Tags running…');
    pendingTags.shift()();
    await tagging;
    assert.equal(control('reject').disabled, false);
    assert.equal(tree(element('#inspection')).find(node => node.className === 'ai-task' && node.dataset.key === 'tag:1').textContent, 'Tags ready');
    await element('#tag-keepers').listeners.click();
    assert.deepEqual(tagPosts, [{ scope: 'keepers' }]);
    assert.equal(element('#tag-keepers').disabled, true, 'one job at a time');
    await settle();
    assert.equal(state.job.status, 'succeeded');
    return;
  }
  if (scenario === 'keyword-typed') {
    await load();
    assert.deepEqual(element('#vocabulary-words').children.map(option => option.value), ['gentoo penguin', 'spindrift', 'krill'], 'every vocabulary word is offered once per load');
    await inspect(state.groups[0].photos[0]);
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const byId = id => tree(element('#inspection')).find(node => node.id === id);
    const texts = id => tree(byId(id)).map(node => node.textContent);
    const input = byId('keyword-input');
    assert.equal(input.getAttribute('list'), 'vocabulary-words');
    assert.equal(tree(element('#inspection')).find(node => node.tagName === 'LABEL' && node.htmlFor === 'keyword-input').textContent, 'Add a keyword');
    assert.equal(byId('keyword-add').textContent, 'Add');
    input.value = 'Lion';
    await input.listeners.keydown({ key: 'Enter', preventDefault() {} });
    assert.deepEqual(keywordPosts, [{ action: 'add', keyword: 'Lion' }]);
    assert.ok(texts('keywords').includes('Lion'));
    const fresh = byId('keyword-input');
    assert.equal(fresh.value, '');
    assert.equal(focused, fresh, 'focus returns to the input for the next word');
    assert.equal(element('#announcer').textContent, 'Keyword Lion added to photo-1.jpg');
    fresh.value = 'lion';
    await fresh.listeners.keydown({ key: 'Enter', preventDefault() {} });
    assert.equal(keywordPosts.length, 1, 'a duplicate is refused without a round trip');
    assert.equal(element('#announcer').textContent, 'Keyword lion is already on photo-1.jpg');
    fresh.value = ' seal ';
    await byId('keyword-add').listeners.click();
    assert.deepEqual(keywordPosts.at(-1), { action: 'add', keyword: 'seal' });
    await inspect(state.groups[0].photos[1]);
    assert.equal(state.details.tags, null, 'photo 2 was never tagged');
    byId('keyword-input').value = 'Zebra';
    await byId('keyword-input').listeners.keydown({ key: 'Enter', preventDefault() {} });
    assert.deepEqual(keywordPosts.at(-1), { action: 'add', keyword: 'Zebra' });
    assert.ok(texts('keywords').includes('Zebra'), 'an untagged keeper takes a typed keyword');
    assert.equal(element('#announcer').textContent, 'Keyword Zebra added to photo-2.jpg');
    assert.deepEqual(element('#vocabulary-words').children.map(option => option.value), ['gentoo penguin', 'spindrift', 'krill', 'Lion', 'seal', 'Zebra'], 'learned words join the datalist without a reload');
    return;
  }
  if (scenario === 'digest') {
    await load();
    const announcements = [];
    Object.defineProperty(element('#announcer'), 'textContent', { get() { return this._text || ''; }, set(value) { this._text = value; if (value) announcements.push(value); } });
    const today = new Date().toLocaleDateString('sv-SE');
    await element('#write-digest').listeners.click();
    assert.deepEqual(digestPosts, [{ date: today }]);
    assert.equal(element('#digest-confirm').hidden, false, 'an existing digest asks before overwriting');
    assert.equal(element('#digest-confirm-text').textContent, 'A digest for ' + today + ' already exists. Overwrite it?');
    await element('#digest-confirm-yes').listeners.click();
    assert.deepEqual(digestPosts.at(-1), { date: today, overwrite: true });
    assert.equal(element('#digest-confirm').hidden, true);
    assert.equal(announcements.at(-1), 'Digest written for ' + today + ': ' + today + '.md (facts only)');
    assert.equal(element('#digest-result').textContent, today + '.md');
    assert.deepEqual(digestBusy, [[true, true], [true, true]], 'culling and the button wait while the digest request runs');
    assert.deepEqual([state.busy, element('#write-digest').disabled], [false, false]);
    return;
  }
  if (scenario === 'caption') {
    await load();
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const byId = id => tree(element('#inspection')).find(node => node.id === id);
    const announcements = [];
    Object.defineProperty(element('#announcer'), 'textContent', { get() { return this._text || ''; }, set(value) { this._text = value; if (value) announcements.push(value); } });
    await inspect(state.groups[0].photos[0]);
    const caption = byId('caption-input');
    const alt = byId('alt-input');
    assert.deepEqual([caption.tagName, caption.value, caption.maxLength], ['INPUT', 'Porpoising.', 200]);
    assert.deepEqual([alt.tagName, alt.value, alt.maxLength], ['INPUT', 'Penguins leaping.', 125]);
    const labels = tree(byId('caption-controls')).filter(node => node.tagName === 'LABEL');
    assert.deepEqual(labels.map(node => [node.htmlFor, node.textContent]), [['caption-input', 'Caption'], ['alt-input', 'Alt text']]);
    const posts = decisionPosts.length;
    await element('#contact-sheet').listeners.keydown({ key: 'x', metaKey: false, ctrlKey: false, altKey: false, target: caption, preventDefault() {} });
    assert.equal(decisionPosts.length, posts, 'typing in the caption never culls');
    caption.value = 'Edited.';
    alt.value = 'Alt.';
    assert.equal(byId('save-caption').textContent, 'Save caption');
    await byId('save-caption').listeners.click();
    assert.deepEqual(captionPosts.at(-1), { url: '/api/photos/1/caption/edit', body: { caption: 'Edited.', alt_text: 'Alt.' } });
    assert.ok(announcements.includes('Caption saved for photo-1.jpg'));
    assert.equal(byId('ask-caption-ai').textContent, 'Draft a caption');
    assert.equal(byId('ask-caption-ai').disabled, false);
    await byId('ask-caption-ai').listeners.click();
    assert.deepEqual(captionPosts.at(-1), { url: '/api/photos/1/caption', body: {} });
    assert.deepEqual([caption.value, alt.value], ['Drafted.', 'Drafted alt.']);
    state.status.omlx_roles.review.loaded = false;
    updateWorkflow();  // as a status refresh does
    renderInspector(state.groups[0].photos[0]);
    assert.equal(byId('ask-caption-ai').disabled, true);
    assert.equal(byId('ask-caption-ai').getAttribute('aria-describedby'), 'frame-ai-availability');
    assert.ok(byId('ask-caption-ai').className.split(' ').includes('ai'));
    assert.ok(element('#frame-ai-availability').textContent.startsWith('Review model Qwen3.8-27B-4bit is not loaded in oMLX.'), 'the reason is said once, at the top of the frame panel');
    return;
  }
  if (scenario === 'advice-status') {
    await load();
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const byId = id => tree(element('#inspection')).find(node => node.id === id);
    const control = value => tree(element('#inspection')).find(node => node.dataset?.decisionControl === value);
    const taskLine = () => tree(byId('burst-critique')).find(node => node.className === 'ai-task');
    const firstCandidateId = cropPayload().candidates[0].id;
    const resolveCritique = () => pendingCritiques.shift()();  // the fake answers { ...storedCritique, rationale: 'Fresh look.' }
    deferCritique = true;
    await inspect(photoById(1));
    const ask = byId('ask-burst-ai');
    const pending = ask.listeners.click();  // not awaited: the model is "thinking"
    assert.equal(state.busy, false, 'advice never sets busy');
    assert.equal(taskLine().textContent, 'Burst pick running…');
    assert.equal(control('reject').disabled, false, 'culling stays enabled');
    await inspect(photoById(2));  // walk away
    assert.equal(byId('ask-burst-ai').disabled, true, 'a re-rendered ask stays disabled while the model is running');
    resolveCritique({ ...storedCritique, rationale: 'Fresh look.' });
    await pending;
    await inspect(photoById(1));  // come back
    assert.ok(byId('burst-advice').textContent.includes('Fresh look.'));
    assert.equal(taskLine().textContent, 'Burst pick ready');
    assert.equal(byId('ask-burst-ai').disabled, false);
    await loadComposition();
    assert.equal(state.recommendedCropId, firstCandidateId, 'stored crop review is applied on load');
    assert.ok(element('#composition-advice').textContent.includes('tighter'));
    fillDevelop(photoById(1));
    assert.equal(element('#develop-advice').textContent, 'lift');
    assert.equal(element('#develop-use-advice').hidden, false);
    await element('#develop-use-advice').listeners.click();
    assert.equal(state.develop.fields.exposure_ev, 0.5);
    assert.equal(element('#develop-use-advice').hidden, true, 'a parked suggestion hides the button');
    return;
  }
  if (scenario === 'critique') {
    await load();
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const byId = id => tree(element('#inspection')).find(node => node.id === id);
    await inspect(state.groups[0].photos[0]);
    assert.equal(byId('burst-advice').textContent, 'AI suggests frame 3 (b2.jpg): Best timing. (confidence 72%)');
    assert.equal(byId('ask-burst-ai').textContent, 'Pick the best frame');
    assert.equal(byId('ask-burst-ai').disabled, false);
    assert.deepEqual(picks, [], 'rendering stored advice never changes the pick');
    await inspect(state.groups[0].photos[1]);
    assert.equal(critiqueRequests.filter(([, method]) => method !== 'POST').length, 1, 'stored advice is fetched once per burst');
    const control = value => tree(element('#inspection')).find(node => node.dataset?.decisionControl === value);
    deferCritique = true;
    const asking = byId('ask-burst-ai').listeners.click();
    await new Promise(setImmediate);
    assert.equal(state.busy, false, 'a burst critique never sets busy');
    assert.equal(control('reject').disabled, false, 'culling continues while the review model answers');
    assert.deepEqual([byId('ask-burst-ai').getAttribute('aria-busy'), byId('ask-burst-ai').textContent], ['true', 'Asking the AI…'], 'the button shows the wait where the status bar is hidden');
    pendingCritiques.shift()();
    await asking;
    assert.equal(control('reject').disabled, false);
    assert.deepEqual(critiqueRequests.at(-1), ['/api/groups/1/critique', 'POST']);
    assert.equal(byId('burst-advice').textContent, 'AI suggests frame 3 (b2.jpg): Fresh look. (confidence 72%)');
    assert.deepEqual(picks, [], 'asking for advice never changes the pick');
    Object.assign(element('#loupe'), { tagName: 'DIALOG', id: 'loupe' });
    Object.assign(element('#loupe-viewport'), { tagName: 'DIV' });
    openLoupe(2);
    await new Promise(setImmediate);
    assert.equal(element('#loupe-heading').textContent, state.groups[0].photos[1].name);
    const flashed = [];
    const viewportClasses = element('#loupe-viewport').classList;
    const addClass = viewportClasses.add;
    viewportClasses.add = name => { flashed.push(name); addClass(name); };  // the fake timer clears it at once
    await byId('use-burst-pick').listeners.click();
    assert.deepEqual(picks, ['/api/photos/3/pick']);
    assert.equal(state.groups[0].automatic_pick_id, 3);
    assert.deepEqual([element('#loupe-heading').textContent, state.selectedId, state.focusedId], ['photo-3.jpg', 3, 3], 'the frame view moves to the new pick');
    assert.equal(element('#announcer').textContent, 'photo-3.jpg is now your best frame.');
    assert.deepEqual(flashed, ['pick-flash'], 'the frame view flashes when it changes photo');
    await new Promise(setImmediate);
    state.groups[0].photos[2].decision = 'reject';
    renderInspector(state.groups[0].photos[1]);
    assert.ok(byId('burst-advice').textContent.endsWith('(frame is rejected)'));
    assert.equal(byId('use-burst-pick'), undefined, 'a rejected suggestion offers no Use this pick');
    state.status.omlx_roles.review.loaded = false;
    renderInspector(state.groups[0].photos[1]);
    assert.equal(byId('ask-burst-ai').disabled, true);
    assert.equal(byId('burst-ai-availability'), undefined, 'the frame-level line replaces the per-block reason');
    assert.equal(byId('ask-burst-ai').getAttribute('aria-describedby'), 'frame-ai-availability');
    assert.ok(byId('ask-burst-ai').className.split(' ').includes('ai'));
    return;
  }
  if (scenario === 'vocabulary') {
    await load();
    element('#assist-tab').listeners.click();
    await new Promise(setImmediate);
    const rows = () => element('#vocabulary-list').children;
    assert.equal(rows().length, 2);
    assert.equal(element('#vocabulary-count').textContent, '(2)');
    assert.equal(rows()[0].children[0].textContent, 'spindrift (3 frames)');
    assert.equal(rows()[1].children[0].textContent, 'krill (1 frame)');
    assert.deepEqual(vocabularyPosts, [], 'listing never forgets');
    await rows()[0].children[1].listeners.click();
    assert.deepEqual(vocabularyPosts, [{ word: 'spindrift' }]);
    assert.equal(rows().length, 1);
    assert.equal(rows()[0].children[1].getAttribute('aria-label'), 'Forget keyword krill');
    assert.equal(focused, rows()[0].children[1], 'focus moves to the next Forget button');
    assert.equal(element('#announcer').textContent, 'spindrift forgotten; removed from 3 frames');
    return;
  }
  if (scenario === 'review-rejects') {
    await load();
    const loadsBefore = groupLoads;
    const announcements = [];
    Object.defineProperty(element('#announcer'), 'textContent', { get() { return this._text || ''; }, set(value) { this._text = value; if (value) announcements.push(value); } });
    element('#review-tab').listeners.click();
    await new Promise(setImmediate);
    await loadRejectSuggestions();
    await tick();
    const rows = () => element('#reject-list').children;
    const button = (label) => rows().flatMap(row => row.children[2].children).find(node => node.getAttribute('aria-label') === label);
    assert.equal(rows().length, 2);
    assert.deepEqual(rejectPosts, [], 'rendering and polling never post a decision');
    assert.equal(element('#review-count').textContent, '2 suggested rejects');
    assert.equal(rows()[0].className, 'reject-row');
    assert.equal(rows()[0].dataset.photoId, '1');
    assert.equal(rows()[0].children[0].alt, '');
    assert.equal(rows()[0].children[0].loading, 'lazy');
    assert.equal(rows()[0].children[1].children[1].textContent, 'motion blur 84%, eyes closed 61%');
    assert.equal(element('#scan-rejects').disabled, false, 'the fast role is loaded');
    const typing = { key: 'x', target: Object.assign(document.createElement('input'), { parent: rows()[0] }), preventDefault() {} };
    await element('#reject-list').listeners.keydown(typing);
    assert.deepEqual(rejectPosts, [], 'X typed in a field is ignored');
    await element('#reject-list').listeners.keydown({ key: 'ArrowDown', target: button('Reject photo-1.jpg'), preventDefault() {} });
    assert.equal(focused, button('Reject photo-2.jpg'), 'ArrowDown moves to the next row');
    await element('#reject-list').listeners.keydown({ key: 'ArrowUp', target: button('Reject photo-2.jpg'), preventDefault() {} });
    assert.equal(focused, button('Reject photo-1.jpg'));
    await element('#reject-list').listeners.keydown({ key: 'X', target: button('Reject photo-1.jpg'), preventDefault() {} });
    await tick();
    assert.deepEqual(rejectPosts, [{ photo_ids: [1], decision: 'reject' }]);
    assert.equal(rows().length, 1);
    assert.equal(element('#review-count').textContent, '1 suggested reject');
    assert.equal(state.groups[0].photos[0].decision, 'reject', 'the frame is marked through the decide bookkeeping');
    assert.equal(state.rejectedCount, 1);
    assert.equal(state.groups[0].automatic_pick_id, 2, 'the next frame becomes best in place');
    assert.ok(document.querySelectorAll('.frame').find(card => Number(card.dataset.id) === 1).getAttribute('aria-label').includes('rejected'));
    assert.equal(announcements.at(-1), 'photo-1.jpg rejected');
    await button('Keep photo-2.jpg').listeners.click();
    await tick();
    assert.deepEqual(rejectPosts.at(-1), { photo_ids: [2], decision: 'keep' });
    assert.equal(rows().length, 0);
    assert.equal(state.groups[0].photos[1].decision, 'none', 'Keep never changes a decision');
    assert.equal(announcements.at(-1), 'photo-2.jpg kept');
    rejectRows = suggestionRows();
    await loadRejectSuggestions();
    assert.equal(rows().length, 2);
    const posted = rejectPosts.length;
    element('#reject-all-shown').listeners.click();
    assert.equal(rejectPosts.length, posted, 'opening the confirmation posts nothing');
    assert.equal(element('#reject-all-confirm').hidden, false);
    assert.ok(element('#reject-all-text').textContent.includes('Reject all 2 shown frames?'));
    assert.equal(element('#reject-all-text').textContent, 'Reject all 2 shown frames? This marks them rejected; you can restore any frame from the frame view.');
    await element('#reject-all-yes').listeners.click();
    await tick();
    assert.deepEqual(rejectPosts.at(-1), { photo_ids: [1, 2], decision: 'reject' });
    assert.equal(rows().length, 0);
    assert.equal(element('#reject-all-confirm').hidden, true);
    assert.equal(announcements.at(-1), '2 frames rejected');
    assert.equal(groupLoads, loadsBefore, 'decisions update in place without load()');
    return;
  }
  if (scenario === 'burst-gap') {
    await load();
    const slider = element('#burst-gap');
    let disabledEver = false;
    Object.defineProperty(slider, 'disabled', { get() { return false; }, set(value) { if (value) disabledEver = true; } });
    slider.focus();
    holdUrls.add('/api/burst-gap');
    const step = value => { slider.value = String(value); return slider.listeners.change(); };
    const first = step(3); step(4); step(5);
    await new Promise(setImmediate);
    assert.equal(disabledEver, false, 'the slider is never disabled');
    assert.equal(document.activeElement, slider, 'focus stays on the slider');
    assert.equal(heldReplies.length, 1, 'one request in flight');
    assert.equal(slider.getAttribute('aria-busy'), 'true');
    heldReplies.shift()();
    await first;
    for (let i = 0; i < 5; i++) await new Promise(setImmediate);
    assert.deepEqual(gapPosts, [{ seconds: 3 }, { seconds: 5 }], 'the steps coalesce into one trailing request');
    assert.equal(document.activeElement, slider);
    assert.equal(disabledEver, false);
    assert.equal(slider.getAttribute('aria-busy'), undefined);
    return;
  }
  if (scenario === 'culling-keys') {
    groups = [group(1, [1, 2, 3])];
    await load();
    const loadsBefore = groupLoads;
    const sheetNode = element('#contact-sheet');
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const texts = id => tree(card(id)).map(node => node.textContent);
    const tabindexes = () => document.querySelectorAll('.frame').map(item => item.getAttribute('tabindex'));
    let prevented = 0;
    const key = (name, extra = {}) => sheetNode.listeners.keydown({ key: name, metaKey: false, ctrlKey: false, altKey: false, target: card(state.focusedId), preventDefault() { prevented += 1; }, ...extra });
    assert.equal(state.focusedId, 1);
    assert.deepEqual(tabindexes(), ['0', '-1', '-1'], 'exactly one frame is in the tab order');
    await key('ArrowRight');
    assert.equal(state.focusedId, 2);
    assert.equal(focused, card(2));
    assert.deepEqual(tabindexes(), ['-1', '0', '-1']);
    assert.equal(prevented, 1);
    await key('End');
    assert.equal(focused, card(3));
    await key('Home');
    assert.equal(focused, card(1));
    assert.deepEqual(tabindexes(), ['0', '-1', '-1']);
    await key('PageDown');
    assert.equal(state.focusedId, 2, 'without computed grid columns a row is one frame');
    await key('x');
    assert.deepEqual(decisionPosts.at(-1), { url: '/api/photos/2/decision', body: { decision: 'reject' } });
    assert.ok(texts(2).includes('Rejected'));
    assert.equal(element('#announcer').textContent, 'photo-2 rejected');
    assert.equal(focused, card(2), 'a keyboard decision keeps focus on the frame');
    await key('3');
    assert.deepEqual(decisionPosts.at(-1), { url: '/api/photos/2/rating', body: { rating: 3 } });
    assert.ok(texts(2).includes('Rating 3'));
    assert.ok(texts(1).includes('Best'));
    await key('p');
    assert.deepEqual(picks, ['/api/photos/2/pick']);
    assert.ok(texts(2).includes('Best') && !texts(2).includes('Rejected'), 'a pick clears the rejection and moves Best in place');
    assert.ok(!texts(1).includes('Best'));
    assert.equal(element('#announcer').textContent, 'photo-2.jpg is now your best frame.');
    assert.equal(groupLoads, loadsBefore, 'keyboard culling updates cards without load()');
    await key('Home');
    await key('c');
    assert.deepEqual(state.compare, [1]);
    assert.equal(element('#announcer').textContent, 'Marked for compare (1 of 2)');
    await key('ArrowRight');
    await key('C');
    assert.deepEqual(state.compare, [1, 2]);
    assert.equal(element('#announcer').textContent, 'Marked for compare (2 of 2)');
    await key('End');
    await key('c');
    assert.deepEqual(state.compare, [2, 3], 'a third mark replaces the oldest');
    assert.ok(texts(3).includes('Compare') && !texts(1).includes('Compare'));
    await key('c');
    assert.deepEqual(state.compare, [2]);
    assert.equal(element('#announcer').textContent, 'Unmarked');
    const posts = decisionPosts.length;
    const before = prevented;
    for (const modifier of ['metaKey', 'ctrlKey', 'altKey']) await key('x', { [modifier]: true });
    for (const name of ['#import-path', '#clear-confirmation', '#caption-input', '#alt-input']) {
      element(name).tagName = 'INPUT';
      await key('x', { target: element(name) });
      await key('Home', { target: element(name) });
    }
    await key('Tab');
    assert.equal(decisionPosts.length, posts, 'modified keys and typing never cull');
    assert.equal(state.focusedId, 3);
    assert.equal(prevented, before, 'ignored keys keep their native behaviour');
    state.busy = true;
    await key('f');
    assert.equal(decisionPosts.length, posts, 'no decision while busy');
    state.busy = false;
    element('#shortcuts-button').listeners.click();
    assert.equal(element('#shortcuts').hidden, false);
    element('#shortcuts').listeners.keydown({ key: 'Escape' });
    assert.equal(element('#shortcuts').hidden, true);
    const splitLoads = groupLoads;
    await key('s');
    assert.deepEqual(splitPosts, ['/api/photos/' + state.focusedId + '/split']);
    assert.equal(groupLoads, splitLoads + 1, 'a split reloads the bursts');
    assert.deepEqual([state.selectedGroupId, state.selectedId], [9, state.focusedId], 'selection follows the split frame into its new burst');
    assert.equal(focused, card(state.focusedId));
    assert.ok(element('#announcer').textContent.includes('burst of its own'), element('#announcer').textContent);
    await key('s');
    assert.equal(splitPosts.length, 1, 'a frame already alone is not posted');
    assert.ok(element('#announcer').textContent.includes('already'), element('#announcer').textContent);
    return;
  }
  if (scenario === 'compare' || scenario === 'loupe') {
    await load();
    const sheetNode = element('#contact-sheet');
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const texts = node => tree(node).map(item => item.textContent);
    let prevented = 0;
    let stopped = 0;
    const key = (name, target, node = sheetNode) => node.listeners.keydown({ key: name, metaKey: false, ctrlKey: false, altKey: false, target, preventDefault() { prevented += 1; }, stopPropagation() { stopped += 1; } });
    const dialog = element('#' + scenario);
    dialog.tagName = 'DIALOG';
    const form = Object.assign(new Element(), { tagName: 'FORM', parent: dialog });
    if (scenario === 'loupe') {
      await key('ArrowRight', card(1));
      await key(' ', card(2));
      assert.equal(dialog.hidden, false, 'Space opens the loupe for the focused frame');
      assert.equal(prevented, 2, 'Space never scrolls the sheet or clicks the card');
      dialog.hidden = true; openView = null;
      await key('Enter', card(2));
      assert.equal(dialog.hidden, false, 'Enter opens the loupe for the focused frame');
      assert.equal(element('#loupe-heading').textContent, 'photo-2.jpg');
      const viewport = element('#loupe-viewport');
      assert.equal(viewport.getAttribute('aria-label'), 'photo-2.jpg viewport');
      const image = viewport.children[0];
      assert.equal(image.src, '/preview/2');
      Object.assign(image, { naturalWidth: 1600, naturalHeight: 1200 });
      image.listeners.load();
      assert.deepEqual([image.className, image.width, image.height], ['fit', undefined, undefined], 'the frame view fits the stored preview to its viewport; CSS sizes it');
      assert.equal(focused, viewport);
      Object.assign(viewport, { scrollTop: 0, scrollLeft: 0, scrollWidth: 3200, clientWidth: 1200, tagName: 'DIV' });  // full size: wider than the view
      await key('ArrowDown', viewport, viewport);
      await key('ArrowRight', viewport, viewport);
      assert.deepEqual([viewport.scrollTop, viewport.scrollLeft], [40, 40]);
      await key('PageDown', viewport, viewport);
      assert.equal(stopped, 3, 'panning keys never reach contact-sheet navigation');
      assert.equal(state.focusedId, 2);
      const closeButton = Object.assign(element('#close-loupe'), { tagName: 'BUTTON', parent: form });
      const before = prevented;
      await key('Enter', closeButton, dialog);
      assert.equal(prevented, before, 'Enter on a dialog button keeps its native activation');
      await key('Escape', viewport, dialog);
      assert.equal(dialog.hidden, true);
      assert.equal(focused, card(2), 'closing returns focus to the originating frame');
      return;
    }
    const opener = element('#open-compare');
    assert.equal(opener.disabled, true);
    await key('c', card(1));
    assert.equal(opener.disabled, true, 'one marked frame cannot be compared');
    await key('ArrowRight', card(1));
    await key('c', card(2));
    assert.equal(opener.disabled, false);
    await opener.listeners.click();
    assert.equal(dialog.hidden, false);
    const details = side => texts(element('#compare-' + side + '-details'));
    for (const [side, id] of [['left', 1], ['right', 2]]) {
      for (const word of ['Name', 'photo-' + id + '.jpg', 'Overall score', '80%', 'Sharpness', 'Exposure', 'Decision', 'No decision', 'Rating', 'No rating']) assert.ok(details(side).includes(word), side + ' lists ' + word);
      assert.ok(!details(side).includes('Eye quality'), 'eye quality is listed only when measured');
      assert.equal(element('#compare-' + side + '-viewport').getAttribute('aria-label'), 'photo-' + id + '.jpg viewport');
      assert.equal(element('#compare-' + side + '-viewport').children[0].src, '/preview/' + id);
      const pane = Object.assign(element('#compare-' + side + '-viewport').children[0], { naturalWidth: 1600, naturalHeight: 1200 });
      pane.listeners.load();
      assert.deepEqual([pane.className, pane.width, pane.height], ['', 1600, 1200], 'compare panes keep scale 1 so zoom matches');
    }
    const left = element('#compare-left-viewport');
    const right = element('#compare-right-viewport');
    Object.assign(left, { tagName: 'DIV', scrollTop: 0, scrollLeft: 0, scrollHeight: 1200, clientHeight: 400, scrollWidth: 1600, clientWidth: 400 });
    Object.assign(right, { tagName: 'DIV', scrollTop: 0, scrollLeft: 0, scrollHeight: 2400, clientHeight: 400, scrollWidth: 3200, clientWidth: 400 });
    Object.assign(left, { scrollTop: 400, scrollLeft: 600 });
    left.listeners.scroll();
    assert.deepEqual([right.scrollTop, right.scrollLeft], [1000, 1400], 'panning copies the fraction of the scrollable range');
    right.listeners.scroll();
    assert.deepEqual([left.scrollTop, left.scrollLeft], [400, 600], 'the echoed scroll does not feed back');
    await key('ArrowDown', left, left);
    assert.equal(left.scrollTop, 440);
    assert.equal(stopped, 1);
    element('#swap-compare').listeners.click();
    assert.ok(details('left').includes('photo-2.jpg') && details('right').includes('photo-1.jpg'), 'Swap sides exchanges the panes');
    assert.ok(element('#announcer').textContent.startsWith('Swapped'));
    const loadsBefore = groupLoads;
    await element('#compare-right-reject').listeners.click();
    assert.deepEqual(decisionPosts.at(-1), { url: '/api/photos/1/decision', body: { decision: 'reject' } });
    assert.ok(details('right').includes('Rejected'));
    assert.ok(details('left').includes('No decision'));
    assert.ok(texts(card(1)).includes('Rejected'), 'the contact sheet card updates without reload');
    assert.equal(groupLoads, loadsBefore);
    const rating = Object.assign(element('#compare-left-rating'), { tagName: 'SELECT', value: '4' });
    await rating.listeners.change();
    assert.deepEqual(decisionPosts.at(-1), { url: '/api/photos/2/rating', body: { rating: 4 } });
    assert.ok(details('left').includes('4 of 5'));
    const posts = decisionPosts.length;
    const before = prevented;
    await key('x', rating, dialog);
    const swap = Object.assign(element('#swap-compare'), { tagName: 'BUTTON', parent: form });
    await key('x', swap, dialog);
    await key('Enter', swap, dialog);
    assert.equal(decisionPosts.length, posts, 'the pane rating select and dialog buttons never cull');
    assert.equal(prevented, before);
    assert.notEqual(element('#loupe').hidden, false);
    right.listeners.focus();
    await key('f', right, dialog);
    assert.deepEqual(decisionPosts.at(-1), { url: '/api/photos/1/decision', body: { decision: 'flag' } }, 'culling keys act on the focused pane');
    assert.ok(details('right').includes('Flagged'));
    await key('Escape', right, dialog);
    assert.equal(dialog.hidden, true);
    assert.equal(focused, card(2), 'closing returns focus to the originating frame');
    assert.equal(state.focusedId, 2);
    return;
  }
  if (scenario === 'frame-view') {
    assert.equal(element('#add-tab').getAttribute('aria-selected'), 'true', 'a remembered Compose tab falls back to Add photos');
    element('#loupe-export-options').hidden = false;  // as the markup ships it
    await load();
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    let prevented = 0;
    const key = (name, target, node) => node.listeners.keydown({ key: name, metaKey: false, ctrlKey: false, altKey: false, target, preventDefault() { prevented += 1; }, stopPropagation() {} });
    const sheetNode = element('#contact-sheet');
    const loupe = Object.assign(element('#loupe'), { tagName: 'DIALOG', id: 'loupe' });
    const viewport = Object.assign(element('#loupe-viewport'), { tagName: 'DIV' });
    card(1).listeners.click();
    await new Promise(setImmediate);
    assert.deepEqual(cropRequests, [], 'a sheet click never requests crops');
    photoDetailRequests.length = 0;
    await key('Home', card(1), sheetNode);
    await key('Enter', card(1), sheetNode);
    await new Promise(setImmediate);
    assert.equal(loupe.hidden, false);
    assert.equal(element('#announcer').textContent, 'photo-1.jpg, 1 of 2', 'opening announces the position');
    assert.equal(state.selectedId, 1, 'opening the frame view selects the frame');
    assert.deepEqual(photoDetailRequests, ['/api/photos/1']);
    assert.deepEqual(cropRequests, ['/api/photos/1/crops']);
    assert.equal(element('#loupe-heading').textContent, 'photo-1.jpg', 'the dialog heading names the frame');
    assert.ok(element('#inspection').children.length, 'the inspector renders inside the frame view');
    assert.equal(element('#compose-workspace').hidden, false, 'crop choices show in the frame view');
    let before = prevented;
    await key('Enter', Object.assign(new Element(), { tagName: 'A' }), loupe);
    assert.equal(prevented, before, 'Enter on a frame-view link keeps its native activation');
    [element('#inspection'), viewport].forEach(node => { node.parent = loupe; });
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const flag = tree(element('#inspection')).find(node => node.dataset?.decisionControl === 'flag');
    flag.focus();
    await key('f', flag, loupe);
    await new Promise(setImmediate);
    assert.equal(focused, viewport, 'culling from the right column keeps focus inside the frame view');
    await key(']', viewport, loupe);
    assert.equal(element('#announcer').textContent, 'photo-2.jpg, 2 of 2');
    await new Promise(setImmediate);
    assert.equal(state.selectedId, 2);
    assert.deepEqual(photoDetailRequests, ['/api/photos/1', '/api/photos/2']);
    assert.deepEqual(cropRequests, ['/api/photos/1/crops', '/api/photos/2/crops']);
    assert.equal(element('#loupe-heading').textContent, 'photo-2.jpg');
    assert.equal(element('#loupe-export-options').hidden, false, 'the export options show on the Frame tab');
    const inspected = tree(element('#inspection'));
    const chooseBest = inspected.find(node => node.textContent === 'Choose as best');
    const tagFrame = inspected.find(node => node.textContent === 'Tag this frame');
    assert.ok(!chooseBest.className.split(' ').includes('secondary'), 'Choose as best is the primary action');
    assert.deepEqual(['secondary', 'ai'].map(name => tagFrame.className.split(' ').includes(name)), [true, true], 'tagging is a secondary AI action');
    assert.equal(tagFrame.getAttribute('aria-describedby'), 'frame-ai-availability');
    const exportButton = Object.assign(element('#loupe-export'), { tagName: 'BUTTON' });
    before = prevented;
    await key('Enter', exportButton, loupe);
    assert.equal(prevented, before, 'Enter on a dialog button keeps its native activation');
    await key('x', exportButton, loupe);
    assert.deepEqual(decisionPosts.at(-1), { url: '/api/photos/2/decision', body: { decision: 'reject' } }, 'culling keys work from the dialog buttons');
    const posts = decisionPosts.length;
    await key('x', Object.assign(new Element(), { tagName: 'INPUT' }), loupe);
    assert.equal(decisionPosts.length, posts, 'a text field in the frame view swallows culling keys');
    assert.equal(exportButton.disabled, false);
    await exportButton.listeners.click();
    assert.deepEqual(exportPosts.at(-1), { scope: 'current', profile: null, preset: 'full', photo_id: 2 });
    assert.ok(element('#export-status').textContent.startsWith('Full resolution export complete: 1 saved'));
    assert.equal(element('#compose-status').textContent, element('#export-status').textContent, 'the export result shows in the frame view');
    assert.equal(element('#announcer').textContent, element('#export-status').textContent, 'a Frame-tab export announces its result, since the Crop tab status is not on screen');
    await key('Escape', viewport, loupe);
    assert.equal(loupe.hidden, true);
    assert.equal(focused, card(2), 'closing returns focus to the frame last shown');
    return;
  }
  if (scenario === 'frame-view-race') {
    groups = [group(1, [1, 2, 3])];
    await load();
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const key = (name, target, node) => node.listeners.keydown({ key: name, metaKey: false, ctrlKey: false, altKey: false, target, preventDefault() {}, stopPropagation() {} });
    const loupe = Object.assign(element('#loupe'), { tagName: 'DIALOG', id: 'loupe' });
    const viewport = Object.assign(element('#loupe-viewport'), { tagName: 'DIV' });
    ['/api/photos/1', '/api/photos/1/crops'].forEach(url => holdUrls.add(url));
    await key('Home', card(1), element('#contact-sheet'));
    await key('Enter', card(1), element('#contact-sheet'));
    await key(']', viewport, loupe);
    await key(']', viewport, loupe);
    await new Promise(setImmediate);
    assert.equal(heldReplies.length, 2, "frame 1's replies are still in flight");
    assert.equal(state.selectedId, 3);
    assert.equal(element('#inspection').children[0].textContent, 'Alternate frame; compare its component scores.', "the inspector shows frame 3, not frame 1's pick verdict");
    const inspected = element('#inspection').children;
    assert.equal(state.composition.photo_id, 3);
    const cards = element('#primary-crops').children;
    heldReplies.splice(0).forEach(reply => reply());
    await new Promise(setImmediate);
    assert.equal(element('#loupe-heading').textContent, 'photo-3.jpg', 'late replies leave the frame view on frame 3');
    assert.equal(element('#inspection').children, inspected, "frame 1's late details are ignored");
    assert.equal(state.composition.photo_id, 3, "frame 1's late crops are ignored");
    assert.equal(element('#primary-crops').children, cards, 'the crop cards are not redrawn');
    return;
  }
  if (scenario === 'frame-tabs') {
    element('#loupe-export-options').hidden = false;  // as the markup ships it
    await load();
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const key = (name, target, node) => node.listeners.keydown({ key: name, metaKey: false, ctrlKey: false, altKey: false, target, preventDefault() {}, stopPropagation() {} });
    const loupe = Object.assign(element('#loupe'), { tagName: 'DIALOG', id: 'loupe' });
    const [frameTab, cropTab, developTabButton, exifTab] = frameTabElements;
    await key('Enter', card(1), element('#contact-sheet'));
    await new Promise(setImmediate);
    assert.equal(frameTab.getAttribute('aria-selected'), 'true', 'the frame view opens on Frame by default');
    assert.ok(!element('#frame-panel').hidden);
    const exportOptions = element('#loupe-export-options');
    assert.equal(exportOptions.hidden, false, 'the one export button and its options serve every tab');
    assert.ok(!element('#inspection').children.some(node => node.tagName === 'H3' && node.textContent === 'photo-1.jpg'), 'the dialog heading carries the name, not the inspector');
    cropTab.listeners.click();
    assert.equal(cropTab.getAttribute('aria-selected'), 'true');
    assert.equal(exportOptions.hidden, false, 'Crop keeps the export options');
    assert.equal(frameTab.getAttribute('aria-selected'), 'false');
    assert.equal(cropTab.tabIndex, 0);
    assert.equal(frameTab.tabIndex, -1);
    assert.equal(element('#frame-panel').hidden, true, 'choosing Crop hides the Frame panel');
    assert.equal(element('#crop-panel').hidden, false);
    assert.equal(stored['lumen-frame-tab'], 'crop-tab', 'the chosen frame tab is remembered');
    assert.equal(stored['lumen-tab'], undefined, 'the frame tabs leave the main tab row alone');
    await key('ArrowLeft', cropTab, cropTab);
    assert.equal(frameTab.getAttribute('aria-selected'), 'true', 'ArrowLeft on Crop selects Frame');
    assert.equal(focused, frameTab);
    await key('End', frameTab, frameTab);
    assert.equal(exifTab.getAttribute('aria-selected'), 'true', 'End selects the last tab, EXIF');
    assert.equal(focused, exifTab);
    assert.equal(exportOptions.hidden, false, 'EXIF still offers the export');
    await new Promise(setImmediate);
    assert.deepEqual(exifRequests, ['/api/photos/1/exif'], 'EXIF is read when its tab opens');
    assert.deepEqual(element('#exif-fields').children.map(node => [node.tagName, node.textContent]), [['DT', 'Camera'], ['DD', 'ILCE-7CM2'], ['DT', 'ISO'], ['DD', '100'], ['DT', 'Captured'], ['DD', 'No capture time']]);
    assert.deepEqual(element('#exif-capture-time').children.map(node => [node.id, node.textContent || node.hidden]),
      [['add-capture-time', 'Add capture time'], ['capture-time-form', true]], 'the fixture frame has no capture time');
    assert.equal(element('#exif-status').textContent, '');
    await key('ArrowLeft', exifTab, exifTab);
    assert.equal(developTabButton.getAttribute('aria-selected'), 'true', 'Develop sits just before EXIF');
    assert.equal(exportOptions.hidden, false, 'Develop keeps the export options');
    await key('Home', developTabButton, developTabButton);
    assert.equal(frameTab.getAttribute('aria-selected'), 'true');
    await key('ArrowRight', frameTab, frameTab);
    assert.equal(cropTab.getAttribute('aria-selected'), 'true');
    await key('Escape', element('#loupe-viewport'), loupe);
    assert.equal(loupe.hidden, true);
    frameTab.listeners.click();
    stored['lumen-frame-tab'] = 'crop-tab';
    await key('Enter', card(1), element('#contact-sheet'));
    await new Promise(setImmediate);
    assert.equal(cropTab.getAttribute('aria-selected'), 'true', 'reopening restores the remembered Crop tab');
    assert.equal(element('#crop-panel').hidden, false);
    const cropButton = Object.assign(new Element(), { tagName: 'BUTTON' });
    element('#crop-panel').append(cropButton);
    await key('x', cropButton, loupe);
    assert.deepEqual(decisionPosts.at(-1), { url: '/api/photos/1/decision', body: { decision: 'reject' } }, 'culling keys work from the Crop panel');
    return;
  }
  if (scenario === 'develop' || scenario === 'develop-offline') {
    await load();
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const key = (name, target, node) => node.listeners.keydown({ key: name, metaKey: false, ctrlKey: false, altKey: false, target, preventDefault() {}, stopPropagation() {} });
    Object.assign(element('#loupe'), { tagName: 'DIALOG', id: 'loupe' });
    const viewport = Object.assign(element('#loupe-viewport'), { tagName: 'DIV', clientWidth: 800, clientHeight: 600 });
    const tab = element('#develop-tab');
    const settled = () => new Promise(setImmediate);
    const quiet = where => {  // a DOM bug reported as a render failure, or any failure at all, fails the scenario
      const text = element(where).textContent || '';
      assert.ok(!/could not|retried|unavailable|undefined|NaN|error/i.test(text), where + ' reads: ' + text);
      return text;
    };
    const flush = async () => { await settled(); quiet('#develop-status'); quiet('#announcer'); };
    const field = name => element('#develop-' + name + '-value');
    await key('Home', card(1), element('#contact-sheet'));
    await key('Enter', card(1), element('#contact-sheet'));
    await flush();
    if (scenario === 'develop-offline') {
      assert.equal(tab.getAttribute('aria-disabled'), 'true', 'an offline original leaves the tab in the rail but unavailable');
      assert.ok(element('#develop-unavailable').textContent.includes('offline'), element('#develop-unavailable').textContent);
      assert.equal(element('#develop-unavailable').hidden, false);
      assert.equal(element('#develop-workspace').hidden, true);
      assert.equal(element('#develop-apply-group').disabled, true, 'a burst cannot be developed from a frame that cannot be rendered');
      assert.equal(element('#develop-exposure_ev').disabled, true);
      assert.equal(element('#develop-point-0').getAttribute('tabindex'), '-1');
      const [frameTab, , developTabButton, exifTab] = frameTabElements;
      await key('End', frameTab, frameTab);
      await key('ArrowLeft', exifTab, exifTab);
      assert.equal(developTabButton.getAttribute('aria-selected'), 'false', 'arrows skip the unavailable tab');
      assert.equal(element('#crop-tab').getAttribute('aria-selected'), 'true');
      assert.deepEqual(developPosts, [], 'nothing is rendered without the raw');
      return;
    }
    assert.equal(tab.getAttribute('aria-disabled'), 'false');
    assert.equal(element('#develop-workspace').hidden, false);
    tab.listeners.click();
    await flush();
    assert.deepEqual(developPosts.map(post => [post.url, post.body]), [['/api/photos/1/develop/preview', { settings: { exposure_ev: 0.5 }, long_edge: 800 }]],
      'the saved settings render as they are, at the viewport long edge');
    assert.equal(viewport.children[0].src, 'data:image/jpeg;base64,RENDER', 'the viewport shows the render, whole and uncropped');
    assert.equal(viewport.children[0].className, 'fit');
    assert.equal(element('#develop-straighten_deg-megapixels').textContent, '', 'a helper that reports no native size leaves the count blank');
    assert.equal(element('#develop-histogram-y').getAttribute('d').startsWith('M0.00,60'), true, 'the luma band is drawn behind the curve');
    assert.ok(['y', 'r', 'g', 'b'].every(channel => element('#develop-histogram-' + channel).getAttribute('d')), 'every channel starts shown');
    // B holds 0.8 in its first bucket, above every other bucket in the fixture. Scaled to it,
    // the rest of the distribution would draw flat along the floor; the end buckets are left
    // out of the scale, so Y's 0.4 is the tallest bar and B's clipped bucket clamps to it.
    assert.ok(element('#develop-histogram-y').getAttribute('d').includes(',0.00'), "the tallest bucket that is not clipping reaches the top");
    assert.ok(element('#develop-histogram-b').getAttribute('d').startsWith('M0.00,60L0.00,0.00'), 'a clipped end bucket clamps to full height');
    // Y holds the tallest bucket in this fixture, so hiding it is what would rescale the rest
    // if the scale were taken over the shown channels instead of all four.
    const beforeHiding = element('#develop-histogram-r').getAttribute('d');
    const luma = element('#develop-channel-y');
    luma.checked = false;
    luma.listeners.change();
    assert.equal(element('#develop-histogram-y').getAttribute('d'), '', 'unchecking a channel removes its band');
    assert.equal(element('#develop-histogram-r').getAttribute('d'), beforeHiding, 'the other bands keep their scale');
    assert.equal(element('#announcer').textContent, 'Y hidden', 'the toggle is announced');
    luma.checked = true;
    luma.listeners.change();
    assert.ok(element('#develop-histogram-y').getAttribute('d'), 'checking it back redraws the band');
    assert.equal(field('exposure_ev').value, '0.50');
    assert.equal(field('contrast').value, '', 'an untouched field shows nothing, because the file sets it');
    assert.equal(element('#develop-temperature_k').value, '5600', "white balance parks on this frame's own neutral");
    // The decoder already applies full sharpening to a Sony raw. Parked at the slider's
    // midpoint the handle invited sharpening that cannot happen; it parks on the real value.
    assert.equal(element('#develop-sharpness').value, '1', 'the handle parks on what the decoder actually applies');
    assert.equal(element('#develop-contrast').value, '0', 'not the middle of the slider');
    assert.equal(element('#develop-sharpness').getAttribute('aria-valuetext'), 'not set', 'parking is still not a value this frame sets');

    // Noise reduction mode is derived from the two amounts, never stored beside them.
    const nrMode = () => nrModes.find(radio => radio.checked).value;
    const pick = value => { const radio = nrModes.find(r => r.value === value); nrModes.forEach(r => { r.checked = r === radio; }); radio.listeners.change(); };
    assert.equal(nrMode(), 'auto', 'an untouched frame leaves the decoder its own baseline');
    assert.equal(element('#develop-nr-manual').hidden, true, 'the amounts are hidden until they apply');
    pick('off');
    await settled();
    assert.deepEqual([state.develop.fields.luminance_nr, state.develop.fields.color_nr], [0, 0], 'Off asks for none at all');
    assert.equal(element('#develop-nr-manual').hidden, true);
    pick('manual');
    await settled();
    assert.deepEqual([state.develop.fields.luminance_nr, state.develop.fields.color_nr], [0.004, 0.5],
      "Manual starts from what the decoder reported, so the first render matches the one before it");
    assert.equal(element('#develop-nr-manual').hidden, false, 'the amounts appear once they apply');
    pick('auto');
    await settled();
    assert.ok(!('luminance_nr' in state.develop.fields) && !('color_nr' in state.develop.fields), 'Auto leaves both unset');

    // Lens correction is a flag, and the panel only offers it when the file carries a profile.
    const lens = element('#develop-lens_correction');
    assert.equal(lens.disabled, false, 'this render reported a profile');
    lens.checked = true;
    lens.listeners.change();
    await settled();
    assert.equal(state.develop.fields.lens_correction, true);
    lens.checked = false;
    lens.listeners.change();
    await settled();
    assert.ok(!('lens_correction' in state.develop.fields), 'unchecking removes it rather than sending false');

    // Full size on the Develop tab renders the raw again rather than swapping in the
    // camera's embedded JPEG, which shows none of the photographer's settings.
    const full = element('#loupe-full');
    developPosts.length = 0;
    full.listeners.click();
    await settled();
    assert.deepEqual(developPosts.map(post => post.body.long_edge), [0], "zoomed, the panel asks for the raw's own size");
    assert.equal(full.getAttribute('aria-pressed'), 'true');
    assert.notEqual(viewport.children[0].className, 'fit', 'at 1:1 the image is not scaled to the viewport');
    assert.equal(viewport.children[0].src, 'data:image/jpeg;base64,RENDER', 'it is the develop render, not /full/');
    // A setting changed while zoomed stays zoomed, or sharpening cannot be judged at all.
    developPosts.length = 0;
    const sharp = element('#develop-sharpness');
    sharp.value = '0.2';
    sharp.listeners.change();
    await settled();
    assert.deepEqual(developPosts.map(post => post.body.long_edge), [0], 'still at full size after a change');
    developPosts.length = 0;
    full.listeners.click();
    await settled();
    assert.deepEqual(developPosts.map(post => post.body.long_edge), [800], 'toggling off returns to the viewport size');
    assert.equal(viewport.children[0].className, 'fit');
    element('#develop-sharpness-reset').listeners.click();  // leave the frame as this scenario's later checks expect it
    await settled();
    developPosts.length = 0;
    // Leaving the tab while zoomed hands the viewport back: the other tabs' full-size button
    // means the camera's embedded JPEG, and cannot toggle a develop render back out.
    full.listeners.click();
    await settled();
    assert.equal(full.getAttribute('aria-pressed'), 'true');
    element('#crop-tab').listeners.click();
    await settled();
    assert.equal(full.getAttribute('aria-pressed'), 'false', 'the develop zoom is handed back');
    assert.equal(viewport.children[0].className, 'fit');
    element('#develop-tab').listeners.click();
    await settled();
    developPosts.length = 0;
    assert.equal(field('temperature_k').value, '', 'parking a handle is not an edit');
    assert.equal(element('#develop-contrast-reset').disabled, true, 'nothing to reset until a field is set');
    assert.equal(element('#develop-status').textContent, '1 setting applied to this render. Nothing is saved until you leave the frame or export.');
    assert.equal(element('#develop-contrast').getAttribute('aria-valuetext'), 'not set', 'a parked handle is announced as unset, not as its midpoint');
    assert.equal(element('#develop-contrast').getAttribute('data-unset'), '');
    assert.equal(element('#develop-exposure_ev').getAttribute('aria-valuetext'), '0.50 EV');
    assert.equal(element('#develop-exposure_ev').getAttribute('data-unset'), undefined);

    const contrast = element('#develop-contrast');
    contrast.value = '0.3';
    await contrast.listeners.change();
    await flush();
    assert.deepEqual(developPosts.at(-1).body.settings, { exposure_ev: 0.5, contrast: 0.3 }, 'only the fields the photographer touched are sent');
    assert.equal(field('contrast').value, '0.30');
    assert.equal(element('#develop-contrast').getAttribute('aria-valuetext'), '0.30');
    assert.equal(element('#develop-contrast').getAttribute('data-unset'), undefined, 'a set control is no longer marked unset');
    assert.equal(element('#announcer').textContent, 'Contrast 0.30');
    await element('#develop-contrast-reset').listeners.click();
    await flush();
    assert.deepEqual(developPosts.at(-1).body.settings, { exposure_ev: 0.5 }, 'Reset deletes the field rather than setting it to zero');
    assert.equal(field('contrast').value, '');
    assert.equal(element('#develop-contrast').getAttribute('aria-valuetext'), 'not set', 'Reset puts the control back to unset');
    assert.ok(element('#announcer').textContent.includes("own value"));
    field('tint').value = '-40';
    await field('tint').listeners.change();
    await flush();
    assert.deepEqual(developPosts.at(-1).body.settings, { exposure_ev: 0.5, tint: -40 }, 'the numeric field sets the same key');
    field('tint').value = '';
    await field('tint').listeners.change();
    await flush();
    assert.deepEqual(developPosts.at(-1).body.settings, { exposure_ev: 0.5 }, 'emptying the numeric field clears the key');

    element('#develop-sharpness').value = '0.4';
    element('#develop-sharpness').listeners.change();  // left in flight on purpose
    element('#develop-sharpness').value = '0.6';
    element('#develop-sharpness').listeners.change();
    await flush();
    assert.equal(developPosts.at(-2).signal.aborted, true, 'the older preview request is aborted when a newer one starts');
    assert.equal(developPosts.at(-1).signal.aborted, false);
    assert.equal(developPosts.at(-1).body.settings.sharpness, 0.6);
    await element('#develop-sharpness-reset').listeners.click();
    await flush();

    const svg = Object.assign(element('#develop-curve'), { box: { left: 0, top: 0, width: 200, height: 120 } });
    const pointer = (type, x, y) => svg.listeners[type]({ button: 0, pointerId: 1, clientX: x, clientY: y, preventDefault() {} });
    const renders = developPosts.length;
    pointer('pointerdown', 100, 30);
    pointer('pointermove', 100, 24);
    assert.equal(developPosts.length, renders, 'a drag in progress renders nothing');
    assert.equal(element('#develop-point-2').getAttribute('cy'), '12.00', 'the dragged point follows the pointer');
    pointer('pointerup', 100, 24);
    await flush();
    assert.equal(developPosts.length, renders + 1, 'one gesture, one render');
    const curve = developPosts.at(-1).body.settings.curve;
    assert.equal(curve.length, 5);
    assert.deepEqual(curve[2], [0.5, 0.8], 'the middle point took the release position');
    assert.ok(curve.every((point, index) => index === 0 || point[0] > curve[index - 1][0]), 'x values strictly ascend: ' + JSON.stringify(curve));
    pointer('pointerdown', 100, 24);
    pointer('pointerup', 190, 24);
    await flush();
    const squeezed = developPosts.at(-1).body.settings.curve;
    assert.ok(Math.abs(squeezed[2][0] - 0.74) < 1e-9, 'a point stops short of its neighbour, so x values never tie: ' + squeezed[2][0]);
    const point = element('#develop-point-1');
    assert.equal(point.getAttribute('tabindex'), '0', 'every point is reachable by keyboard');
    point.listeners.keydown({ key: 'ArrowUp', preventDefault() {}, stopPropagation() {} });
    await flush();
    assert.ok(Math.abs(developPosts.at(-1).body.settings.curve[1][1] - 0.26) < 1e-9, 'an arrow key nudges by one percent');
    assert.ok(element('#announcer').textContent.startsWith('Tone curve point 2'), element('#announcer').textContent);

    await element('#develop-curve-reset').listeners.click();
    await flush();
    assert.equal(state.develop.fields.curve, undefined, 'the curve resets on its own, without discarding the sliders');
    assert.equal(developPosts.at(-1).body.settings.exposure_ev, 0.5, 'the sliders keep their values');
    assert.ok(!('curve' in developPosts.at(-1).body.settings));
    assert.equal(element('#develop-point-2').getAttribute('cy'), '30.00', 'the widget is drawn straight again');
    point.listeners.keydown({ key: 'ArrowUp', preventDefault() {}, stopPropagation() {} });
    await flush();

    // 6b. the suggestion: the model parks the handles and says why, and Discard puts them back.
    const ask = element('#develop-ask');
    const discard = element('#develop-discard-advice');
    assert.equal(ask.disabled, false, 'the review model is loaded in this scenario');
    assert.equal(discard.disabled, true, 'nothing to discard until a suggestion arrives');
    const held = { ...state.develop.fields };
    element('#develop-feedback').value = '  too warm  ';
    await ask.listeners.click();
    await flush();
    assert.deepEqual(suggestPosts.at(-1), { settings: held, feedback: 'too warm' },
      'the model reads the handles as they stand, and the typed words are trimmed');
    assert.deepEqual(state.develop.fields, { exposure_ev: 0.8, clarity: 0.2 }, 'the handles park on the answer');
    assert.equal(field('exposure_ev').value, '0.80');
    assert.ok(element('#develop-advice').textContent.includes('nothing reaches white'), 'the rationale is the product');
    assert.equal(element('#develop-feedback').value, '', 'the box empties, ready for the next correction');
    assert.equal(discard.disabled, false);
    assert.deepEqual(developPosts.at(-1).body.settings, { exposure_ev: 0.8, clarity: 0.2 }, 'the preview re-renders on the advice');
    assert.ok(!developPosts.some(post => post.url.endsWith('/develop')), 'nothing is saved by a suggestion');

    await ask.listeners.click();  // a second attempt, with no new words
    await flush();
    assert.deepEqual(suggestPosts.at(-1), { settings: { exposure_ev: 0.8, clarity: 0.2 }, feedback: null },
      'attempt two critiques its own first answer');
    assert.deepEqual(state.develop.fields, { exposure_ev: 0.6 }, 'the latest attempt replaces the one before it');
    assert.ok(element('#develop-advice').textContent.includes('Pulled back'));

    await discard.listeners.click();
    await flush();
    assert.deepEqual(state.develop.fields, held, 'Discard goes back past every attempt, not just the last');
    assert.equal(element('#develop-advice').textContent, '');
    assert.equal(discard.disabled, true);
    assert.deepEqual(developPosts.at(-1).body.settings, held, 'the preview goes back too');

    // 7. the frame dialog's copy of the export checkbox governs what its own export buttons do
    const mirror = element('#loupe-keep-original');
    mirror.checked = true;
    mirror.listeners.change();
    assert.equal(element('#export-keep-original').checked, true, 'the two checkboxes stay in step');
    element('#export-keep-original').checked = false;
    element('#export-keep-original').listeners.change();
    assert.equal(mirror.checked, false);
    const dated = element('#loupe-dated-folder');
    dated.checked = false;
    dated.listeners.change();
    assert.equal(element('#export-dated-folder').checked, false, 'the dated-folder boxes stay in step');
    await element('#loupe-export').listeners.click();
    await flush();
    assert.equal(exportPosts.at(-1).dated_folder, false, 'unchecking it exports loose into the JPEG folder');
    dated.checked = true;
    dated.listeners.change();

    await element('#develop-apply-group').listeners.click();
    assert.ok(!element('#announcer').textContent.includes('Straighten'), 'no angle, nothing said about it: ' + element('#announcer').textContent);
    assert.equal(developPosts.at(-2).url, '/api/photos/1/develop', 'the settings are stored before the job copies them');
    assert.deepEqual([developPosts.at(-1).url, developPosts.at(-1).body], ['/api/photos/1/develop/apply-to-group', {}]);
    assert.equal(element('#export-dialog').hidden, false, 'the burst job uses the existing progress dialog');
    assert.equal(element('#export-dialog-heading').textContent, 'Apply develop to burst');
    await settle();
    assert.ok(element('#export-dialog-status').textContent.includes('2 developed, 1 skipped, 0 failed.'), element('#export-dialog-status').textContent);
    assert.ok(!(element('#export-status').textContent || '').includes('Apply develop'), 'a develop job never writes into the export panel');
    assert.equal(card(1).children[0].src, '/thumb/1?v=saved-developed', 'the contact-sheet tile follows the re-rendered preview');

    const saves = developPosts.filter(post => post.url === '/api/photos/1/develop').length;
    element('#close-loupe').listeners.click();
    await flush();
    assert.equal(developPosts.filter(post => post.url === '/api/photos/1/develop').length, saves, 'nothing changed since the last save, so closing saves nothing');
    const stored = developPosts.filter(post => post.url === '/api/photos/1/develop').at(-1).body;
    assert.deepEqual(Object.keys(stored), ['settings']);
    assert.equal(stored.settings.exposure_ev, 0.5);
    assert.equal(stored.settings.curve.length, 5);
    assert.ok(!('contrast' in stored.settings) && !('tint' in stored.settings), 'a reset field is never saved');

    await key('Enter', card(1), element('#contact-sheet'));
    await flush();
    element('#develop-exposure_ev').value = '2';
    element('#develop-exposure_ev').listeners.change();
    await flush();
    developSaveError = 'the catalog is busy';
    holdUrls.add('/api/photos/1/develop');
    await key(']', element('#loupe-viewport'), element('#loupe'));  // the filmstrip steps on while the save is held
    for (let i = 0; i < 6; i++) await settled();
    assert.equal(state.develop.photoId, 2);
    const showing = element('#develop-status').textContent || '';
    heldReplies.shift()();
    await settled();
    await settled();
    assert.equal(element('#develop-status').textContent || '', showing, "a failed save never writes on another frame's panel");
    const spoken = element('#announcer').textContent;
    assert.ok(spoken.includes('photo-1.jpg') && spoken.includes('could not be saved'), 'the failure names the frame it belongs to: ' + spoken);
    return;
  }
  if (scenario === 'develop-straighten') {
    const announcements = [];
    Object.defineProperty(element('#announcer'), 'textContent', { get() { return this._text || ''; }, set(value) { this._text = value; if (value) announcements.push(value); } });
    activeCrop = { candidate_id: cropId, photo_id: 1 };  // frame 1 is cropped, frame 2 is not
    const supported = { contrast: true, sharpness: true, luminance_nr: true, color_nr: true, lens_correction: true, straighten: true };
    developPreviewExtra = { supported, native_width: 6000, native_height: 4000 };
    await load();
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const key = (name, target, node) => node.listeners.keydown({ key: name, metaKey: false, ctrlKey: false, altKey: false, target, preventDefault() {}, stopPropagation() {} });
    Object.assign(element('#loupe'), { tagName: 'DIALOG', id: 'loupe' });
    Object.assign(element('#loupe-viewport'), { tagName: 'DIV', clientWidth: 800, clientHeight: 600 });
    const settled = () => new Promise(setImmediate);
    const flush = async () => { for (let i = 0; i < 6; i++) await settled(); };
    const field = name => element('#develop-' + name + '-value');
    const range = element('#develop-straighten_deg');
    const megapixels = () => element('#develop-straighten_deg-megapixels').textContent;
    const saved = id => developPosts.filter(post => post.url === '/api/photos/' + id + '/develop').at(-1)?.body.settings;
    const cropNote = 'Straighten changed; check the crop';
    assert.deepEqual(straightenedSize(6000, 4000, 2), [5704, 3803], 'the same whole pixels as composition.straightened_size');
    assert.deepEqual(straightenedSize(6000, 4000, -2), [5704, 3803], 'either direction costs the same');

    const group = element('#develop-straighten');
    assert.ok(!group.open, 'closed until a frame with an angle is shown');
    await key('Home', card(1), element('#contact-sheet'));
    await key('Enter', card(1), element('#contact-sheet'));
    await flush();
    element('#develop-tab').listeners.click();
    await flush();
    assert.equal(group.open, true, 'a saved angle is never hidden');
    assert.deepEqual(developPosts.at(-1).body.settings, { exposure_ev: 0.5, straighten_deg: 2 }, 'the stored angle renders');
    assert.equal(field('straighten_deg').value, '2.0');
    assert.equal(range.getAttribute('aria-valuetext'), '2.0 degrees');
    assert.equal(megapixels(), '21.7 MP remaining', '5704 by 3803 of the native 6000 by 4000');
    assert.equal([range.disabled, field('straighten_deg').disabled, element('#develop-straighten_deg-reset').disabled, element('#develop-straighten_deg-auto').disabled].join(), 'false,false,false,false');
    assert.equal(element('#develop-straighten_deg-note').hidden, true);
    const renders = developPosts.length;
    range.value = '0';
    range.listeners.input({ target: range });
    assert.equal(megapixels(), '24.0 MP remaining', 'the count follows the handle as it moves');
    assert.equal(developPosts.length, renders, 'moving the handle renders nothing until it is let go');
    range.value = '2';
    range.listeners.input({ target: range });

    // Another slider leaves the angle alone.
    element('#develop-contrast').value = '0.3';
    element('#develop-contrast').listeners.change();
    await flush();
    assert.deepEqual(developPosts.at(-1).body.settings, { exposure_ev: 0.5, straighten_deg: 2, contrast: 0.3 });

    // A parked suggestion keeps the photographer's angle, and Discard puts a changed one back.
    const held = { ...state.develop.fields };
    await element('#develop-ask').listeners.click();
    await flush();
    assert.deepEqual(state.develop.fields, { exposure_ev: 0.8, clarity: 0.2, straighten_deg: 2 }, "the photographer's angle wins over the advice's");
    range.value = '4';
    range.listeners.change();
    await flush();
    assert.equal(state.develop.fields.straighten_deg, 4);
    await element('#develop-discard-advice').listeners.click();
    await flush();
    assert.deepEqual(state.develop.fields, held, 'Discard restores the angle with every other field');
    assert.equal(field('straighten_deg').value, '2.0');

    // Reset clears the key, and the handle parks level: the helper reports no default for it.
    await element('#develop-straighten_deg-reset').listeners.click();
    await flush();
    assert.ok(!('straighten_deg' in developPosts.at(-1).body.settings), 'a reset angle is never sent');
    assert.equal(field('straighten_deg').value, '');
    assert.equal(range.value, '0');
    assert.equal(range.getAttribute('aria-valuetext'), 'not set');
    assert.equal(megapixels(), '24.0 MP remaining');
    let heard = announcements.length;
    await key(']', element('#loupe-viewport'), element('#loupe'));
    await flush();
    assert.equal(state.develop.photoId, 2);
    assert.equal(group.open, true, 'a frame without an angle never closes the group');
    group.open = false;  // the photographer folds it away
    assert.deepEqual(saved(1), { exposure_ev: 0.5, contrast: 0.3 }, 'the reset angle is cleared from the frame');
    assert.ok(announcements.slice(heard).includes('Develop settings saved. ' + cropNote), announcements.slice(heard).join(' | '));

    // Frame 2 has no stored measurement: the first press measures it, and a second press while that runs does nothing.
    const auto = element('#develop-straighten_deg-auto');
    const hint = () => element('#develop-straighten_deg-hint').textContent;
    const before = developPosts.length;
    holdUrls.add('/api/photos/2/straighten-auto');
    straightenAutoReplies.push({ error: 'The raw developer could not develop DSC0002.ARW.' });
    let pressed = auto.listeners.click();
    await flush();
    assert.equal(auto.disabled, true, 'disabled while measuring');
    assert.equal(hint(), 'Measuring the horizon…');
    await auto.listeners.click();
    assert.equal(heldReplies.length, 1, 'one measurement in flight');
    heldReplies.shift()();
    await pressed;
    await flush();
    assert.deepEqual(straightenAutoPosts.map(post => [post.url, post.body]), [['/api/photos/2/straighten-auto', {}]]);
    assert.equal(element('#announcer').textContent, 'The horizon could not be measured: The raw developer could not develop DSC0002.ARW.');
    assert.equal(hint(), element('#announcer').textContent, 'shown as well as spoken');
    assert.equal(auto.disabled, false, 'a failure gives the button back');
    straightenAutoReplies.push(null);
    await auto.listeners.click();
    await flush();
    assert.equal(straightenAutoPosts.length, 2, 'a failed measurement is asked again');
    assert.equal(element('#announcer').textContent, 'No clear horizon found; set it by hand');
    assert.equal(hint(), 'No clear horizon found; set it by hand');
    assert.equal(auto.disabled, false);
    assert.ok(!('straighten_deg' in state.develop.fields));
    assert.equal(developPosts.length, before, 'nothing renders or saves');
    assert.equal(group.open, false, 'redrawing the controls leaves the fold as the photographer left it');

    // An answer that arrives after the panel moved to another frame is dropped.
    holdUrls.add('/api/photos/2/straighten-auto');
    straightenAutoReplies.push(2.5);
    pressed = auto.listeners.click();
    await flush();
    await key('[', element('#loupe-viewport'), element('#loupe'));
    await flush();
    assert.equal(state.develop.photoId, 1);
    assert.equal(group.open, true, "frame 1's saved angle opens it again");
    const frameOne = [field('straighten_deg').value, hint()];
    heldReplies.shift()();
    await pressed;
    await flush();
    assert.deepEqual([field('straighten_deg').value, hint()], frameOne, "frame 2's answer never reaches frame 1");
    assert.equal(state.develop.straightenAuto, 1.4);
    assert.equal(auto.disabled, false);
    await key(']', element('#loupe-viewport'), element('#loupe'));
    await flush();
    assert.equal(state.develop.photoId, 2);

    // A measured angle parks like a hand-set one, and is kept for this frame so the next press asks nothing.
    straightenAutoReplies.push(2.5);
    await auto.listeners.click();
    await flush();
    assert.equal(element('#announcer').textContent, 'Straighten set to 2.5 degrees');
    assert.equal(hint(), 'Straighten set to 2.5 degrees from the measured horizon');
    assert.equal(field('straighten_deg').value, '2.5');
    assert.equal(state.details.straighten_auto, 2.5);
    const asked = straightenAutoPosts.length;
    await element('#develop-straighten_deg-reset').listeners.click();
    await flush();
    await auto.listeners.click();
    await flush();
    assert.equal(straightenAutoPosts.length, asked, 'a known angle is not measured again');
    assert.equal(field('straighten_deg').value, '2.5');
    await element('#develop-straighten_deg-reset').listeners.click();
    await flush();

    // With no angle of its own, the panel parks the advice's, and Discard takes it away again.
    await element('#develop-ask').listeners.click();
    await flush();
    assert.deepEqual(state.develop.fields, { exposure_ev: 0.6, straighten_deg: 1.4 }, 'an accepted angle parks with the rest');
    assert.equal(field('straighten_deg').value, '1.4');
    await element('#develop-discard-advice').listeners.click();
    await flush();
    assert.ok(!('straighten_deg' in state.develop.fields), 'Discard leaves the frame level as it was');

    // Frame 2 has no crop: the angle saves without the crop warning.
    field('straighten_deg').value = '-3';
    field('straighten_deg').listeners.change();
    await flush();
    assert.equal(element('#announcer').textContent, 'Straighten -3.0 degrees');
    heard = announcements.length;
    await key('[', element('#loupe-viewport'), element('#loupe'));
    await flush();
    assert.deepEqual(saved(2), { straighten_deg: -3 }, 'the angle is sent on save');
    assert.ok(announcements.slice(heard).includes('Develop settings saved.'), announcements.slice(heard).join(' | '));
    assert.ok(!announcements.slice(heard).some(text => text.includes(cropNote)), 'no crop, nothing to check');

    // A changed angle on the cropped frame warns again; saving it unchanged would not.
    // Auto sets the measured angle like a hand-set one: it renders now and saves only when the frame does.
    assert.equal(state.develop.photoId, 1);
    element('#develop-tab').listeners.click();
    await flush();
    const saves = developPosts.filter(post => post.url === '/api/photos/1/develop').length;
    const measured = straightenAutoPosts.length;
    await element('#develop-straighten_deg-auto').listeners.click();
    await flush();
    assert.equal(straightenAutoPosts.length, measured, 'a stored measurement needs no request');
    assert.equal(element('#announcer').textContent, 'Straighten set to 1.4 degrees');
    assert.equal(field('straighten_deg').value, '1.4');
    assert.equal(range.getAttribute('aria-valuetext'), '1.4 degrees');
    assert.deepEqual(developPosts.at(-1).body.settings, { exposure_ev: 0.5, straighten_deg: 1.4 }, 'the preview renders the angle');
    assert.equal(developPosts.filter(post => post.url === '/api/photos/1/develop').length, saves, 'not saved yet');
    heard = announcements.length;
    element('#close-loupe').listeners.click();
    await flush();
    assert.deepEqual(saved(1), { exposure_ev: 0.5, straighten_deg: 1.4 });
    assert.ok(announcements.slice(heard).includes('Develop settings saved. ' + cropNote), announcements.slice(heard).join(' | '));

    // A helper built before straightening: the group is disabled and says why.
    supported.straighten = false;
    await key('Enter', card(1), element('#contact-sheet'));
    await flush();
    element('#develop-tab').listeners.click();
    await flush();
    assert.equal([range.disabled, field('straighten_deg').disabled, element('#develop-straighten_deg-reset').disabled, element('#develop-straighten_deg-auto').disabled].join(), 'true,true,true,true');
    assert.equal(element('#develop-straighten_deg-note').hidden, false);
    assert.equal(element('#develop-straighten_deg-note').textContent, "This Lumen's raw developer is older than straightening; run scripts/bootstrap.sh to rebuild it.");
    assert.equal(element('#develop-contrast').disabled, false, 'the other controls are unaffected');

    // The burst copy leaves the angle out, and says so when this frame has one.
    supported.straighten = true;
    heard = announcements.length;
    await element('#develop-apply-group').listeners.click();
    await flush();
    assert.equal(developPosts.filter(post => post.url === '/api/photos/1/develop/apply-to-group').length, 1);
    assert.ok(announcements.slice(heard).some(text => /^Apply develop to burst .+ Straighten is set per frame and was not copied\.$/.test(text)),
      announcements.slice(heard).join(' | '));
    return;
  }
  if (scenario === 'develop-draw-horizon') {
    // The geometry: a line rising to the right needs a clockwise (positive) turn; the drag's direction never matters.
    const lean = 200 * Math.tan(3 * Math.PI / 180);
    for (const [x1, y1, x2, y2, want, why] of [
      [0, 100, 200, 100 - lean, 3, 'rises to the right, drawn left to right'],
      [200, 100 - lean, 0, 100, 3, 'rises to the right, drawn right to left'],
      [0, 100, 200, 100 + lean, -3, 'falls to the right, drawn left to right'],
      [200, 100 + lean, 0, 100, -3, 'falls to the right, drawn right to left'],
      [100, 300, 100 + lean, 100, -3, 'top leans right, drawn upward'],
      [100 + lean, 100, 100, 300, -3, 'top leans right, drawn downward'],
      [100, 300, 100 - lean, 100, 3, 'top leans left, drawn upward'],
      [100 - lean, 100, 100, 300, 3, 'top leans left, drawn downward'],
    ]) assert.equal(drawnStraighten(x1, y1, x2, y2, 0), want, why);
    assert.equal(drawnStraighten(0, 100, 200, 100 - lean, 2), 5, 'the preview already carries 2 degrees');
    assert.equal(drawnStraighten(0, 100, 200, 100 + lean, 3), null, 'level again is not set');
    assert.equal(drawnStraighten(0, 100, 200, 100 - 200 * Math.tan(10 * Math.PI / 180), 10), 15, 'clamped to the range');
    assert.equal(drawnStraighten(0, 0, 200, -200 * Math.tan(1.234 * Math.PI / 180), 0), 1.2, 'rounded to 0.1');

    const announcements = [];
    Object.defineProperty(element('#announcer'), 'textContent', { get() { return this._text || ''; }, set(value) { this._text = value; if (value) announcements.push(value); } });
    const supported = { contrast: true, sharpness: true, luminance_nr: true, color_nr: true, lens_correction: true, straighten: true };
    developPreviewExtra = { supported, native_width: 6000, native_height: 4000 };
    // As the markup ships it: the overlays inside the viewport and the line inside the grid, so a preview load detaches them.
    const viewport = Object.assign(element('#loupe-viewport'), { tagName: 'DIV', clientWidth: 800, clientHeight: 600 });
    const draw = element('#develop-straighten_deg-draw');
    draw.setAttribute('aria-pressed', 'false');
    const overlay = Object.assign(element('#straighten-overlay'), { hidden: true });
    const line = element('#straighten-line');
    line.setAttribute('visibility', 'hidden');
    overlay.append(line);
    viewport.append(element('#crop-overlay'), overlay);
    const hint = () => element('#develop-straighten_deg-hint').textContent || '';
    await load();
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const key = (name, target, node) => node.listeners.keydown({ key: name, metaKey: false, ctrlKey: false, altKey: false, target, preventDefault() {}, stopPropagation() {} });
    Object.assign(element('#loupe'), { tagName: 'DIALOG', id: 'loupe' });
    const flush = async () => { for (let i = 0; i < 6; i++) await new Promise(setImmediate); };
    const range = element('#develop-straighten_deg');
    const field = element('#develop-straighten_deg-value');
    const pointer = (name, x, y) => overlay.listeners[name]({ button: 0, pointerId: 7, clientX: x, clientY: y, preventDefault() {} });
    await key('Home', card(1), element('#contact-sheet'));
    await key('Enter', card(1), element('#contact-sheet'));
    await flush();
    element('#develop-tab').listeners.click();
    await flush();
    assert.equal(draw.disabled, false, 'enabled with Auto');
    assert.equal(draw.getAttribute('aria-pressed'), 'false');
    assert.equal(overlay.hidden, true, 'no grid until straightening is active');
    assert.ok(!viewport.contains(overlay), "the preview load replaced the viewport's children, taking the overlay with it");

    // Auto with no measurement says so on the page as well as aloud.
    await element('#develop-straighten_deg-auto').listeners.click();
    assert.equal(hint(), 'No clear horizon found; set it by hand');

    // Mode off: a press on the preview starts no line.
    pointer('pointerdown', 10, 10);
    pointer('pointermove', 300, 60);
    pointer('pointerup', 300, 60);
    await flush();
    assert.equal(line.getAttribute('visibility'), 'hidden');
    assert.ok(!('straighten_deg' in state.develop.fields), 'nothing set with the mode off');

    // On: pressed, announced, the grid shows over the image and takes the drag.
    draw.listeners.click();
    assert.equal(draw.getAttribute('aria-pressed'), 'true');
    assert.equal(announcements.at(-1), 'Draw horizon: drag along a line that should be level or upright');
    assert.equal(overlay.hidden, false, 'the grid shows in draw mode');
    assert.ok(overlay.getAttribute('data-drawing') !== undefined, 'the overlay takes the drag');
    assert.ok(viewport.contains(overlay), 'the overlay sits in the viewport over the image');
    assert.equal(hint(), 'Drag along a line in the picture that should be level or upright. Escape cancels.');

    // A slip under 20 px is ignored and the mode stays on.
    overlay.box = { left: 50, top: 20, width: 800, height: 533 };
    const heard = announcements.length;
    pointer('pointerdown', 60, 120);
    pointer('pointerup', 70, 125);
    await flush();
    assert.ok(!('straighten_deg' in state.develop.fields), 'a slip sets nothing');
    assert.equal(draw.getAttribute('aria-pressed'), 'true', 'the mode stays on after a slip');
    assert.equal(announcements.length, heard, 'a slip says nothing');

    // A real drag draws the amber line, then sets the angle like a hand-set one and leaves the mode.
    pointer('pointerdown', 50, 120);
    pointer('pointermove', 150, 90);
    assert.equal(line.getAttribute('visibility'), 'visible');
    assert.deepEqual(['x1', 'y1', 'x2', 'y2'].map(name => Number(line.getAttribute(name))), [0, 100, 100, 70], "drawn in the overlay's own pixels");
    pointer('pointerup', 250, 120 - lean);
    await flush();
    assert.equal(state.develop.fields.straighten_deg, 3);
    assert.equal(announcements.at(-1), 'Straighten set to 3.0 degrees');
    assert.equal(field.value, '3.0');
    assert.equal(developPosts.at(-1).body.settings.straighten_deg, 3, 'the preview renders the drawn angle');
    assert.equal(draw.getAttribute('aria-pressed'), 'false', 'the mode ends after a draw');
    assert.equal(line.getAttribute('visibility'), 'hidden');
    assert.equal(overlay.hidden, true);
    assert.equal(hint(), '', 'the field shows the result');

    // Drawn again on the turned preview: a level line now means no angle at all.
    draw.listeners.click();
    pointer('pointerdown', 50, 120);
    pointer('pointerup', 250, 120 + lean);
    await flush();
    assert.ok(!('straighten_deg' in state.develop.fields), 'zero is not set');
    assert.equal(announcements.at(-1), "Straighten reset to this file's own value");

    // Escape cancels the mode and nothing else hears it; with the mode off it passes on.
    draw.listeners.click();
    let stopped = 0;
    const escape = () => element('#develop-panel').listeners.keydown({ key: 'Escape', target: draw, preventDefault() {}, stopPropagation() { stopped += 1; } });
    escape();
    assert.equal(draw.getAttribute('aria-pressed'), 'false');
    assert.equal(announcements.at(-1), 'Draw horizon cancelled');
    assert.equal(stopped, 1, 'the dialog never sees this Escape');
    assert.equal(hint(), '', 'a cancel clears the hint');
    escape();
    assert.equal(stopped, 1, 'with the mode off Escape is left alone');
    draw.listeners.click();
    draw.listeners.click();
    assert.equal(draw.getAttribute('aria-pressed'), 'false');
    assert.equal(announcements.at(-1), 'Draw horizon cancelled', 'pressing again cancels');

    // The grid follows the slider's and the number field's focus, and a drag on the slider.
    range.focus();
    range.listeners.focus();
    assert.equal(overlay.hidden, false, 'the slider has focus');
    assert.equal(overlay.getAttribute('data-drawing'), undefined, 'the grid alone takes no pointer');
    field.focus();
    range.listeners.blur();
    field.listeners.focus();
    assert.equal(overlay.hidden, false, 'the number field has focus');
    element('#develop-exposure_ev').focus();
    field.listeners.blur();
    assert.equal(overlay.hidden, true, 'focus left the angle');
    range.listeners.pointerdown({ button: 0 });
    assert.equal(overlay.hidden, false, 'the slider is held');
    document.listeners.pointerup({});
    assert.equal(overlay.hidden, true, 'and let go');

    // Leaving the tab, switching frame and an old helper each end the mode silently.
    draw.listeners.click();
    let quiet = announcements.length;
    element('#frame-tab').listeners.click();
    await flush();
    assert.equal(draw.getAttribute('aria-pressed'), 'false', 'leaving the tab ends it');
    assert.equal(announcements.length, quiet, 'silently');
    element('#develop-tab').listeners.click();
    await flush();
    draw.listeners.click();
    quiet = announcements.length;
    await key(']', viewport, element('#loupe'));
    await flush();
    assert.equal(state.develop.photoId, 2);
    assert.equal(draw.getAttribute('aria-pressed'), 'false', 'a new frame ends it');
    assert.ok(!announcements.slice(quiet).includes('Draw horizon cancelled'), 'silently');
    draw.listeners.click();
    supported.straighten = false;
    renderDevelopPreview();
    await flush();
    assert.equal(draw.disabled, true, 'disabled with Auto');
    assert.equal(draw.getAttribute('aria-pressed'), 'false', 'a panel that cannot straighten ends it');
    return;
  }
  if (scenario === 'frame-view-full') {
    groups[0].photos.forEach(item => { item.preview_url = '/preview/' + item.id + '?v=abc-embedded'; });
    await load();
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const key = (name, target, node) => node.listeners.keydown({ key: name, metaKey: false, ctrlKey: false, altKey: false, target, preventDefault() {}, stopPropagation() {} });
    const loupe = Object.assign(element('#loupe'), { tagName: 'DIALOG', id: 'loupe' });
    const viewport = Object.assign(element('#loupe-viewport'), { tagName: 'DIV', scrollLeft: 0, scrollTop: 0 });
    const full = element('#loupe-full');
    await key('Home', card(1), element('#contact-sheet'));
    await key('Enter', card(1), element('#contact-sheet'));
    assert.equal(full.getAttribute('aria-pressed'), 'false');
    full.listeners.click();
    assert.equal(full.getAttribute('aria-pressed'), 'true', 'pressed as soon as the swap starts');
    let image = viewport.children[0];
    assert.equal(image.src, '/full/1?v=abc-embedded', 'the full-size image carries the preview version');
    Object.assign(viewport, { scrollWidth: 3504, clientWidth: 1000, scrollHeight: 2336, clientHeight: 800 });
    Object.assign(image, { naturalWidth: 3504, naturalHeight: 2336 });
    image.listeners.load();
    assert.deepEqual([image.className, image.width, image.height], ['', 3504, 2336], 'full size shows 1:1 pixels');
    assert.equal(full.textContent, 'Full size, 3504 by 2336', 'the button names the real pixel size');
    assert.equal(full.getAttribute('aria-pressed'), 'true');
    assert.deepEqual([viewport.scrollLeft, viewport.scrollTop], [1252, 768], 'zooming in centres the view');
    await key('z', viewport, loupe);
    assert.equal(viewport.children[0].src, '/preview/1?v=abc-embedded', 'z returns to the preview');
    assert.equal(full.getAttribute('aria-pressed'), 'false');
    assert.equal(full.textContent, 'Full size');
    await key('z', viewport, loupe);
    assert.equal(viewport.children[0].src, '/full/1?v=abc-embedded', 'z zooms in again');
    await key('z', viewport, loupe);
    assert.equal(viewport.children[0].src, '/preview/1?v=abc-embedded', 'a second z while it loads returns to the preview');
    await key(']', viewport, loupe);
    assert.equal(viewport.children[0].src, '/preview/2?v=abc-embedded', 'stepping resets to the preview');
    assert.equal(full.getAttribute('aria-pressed'), 'false');
    full.listeners.click();
    await viewport.children[0].listeners.error();
    assert.equal(full.disabled, true);
    assert.equal(full.textContent, 'no full-size image in this file');
    assert.equal(full.getAttribute('aria-pressed'), 'false');
    assert.equal(viewport.children[0].src, '/preview/2?v=abc-embedded', 'a missing full-size image keeps the preview');
    await key('[', viewport, loupe);
    assert.equal(full.disabled, false, 'the next frame gets its own chance');
    assert.equal(full.textContent, 'Full size');
    fullStatus = 503;
    full.listeners.click();
    await viewport.children[0].listeners.error();
    assert.equal(full.textContent, 'original is offline', 'an unplugged volume is named, not blamed on the file');
    return;
  }
  if (scenario === 'crop-draw') {
    await load();
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const key = (name, target, node, stop = () => {}) => node.listeners.keydown({ key: name, metaKey: false, ctrlKey: false, altKey: false, target, preventDefault() {}, stopPropagation: stop });
    const loupe = Object.assign(element('#loupe'), { tagName: 'DIALOG', id: 'loupe' });
    const viewport = Object.assign(element('#loupe-viewport'), { tagName: 'DIV', scrollLeft: 0, scrollTop: 0 });
    const overlay = element('#crop-overlay');
    const outline = element('#crop-outline');
    const loadImage = (width, height) => { Object.assign(viewport.children[0], { naturalWidth: width, naturalHeight: height }); viewport.children[0].listeners.load(); };
    const pointer = (type, x, y, shiftKey = false) => viewport.listeners[type]({ button: 0, pointerId: 1, clientX: x, clientY: y, shiftKey, target: viewport.children[0], preventDefault() {} });
    const drag = (x0, y0, x1, y1, shiftKey = false) => { pointer('pointerdown', x0, y0, shiftKey); pointer('pointermove', x1, y1); pointer('pointerup', x1, y1); };
    const near = (actual, expected, message) => Object.entries(expected).forEach(([side, value]) => assert.ok(Math.abs(actual[side] - value) < 0.001, message + ': ' + side + ' ' + actual[side] + ' vs ' + value));
    await key('Home', card(1), element('#contact-sheet'));
    await key('Enter', card(1), element('#contact-sheet'));
    loadImage(2048, 1365);
    assert.equal(viewport.children[0].draggable, false, 'the image never starts a native drag');
    assert.equal(state.manualCrop, null);
    let stopped = false;
    pointer('pointerdown', 200, 100);
    pointer('pointermove', 600, 500);
    assert.equal(overlay.hidden, false, 'a drag in progress shows the outline');
    await key('Escape', viewport, viewport, () => { stopped = true; });
    pointer('pointerup', 600, 500);
    assert.ok(stopped, 'Escape during a drag stops before the dialog sees it');
    assert.equal(state.manualCrop, null, 'Escape cancels the drag');
    assert.equal(overlay.hidden, true);
    assert.equal(openView?.id, 'loupe', 'Escape during a drag keeps the frame view open');
    assert.equal(viewport.children[0].className, 'fit', 'the preview is fitted to the viewport');
    assert.equal(viewport.children[0].width, undefined, 'a fitted preview takes its size from CSS');
    focused = element('#crop-lock');
    pointer('pointerdown', 200, 100);
    assert.equal(focused, viewport, 'a drag moves focus to the viewport, so Escape reaches the cancel');
    assert.deepEqual(viewport.focusOptions, { preventScroll: true });
    pointer('pointerup', 200, 100);
    assert.equal(element('#crop-tab').getAttribute('aria-selected'), 'false', 'a slip keeps the Frame tab');
    drag(200, 100, 1200, 800);
    const expected = { left: 200 / 2048, top: 100 / 1365, width: 1000 / 2048, height: 700 / 1365 };
    near(state.manualCrop.rect, expected, 'preview rect');
    assert.equal(state.manualCrop.aspect, 'free');
    assert.equal(element('#announcer').textContent, 'Crop drawn: 1000 by 700 pixels');
    assert.equal(element('#crop-tab').getAttribute('aria-selected'), 'true', 'drawing shows the Crop tab with the card and save button');
    assert.equal(element('#crop-panel').hidden, false);
    assert.equal(element('#frame-panel').hidden, true);
    assert.equal(overlay.hidden, false);
    assert.ok(viewport.contains(overlay), 'the overlay sits inside the viewport over the image');
    assert.deepEqual([overlay.style.width, overlay.style.height], ['2048px', '1365px'], "the overlay covers the image's rendered box");
    assert.deepEqual([outline.style.left, outline.style.top, outline.style.width, outline.style.height], ['9.765625%', 100 / 1365 * 100 + '%', '48.828125%', 700 / 1365 * 100 + '%']);
    const before = state.manualCrop;
    drag(500, 500, 510, 505);
    assert.equal(state.manualCrop, before, 'a 10 px drag is ignored');
    element('#loupe-full').listeners.click();
    loadImage(4096, 2730);
    assert.ok(viewport.contains(overlay) && !overlay.hidden, 'the outline is redrawn at full size');
    assert.deepEqual([overlay.style.width, overlay.style.height], ['4096px', '2730px']);
    drag(400, 200, 2400, 1600, true);  // Shift: redraw even though the press lands inside the old outline
    near(state.manualCrop.rect, expected, 'full-size rect matches the preview rect');
    const lock = element('#crop-lock');
    lock.value = '1:1';
    lock.listeners.change();
    assert.equal(stored['lumen-crop-lock'], '1:1');
    assert.equal(cropLockValue(), '1:1');
    element('#loupe-full').listeners.click();
    loadImage(2048, 1365);
    drag(0, 0, 900, 300, true);
    const { rect, aspect } = state.manualCrop;
    assert.equal(aspect, '1:1');
    assert.ok(Math.abs(rect.width * 2048 - rect.height * 1365) < 1, 'a 1:1 lock keeps a square: ' + rect.width * 2048 + ' by ' + rect.height * 1365);
    assert.ok(Math.abs(rect.width * 2048 - 900) < 1, 'the height follows the width');
    assert.equal(element('#announcer').textContent, 'Crop drawn, 1:1: 900 by 900 pixels', 'a lock other than Free is named');
    // Pressing inside the outline moves it without changing its size; the edges stop it.
    drag(450, 150, 650, 250);
    near(state.manualCrop.rect, { left: rect.left + 200 / 2048, top: rect.top + 100 / 1365, width: rect.width, height: rect.height }, 'moved rect');
    assert.equal(state.manualCrop.aspect, '1:1', 'a move keeps the aspect it was drawn with');
    assert.equal(element('#announcer').textContent, 'Crop moved to 200, 100');
    const moved = state.manualCrop.rect;
    drag(700, 300, 5000, 5000);
    near(state.manualCrop.rect, { left: 1 - moved.width, top: 1 - moved.height, width: moved.width, height: moved.height }, 'a move stops at the image edges');
    drag(2000, 1300, 1500, 1000);
    assert.ok(state.manualCrop.rect.width * 2048 > 400, 'a press outside the outline draws a new crop');
    const fitted = viewport.children[0];
    fitted.box = { left: 0, top: 0, width: 1024, height: 682.5 };  // shown at half its natural size
    observers.find(([node]) => node === viewport)[1]();
    assert.deepEqual([overlay.style.width, overlay.style.height], ['1024px', '682.5px'], 'a viewport resize redraws the overlay at the shown size');
    lock.value = 'free';
    drag(100, 50, 600, 400);
    near(state.manualCrop.rect, expected, 'a half-size display gives the same rect as the same drag at scale 1');
    drag(500, 300, 510, 310);
    near(state.manualCrop.rect, expected, 'the slip check counts displayed pixels: 10 shown px is still a slip');
    lock.value = '3:2';
    fitted.box = { left: 0, top: 0, width: 893, height: 595.3 };  // a 2048 px preview fitted to an ordinary frame-view column
    drag(45, 30, 848, 500);
    const candidate = manualCandidate(state.manualCrop.rect, state.manualCrop.aspect, { source_width: 6000, source_height: 4000 });
    assert.ok(candidate.pixel_count > 8_000_000, 'a light 3:2 trim drawn on the fitted preview keeps over 8 MP: ' + candidate.pixel_count);
    lock.value = 'free';
    await key(']', viewport, loupe);
    assert.equal(state.manualCrop, null, 'stepping clears the drawn crop');
    assert.equal(overlay.hidden, true);
    return;
  }
  if (scenario === 'crop-manual-card') {
    await load();
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const key = (name, target, node) => node.listeners.keydown({ key: name, metaKey: false, ctrlKey: false, altKey: false, target, preventDefault() {}, stopPropagation() {} });
    const flush = async () => { for (let i = 0; i < 6; i++) await new Promise(setImmediate); };
    const loupe = Object.assign(element('#loupe'), { tagName: 'DIALOG', id: 'loupe' });
    const viewport = Object.assign(element('#loupe-viewport'), { tagName: 'DIV', scrollLeft: 0, scrollTop: 0 });
    const overlay = element('#crop-overlay');
    const outline = element('#crop-outline');
    const loadImage = (width, height) => { Object.assign(viewport.children[0], { naturalWidth: width, naturalHeight: height }); viewport.children[0].listeners.load(); };
    const pointer = (type, x, y) => viewport.listeners[type]({ button: 0, pointerId: 1, clientX: x, clientY: y, target: viewport.children[0], preventDefault() {} });
    const drag = (x0, y0, x1, y1) => { pointer('pointerdown', x0, y0); pointer('pointermove', x1, y1); pointer('pointerup', x1, y1); };
    const first = () => element('#primary-crops').children[0];
    const heading = () => first().children[0].textContent;
    await key('Home', card(1), element('#contact-sheet'));
    await key('Enter', card(1), element('#contact-sheet'));
    loadImage(2048, 1365);
    await flush();
    assert.equal(heading(), 'Original', 'no card until a crop is drawn');
    drag(200, 100, 1200, 800);
    assert.equal(heading(), 'Your crop', 'the drawn crop is the first card at once');
    const pixels = Math.round(6000 * 1000 / 2048) * Math.round(4000 * 700 / 1365);
    assert.equal(first().children[2].textContent, 'Free · ' + (pixels / 1e6).toFixed(1) + ' MP remaining');
    assert.equal(first().children.at(-1).getAttribute('aria-label'), 'Use your crop, Free');
    assert.equal(first().children[3].textContent, 'drawn by the photographer');
    const warning = first().children[4];
    assert.equal(warning.textContent, (pixels / 1e6).toFixed(6) + ' MP remaining; below 12 MP');
    const small = first().children.at(-1);
    assert.equal(small.textContent, 'Use this crop');
    assert.equal(small.disabled, false, 'under 8 MP is still allowed');
    assert.equal(small.getAttribute('aria-describedby'), warning.id);
    assert.ok(warning.id, 'the warning has an id to describe the button');
    assert.equal(first().children[5].textContent, '', 'a fresh drawing is not the current choice');
    drag(0, 0, 2000, 1300);
    const { rect } = state.manualCrop;
    const use = first().children.at(-1);
    assert.equal(use.disabled, false, 'a large enough crop can be used');
    assert.equal(first().children[4].textContent, '', 'over 12 MP has no warning');
    holdUrls.add('/api/photos/1/crop');
    const saving = use.listeners.click();
    await flush();
    drag(100, 100, 1900, 1200);
    const newer = state.manualCrop;
    heldReplies.shift()();
    await saving;
    await flush();
    assert.equal(state.manualCrop, newer, 'a drawing made while the save was in flight survives it');
    drag(0, 0, 2000, 1300);
    await first().children.at(-1).listeners.click();
    await flush();
    assert.deepEqual(cropMutations.at(-1), { url: '/api/photos/1/crop', body: { candidate_id: 'crop-manual', rect, aspect: 'free' } });
    assert.equal(element('#announcer').textContent, 'Your crop selected.');
    assert.equal(state.manualCrop, null, 'the saved crop now comes from active_crop');
    assert.equal(heading(), 'Your crop');
    assert.equal(first().children[5].textContent, 'Current choice');
    assert.equal(first().children.at(-1).disabled, true);
    assert.equal(overlay.hidden, false, 'the saved crop stays outlined');
    await key(']', viewport, loupe);
    await flush();
    assert.equal(heading(), 'Original', "frame 2 has no drawn crop");
    assert.equal(overlay.hidden, true);
    holdUrls.add('/api/photos/1/crops');
    await key('[', viewport, loupe);
    loadImage(2048, 1365);
    await flush();
    assert.equal(state.manualCrop, null);
    assert.equal(element('#compose-workspace').hidden, true, 'no card until the crops arrive');
    assert.equal(overlay.hidden, true, 'no outline until the crops arrive');
    heldReplies.shift()();
    await flush();
    assert.equal(heading(), 'Your crop', 'a saved drawn crop returns on reopen');
    assert.equal(first().children[5].textContent, 'Current choice');
    assert.equal(overlay.hidden, false, 'the saved crop is outlined');
    assert.deepEqual([outline.style.left, outline.style.width], [rect.left * 100 + '%', rect.width * 100 + '%']);
    await key(']', viewport, loupe);
    await flush();
    await key('[', viewport, loupe);
    await flush();
    assert.equal(heading(), 'Your crop');
    assert.equal(overlay.hidden, true, 'the outline waits for the image');
    loadImage(2048, 1365);
    assert.equal(overlay.hidden, false, 'the image load draws the saved outline');
    assert.deepEqual([overlay.style.width, outline.style.top], ['2048px', rect.top * 100 + '%']);
    return;
  }
  if (scenario === 'loupe-strip') {
    await load();
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    let prevented = 0;
    const key = (name, target, node) => node.listeners.keydown({ key: name, metaKey: false, ctrlKey: false, altKey: false, target, preventDefault() { prevented += 1; }, stopPropagation() {} });
    const sheetNode = element('#contact-sheet');
    const loupe = Object.assign(element('#loupe'), { tagName: 'DIALOG', id: 'loupe' });
    const viewport = Object.assign(element('#loupe-viewport'), { tagName: 'DIV' });
    const announced = () => element('#announcer').textContent;
    await key('Home', card(1), sheetNode);
    await key('Enter', card(1), sheetNode);
    assert.equal(loupe.hidden, false);
    assert.equal(element('#loupe-heading').textContent, 'photo-1.jpg');
    await key('[', viewport, loupe);
    assert.equal(announced(), 'First frame');
    assert.equal(element('#loupe-heading').textContent, 'photo-1.jpg', 'the first edge changes nothing');
    assert.equal(state.focusedId, 1);
    await key(']', viewport, loupe);
    await key(']', viewport, loupe);
    assert.equal(announced(), 'photo-3.jpg, 3 of 3');
    await key(']', viewport, loupe);
    assert.equal(announced(), 'Last frame');
    assert.equal(state.focusedId, 3, 'the last edge changes nothing');
    await key('[', viewport, loupe);
    assert.equal(element('#loupe-heading').textContent, 'photo-2.jpg');
    assert.equal(viewport.children[0].src, '/preview/2');
    assert.equal(viewport.getAttribute('aria-label'), 'photo-2.jpg viewport');
    assert.equal(announced(), 'photo-2.jpg, 2 of 3');
    assert.equal(state.focusedId, 2);
    assert.equal(card(2).getAttribute('tabindex'), '0');
    await key('ArrowRight', viewport, loupe);
    assert.equal(element('#loupe-heading').textContent, 'photo-3.jpg', 'arrows step the frame view like brackets');
    await key('ArrowLeft', viewport, loupe);
    assert.equal(element('#loupe-heading').textContent, 'photo-2.jpg');
    await loupe.listeners.keydown({ key: 'ArrowRight', defaultPrevented: true, metaKey: false, ctrlKey: false, altKey: false, target: viewport, preventDefault() {}, stopPropagation() {} });
    assert.equal(element('#loupe-heading').textContent, 'photo-2.jpg', 'an arrow a tab list already used never steps');
    let stopped = 0;
    const viewportKey = () => viewport.listeners.keydown({ key: 'ArrowRight', metaKey: false, ctrlKey: false, altKey: false, target: viewport, preventDefault() {}, stopPropagation() { stopped += 1; } });
    viewportKey();
    assert.equal(stopped, 0, 'an image that fits lets the arrow reach the frame view');
    Object.assign(viewport, { scrollWidth: 2000, clientWidth: 500, scrollLeft: 0 });
    viewportKey();
    assert.deepEqual([stopped, viewport.scrollLeft], [1, 40], 'a full-size image still pans with the arrows');
    Object.assign(viewport, { scrollWidth: 0, clientWidth: 0 });
    await key('x', viewport, loupe);
    assert.deepEqual(decisionPosts.at(-1), { url: '/api/photos/2/decision', body: { decision: 'reject' } }, 'culling keys act on the frame shown');
    await key('Escape', viewport, loupe);
    assert.equal(loupe.hidden, true);
    assert.equal(focused, card(2), 'closing returns focus to the frame last shown');
    const compare = Object.assign(element('#compare'), { tagName: 'DIALOG', id: 'compare' });
    await key('c', card(2), sheetNode);
    await key('ArrowRight', card(2), sheetNode);
    await key('c', card(3), sheetNode);
    await element('#open-compare').listeners.click();
    assert.equal(compare.hidden, false);
    const before = prevented;
    await key(']', viewport, compare);
    await key('[', viewport, compare);
    assert.equal(state.focusedId, 3, 'brackets do nothing in compare');
    assert.equal(prevented, before);
    await key(']', card(3), sheetNode);
    assert.equal(prevented, before, 'brackets do nothing on the sheet');
    return;
  }
  if (scenario === 'about') {
    await load();
    state.status = { ...state.status, version: '0.3.0', raw_developer: { available: true, path: '/secret/bin/raw_developer' }, vision_analyzer: { available: false },
      tools: { exiftool: { available: true, version: '13.55', path: '/opt/homebrew/bin/exiftool' }, 'darktable-cli': { available: true, version: '5.6.2' } }, geonames: { dir: '/secret/geonames', places: 358424 }, map: { dir: '/secret/map', layers: 11 } };
    element('#app-version').listeners.click();
    assert.equal(element('#about').hidden, false);
    const rows = element('#about-tools').children;
    const pairs = []; for (let i = 0; i < rows.length; i += 2) pairs.push([rows[i].textContent, rows[i + 1].textContent, rows[i + 1].dataset.ok]);
    assert.deepEqual(pairs[0], ['Lumen', 'v0.3.0', 'true']);
    assert.ok(pairs.some(([name, text, ok]) => name === 'exiftool' && text === '13.55' && ok === 'true'), JSON.stringify(pairs));
    assert.ok(pairs.some(([name, text, ok]) => name === 'Vision analyzer' && text.startsWith('missing') && ok === 'false'));
    assert.ok(pairs.some(([name, text]) => name === 'GeoNames' && text.includes('358')));
    assert.ok(pairs.some(([name, text, ok]) => name === 'Map layers' && text === '11 of 11' && ok === 'true'));
    assert.ok(!JSON.stringify(pairs).includes('/secret') && !JSON.stringify(pairs).includes('/opt/'), 'never a path');
    element('#about').listeners.keydown({ key: 'Escape' });
    assert.equal(element('#about').hidden, true);
    return;
  }
  if (scenario === 'expand-search') {
    await load();
    const button = element('#expand-search');
    assert.equal(button.disabled, true, 'blank search fields leave nothing to expand');
    const text = element('#filter-text');
    text.value = 'seabirds';
    text.listeners.input();
    assert.equal(button.disabled, false);
    await button.listeners.click();
    await new Promise(setImmediate);
    assert.deepEqual(expandPosts, [{ query: 'seabirds' }]);
    assert.equal(text.value, 'seabirds | tern | gull');
    assert.equal(new URLSearchParams(location.search).get('text'), 'seabirds | tern | gull');
    assert.equal(lastGroupsUrl, '/api/groups?' + new URLSearchParams({ text: 'seabirds | tern | gull' }));
    assert.equal(element('#announcer').textContent, 'Expanded to 3 terms');
    assert.equal(element('#ai-status').textContent, 'Search expansion finished');
    assert.equal(button.disabled, false);
    state.status.omlx_roles.fast.loaded = false;
    updateWorkflow();
    assert.equal(button.disabled, true);
    assert.ok(element('#ai-availability').textContent.startsWith('Fast model Qwen3-VL-8B-Instruct-4bit is not loaded in oMLX.'));
    return;
  }
  if (scenario === 'find') {
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const reasons = () => tree(element('#inspection')).find(node => node.id === 'match-reasons');
    await load();
    await inspect(state.groups[0].photos[0]);
    assert.equal(reasons(), undefined, 'no match line without a find');
    groups[0].photos[0].matched = ['keyword: ice'];
    const find = element('#filter-text');
    find.tagName = 'INPUT';
    const flush = () => new Promise(setImmediate);
    const type = async (control, value) => { control.value = value; control.listeners.input(); await flush(); };
    const fire = async () => { const due = [...timeouts.values()]; timeouts.clear(); due.forEach(callback => callback()); await flush(); };  // never await: an apply may wait on a deferred reply
    await type(find, 'ice');
    assert.equal(lastGroupsUrl, '/api/groups', 'find is debounced');
    await fire();
    assert.equal(lastGroupsUrl, '/api/groups?text=ice');
    assert.equal(location.search, '?text=ice');
    assert.equal(find.value, 'ice', 'syncFilters keeps the text field in step with the URL');
    await inspect(state.groups[0].photos[0]);
    assert.equal(reasons().textContent, 'Matches: keyword: ice');
    const posts = decisionPosts.length;
    await element('#contact-sheet').listeners.keydown({ key: 'x', metaKey: false, ctrlKey: false, altKey: false, target: find, preventDefault() {} });
    assert.equal(decisionPosts.length, posts, 'typing in find never culls');
    await type(element('#filter-text'), 'krill');
    assert.equal(find.value, 'krill');
    await fire();
    assert.equal(lastGroupsUrl, '/api/groups?text=krill');

    // Responses land while the photographer keeps typing.
    deferGroups = true;
    find.focus();
    await type(find, 'ab');
    await fire();
    assert.equal(pendingGroups.length, 1);
    await type(find, 'abc');  // its apply is still pending when the "ab" reply lands
    pendingGroups.shift()();
    await flush();
    assert.deepEqual([find.value, element('#filter-text').value], ['abc', 'abc'], 'a reply never rewrites either field while an apply is pending');
    await fire();
    assert.equal(lastGroupsUrl, '/api/groups?text=abc', 'the later keystroke reaches the query');
    pendingGroups.shift()();
    await flush();
    assert.deepEqual([find.value, element('#filter-text').value], ['abc', 'abc']);
    await type(find, 'motion ');
    await fire();
    pendingGroups.shift()();
    await flush();
    assert.deepEqual([find.value, element('#filter-text').value], ['motion ', 'motion '], 'a trailing space survives the reload');

    // Reset drops a pending find apply.
    await type(find, 'zodiac');
    element('#reset-filters').focus();
    const loads = groupLoads;
    element('#reset-filters').listeners.click();
    await flush();
    pendingGroups.shift()();
    await flush();
    await fire();
    assert.equal(groupLoads, loads + 1, 'only the reset fetches');
    assert.equal(lastGroupsUrl, '/api/groups');
    assert.deepEqual([find.value, element('#filter-text').value], ['', '']);
    deferGroups = false;
    return;
  }
  if (scenario === 'filter-live') {
    await load();
    const loads = groupLoads;
    element('#filter-rating').value = '3';
    await element('#filter-rating').listeners.change();
    assert.equal(groupLoads, loads + 1, 'a filter applies as soon as it changes');
    assert.equal(lastGroupsUrl, '/api/groups?min_rating=3');
    assert.equal(element('#photo-count').textContent, '2 of 2 frames', 'a narrowed sheet counts against the library');
    await pickStatus('keepers').listeners.change();
    assert.equal(lastGroupsUrl, '/api/groups?min_rating=3&keepers_only=1');
    for (const control of ['#filter-from', '#filter-to', '#filter-camera', '#filter-tagged', '#status-all', '#status-flag', '#status-none', '#status-reject']) {
      assert.equal(typeof element(control).listeners.change, 'function', control + ' applies on change');
    }
    location.search = '?decision=flag&camera=ILCE-7M4%3A1';
    await load();
    assert.deepEqual(['all', 'keepers', 'flag', 'none', 'reject'].map(value => element('#status-' + value).checked), [false, false, true, false, false], 'a reload restores the status from the URL');
    assert.equal(filterQuery(), 'camera=ILCE-7M4%3A1&decision=flag');
    await element('#reset-filters').listeners.click();
    assert.equal(lastGroupsUrl, '/api/groups');
    assert.deepEqual([element('#filter-rating').value, element('#status-all').checked, element('#status-flag').checked], ['0', true, false]);
    assert.equal(element('#photo-count').textContent, '2 frames');
    return;
  }
  if (scenario === 'filters') {
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const range = (start, count) => Array.from({ length: count }, (_, index) => start + index);
    const burst = (id, day, ids) => ({ ...group(id, ids), started_at: day && day + 'T08:00:00+00:00' });
    groups = [burst(1, '2026-10-21', range(1, 150)), burst(2, '2026-10-21', range(151, 100)), burst(3, '2026-10-22', range(251, 140)), burst(4, null, range(391, 10))];
    groups[0].photos[1].decision = 'flag';
    groups[2].photos[0].decision = 'reject';
    groups[2].rejected_count = 1;
    await load();
    assert.equal(lastGroupsUrl, '/api/groups');
    const days = () => element('#batch-list').children;
    assert.deepEqual(days().map(day => [day.tagName, day.open, day.children[0].tagName]), [['DETAILS', true, 'SUMMARY'], ['DETAILS', false, 'SUMMARY'], ['DETAILS', false, 'SUMMARY']], 'without a selection only the first day is expanded');
    assert.deepEqual(days().map(day => day.children[0].textContent), ['2026-10-21 · 250 frames · 3 keepers', '2026-10-22 · 140 frames · 0 keepers', 'Undated · 10 frames · 1 keeper']);
    assert.deepEqual(days().map(day => day.children.slice(1).map(item => item.className)), [['batch-row', 'batch-row'], ['batch-row'], ['batch-row']]);
    const cards = () => document.querySelectorAll('.frame');
    const more = element('#show-more');
    assert.equal(cards().length, 200);
    assert.ok(cards().every(card => card.children[0].loading === 'lazy'));
    assert.equal(more.hidden, false);
    assert.equal(more.textContent, 'Show 200 more · 200 remaining');
    assert.deepEqual(element('#filter-camera').children.map(option => option.value), ['', 'ILCE-7M4:1', 'ILCE-7RV:2']);
    assert.equal(element('#keeper-count').textContent, '4 keepers');
    keeperOverride = 4;

    element('#filter-from').value = '2026-10-21';
    element('#filter-to').value = '2026-10-22';
    element('#filter-camera').value = 'ILCE-7M4:1';
    pickStatus('flag');
    element('#filter-rating').value = '2';
    element('#filter-tagged').checked = true;
    element('#filter-export-failed').checked = true;
    element('#filter-text').value = ' red fox ';
    groups = groups.slice(0, 3);
    await element('#filter-form').listeners.submit({ preventDefault() {} });
    const query = 'date_from=2026-10-21&date_to=2026-10-22&camera=ILCE-7M4%3A1&min_rating=2&tagged_only=1&export_failed_only=1&text=red+fox&decision=flag';
    assert.equal(location.search, '?' + query);
    assert.equal(lastGroupsUrl, '/api/groups?' + query);
    assert.equal(element('#announcer').textContent, 'Showing 200 of 390 frames');
    assert.equal(element('#keeper-count').textContent, '4 keepers', 'export counts library-wide keepers, not the filtered view');
    assert.equal(more.textContent, 'Show 190 more · 190 remaining');
    assert.equal(cards().length, 200);
    assert.deepEqual(cards().map(card => card.getAttribute('tabindex')).filter(value => value === '0'), ['0'], 'one frame in the tab order');
    await more.listeners.click();
    assert.equal(cards().length, 390);
    assert.equal(more.hidden, true);
    assert.equal(element('#announcer').textContent, 'Showing 390 of 390 frames');
    assert.equal(focused, cards()[200], 'focus moves to the first revealed frame');
    assert.equal(state.focusedId, cards()[200].dataset.id);
    assert.deepEqual(cards().map(card => card.getAttribute('tabindex')).filter(value => value === '0'), ['0']);
    const loadsBefore = groupLoads;
    await document.querySelectorAll('.batch-button')[0].listeners.click();
    assert.equal(cards().length, 390, 'choosing a burst keeps the revealed pages');

    for (const name of ['#filter-from', '#filter-to', '#filter-camera', '#filter-rating', '#filter-text']) element(name).value = '';
    pickStatus('all');
    element('#filter-tagged').checked = false;
    await load();
    assert.equal(groupLoads, loadsBefore + 1);
    assert.equal(lastGroupsUrl, '/api/groups?' + query, 'a reload keeps the filters from the URL');
    assert.deepEqual(['#filter-from', '#filter-to', '#filter-camera', '#filter-rating', '#filter-text'].map(name => element(name).value),
      ['2026-10-21', '2026-10-22', 'ILCE-7M4:1', '2', 'red fox']);
    assert.deepEqual([element('#status-flag').checked, element('#status-keepers').checked, element('#filter-tagged').checked], [true, false, true]);

    element('#filter-to').value = '2026-10-01';
    groupsError = 'invalid filter: date_to';
    await element('#filter-form').listeners.submit({ preventDefault() {} });
    assert.equal(element('#announcer').textContent, 'invalid filter: date_to');
    assert.ok(lastGroupsUrl.includes('date_to=2026-10-01'));
    assert.equal(location.search, '?' + query, 'a rejected filter is not left in the URL');
    assert.equal(element('#filter-to').value, '2026-10-01', 'the form keeps what was typed');
    await load();
    assert.equal(lastGroupsUrl, '/api/groups?' + query, 'later loads still work');
    keeperOverride = null;

    groups = [burst(9, '2026-10-21', range(1, 3))];
    await element('#reset-filters').listeners.click();
    assert.equal(location.search, '');
    assert.equal(lastGroupsUrl, '/api/groups');
    assert.deepEqual(['#filter-from', '#filter-camera', '#filter-rating', '#filter-text'].map(name => element(name).value), ['', '', '0', '']);
    assert.deepEqual([element('#status-all').checked, element('#status-flag').checked], [true, false]);
    assert.equal(more.hidden, true);
    assert.equal(element('#announcer').textContent, 'Showing 3 of 3 frames');
    groups = [];
    element('#filter-text').value = 'zebra';
    await element('#filter-form').listeners.submit({ preventDefault() {} });
    assert.ok(tree(element('#contact-sheet')).some(node => node.textContent === 'No frames match these filters.'));
    return;
  }
  if (scenario === 'refine') {
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const scopeSelect = element('#refine-scope');
    scopeSelect.value = 'group';
    darktableReady = false;
    await load();
    assert.equal(element('#refine-previews').disabled, true);
    assert.equal(element('#refine-availability').textContent, 'darktable-cli is unavailable. Install darktable or add it to PATH, restart Lumen, then reload this page.');
    darktableReady = true;
    await load();
    assert.equal(element('#refine-availability').textContent, '');
    assert.equal(element('#refine-previews').disabled, true, 'the selected-burst scope needs a selected burst');
    assert.ok(!tree(card(1)).some(node => node.textContent === 'Refined'));
    await inspect(state.groups[0].photos[1]);
    assert.equal(element('#refine-previews').disabled, false);
    assert.deepEqual(refinePayload(), { scope: 'group', group_id: 1 });
    scopeSelect.value = 'all';
    assert.deepEqual(refinePayload(), { scope: 'all' });
    scopeSelect.value = 'filtered';
    history.replaceState(null, '', '?min_rating=2&camera=ILCE-7M4%3A1');
    await element('#refine-previews').listeners.click();
    assert.deepEqual(refinePosts, [{ scope: 'filtered', min_rating: '2', camera: 'ILCE-7M4:1' }]);
    assert.equal(state.job.kind, 'refine_previews');
    assert.equal(element('#refine-previews').disabled, true, 'one heavy job at a time');
    assert.equal(element('#job-strip').hidden, false);
    assert.ok(element('#announcer').textContent.startsWith('Refine previews'));
    await settle();
    assert.equal(state.job.status, 'succeeded');
    assert.equal(element('#job-status').textContent, 'Refine previews finished. 2 refined, 0 skipped, 0 failed.');
    assert.ok(tree(card(1)).some(node => node.textContent === 'Refined' && node.className === 'refined'));
    assert.ok(card(2).getAttribute('aria-label').includes('refined'));
    assert.ok(card(1).children[0].src.endsWith('-refined'));
    darktableReady = false;  // the server's own check still answers when the page's status is stale
    refineError = 'darktable-cli is unavailable';
    scopeSelect.value = 'all';
    await element('#refine-previews').listeners.click();
    assert.equal(element('#refine-status').textContent, 'Refine previews could not start: darktable-cli is unavailable.');
    assert.equal(element('#announcer').textContent, element('#refine-status').textContent);
    await load();  // still no darktable: export goes on without it, only a profile needs it
    assert.equal(element('#export-availability').textContent, 'darktable is not installed. Raws and camera JPEGs export without it; a darktable profile, or a HEIC, PNG or TIFF photo, needs it.');
    assert.equal(element('#browse-xmp').disabled, true, 'a profile needs darktable');
    await inspect(state.groups[0].photos[0]);
    assert.equal(element('#loupe-export').disabled, false);
    assert.equal(element('#export-jpegs').disabled, false, 'the current frame exports');
    return;
  }
  if (scenario === 'all-rejected') {
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const rejected = id => ({ ...photo(id), decision: 'reject' });
    const NO_KEEPER = 'No keeper in this burst: every frame is rejected.';
    groups = [{ id: 1, automatic_pick_id: 1, frame_count: 2, rejected_count: 2, photos: [] }, group(2, [3])];
    await load();
    const batches = () => document.querySelectorAll('.batch-button');
    assert.equal(batches().length, 2, 'an all-rejected burst keeps its rail entry while hidden');
    assert.equal(batches()[0].textContent, 'Burst 1 · 2 frames · ' + NO_KEEPER);
    assert.equal(element('#keeper-count').textContent, '1 keeper');
    assert.equal(element('#workspace-cleanup-count').textContent, '2 batches · 3 frames');
    await batches()[0].listeners.click();
    assert.equal(state.selectedGroupId, 1);
    assert.equal(element('#group-cleanup-count').textContent, 'Burst 1 · 2 frames', 'removal counts the hidden rejected frames');
    assert.equal(element('#remove-group').disabled, false);
    assert.equal(element('#inspection').textContent, NO_KEEPER);
    groups = [{ id: 1, automatic_pick_id: 1, frame_count: 2, rejected_count: 2, photos: [rejected(1), rejected(2)] }, group(2, [3])];
    await pickStatus('reject').listeners.change();
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const texts = id => tree(card(id)).map(node => node.textContent);
    assert.ok(texts(1).includes('Rejected'));
    assert.ok(!texts(1).includes('Best'), 'a rejected pick never shows the Best badge');
    assert.ok(!card(1).getAttribute('aria-label').includes('best in group'));
    await inspect(state.groups[0].photos[0]);
    assert.ok(tree(element('#inspection')).some(node => node.textContent === NO_KEEPER));
    const choose = tree(element('#inspection')).find(node => node.textContent === 'Choose as best');
    assert.ok(choose, 'a rejected best frame can still be chosen as best');
    groups = [{ id: 1, automatic_pick_id: 1, frame_count: 2, rejected_count: 1, photos: [photo(1), rejected(2)] }, group(2, [3])];
    await choose.listeners.click();
    assert.deepEqual(picks, ['/api/photos/1/pick']);
    assert.ok(texts(1).includes('Best') && !texts(1).includes('Rejected'));
    assert.equal(batches()[0].textContent, 'Burst 1 · 2 frames');
    assert.equal(element('#keeper-count').textContent, '2 keepers');
    return;
  }
  if (scenario === 'ingest') {
    await load();
    element('#add-tab').listeners.click();
    element('#add-source-ingest').checked = true; element('#add-source-import').checked = false;
    element('#add-source-ingest').listeners.change();
    assert.equal(element('#ingest-panel').hidden, false, 'the ingest radio shows its section');
    assert.equal(element('#import-panel').hidden, true);
    assert.equal(stored['lumen-add-source'], 'ingest', 'the source is remembered');
    assert.equal(element('#start-ingest').disabled, true, 'a card and a primary destination are required');
    await element('#browse-ingest-card').listeners.click();
    assert.equal(element('#ingest-card-path').textContent, '/Volumes/CARD');
    assert.equal(element('#start-ingest').disabled, true);
    await element('#browse-ingest-primary').listeners.click();
    assert.equal(element('#start-ingest').disabled, false);
    await element('#browse-ingest-mirror').listeners.click();
    assert.equal(element('#ingest-mirror-path').textContent, '/Volumes/Mirror');
    await element('#start-ingest').listeners.click();
    assert.deepEqual(ingestPosts, [{ card: '/Volumes/CARD', primary: '/Volumes/Primary', mirror: '/Volumes/Mirror' }]);
    assert.ok(element('#announcer').textContent.includes('Ingest'), 'the start is announced');
    assert.equal(element('#start-ingest').disabled, true, 'one ingest at a time');
    assert.equal(element('#browse-ingest-card').disabled, true);
    assert.equal(activeTimers, 1);
    assert.equal(element('#ingest-verdict').textContent, '', 'no verdict while the copy runs');
    await tick();
    assert.ok(element('#ingest-counts').textContent.includes('1 copied'));
    await settle();
    assert.equal(activeTimers, 0);
    assert.equal(state.job.status, 'succeeded');
    assert.ok(element('#ingest-counts').textContent.includes('3 copied'));
    assert.ok(element('#ingest-counts').textContent.includes('1 already present'));
    assert.ok(element('#ingest-counts').textContent.includes('4 of 4 files verified'));
    assert.ok(element('#ingest-counts').textContent.includes('2 hidden entries skipped'));
    assert.equal(element('#ingest-manifest').textContent, '/managed/outputs/ingest/11/manifest.json');
    assert.ok(element('#ingest-snapshot').textContent.includes('20261022T120000Z.sqlite3'));
    assert.equal(element('#ingest-verdict').textContent, 'Every file verified on every destination.');
    assert.ok(element('#announcer').textContent.includes('Every file verified on every destination.'));
    assert.equal(element('#start-ingest').disabled, false);
    ingestPolls = 0;
    ingestOutcome = { copied: 2, verified: 2, failed: 1, unreadable: 1, card_verified_everywhere: false };
    await element('#reset-ingest-mirror').listeners.click();
    assert.equal(element('#ingest-mirror-path').textContent, 'No mirror');
    await element('#start-ingest').listeners.click();
    assert.deepEqual(ingestPosts[1], { card: '/Volumes/CARD', primary: '/Volumes/Primary', mirror: null });
    await settle();
    assert.equal(element('#ingest-verdict').textContent, 'Do not format the card: 3 files were not verified.');
    assert.ok(element('#ingest-counts').textContent.includes('1 entry on the card could not be read'));
    assert.ok(element('#announcer').textContent.includes('Do not format the card'));
    return;
  }
  const pathsText = () => element('#astro-paths').children.map(child => child.textContent).join(' ');
  if (scenario === 'astro-triage') {
    await load();
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const cue = tree(element('#contact-sheet')).find(node => node.className === 'astro-cue');
    assert.equal(cue?.textContent, 'Looks like astro', 'the cue is text in the burst header');
    assert.equal(element('#add-tab').getAttribute('aria-selected'), 'true', 'the cue never switches the tab');
    await inspect(state.groups[0].photos[0]);
    await new Promise(setImmediate);
    assert.equal(element('#add-tab').getAttribute('aria-selected'), 'true', 'selecting an astro-looking burst keeps the tab');
    assert.deepEqual(triageRequests, ['/api/groups/1/triage']);
    const lights = document.querySelectorAll('#astro-lights input');
    const triageTexts = element('#astro-lights').children.map(label => label.children[3].textContent);
    assert.deepEqual(element('#astro-lights').children.map(label => [label.children[1].tagName, label.children[1].src, label.dataset.flagged]), [['IMG', '/thumb/1', 'false'], ['IMG', '/thumb/2', 'true'], ['IMG', '/thumb/3', 'false']], 'a thumbnail beside each box; flagged also as text below');
    assert.deepEqual(triageTexts, ['night sky 91%', 'cloud 91% · cloud band · flagged', 'night sky 91%']);
    assert.equal(element('#exclude-flagged').textContent, 'Leave out flagged (1)');
    assert.equal(element('#exclude-flagged').disabled, false);
    assert.equal(element('#triage-astro').disabled, false, 'fast model ready');
    element('#exclude-flagged').listeners.click();
    assert.equal(element('#exclude-confirm').hidden, false);
    assert.ok(element('#exclude-confirm-text').textContent.startsWith('Uncheck 1 flagged light? Flagged means cloud, not sky, trailing, or a cloud band.'));
    assert.ok(lights.every(input => input.checked), 'opening the confirmation changes nothing');
    element('#exclude-confirm').hidden = true;  // Cancel: the form closes the dialog; no listener runs
    assert.ok(lights.every(input => input.checked), 'cancel leaves every light checked');
    element('#exclude-flagged').listeners.click();
    element('#exclude-confirm-yes').listeners.click();
    assert.deepEqual(lights.map(input => input.checked), [true, false, true]);
    assert.deepEqual(astroLights().excluded, [2]);
    assert.equal(element('#announcer').textContent, '1 light excluded');
    assert.equal(element('#exclude-flagged').textContent, 'Leave out flagged (0)');
    assert.equal(element('#add-tab').getAttribute('aria-selected'), 'true');
    return;
  }
  if (scenario === 'resume') {
    assert.equal(state.selectedId, 2, 'a reload re-selects the last inspected frame');
    assert.ok(state.shown >= 250, 'the page grows to include the remembered frame');
    const card = document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === 2);
    assert.equal(card.getAttribute('aria-pressed'), 'true');
    assert.equal(card.getAttribute('tabindex'), '0');
    assert.deepEqual(photoDetailRequests, ['/api/photos/2']);
    state.selectedId = null;  // as selectGroup does; a later load (filter, job, cleanup) must not resume again
    await load();
    assert.equal(state.selectedId, null, 'only the first load of a page resumes');
    assert.deepEqual(photoDetailRequests, ['/api/photos/2']);
    await inspect(state.groups[1].photos[1]);
    assert.equal(stored['lumen-selected'], '3', 'inspecting remembers the frame');
    return;
  }
  if (scenario === 'resume-gone') {
    assert.equal(state.selectedId, null);
    assert.equal(stored['lumen-selected'], undefined, 'a frame that is gone is forgotten');
    assert.deepEqual(photoDetailRequests, []);
    return;
  }
  if (scenario === 'astro-resume-done') {
    await load();
    assert.equal(state.astro.job, null, 'a finished stack is shown by its sequence, never from memory');
    return;
  }
  if (scenario === 'astro-resume') {
    await load();
    assert.equal(state.astro.job.status, 'running', 'a remembered job is refetched on load');
    assert.equal(activeTimers, 1, 'a remembered running job resumes polling');
    await settle();
    assert.equal(activeTimers, 0);
    assert.equal(state.astro.job.status, 'succeeded');
    return;
  }
  if (scenario === 'astro-rail') {
    await load();
    const workspace = element('.workspace');
    assert.notEqual(workspace.dataset.rail, 'hidden');
    element('#astro-tab').listeners.click();
    assert.equal(workspace.dataset.rail, 'hidden', 'Astro hides the rail');
    assert.equal(element('#rail-show-batches').getAttribute('aria-expanded'), 'false');
    assert.equal(stored['lumen-rail-hidden'], undefined, 'the saved choice is untouched');
    state.astro.job = jobPayload('running', 0.1);
    element('#rail-show-batches').listeners.click();
    assert.equal(workspace.dataset.rail, 'shown', 'the amber Batches button reopens it on Astro');
    assert.equal(stored['lumen-rail-hidden'], undefined);
    element('#review-tab').listeners.click();
    assert.equal(workspace.dataset.rail, 'shown', 'leaving Astro puts the rail back as it was');
    assert.equal(stored['lumen-rail-hidden'], undefined);
    element('#astro-tab').listeners.click();
    element('#rail-show-batches').listeners.click();
    element('#rail-toggle').listeners.click();
    assert.equal(stored['lumen-rail-hidden'], undefined, 'hiding it by hand on Astro is not remembered either');
    element('#review-tab').listeners.click();
    assert.equal(workspace.dataset.rail, 'shown');
    element('#rail-toggle').listeners.click();
    assert.equal(stored['lumen-rail-hidden'], '1', 'outside Astro the toggle is remembered as before');
    element('#astro-tab').listeners.click();
    element('#rail-show-batches').listeners.click();
    element('#review-tab').listeners.click();
    assert.equal(workspace.dataset.rail, 'hidden', 'a rail hidden before Astro stays hidden after');
    assert.equal(stored['lumen-rail-hidden'], '1');
    return;
  }
  if (scenario === 'astro-sequence') {
    await load();
    await inspect(state.groups[0].photos[0]);
    element('#astro-tab').listeners.click();
    for (let i = 0; i < 3; i++) await new Promise(setImmediate);
    const select = element('#astro-sequence');
    assert.deepEqual(select.children.map(option => option.value), ['', '2', '1']);
    assert.equal(select.value, '1');
    assert.ok(select.children[2].textContent.endsWith(' · 3 lights · stacked'), select.children[2].textContent);
    for (let i = 0; i < 3; i++) await new Promise(setImmediate);  // the first lights' EXIF
    assert.equal(element('#astro-sequence-facts').textContent, '3 lights · 5 s · f/4 · ISO 3200 · 28 mm', 'ISO, aperture and focal length come from the first light');
    assert.equal(element('#astro-group-count').textContent, 'Burst 1', 'the count is said once, in the facts line');
    assert.equal(element('#astro-add-previous').hidden, true);
    const next = element('#astro-add-next');
    assert.equal(next.hidden, false);
    assert.match(next.textContent, /^Add the next burst · 2 frames · .+ – .+ · ISO differs$/);
    assert.deepEqual(exifRequests, ['/api/photos/1/exif', '/api/photos/4/exif'], "each sequence's first light, once");
    assert.equal(state.astro.job?.job_id, 7, "the sequence's stack fills the result column");
    assert.equal(element('#astro-stack').hidden, false);
    assert.equal(element('#astro-tiff-size').textContent, 'TIFF 212 MB');
    assert.equal(element('#astro-job-brightness').disabled, false);
    element('#remove-astro-tiff').listeners.click();
    assert.equal(element('#astro-tiff-confirm').hidden, false);
    assert.equal(element('#astro-tiff-confirm-text').textContent, "Remove the 212 MB TIFF? Changing this stack's brightness will then need a new stack.");
    assert.deepEqual(tiffPosts, [], 'asking removes nothing');
    await element('#astro-tiff-confirm-yes').listeners.click();
    assert.deepEqual(tiffPosts, [{}]);
    assert.equal(element('#astro-tiff-size').textContent, 'TIFF removed');
    assert.equal(element('#remove-astro-tiff').disabled, true);
    const brightness = element('#astro-job-brightness');
    assert.equal(brightness.disabled, true);
    assert.equal(brightness.title, 'The TIFF was removed; stack again to change brightness.');
    assert.equal(element('#astro-brightness-note').hidden, false);
    assert.equal(element('#announcer').textContent, 'TIFF removed');
    select.value = '2';
    await select.listeners.change();
    assert.equal(state.selectedGroupId, 2, 'choosing a sequence selects its burst');
    assert.equal(state.focusedId, 4, "Review's keyboard focus follows the chosen sequence, so Review opens on it");
    assert.equal(element('#stack-astro').textContent, 'Stack 2 lights');
    assert.equal(state.astro.job, null, 'a sequence with no stack empties the result column');
    assert.equal(element('#astro-stack').hidden, true);
    assert.equal(element('#astro-add-next').hidden, true);
    assert.match(element('#astro-add-previous').textContent, /^Add the previous burst · 3 frames · /);
    select.value = '1';
    await select.listeners.change();
    assert.equal(state.astro.job?.job_id, 7);
    await inspect(state.groups[1].photos[0]);  // a burst chosen outside the list: the rail, or Review
    assert.equal(element('#astro-stack').hidden, true, "the other burst's stack leaves at once");
    for (let i = 0; i < 3; i++) await new Promise(setImmediate);
    assert.equal(state.astro.job, null);
    assert.equal(element('#astro-result-empty').textContent, 'No stack for this sequence yet. Tick its lights on the left and press Stack; the result shows here.');
    select.value = '1';
    await select.listeners.change();
    assert.equal(state.astro.job?.job_id, 7);
    assert.deepEqual(exifRequests, ['/api/photos/1/exif', '/api/photos/4/exif'], 'redraws read the cache');
    await next.listeners.click();
    assert.deepEqual(mergePosts, [{ group_ids: [1, 2] }]);
    assert.equal(state.selectedGroupId, 1, 'the merged burst stays selected');
    assert.equal(state.focusedId, 1, 'focus stays with the merged burst');
    assert.equal(select.value, '1');
    assert.equal(sequenceGets.at(-1), '/api/astro/sequences?group_id=1');
    assert.equal(next.hidden, true);
    assert.equal(element('#stack-astro').textContent, 'Stack 5 lights');
    assert.equal(element('#announcer').textContent, '2 lights added to the sequence');
    return;
  }
  if (scenario.startsWith('astro')) {
    await load();
    assert.equal(element('#astro-group-count').textContent, 'No batch selected');
    await inspect(state.groups[0].photos[0]);
    element('#astro-tab').listeners.click();
    await new Promise(setImmediate);  // the sequence list
    assert.deepEqual(sequenceGets, ['/api/astro/sequences?group_id=1']);
    const select = element('#astro-sequence');
    assert.equal(select.value, '1', 'the burst selected in Review is the sequence');
    assert.equal(element('#astro-group-count').textContent, 'Burst 1');
    const lights = document.querySelectorAll('#astro-lights input');
    assert.equal(lights.length, 3);
    assert.ok(lights.every(input => input.checked), 'every light starts included');
    const stack = element('#stack-astro');
    assert.equal(stack.textContent, 'Stack 3 lights');
    assert.equal(stack.disabled, false, 'pressing Stack is the confirmation; there is no tick');
    lights[1].checked = false; lights[1].listeners.change();
    lights[2].checked = false; lights[2].listeners.change();
    assert.equal(stack.textContent, 'Stack 1 light');
    assert.equal(stack.disabled, true, 'fewer than two lights cannot be stacked');
    lights[1].checked = true; lights[1].listeners.change();
    await element('#browse-astro-darks').listeners.click();
    assert.equal(element('#astro-darks-path').textContent, '/cal/darks');
    const recipe = scenario === 'astro-recipe' ? 'untracked' : 'tracked';
    recipes.forEach(input => { input.checked = input.value === recipe; });
    const [whiteBalance, foreground] = [element('#astro-white-balance'), element('#astro-foreground')];
    if (scenario === 'astro-recipe') {
      whiteBalance.checked = false; whiteBalance.listeners.change();
      foreground.checked = true; foreground.listeners.change();
      assert.deepEqual([stored['lumen-astro-white-balance'], stored['lumen-astro-foreground']], ['0', '1']);
      element('#astro-brightness').value = 'brighter'; element('#astro-brightness').listeners.change();
      assert.equal(stored['lumen-astro-brightness'], 'brighter');
    } else { whiteBalance.checked = true; foreground.checked = false; }  // the markup's defaults; this stub has no HTML
    assert.equal(element('#astro-brightness').value, scenario === 'astro-recipe' ? 'brighter' : 'normal', 'a first visit stacks at normal');
    const options = scenario === 'astro-recipe' ? { white_balance: false, foreground: true, brightness: 'brighter' } : { white_balance: true, foreground: false, brightness: 'normal' };
    await stack.listeners.click();
    assert.deepEqual(astroPosts, [{ group_id: 1, confirmed: true, excluded_photo_ids: [3], recipe, ...options, darks: '/cal/darks', flats: null, biases: null }]);
    assert.equal(runs, 1, 'Stack prepares and runs in one press');
    assert.equal(element('#astro-calibration-summary').textContent, 'darks');
    assert.ok(element('#astro-summary').textContent.endsWith(scenario === 'astro-recipe' ? 'Recipe: untracked · Sharp foreground · Brightness: brighter' : 'Recipe: tracked · Camera white balance · Brightness: normal'));
    assert.ok(recipes.every(input => input.disabled), 'a prepared job locks the recipe');
    assert.ok(whiteBalance.disabled && foreground.disabled && element('#astro-brightness').disabled, 'a prepared job locks the options');
    assert.ok(element('#astro-warnings').children[0].textContent.startsWith('Warning: No flat frames'));
    assert.ok(element('#astro-summary').textContent.includes('2 lights'));
    assert.ok(pathsText().includes('/managed/outputs/astro/7/manifest.json'));
    assert.equal(stack.disabled, true, 'one managed job at a time');
    assert.equal(element('#cancel-astro').disabled, false);
    assert.equal(lights[0].disabled, true, 'a queued job locks the light selection');
    assert.equal(select.disabled, true, 'and the sequence');
    assert.equal(element('#browse-astro-darks').disabled, true);
    assert.ok(element('#astro-status').textContent.includes('Cancel stack'));
    if (scenario === 'astro-debrief') assert.equal(element('#astro-debrief').hidden, true, 'a queued job shows no debrief');
    if (scenario === 'astro-open') assert.equal(element('#open-astro').disabled, true, 'a queued job has no stack to open');
    assert.equal(state.astro.job.status, 'queued', 'the server answers run with the still-queued row');
    assert.equal(activeTimers, 1, 'polling starts as soon as run is accepted');
    await tick();
    assert.equal(state.astro.job.status, 'running');
    assert.ok(element('#astro-progress').value >= 10);
    assert.ok(element('#announcer').textContent.includes('running'));
    if (scenario === 'astro-cancel') {
      await tick();
      assert.equal(activeTimers, 1, 'a running job keeps polling');
      await element('#cancel-astro').listeners.click();
      assert.equal(cancels, 1);
      assert.equal(activeTimers, 0, 'cancellation stops polling');
      assert.equal(state.astro.job.status, 'cancelled');
      assert.ok(element('#announcer').textContent.includes('cancelled'));
      assert.ok(pathsText().includes('siril.log'), 'logs stay reachable after cancel');
    } else {
      await settle();
      assert.equal(activeTimers, 0, 'polling stops on a terminal state');
      assert.ok(polls >= 3, 'the job was polled while running');
      assert.equal(state.astro.job.status, scenario === 'astro-fail' ? 'failed' : 'succeeded');
      statusWrites.forEach((text, index) => assert.notEqual(text, statusWrites[index - 1], 'the live region must not be rewritten with identical text'));
      assert.ok(pathsText().includes('/managed/outputs/astro/7/manifest.json'));
      assert.ok(pathsText().includes('/managed/outputs/astro/7/siril.log'));
      assert.ok(element('#astro-log').textContent.includes('Running command: register'));
      if (scenario === 'astro-fail') {
        assert.ok(element('#astro-status').textContent.includes('exit code 3'));
        assert.ok(element('#announcer').textContent.includes('failed'));
        assert.equal(element('#reveal-astro').disabled, false, 'failed jobs keep their folder reachable');
      } else {
        assert.ok(pathsText().includes('/managed/outputs/astro/7/result.tif'));
        assert.ok(pathsText().includes('/managed/outputs/astro/7/preview.jpg'));
        assert.equal(element('#reveal-astro').textContent, 'Show result in Finder');
        assert.ok(element('#announcer').textContent.includes('finished'));
        assert.equal(element('#astro-progress').value, 100);
        await element('#reveal-astro').listeners.click();
        assert.ok(element('#astro-status').textContent.includes('/managed/outputs/astro/7'));
        if (scenario === 'astro-open') {
          const open = element('#open-astro');
          assert.equal(open.disabled, false, 'a finished stack with a JPEG can be opened');
          await open.listeners.click();
          assert.deepEqual(cataloguePosts, [{}]);
          assert.equal(lastGroupsUrl, '/api/groups?' + new URLSearchParams({ ids: '2', show_rejected: '1' }));
          assert.equal(element('#review-tab').getAttribute('aria-selected'), 'true');
          assert.equal(state.focusedId, 2);
          assert.equal(Number(document.activeElement?.dataset?.id), 2, 'focus lands on the stack frame');
          assert.equal(element('#announcer').textContent, 'Stack opened in Review');
          const brightness = element('#astro-job-brightness');
          assert.equal(brightness.value, '', 'a job with no recorded brightness shows As stacked');
          assert.equal(brightness.disabled, false, 'a finished stack can be stretched again');
          brightness.value = 'darker';
          await brightness.listeners.change();
          assert.deepEqual(brightnessPosts, [{ brightness: 'darker' }]);
          assert.equal(brightness.value, 'darker');
          assert.ok(element('#astro-stack-image').src.startsWith('/astro/7/preview?v='), 'the new JPEG is fetched past the cache');
          assert.ok(statusWrites.includes('Stretching the stack again…'));
          assert.equal(element('#announcer').textContent, 'Stack brightness changed');
        }
        if (scenario === 'astro-debrief') {
          const texts = selector => element(selector).children.map(child => child.textContent);
          assert.equal(stored['lumen-astro-job'], '7', 'a finished stack is remembered for the next visit');
          assert.deepEqual(debriefGets, ['dark_site'], 'the debrief is fetched once when the job ends, for the default place');
          assert.equal(element('#astro-debrief').hidden, false);
          assert.deepEqual(texts('#astro-happened'), ['Frame 1 (a.ARW) trailed: dark_site.']);
          assert.deepEqual(texts('#astro-try-now'), ['Exclude frame 1 and prepare again.']);
          assert.equal(element('#astro-next-settings').textContent, '5 s · f/4 · ISO 6400 · 25 lights');
          assert.deepEqual(texts('#astro-next-reasons'), ['Reason for dark_site.']);
          const place = element('#astro-place');
          place.value = 'ship';
          await place.listeners.change();
          assert.deepEqual(debriefGets, ['dark_site', 'ship']);
          assert.equal(stored['lumen-astro-place'], 'ship');
          assert.equal(element('#astro-next-settings').textContent, '1 s · f/2 · ISO 12800 · 40 lights');
          holdUrls.add('/api/astro/jobs/7/debrief?place=city');  // a slow answer for a place already left
          place.value = 'city';
          const slow = place.listeners.change();
          await new Promise(setImmediate);
          place.value = 'ship';
          await place.listeners.change();
          heldReplies.shift()();
          await slow;
          assert.deepEqual(texts('#astro-happened'), ['Frame 1 (a.ARW) trailed: ship.'], 'a late answer for another place is ignored');
          assert.equal(element('#astro-next-settings').textContent, '1 s · f/2 · ISO 12800 · 40 lights');
          const review = element('#review-astro');
          state.status.omlx_roles.review.loaded = false;
          updateWorkflow();
          assert.equal(review.disabled, true, 'no review model, no look');
          state.status.omlx_roles.review.loaded = true;
          updateWorkflow();
          assert.equal(review.disabled, false);
          await review.listeners.click();
          assert.deepEqual(reviewPosts, [{ place: 'ship' }]);
          assert.deepEqual(texts('#astro-review-notes'), ['Thin cloud low on the left.', 'The horizon tilts.']);
          assert.equal(element('#astro-review-task').textContent, 'Stack review ready');
        }
      }
    }
    assert.equal(element('#cancel-astro').disabled, true);
    assert.equal(stack.disabled, false, 'a finished job frees the form');
    assert.equal(lights[0].disabled, false);
    assert.equal(select.disabled, false);
    assert.equal(sequenceGets.length, 2, 'a finished stack reloads the sequence list');
    return;
  }
  if (scenario === 'export-bad-preset') {
    assert.equal(document.querySelector('input[name="export-preset"]:checked').value, 'full', 'an unknown remembered preset is ignored');
    return;
  }
  if (scenario === 'export-watermark') {
    const watermark = element('#export-watermark');
    assert.equal(watermark.value, '\u00a9 N. David', 'a reload restores the remembered watermark');
    await load();
    scope.value = 'keepers';
    assert.equal(webRadio.checked, true, 'a reload restores the remembered preset');
    assert.equal(document.querySelector('input[name="export-preset"]:checked'), webRadio);
    presetRadios[0].checked = true; webRadio.checked = false;
    presetRadios[0].listeners.change();
    assert.equal(stored['lumen-export-preset'], 'full', 'choosing a preset remembers it');
    presetRadios[0].checked = false; webRadio.checked = true;
    webRadio.listeners.change();
    assert.equal(stored['lumen-export-preset'], 'web');
    state.keeperCount = 2;
    updateWorkflow();
    element('#export-dialog').hidden = true;
    watermark.value = '  \u00a9 2026 N. David ';
    watermark.listeners.input();
    assert.equal(stored['lumen-watermark'], '  \u00a9 2026 N. David ', 'typing remembers the field');
    await element('#export-jpegs').listeners.click();
    await settle();
    watermark.value = '   ';
    watermark.listeners.change();
    assert.equal('lumen-watermark' in stored, false, 'a blank field forgets the watermark');
    await element('#export-jpegs').listeners.click();
    await settle();
    assert.deepEqual(exportPosts, [{ scope: 'keepers', profile: null, preset: 'web', watermark: '\u00a9 2026 N. David' },
                                   { scope: 'keepers', profile: null, preset: 'web' }], 'the watermark is sent only when non-blank');
    return;
  }
  if (scenario === 'export-filtered') {
    location.search = '?min_rating=2&decision=flag';
    await load();
    scope.value = 'filtered';
    updateWorkflow();
    const shown = document.querySelectorAll('.frame').length;
    assert.equal(element('#filtered-export-count').textContent, shown + ' frame' + (shown === 1 ? '' : 's'));
    assert.equal(element('#export-jpegs').disabled, false);
    await element('#export-jpegs').listeners.click();
    assert.deepEqual(exportPosts, [{ scope: 'filtered', profile: null, preset: 'full', min_rating: '2', decision: 'flag' }], 'the export carries the contact sheet filters');
    assert.ok(element('#export-status').textContent.startsWith('Exporting the filtered frames at Full resolution.'));
    location.search = '';
    await load();
    assert.ok(element('#filtered-export-count').textContent.endsWith(', no filter on'));
    return;
  }
  if (scenario === 'export' || scenario === 'export-cancel') {
    await load();
    scope.value = 'keepers';
    assert.equal(document.querySelector('input[name="export-preset"]:checked').value, 'full', 'Full resolution is the default');
    state.keeperCount = 2;
    updateWorkflow();
    const dialog = element('#export-dialog');
    dialog.hidden = true;
    await element('#export-jpegs').listeners.click();
    assert.deepEqual(exportPosts, [{ scope: 'keepers', profile: null, preset: 'full' }]);
    assert.equal(state.job.kind, 'export');
    assert.equal(state.busy, true, 'an export job holds structural actions');
    assert.equal(dialog.hidden, false, 'the progress dialog opens when the job is accepted');
    assert.equal(element('#export-dialog-cancel').hidden, false);
    assert.equal(element('#export-dialog-close').hidden, true);
    assert.equal(element('#ai-status').dataset.phase, undefined, 'a job never writes the AI line');
    assert.ok(element('#export-status').textContent.includes('status bar'));
    await tick();
    assert.equal(element('#export-dialog-label').textContent, '1 of 2 · photo-1.jpg');
    assert.equal(element('#export-dialog-progress').value, 50);
    assert.equal(element('#export-dialog-status').textContent, 'Export running.');
    assert.equal(element('#job-status').textContent, 'Export running.', 'the job strip is the only footer line for a job');
    assert.ok(element('#job-label').textContent.includes('Export 17 · 1 of 2 · photo-1.jpg'));
    if (scenario === 'export-cancel') {
      await element('#export-dialog-cancel').listeners.click();
      assert.equal(exportCancels, 1);
      assert.equal(state.job.status, 'cancelled');
      assert.equal(activeTimers, 0);
      assert.equal(element('#export-dialog-status').textContent, 'Export cancelled. Finished items are kept.');
      assert.equal(element('#job-status').textContent, 'Export cancelled. Finished items are kept.');
      assert.equal(element('#export-dialog-cancel').hidden, true);
      assert.equal(element('#export-dialog-close').hidden, false);
      return;
    }
    await settle();
    assert.equal(state.job.status, 'succeeded');
    assert.equal(state.busy, false);
    assert.equal(element('#export-dialog-status').textContent, 'Export finished. 1 saved, 1 failed. Tick Export failed in the filters to see them.');
    assert.equal(element('#export-status').textContent, 'Export finished. 1 saved, 1 failed. Tick Export failed in the filters to see them.');
    assert.deepEqual(element('#export-results').children.map(item => item.textContent), ['photo-2.jpg: bad render'], 'failures are listed by basename');
    assert.equal(element('#ai-status').dataset.phase, undefined, 'a finished job leaves the AI line alone');
    assert.equal(element('#job-status').textContent, 'Export finished. 1 saved, 1 failed. Tick Export failed in the filters to see them.');
    assert.equal(element('#export-dialog-cancel').hidden, true);
    assert.equal(element('#export-dialog-close').hidden, false);
    assert.equal(dialog.hidden, false, 'the outcome stays visible until closed');
    element('#export-dialog-close').listeners.click();
    assert.equal(dialog.hidden, true);
    assert.equal(element('#export-jpegs').disabled, false);
    return;
  }
  if (scenario === 'rank-explain') {
    groups[0].photos[0].sharpness = 0.62; groups[0].photos[0].exposure = 0.9; groups[0].photos[0].total_score = 0.69;
    groups[0].photos[1].sharpness = 0.4; groups[0].photos[1].exposure = 0.95; groups[0].photos[1].total_score = 0.54;
    await load();
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const ranking = () => tree(element('#inspection')).find(node => node.className === 'ranking')?.textContent;
    await inspect(state.groups[0].photos[0]);
    assert.equal(ranking(), 'Ranked 1 of 2 in this burst: sharpness 62% (highest), exposure 90%, overall 69%. Overall weighs sharpness 50% and exposure 25%, plus faces and eyes 25% when detected.');
    await inspect(state.groups[0].photos[1]);
    assert.equal(ranking(), 'Ranked 2 of 2 in this burst: sharpness 40%, exposure 95% (highest), overall 54%. Overall weighs sharpness 50% and exposure 25%, plus faces and eyes 25% when detected.');
    return;
  }
  if (scenario === 'raw-warning') {
    await load();
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    await inspect(state.groups[0].photos[0]);
    assert.ok(!tree(element('#inspection')).some(node => node.className === 'warning'), 'no warning for a supported raw');
    await inspect(state.groups[0].photos[1]);
    const warning = tree(element('#inspection')).find(node => node.className === 'warning');
    assert.equal(warning?.textContent, 'Warning: Sony reduced-size lossless raw; darktable cannot decode it');
    return;
  }
  if (scenario === 'filtered-burst') {
    const shown = Object.assign(group(1, [1]), { frame_count: 8 });  // the Keepers filter left one of eight frames on this page
    const section = burstSection(shown, 0, shown.photos);
    const facts = section.children[0].children.find(node => node.className === 'quiet burst-facts').textContent;
    assert.ok(!section.classList.contains('burst-single'), 'a filtered burst is laid out by its size');
    assert.ok(facts.includes('8 frames') && facts.includes('best'), facts);
    const single = group(2, [2]);
    assert.ok(burstSection(single, 1, single.photos).classList.contains('burst-single'));
    return;
  }
  if (scenario === 'rows') {
    groups = [group(1, [1, 2, 3, 4, 5])];
    await load();
    const sheetNode = element('#contact-sheet');
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const key = name => sheetNode.listeners.keydown({ key: name, metaKey: false, ctrlKey: false, altKey: false, target: card(state.focusedId), preventDefault() {} });
    assert.equal(state.focusedId, 1);
    await key('ArrowDown');
    assert.equal(state.focusedId, 3, 'ArrowDown moves one grid row, read from the burst frame grid, not the sheet');
    await key('PageDown');
    assert.equal(state.focusedId, 5);
    await key('ArrowUp');
    assert.equal(state.focusedId, 3);
    return;
  }
  if (scenario === 'tabs') {
    groups = [group(1, [1, 2])];
    await load();
    scrolled.length = 0;
    element('#review-tab').listeners.click();
    const main = element('#main-content');
    assert.ok(scrolled.some(([node, options]) => node === main && options.top === 0), 'choosing a tab scrolls the main column to its panel');
    assert.equal(element('#review-panel').hidden, false);
    assert.equal(stored['lumen-tab'], 'review-tab', 'the chosen tab is remembered');
    return;
  }
  if (scenario === 'tabs-remembered') {
    await new Promise(setImmediate);  // the startup load
    assert.equal(element('#export-tab').getAttribute('aria-selected'), 'true', 'a remembered tab is selected at startup');
    assert.equal(element('#review-panel').hidden, true);
    assert.notEqual(element('#workflow-panels').hidden, true, 'a remembered tab wins over the folded default');
    assert.deepEqual([element('#ingest-panel').hidden, element('#import-panel').hidden, element('#add-source-ingest').checked], [false, true, true], 'the remembered source is restored');
    return;
  }
  if (scenario === 'rail-toggle') {
    await load();
    const workspace = element('.workspace'), toggle = element('#rail-toggle');
    assert.equal(workspace.dataset.rail, undefined, 'the rail shows unless hidden was remembered');
    toggle.listeners.click();
    assert.equal(workspace.dataset.rail, 'hidden');
    assert.equal(toggle.getAttribute('aria-expanded'), 'false');
    assert.equal(stored['lumen-rail-hidden'], '1', 'hidden is remembered per browser');
    assert.equal(element('#announcer').textContent, 'Batch list hidden; the contact sheet has the width.');
    toggle.listeners.click();
    assert.equal(workspace.dataset.rail, 'shown');
    assert.equal(toggle.getAttribute('aria-expanded'), 'true');
    assert.equal(stored['lumen-rail-hidden'], undefined, 'shown is the default, so nothing is remembered');
    assert.equal(element('#announcer').textContent, 'Batch list shown.');
    return;
  }
  if (scenario === 'rail-strip') {
    await load();
    syncRoleModels({ review_models: ['big', 'small'], omlx_roles: { review: { model: 'big' }, fast: { model: 'small' } } });
    const workspace = element('.workspace'), toggles = ['#rail-toggle', '#rail-show-models', '#rail-show-batches'].map(element);
    element('#rail-toggle').listeners.click();
    assert.equal(workspace.dataset.rail, 'hidden');
    assert.deepEqual(toggles.map(toggle => toggle.getAttribute('aria-expanded')), ['false', 'false', 'false']);
    assert.equal(element('#rail-show-models').hidden, false, 'two models: the strip offers them');
    element('#rail-show-models').listeners.click();
    assert.notEqual(workspace.dataset.rail, 'hidden');
    assert.deepEqual(toggles.map(toggle => toggle.getAttribute('aria-expanded')), ['true', 'true', 'true']);
    assert.equal(document.activeElement, element('#review-model'), 'Models lands on the review select');
    assert.equal(stored['lumen-rail-hidden'], undefined);
    element('#rail-toggle').listeners.click();
    element('#rail-show-batches').listeners.click();
    assert.notEqual(workspace.dataset.rail, 'hidden');
    assert.equal(document.activeElement, document.querySelectorAll('.batch-button')[0], 'Batches lands on the first batch');
    syncRoleModels({ review_models: ['big'] });
    assert.equal(element('#rail-show-models').hidden, true, 'one model: no selects to show');
    return;
  }
  if (scenario === 'rail-remembered') {
    await new Promise(setImmediate);  // the startup load
    assert.equal(element('.workspace').dataset.rail, 'hidden', 'a hidden rail stays hidden on the next visit');
    assert.equal(element('#rail-toggle').getAttribute('aria-expanded'), 'false');
    return;
  }
  if (scenario === 'filter-fold') {
    await load();
    const fold = element('#filter-more'), label = element('#filter-more-label');
    assert.equal(fold.open, undefined, 'no folded filter set leaves the fold as the markup ships it');
    assert.equal(label.textContent, 'More filters');
    history.replaceState(null, '', '?min_rating=2');
    await load();
    assert.equal(fold.open, undefined, 'a first-row filter never opens the fold');
    assert.equal(label.textContent, 'More filters');
    history.replaceState(null, '', '?camera=ILCE-7M4%3A1&tagged_only=1');
    await load();
    assert.equal(fold.open, true, 'a folded filter in the URL opens the fold, so a narrowed sheet never looks unfiltered');
    assert.equal(label.textContent, 'More filters (2 set)');
    fold.open = false;
    history.replaceState(null, '', '');
    await load();
    assert.equal(fold.open, false, 'clearing the filters never forces the fold either way');
    assert.equal(label.textContent, 'More filters');
    history.replaceState(null, '', '?date_from=2026-01-01');
    await load();
    assert.equal(fold.open, true, 'a folded filter that becomes set opens the fold');
    fold.open = false;
    await load();
    assert.equal(fold.open, false, 'a reload with the same folded filter leaves the fold closed');
    assert.equal(label.textContent, 'More filters (1 set)');
    history.replaceState(null, '', '');
    await load();
    history.replaceState(null, '', '?camera=X');
    await load();
    assert.equal(fold.open, true, 'a folded filter set again opens it again');
    return;
  }
  if (scenario === 'fold-remembered') {
    await new Promise(setImmediate);  // the startup load
    assert.equal(element('#export-tab').getAttribute('aria-selected'), 'true', 'the remembered tab is still selected');
    assert.equal(element('#workflow-panels').hidden, true, 'a fold made before the reload survives it even with a remembered tab');
    assert.equal(stored['lumen-panel-collapsed'], '1', 'the fold is still remembered after the restore');
    return;
  }
  if (scenario === 'default-tab' || scenario === 'default-tab-frames') {
    await new Promise(setImmediate);  // the startup load
    assert.equal(element('#add-tab').getAttribute('aria-selected'), 'true');
    assert.equal(stored['lumen-tab'], undefined, 'the default is not remembered as a choice');
    assert.equal(element('#workflow-panels').hidden, true, scenario === 'default-tab' ? 'an empty catalog opens folded on the first-run card' : 'a catalog with frames opens folded on the sheet');
    assert.equal(element('#add-panel').hidden, false, 'Add photos is the panel behind the fold');
    await load();
    element('#workflow-panels').hidden = false;
    await load();
    assert.equal(element('#workflow-panels').hidden, false, 'only the first load chooses');
    return;
  }
  if (scenario === 'keep-only') {
    groups = [group(1, [1, 2, 3])];
    await load();
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const texts = id => tree(card(id)).map(node => node.textContent);
    const key = name => element('#contact-sheet').listeners.keydown({ key: name, metaKey: false, ctrlKey: false, altKey: false, target: card(state.focusedId), preventDefault() {} });
    await key('ArrowRight');
    await key('r');
    assert.deepEqual(picks, ['/api/photos/2/pick'], 'R picks the focused frame');
    assert.deepEqual(decisionPosts.map(item => item.url), ['/api/photos/1/decision', '/api/photos/3/decision'], 'R rejects every other frame of the burst');
    assert.ok(decisionPosts.every(item => item.body.decision === 'reject'));
    assert.ok(texts(2).includes('Best') && !texts(2).includes('Rejected'));
    assert.ok(texts(1).includes('Rejected') && texts(3).includes('Rejected'));
    assert.equal(element('#announcer').textContent, 'photo-2.jpg kept as best; 2 other frames rejected');
    assert.equal(focused, card(2), 'focus stays on the kept frame');
    await inspect(state.groups[0].photos[0]);
    const button = tree(element('#inspection')).find(node => node.tagName === 'BUTTON' && node.textContent === 'Keep this, reject the rest');
    assert.ok(button, 'the inspector offers the same action');
    await button.listeners.click();
    assert.deepEqual(picks.at(-1), '/api/photos/1/pick');
    assert.deepEqual(decisionPosts.at(-1), { url: '/api/photos/2/decision', body: { decision: 'reject' } }, 'already rejected frames are not posted again');
    assert.equal(decisionPosts.length, 3);
    assert.ok(!tree(element('#inspection')).some(node => node.tagName === 'BUTTON' && node.textContent === 'Keep this, reject the rest'), 'the inspector re-renders once the burst has nothing left to reject');
    return;
  }
  if (scenario === 'tiles' || scenario === 'tiles-remembered') {
    await load();
    const select = element('#tile-size');
    const sheetNode = element('#contact-sheet');
    if (scenario === 'tiles-remembered') {
      assert.equal(select.value, 'small', 'a remembered size is restored');
      assert.equal(sheetNode.style['--tile-min'], '140px');
      return;
    }
    assert.equal(sheetNode.style['--tile-min'], undefined, 'medium is the stylesheet default');
    select.value = 'large';
    select.listeners.change();
    assert.equal(sheetNode.style['--tile-min'], '260px');
    assert.equal(stored['lumen-tile-size'], 'large');
    assert.equal(element('#announcer').textContent, 'Large tiles');
    return;
  }
  if (scenario === 'rail-days') {
    const burst = (id, day, ids) => ({ ...group(id, ids), started_at: day + 'T08:00:00+00:00' });
    groups = [burst(1, '2026-10-21', [1]), burst(2, '2026-10-22', [2]), burst(3, '2026-10-23', [3])];
    await load();
    const days = () => element('#batch-list').children;
    assert.deepEqual(days().map(day => day.open), [true, false, false]);
    await inspect(state.groups[1].photos[0]);
    await load();
    assert.deepEqual(days().map(day => day.open), [false, true, false], 'the day of the selected burst is expanded');
    days()[2].open = true;
    days()[2].children[0].listeners.click();  // the photographer opens a day by hand
    await load();
    assert.deepEqual(days().map(day => day.open), [false, true, true], 'hand-opened days survive a reload');
    const range = (start, count) => Array.from({ length: count }, (_, index) => start + index);
    groups = [burst(1, '2026-10-21', range(1, 200)), burst(2, '2026-10-22', [201])];
    openDays = null;
    state.selectedId = null; state.selectedGroupId = null;
    await load();
    assert.deepEqual(days().map(day => day.open), [true, false]);
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    tree(days()[1]).find(node => node.className === 'batch-button').listeners.click();
    await new Promise(setImmediate);
    assert.deepEqual(days().map(day => day.open), [false, true], 'a rail click that reveals a deeper page keeps its own day open');
    assert.equal(state.selectedGroupId, 2);
    return;
  }
  if (scenario === 'remote-confirm') {
    await load();
    assert.equal(element('#system-status').textContent, 'AI: Base · not reachable', 'no oMLX health on a remote engine');
    assert.equal(element('#ai-status').textContent, 'Base idle. Requests and their results are reported here.');
    assert.equal(element('#role-model-pair').hidden, false, 'the engine switch stays reachable on a remote engine with no models');
    remoteUsage = { base: { prompt_tokens: 1200, completion_tokens: 80, calls: 2, unreported: 0 } };
    await aiCall('Caption', async () => 'ok');
    await new Promise(setImmediate);  // the refresh is not awaited by the call
    assert.equal(element('#system-status').textContent, 'AI: Base · 1,280 tokens · not reachable', 'an advice call refreshes the marker');
    remoteUsage = {};
    await load();
    element('#online-key').value = '  sk-abc12345 ';
    await element('#online-key-save').listeners.click();
    assert.deepEqual(keyPosts, [{ engine: 'online', key: 'sk-abc12345' }], 'a pasted key is trimmed');
    const asked = element('#tag-keepers').listeners.click();
    await new Promise(setImmediate);
    assert.equal(element('#remote-confirm').hidden, false, 'a remote engine asks before sending');
    assert.equal(element('#remote-confirm-text').textContent, 'This sends 2 frames to Base. Continue?');
    element('#remote-confirm-yes').listeners.click();
    await asked;
    assert.deepEqual(tagPosts, [{ scope: 'keepers' }, { scope: 'keepers', confirm_remote: true }], 'the same body again, confirmed');
    await settle();
    const declined = element('#tag-keepers').listeners.click();
    await new Promise(setImmediate);
    element('#remote-confirm').listeners.close();  // Cancel or Escape
    await declined;
    assert.equal(tagPosts.length, 3, 'nothing more is posted');
    assert.equal(element('#announcer').textContent, 'Nothing was sent');
    return;
  }
  if (scenario === 'status-health') {
    darktableReady = false;
    await load();
    const line = element('#system-status').textContent;
    assert.equal(line, 'Local AI online · darktable-cli missing');
    // oMLX run as an app has no omlx command on PATH; a server that answers is not missing.
    assert.ok(!line.includes('Qwen'), 'the header names no model');
    return;
  }
  if (scenario === 'stale-server') {
    await load();
    const line = element('#system-status');
    // Ahead of the tool summary: nothing else on this line can be acted on until the server
    // is restarted, and the failure it causes looks like anything but a stale server.
    assert.ok(line.textContent.startsWith('This server is running code older than the files on disk.'), line.textContent);
    assert.ok(line.textContent.endsWith('Local AI offline'), 'the health summary is still there');
    assert.equal(line.getAttribute('data-stale'), '', 'and it is marked so it reads as a warning');
    assert.equal(document.querySelectorAll('.frame').length, 2, 'the sheet still renders');
    return;
  }
  if (scenario === 'status-skew') {
    await load();
    assert.equal(document.querySelectorAll('.frame').length, 2, 'the sheet renders even when the status payload lacks the AI role block');
    assert.ok(element('#system-status').textContent.startsWith('Local AI offline · '), element('#system-status').textContent);
    assert.ok(element('#system-status').textContent.toLowerCase().includes('restart'), 'the status line says the server is older than the page');
    assert.equal(element('#tag-all').disabled, true, 'AI controls stay disabled without role status');
    return;
  }
  if (scenario === 'ai-status') {
    await load();
    const bar = element('#ai-status');
    assert.equal(bar.dataset.phase, undefined, 'idle until the first call');
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    await inspect(state.groups[0].photos[1]);
    await loadComposition();
    assert.equal(state.composition?.photo_id, 2, 'the frame view loaded crop choices for photo 2');
    reviewMode = 'failure';
    await askCompositionAI();
    assert.equal(bar.dataset.phase, 'failed');
    assert.equal(bar.textContent, 'Composition review failed: local composition review is unavailable for this photo');
    const ask = tree(element('#inspection')).find(node => node.id === 'ask-burst-ai');
    const pending = ask.listeners.click();
    assert.equal(bar.dataset.phase, 'running');
    assert.equal(bar.textContent, 'Burst critique running…');
    await pending;
    assert.equal(bar.dataset.phase, 'done');
    assert.equal(bar.textContent, 'Burst critique finished');
    return;
  }
  if (scenario === 'assist') {
    keeperOverride = 2;
    await load();
    const button = element('#assist-keepers');
    assert.equal(button.textContent, 'Tag, scan and caption keepers (2)');
    assert.equal(button.disabled, false);
    await button.listeners.click();
    assert.deepEqual(assistPosts, [{ scope: 'keepers' }]);
    assert.equal(state.job.kind, 'assist');
    assert.ok(element('#job-label').textContent.startsWith('AI assist'), element('#job-label').textContent);
    assert.equal(element('#ai-status').dataset.phase, undefined, 'the job strip, not the AI line, reports the job');
    assert.equal(button.disabled, true, 'one job at a time');
    state.job = null;
    updateWorkflow();
    element('#redo-keepers').checked = true;
    await button.listeners.click();
    assert.deepEqual(assistPosts.at(-1), { scope: 'keepers', redo: true }, 'the redo tick repeats finished work');
    state.job = null;
    updateWorkflow();
    await element('#tag-keepers').listeners.click();
    assert.deepEqual(tagPosts.at(-1), { scope: 'keepers', retag: true }, 'tag keepers honours the same tick');
    return;
  }
  if (scenario === 'import-tab') {
    await load();
    element('#add-tab').listeners.click();
    element('#add-source-import').checked = true; element('#add-source-ingest').checked = false;
    element('#add-source-import').listeners.change();
    assert.equal(element('#import-panel').hidden, false, 'the import radio shows its section');
    assert.equal(element('#ingest-panel').hidden, true);
    element('#import-path').value = '/Volumes/Card';
    await element('#import-form').listeners.submit({ preventDefault() {}, currentTarget: element('#import-form') });
    assert.equal(state.job.status, 'queued');
    assert.equal(element('#import-panel').hidden, false, 'the panel stays open with its status');
    assert.ok(element('#announcer').textContent.includes('Import'));
    assert.deepEqual(importPosts, [{ path: '/Volumes/Card' }]);
    return;
  }
  if (scenario === 'import-cleared') {
    await load();
    element('#import-path').value = '/Volumes/Card';
    await element('#import-form').listeners.submit({ preventDefault() {}, currentTarget: element('#import-form') });
    state.busy = false;
    element('#import-include-cleared').checked = true;
    await element('#import-form').listeners.submit({ preventDefault() {}, currentTarget: element('#import-form') });
    assert.deepEqual(importPosts, [{ path: '/Volumes/Card' }, { path: '/Volumes/Card', include_cleared: true }]);
    const counts = { discovered: 5, imported: 2, updated: 0, skipped: 0, failed: 0 };
    assert.ok(jobText(importJob('succeeded', 1, { result: { ...counts, previously_cleared: 3 } })).includes('2 new, 0 updated, 0 skipped, 0 failed, 3 previously cleared.'));
    assert.ok(!jobText(importJob('succeeded', 1, { result: { ...counts, previously_cleared: 0 } })).includes('previously cleared'));
    return;
  }
  if (scenario === 'network-error') {
    await load();
    await inspect(state.groups[0].photos[1]);
    await loadComposition();
    const said = [];
    Object.defineProperty(element('#announcer'), 'textContent', { get() { return this._text || ''; }, set(value) { this._text = value; if (value) said.push(value); } });
    networkDown = true;
    await askCompositionAI();
    assert.equal(element('#ai-status').dataset.phase, 'failed');
    assert.equal(element('#ai-status').textContent, 'Composition review failed: Lumen server unreachable. If you just restarted lumen serve, reload this page.');
    await new Promise(setImmediate);
    assert.equal(element('#server-gone').hidden, false, 'a refused fetch, refused again a second later, puts up the notice');
    await checkServer();
    const gone = said.filter(message => message === 'Lumen has stopped. Reload this page once Lumen is open again.');
    assert.equal(gone.length, 1, 'said once, not on every check');
    networkDown = false;
    await checkServer();
    assert.equal(element('#server-gone').hidden, true, 'the notice goes once the server answers again');
    assert.equal(said.at(-1), 'Lumen is running again.');
    // A route the server does not have answers with the stdlib's HTML error page, not JSON.
    // Reading the body before the status turned a plain 404 into "Unexpected token '<'",
    // which is what a lumen serve older than the page it is serving looked like.
    routeMissing = true;
    await askCompositionAI();
    assert.equal(element('#ai-status').textContent, 'Composition review failed: Request failed (404). Lumen may be older than this page: restart lumen serve and reload.');
    routeMissing = false;
    return;
  }
  if (scenario === 'place-line') {
    await load();
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    await inspect(state.groups[0].photos[0]);
    const line = tree(element('#inspection')).find(node => node.id === 'location');
    assert.ok(line.textContent.startsWith('Place: Madikwe Game Reserve, South Africa'), line.textContent);
    assert.ok(line.textContent.includes('24.7435° S, 26.2573° E'), line.textContent);
    const link = tree(element('#inspection')).find(node => node.tagName === 'A');
    assert.equal(link.href, 'https://maps.apple.com/?ll=-24.74351,26.25732&q=photo-1.jpg');
    return;
  }
  if (scenario === 'place-edit') {
    await load();
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const byId = id => tree(element('#inspection')).find(node => node.id === id);
    const submit = () => byId('place-form').listeners.submit({ preventDefault() {} });
    await inspect(state.groups[0].photos[0]);
    const edit = byId('edit-place');
    assert.equal(edit.textContent, 'Edit place');
    assert.equal(byId('place-form').hidden, true, 'the form waits for the button');
    edit.listeners.click();
    assert.equal(byId('place-form').hidden, false);
    assert.equal(edit.getAttribute('aria-expanded'), 'true');
    assert.equal(focused, byId('place-name'));
    assert.equal(byId('place-name').value, 'Madikwe Game Reserve', 'prefilled with the current place');
    assert.equal(byId('place-country').value, 'South Africa');
    assert.equal(tree(element('#inspection')).find(node => node.tagName === 'LABEL' && node.htmlFor === 'place-name').textContent, 'Place name');
    assert.equal(byId('place-burst').checked, true, 'the whole burst by default');
    assert.equal(byId('place-burst').parent.children[1], ' Apply to whole burst');
    assert.equal(byId('place-nearby').checked, false, 'the wider radius is opt-in');
    assert.equal(byId('place-nearby').parent.children[1], ' Apply to every frame within a radius');
    assert.ok(!byId('place-nearby').disabled, 'a GPS fix allows the radius');
    assert.deepEqual([byId('place-radius').value, byId('place-radius').min, byId('place-radius').max], [5, 1, 20]);
    assert.equal(byId('place-radius').disabled, true, 'the slider waits for the checkbox');
    assert.equal(byId('place-radius-km').textContent, '5 km');
    assert.equal(byId('place-remember').checked, true);
    assert.ok(!byId('place-remember').disabled, 'a GPS fix allows remembering');
    byId('place-cancel').listeners.click();
    assert.equal(byId('place-form').hidden, true);
    assert.equal(focused, edit, 'cancel returns focus to Edit place');
    edit.listeners.click();
    byId('place-name').value = ' ';
    await submit();
    assert.equal(element('#announcer').textContent, 'place name must be 1-80 characters and country at most 60');
    assert.equal(byId('place-form').hidden, false, 'a refused place keeps the form open');
    byId('place-name').value = 'Our camp';
    byId('place-country').value = 'Botswana';
    await submit();
    assert.deepEqual(placePosts.at(-1), { name: 'Our camp', country: 'Botswana', scope: 'burst', remember: true, radius_km: 5 });
    assert.equal(element('#announcer').textContent, 'Place set to Our camp on 2 frames, remembered');
    assert.deepEqual(state.groups[0].photos.map(item => [item.place, item.place_country]), [['Our camp', 'Botswana'], ['Our camp', 'Botswana']]);
    assert.ok(byId('location').textContent.startsWith('Place: Our camp, Botswana'), byId('location').textContent);
    assert.equal(byId('place-form').hidden, true);
    assert.equal(focused, byId('edit-place'), 'focus returns to Edit place after saving');
    byId('edit-place').listeners.click();
    byId('place-nearby').checked = true;
    byId('place-nearby').listeners.change();
    assert.equal(byId('place-radius').disabled, false, 'checking the box frees the slider');
    byId('place-radius').value = 12;
    byId('place-radius').listeners.input();
    assert.equal(byId('place-radius-km').textContent, '12 km');
    await submit();
    assert.deepEqual(placePosts.at(-1), { name: 'Our camp', country: 'Botswana', scope: 'nearby', remember: true, radius_km: 12 }, 'the radius outranks the burst');
    await inspect(state.groups[0].photos[1]);
    const remember = byId('place-remember');
    assert.ok(byId('edit-place'), 'a frame without a GPS fix still takes a place by hand');
    assert.equal(remember.disabled, true);
    assert.equal(remember.checked, false);
    assert.equal(byId(remember.getAttribute('aria-describedby')).textContent, 'no GPS fix');
    assert.equal(byId('place-nearby').disabled, true, 'no fix, no radius');
    assert.equal(byId('place-nearby').checked, false);
    assert.equal(byId(byId('place-nearby').getAttribute('aria-describedby')).textContent, 'no GPS fix');
    assert.equal(byId('place-radius').disabled, true, 'and the slider with it');
    byId('edit-place').listeners.click();
    byId('place-burst').checked = false;
    byId('place-name').value = 'Hide';
    await submit();
    assert.deepEqual(placePosts.at(-1), { name: 'Hide', country: '', scope: 'frame', remember: false, radius_km: 5 });
    assert.equal(element('#announcer').textContent, 'Place set to Hide on 1 frame');
    assert.equal(byId('location').textContent, 'Place: Hide');
    assert.equal(byId('place-day').parent.children[1], " Fill this day's frames that have no GPS and no place");
    assert.deepEqual([byId('place-day').checked, Boolean(byId('place-day').disabled)], [false, false], 'opt-in, and needs no fix');
    byId('place-day').checked = true;
    byId('place-name').value = 'Hide';
    await submit();
    assert.deepEqual(placePosts.at(-1), { name: 'Hide', country: '', scope: 'day', remember: false, radius_km: 5 }, 'the day outranks the burst');
    const add = byId('add-position');
    assert.equal(add.textContent, 'Add GPS position');
    assert.equal(byId('position-form').hidden, true);
    add.listeners.click();
    assert.equal(byId('position-form').hidden, false);
    assert.equal(focused, byId('position-text'));
    assert.equal(tree(element('#inspection')).find(node => node.tagName === 'LABEL' && node.htmlFor === 'position-text').textContent, 'Position');
    assert.deepEqual([byId('position-burst').checked, byId('position-day').checked], [true, false]);
    byId('position-day').checked = true;
    byId('position-text').value = " 33°55.2'S 18°25.2'E ";
    await byId('position-form').listeners.submit({ preventDefault() {} });
    assert.deepEqual(locationPosts.at(-1), { position: " 33°55.2'S 18°25.2'E ", scope: 'day' }, 'the day outranks the burst');
    assert.equal(element('#announcer').textContent, 'GPS position added to 1 frame');
    assert.equal(byId('location').textContent, 'Place: Hide · 33.9200° S, 18.4200° E');
    assert.equal(byId('add-position').textContent, 'Edit GPS position', 'a typed position stays editable');
    assert.equal(focused, byId('edit-place'));
    byId('add-position').listeners.click();
    assert.equal(byId('position-text').value, '-33.92, 18.42', 'prefilled with the typed position');
    await inspect(state.groups[0].photos[0]);
    assert.ok(!byId('add-position'), "the camera's fix is not editable");
    return;
  }
  if (scenario === 'location') {
    await load();
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    await inspect(state.groups[0].photos[0]);
    const line = tree(element('#inspection')).find(node => node.id === 'location');
    assert.equal(line.textContent, 'Location: 24.1234° S, 31.5678° E · 312 m');
    const link = tree(element('#inspection')).find(node => node.tagName === 'A');
    assert.equal(link.href, 'https://maps.apple.com/?ll=-24.1234,31.5678&q=photo-1.jpg');
    assert.equal(link.textContent, 'Open in Apple Maps');
    await inspect(state.groups[0].photos[1]);
    assert.equal(tree(element('#inspection')).find(node => node.id === 'location').textContent, 'No location in the file');
    assert.ok(!tree(element('#inspection')).some(node => node.tagName === 'A'));
    return;
  }
  if (scenario === 'bursts') {
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const texts = node => tree(node).map(item => item.textContent);
    groups = [{ ...group(1, [1, 2]), started_at: '2026-10-21T08:00:00+00:00', ended_at: '2026-10-21T08:00:30+00:00' }, { ...group(2, [3]), started_at: '2026-10-21T09:30:00+00:00' }];
    await load();
    const sections = () => element('#contact-sheet').children;
    assert.deepEqual(sections().map(section => [section.tagName, section.className, section.dataset.burst]), [['SECTION', 'burst', 1], ['SECTION', 'burst burst-single', 2]], 'a one-frame burst flows beside other singles');
    assert.ok(!texts(sections()[1]).join(' ').includes('1 frame'), 'a single names no count; the tile names the frame');
    for (const section of sections()) {
      const heading = tree(section).find(node => node.tagName === 'H3');
      assert.equal(section.getAttribute('aria-labelledby'), heading.id, 'each burst section is labelled by its heading');
    }
    const headerText = texts(sections()[0]).join(' ');
    for (const text of ['Burst 1', '2 frames', 'best photo-1.jpg']) assert.ok(headerText.includes(text), headerText);
    assert.ok(headerText.includes(new Date(groups[0].started_at).toLocaleString([], { dateStyle: 'medium', timeStyle: 'medium' })), 'the header shows the local start time with seconds: ' + headerText);
    assert.ok(headerText.includes(' – ' + new Date(groups[0].ended_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })), 'and its end time: ' + headerText);
    assert.equal(document.querySelectorAll('.frame').length, 3, 'frames stay as buttons inside their burst sections');
    assert.ok(document.querySelectorAll('.frame').every(card => card.parent.parent === sections()[Number(card.dataset.group) - 1]));
    const rows = tree(element('#batch-list')).filter(node => node.className === 'batch-row');
    assert.deepEqual(rows.map(row => row.children.map(child => child.tagName)), [['IMG', 'INPUT', 'BUTTON'], ['IMG', 'INPUT', 'BUTTON']]);
    assert.deepEqual(rows.map(row => [row.children[0].src, row.children[0].alt, row.children[0].loading]), [['/thumb/1', '', 'lazy'], ['/thumb/3', '', 'lazy']], 'rail thumbs use the small tier');
    assert.ok(document.querySelectorAll('.frame').every(card => card.children[0].src === '/thumb/' + card.dataset.id), 'cards use the small tier');
    assert.ok(rows[0].children[2].textContent.startsWith('Burst 1 · 2 frames · '), rows[0].children[2].textContent);
    assert.equal(element('#merge-count').textContent, '0 batches selected');

    const sheetBoxes = () => document.querySelectorAll('[data-merge-group]').filter(box => box.className === 'burst-select');
    const railBoxes = () => document.querySelectorAll('.batch-select');
    assert.equal(sheetBoxes().length, 2);
    assert.ok(sheetBoxes().every(box => box.getAttribute('aria-label').startsWith('Select Burst')));
    sheetBoxes()[0].checked = true; sheetBoxes()[0].listeners.change();
    assert.equal(railBoxes()[0].checked, true, 'the rail checkbox follows the burst header');
    assert.equal(element('#merge-count').textContent, '1 batch selected');
    railBoxes()[1].checked = true; railBoxes()[1].listeners.change();
    assert.equal(sheetBoxes()[1].checked, true, 'the burst header follows the rail checkbox');
    assert.equal(element('#merge-count').textContent, '2 batches selected');
    assert.equal(element('#merge-batches').disabled, false);

    const batches = () => document.querySelectorAll('.batch-button');
    focused = batches()[1];
    await batches()[1].listeners.click();
    assert.equal(state.selectedGroupId, 2);
    assert.deepEqual(scrolled.at(-1), [sections()[1], { behavior: 'auto', block: 'start' }], 'a rail click scrolls the burst into view, honouring reduced motion');
    assert.equal(focused, batches()[1], 'keyboard focus stays on the rail');
    assert.deepEqual(sections().map(section => section.dataset.selected), ['false', 'true']);
    assert.ok(texts(sections()[1]).includes('Selected') && !texts(sections()[0]).includes('Selected'), 'the selected burst has a text cue');

    element('#jump-selected').listeners.click();
    assert.deepEqual(scrolled.at(-1), [sections()[1], { behavior: 'auto', block: 'start' }]);
    assert.ok(element('#announcer').textContent.includes('Burst 2'));
    element('#back-to-top').listeners.click();
    assert.deepEqual(scrolled.slice(-2), [[element('.workspace'), { top: 0, behavior: 'auto' }], [element('#main-content'), { top: 0, behavior: 'auto' }]], 'both scrollers go home: below 680px the workspace scrolls, not main');
    assert.ok(element('#announcer').textContent.includes('workflow tabs'));
    element('#main-content').scrollTop = 300; element('#main-content').listeners.scroll();
    assert.equal(element('#back-to-top').dataset.show, 'true', 'a scrolled main column shows the button');
    element('#main-content').scrollTop = 0; element('#main-content').listeners.scroll();
    assert.equal(element('#back-to-top').dataset.show, 'false');
    element('.workspace').scrollTop = 300; element('.workspace').listeners.scroll();
    assert.equal(element('#back-to-top').dataset.show, 'true', 'a scrolled workspace (narrow layout) shows the button too');
    element('.workspace').scrollTop = 0;

    const exportTab = element('#add-tab');  // the open tab
    element('#workflow-panels').hidden = false;
    exportTab.listeners.click();
    assert.equal(element('#workflow-panels').hidden, true, 'clicking the open tab folds the panel away');
    assert.equal(stored['lumen-panel-collapsed'], '1', 'the folded panel is remembered');
    assert.equal(element('#announcer').textContent, 'Workflow panel collapsed; the contact sheet has the space.');
    exportTab.listeners.click();
    assert.equal(element('#workflow-panels').hidden, false, 'clicking it again brings the panel back');
    assert.equal(stored['lumen-panel-collapsed'], undefined);
    exportTab.listeners.click();
    element('#review-tab').listeners.click();
    assert.equal(element('#workflow-panels').hidden, false, 'another tab always shows its panel');
    assert.equal(element('#review-tab').getAttribute('aria-selected'), 'true');

    const headerButtons = sections().flatMap(section => tree(section.children[0]).filter(node => node.tagName === 'BUTTON').map(node => node.textContent));
    assert.deepEqual(headerButtons, [], 'burst headers carry no per-burst action buttons; Clear and Astro tabs own them');
    return;
  }
  if (scenario === 'remove-cleared') {
    await load();
    const button = element('#remove-cleared');
    assert.equal(clearedLoads, 0, 'counted only when the Clear tab opens');
    selectTab(element('#clear-tab'));
    await new Promise(setImmediate);
    assert.equal(element('#cleared-count').textContent, '3 frames in 1 batch');
    assert.equal(button.disabled, false);
    state.busy = true; updateWorkflow();
    assert.equal(button.disabled, true, 'busy disables it');
    state.busy = false; updateWorkflow();
    cleared = { frames: 1, batches: 0 };
    watchJob(importJob('running', 0.5));
    watchJob(importJob('succeeded', 1, { result: { discovered: 1, imported: 1, updated: 0, skipped: 0, failed: 0 } }));
    await new Promise(setImmediate);
    assert.equal(clearedLoads, 2, 'a finished job refreshes the count on the Clear tab');
    assert.equal(element('#cleared-count').textContent, '1 frame in 0 batches');
    await button.listeners.click();
    assert.deepEqual(clearedPosts, [{}]);
    assert.ok(element('#clear-status').textContent.startsWith('Removed 1 frame'), element('#clear-status').textContent);
    assert.equal(clearedLoads, 3, 'removal refreshes the count');
    assert.equal(element('#cleared-count').textContent, 'None');
    assert.equal(button.disabled, true, 'nothing left to remove');
    selectTab(element('#review-tab'));
    watchJob(importJob('running', 0.5)); watchJob(importJob('succeeded', 1, { result: { discovered: 1, imported: 1, updated: 0, skipped: 0, failed: 0 } }));
    await new Promise(setImmediate);
    assert.equal(clearedLoads, 3, 'other tabs do not count');
    return;
  }
  if (scenario === 'rail-visibility') {
    await load();
    assert.equal(state.selectedGroupId, null);
    assert.equal(element('#merge-count').hidden, true, 'nothing ticked: no merge count');
    assert.equal(element('#merge-batches').hidden, true, 'nothing ticked: no merge button');
    assert.equal(element('#jump-selected').hidden, true, 'no burst selected: no jump');
    assert.ok(!element('#back-to-top').hidden, 'Back to top always applies');
    assert.equal(element('#open-compare').hidden, true, 'nothing marked: no compare');
    const boxes = document.querySelectorAll('.batch-select');
    boxes[0].checked = true; boxes[0].listeners.change();
    assert.equal(element('#merge-count').hidden, false);
    assert.equal(element('#merge-batches').hidden, false, 'one ticked batch shows the merge button');
    assert.equal(element('#merge-batches').disabled, true, 'but one batch is not a merge');
    await document.querySelectorAll('.batch-button')[1].listeners.click();
    assert.equal(element('#jump-selected').hidden, false, 'a selected burst shows Jump to selected');
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    await element('#contact-sheet').listeners.keydown({ key: 'c', metaKey: false, ctrlKey: false, altKey: false, target: card(state.selectedId), preventDefault() {}, stopPropagation() {} });
    assert.equal(element('#open-compare').hidden, false, 'a marked frame shows Compare marked');
    assert.equal(element('#open-compare').disabled, true, 'one marked frame cannot be compared');
    boxes[0].checked = false; boxes[0].listeners.change();
    assert.equal(element('#merge-batches').hidden, true, 'unticking hides it again');
    return;
  }
  if (scenario === 'belongs-with') {
    location.search = '?min_rating=2';
    await load();
    const tree = node => [node, ...(node.children || []).flatMap(tree)];
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const section = id => document.querySelectorAll('[data-burst]').find(item => Number(item.dataset.burst) === id);
    const panel = () => tree(element('#contact-sheet')).find(node => node.className === 'belongs-with') ?? null;
    const rows = () => tree(panel()).filter(node => node.className === 'belongs-row');
    const buttons = () => tree(panel()).filter(node => node.tagName === 'BUTTON');
    const key = (name, id, target = card(id)) => { state.focusedId = id; return element('#contact-sheet').listeners.keydown({ key: name, shiftKey: false, metaKey: false, ctrlKey: false, altKey: false, target, preventDefault() {} }); };
    await key('b', 3);
    assert.deepEqual(belongsGets, ['/api/photos/3/belongs-with?min_rating=2'], 'the request carries the sheet filter');
    assert.equal(panel()?.tagName, 'SECTION');
    assert.equal(panel().getAttribute('aria-label'), 'Belongs with');
    assert.equal(panel().parent, section(3), 'the panel sits in the burst of the focused frame');
    assert.equal(section(3).children.at(-1), panel(), 'after the burst-frames grid');
    assert.ok(tree(panel()).some(node => node.textContent === 'Belongs with\u2026'));
    assert.deepEqual(rows().map(row => tree(row).find(node => node.className === 'belongs-text').textContent.split(' \u00b7 ')[0]), ['Burst 2', 'Burst 1']);
    assert.ok(tree(rows()[0]).some(node => node.tagName === 'IMG' && node.src === '/thumb/2'));
    assert.deepEqual(buttons().map(button => button.textContent), ['Move here', 'Move here']);
    const posts = decisionPosts.length;
    await key('3', 3, buttons()[0]);
    assert.equal(decisionPosts.length, posts, '3 on a Move here button does not rate');
    await key('b', 3);
    assert.equal(panel(), null, 'b again closes the panel');
    belongsIds = [];
    await key('b', 3);
    assert.ok(tree(panel()).some(node => node.textContent === 'No similar bursts within 10 minutes.'));
    await key('Escape', 3);
    assert.equal(panel(), null, 'Escape closes the panel');
    belongsError = 'The Vision helper is out of date. Run scripts/bootstrap.sh.';
    await key('b', 3);
    assert.ok(tree(panel()).some(node => node.textContent === belongsError), 'a 400 shows the server text');
    await key('Escape', 3);
    belongsError = null;
    belongsIds = [2, 1];
    await key('b', 3);
    await key('ArrowRight', 3);
    assert.notEqual(panel(), null, 'a frame of the same burst keeps the panel');
    await key('ArrowLeft', 4);
    await key('ArrowLeft', 3);
    assert.equal(panel(), null, 'focus on another burst closes the panel');
    await key('b', 3);
    const loads = groupLoads;
    await buttons()[0].listeners.click();
    assert.deepEqual(movePosts, [{ url: '/api/photos/3/move', body: { group_id: 2 } }]);
    assert.equal(groupLoads, loads + 1, 'a move reloads the bursts');
    assert.equal(state.selectedGroupId, 2);
    assert.equal(focused, card(3));
    assert.equal(element('#announcer').textContent, 'photo-3.jpg moved to Burst 2');
    await key('b', 3);
    state.busy = true;
    await buttons()[0].listeners.click();
    assert.equal(movePosts.length, 1, 'no move while busy');
    assert.equal(element('#announcer').textContent, 'Wait for the current change to finish.');
    state.busy = false;
    return;
  }
  if (scenario === 'merge-keys') {
    await load();
    const card = id => document.querySelectorAll('.frame').find(item => Number(item.dataset.id) === id);
    const section = id => document.querySelectorAll('[data-burst]').find(item => Number(item.dataset.burst) === id);
    const key = (id, extra = {}) => { state.focusedId = id; return element('#contact-sheet').listeners.keydown({ key: extra.shiftKey ? 'G' : 'g', shiftKey: false, metaKey: false, ctrlKey: false, altKey: false, target: card(id), preventDefault() {}, ...extra }); };
    const marked = () => [...state.mergeSelection].sort();
    await key(1);
    assert.deepEqual(marked(), [1]);
    assert.ok(section(1).classList.contains('marked'), 'a marked burst carries the cyan outline');
    assert.ok(!section(2).classList.contains('marked'));
    assert.equal(document.querySelectorAll('.batch-select')[0].checked, true, 'the rail checkbox follows the key');
    assert.equal(element('#merge-count').textContent, '1 batch selected');
    assert.equal(element('#announcer').textContent, 'Burst 1 marked for merge (1 marked)');
    assert.equal(state.mergeAnchor, 1);
    await key(1);
    assert.deepEqual(marked(), []);
    assert.ok(!section(1).classList.contains('marked'));
    assert.equal(element('#announcer').textContent, 'Burst 1 unmarked (0 marked)');
    assert.equal(state.mergeAnchor, null);
    await key(3, { shiftKey: true });
    assert.deepEqual(marked(), [3], 'Shift+G with no anchor marks just this burst');
    await key(3);
    assert.deepEqual(marked(), []);
    await key(1);
    await key(3, { shiftKey: true });
    assert.deepEqual(marked(), [1, 2, 3]);
    assert.equal(element('#announcer').textContent, '3 bursts marked for merge');
    assert.equal(element('#merge-batches').disabled, false);
    assert.equal(state.mergeAnchor, 3);
    await key(3);
    assert.equal(state.mergeAnchor, 2, 'unmarking the anchor falls back to the latest still marked');
    const input = document.createElement('input');
    input.tagName = 'INPUT';
    await key(1, { target: input });
    assert.deepEqual(marked(), [1, 2], 'G in a text field does nothing');
    return;
  }
  if (scenario === 'merge-batches') {
    await load();
    const button = element('#merge-batches');
    assert.equal(button.disabled, true, 'nothing selected');
    let boxes = document.querySelectorAll('.batch-select');
    assert.equal(boxes.length, 2);
    assert.ok(boxes.every(box => box.getAttribute('aria-label').startsWith('Select Burst')));
    boxes[0].checked = true; boxes[0].listeners.change();
    assert.equal(button.disabled, true, 'one batch is not a merge');
    boxes[1].checked = true; boxes[1].listeners.change();
    assert.equal(button.disabled, false);
    const loadsBefore = groupLoads;
    const mKey = (extra = {}) => document.listeners.keydown({ key: 'm', metaKey: false, ctrlKey: false, altKey: false, target: boxes[1], preventDefault() {}, ...extra });
    await mKey({ target: document.createElement('input') });
    await mKey({ metaKey: true });
    assert.deepEqual(mergePosts, [], 'typing M in a field or with a modifier does not merge');
    await mKey();
    assert.deepEqual(mergePosts, [{ group_ids: [1, 2] }]);
    assert.equal(groupLoads, loadsBefore + 1, 'merge reloads the batches');
    assert.equal(state.selectedGroupId, 1);
    assert.equal(state.selectedId, 1, 'the merged batch is selected');
    assert.equal(document.querySelectorAll('.batch-button').length, 1);
    boxes = document.querySelectorAll('.batch-select');
    assert.equal(boxes.length, 1);
    assert.equal(boxes[0].checked, false, 'selection is cleared after the merge');
    assert.equal(element('#merge-batches').disabled, true);
    assert.ok(element('#announcer').textContent.includes('Merged 2 batches'), element('#announcer').textContent);
    return;
  }
  await inspect(state.groups.flatMap(item => item.photos).find(item => item.id === 2));
  assert.equal(state.selectedGroupId, scenario === 'merge' ? 2 : 1);
  element('#export-tab').listeners.click();
  assert.equal(state.selectedId, 2, 'changing tabs must preserve the selected photo');
  element('#composition-advice').textContent = 'Old advice';
  const requestBeforePhotoChange = state.compositionRequest;
  await inspect(state.groups.flatMap(item => item.photos).find(item => item.id === 1));
  assert.ok(state.compositionRequest > requestBeforePhotoChange, 'a photo change must invalidate composition operations');
  assert.equal(element('#composition-advice').textContent, '');
  await inspect(state.groups.flatMap(item => item.photos).find(item => item.id === 2));
  await loadComposition();
  assert.equal(state.selectedId, 2, 'loading crops must preserve the selected photo');
  assert.equal(state.composition.photo_id, 2);
  let cards = element('#primary-crops').children;
  let originalAction = cards[0].children.at(-1);
  let cropAction = cards[1].children.at(-1);
  assert.equal(originalAction.getAttribute('aria-label'), 'Keep Original, Original ratio');
  assert.equal(cropAction.getAttribute('aria-label'), 'Use Centered fallback crop, 1:1');
  await cropAction.listeners.click();
  assert.deepEqual(cropMutations, [{ url: '/api/photos/2/crop', body: { candidate_id: cropId } }]);
  cards = element('#primary-crops').children;
  assert.ok(cards[1].children.find(child => child.className === 'crop-marker').textContent.includes('Current choice'));
  assert.equal(cards[1].children.at(-1).disabled, true);
  originalAction = cards[0].children.at(-1);
  await originalAction.listeners.click();
  assert.deepEqual(cropMutations[1], { url: '/api/photos/2/crop/clear', body: {} });
  assert.ok(element('#primary-crops').children[0].children.find(child => child.className === 'crop-marker').textContent.includes('Current choice'));

  reviewMode = 'failure';
  await element('#ask-composition-ai').listeners.click();
  assert.ok(element('#compose-status').textContent.includes('Manual crop choices still work.'));
  assert.equal(element('#primary-crops').children[1].children.at(-1).disabled, false);
  reviewMode = 'success';

  const oldCropAction = element('#primary-crops').children[1].children.at(-1);
  const reviewsBeforeStale = compositionReviews.length;
  state.selectedId = 1;
  updateWorkflow();
  assert.equal(element('#ask-composition-ai').disabled, true, 'stale AI advice must be disabled');
  await oldCropAction.listeners.click();
  assert.equal(cropMutations.length, 2, 'a stale card must not mutate the newly selected photo');
  await element('#ask-composition-ai').listeners.click();
  assert.equal(compositionReviews.length, reviewsBeforeStale, 'stale candidates must not be sent for AI review of a new photo');
  state.selectedId = 2;
  await element('#ask-composition-ai').listeners.click();
  assert.equal(compositionReviews.at(-1), '/api/photos/2/composition-review');
  assert.equal(cropMutations.length, 2, 'AI advice must never select a crop');
  assert.ok(element('#composition-advice').textContent.includes('Keep the context.'));

  activeCrop = { candidate_id: cropId };
  deferCropLoads = true;
  const olderLoad = loadComposition();
  const newerLoad = loadComposition();
  assert.equal(state.composition, null, 'a new load must invalidate the displayed candidate state');
  assert.equal(element('#compose-workspace').hidden, true);
  await new Promise(setImmediate);
  pendingCropLoads[1](cropPayload(activeCrop));
  await newerLoad;
  pendingCropLoads[0](cropPayload(null));
  await olderLoad;
  assert.equal(state.composition.active_crop.candidate_id, cropId, 'an older same-photo load must not replace newer state');
  deferCropLoads = false;

  deferReviews = true;
  const oldReview = askCompositionAI();
  await new Promise(setImmediate);
  const refresh = loadComposition();
  pendingReviews[0]({ candidate_id: cropId, rationale: 'Stale advice.', confidence: 1 });
  await Promise.all([oldReview, refresh]);
  assert.equal(state.recommendedCropId, null, 'a new load must invalidate an older AI review');
  assert.equal(element('#composition-advice').textContent, '');
  deferReviews = false;

  reviewMode = 'mismatch';
  const beforeMismatchReload = cropLoads;
  await askCompositionAI();
  assert.equal(cropLoads, beforeMismatchReload + 1, 'an unknown recommendation must reload candidates');
  assert.equal(state.recommendedCropId, null);
  reviewMode = 'success';

  state.selectedId = 2;
  groups = scenario === 'split' ? [group(1, [1]), group(2, [2])] : scenario === 'merge' ? [group(3, [1, 2])] : [group(1, [1])];
  await load();
  if (scenario === 'missing') {
    assert.equal(state.selectedId, null);
    assert.equal(state.selectedGroupId, null);
    assert.equal(element('#group-cleanup-count').textContent, 'No batch selected · 0 frames');
    assert.equal(element('#remove-group').disabled, true);
    assert.equal(element('#export-jpegs').disabled, true);
  } else {
    const id = scenario === 'split' ? 2 : 3;
    assert.equal(state.selectedId, 2);
    assert.equal(state.selectedGroupId, id, 'selected batch must follow the selected photo');
    assert.equal(element('#group-cleanup-count').textContent, scenario === 'split' ? 'Burst 2 · 1 frame' : 'Burst 1 · 2 frames');
    assert.equal(element('#remove-group').disabled, false);
    const batches = document.querySelectorAll('.batch-button');
    assert.deepEqual(batches.map(item => item.getAttribute('aria-pressed')), scenario === 'split' ? ['false', 'true'] : ['true']);
    await element('#remove-group').listeners.click();
    assert.deepEqual(removals, ['/api/groups/' + id + '/remove']);
  }
})()
`;
let finished = false;  // Timers are stubbed, so a never-settling await would otherwise exit 0 with assertions skipped.
process.on('exit', () => { if (!finished) { console.error('scenario did not finish'); process.exitCode = 1; } });
vm.runInNewContext(harness + fs.readFileSync(process.argv[1], 'utf8') + regression, {
  assert: require('node:assert/strict'), URLSearchParams, AbortController, setImmediate, scenario: process.argv[2], apiBase: process.argv[3], httpFetch: globalThis.fetch,
}).then(() => { finished = true; }, error => { finished = true; console.error(error); process.exitCode = 1; });
"""
        app = Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js"
        result = subprocess.run(["node", "-e", script, str(app), scenario, self.base], capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_javascript_decisions_update_cards_in_place_and_keeper_count(self):
        self.run_javascript_cleanup_regression("decisions")

    def test_filter_bar_is_one_row_without_apply_and_folds_the_rest(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        form = by_id["filter-form"]
        rows = [node for node in parser.nodes if form in node["parents"] and "filter-row" in node["attrs"].get("class", "")]
        self.assertEqual(2, len(rows))
        self.assertIs(form, rows[0]["parents"][-1], "the first row is in view")
        self.assertIs(by_id["filter-more"], rows[1]["parents"][-1], "the second row folds under More filters")
        for name in ("filter-text", "expand-search", "filter-status", "filter-rating", "reset-filters"):
            self.assertIn(rows[0], by_id[name]["parents"], f"{name} sits on the first row")
        for name in ("filter-from", "filter-to", "filter-camera", "filter-tagged"):
            self.assertIn(rows[1], by_id[name]["parents"], f"{name} sits on the second row")
        heading = by_id["contact-heading"]["parents"][-1]
        for name in ("tile-size", "open-compare", "shortcuts-button"):
            self.assertIn(heading, by_id[name]["parents"], f"{name} sits in the heading row, apart from the filters")
        self.assertEqual(["filter-more"], [node["attrs"].get("id") for node in parser.nodes if node["tag"] == "details" and form in node["parents"]], "one fold, for the second row")
        self.assertFalse(any(node["tag"] == "button" and node["attrs"].get("type") == "submit" and form in node["parents"] for node in parser.nodes), "no Apply button")
        self.run_javascript_cleanup_regression("filter-live")

    def test_javascript_filters_write_url_group_days_and_page_frames(self):
        self.run_javascript_cleanup_regression("filters")

    def test_javascript_reload_resumes_last_selected_frame(self):
        self.run_javascript_cleanup_regression("resume")

    def test_javascript_reload_forgets_a_frame_that_is_gone(self):
        self.run_javascript_cleanup_regression("resume-gone")

    def test_about_dialog_opens_from_the_version_and_credits_the_data_and_tools(self):
        html = (Path(__file__).parent.parent / "src/lumen/static/index.html").read_text()
        self.assertIn('<button type="button" class="subtitle version" id="app-version" aria-haspopup="dialog"', html)
        self.assertIn('<dialog id="about" aria-labelledby="about-heading">', html)
        for needle in ("Made by Nasir David", "Jahan Interactive Pty Ltd", "MIT License", "geonames.org", "CC BY 4.0", "naturalearthdata.com", "openstreetmap.org/copyright", "ODbL", "darktable.org", "siril.org", "exiftool.org", "python-pillow.org", "github.com/jundot/omlx"):
            self.assertIn(needle, html, f"the credits name {needle}")
        self.run_javascript_cleanup_regression("about")

    def test_javascript_expand_search_posts_the_query_and_applies_the_or_text(self):
        self.run_javascript_cleanup_regression("expand-search")

    def test_javascript_find_input_filters_and_inspector_shows_match_reasons(self):
        self.run_javascript_cleanup_regression("find")

    def test_javascript_rail_toggle_hides_the_batch_list_and_remembers_it(self):
        self.run_javascript_cleanup_regression("rail-toggle")
        self.run_javascript_cleanup_regression("rail-remembered")

    def test_javascript_rail_strip_reopens_the_rail_at_models_or_batches(self):
        self.run_javascript_cleanup_regression("rail-strip")

    def test_javascript_filter_fold_opens_and_counts_when_a_folded_filter_is_set(self):
        self.run_javascript_cleanup_regression("filter-fold")

    def test_rail_has_no_find_and_the_filter_bar_folds_its_second_row(self):
        html = (Path(__file__).parent.parent / "src/lumen/static/index.html").read_text()
        self.assertNotIn('id="find"', html, "the rail find was the text filter under another name")
        self.assertIn('<details id="filter-more">', html)
        self.assertIn('<summary><span id="filter-more-label">More filters</span></summary>', html)
        self.assertNotIn('id="refine-fold"', html, "Refine previews lives under More filters")
        self.assertIn('id="rail-toggle" class="secondary" aria-expanded="true" aria-controls="batch-rail"', html)
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        fold = by_id["filter-more"]
        for name in ("filter-from", "filter-camera", "filter-export-failed", "refine-previews", "refine-status"):
            self.assertIn(fold, by_id[name]["parents"], f"{name} folds under More filters")
        for name in ("filter-text", "filter-status", "filter-rating", "reset-filters"):
            self.assertNotIn(fold, by_id[name]["parents"], f"{name} stays in view")
        js = (Path(__file__).parent.parent / "src/lumen/static/app.js").read_text()
        self.assertNotIn("'#find'", js)
        self.assertIn("lumen-rail-hidden", js)

    def test_javascript_all_rejected_burst_explains_no_keeper_and_offers_pick(self):
        self.run_javascript_cleanup_regression("all-rejected")

    def test_javascript_burst_gap_keeps_focus_and_coalesces_steps(self):
        self.run_javascript_cleanup_regression("burst-gap")

    def test_javascript_culling_keys_move_focus_and_decide_in_place(self):
        self.run_javascript_cleanup_regression("culling-keys")

    def test_javascript_compare_syncs_panes_and_decides_in_place(self):
        self.run_javascript_cleanup_regression("compare")

    def test_javascript_loupe_opens_on_enter_pans_and_returns_focus(self):
        self.run_javascript_cleanup_regression("loupe")

    def test_javascript_loupe_filmstrip_steps_with_brackets(self):
        self.run_javascript_cleanup_regression("loupe-strip")

    def test_javascript_frame_view_gathers_inspector_and_crops(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        for gone in ("compose-tab", "compose-panel"):
            self.assertNotIn(gone, by_id)
        self.assertFalse(any("inspector" in node["attrs"].get("class", "").split() for node in parser.nodes))
        loupe = by_id["loupe"]
        order = ["loupe-viewport", "loupe-full", "inspection", "compose-workspace", "compose-status", "loupe-export", "close-loupe"]
        for name in order:
            self.assertIn(loupe, by_id[name]["parents"], f"{name} lives in the frame view")
            self.assertFalse(any(node["tag"] == "form" for node in by_id[name]["parents"]), f"{name} sits outside any form")
        self.assertEqual(order, sorted(order, key=lambda name: parser.nodes.index(by_id[name])), "tab order runs viewport, zoom, right column, Close")
        full = by_id["loupe-full"]
        self.assertEqual(("button", "button", "false", "Full size"), (full["tag"], full["attrs"].get("type"), full["attrs"].get("aria-pressed"), full["text"].strip()))
        self.assertEqual(("button", "Export this frame"), (by_id["loupe-export"]["tag"], by_id["loupe-export"]["text"].strip()))
        self.assertEqual("export-availability", by_id["loupe-export"]["attrs"].get("aria-describedby"), "a disabled export says why")
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertRegex(styles, r"#loupe\[open\] \{[^}]*grid-template-columns: minmax\(0, 2fr\) minmax\(0, 1fr\)")  # the viewport keeps two thirds
        self.run_javascript_cleanup_regression("frame-view")

    def test_ai_buttons_share_grammar_and_one_availability_line(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        labels = {
            "assist-keepers": "Tag, scan and caption keepers", "tag-keepers": "Tag keepers",
            "tag-all": "Tag every untagged frame", "scan-rejects": "Scan keepers for problems",
            "triage-astro": "Triage lights", "expand-search": "Expand search",
            "ask-composition-ai": "Suggest a crop", "develop-ask": "Suggest settings",
            "write-digest": "Write today's digest",
        }
        for name, label in labels.items():
            node = by_id[name]
            self.assertIn("ai", node["attrs"].get("class", "").split(), name)
            line = "frame-ai-availability" if by_id["loupe"] in node["parents"] else "ai-availability"
            self.assertEqual(line, node["attrs"].get("aria-describedby"), name)
            self.assertEqual(label, " ".join(node["text"].split()).partition(" (")[0], name)
        self.assertEqual("Tag keepers (0)", by_id["tag-keepers"]["text"].strip(), "the count is the bare number")
        lines = {name for name in by_id if name.endswith("-availability")}
        self.assertEqual({"ai-availability", "frame-ai-availability", "export-availability", "refine-availability", "astro-availability"}, lines)
        panel = next(node for node in parser.nodes if "frame-panel" in node["attrs"].get("class", "").split())
        first = next(node for node in parser.nodes if node["parents"] and node["parents"][-1] is panel)
        self.assertEqual("frame-ai-availability", first["attrs"].get("id"), "the not-loaded line leads the frame panel")
        self.assertNotIn("develop-export", by_id)
        self.assertEqual(1, html.count('id="loupe-export"'))
        export = by_id["loupe-export"]
        self.assertIn(by_id["loupe"], export["parents"])
        for tab_panel in ("frame-panel", "crop-panel", "develop-panel", "exif-panel"):
            self.assertNotIn(by_id[tab_panel], export["parents"], "the export sits in the dialog footer, under every tab")
        self.assertGreater(parser.nodes.index(export), parser.nodes.index(by_id["exif-panel"]))
        self.assertNotIn("hidden", by_id["loupe-export-options"]["attrs"], "the options show on every frame tab")
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertIn('button.ai::before { content: "\u2726 "; color: var(--cyan); }', styles)
        self.assertIn("button.ai:not(.secondary)::before { color: var(--black); }", styles)

    def test_javascript_frame_view_ignores_stale_frame_responses(self):
        self.run_javascript_cleanup_regression("frame-view-race")

    def test_javascript_frame_view_full_size_toggle(self):
        self.run_javascript_cleanup_regression("frame-view-full")

    def test_develop_controls_match_the_server_ranges(self):
        """A slider that offers a value the server rejects is a 400 the photographer cannot explain."""
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        panel = by_id["develop-panel"]
        for key, (low, high) in DEVELOP_RANGES.items():
            for node in (by_id[f"develop-{key}"], by_id[f"develop-{key}-value"]):
                self.assertIn(panel, node["parents"], f"{key} lives in the Develop panel")
                self.assertEqual((float(low), float(high)), (float(node["attrs"]["min"]), float(node["attrs"]["max"])), key)
                self.assertGreater(float(node["attrs"]["step"]), 0, key)
            self.assertEqual("range", by_id[f"develop-{key}"]["attrs"]["type"])
            self.assertEqual(("number", "not set"), (by_id[f"develop-{key}-value"]["attrs"]["type"],
                                                     by_id[f"develop-{key}-value"]["attrs"]["placeholder"]),
                             "an unset field shows that it is unset, never a value the file did not choose")
            self.assertEqual("Reset", by_id[f"develop-{key}-reset"]["text"].strip())
        self.assertEqual(5, len([node for node in parser.nodes if node["attrs"].get("class") == "curve-point"]),
                         "five curve points, each keyboard reachable")
        for node in (node for node in parser.nodes if node["attrs"].get("class") == "curve-point"):
            self.assertEqual(("slider", "0"), (node["attrs"].get("role"), node["attrs"].get("tabindex")))
        summaries = [" ".join(node["text"].split()) for node in parser.nodes if node["tag"] == "summary" and panel in node["parents"]]
        # The suggestion panel is not a develop control, so it sits above them all rather than in
        # their order: it is where a photographer who cannot read the histogram yet starts.
        self.assertEqual(["Where to start", "Brightness", "White Balance", "Contrast", "Sharpness",
                          "Lens Correction", "Noise Reduction", "How this works", "Straighten"], summaries,
                         "IEDT's order, after the suggestion; Straighten is per frame, below the burst buttons")
        # Every flag in DEVELOP_FLAGS needs a control, or the server accepts a setting the
        # panel cannot reach.
        for flag in DEVELOP_FLAGS:
            node = by_id[f"develop-{flag}"]
            self.assertIn(panel, node["parents"], f"{flag} lives in the Develop panel")
            self.assertEqual("checkbox", node["attrs"]["type"], flag)
        modes = [node["attrs"]["value"] for node in parser.nodes
                 if node["attrs"].get("name") == "develop-nr-mode"]
        self.assertEqual(["auto", "off", "manual"], modes, "auto first: it is what an untouched frame is")
        self.assertIn(by_id["export-controls"], by_id["export-keep-original"]["parents"])
        self.assertIn(by_id["loupe"], by_id["loupe-keep-original"]["parents"])
        self.assertNotIn(by_id["develop-panel"], by_id["loupe-keep-original"]["parents"])  # the frame view's one export honours it, so the dialog footer shows it
        for name in ("export-keep-original", "loupe-keep-original"):
            self.assertEqual("checkbox", by_id[name]["attrs"]["type"])
            label = next(node for node in parser.nodes if node["tag"] == "label" and node["attrs"].get("for") == name)
            self.assertEqual("Also export the untouched version", " ".join(label["text"].split()))

    def test_javascript_develop_tab_sends_only_touched_fields(self):
        self.run_javascript_cleanup_regression("develop")

    def test_javascript_develop_straighten_group(self):
        self.run_javascript_cleanup_regression("develop-straighten")

    def test_javascript_develop_draw_horizon(self):
        self.run_javascript_cleanup_regression("develop-draw-horizon")

    def test_develop_draw_horizon_markup(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        draw = by_id["develop-straighten_deg-draw"]
        self.assertIn(by_id["develop-panel"], draw["parents"])
        self.assertEqual(("button", "button", "false", "Draw horizon"),
                         (draw["tag"], draw["attrs"].get("type"), draw["attrs"].get("aria-pressed"), draw["text"].strip()))
        order = [parser.nodes.index(by_id[f"develop-straighten_deg-{name}"]) for name in ("auto", "draw", "reset")]
        self.assertEqual(sorted(order), order, "between Auto and Reset")
        overlay = by_id["straighten-overlay"]
        self.assertIn(by_id["loupe-viewport"], overlay["parents"])
        self.assertEqual("true", overlay["attrs"].get("aria-hidden"), "the grid is purely visual")
        self.assertIn("hidden", overlay["attrs"])
        self.assertIn(overlay, by_id["straighten-line"]["parents"])
        hint = by_id["develop-straighten_deg-hint"]
        self.assertIn(by_id["develop-panel"], hint["parents"])
        self.assertNotIn("aria-live", hint["attrs"], "the announcer is the one spoken channel")
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertIn('#develop-straighten_deg-draw[aria-pressed="true"]', styles, "draw mode shows as pressed")

    def test_develop_straighten_group_sits_after_the_burst_buttons(self):
        """The angle is set per frame, so its group sits below Apply to every frame, outside what the copy covers."""
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        group = by_id["develop-straighten"]
        self.assertEqual("details", group["tag"])
        self.assertIn(by_id["develop-panel"], group["parents"])
        at = parser.nodes.index
        self.assertLess(at(by_id["develop-reset-all"]), at(group))
        self.assertLess(at(by_id["develop-apply-group"]), at(group))
        for name in ("develop-straighten_deg", "develop-straighten_deg-value", "develop-straighten_deg-auto",
                     "develop-straighten_deg-draw", "develop-straighten_deg-reset", "develop-straighten_deg-megapixels",
                     "develop-straighten_deg-hint", "develop-straighten_deg-note"):
            self.assertIn(group, by_id[name]["parents"], name)
        kids = [node for node in parser.nodes if node["parents"] and node["parents"][-1] is group]
        self.assertEqual(["summary", "p"], [node["tag"] for node in kids[:2]])
        self.assertEqual("Set per frame; not copied to the burst.", kids[1]["text"].strip())

    def test_javascript_develop_tab_is_disabled_when_the_original_is_offline(self):
        self.run_javascript_cleanup_regression("develop-offline")

    def test_javascript_frame_view_crop_draw(self):
        css = (Path(__file__).parent.parent / "src/lumen/static/styles.css").read_text()
        self.assertIn("#loupe-viewport img.fit { max-width: 100%; max-height: calc(var(--loupe-h) - 2px); }", css, "the frame view shows its preview whole")
        self.run_javascript_cleanup_regression("crop-draw")

    def test_javascript_frame_view_crop_manual_card(self):
        self.run_javascript_cleanup_regression("crop-manual-card")

    def test_javascript_frame_tabs_split_the_right_column(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        tablist = by_id["frame-tabs"]
        self.assertEqual("tablist", tablist["attrs"].get("role"))
        self.assertIn(by_id["loupe"], tablist["parents"])
        for tab, panel, selected, contents in (
            ("frame-tab", "frame-panel", "true", ["inspection"]),
            ("crop-tab", "crop-panel", "false", ["crop-lock", "primary-crops", "ask-composition-ai"]),
            ("develop-tab", "develop-panel", "false", ["develop-curve", "develop-curve-reset", "develop-exposure_ev", "develop-exposure_ev-value",
                                                       "develop-exposure_ev-reset", "develop-reset-all", "develop-apply-group"]),
            ("exif-tab", "exif-panel", "false", ["exif-fields", "exif-status"]),
        ):
            self.assertIn(tablist, by_id[tab]["parents"])
            self.assertEqual(("tab", panel, selected), (by_id[tab]["attrs"].get("role"), by_id[tab]["attrs"].get("aria-controls"), by_id[tab]["attrs"].get("aria-selected")))
            self.assertEqual(("tabpanel", tab), (by_id[panel]["attrs"].get("role"), by_id[panel]["attrs"].get("aria-labelledby")))
            for name in contents:
                self.assertIn(by_id[panel], by_id[name]["parents"], f"{name} lives in {panel}")
        self.assertIn("hidden", by_id["crop-panel"]["attrs"])
        self.assertIn('<label for="crop-lock">Crop lock</label>', html, "the label matches the README")
        self.assertNotIn(by_id["crop-panel"], by_id["close-loupe"]["parents"])
        self.assertNotIn(by_id["frame-panel"], by_id["close-loupe"]["parents"])
        for name in ("loupe-keep-original", "loupe-dated-folder"):
            self.assertIn(by_id["loupe-export-options"], by_id[name]["parents"])
        self.run_javascript_cleanup_regression("frame-tabs")

    def test_compare_and_loupe_dialogs_have_labeled_viewports_and_actions(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        opener = by_id["open-compare"]
        self.assertEqual(("button", "button"), (opener["tag"], opener["attrs"].get("type")))
        self.assertIn("disabled", opener["attrs"])
        self.assertTrue(any(node["attrs"].get("class") == "section-heading" for node in opener["parents"]))
        for name in ("compare", "loupe"):
            dialog = by_id[name]
            self.assertEqual("dialog", dialog["tag"])
            self.assertTrue(by_id[dialog["attrs"]["aria-labelledby"]]["text"].strip())
        form = next(node for node in parser.nodes if node["tag"] == "form" and by_id["compare"] in node["parents"])
        self.assertEqual("dialog", form["attrs"].get("method"))
        viewports = ["compare-left-viewport", "compare-right-viewport", "loupe-viewport"]
        for name in viewports:
            viewport = by_id[name]
            self.assertEqual("0", viewport["attrs"].get("tabindex"))
            self.assertIn("loupe-viewport", viewport["attrs"].get("class", ""))
            self.assertTrue(viewport["attrs"].get("aria-label"))
            self.assertIn(by_id["compare" if name.startswith("compare") else "loupe"], viewport["parents"])
        for side in ("left", "right"):
            pane = by_id[f"compare-{side}"]
            self.assertTrue(pane["attrs"].get("aria-label"))
            self.assertIn(pane, by_id[f"compare-{side}-viewport"]["parents"])
            self.assertEqual("dl", by_id[f"compare-{side}-details"]["tag"])
            for action, text in (("pick", "Pick as best"), ("flag", "Flag"), ("reject", "Reject")):
                button = by_id[f"compare-{side}-{action}"]
                self.assertEqual(("button", "button", text), (button["tag"], button["attrs"].get("type"), button["text"].strip()))
                self.assertIn(pane, button["parents"])
            rating = by_id[f"compare-{side}-rating"]
            self.assertEqual("select", rating["tag"])
            self.assertTrue(any(node["tag"] == "label" and node["attrs"].get("for") == f"compare-{side}-rating" and node["text"].strip() for node in parser.nodes))
        for name, text, dialog in (("swap-compare", "Swap sides", "compare"), ("close-compare", "Close", "compare"), ("close-loupe", "Close", "loupe")):
            self.assertEqual(("button", text), (by_id[name]["tag"], by_id[name]["text"].strip()))
            self.assertIn(by_id[dialog], by_id[name]["parents"])
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertRegex(styles, r"\.loupe-viewport\s*\{[^}]*overflow:\s*auto")
        self.assertRegex(styles, r"@media \(max-width: 680px\)\s*\{[^@]*\.compare-grid\s*\{\s*grid-template-columns:\s*1fr")

    def test_panels_lead_with_one_line_and_fold_the_rest(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        leads = {
            "add-panel": "Copy a memory card with verification, or add photos already on a drive. Originals are never moved, renamed or changed.",
            "review-panel": "The fast model looks for technical failures in keepers. Nothing is rejected until you choose Reject.",
            "assist-panel": "Tags, a problem scan and a caption for every keeper that lacks them. Already finished work is skipped.",
            "export-panel": "sRGB JPEGs with camera EXIF, caption, keywords and rating. Only Full resolution keeps GPS.",
            "clear-panel": "Camera originals and finished exports remain. Working files move to recoverable library trash.",
        }
        def children(parent):
            return [node for node in parser.nodes if node["parents"] and node["parents"][-1] is parent]
        def how(parent):
            return [node for node in children(parent) if node["tag"] == "details" and node["attrs"].get("class") == "how"]
        for panel_id, line in leads.items():
            with self.subTest(panel=panel_id):
                panel = by_id[panel_id]
                kids = children(panel)
                self.assertEqual(["h2", "p"], [node["tag"] for node in kids[:2]], "the heading, then the one line")
                self.assertEqual(("lead", line), (kids[1]["attrs"].get("class"), " ".join(kids[1]["text"].split())))
                # Review's old paragraph became its lead and a Shortcuts row, so nothing is left to fold.
                # Add photos folds inside each of its two sources instead, beside that source's controls.
                expected = 0 if panel_id in ("review-panel", "add-panel") else 1
                folds = how(panel)
                self.assertEqual(expected, len(folds))
                if folds:
                    self.assertIs(kids[2], folds[0], "the fold sits right under the line")
        for section in ("ingest-panel", "import-panel"):
            folds = how(by_id[section])
            self.assertEqual(1, len(folds), section)
            self.assertIs(children(by_id[section])[1], folds[0], "under the section's heading")
        for fold in (node for node in parser.nodes if node["attrs"].get("class") == "how"):
            summary = children(fold)[0]
            self.assertEqual(("summary", "How this works"), (summary["tag"], summary["text"].strip()))
        self.assertFalse([node for node in parser.nodes if "terms" in node["attrs"].get("class", "").split()], "the glossary is gone")
        # Astro keeps its left column on one screen: the heading, Siril's one line, then the fold holding the lead.
        astro = children(by_id["astro-panel"])
        self.assertEqual(["h2", "p", "details"], [node["tag"] for node in astro[:3]])
        self.assertEqual("astro-availability", astro[1]["attrs"].get("id"))
        self.assertEqual("how", astro[2]["attrs"].get("class"))
        text = " ".join(astro[2]["text"].split())
        for sentence in ("Stacks the selected batch with one reviewed Siril script. Camera originals are never changed.",
                         "exposures of a second or longer is listed as a sequence", "joins its lights' burst as the pick",
                         "linear 16-bit TIFF", "Remove TIFF frees", "a different brightness needs a new stack"):
            self.assertIn(sentence, text)
        for gone in ("Prepare", "Run stack", "confirm the batch"):
            self.assertNotIn(gone, text)
        develop = [node for node in parser.nodes if node["attrs"].get("class") == "how" and by_id["develop-panel"] in node["parents"]]
        self.assertEqual(1, len(develop), "one fold for the Develop panel's explanations")
        text = " ".join(develop[0]["text"].split())
        for sentence in ("A spike at either edge is clipping.", "Nothing is saved until you leave the tab",
                         "frame's own neutral", "Sharpness is the decoder's own", "Auto leaves the file's own baseline alone.",
                         "Apply gives every other frame in this burst"):
            self.assertIn(sentence, text)
        self.assertNotIn("nudge it with the arrow keys", html)
        self.assertNotIn("to move between rows", html)
        legend = [node for node in parser.nodes if by_id["shortcuts"] in node["parents"]]
        rows = [(" ".join(node["text"].split())) for node in legend if node["tag"] in ("dt", "dd")]
        for row in ("X K ↑ ↓", "In Review, with a row's button focused: reject, keep, previous or next row",
                    "↑ ↓ ← → on a curve point", "Nudge the tone curve point"):
            self.assertIn(row, rows)
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertRegex(styles, r"\.lead \{[^}]*color: var\(--muted\)")
        self.assertRegex(styles, r"\.how summary[^{]*\{[^}]*min-height: 44px")

    def test_index_has_shortcuts_button_and_readable_legend_without_reserved_modifiers(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        self.assertEqual(("button", "button"), (by_id["shortcuts-button"]["tag"], by_id["shortcuts-button"]["attrs"].get("type")))
        self.assertEqual("dialog", by_id["shortcuts"]["tag"])
        legend = [node for node in parser.nodes if by_id["shortcuts"] in node["parents"]]
        self.assertTrue(any(node["tag"] == "dl" for node in legend))
        terms = [node for node in legend if node["tag"] == "dt"]
        keys = [node["text"].strip() for node in legend if node["tag"] == "kbd"]
        self.assertGreaterEqual(len(terms), 8)
        for key in ("P", "X", "F", "U", "C", "0", "5", "Home", "End", "[", "]", "←", "→"):
            self.assertIn(key, keys)
        for text in ("Previous or next frame in the frame view; at full size the arrows pan instead", "Open the frame view", "Close compare or the frame view", "Full size on or off in the frame view"):
            self.assertTrue(any(node["tag"] == "dd" and node["text"].strip() == text for node in legend), text)
        self.assertIn("Z", keys)
        for key in keys:
            self.assertTrue(len(key) == 1 or key in {"Home", "End", "Page Up", "Page Down", "Enter", "Space", "Esc", "Shift"}, key)
        for key in ("Enter", "Esc"):
            self.assertIn(key, keys)
        for term in terms:
            # Shift is the only modifier: the browser and macOS keep Cmd, Ctrl and Option for themselves.
            self.assertNotRegex(term["text"], r"Cmd|Ctrl|Option|Command|Control|Alt|[⌘⌥⌃]")
            self.assertNotRegex(term["text"].replace("Shift+", ""), r"Shift|\+")
        self.assertTrue(any(node["tag"] == "dd" and node["text"].strip() for node in legend))

    def test_decision_and_rating_routes_validate_strictly_and_hide_rejected_by_default(self):
        def photo_state():
            code, payload = self.get_json("/api/photos/1")
            self.assertEqual(200, code)
            return payload["photo"]["decision"], payload["photo"]["rating"]

        invalid = [
            ("decision", {}), ("decision", {"decision": "maybe"}), ("decision", {"decision": None}),
            ("decision", {"decision": "FLAG"}), ("decision", {"decision": "flag", "rating": 1}), ("decision", {"rating": 3}),
            ("rating", {}), ("rating", {"rating": True}), ("rating", {"rating": 6}), ("rating", {"rating": -1}),
            ("rating", {"rating": 2.0}), ("rating", {"rating": "3"}), ("rating", {"rating": 3, "decision": "flag"}),
        ]
        for route, payload in invalid:
            with self.subTest(route=route, payload=payload):
                code, body = self.post_json(f"/api/photos/1/{route}", payload)
                self.assertEqual(400, code)
                self.assertIsInstance(body["error"], str)
                self.assertEqual(("none", 0), photo_state())
        for route, payload in (("decision", {"decision": "flag"}), ("rating", {"rating": 2})):
            code, body = self.post_json(f"/api/photos/99999/{route}", payload)
            self.assertEqual((400, {"error": "unknown photo ID: 99999"}), (code, body))
            code, _ = self.post_json(f"/api/photos/1/{route}", payload, headers={"Origin": "http://evil.example"})
            self.assertEqual(403, code)
        self.assertEqual(("none", 0), photo_state())

        with Library(Settings(library_dir=self.root / "library")) as library:
            group_id = library.list_groups()[0]["id"]
        code, body = self.post_json("/api/photos/1/decision", {"decision": "reject"})
        self.assertEqual((200, {"photo_id": 1, "decision": "reject", "rating": 0, "group_id": group_id, "automatic_pick_id": 1}), (code, body))
        code, body = self.post_json("/api/photos/1/rating", {"rating": 3})
        self.assertEqual((200, 3), (code, body["rating"]))
        self.assertEqual(("reject", 3), photo_state())

        code, hidden = self.get_json("/api/groups")
        self.assertEqual((200, 1, 1), (code, hidden["rejected_count"], hidden["photo_count"]))
        self.assertEqual([(group_id, [], 1, 1)], [(group["id"], group["photos"], group["frame_count"], group["rejected_count"])
                                                 for group in hidden["groups"]], "an all-rejected group stays listed with its counts")
        code, shown = self.get_json("/api/groups?show_rejected=1")
        self.assertEqual(200, code)
        photo = shown["groups"][0]["photos"][0]
        self.assertEqual(("reject", 3, 1), (photo["decision"], photo["rating"], shown["rejected_count"]))
        self.assertFalse({"path", "fingerprint", "preview_path"} & photo.keys())
        self.assertNotIn(str(self.root), json.dumps(shown))
        self.post_json("/api/photos/1/decision", {"decision": "none"})
        code, restored = self.get_json("/api/groups")
        self.assertEqual((1, 0, 1, 0), (len(restored["groups"][0]["photos"]), restored["rejected_count"],
                                        restored["groups"][0]["frame_count"], restored["groups"][0]["rejected_count"]))

    def test_groups_report_match_reasons_only_when_text_filter_is_set(self):
        with Library(Settings(library_dir=self.root / "library")) as library:  # setUp already imported photo 1
            library.catalog.save_tags(1, {"description": "d", "subjects": ["ice"], "caption": "Ice floe"}, "m")
        plain = self.get_json("/api/groups")[1]["groups"][0]["photos"][0]
        self.assertEqual([], plain["matched"])
        found = self.get_json("/api/groups?text=ice")[1]["groups"][0]["photos"][0]
        self.assertEqual(["keyword: ice", "caption"], found["matched"])
        self.assertEqual([], self.get_json("/api/groups?text=zodiac")[1]["groups"])

    def test_groups_filters_round_trip_and_reject_invalid_repeated_or_inverted_params_publicly(self):
        with Library(Settings(library_dir=self.root / "library")) as library:
            ids, _ = seed_filter_photos(library.catalog)
            original = library.catalog.list_photos()[0]
        names = {photo_id: name for name, photo_id in ids.items()} | {original.id: "original"}

        def shown(query):
            code, payload = self.get_json("/api/groups" + query)
            self.assertEqual(200, code, payload)
            self.assertNotIn(str(self.root), json.dumps(payload))
            return payload, sorted(names[photo["id"]] for group in payload["groups"] for photo in group["photos"])

        payload, everything = shown("")
        self.assertEqual(["a1", "a2", "b2", "c1", "original"], everything)
        self.assertEqual({"filtered": 5, "total": 7}, payload["counts"])
        self.assertEqual(4, payload["keeper_count"])
        self.assertEqual(sorted({"A", "B", original.camera_id}), payload["cameras"])
        self.assertEqual((7, 2), (payload["photo_count"], payload["rejected_count"]))
        payload, narrowed = shown("?date_from=2026-10-21&date_to=2026-10-22&camera=B&min_rating=1&tagged_only=1&text=Heron")
        self.assertEqual((["b2"], {"filtered": 1, "total": 7}), (narrowed, payload["counts"]))
        self.assertEqual(sorted({"A", "B", original.camera_id}), payload["cameras"], "cameras ignore the filters")
        self.assertEqual([(2, 1)], [(group["frame_count"], group["rejected_count"]) for group in payload["groups"]],
                         "burst counts are unfiltered: removal acts on the whole burst")
        self.assertEqual(4, payload["keeper_count"], "keeper_count is library-wide, as export uses it")
        payload, top_rated = shown("?min_rating=5")
        self.assertEqual([], top_rated)
        self.assertEqual([], payload["groups"], "a burst whose only match (a3) is rejected but has unrejected frames is omitted, "
                                                "never shown as all-rejected")
        self.assertEqual((4, 1), (payload["keeper_count"], payload["rejected_count"]))
        self.assertEqual(["a1", "a2", "c1", "original"], shown("?keepers_only=1")[1])
        self.assertEqual(["a3", "b1"], shown("?decision=reject")[1])
        payload, rejected = shown("?camera=B&show_rejected=1")
        self.assertEqual((["b1", "b2", "c1"], 1), (rejected, payload["rejected_count"]))
        self.assertEqual(["b2", "c1"], shown("?camera=B&show_rejected=0")[1])
        self.assertEqual(shown("")[1], shown("?text=&camera=")[1], "blank values are ignored")

        invalid = {
            "?camera=A&camera=B": "camera", "?decision=reject&decision=flag": "decision",
            "?date_from=2026-10-22&date_to=2026-10-21": "date_to", "?date_from=2026-13-01": "date_from",
            "?date_to=20261021": "date_to", "?min_rating=two": "min_rating", "?min_rating=6": "min_rating",
            "?min_rating=2.0": "min_rating", "?decision=maybe": "decision", "?decision=FLAG": "decision",
            "?keepers_only=true": "keepers_only", "?tagged_only=2": "tagged_only", "?export_failed_only=yes": "export_failed_only", "?show_rejected=yes": "show_rejected",
            "?bogus=1": "bogus", f"?{self.root}=1": "unknown",
        }
        for query, name in invalid.items():
            with self.subTest(query=query):
                code, payload = self.get_json("/api/groups" + query)
                self.assertEqual((400, {"error": f"invalid filter: {name}"}), (code, payload))

    def test_filter_form_and_day_headings_are_native_and_labeled(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        labels = {node["attrs"].get("for"): node["text"].strip() for node in parser.nodes if node["tag"] == "label"}
        form = by_id["filter-form"]
        self.assertEqual("form", form["tag"])
        controls = {"filter-from": ("input", "date"), "filter-to": ("input", "date"), "filter-camera": ("select", None),
                    "filter-rating": ("select", None), "filter-tagged": ("input", "checkbox"), "filter-text": ("input", "search"),
                    **{f"status-{value}": ("input", "radio") for value in ("all", "keepers", "flag", "none", "reject")}}
        for name, (tag, kind) in controls.items():
            with self.subTest(control=name):
                node = by_id[name]
                self.assertEqual((tag, kind), (node["tag"], node["attrs"].get("type")))
                self.assertIn(form, node["parents"])
                self.assertTrue(labels.get(name), f"{name} needs a visible label")
        options = lambda name: [node["attrs"]["value"] for node in parser.nodes if node["tag"] == "option" and by_id[name] in node["parents"]]
        self.assertEqual("fieldset", by_id["filter-status"]["tag"])
        self.assertTrue(any(node["tag"] == "legend" and node["text"].strip() == "Show" for node in parser.nodes if by_id["filter-status"] in node["parents"]))
        self.assertEqual(["0", "1", "2", "3", "4", "5"], options("filter-rating"))
        buttons = {node["text"].strip(): node["attrs"].get("type") for node in parser.nodes if node["tag"] == "button" and form in node["parents"]}
        self.assertEqual({"Reset": "button", "Expand search": "button", "Refine previews": "button"}, buttons)
        self.assertEqual("ai-availability", by_id["expand-search"]["attrs"].get("aria-describedby"))
        more = by_id["show-more"]
        self.assertEqual(("button", "button"), (more["tag"], more["attrs"].get("type")))
        self.assertIn("hidden", more["attrs"])
        self.assertNotIn(by_id["contact-sheet"], more["parents"])
        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        for text in ("createElement('details')", "createElement('summary')", "details.open = dayIsOpen(", "history.replaceState", "location.search",
                     "loading = 'lazy'", "Showing ${"):
            self.assertIn(text, javascript)
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertRegex(styles, r"\.day summary \{[^}]*min-height: 44px")
        self.assertRegex(styles, r"summary:focus-visible")

    def test_export_panel_states_keeper_definition_and_inspector_has_native_decision_controls(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        copy = ("Keepers are frames that are not rejected and are either flagged or best in their burst. "
                "A single frame is best in its own burst, so it stays a keeper unless you reject it.")
        self.assertIn(copy, " ".join(by_id["export-panel"]["text"].split()))
        toggle = by_id["status-reject"]
        self.assertEqual(("input", "radio"), (toggle["tag"], toggle["attrs"].get("type")))
        self.assertTrue(any(node["tag"] == "label" and "Rejected" in node["text"] for node in toggle["parents"]))
        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        for text in ("'Flag'", "'Reject'", "'Clear decision'", "'Flagged'", "'Rejected'", "`Rating ${", "createElement('select')",
                     "id = 'rating'", "htmlFor = 'rating'", "`Rating ${result.rating} set for ${"):
            self.assertIn(text, javascript)
        self.assertNotRegex(javascript, r"decision[^\n]*\.innerHTML")
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertRegex(styles, r"button, input, select \{[^}]*min-height: 44px")
        self.assertRegex(styles, r"select:focus-visible")

    def test_javascript_astro_tab_confirms_includes_polls_and_retains_failure_context(self):
        for scenario in ("astro", "astro-fail", "astro-cancel", "astro-resume", "astro-recipe", "astro-debrief", "astro-resume-done", "astro-open"):
            with self.subTest(scenario=scenario):
                self.run_javascript_cleanup_regression(scenario)

    def test_javascript_keepers_export_runs_as_a_job_with_progress_dialog_and_status_bar(self):
        for scenario in ("export", "export-cancel", "export-watermark", "export-bad-preset", "export-filtered"):
            with self.subTest(scenario=scenario):
                self.run_javascript_cleanup_regression(scenario)

    def test_javascript_clear_tab_counts_and_removes_previously_cleared_frames(self):
        self.run_javascript_cleanup_regression("remove-cleared")

    def test_javascript_b_suggests_bursts_and_move_here_moves_the_frame(self):
        self.run_javascript_cleanup_regression("belongs-with")

    def test_a_one_frame_burst_holding_belongs_with_takes_the_full_row(self):
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertIn(".contact-sheet > .burst-single:has(.belongs-with) { flex-basis: 100%; }", styles)

    def test_javascript_g_marks_bursts_for_merge_and_shift_g_marks_a_range(self):
        self.run_javascript_cleanup_regression("merge-keys")

    def test_javascript_batch_rail_merges_selected_batches(self):
        self.run_javascript_cleanup_regression("merge-batches")

    def test_javascript_rail_and_heading_controls_appear_only_when_they_apply(self):
        self.run_javascript_cleanup_regression("rail-visibility")

    def test_refine_previews_fold_under_the_filter_bar(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        fold = by_id["filter-more"]
        self.assertEqual("details", fold["tag"])
        summary = next(node for node in parser.nodes if node["tag"] == "summary" and node["parents"][-1] is fold)
        self.assertEqual("More filters", summary["text"].strip())
        top = next(node for node in parser.nodes if "contact-top" in node["attrs"].get("class", "").split())
        self.assertIs(by_id["filter-form"], fold["parents"][-1], "the fold is the filter form's last part")
        self.assertIs(top, by_id["filter-form"]["parents"][-1])
        for name in ("refine-scope", "refine-previews", "refine-availability", "refine-status"):
            self.assertIn(fold, by_id[name]["parents"], name)
        view = next(node for node in parser.nodes if node["attrs"].get("class") == "view-controls")
        self.assertEqual(["tile-size"], [node["attrs"]["id"] for node in parser.nodes if view in node["parents"] and node["tag"] in ("select", "button")])
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertRegex(styles, r"#filter-more summary[^{]*\{[^}]*padding: \.3rem 0")
        self.assertRegex(styles, r"\.rail-header button \{ width: 100%; \}")

    def test_javascript_cleanup_selection_follows_photo_after_group_refresh(self):
        for scenario in ("split", "merge", "missing"):
            with self.subTest(scenario=scenario):
                self.run_javascript_cleanup_regression(scenario)

    def assert_workspace_count_includes_failed_import(self, retain_success):
        if not retain_success:
            self.assertEqual(200, self.post_json("/api/library/clear", {"confirmation": "CLEAR"})[0])
        failed = self.root / "analysis-failed.jpg"
        Image.new("RGB", (40, 30), "red").save(failed)
        with patch("lumen.library.measure_image", side_effect=ValueError("analysis failed after upsert")):
            code, result = self.post_json("/api/import", {"path": str(failed)})
            self.assertEqual(202, code)
            result = self.wait_job(result["job_id"])
        self.assertEqual(1, result["result"]["failed"])
        with Library(Settings(library_dir=self.root / "library")) as library:
            ungrouped = library.catalog.photo_by_path(str(failed.resolve()))
            self.assertIsNotNone(ungrouped)
            self.assertIsNone(ungrouped.group_id)
            self.assertTrue(Path(ungrouped.preview_path).is_file())
        with urllib.request.urlopen(self.base + "/api/groups", timeout=3) as response:
            payload = json.load(response)
        self.assertEqual(2 if retain_success else 1, payload.get("photo_count"))
        self.assertEqual(1 if retain_success else 0, sum(len(group["photos"]) for group in payload["groups"]))
        self.run_javascript_cleanup_regression("workspace-mixed" if retain_success else "workspace-ungrouped")
        with urllib.request.urlopen(self.base + "/api/groups", timeout=3) as response:
            self.assertEqual({"groups": [], "photo_count": 0, "rejected_count": 0, "counts": {"filtered": 0, "total": 0}, "cameras": [], "keeper_count": 0, "burst_gap_seconds": 2.0}, json.load(response))
        with Library(Settings(library_dir=self.root / "library")) as library:
            self.assertEqual([], library.catalog.list_photos())

    def test_workspace_clear_counts_successful_and_ungrouped_imports(self):
        self.assert_workspace_count_includes_failed_import(retain_success=True)

    def test_workspace_clear_is_enabled_for_only_ungrouped_imports(self):
        self.assert_workspace_count_includes_failed_import(retain_success=False)

    def test_xmp_browser_only_returns_existing_xmp_and_handles_cancel(self):
        profile = self.root / "look.XMP"
        profile.write_text("<xmp/>")
        with patch("lumen.web.sys.platform", "darwin"), patch("lumen.web.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, str(profile) + "\n", "")
            code, payload = self.post_json("/api/browse-xmp", {})
            self.assertEqual(200, code, payload)
            self.assertEqual({"path": str(profile.resolve()), "cancelled": False}, payload)
            self.assertEqual("/usr/bin/osascript", run.call_args.args[0][0])
            for selected in (self.root / "photo.jpg", self.root / "missing.xmp", self.root):
                run.return_value = subprocess.CompletedProcess([], 0, str(selected), "")
                code, payload = self.post_json("/api/browse-xmp", {})
                self.assertEqual(400, code, payload)
                self.assertIn("existing .xmp", payload["error"])
            run.return_value = subprocess.CompletedProcess([], 1, "", "User canceled. (-128)")
            self.assertEqual((200, {"path": None, "cancelled": True}), self.post_json("/api/browse-xmp", {}))

    def test_xmp_browser_reports_tool_failure_and_rejects_client_paths(self):
        with patch("lumen.web.sys.platform", "darwin"), patch("lumen.web.subprocess.run") as run:
            code, payload = self.post_json("/api/browse-xmp", {"path": "/tmp/look.xmp"})
            self.assertEqual(400, code)
            run.assert_not_called()
            run.side_effect = subprocess.TimeoutExpired("osascript", 300)
            code, payload = self.post_json("/api/browse-xmp", {})
            self.assertEqual(400, code)
            self.assertIn("timed out", payload["error"])
            run.side_effect = None
            run.return_value = subprocess.CompletedProcess([], 1, "", "picker denied")
            code, payload = self.post_json("/api/browse-xmp", {})
            self.assertEqual(400, code)
            self.assertIn("picker denied", payload["error"])

    def test_reveal_only_opens_managed_jpeg_directory_with_argv(self):
        destination = self.root / "library" / "outputs" / "jpeg"
        with patch("lumen.web.sys.platform", "darwin"), patch("lumen.web.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            code, payload = self.post_json("/api/outputs/reveal", {})
            self.assertEqual(200, code, payload)
            self.assertEqual(str(destination.resolve()), payload["path"])
            self.assertTrue(destination.is_dir())
            self.assertEqual(["/usr/bin/open", str(destination.resolve())], run.call_args.args[0])
            self.assertNotIn("shell", run.call_args.kwargs)
            run.reset_mock()
            code, payload = self.post_json("/api/outputs/reveal", {"path": str(self.root)})
            self.assertEqual(400, code)
            run.assert_not_called()

    def test_reveal_rejects_escaped_directory_before_mac_tool(self):
        destination = self.root / "library" / "outputs" / "jpeg"
        destination.symlink_to(self.root, target_is_directory=True)
        with patch("lumen.web.sys.platform", "darwin"), patch("lumen.web.subprocess.run") as run:
            code, payload = self.post_json("/api/outputs/reveal", {})
            self.assertEqual(400, code)
            self.assertIn("managed outputs", payload["error"])
            run.assert_not_called()

    def test_reveal_reports_tool_failure_as_json(self):
        with patch("lumen.web.sys.platform", "darwin"), patch("lumen.web.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 1, "", "Finder unavailable")
            code, payload = self.post_json("/api/outputs/reveal", {})
            self.assertEqual(400, code)
            self.assertIn("Finder unavailable", payload["error"])

    def test_status_exposes_configured_jpeg_destination(self):
        with patch("lumen.web.doctor_report", return_value={}):
            with urllib.request.urlopen(self.base + "/api/status", timeout=3) as response:
                payload = json.load(response)
        self.assertEqual(str((self.root / "library" / "outputs" / "jpeg").resolve()), payload.get("jpeg_output_dir"))
        self.assertEqual(str((self.root / "library" / "outputs" / "astro").resolve()), payload.get("astro_output_dir"))

    def astro_page(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        return html, parser, {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}

    def test_astro_panel_has_labeled_controls(self):
        html, parser, by_id = self.astro_page()
        panel = by_id["astro-panel"]
        self.assertEqual("fieldset", by_id["astro-lights-group"]["tag"])
        self.assertEqual("Mount", next(node for node in parser.nodes if node["tag"] == "legend" and by_id["astro-recipe"] in node["parents"])["text"].strip())
        radios = [node for node in parser.nodes if node["attrs"].get("name") == "astro-recipe"]
        self.assertEqual([("radio", "tracked"), ("radio", "untracked")], [(node["attrs"].get("type"), node["attrs"].get("value")) for node in radios])
        self.assertEqual(["Tracked", "Tripod (untracked)"], [node["parents"][-1]["text"].strip() for node in radios])
        self.assertTrue(all(by_id["astro-recipe"] in node["parents"] for node in radios))
        self.assertIn("checked", radios[0]["attrs"])
        options = [by_id["astro-white-balance"], by_id["astro-foreground"]]
        self.assertEqual("fieldset", by_id["astro-options"]["tag"])
        self.assertTrue(all(node["attrs"].get("type") == "checkbox" and by_id["astro-options"] in node["parents"]
                            and any(parent["tag"] == "label" for parent in node["parents"]) for node in options))
        self.assertEqual([True, False], ["checked" in node["attrs"] for node in options])
        for select_id, label, values in (("astro-brightness", "brightness", ["darker", "normal", "brighter"]),
                                         ("astro-job-brightness", "stack brightness", ["", "darker", "normal", "brighter"])):
            select = by_id[select_id]
            self.assertEqual("select", select["tag"])
            self.assertEqual(values, [node["attrs"].get("value") for node in parser.nodes if select in node["parents"] and node["tag"] == "option"])
            self.assertTrue(any(node["tag"] == "label" and node["attrs"].get("for") == select_id and node["text"].lower().startswith(label) for node in parser.nodes))
        self.assertIn(by_id["astro-options"], by_id["astro-brightness"]["parents"])
        self.assertEqual("astro-brightness-note", by_id["astro-job-brightness"]["attrs"].get("aria-describedby"))
        place = by_id["astro-place"]
        self.assertEqual("select", place["tag"])
        self.assertEqual(["dark_site", "city", "ship", "handheld"], [node["attrs"].get("value") for node in parser.nodes if place in node["parents"] and node["tag"] == "option"])
        self.assertTrue(any(node["tag"] == "label" and node["attrs"].get("for") == "astro-place" and "where you shot" in node["text"].lower() for node in parser.nodes))
        self.assertEqual("ai-availability", by_id["review-astro"]["attrs"].get("aria-describedby"))
        # One row under the image: Stack brightness, Look at the stack, Open in Review, then the TIFF.
        self.assertRegex(html, r'id="astro-job-brightness"[\s\S]*?id="review-astro"[\s\S]*?id="open-astro"[\s\S]*?id="astro-tiff-size"[\s\S]*?id="remove-astro-tiff"')
        self.assertNotIn("aria-live", by_id["astro-debrief"]["attrs"])
        self.assertIn("legend", [child["tag"] for child in parser.nodes if by_id["astro-lights-group"] in child["parents"]])
        for kind in ("darks", "flats", "biases"):
            browse = by_id[f"browse-astro-{kind}"]
            self.assertEqual(("button", "button"), (browse["tag"], browse["attrs"].get("type")))
            self.assertIn(kind[:-1], browse["text"].lower())
            self.assertEqual("path", by_id[f"astro-{kind}-path"]["attrs"].get("class"))
            self.assertTrue(by_id[f"astro-{kind}-path"]["attrs"].get("aria-labelledby"))
            row = browse["parents"][-1]
            self.assertEqual(("div", "calibration-row"), (row["tag"], row["attrs"].get("class")), kind)
            children = [node["attrs"].get("id") for node in parser.nodes if node["parents"] and node["parents"][-1] is row]
            self.assertEqual([f"astro-{kind}-label", f"astro-{kind}-path", f"browse-astro-{kind}", f"reset-astro-{kind}"], children)
        self.assertEqual(3, sum(node["attrs"].get("class") == "calibration-row" for node in parser.nodes))
        for name in ("stack-astro", "cancel-astro", "reveal-astro", "remove-astro-tiff", "astro-add-previous", "astro-add-next"):
            self.assertEqual(("button", "button"), (by_id[name]["tag"], by_id[name]["attrs"].get("type")), name)
            self.assertIn(panel, by_id[name]["parents"])
        self.assertEqual("progress", by_id["astro-progress"]["tag"])
        self.assertTrue(by_id["astro-progress"]["attrs"].get("aria-labelledby"))
        self.assertTrue(by_id["astro-warnings"]["attrs"].get("aria-label"))
        self.assertIn("originals", panel["text"].lower())
        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        self.assertIn("Warning: ", javascript)  # non-colour warning cue
        self.assertIn("clearInterval", javascript)  # polling stops on terminal states
        self.assertNotRegex(javascript, r"astro[^\n]*\.innerHTML")

    def test_astro_panel_has_sequence_list_one_stack_button_and_no_confirm_tick(self):
        html, parser, by_id = self.astro_page()
        for gone in ("prepare-astro", "run-astro", "astro-confirm"):
            self.assertNotIn(gone, by_id)
        sequence = by_id["astro-sequence"]
        self.assertEqual("select", sequence["tag"])
        self.assertTrue(any(node["tag"] == "label" and node["attrs"].get("for") == "astro-sequence" for node in parser.nodes))
        for name in ("astro-add-previous", "astro-add-next"):
            self.assertIn("hidden", by_id[name]["attrs"], "no neighbour until the sequences say so")
        stack = by_id["stack-astro"]
        self.assertNotIn("secondary", stack["attrs"].get("class", ""), "Stack is the primary, amber button")
        self.assertIn("disabled", stack["attrs"])
        setup, result = by_id["astro-setup"], by_id["astro-result"]
        self.assertEqual(("astro-setup", "astro-result"), (setup["attrs"].get("class"), result["attrs"].get("class")))
        for name in ("astro-sequence", "astro-lights", "stack-astro", "cancel-astro", "astro-status", "astro-progress", "astro-warnings"):
            self.assertIn(setup, by_id[name]["parents"], name)
        for name in ("astro-stack", "astro-job-brightness", "open-astro", "remove-astro-tiff", "astro-pick-note", "astro-debrief", "astro-files"):
            self.assertIn(result, by_id[name]["parents"], name)
        self.assertIn("hidden", by_id["astro-pick-note"]["attrs"])
        self.assertIn("This stack is the pick for its burst. All keepers will tag and export it in place of a light.", by_id["astro-pick-note"]["text"])
        dialog = by_id["astro-tiff-confirm"]
        self.assertEqual(("dialog", "astro-tiff-confirm-text"), (dialog["tag"], dialog["attrs"].get("aria-labelledby")))
        self.assertIn(dialog, by_id["astro-tiff-confirm-yes"]["parents"])
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertRegex(styles, r"\.astro-layout \{[^}]*grid-template-columns: 25rem minmax\(0, 1fr\)")
        self.assertRegex(styles, r"@media \(max-width: 900px\) \{[^}]*\.astro-layout \{ grid-template-columns: minmax\(0, 1fr\)")
        self.assertRegex(styles, r"#rail-show-batches \{[^}]*color: var\(--black\);[^}]*background: var\(--amber\)")
        self.assertRegex(styles, r"#astro-stack img \{[^}]*width: 100%")
        self.assertRegex(styles, r"#astro-lights \{[^}]*max-height: 15\.5rem", "about two and a half rows, so a cut-off row shows there is more")

    def test_astro_panel_folds_calibration_debrief_and_files(self):
        html, parser, by_id = self.astro_page()
        for name in ("astro-calibration", "astro-debrief", "astro-files"):
            self.assertEqual("details", by_id[name]["tag"], name)
            self.assertEqual("summary", next(node for node in parser.nodes if by_id[name] in node["parents"])["tag"], name)
        self.assertIn(by_id["astro-debrief"], by_id["astro-place"]["parents"])
        self.assertIn(by_id["astro-calibration"], by_id["browse-astro-darks"]["parents"])
        for name in ("astro-paths", "astro-log", "reveal-astro"):
            self.assertIn(by_id["astro-files"], by_id[name]["parents"], name)
        self.assertIn(by_id["astro-calibration-summary"], [node for node in parser.nodes if node["tag"] == "span"])

    def test_astro_result_is_one_scrolling_box_with_a_fixed_image_frame(self):
        html, parser, by_id = self.astro_page()
        static = Path(__file__).resolve().parents[1] / "src" / "lumen" / "static"
        styles, javascript = (static / "styles.css").read_text(), (static / "app.js").read_text()
        box = next(node for node in parser.nodes if "astro-result-scroll" in node["attrs"].get("class", ""))
        self.assertIn("astro-box", box["attrs"]["class"])
        self.assertEqual("0", box["attrs"]["tabindex"], "a scrolling region is reachable by keyboard")
        for name in ("astro-stack", "astro-result-empty", "astro-debrief", "astro-files", "astro-result-actions"):
            self.assertIn(box, by_id[name]["parents"], name)
        self.assertIn("astro-frame", by_id["astro-result-empty"]["attrs"]["class"])
        self.assertIn("astro-frame", by_id["astro-stack-link"]["attrs"]["class"])
        self.assertRegex(styles, r"\.astro-frame \{[^}]*aspect-ratio: 3 / 2")
        self.assertRegex(styles, r"\.astro-result-scroll \{[^}]*position: absolute[^}]*overflow-y: auto")
        self.assertRegex(styles, r'#astro-stack-link\[aria-busy="true"\] img \{ display: none')
        self.assertIn("frame.setAttribute('aria-busy', 'true')", javascript, "the previous stack's picture is hidden while the new one loads")
        choose = javascript[javascript.index("async function chooseSequence"):]
        self.assertLess(choose.index("clearAstroJob()"), choose.index("await selectAstroGroup(group)"), "the old stack leaves before the new burst is read")
        self.assertIn("empty.hidden = finished", javascript, "a running or failed stack still fills the frame with words")
        self.assertIn("Stacking… the result shows here when it finishes.", javascript)

    def test_javascript_stack_button_prepares_then_runs_with_confirmed_true(self):
        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        block = javascript[javascript.index("document.querySelector('#stack-astro').addEventListener"):]
        block = block[:block.index("\n}));") ]
        self.assertIn("confirmed: true", block)
        self.assertLess(block.index("post('/api/astro/jobs'"), block.index("/run`"))
        self.assertIn("watchJob(", block)
        self.assertIn("`Stack ${lightsText(", javascript)
        self.assertIn("succeeded: 'Stack finished.',", javascript, "one short sentence; the TIFF is explained under How this works")
        self.assertNotIn("is linear", javascript)
        self.assertIn("included < 2", javascript)

    def test_javascript_astro_tab_hides_rail_without_touching_the_saved_choice(self):
        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        self.assertIn("function showRail(shown, remember = true)", javascript)
        self.assertIn("showRail(false, false)", javascript)
        self.assertIn("showRail(state.astro.rail, false)", javascript)
        self.run_javascript_cleanup_regression("astro-rail")

    def test_javascript_remove_tiff_asks_then_disables_brightness(self):
        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        for text in ("Changing this stack's brightness will then need a new stack.", "'TIFF removed'",
                     "The TIFF was removed; stack again to change brightness.", "/remove-tiff`"):
            self.assertIn(text, javascript)
        self.run_javascript_cleanup_regression("astro-sequence")

    def test_javascript_add_burst_merges_and_reloads_sequences(self):
        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        for text in ("`/api/astro/sequences", "'same exposure'", "'exposure differs'", "'same settings'", "added to the sequence`", "post('/api/groups/merge'"):
            self.assertIn(text, javascript)
        self.run_javascript_cleanup_regression("astro-sequence")

    def test_javascript_keep_only_picks_the_frame_and_rejects_the_rest_of_its_burst(self):
        self.run_javascript_cleanup_regression("keep-only")

    def test_javascript_tile_size_control_sets_the_grid_and_is_remembered(self):
        self.run_javascript_cleanup_regression("tiles")
        self.run_javascript_cleanup_regression("tiles-remembered")

    def test_javascript_rail_expands_only_the_selected_day_and_hand_opened_days(self):
        self.run_javascript_cleanup_regression("rail-days")

    def test_sheet_has_tile_size_control_and_keep_only_shortcut(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        self.assertEqual("select", by_id["tile-size"]["tag"])
        self.assertTrue(any(node["tag"] == "label" and node["attrs"].get("for") == "tile-size" for node in parser.nodes))
        self.assertIn("<kbd>R</kbd>", html)
        self.assertIn("reject the rest", html.lower())
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertRegex(styles, r"\.burst-frames \{[^}]*minmax\(var\(--tile-min, 180px\), 1fr\)")
        self.assertRegex(styles, r"\.frame img \{[^}]*object-fit: contain")  # portrait frames are shown whole

    def test_javascript_page_still_renders_when_server_status_predates_the_page(self):
        self.run_javascript_cleanup_regression("status-skew")

    def test_javascript_status_bar_leads_with_a_stale_server(self):
        self.run_javascript_cleanup_regression("stale-server")

    def test_javascript_ai_status_bar_reports_running_done_and_failed(self):
        self.run_javascript_cleanup_regression("ai-status")

    def test_ai_status_bar_is_a_footer_live_region(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        status = by_id["ai-status"]
        self.assertEqual(("status", "polite"), (status["attrs"].get("role"), status["attrs"].get("aria-live")))
        self.assertTrue(any(node["tag"] == "footer" for node in status["parents"]), "the AI status line sits in a footer at the bottom")
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertRegex(styles, r'#ai-status\[data-phase="failed"\] \{[^}]*var\(--danger\)')

    def test_javascript_assist_button_runs_one_job_over_keepers(self):
        self.run_javascript_cleanup_regression("assist")

    def test_javascript_import_is_a_source_beside_ingest(self):
        self.run_javascript_cleanup_regression("import-tab")

    def test_javascript_import_sends_include_cleared_only_when_ticked(self):
        self.run_javascript_cleanup_regression("import-cleared")

    def test_add_photos_tab_and_assist_tab_own_the_import_and_tag_controls(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        panel = by_id["import-panel"]
        self.assertIn(by_id["add-panel"], panel["parents"], "Import is one source in the Add photos tab")
        self.assertIn(panel, by_id["import-form"]["parents"], "the import form lives in the Import section")
        self.assertNotIn("import-dialog", by_id)
        self.assertNotIn("open-import", by_id, "the Import… button gave way to the tab")
        fold = next(node for node in parser.nodes if node["tag"] == "details" and node["parents"][-1] is panel)
        self.assertEqual("how", fold["attrs"].get("class"), "the explanation folds under How this works")
        for text in ("Nothing is copied, moved, or renamed", "Use Ingest first"):
            self.assertIn(text, " ".join(fold["text"].split()))
        for text in ('<label class="toggle" for="import-include-cleared"><input type="checkbox" id="import-include-cleared"> Include frames cleared in earlier sessions</label>',
                     "Frames you removed or cleared before are skipped unless ticked."):
            self.assertIn(text, html)
        for name in ("tag-all", "retag-all"):
            self.assertIn(by_id["assist-panel"], by_id[name]["parents"], f"{name} moved into the Assist tab")

    def test_javascript_network_failure_names_the_server_not_the_browser(self):
        self.run_javascript_cleanup_regression("network-error")

    def test_stopped_server_notice_names_no_launcher_and_offers_reload(self):
        static = Path(__file__).resolve().parents[1] / "src" / "lumen" / "static"
        html, javascript = (static / "index.html").read_text(), (static / "app.js").read_text()
        self.assertIn('<h2 id="server-gone-heading">Lumen has stopped</h2>', html)
        # The same words whether Lumen.app was quit or lumen serve was stopped with Ctrl-C.
        self.assertIn("Lumen is no longer running, so this page cannot do anything. Open Lumen again, then reload this page.", html)
        self.assertIn('<button type="button" id="server-gone-reload">Reload</button>', html)
        self.assertIn("if (!document.hidden) checkServer()", javascript, "no heartbeat while the tab is hidden")

    def test_javascript_inspector_shows_gps_location_with_a_maps_link(self):
        self.run_javascript_cleanup_regression("location")

    def test_javascript_inspector_shows_the_place_before_the_coordinates(self):
        self.run_javascript_cleanup_regression("place-line")

    def test_javascript_place_editor_posts_burst_scope_and_disables_remember_without_a_fix(self):
        self.run_javascript_cleanup_regression("place-edit")

    def test_exif_route_returns_labelled_fields_and_json_errors(self):
        with patch("lumen.web.read_exif_summary", return_value=[("Camera", "ILCE-7CM2"), ("ISO", "100")]) as read:
            code, body = self.get_json("/api/photos/1/exif")
        self.assertEqual((200, {"photo_id": 1, "fields": [{"label": "Camera", "value": "ILCE-7CM2"}, {"label": "ISO", "value": "100"}]}), (code, body))
        self.assertTrue(read.call_args.args[0].is_file(), "it reads the original, not the preview")
        with patch("lumen.web.read_exif_summary", side_effect=PreviewError("exiftool is required to read EXIF")):
            code, body = self.get_json("/api/photos/1/exif")
        self.assertEqual((503, {"error": "exiftool is required to read EXIF"}), (code, body))
        code, body = self.get_json("/api/photos/999/exif")
        self.assertEqual((404, "unknown photo"), (code, body.get("error")))

    def test_photo_detail_carries_place_and_country(self):
        from lumen.catalog import Catalog
        with Catalog(Settings(library_dir=self.root / "library").database_path) as catalog:
            catalog.update_place(1, place="Madikwe Game Reserve", country="South Africa")
        photo = self.get_json("/api/photos/1")[1]["photo"]
        self.assertEqual(("Madikwe Game Reserve", "South Africa"), (photo["place"], photo["place_country"]))

    def test_place_route_validates_and_sets_place(self):
        valid = {"name": "Our camp", "country": "South Africa", "scope": "frame", "remember": False, "radius_km": 5}
        for payload in ({}, {k: v for k, v in valid.items() if k != "remember"},
                        {k: v for k, v in valid.items() if k != "radius_km"}, valid | {"scope": "all"},
                        valid | {"name": ""}, valid | {"name": "x" * 81}, valid | {"remember": "yes"},
                        valid | {"extra": 1}, valid | {"country": None}, valid | {"radius_km": "5"},
                        valid | {"radius_km": True}, valid | {"radius_km": 0.9}, valid | {"radius_km": 21}):
            with self.subTest(payload=payload):
                self.assertEqual(400, self.post_json("/api/photos/1/place", payload)[0])
        self.assertEqual(400, self.post_json("/api/photos/999/place", valid)[0])
        self.assertEqual((200, {"photo_ids": [1], "name": "Our camp", "country": "South Africa", "remembered": False}),
                         self.post_json("/api/photos/1/place", valid))
        photo = self.get_json("/api/photos/1")[1]["photo"]
        self.assertEqual(("Our camp", "South Africa"), (photo["place"], photo["place_country"]))

    def test_captured_at_route_is_strict_and_stores_a_typed_time(self):
        photo = self.get_json("/api/photos/1")[1]["photo"]
        self.assertEqual((None, False), (photo["captured_at"], photo["captured_at_typed"]))
        valid = {"captured_at": "2026-11-26 14:30"}
        for payload in ({}, valid | {"extra": 1}, {"captured_at": 5}, {"captured_at": "2026-02-30 10:00"},
                        {"captured_at": "2026-11-26 14:30" + " " * 25}):
            with self.subTest(payload=payload):
                self.assertEqual(400, self.post_json("/api/photos/1/captured-at", payload)[0])
        self.assertEqual(400, self.post_json("/api/photos/999/captured-at", valid)[0])
        self.assertIsNone(self.get_json("/api/photos/1")[1]["photo"]["captured_at"])
        self.assertEqual((200, {"photo_id": 1, "captured_at": "2026-11-26T14:30:00", "captured_at_typed": True}),
                         self.post_json("/api/photos/1/captured-at", valid))
        photo = self.get_json("/api/photos/1")[1]["photo"]
        self.assertEqual(("2026-11-26T14:30:00", True), (photo["captured_at"], photo["captured_at_typed"]))
        self.assertEqual(200, self.post_json("/api/photos/1/captured-at", {"captured_at": "2026-11-26 14:31"})[0],
                         "a typed time can be corrected")

    def test_the_exif_tab_offers_a_capture_time_only_where_the_file_has_none(self):
        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        for text in ("add-capture-time", "'Add capture time'", "'Edit capture time'", "2026-11-26 14:30:00",
                     "'Captured (typed)'", "'No capture time'", "/captured-at`", "capture-time-form",
                     "label.htmlFor = 'capture-time-text'",
                     "if (state.selectedId === photo.id) {\n        await loadExif(photo.id);",  # a step mid-save keeps its own tab
                     "document.querySelector('#exif-status').textContent = error.message;"):  # a refusal is seen, not only spoken
            with self.subTest(text=text):
                self.assertIn(text, javascript)

    def test_location_route_validates_and_fills_a_frame_without_a_fix(self):
        valid = {"position": "33°55.2'S 18°25.2'E", "scope": "frame"}
        for payload in ({}, {"position": "-33.9, 18.4"}, valid | {"scope": "nearby"}, valid | {"position": 5},
                        valid | {"position": "nowhere"}, valid | {"position": "x" * 81}, valid | {"extra": 1}):
            with self.subTest(payload=payload):
                self.assertEqual(400, self.post_json("/api/photos/1/location", payload)[0])
        self.assertEqual(400, self.post_json("/api/photos/999/location", valid)[0])
        code, body = self.post_json("/api/photos/1/location", valid)
        self.assertEqual(200, code, body)
        self.assertEqual({"photo_ids", "latitude", "longitude", "place", "country", "location_typed"}, set(body))
        self.assertEqual([1], body["photo_ids"])
        photo = self.get_json("/api/photos/1")[1]["photo"]
        self.assertAlmostEqual(-33.92, photo["latitude"])
        self.assertTrue(photo["location_typed"])
        code, body = self.post_json("/api/photos/1/location", valid | {"position": "-1, 1"})
        self.assertEqual((200, -1.0), (code, body["latitude"]), "a typed position can be corrected")

    def test_javascript_contact_sheet_groups_frames_into_burst_sections(self):
        self.run_javascript_cleanup_regression("bursts")

    def test_javascript_filtered_burst_keeps_its_frame_count_and_best_frame(self):
        self.run_javascript_cleanup_regression("filtered-burst")

    def test_javascript_arrow_up_down_move_one_grid_row(self):
        self.run_javascript_cleanup_regression("rows")

    def test_javascript_choosing_a_tab_scrolls_its_panel_into_view(self):
        self.run_javascript_cleanup_regression("tabs")
        self.run_javascript_cleanup_regression("tabs-remembered")
        self.run_javascript_cleanup_regression("fold-remembered")

    def test_javascript_default_tab_follows_the_catalog_on_a_fresh_visit(self):
        self.run_javascript_cleanup_regression("default-tab")
        self.run_javascript_cleanup_regression("default-tab-frames")

    def test_frames_tab_row_and_caption_inputs_fit_the_sticky_layout(self):
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertRegex(styles, r"\n\.frame \{[^}]*scroll-margin-top: var\(--sticky-top")  # focus never lands under the sticky header
        self.assertRegex(styles, r"\.tab-row \{[^}]*flex-wrap: wrap")  # the collapse button wraps instead of clipping
        self.assertRegex(styles, r"#caption-controls label, #caption-controls input \{[^}]*display: block")
        self.assertRegex(styles, r"\.crop-grid \{[^}]*repeat\(auto-fill, minmax\(220px, 360px\)\)")  # one card never fills the panel
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        sticky = next(node for node in parser.nodes if node["attrs"].get("class") == "main-top")
        self.assertIn(sticky, by_id["export-tab"]["parents"], "the tab row stays pinned")
        for name in ("import-form", "tag-all"):
            self.assertNotIn(sticky, by_id[name]["parents"], f"{name} scrolls away with the page")

    def test_layout_is_full_height_with_collapse_toggle_burst_sections_and_rail_merge_controls(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        by_id = {node["attrs"]["id"]: node for node in parser.nodes if "id" in node["attrs"]}
        self.assertNotIn("collapse-panel", by_id, "clicking the open tab folds the panel; no separate button")
        self.assertEqual("tabpanel", by_id["export-panel"]["attrs"]["role"])
        self.assertIn(by_id["workflow-panels"], by_id["export-panel"]["parents"])
        nav = next(node for node in parser.nodes if node["tag"] == "nav")
        self.assertEqual(["map-side"], [node["attrs"].get("class") for node in parser.nodes if node["tag"] == "aside"], "the inspector rail is gone; the frame view holds the inspector")
        header = by_id["rail-header"]
        self.assertIn(nav, header["parents"])
        for name in ("merge-batches", "merge-count"):
            self.assertIn(header, by_id[name]["parents"], f"{name} lives in the sticky rail header")
        for name in ("rail-toggle", "jump-selected"):
            self.assertIn(by_id["contact-heading"]["parents"][-1], by_id[name]["parents"], f"{name} sits in the sheet heading")
        self.assertNotIn(nav, by_id["back-to-top"]["parents"], "Back to top floats at the foot of the sheet, not in the rail")
        for name in ("merge-batches", "jump-selected", "back-to-top", "rail-toggle"):
            node = by_id[name]
            self.assertEqual(("button", "button"), (node["tag"], node["attrs"].get("type")))
            self.assertTrue(node["text"].strip() or node["attrs"].get("aria-label"), f"{name} needs an accessible name")
        styles = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "styles.css").read_text()
        self.assertRegex(styles, r"\nbody \{[^}]*overflow: hidden")
        self.assertRegex(styles, r"\.masthead \{[^}]*position: sticky")
        self.assertRegex(styles, r"\.batch-rail, main \{[^}]*overflow-y: auto")
        self.assertRegex(styles, r"\.workspace \{[^}]*grid-template-columns: 250px minmax\(0, 1fr\);")  # the sheet takes the rail's width
        self.assertRegex(styles, r"\.main-top \{[^}]*position: sticky")
        self.assertRegex(styles, r"\.rail-header \{[^}]*position: sticky")
        self.assertRegex(styles, r'\.burst\[data-selected="true"\] \{[^}]*outline: 2px solid var\(--amber\)')
        self.assertRegex(styles, r"\.batch-thumb \{[^}]*width: 44px")
        self.assertIn("prefers-reduced-motion", styles)
        javascript = (Path(__file__).resolve().parents[1] / "src" / "lumen" / "static" / "app.js").read_text()
        for text in ("createElement('section')", "className = 'burst'", "'aria-labelledby'", "block: 'start'", "prefers-reduced-motion",
                     "lumen-panel-collapsed", "'Selected'", "'Select for merge'", "toLocaleTimeString", "toLocaleString"):
            self.assertIn(text, javascript)
        self.assertNotRegex(javascript, r"burst[^\n]*\.innerHTML")

    def test_index_has_semantic_landmarks_and_labeled_import_control(self):
        html = urllib.request.urlopen(self.base + "/", timeout=3).read().decode()
        parser = LandmarkParser()
        parser.feed(html)
        self.assertIn("main", parser.tags)
        self.assertIn("nav", parser.tags)
        self.assertGreaterEqual(parser.labels, 1)

    def test_groups_api_returns_ranked_photo_with_preview_url(self):
        payload = json.load(urllib.request.urlopen(self.base + "/api/groups", timeout=3))
        self.assertEqual(1, len(payload["groups"]))
        photo = payload["groups"][0]["photos"][0]
        self.assertTrue(photo["preview_url"].startswith("/preview/"))
        self.assertIsInstance(photo["total_score"], float)

    def test_thumb_route_serves_a_small_cached_jpeg_inside_the_library(self):
        source = self.root / "big.jpg"
        Image.new("RGB", (1600, 1200), (30, 60, 90)).save(source)
        with Library(Settings(library_dir=self.root / "library")) as library:
            library.import_path(source)
        photo_id = max(photo["id"] for group in json.load(urllib.request.urlopen(self.base + "/api/groups", timeout=3))["groups"] for photo in group["photos"])
        with urllib.request.urlopen(f"{self.base}/thumb/{photo_id}?v=abc", timeout=3) as response:
            self.assertEqual("image/jpeg", response.headers["Content-Type"])
            self.assertIn("max-age", response.headers["Cache-Control"])
            thumb = Image.open(io.BytesIO(response.read()))
        self.assertEqual((480, 360), thumb.size)
        cached = list((self.root / "library" / "cache" / "thumbs").glob("*.jpg"))
        self.assertEqual(1, len(cached), "the thumbnail is written once below the library cache")
        with urllib.request.urlopen(f"{self.base}/thumb/{photo_id}", timeout=3) as response:
            response.read()
        self.assertEqual(cached, list((self.root / "library" / "cache" / "thumbs").glob("*.jpg")))
        for bad in ("/thumb/999", "/thumb/../catalog.sqlite3"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(self.base + bad, timeout=3)
            self.assertEqual(404, caught.exception.code)
            caught.exception.close()

    def test_full_route_serves_cached_embedded_jpeg_or_404(self):
        buffer = BytesIO()
        Image.new("RGB", (640, 427), "blue").save(buffer, "JPEG")
        Image.new("RGB", (60, 40), "green").save(self.root / "embedded.tif")

        def run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, buffer.getvalue() if "-JpgFromRaw" in command else b"", b"")

        def status(path):
            try:
                with urllib.request.urlopen(self.base + path, timeout=3) as response:
                    return response.code, response.headers["Content-Type"], response.read()
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, error.headers["Content-Type"], error.read()

        gone = self.root / "gone.tif"
        Image.new("RGB", (60, 40), "red").save(gone)
        with Library(Settings(library_dir=self.root / "library")) as library:
            library.import_path(gone)
            gone_photo = max(library.catalog.list_photos(), key=lambda photo: photo.id)
            gone_id = gone_photo.id
            library.import_path(self.root / "embedded.tif")
            embedded_id = max(library.catalog.list_photos(), key=lambda photo: photo.id).id
        gone.unlink()
        with patch("lumen.previews.shutil.which", return_value=None):
            self.assertEqual(404, status(f"/full/{embedded_id}?v=x")[0], "an embedded preview needs exiftool")
            code, kind, body = status("/full/1?v=x")
            self.assertEqual((200, "image/jpeg"), (code, kind), "a camera JPEG is its own full-size image")
            self.assertEqual((self.root / "photo.jpg").read_bytes(), body)
        with patch("lumen.previews.shutil.which", return_value="exiftool"), \
                patch("lumen.previews.subprocess.run", side_effect=run):
            code, kind, body = status(f"/full/{embedded_id}?v=x")
            self.assertEqual((200, "image/jpeg"), (code, kind))
            self.assertEqual((640, 427), Image.open(BytesIO(body)).size)
            code, _, body = status(f"/full/{gone_id}")
            self.assertEqual(503, code, "an unplugged original with nothing cached is offline, not missing")
            self.assertNotIn(str(self.root).encode(), body)
            for bad in ("/full/999", "/full/../catalog.sqlite3"):
                code, _, body = status(bad)
                self.assertEqual(404, code, bad)
                self.assertNotIn(str(self.root).encode(), body)
                self.assertNotIn(b"Traceback", body)
            (self.root / "library" / "cache" / "full" / f"{gone_photo.fingerprint}.jpg").write_bytes(buffer.getvalue())
            self.assertEqual(200, status(f"/full/{gone_id}")[0], "a cached copy serves while the original is unplugged")

    def test_preview_route_rejects_traversal(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(self.base + "/preview/../catalog.sqlite3", timeout=3)
        self.assertEqual(404, caught.exception.code)
        caught.exception.close()

    def test_post_rejects_cross_origin_browser_request(self):
        request = urllib.request.Request(
            self.base + "/api/import",
            data=json.dumps({"path": str(self.root / "photo.jpg")}).encode(),
            headers={"Content-Type": "application/json", "Origin": "https://attacker.example"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=3)
        self.assertEqual(403, caught.exception.code)
        caught.exception.close()

    def test_browse_api_returns_selected_folder(self):
        chosen = str(self.root / "camera imports")
        request = urllib.request.Request(
            self.base + "/api/browse",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        with patch("lumen.web.choose_macos_folder", return_value=chosen):
            payload = json.load(urllib.request.urlopen(request, timeout=3))

        self.assertEqual({"path": chosen, "cancelled": False}, payload)

    def test_browse_api_reports_cancel_without_error(self):
        request = urllib.request.Request(
            self.base + "/api/browse",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        with patch("lumen.web.choose_macos_folder", return_value=None):
            payload = json.load(urllib.request.urlopen(request, timeout=3))

        self.assertEqual({"path": None, "cancelled": True}, payload)

    def test_get_rejects_non_loopback_host(self):
        for path in ("/api/groups", "/api/photos/1/crops"):
            with self.subTest(path=path):
                request = urllib.request.Request(
                    self.base + path,
                    headers={"Host": f"attacker.example:{self.server.server_port}"},
                )
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(request, timeout=3)
                self.assertEqual(403, caught.exception.code)
                caught.exception.close()

    def test_preview_url_changes_when_source_content_changes(self):
        first = json.load(urllib.request.urlopen(self.base + "/api/groups", timeout=3))["groups"][0]["photos"][0]
        source = self.root / "photo.jpg"
        Image.new("RGB", (120, 90), (5, 10, 15)).save(source)
        request = urllib.request.Request(
            self.base + "/api/import",
            data=json.dumps({"path": str(source)}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            self.wait_job(json.load(response)["job_id"])
        second = json.load(urllib.request.urlopen(self.base + "/api/groups", timeout=3))["groups"][0]["photos"][0]

        self.assertEqual(first["id"], second["id"])
        self.assertNotEqual(first["preview_url"], second["preview_url"])


if __name__ == "__main__":
    unittest.main()


class AstroWebTests(unittest.TestCase):
    def setUp(self):
        import sys
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.night = self.root / "Night ✨"
        self.night.mkdir()
        for index in range(3):
            exif = Image.Exif()
            exif[34665] = {36867: f"2026:10:21 22:00:0{index}"}
            Image.new("RGB", (64, 48), (index, 0, 0)).save(self.night / f"light {index} é.tif", exif=exif.tobytes())
        self.settings = Settings(library_dir=self.root / "Lumen Library ✨")
        with Library(self.settings) as library:
            library.import_path(self.night)
            self.group = library.list_groups()[0]
        self.photo_ids = [photo["id"] for photo in self.group["photos"]]
        self.scenario = "success"
        real_popen = subprocess.Popen
        for target, kwargs in (
            ("lumen.library.find_tool", {"return_value": SIRIL.executable}),
            ("lumen.library.probe_siril", {"return_value": SIRIL}),
            ("lumen.astro.find_tool", {"return_value": None}),
            ("lumen.astrodebrief.find_tool", {"return_value": None}),
            ("lumen.astro.subprocess.Popen", {"side_effect": lambda command, **kw: real_popen(
                [sys.executable, "-c", FAKE_SIRIL, self.scenario], **kw)}),
        ):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.server = make_server(self.settings, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    post_json = WebTests.post_json

    def get_json(self, path):
        try:
            response = urllib.request.urlopen(self.base + path, timeout=3)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            self.assertIn("application/json", response.headers.get("Content-Type", ""))
            return response.code, json.load(response)

    def prepare(self, **extra):
        return self.post_json("/api/astro/jobs", {"group_id": self.group["id"], "confirmed": True, **extra})

    def poll(self, job_id, until, timeout=10):
        import time
        deadline = time.monotonic() + timeout
        while True:
            code, payload = self.get_json(f"/api/astro/jobs/{job_id}")
            self.assertEqual(200, code)
            if payload["status"] in until:
                return payload
            self.assertLess(time.monotonic(), deadline, f"job stayed {payload['status']}")
            time.sleep(0.05)

    def assert_safe(self, payload):
        text = json.dumps(payload)
        for secret in (str(self.root), str(self.night), "fingerprint", "manifest_path", "result_path", SIRIL.executable, "lumen: command"):
            self.assertNotIn(secret, text)

    def test_debrief_route_after_a_run(self):
        _, prepared = self.prepare()
        job_id = prepared["job_id"]
        self.assertEqual(202, self.post_json(f"/api/astro/jobs/{job_id}/run", {})[0])
        self.assertEqual("succeeded", self.poll(job_id, {"succeeded", "failed", "cancelled"})["status"])
        code, payload = self.get_json(f"/api/astro/jobs/{job_id}/debrief?place=ship")
        self.assertEqual(200, code, payload)
        self.assertEqual({"place", "happened", "try_now", "next_time", "review"}, set(payload))
        self.assertEqual("ship", payload["place"])
        self.assertIsNone(payload["review"])
        self.assert_safe(payload)
        for query in ("", "?place=ship&place=city", "?place=ship&extra=1", "?place=moon"):
            with self.subTest(query=query):
                code, body = self.get_json(f"/api/astro/jobs/{job_id}/debrief{query}")
                self.assertEqual(400, code)
                self.assert_safe(body)

    def test_review_route_returns_only_notes(self):
        from lumen.omlx import StackReview

        class Tagger:
            model, role = "local-vision", "review"

            def review_stack(self, preview, debrief_text, timeout=240):
                return StackReview(["Cloud on the left."], '{"secret": 1}')

        _, prepared = self.prepare()
        job_id = prepared["job_id"]
        self.assertEqual(202, self.post_json(f"/api/astro/jobs/{job_id}/run", {})[0])
        self.poll(job_id, {"succeeded"})
        with patch("lumen.library.get_server_status", return_value={"loaded_models": []}):
            code, body = self.post_json(f"/api/astro/jobs/{job_id}/review", {"place": "ship"})
        self.assertEqual((400, {"error": f"review model {self.settings.review_model} is not loaded in oMLX"}), (code, body))
        with patch("lumen.library.get_server_status", return_value={"loaded_models": [self.settings.review_model]}), \
                patch("lumen.library.OmlxTagger", return_value=Tagger()):
            code, payload = self.post_json(f"/api/astro/jobs/{job_id}/review", {"place": "ship"})
            self.assertEqual((200, {"notes": ["Cloud on the left."]}), (code, payload))
            for bad in ({}, {"place": "moon"}, {"place": "ship", "extra": 1}, {"place": ["ship"]}):
                with self.subTest(bad=bad):
                    code, body = self.post_json(f"/api/astro/jobs/{job_id}/review", bad)
                    self.assertEqual(400, code, body)
            code, body = self.post_json("/api/astro/jobs/999/review", {"place": "ship"})
            self.assertEqual(404, code, body)
        self.assertEqual({"notes": ["Cloud on the left."]}, self.get_json(f"/api/astro/jobs/{job_id}/debrief?place=ship")[1]["review"])

    def test_preview_route_serves_the_stack_jpeg(self):
        _, prepared = self.prepare()
        job_id = prepared["job_id"]
        for path in (f"/astro/{job_id}/preview", "/astro/999/preview"):  # not run yet, and unknown
            with self.subTest(path=path), self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(self.base + path, timeout=3)
            caught.exception.close()
            self.assertEqual(404, caught.exception.code)
        self.assertEqual(202, self.post_json(f"/api/astro/jobs/{job_id}/run", {})[0])
        self.poll(job_id, {"succeeded"})
        with urllib.request.urlopen(f"{self.base}/astro/{job_id}/preview", timeout=3) as response:
            self.assertEqual("image/jpeg", response.headers["Content-Type"])
            self.assertEqual(b"\xff\xd8", response.read(2))

    def run_stack(self):
        _, prepared = self.prepare()
        job_id = prepared["job_id"]
        self.assertEqual(202, self.post_json(f"/api/astro/jobs/{job_id}/run", {})[0])
        self.poll(job_id, {"succeeded"})
        return job_id

    def test_catalogue_route_answers_the_stack_frame_id(self):
        job_id = self.run_stack()
        code, payload = self.post_json(f"/api/astro/jobs/{job_id}/catalogue", {})
        self.assertEqual(200, code, payload)
        self.assertEqual({"photo_id"}, set(payload))
        self.assertIs(int, type(payload["photo_id"]))
        self.assert_safe(payload)
        self.assertEqual((200, payload), self.post_json(f"/api/astro/jobs/{job_id}/catalogue", {}))

    def test_catalogue_route_refuses_fields_unknown_jobs_and_a_missing_jpeg(self):
        job_id = self.run_stack()
        code, body = self.post_json(f"/api/astro/jobs/{job_id}/catalogue", {"x": 1})
        self.assertEqual((400, {"error": "catalogue takes no fields"}), (code, body))
        code, body = self.post_json("/api/astro/jobs/9999/catalogue", {})
        self.assertEqual((404, {"error": "astro job is unavailable"}), (code, body))
        with Library(self.settings) as library:
            library.astro_preview(job_id).unlink()
        code, body = self.post_json(f"/api/astro/jobs/{job_id}/catalogue", {})
        self.assertEqual((400, {"error": "this stack has no JPEG to open"}), (code, body))

    def test_brightness_route_restretches_and_reports(self):
        job_id = self.run_stack()
        calls = []

        def fake(job_dir, tiff, preview, brightness, **kwargs):
            calls.append(brightness)
            Image.new("RGB", (8, 6), (90, 90, 90)).save(Path(job_dir) / preview)
        with patch("lumen.library.restretch_preview", side_effect=fake):
            code, payload = self.post_json(f"/api/astro/jobs/{job_id}/brightness", {"brightness": "brighter"})
        self.assertEqual(200, code, payload)
        self.assertEqual({"brightness", "photo_id"}, set(payload))
        self.assertEqual(("brighter", int), (payload["brightness"], type(payload["photo_id"])))
        self.assertEqual(["brighter"], calls)
        self.assert_safe(payload)
        self.assertEqual("brighter", self.get_json(f"/api/astro/jobs/{job_id}")[1]["brightness"])

    def test_brightness_route_is_strict(self):
        job_id = self.run_stack()
        message = {"error": "brightness must be darker, normal or brighter"}
        for body in ({}, {"brightness": "dazzling"}, {"brightness": None}, {"brightness": "normal", "x": 1}):
            with self.subTest(body=body):
                self.assertEqual((400, message), self.post_json(f"/api/astro/jobs/{job_id}/brightness", body))
        code, body = self.post_json("/api/astro/jobs/9999/brightness", {"brightness": "normal"})
        self.assertEqual((404, {"error": "astro job is unavailable"}), (code, body))
        with patch("lumen.library.restretch_preview", side_effect=RuntimeError(f"Siril could not re-stretch the stack: {self.root}/x")):
            code, body = self.post_json(f"/api/astro/jobs/{job_id}/brightness", {"brightness": "normal"})
        self.assertEqual(400, code)
        self.assertNotIn(str(self.root), body["error"])

    def test_remove_tiff_route(self):
        job_id = self.run_stack()
        size = self.get_json(f"/api/astro/jobs/{job_id}")[1]["result"]["tiff_bytes"]
        self.assertEqual(403, self.post_json(f"/api/astro/jobs/{job_id}/remove-tiff", {}, headers={"Origin": "https://attacker.example"})[0])
        self.assertEqual((400, {"error": "remove-tiff takes no fields"}), self.post_json(f"/api/astro/jobs/{job_id}/remove-tiff", {"x": 1}))
        self.assertEqual((404, {"error": "astro job is unavailable"}), self.post_json("/api/astro/jobs/9999/remove-tiff", {}))
        code, payload = self.post_json(f"/api/astro/jobs/{job_id}/remove-tiff", {})
        self.assertEqual((200, {"job_id": job_id, "removed_bytes": size}), (code, payload))
        self.assertEqual((200, {"job_id": job_id, "removed_bytes": 0}), self.post_json(f"/api/astro/jobs/{job_id}/remove-tiff", {}))
        status = self.get_json(f"/api/astro/jobs/{job_id}")[1]
        self.assertEqual((None, None), (status["result"]["name"], status["result"]["tiff_bytes"]))
        self.assert_safe(status)
        _, prepared = self.prepare()
        self.assertEqual((400, {"error": "the stack is still running"}),
                         self.post_json(f"/api/astro/jobs/{prepared['job_id']}/remove-tiff", {}))

    def test_sequences_route(self):
        job_id = self.run_stack()
        code, payload = self.get_json(f"/api/astro/sequences?group_id={self.group['id']}")
        self.assertEqual(200, code, payload)
        [sequence] = [item for item in payload["sequences"] if item["group_id"] == self.group["id"]]
        self.assertEqual(job_id, sequence["job_id"])
        self.assertEqual(3, sequence["light_count"])
        self.assert_safe(payload)
        self.assertIn("sequences", self.get_json("/api/astro/sequences")[1])
        for query in ("group_id=x", "group_id=1&group_id=2", "other=1"):
            with self.subTest(query=query):
                self.assertEqual(400, self.get_json(f"/api/astro/sequences?{query}")[0])

    def test_prepare_takes_a_brightness(self):
        code, payload = self.prepare()
        self.assertEqual((201, "normal"), (code, payload["brightness"]))
        code, payload = self.prepare(brightness="darker")
        self.assertEqual((201, "darker"), (code, payload["brightness"]))
        for value in ("dim", 1, None):
            with self.subTest(value=value):
                code, body = self.prepare(brightness=value)
                self.assertEqual((400, {"error": "brightness must be darker, normal or brighter"}), (code, body))

    def test_debrief_refuses_unrun_and_unknown(self):
        _, prepared = self.prepare()
        code, body = self.get_json(f"/api/astro/jobs/{prepared['job_id']}/debrief?place=ship")
        self.assertEqual((400, {"error": "no debrief until the stack has run"}), (code, body))
        code, body = self.get_json(f"/api/astro/jobs/{prepared['job_id']}/debrief?place=moon")
        self.assertEqual(400, code)
        code, body = self.get_json("/api/astro/jobs/999/debrief?place=ship")
        self.assertEqual((404, {"error": "astro job is unavailable"}), (code, body))

    def test_prepare_requires_explicit_confirmation_and_strict_fields(self):
        bad = (
            {"group_id": self.group["id"]},
            {"group_id": self.group["id"], "confirmed": "yes"},
            {"group_id": self.group["id"], "confirmed": 1},
            {"group_id": str(self.group["id"]), "confirmed": True},
            {"group_id": self.group["id"], "confirmed": True, "excluded_photo_ids": "1"},
            {"group_id": self.group["id"], "confirmed": True, "excluded_photo_ids": [True]},
            {"group_id": self.group["id"], "confirmed": True, "darks": 5},
            {"group_id": self.group["id"], "confirmed": True, "extra": 1},
            {"group_id": 999, "confirmed": True},
            {"group_id": self.group["id"], "confirmed": True, "recipe": "fast"},
            {"group_id": self.group["id"], "confirmed": True, "recipe": None},
        )
        for payload in bad:
            with self.subTest(payload=payload):
                code, body = self.post_json("/api/astro/jobs", payload)
                self.assertEqual(400, code)
                self.assertIn("error", body)
                self.assert_safe(body)
        with Library(self.settings) as library:
            self.assertEqual([], library.catalog.list_jobs())
            self.assertFalse((self.settings.output_dir / "astro").exists())

    def test_prepare_reports_warnings_and_selection_without_paths(self):
        empty = self.root / "Darks Folder"
        empty.mkdir()
        code, payload = self.prepare(excluded_photo_ids=[self.photo_ids[2]], darks=str(empty), flats=None)
        self.assertEqual(201, code)
        self.assertEqual(("astro", "queued", 0.0, None, None), (
            payload["kind"], payload["status"], payload["progress"], payload["result"], payload["error"]))
        self.assertEqual(2, payload["lights"])
        self.assertEqual(1, payload["excluded_lights"])
        self.assertTrue(any("Darks Folder" in warning for warning in payload["warnings"]))
        self.assertTrue(any("flat" in warning.lower() for warning in payload["warnings"]))
        self.assertEqual([], payload["log_tail"])
        self.assert_safe(payload)
        code, status = self.get_json(f"/api/astro/jobs/{payload['job_id']}")
        self.assertEqual((200, payload), (code, status))

    def test_prepare_passes_the_recipe_through_and_reports_it(self):
        code, payload = self.prepare(recipe="untracked")
        self.assertEqual((201, "untracked"), (code, payload["recipe"]))
        script = self.settings.output_dir / "astro" / str(payload["job_id"]) / "stack.ssf"
        self.assertIn("register light -2pass\nseqapplyreg light -framing=min\n", script.read_text())
        self.assert_safe(payload)
        code, payload = self.prepare()
        self.assertEqual((201, "tracked"), (code, payload["recipe"]))

    def test_prepare_forwards_white_balance_and_foreground_with_their_defaults(self):
        unread = "No white balance could be read"
        code, payload = self.prepare()  # white balance on by default; these TIFF lights have none to read
        self.assertEqual((201, False), (code, payload["foreground"]))
        self.assertTrue(any(unread in warning for warning in payload["warnings"]))
        code, payload = self.prepare(white_balance=False, foreground=True)
        self.assertEqual((201, True, False), (code, payload["foreground"], payload["white_balance"]))
        self.assertFalse(any(unread in warning for warning in payload["warnings"]))
        self.assertTrue((self.settings.output_dir / "astro" / str(payload["job_id"]) / "blend.ssf").exists())
        self.assert_safe(payload)
        for key in ("white_balance", "foreground"):
            for value in ("true", 1, None):
                with self.subTest(key=key, value=value):
                    code, body = self.prepare(**{key: value})
                    self.assertEqual((400, {"error": f"{key} must be true or false"}), (code, body))
        self.assertEqual(400, self.prepare(white_balance=True, colour=True)[0])

    def test_run_then_poll_reports_progress_log_tail_and_result_artifact(self):
        code, prepared = self.prepare()
        job_id = prepared["job_id"]
        code, started = self.post_json(f"/api/astro/jobs/{job_id}/run", {})
        self.assertEqual(202, code)
        self.assertIn(started["status"], ("queued", "running"))
        finished = self.poll(job_id, {"succeeded", "failed", "cancelled"})
        self.assertEqual("succeeded", finished["status"])
        self.assertEqual(1.0, finished["progress"])
        self.assertTrue(any("savetif" in line for line in finished["log_tail"]))
        self.assertFalse(any(line.startswith("lumen: command") for line in finished["log_tail"]))
        self.assert_safe(finished)
        with Library(self.settings) as library:
            [artifact] = library.catalog.list_artifacts()
        stem = "2026-10-21_2200_ILCE-7CM2_28mm_f4_3x15s_ISO3200"
        self.assertEqual({"artifact_id": artifact.id, "name": f"{stem}.tif", "preview": f"{stem}.jpg",
                          "tiff_bytes": Path(artifact.path).stat().st_size}, finished["result"])
        with patch("lumen.web.sys.platform", "darwin"), patch("lumen.web.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            code, payload = self.post_json(f"/api/astro/jobs/{job_id}/reveal", {})
        result = (self.settings.output_dir / "astro" / str(job_id) / f"{stem}.tif").resolve()
        self.assertEqual((200, str(result)), (code, payload["path"]))
        self.assertEqual(["/usr/bin/open", "-R", str(result)], run.call_args.args[0], "a finished stack selects its TIFF")
        code, body = self.post_json(f"/api/astro/jobs/{job_id}/run", {})
        self.assertEqual(400, code)
        code, body = self.post_json(f"/api/astro/jobs/{job_id}/run", {"force": True})
        self.assertEqual(400, code)

    def test_second_heavy_job_conflicts_until_first_is_cancelled(self):
        self.scenario = "hang"
        _, first = self.prepare()
        _, second = self.prepare()
        self.assertEqual(202, self.post_json(f"/api/astro/jobs/{first['job_id']}/run", {})[0])
        self.poll(first["job_id"], {"running"})
        code, body = self.post_json(f"/api/astro/jobs/{second['job_id']}/run", {})
        self.assertEqual(409, code)
        self.assertIn("another heavy job", body["error"])
        self.assertEqual("queued", self.get_json(f"/api/astro/jobs/{second['job_id']}")[1]["status"])
        code, cancelled = self.post_json(f"/api/astro/jobs/{first['job_id']}/cancel", {})
        self.assertEqual(200, code)
        self.assertEqual("cancelled", cancelled["status"])
        self.assertIsNone(cancelled["result"])
        self.assert_safe(cancelled)
        self.poll(first["job_id"], {"cancelled"})
        self.scenario = "success"
        self.assertEqual(202, self.post_json(f"/api/astro/jobs/{second['job_id']}/run", {})[0])
        self.assertEqual("succeeded", self.poll(second["job_id"], {"succeeded", "failed"})["status"])
        code, body = self.post_json(f"/api/astro/jobs/{second['job_id']}/cancel", {"why": "x"})
        self.assertEqual(400, code)
        code, body = self.post_json(f"/api/astro/jobs/{second['job_id']}/cancel", {})
        self.assertEqual(400, code)
        self.assertEqual("succeeded", self.get_json(f"/api/astro/jobs/{second['job_id']}")[1]["status"])

    def test_missing_siril_and_unknown_jobs_are_safe_json_errors(self):
        with patch("lumen.library.find_tool", return_value=None):
            code, body = self.prepare()
        self.assertEqual(400, code)
        self.assertIn("siril-cli", body["error"])
        for method, route in (("GET", "/api/astro/jobs/42"), ("POST", "/api/astro/jobs/42/run"), ("POST", "/api/astro/jobs/42/cancel")):
            with self.subTest(route=route):
                code, body = self.get_json(route) if method == "GET" else self.post_json(route, {})
                self.assertEqual(404 if method == "GET" else 400, code)
                self.assertIn("error", body)
                self.assert_safe(body)

    def test_deleted_job_directory_still_reports_status_and_safe_errors(self):
        import shutil
        _, prepared = self.prepare()
        job_id = prepared["job_id"]
        shutil.rmtree(self.settings.output_dir / "astro" / str(job_id))
        code, status = self.get_json(f"/api/astro/jobs/{job_id}")
        self.assertEqual((200, "queued", []), (code, status["status"], status["log_tail"]))
        self.assertTrue(any("unavailable" in warning for warning in status["warnings"]))
        self.assert_safe(status)
        code, body = self.post_json(f"/api/astro/jobs/{job_id}/run", {})
        self.assertEqual(400, code)
        self.assert_safe(body)
        code, cancelled = self.post_json(f"/api/astro/jobs/{job_id}/cancel", {})
        self.assertEqual((200, "cancelled"), (code, cancelled["status"]))
        self.assert_safe(cancelled)
        (self.settings.output_dir / "astro" / str(job_id + 1)).mkdir(parents=True)
        code, body = self.prepare()
        self.assertEqual(400, code)
        self.assert_safe(body)

    def test_worker_errors_never_expose_executable_or_library_paths(self):
        _, prepared = self.prepare()
        with patch("lumen.astro.subprocess.Popen", side_effect=FileNotFoundError(2, "No such file or directory", SIRIL.executable)):
            self.post_json(f"/api/astro/jobs/{prepared['job_id']}/run", {})
            finished = self.poll(prepared["job_id"], {"failed", "succeeded", "cancelled"})
        self.assertEqual("failed", finished["status"])
        self.assertIn("No such file", finished["error"])
        self.assert_safe(finished)

    def test_stale_running_job_from_a_crashed_server_is_recovered_on_start(self):
        _, prepared = self.prepare()
        self.server.shutdown()
        self.server.server_close()  # Simulate the serving process going away mid-job.
        with Library(self.settings) as library:
            library.catalog.update_job(prepared["job_id"], status="running")
        self.server = make_server(self.settings, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        with Library(self.settings) as library:
            self.assertEqual("interrupted", library.catalog.get_job(prepared["job_id"]).status)

    def test_reveal_opens_only_an_existing_managed_job_folder(self):
        _, prepared = self.prepare()
        job_dir = (self.settings.output_dir / "astro" / str(prepared["job_id"])).resolve()
        with patch("lumen.web.sys.platform", "darwin"), patch("lumen.web.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            code, payload = self.post_json(f"/api/astro/jobs/{prepared['job_id']}/reveal", {})
            self.assertEqual((200, str(job_dir)), (code, payload["path"]))
            self.assertEqual(["/usr/bin/open", str(job_dir)], run.call_args.args[0])
            run.reset_mock()
            for route, body in ((f"/api/astro/jobs/{prepared['job_id']}/reveal", {"path": "x"}), ("/api/astro/jobs/42/reveal", {})):
                code, payload = self.post_json(route, body)
                self.assertEqual(400, code)
                self.assert_safe(payload)
            run.assert_not_called()
            self.assertFalse((self.settings.output_dir / "astro" / "42").exists())

    def test_failed_job_status_keeps_error_and_log_without_paths(self):
        self.scenario = "nonzero"
        _, prepared = self.prepare()
        self.post_json(f"/api/astro/jobs/{prepared['job_id']}/run", {})
        finished = self.poll(prepared["job_id"], {"failed", "succeeded", "cancelled"})
        self.assertEqual("failed", finished["status"])
        self.assertIn("exit code 3", finished["error"])
        self.assertTrue(any("invalid arguments" in line for line in finished["log_tail"]))
        self.assertIsNone(finished["result"])
        self.assert_safe(finished)


class DevelopWebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.settings = Settings(library_dir=self.root / "library")
        source = self.root / "secret-folder" / "photo.jpg"
        source.parent.mkdir()
        Image.new("RGB", (120, 90), (80, 100, 120)).save(source)
        with Library(self.settings) as library:
            library.import_path(source)
            self.photo = library.catalog.get_photo(1)
        self.calls = []
        self.render_fails = False
        self.native = (None, None)
        patchers = [patch("lumen.web.render_raw", side_effect=self.render),
                    patch("lumen.library.render_raw", side_effect=self.render)]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.server = make_server(self.settings, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def render(self, source, destination, executable, *, settings=None, long_edge=0,
               image_format="tiff16", histogram=False, runner=None):
        self.calls.append({"settings": settings, "long_edge": long_edge, "histogram": histogram})
        if self.render_fails:
            from lumen.rawdevelop import DevelopError
            raise DevelopError(f"The raw developer could not develop {Path(source).name}.")
        Image.new("RGB", (64, 48), (200, 100, 50)).save(destination, format="JPEG")
        return DevelopRender(path=Path(destination), width=64, height=48, histogram={"y": (0.1, 0.2), "r": (0.3, 0.4), "g": (0.5, 0.6), "b": (0.7, 0.8)},
                              defaults={"contrast": 0.0, "sharpness": 1.0, "luminance_nr": 0.004, "color_nr": 0.5},
                              supported={"contrast": True, "sharpness": False, "luminance_nr": True, "color_nr": True, "lens_correction": True},
                             neutral_temperature=5500.0, neutral_tint=3.0, native_width=self.native[0], native_height=self.native[1])

    post_json = WebTests.post_json
    get_json = WebTests.get_json

    def request(self, method, path, headers=None):
        request = urllib.request.Request(self.base + path, headers=headers or {}, method=method,
                                         data=b"{}" if method == "DELETE" else None)
        if method == "DELETE":
            request.add_header("Content-Type", "application/json")
        try:
            response = urllib.request.urlopen(request, timeout=3)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.code, response.read()

    def preview(self, **body):
        return self.post_json("/api/photos/1/develop/preview", {"settings": {"contrast": 0.5}, "long_edge": 512} | body)

    def test_photo_detail_carries_saved_develop_settings_and_the_offline_flag(self):
        """The Develop tab fills its controls from this payload and disables itself when the original is away."""
        payload = self.get_json("/api/photos/1")[1]
        self.assertIsNone(payload["develop"], "an undeveloped frame reports no settings, not an empty object")
        self.assertFalse(payload["photo"]["offline"])
        self.post_json("/api/photos/1/develop", {"settings": {"exposure_ev": 0.5, "curve": [[0, 0], [0.2, 0.3], [0.5, 0.5], [0.7, 0.8], [1, 1]]}})
        payload = self.get_json("/api/photos/1")[1]
        self.assertEqual({"exposure_ev": 0.5, "curve": [[0, 0], [0.2, 0.3], [0.5, 0.5], [0.7, 0.8], [1, 1]]}, payload["develop"],
                         "only the fields the photographer set come back")
        self.assertFalse(payload["photo"]["offline"])
        Path(self.photo.path).rename(self.root / "moved.jpg")
        payload = self.get_json("/api/photos/1")[1]
        self.assertTrue(payload["photo"]["offline"], "an unreachable original is reported, so no control offers a render")
        self.assertNotIn(str(self.root), json.dumps(payload))

    def test_photo_detail_says_whether_the_frame_is_raw(self):
        from lumen.domain import Photo
        with Library(self.settings) as library:
            raw_id = library.catalog.upsert_photo(Photo(path=str(self.root / "L1000001.dng"), fingerprint="cd" * 32,
                                                        captured_at=None, camera_id="A", format="DNG"))
            library.catalog.save_metrics(raw_id, library.catalog.get_metrics(1))
        self.assertTrue(self.get_json(f"/api/photos/{raw_id}")[1]["photo"]["is_raw"])
        self.assertFalse(self.get_json("/api/photos/1")[1]["photo"]["is_raw"])

    def test_photo_detail_offers_the_corrective_straighten_angle_and_never_the_measurement(self):
        self.assertIsNone(self.get_json("/api/photos/1")[1]["straighten_auto"])
        with Library(self.settings) as library:
            library.catalog.save_horizon(1, -2.875)
        payload = self.get_json("/api/photos/1")[1]
        self.assertEqual(2.9, payload["straighten_auto"])
        self.assertNotIn("horizon", json.dumps(payload))
        self.assertNotIn("-2.875", json.dumps(payload))

    def test_straighten_auto_measures_an_unmeasured_frame_on_demand(self):
        url = "/api/photos/1/straighten-auto"
        vision = {"face_count": 0, "face_quality": None, "eye_quality": None, "feature_print": None, "horizon_deg": -2.875}
        with patch("lumen.library.analyze_faces", return_value=vision) as helper:
            self.assertIsNone(self.get_json("/api/photos/1")[1]["straighten_auto"])
            helper.assert_not_called()  # opening the frame never measures
            for body in ({"extra": 1}, {"photo_id": 1}):
                self.assertEqual(400, self.post_json(url, body)[0], body)
            for headers in ({"Origin": "https://attacker.example"}, {"Host": f"attacker.example:{self.server.server_port}"}):
                self.assertEqual(403, self.post_json(url, {}, headers=headers)[0])
            helper.assert_not_called()
            code, body = self.post_json("/api/photos/999/straighten-auto", {})
            self.assertEqual((400, {"error": "unknown photo ID: 999"}), (code, body))
            self.assertEqual((200, {"photo_id": 1, "straighten_auto": 2.9}), self.post_json(url, {}))
        self.assertEqual(2.9, self.get_json("/api/photos/1")[1]["straighten_auto"])
        with patch("lumen.library.analyze_faces", return_value=None):
            with Library(self.settings) as library:
                library.catalog.save_horizon(1, None)
            self.assertEqual((200, {"photo_id": 1, "straighten_auto": None}), self.post_json(url, {}))

    def test_develop_preview_returns_an_image_and_a_histogram(self):
        code, body = self.preview()
        self.assertEqual(200, code)
        self.assertTrue(body["image"].startswith("data:image/jpeg;base64,"))
        self.assertEqual({"y": [0.1, 0.2], "r": [0.3, 0.4], "g": [0.5, 0.6], "b": [0.7, 0.8]}, body["histogram"])
        self.assertEqual((5500.0, 3.0), (body["neutral_temperature"], body["neutral_tint"]))
        self.assertEqual({"contrast": 0.5}, self.calls[0]["settings"])
        self.assertTrue(self.calls[0]["histogram"])
        with Library(self.settings) as library:
            self.assertIsNone(library.develop_for(1), "the preview route never persists")

    def test_develop_preview_returns_supported_controls(self):
        """The panel disables what this file's decoder does not offer, so it needs every flag."""
        body = self.preview()[1]
        self.assertEqual({"contrast": True, "sharpness": False, "luminance_nr": True, "color_nr": True,
                          "lens_correction": True}, body["supported"])
        self.assertNotIn("lens_correction", body)

    def test_develop_preview_reports_the_native_size(self):
        """The Straighten group counts the megapixels an angle leaves, which the preview-sized render cannot say:
        the helper's decoded size, not the file's, since the two differ on a raw."""
        self.native = (3504, 2336)
        body = self.preview(settings={"straighten_deg": 2.0})[1]
        self.assertEqual((3504, 2336), (body["native_width"], body["native_height"]), "the decode, unturned and unscaled")
        self.native = (None, None)  # a helper built before it reported the size
        body = self.preview()[1]
        self.assertNotIn("native_width", body)
        self.assertNotIn("native_height", body)

    def test_develop_preview_clamps_an_oversized_long_edge(self):
        self.assertEqual(200, self.preview(long_edge=10**9)[0])
        self.assertEqual(2048, self.calls[0]["long_edge"])

    def test_develop_preview_renders_native_for_a_zero_long_edge(self):
        """Zoomed to 1:1, the panel asks for the raw's own size.

        Sharpening and noise reduction act on single pixels, so a preview scaled down to the
        viewport cannot show them however it was decoded. The viewport clamp does not apply:
        the raw's own dimensions already bound the request.
        """
        self.assertEqual(200, self.preview(long_edge=0)[0])
        self.assertEqual(0, self.calls[0]["long_edge"])

    def test_develop_preview_rejects_a_bad_long_edge(self):
        for value in (-1, 1.5, "512", True, None):
            self.assertEqual(400, self.preview(long_edge=value)[0], value)
        self.assertEqual([], self.calls)

    def test_develop_rejects_bad_settings_and_extra_keys(self):
        curve = [[0.5, 0], [0.4, 0.2], [0.6, 0.4], [0.8, 0.6], [1, 1]]
        for settings in ({"nope": 1}, {"contrast": 99}, {"curve": curve}, "x", {"contrast": float("nan")}):
            self.assertEqual(400, self.post_json("/api/photos/1/develop", {"settings": settings})[0], settings)
        self.assertEqual(400, self.post_json("/api/photos/1/develop", {"settings": {}, "extra": 1})[0])
        self.assertEqual(400, self.preview(extra=1)[0])
        self.assertEqual(400, self.post_json("/api/photos/1/develop", {})[0])
        self.assertEqual([], self.calls)

    def test_develop_empty_settings_clear_the_frame(self):
        self.post_json("/api/photos/1/develop", {"settings": {"contrast": 0.5}})
        code, body = self.post_json("/api/photos/1/develop", {"settings": {}})
        self.assertEqual((200, 1, None), (code, body["photo_id"], body["develop"]))
        with Library(self.settings) as library:
            self.assertIsNone(library.develop_for(1))
            self.assertEqual("refined", library.catalog.get_photo(1).preview_kind)

    def test_develop_full_size_render_failure_is_a_500(self):
        self.post_json("/api/photos/1/develop", {"settings": {"contrast": 0.5}})
        self.render_fails = True
        self.assertEqual(500, self.request("GET", "/full/1")[0])

    def test_develop_save_and_clear(self):
        code, body = self.post_json("/api/photos/1/develop", {"settings": {"contrast": 0.5}})
        self.assertEqual((200, {"photo_id": 1, "develop": {"contrast": 0.5}}), (code, {k: body[k] for k in ("photo_id", "develop")}))
        self.assertRegex(body["preview_url"], r"^/preview/1\?v=.+-developed-\d+$")
        with Library(self.settings) as library:
            self.assertEqual({"contrast": 0.5}, library.develop_for(1).to_dict())
        code, raw = self.request("DELETE", "/api/photos/1/develop")
        raw = json.loads(raw)
        self.assertEqual((200, None), (code, raw["develop"]))
        self.assertRegex(raw["preview_url"], r"^/preview/1\?v=.+-refined-\d+$")
        with Library(self.settings) as library:
            self.assertIsNone(library.develop_for(1))

    def test_apply_to_group_starts_a_job_and_validates_the_request(self):
        url = "/api/photos/1/develop/apply-to-group"
        second = self.root / "secret-folder" / "photo2.jpg"
        Image.new("RGB", (120, 90), (90, 110, 130)).save(second)
        with Library(self.settings) as library:
            library.import_path(second)
            library.merge_groups([group["id"] for group in library.list_groups()])
            with library.catalog.connection:
                library.catalog.connection.execute("UPDATE photos SET format = 'ARW'")
        self.assertEqual(400, self.post_json(url, {})[0], "no settings saved yet")
        self.post_json("/api/photos/1/develop", {"settings": {"contrast": 0.5}})
        self.assertEqual(400, self.post_json(url, {"extra": 1})[0])
        self.assertEqual(400, self.post_json("/api/photos/999/develop/apply-to-group", {})[0])
        self.assertEqual(403, self.post_json(url, {}, headers={"Origin": "https://attacker.example"})[0])
        code, job = self.post_json(url, {})
        finished = WebTests.wait_job(self, job["job_id"])
        self.assertEqual((202, "develop_group", "succeeded"), (code, job["kind"], finished["status"]))
        with Library(self.settings) as library:
            self.assertEqual({"contrast": 0.5}, library.develop_for(2).to_dict())
        self.assertNotIn(str(self.root), json.dumps(finished))

    def test_develop_rejects_cross_origin_and_foreign_host(self):
        for headers in ({"Origin": "https://attacker.example"}, {"Host": f"attacker.example:{self.server.server_port}"}):
            self.assertEqual(403, self.post_json("/api/photos/1/develop", {"settings": {}}, headers=headers)[0])
            self.assertEqual(403, self.post_json("/api/photos/1/develop/preview", {"settings": {}, "long_edge": 9}, headers=headers)[0])
            self.assertEqual(403, self.request("DELETE", "/api/photos/1/develop", headers)[0])
        self.assertEqual([], self.calls)

    def test_develop_unknown_photo_and_helper_failure_stay_public(self):
        self.assertEqual(400, self.post_json("/api/photos/999/develop", {"settings": {}})[0])
        self.render_fails = True
        for code, body in (self.preview(), self.post_json("/api/photos/1/develop", {"settings": {"contrast": 0.5}})):
            self.assertEqual(400, code)
            self.assertIn("could not develop", body["error"])
            text = json.dumps(body)
            self.assertNotIn(str(self.root), text)
            self.assertNotIn(self.photo.fingerprint, text)

    def test_full_size_serves_a_developed_render_only_for_developed_frames(self):
        full_dir = self.settings.cache_dir / "full"
        plain = full_dir / f"{self.photo.fingerprint}.jpg"
        full_dir.mkdir(parents=True)
        Image.new("RGB", (30, 20), "blue").save(plain)
        self.assertEqual(200, self.request("GET", "/full/1")[0])
        self.assertEqual([], self.calls, "an undeveloped frame keeps the embedded JPEG")
        self.post_json("/api/photos/1/develop", {"settings": {"contrast": 0.5}})
        self.calls.clear()
        code, body = self.request("GET", "/full/1")
        self.assertEqual(200, code)
        self.assertEqual((64, 48), Image.open(BytesIO(body)).size)
        self.assertEqual(1, len(self.calls))
        self.assertEqual(0, self.calls[0]["long_edge"])
        self.assertEqual(1, len([p for p in full_dir.glob(f"{self.photo.fingerprint}-*.jpg")]))
        self.request("GET", "/full/1")
        self.assertEqual(1, len(self.calls), "the second request is served from the cache")
        self.post_json("/api/photos/1/develop", {"settings": {"contrast": 0.6}})
        self.request("GET", "/full/1")
        self.assertEqual(2, len(list(full_dir.glob(f"{self.photo.fingerprint}-*.jpg"))))

    def test_full_size_and_previews_are_given_the_raw_developer(self):
        """A raw whose embedded JPEG is a thumbnail is rendered, so both callers must hand over the helper's path."""
        with patch("lumen.web.full_size_for", return_value=None) as full:
            self.assertEqual(404, self.request("GET", "/full/1")[0])
        self.assertEqual(self.settings.raw_developer_path, full.call_args.args[3])
        with Library(self.settings) as library:
            self.assertEqual(self.settings.raw_developer_path, library.previews.raw_developer)
