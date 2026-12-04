from __future__ import annotations

import shutil
import io
import math
import os
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from xml.etree import ElementTree

from PIL import Image, ImageCms, ImageDraw, ImageFont, ImageOps, JpegImagePlugin

from .composition import straightened_box
# Re-exported: Apple's Core Image raw pipeline (the native raw developer) decodes every raw in this list, including
# the Sony reduced-size lossless ARWs darktable's rawspeed refuses; darktable renders non-raws and XMP profiles.
from .domain import RAW_EXTENSIONS  # noqa: F401
from .previews import fingerprint_file
from .rawdevelop import render_raw
from .sidecars import SidecarWriter
from .tools import find_tool


EXPORT_PRESETS = {
    "full": {"long_edge": None, "quality": 92, "include_gps": True},
    "share": {"long_edge": 2048, "quality": 85, "include_gps": False},
    "web": {"long_edge": 1600, "quality": 82, "include_gps": False},
}


def validate_watermark(value: object) -> str | None:
    """Blank means no watermark; whitespace-only or unprintable text is an error."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 80 or not value.isprintable():
        raise ValueError("watermark must be 1 to 80 printable characters")
    return value.strip()


def _public_provenance(settings: dict) -> dict:
    """Export record embedded in shareable JPEGs: no absolute paths or source fingerprint."""
    public = {key: value for key, value in settings.items() if key not in ("command", "source_fingerprint")}
    if public.get("profile"):
        public["profile"] = Path(public["profile"]).name
    return public


def _descriptive_xmp(packet: bytes | str | None) -> dict:
    """Read the sharing fields only; never copy the original XMP packet."""
    if not packet:
        return {}
    try:
        root = ElementTree.fromstring(packet)
    except (ElementTree.ParseError, ValueError):
        return {}
    ns = {"rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
          "dc": "http://purl.org/dc/elements/1.1/",
          "xmp": "http://ns.adobe.com/xap/1.0/"}
    fields = {}
    for item in root.findall(".//rdf:Description", ns):
        value = item.get(f"{{{ns['xmp']}}}Rating")
        if value is None:
            value = item.findtext("xmp:Rating", namespaces=ns)
        if value is not None:
            try:
                rating = int(value)
                if 0 <= rating <= 5:
                    fields["rating"] = rating
            except ValueError:
                pass
        description = item.find("dc:description", ns)
        if description is not None:
            alternatives = description.findall("rdf:Alt/rdf:li", ns)
            chosen = next((alternative for alternative in alternatives if alternative.get("{http://www.w3.org/XML/1998/namespace}lang") == "x-default"), alternatives[0] if alternatives else description)
            fields["description"] = chosen.text or ""
        elif (value := item.get(f"{{{ns['dc']}}}description")) is not None:
            fields["description"] = value
        subject = item.find("dc:subject", ns)
        if subject is not None:
            fields["keywords"] = [keyword.text for keyword in subject.findall(".//rdf:li", ns) if keyword.text]
    return fields


@dataclass(frozen=True, slots=True)
class Capability:
    name: str
    available: bool
    executable: str | None
    purpose: str


@dataclass(frozen=True, slots=True)
class PipelineResult:
    success: bool
    returncode: int
    output: Path
    command: tuple[str, ...]
    message: str


@dataclass(frozen=True, slots=True)
class JpegExportResult(PipelineResult):
    settings: dict
    output_fingerprint: str


# A camera JPEG is already finished by the body: it is published as-is (one re-encode at the preset's quality for
# the crop, resize, metadata and provenance every export carries) without any renderer in between.
CAMERA_JPEG_EXTENSIONS = frozenset({".jpg", ".jpeg"})
DECODERS = frozenset({"darktable", "coreimage", "camera"})
DARKTABLE_MISSING = ("this export needs darktable, which is not installed: add it from Set Up Lumen… in the Lumen menu, "
                     "or run scripts/bootstrap.sh in a checkout")
# A full-size export render keeps the budget the macOS decoder had; the interactive preview keeps the shorter
# default in `rawdevelop`, so a slow export never makes the Develop tab feel hung.
EXPORT_RENDER_TIMEOUT_SECONDS = 600
# A full-size 16-bit working render of a 61 MP raw is about 490 MB, staged beside its copied original, so a failure
# with less than this free is reported as the full disk it almost certainly is.
EXPORT_MIN_FREE_BYTES = 2**30


def _gps_ifd(latitude: float, longitude: float) -> dict:
    def dms(value: float) -> tuple[float, float, float]:
        minutes, seconds = divmod(round(abs(value) * 3600, 2), 60)
        degrees, minutes = divmod(minutes, 60)
        return float(degrees), float(minutes), float(seconds)
    return {0: b"\x02\x03\x00\x00", 1: "S" if latitude < 0 else "N", 2: dms(latitude),
            3: "W" if longitude < 0 else "E", 4: dms(longitude)}


def _disk_full(directory: Path) -> list[str]:
    free = shutil.disk_usage(directory).free
    return [f"the disk holding the Lumen library is full ({free // 2**20} MB free); free at least 1 GB and export again"
            ] if free < EXPORT_MIN_FREE_BYTES else []


class DarktablePipeline:
    def __init__(self, executable: str | None, output_root: Path, raw_developer: Path | None = None):
        self.executable = executable
        self.output_root = output_root.resolve()
        self.raw_developer = raw_developer

    def export_jpeg(
        self, source: Path, profile: Path | None = None, *,
        crop: dict[str, object] | None = None, description: str | None = None,
        keywords: list[str] | None = None, rating: int | None = None, alt_text: str | None = None,
        caption_used: bool = False, reserved_paths: set[Path] | None = None, preset: str = "full",
        develop: dict[str, object] | None = None, stem_suffix: str | None = None,
        watermark: str | None = None, place: str | None = None, country: str | None = None,
        subfolder: str | None = None, gps: tuple[float, float] | None = None,
        captured_at: datetime | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> JpegExportResult:
        if preset not in EXPORT_PRESETS:
            raise ValueError(f"unknown export preset: {preset!r}")
        options = EXPORT_PRESETS[preset]
        watermark = validate_watermark(watermark)
        runner = runner or subprocess.run
        source = source.resolve()
        # The caller names the batch's folder; the containment check below still has the last word.
        directory = (self.output_root / "jpeg" / (subfolder or "")).resolve()
        if not directory.is_relative_to(self.output_root) or not directory.is_relative_to(self.output_root / "jpeg"):
            raise ValueError("JPEG output must stay inside the managed output directory")
        directory.mkdir(parents=True, exist_ok=True)
        stem = (f"{source.stem}-lumen" + ("" if preset == "full" else f"-{preset}")
                + (f"-{stem_suffix}" if stem_suffix else ""))
        destination = directory / f"{stem}.jpg"
        reserved = {path.resolve() for path in reserved_paths or ()}
        # A profile keeps the darktable route reachable; a camera JPEG needs no renderer at all; any other non-raw
        # has to take darktable, since the raw developer only decodes raws. Everything else — every raw in this
        # library — renders through the raw developer.
        suffix = source.suffix.lower()
        decoder = ("darktable" if profile is not None or (suffix not in RAW_EXTENSIONS and suffix not in CAMERA_JPEG_EXTENSIONS)
                   else "camera" if suffix in CAMERA_JPEG_EXTENSIONS else "coreimage")
        if decoder not in DECODERS:  # Provenance has to name the renderer; a new route declares itself here.
            raise ValueError(f"unknown export decoder: {decoder!r}")
        settings = {
            "preset": preset, "quality": options["quality"], "long_edge": options["long_edge"],
            "color_space": "sRGB", "include_gps": options["include_gps"], "caption_used": caption_used,
            "watermark": watermark is not None,
            "profile": str(profile.resolve()) if profile else None,
            "crop": crop, "source_fingerprint": "", "tool_version": "unknown", "decoder": decoder,
            "develop": develop, "command": [],
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        command: tuple[str, ...] = ()
        published: Path | None = None
        work: Path | None = None
        try:
            if decoder == "darktable" and not self.executable:
                raise RuntimeError(DARKTABLE_MISSING)
            if profile is not None and not profile.is_file():
                raise ValueError(f"profile does not exist: {profile}")
            if crop is not None:
                left, top, width, height = (crop[key] for key in ("left", "top", "width", "height"))
                if any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in (left, top, width, height)) or not all(math.isfinite(value) for value in (left, top, width, height)) or not (
                    0 <= left < 1 and 0 <= top < 1 and width > 0 and height > 0
                    and left + width <= 1 and top + height <= 1
                ):
                    raise ValueError("crop must be a bounded normalized rectangle")
            if develop and decoder == "darktable":
                # Rendering through darktable with none of the develop settings applied would publish a JPEG that
                # disagrees with the preview the photographer approved.
                raise ValueError("saved develop settings need the raw developer, which cannot render "
                                 + ("an XMP profile: export with one or the other" if profile is not None
                                    else f"a {source.suffix or 'non-raw'} file: develop applies to raws only"))
            if decoder == "coreimage":
                if self.raw_developer is None or not Path(self.raw_developer).is_file():
                    raise ValueError("the raw developer is missing; run scripts/bootstrap.sh to build it")
                version = runner(["/usr/bin/sw_vers", "-productVersion"], capture_output=True, text=True, timeout=30, check=False)
                settings["tool_version"] = f"macOS {version.stdout.strip() or 'unknown'} Core Image"
            elif decoder == "camera":
                settings["tool_version"] = f"Pillow {Image.__version__}"
            else:
                version = runner([self.executable, "--version"], capture_output=True, text=True, timeout=30, check=False)
                if version.returncode != 0:
                    raise RuntimeError(version.stderr.strip() or "could not probe darktable version")
                settings["tool_version"] = version.stdout.strip() or version.stderr.strip() or "unknown"
            with tempfile.TemporaryDirectory(prefix=".export-", dir=directory) as workspace:
                work = Path(workspace)
                (work / "source").mkdir()
                staged_source = work / "source" / source.name
                shutil.copyfile(source, staged_source)
                settings["source_fingerprint"] = fingerprint_file(staged_source)
                render = work / "render.tif"
                if decoder == "coreimage":
                    # DevelopError carries a photographer-safe message and is handled like any other failure below.
                    render_raw(staged_source, render, Path(self.raw_developer), settings=develop,
                               timeout=EXPORT_RENDER_TIMEOUT_SECONDS, runner=runner)
                    rendered = PipelineResult(True, 0, render, (str(self.raw_developer),), "")
                elif decoder == "camera":
                    rendered = PipelineResult(True, 0, staged_source, (), "")
                else:
                    rendered = self.run(staged_source, render, profile, runner=runner)
                command = rendered.command
                settings["command"] = list(command)
                if not rendered.success:
                    return JpegExportResult(False, rendered.returncode, destination, command,
                                            "; ".join(_disk_full(directory) + [rendered.message]), settings, "")
                with Image.open(rendered.output) as opened:
                    source_exif = opened.getexif()
                    descriptive = _descriptive_xmp(source_exif.get(700))
                    exif = Image.Exif()
                    for tag in (270, 271, 272, 305, 306, 315, 33432, 18246, 18249, 40091, 40092, 40093, 40094, 40095):
                        if tag in source_exif:
                            exif[tag] = source_exif[tag]
                    capture = dict(source_exif.get_ifd(34665))
                    capture.pop(40965, None)  # Interop IFD offset is meaningless in the new file.
                    capture[40961] = 1  # EXIF sRGB
                    # A capture time the photographer typed in Lumen, handed over only when the file has none: a stamp on
                    # the render is then the renderer's own (darktable writes the staged copy's mtime), so it is replaced.
                    typed_time = None
                    if captured_at is not None:
                        typed_time = capture[36867] = captured_at.strftime("%Y:%m:%d %H:%M:%S")
                    if options["include_gps"] and (camera_gps := source_exif.get_ifd(34853)):
                        exif[34853] = dict(camera_gps)
                    elif options["include_gps"] and gps is not None:  # a position the photographer typed in Lumen
                        exif[34853] = _gps_ifd(*gps)
                    exif[274] = 1  # Pixels are transposed below.
                    effective_description = description if description is not None else descriptive.get("description", source_exif.get(270, ""))
                    raw_keywords = source_exif.get(40094, b"")
                    exif_keywords = bytes(raw_keywords).decode("utf-16le", errors="replace").rstrip("\0")
                    effective_keywords = keywords if keywords is not None else descriptive.get("keywords", exif_keywords.split(";") if exif_keywords else [])
                    exif[270] = effective_description
                    exif[40094] = (";".join(effective_keywords) + "\0").encode("utf-16le")
                    effective_rating = rating if rating is not None else descriptive.get("rating", source_exif.get(18246, 0))
                    exif[18246] = max(0, effective_rating)  # EXIF Rating is unsigned; a rejected frame's -1 lives in the XMP.
                    # A full export of a camera JPEG with nothing to draw is lossless: the body's bytes are published
                    # as they are and every tag Lumen adds goes in through exiftool below. Share and web are size
                    # budgets, and a crop or watermark has to re-encode once, at the camera's own tables.
                    # The raw developer turns a raw itself; only a camera JPEG is turned here, and only by this one key.
                    angle = (develop or {}).get("straighten_deg") if decoder == "camera" else None
                    lossless = (decoder == "camera" and options["long_edge"] is None and crop is None and not watermark
                                and not angle)
                    if lossless:
                        settings["quality"] = "lossless"
                    encoding: dict[str, object] = {"quality": options["quality"]}
                    if decoder == "camera" and options["long_edge"] is None:
                        encoding = {"qtables": opened.quantization, "subsampling": JpegImagePlugin.get_sampling(opened)}
                    image = ImageOps.exif_transpose(opened).convert("RGB")
                    if icc := opened.info.get("icc_profile"):
                        image = ImageCms.profileToProfile(image, ImageCms.ImageCmsProfile(io.BytesIO(icc)), ImageCms.createProfile("sRGB"), outputMode="RGB")
                    elif decoder == "camera":
                        # A camera JPEG carries no profile: an EXIF ColorSpace of sRGB, or none at all (sRGB by the JPEG
                        # convention every viewer applies), needs no conversion; "uncalibrated" is a body set to AdobeRGB.
                        if source_exif.get_ifd(34665).get(40961, 1) != 1:
                            raise ValueError("the camera JPEG is not sRGB (AdobeRGB or uncalibrated); set the body to sRGB or export the raw")
                    else:
                        raise ValueError(f"{decoder} render has no ICC profile; cannot guarantee sRGB")
                    if angle:  # Pillow turns counterclockwise for a positive angle; straighten_deg is clockwise as seen.
                        image = image.rotate(-angle, Image.Resampling.BICUBIC).crop(straightened_box(*image.size, angle))
                    if crop is not None:
                        image = image.crop((round(left * image.width), round(top * image.height), round((left + width) * image.width), round((top + height) * image.height)))
                    if long_edge := options["long_edge"]:
                        image.thumbnail((long_edge, long_edge), Image.Resampling.LANCZOS)  # Never upscales.
                    if watermark:
                        size = max(14, image.height // 40)
                        inset = round(0.02 * min(image.size))
                        ImageDraw.Draw(image).text((image.width - inset, image.height - inset), watermark, fill="white",
                                                   font=ImageFont.load_default(size=size), anchor="rd",
                                                   stroke_width=max(1, size // 12), stroke_fill="black")
                    capture[40962], capture[40963] = image.size  # After any crop and resize.
                    exif[34665] = capture
                    temporary = work / "finished.jpg"
                    xmp = SidecarWriter._xmp(
                        effective_description, effective_keywords, rating=effective_rating, provenance=_public_provenance(settings), crop=crop,
                        develop=develop, alt_text=alt_text,
                        place=place, country=country,  # A place name travels with every preset; GPS does not.
                    ).encode("utf-8")
                    if lossless:
                        shutil.copyfile(staged_source, temporary)
                        # exiftool wants the packet from <x:xmpmeta>; Pillow embeds the XML declaration without complaint.
                        (work / "lumen.xmp").write_bytes(xmp.split(b"?>", 1)[1].lstrip() if xmp.startswith(b"<?xml") else xmp)
                        tags = [f"-EXIF:ImageDescription={effective_description}", f"-XPKeywords={';'.join(effective_keywords)}",
                                f"-IFD0:Rating={effective_rating}", f"-XMP<={work / 'lumen.xmp'}"]
                        if 34853 in exif and 34853 not in source_exif:  # a typed position; the camera's own fix is already in the file
                            tags += [f"-GPSLatitude={gps[0]}", f"-GPSLatitudeRef={gps[0]}", f"-GPSLongitude={gps[1]}", f"-GPSLongitudeRef={gps[1]}"]
                        if typed_time:
                            tags.append(f"-DateTimeOriginal={typed_time}")
                    else:
                        tags = []
                        image.save(temporary, format="JPEG", **encoding,
                                   exif=exif, icc_profile=ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes(), xmp=xmp)
                # Both of these need exiftool: Core Image's render carries no MakerNote at all, so the
                # transplant reads the original (exiftool rebases its absolute offsets), and Pillow cannot
                # write IPTC IIM, which Photo Mechanic and agency ingests still read instead of XMP.
                exiftool = find_tool("exiftool")
                if not exiftool:
                    raise RuntimeError("exiftool is required to preserve the camera MakerNote and write IPTC")
                iptc = ([f"-IPTC:Caption-Abstract={effective_description}"] if effective_description else [])
                iptc += [f"-IPTC:Keywords={keyword}" for keyword in effective_keywords]
                if iptc:  # Declares the values above as UTF-8; IIM defaults to Latin-1 without it.
                    iptc.insert(0, "-IPTC:CodedCharacterSet=UTF8")
                # Lumen's own tags go before -TagsFromFile: after it, exiftool reads "-XMP<=" as a copy redirection.
                copied = runner([exiftool, "-q", "-overwrite_original", *tags, "-TagsFromFile", str(staged_source), "-MakerNotes",
                                 *iptc, str(temporary)],
                                capture_output=True, text=True, timeout=120, check=False)
                if copied.returncode != 0:
                    raise RuntimeError(f"MakerNote and IPTC copy failed: {(copied.stderr or copied.stdout).strip()[:200]}")
                fingerprint = fingerprint_file(temporary)
                # A hard link publishes the complete file atomically and fails if
                # another export claimed this name in the meantime.
                suffix = 0
                while True:
                    try:
                        if destination in reserved:
                            raise FileExistsError(f"historical artifact path is reserved: {destination}")
                        os.link(temporary, destination)
                        published = destination
                        break
                    except FileExistsError:
                        suffix += 1
                        destination = directory / f"{stem}-{suffix}.jpg"
            return JpegExportResult(True, 0, destination, command, "JPEG exported", settings, fingerprint)
        except Exception as error:
            errors = _disk_full(directory) + [str(error)]
            if published is not None:
                try:
                    published.unlink(missing_ok=True)
                except Exception as cleanup_error:
                    errors.append(f"JPEG cleanup failed ({published}): {cleanup_error}")
            if work is not None and work.exists():
                try:
                    shutil.rmtree(work)
                except Exception as cleanup_error:
                    errors.append(f"workspace cleanup failed ({work}): {cleanup_error}")
            return JpegExportResult(False, 1, destination, command, "; ".join(errors), settings, "")

    def command(self, source: Path, destination: Path, profile: Path | None = None) -> list[str]:
        destination = destination.resolve()
        try:
            destination.relative_to(self.output_root)
        except ValueError as error:
            raise ValueError("pipeline output must stay inside the managed output directory") from error
        arguments = [self.executable, str(source.resolve())]
        if profile is not None:
            arguments.append(str(profile.resolve()))
        # Pin EXIF (1) + geotag (4) export so renders don't depend on the user's darktablerc.
        arguments.extend([str(destination), "--width", "0", "--height", "0",
                          "--core", "--conf", "plugins/lighttable/export/metadata_flags=5"])
        return arguments

    def run(
        self,
        source: Path,
        destination: Path,
        profile: Path | None = None,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> PipelineResult:
        source = source.resolve()
        destination = destination.resolve()
        if source == destination:
            raise ValueError("pipeline output cannot replace its source original")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            prefix=f"{destination.stem}.partial-",
            suffix=destination.suffix,
            dir=destination.parent,
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
        temporary_path.unlink()
        command = self.command(source, temporary_path, profile)
        try:
            completed = runner(command, capture_output=True, text=True, timeout=1800, check=False)
        except subprocess.TimeoutExpired:
            temporary_path.unlink(missing_ok=True)
            return PipelineResult(False, 124, destination, tuple(command), "darktable timed out after 1800 seconds")
        success = completed.returncode == 0 and temporary_path.exists()
        message = completed.stderr.strip() or completed.stdout.strip()
        if success:
            temporary_path.replace(destination)
        else:
            temporary_path.unlink(missing_ok=True)
        if completed.returncode == 0 and not success:
            message = "darktable exited successfully but produced no output"
        return PipelineResult(success, completed.returncode, destination, tuple(command), message)


class SirilPipeline:
    def __init__(self, executable: str, output_root: Path):
        self.executable = executable
        self.output_root = output_root.resolve()

    def command(self, script: Path) -> list[str]:
        script = script.resolve()
        try:
            script.relative_to(self.output_root)
        except ValueError as error:
            raise ValueError("Siril scripts must stay inside the managed output directory") from error
        if script.suffix.lower() not in {".ssf", ".siril"}:
            raise ValueError("Siril hook requires an .ssf or .siril script")
        return [self.executable, "-s", str(script)]

    def job_command(self, job_dir: Path, script: str = "stack.ssf") -> list[str]:
        """Managed astro batch run: job-local cwd and config, offline, argument array only."""
        if script not in ("stack.ssf", "blend.ssf"):
            raise ValueError("Siril jobs run only stack.ssf or blend.ssf")
        job_dir = job_dir.resolve()
        if job_dir.parent != self.output_root / "astro":
            raise ValueError("Siril jobs must run inside the managed astro output directory")
        return [self.executable, "-d", str(job_dir), "-i", str(job_dir / "siril.config"), "-o", "-s", str(job_dir / script)]

    def run(
        self,
        script: Path,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> PipelineResult:
        command = self.command(script)
        try:
            completed = runner(command, capture_output=True, text=True, timeout=7200, check=False)
        except subprocess.TimeoutExpired:
            return PipelineResult(False, 124, script, tuple(command), "Siril timed out after 7200 seconds")
        message = completed.stderr.strip() or completed.stdout.strip()
        return PipelineResult(completed.returncode == 0, completed.returncode, script, tuple(command), message)


class PipelineRegistry:
    def capabilities(self) -> dict[str, Capability]:
        darktable = find_tool("darktable-cli")
        siril = find_tool("siril-cli")
        return {
            "darktable": Capability(
                "darktable",
                darktable is not None,
                darktable,
                "RAW export and denoising with a user-supplied XMP profile",
            ),
            "siril": Capability(
                "siril",
                siril is not None,
                siril,
                "Astrophotography calibration and stacking scripts",
            ),
        }

    def darktable(self, output_root: Path, raw_developer: Path | None = None, *, required: bool = True) -> DarktablePipeline:
        """`required=False` is the JPEG export route: only a profile or a non-raw non-JPEG source needs darktable."""
        executable = find_tool("darktable-cli")
        if not executable and required:
            raise RuntimeError("darktable-cli is not installed")
        return DarktablePipeline(executable, output_root, raw_developer)

    def siril(self, output_root: Path) -> SirilPipeline:
        executable = find_tool("siril-cli")
        if not executable:
            raise RuntimeError("siril-cli is not installed")
        return SirilPipeline(executable, output_root)
