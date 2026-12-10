#!/usr/bin/env python3
"""Build and validate media-inventory.json — single LLM-ready catalog of repository media assets.

Usage:
  python scripts/update-media-inventory.py                    # Add new/changed assets & preserve existing rich metadata
  python scripts/update-media-inventory.py --reprobe          # Re-extract technical specs for all assets
  python scripts/update-media-inventory.py --refresh-auto     # Regenerate default descriptions/tags/contains for all assets
  python scripts/update-media-inventory.py --check            # Verify working-tree assets match media-inventory.json
  python scripts/update-media-inventory.py --check-committed  # Verify HEAD commit assets match committed media-inventory.json

Image entries carry a visual description in 'alt_text'. It is written by hand or by a one-off vision pass
(the script cannot see pixels), is kept across runs including --refresh-auto, and is reset to null when the
file's size changes.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import fnmatch
import json
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from urllib.parse import quote

try:
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = None
except ImportError:
    Image = None

try:
    import docx  # type: ignore
except ImportError:
    docx = None


WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
INVENTORY_FILE = "media-inventory.json"
GITHUB_OWNER = "adilentiq"
GITHUB_REPO = "test-images"
GITHUB_BRANCH = "main"

EXCLUDE_DIRS = {
    ".git",
    ".githooks",
    ".github",
    ".vscode",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "temp",
    "local",
}

ROOT_EXCLUDED_FILES = {
    "README.md",
    "LICENSE",
    "LICENSE.txt",
}

ASSET_TYPES: dict[str, tuple[str, str]] = {
    # Images
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".png": ("image", "image/png"),
    ".webp": ("image", "image/webp"),
    ".gif": ("image", "image/gif"),
    ".bmp": ("image", "image/bmp"),
    ".tif": ("image", "image/tiff"),
    ".tiff": ("image", "image/tiff"),
    ".svg": ("image", "image/svg+xml"),
    ".avif": ("image", "image/avif"),
    ".heic": ("image", "image/heic"),
    ".heif": ("image", "image/heif"),
    ".ico": ("image", "image/x-icon"),
    ".jfif": ("image", "image/jpeg"),
    # Audio
    ".mp3": ("audio", "audio/mpeg"),
    ".wav": ("audio", "audio/wav"),
    ".aiff": ("audio", "audio/aiff"),
    ".mp2": ("audio", "audio/mpeg"),
    ".ogg": ("audio", "audio/ogg"),
    ".flac": ("audio", "audio/flac"),
    ".m4a": ("audio", "audio/mp4"),
    ".aac": ("audio", "audio/aac"),
    # Video
    ".mp4": ("video", "video/mp4"),
    ".avi": ("video", "video/x-msvideo"),
    ".flv": ("video", "video/x-flv"),
    ".m4v": ("video", "video/x-m4v"),
    ".mkv": ("video", "video/x-matroska"),
    ".mov": ("video", "video/quicktime"),
    ".mpeg": ("video", "video/mpeg"),
    ".webm": ("video", "video/webm"),
    ".wmv": ("video", "video/x-ms-wmv"),
    # Documents
    ".pdf": ("document", "application/pdf"),
    ".doc": ("document", "application/msword"),
    ".docx": (
        "document",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    ".xls": ("document", "application/vnd.ms-excel"),
    ".xlsx": (
        "document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    ".pptx": (
        "document",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ),
    ".csv": ("document", "text/csv"),
    ".txt": ("document", "text/plain"),
    ".md": ("document", "text/markdown"),
    ".srt": ("subtitle", "application/x-subrip"),
    ".vtt": ("subtitle", "text/vtt"),
    # 3D
    ".glb": ("3d", "model/gltf-binary"),
    ".ply": ("3d", "application/ply"),
    # Archives
    ".zip": ("archive", "application/zip"),
}

DIRECT_CATEGORY_DESCRIPTIONS: dict[str, str] = {
    "3d": "3D generation or mesh test",
    "age": "age and demographic detection test",
    "audio": "audio processing or speech test",
    "common": "general-purpose media test",
    "controlnet": "ControlNet conditioning test",
    "controlnet_preprocess": "ControlNet preprocessing test",
    "garments": "virtual try-on / garment test",
    "image": "general image test",
    "image_background_removal": "background removal test",
    "image_masking": "face/body/object masking test",
    "image_upscale": "image super-resolution / upscaling test",
    "ipadapters": "IP-Adapter style/reference conditioning test",
    "operations": "image operations test",
    "other": "document / miscellaneous format test",
    "outpainting": "image outpainting test",
    "photo_maker": "PhotoMaker identity-preserving generation test",
    "pulid": "PuLID face identity generation test",
    "root": "root-level media test",
    "subtitles": "subtitle or video translation test",
    "textInference": "text/document inference test",
    "training": "LoRA / model training dataset validation test",
    "video": "video processing or generation test",
    "video_inference": "image-to-video / character animation inference test",
    "watermark": "watermark detection or removal test",
}

PIPELINE_BASES = [
    ("text_to_image", "text-to-image"),
    ("text2img", "text-to-image"),
    ("image_to_image", "image-to-image"),
    ("img2img", "image-to-image"),
    ("inpainting", "inpainting"),
    ("outpainting", "outpainting"),
]

PIPELINE_MODIFIERS = [
    ("ace_plus_plus", "ACE++"),
    ("advanced_features", "advanced features"),
    ("controlnet", "ControlNet"),
    ("embeddings", "embeddings"),
    ("ip_adapter", "IP-Adapter"),
    ("ipadapter", "IP-Adapter"),
    ("instantid", "InstantID"),
    ("pulid", "PuLID"),
    ("lora", "LoRA"),
    ("lycoris", "LyCORIS"),
    ("outpaint", "outpainting"),
    ("refiner", "Refiner"),
    ("vae", "VAE"),
]

NOISE_TOKENS = {
    "a",
    "an",
    "and",
    "by",
    "copy",
    "example",
    "examples",
    "file",
    "files",
    "for",
    "guide",
    "i",
    "image",
    "images",
    "img",
    "in",
    "init",
    "input",
    "input1",
    "input2",
    "input3",
    "mb",
    "max",
    "min",
    "no",
    "of",
    "ok",
    "or",
    "out",
    "output",
    "s",
    "sample",
    "sec",
    "seconds",
    "test",
    "the",
    "to",
    "v1",
    "v2",
    "valid",
    "video",
    "with",
}

OPTIONAL_EXTRA_STRING_FIELDS = ("transcript_path", "source", "license", "notes", "caption", "alt_text")

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
DIM_TOKEN_RE = re.compile(r"^\d+x\d+$", re.I)


def is_supported_rel_path(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    if any(part in EXCLUDE_DIRS for part in parts[:-1]):
        return False
    name = parts[-1]
    if len(parts) == 1 and name in ROOT_EXCLUDED_FILES:
        return False
    suffix = Path(name).suffix.lower()
    if suffix == ".md" and len(parts) == 1:
        return False
    return suffix in ASSET_TYPES


def scan_files(root_dir: Path) -> list[Path]:
    files: list[Path] = []
    for item in root_dir.rglob("*"):
        if not item.is_file():
            continue
        rel_posix = item.relative_to(root_dir).as_posix()
        if is_supported_rel_path(rel_posix):
            files.append(item)
    return sorted(
        files,
        key=lambda p: (p.relative_to(root_dir).as_posix().lower(), p.relative_to(root_dir).as_posix()),
    )


def parse_gitattributes_lfs_patterns(root_dir: Path) -> list[str]:
    attr_file = root_dir / ".gitattributes"
    patterns: list[str] = []
    if not attr_file.is_file():
        return patterns
    for raw_line in attr_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 2 and "filter=lfs" in parts[1:]:
            patterns.append(parts[0])
    return patterns


def detect_storage_map(root_dir: Path, rel_paths: list[str]) -> dict[str, str]:
    if not rel_paths:
        return {}
    result: dict[str, str] = {}
    if shutil.which("git") and (root_dir / ".git").exists():
        try:
            # 1. Inspect actual Git index blobs so plain blobs committed without LFS
            #    resolve via raw.githubusercontent.com instead of 404ing on media.githubusercontent.com.
            ls_proc = subprocess.run(
                ["git", "ls-files", "-z", "-s"],
                cwd=root_dir,
                capture_output=True,
                check=True,
            )
            index_oids: dict[str, str] = {}
            for entry in ls_proc.stdout.decode("utf-8", errors="replace").split("\0"):
                if "\t" not in entry:
                    continue
                meta, path_part = entry.split("\t", 1)
                parts = meta.split()
                if len(parts) >= 2:
                    index_oids[path_part] = parts[1]

            tracked_oids = sorted({index_oids[p] for p in rel_paths if p in index_oids})
            if tracked_oids:
                chk_proc = subprocess.run(
                    ["git", "cat-file", "--batch-check=%(objectname) %(objectsize)"],
                    cwd=root_dir,
                    input=("\n".join(tracked_oids) + "\n").encode("ascii"),
                    capture_output=True,
                    check=True,
                )
                small_oids: list[str] = []
                for line in chk_proc.stdout.decode("ascii", errors="replace").splitlines():
                    oid_s, size_s = line.split(" ", 1)
                    if int(size_s) < 350:
                        small_oids.append(oid_s)

                lfs_oids: set[str] = set()
                if small_oids:
                    cat_proc = subprocess.run(
                        ["git", "cat-file", "--batch"],
                        cwd=root_dir,
                        input=("\n".join(small_oids) + "\n").encode("ascii"),
                        capture_output=True,
                        check=True,
                    )
                    buf = cat_proc.stdout
                    pos = 0
                    n = len(buf)
                    while pos < n:
                        nl = buf.find(b"\n", pos)
                        if nl == -1:
                            break
                        header = buf[pos:nl].decode("ascii", errors="replace").split()
                        oid_s = header[0]
                        size = int(header[2])
                        body_start = nl + 1
                        body = buf[body_start : body_start + size]
                        if body.startswith(b"version https://git-lfs.github.com/spec/v1"):
                            lfs_oids.add(oid_s)
                        pos = body_start + size + 1

                for p in rel_paths:
                    if p in index_oids:
                        result[p] = "lfs" if index_oids[p] in lfs_oids else "git"

            remaining = [p for p in rel_paths if p not in result]
            if not remaining:
                return result

            payload = ("\0".join(remaining) + "\0").encode("utf-8")
            proc = subprocess.run(
                ["git", "check-attr", "-z", "--stdin", "filter"],
                cwd=root_dir,
                input=payload,
                capture_output=True,
                check=True,
            )
            tokens = proc.stdout.decode("utf-8", errors="replace").split("\0")
            for idx in range(0, len(tokens) - 2, 3):
                path_part = tokens[idx]
                val = tokens[idx + 2]
                result[path_part] = "lfs" if val == "lfs" else "git"
            if len(result) == len(rel_paths):
                return result
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    patterns = parse_gitattributes_lfs_patterns(root_dir)
    for rel in rel_paths:
        if rel not in result:
            name = rel.rsplit("/", 1)[-1]
            is_lfs = any(fnmatch.fnmatchcase(name, pat) or fnmatch.fnmatchcase(rel, pat) for pat in patterns)
            result[rel] = "lfs" if is_lfs else "git"
    return result


def build_asset_url(rel_posix: str, storage: str) -> str:
    encoded = quote(rel_posix, safe="/")
    if storage == "lfs":
        return f"https://media.githubusercontent.com/media/{GITHUB_OWNER}/{GITHUB_REPO}/{GITHUB_BRANCH}/{encoded}"
    return f"https://raw.githubusercontent.com/{GITHUB_OWNER}/{GITHUB_REPO}/{GITHUB_BRANCH}/{encoded}"


TEXT_ASSET_EXTENSIONS = {".txt", ".csv", ".md", ".srt", ".vtt"}


def get_size_and_pointer_status(file_path: Path) -> tuple[int, bool]:
    st_size = file_path.stat().st_size
    if st_size < 512:
        try:
            with file_path.open("rb") as fh:
                head = fh.read(256)
            if head.startswith(b"version https://git-lfs.github.com/spec/v1"):
                text = head.decode("utf-8", errors="replace")
                for line in text.splitlines():
                    if line.startswith("size "):
                        return int(line.split()[1]), True
        except (OSError, ValueError):
            pass
    if file_path.suffix.lower() in TEXT_ASSET_EXTENSIONS:
        try:
            return len(file_path.read_bytes().replace(b"\r\n", b"\n")), False
        except OSError:
            pass
    return st_size, False


def parse_svg_dimensions(file_path: Path) -> tuple[int | None, int | None]:
    try:
        root = ET.parse(file_path).getroot()
        w_raw = root.attrib.get("width", "")
        h_raw = root.attrib.get("height", "")
        w_match = re.match(r"^(\d+(?:\.\d+)?)", w_raw.strip())
        h_match = re.match(r"^(\d+(?:\.\d+)?)", h_raw.strip())
        if w_match and h_match:
            return int(round(float(w_match.group(1)))), int(round(float(h_match.group(1))))
        view_box = root.attrib.get("viewBox", "")
        parts = re.split(r"[\s,]+", view_box.strip())
        if len(parts) == 4:
            return int(round(float(parts[2]))), int(round(float(parts[3])))
    except Exception:
        pass
    return None, None


def run_ffprobe(file_path: Path) -> dict | None:
    if not shutil.which("ffprobe"):
        return None
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration:format_tags=title:stream=codec_type,width,height,sample_rate,channels,r_frame_rate,pix_fmt",
                "-of",
                "json",
                str(file_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout)
    except Exception:
        pass
    return None


def parse_frame_rate(raw_rate: str | None) -> float | None:
    if not raw_rate or raw_rate == "0/0":
        return None
    try:
        if "/" in raw_rate:
            num_s, den_s = raw_rate.split("/", 1)
            den = float(den_s)
            if den == 0:
                return None
            val = float(num_s) / den
        else:
            val = float(raw_rate)
        return round(val, 2) if val > 0 else None
    except ValueError:
        return None


def probe_asset(file_path: Path, asset_type: str) -> dict:
    _, is_pointer = get_size_and_pointer_status(file_path)
    if is_pointer:
        return {}

    suffix = file_path.suffix.lower()
    specs: dict = {}

    if asset_type == "image":
        if suffix == ".svg":
            w, h = parse_svg_dimensions(file_path)
            specs["width"] = w
            specs["height"] = h
            specs["has_alpha"] = True
            return specs

        if Image is not None and suffix not in {".heic", ".heif"}:
            try:
                with Image.open(file_path) as im:
                    w, h = im.size
                    has_alpha = (
                        im.mode in ("RGBA", "LA", "PA", "RGBa", "La")
                        or (im.mode == "P" and "transparency" in im.info)
                    )
                    specs["width"] = int(w)
                    specs["height"] = int(h)
                    specs["has_alpha"] = bool(has_alpha)
                    return specs
            except Exception:
                pass

        probe = run_ffprobe(file_path)
        if probe:
            for stream in probe.get("streams", []):
                if stream.get("width") and stream.get("height"):
                    pix_fmt = str(stream.get("pix_fmt") or "")
                    specs["width"] = int(stream["width"])
                    specs["height"] = int(stream["height"])
                    specs["has_alpha"] = "a" in pix_fmt and pix_fmt not in {"gray", "yuv420p", "yuvj420p", "yuv444p", "yuvj444p"}
                    break
        return specs

    if asset_type == "audio":
        probe = run_ffprobe(file_path)
        if probe:
            fmt = probe.get("format") or {}
            dur = fmt.get("duration")
            specs["duration_seconds"] = round(float(dur), 2) if dur is not None else None
            tags = fmt.get("tags") or {}
            title = tags.get("title") or tags.get("TITLE")
            if isinstance(title, str) and title.strip():
                specs["_embedded_title"] = title.strip()
            for stream in probe.get("streams", []):
                if stream.get("codec_type") == "audio":
                    sr = stream.get("sample_rate")
                    ch = stream.get("channels")
                    specs["sample_rate"] = int(sr) if sr is not None else None
                    specs["channels"] = int(ch) if ch is not None else None
                    break
        return specs

    if asset_type == "video":
        probe = run_ffprobe(file_path)
        if probe:
            fmt = probe.get("format") or {}
            dur = fmt.get("duration")
            specs["duration_seconds"] = round(float(dur), 2) if dur is not None else None
            has_audio = False
            for stream in probe.get("streams", []):
                ctype = stream.get("codec_type")
                if ctype == "video" and "width" not in specs and stream.get("width"):
                    specs["width"] = int(stream["width"])
                    specs["height"] = int(stream["height"])
                    specs["frame_rate"] = parse_frame_rate(stream.get("r_frame_rate"))
                elif ctype == "audio":
                    has_audio = True
            specs["has_audio"] = has_audio
        return specs

    if asset_type in {"document", "subtitle"}:
        if suffix in {".txt", ".csv", ".md", ".srt", ".vtt"}:
            try:
                txt = file_path.read_text(encoding="utf-8", errors="replace").strip()
                specs["text_preview"] = re.sub(r"\s+", " ", txt)[:280] if txt else None
            except OSError:
                specs["text_preview"] = None
        elif suffix == ".docx" and docx is not None:
            try:
                doc = docx.Document(str(file_path))
                paras = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
                joined = " ".join(paras).strip()
                specs["text_preview"] = re.sub(r"\s+", " ", joined)[:280] if joined else None
            except Exception:
                specs["text_preview"] = None
        return specs

    if asset_type == "archive":
        if suffix == ".zip":
            try:
                with zipfile.ZipFile(file_path, "r") as zf:
                    files_inside = [info for info in zf.infolist() if not info.is_dir()]
                    specs["file_count"] = len(files_inside)
            except Exception:
                specs["file_count"] = None
        return specs

    if asset_type == "3d" and suffix == ".ply":
        try:
            with file_path.open("rb") as fh:
                header = fh.read(2048).decode("ascii", errors="ignore")
            m = re.search(r"^element\s+vertex\s+(\d+)", header, re.M)
            if m:
                specs["vertex_count"] = int(m.group(1))
        except OSError:
            pass
        return specs

    return specs


def describe_category(category: str) -> str:
    clean = category.strip()
    if clean in DIRECT_CATEGORY_DESCRIPTIONS:
        return DIRECT_CATEGORY_DESCRIPTIONS[clean]

    normalized = clean.replace(" ", "")
    base_label = None
    remainder = normalized
    for prefix, label in PIPELINE_BASES:
        if normalized == prefix or normalized.startswith(prefix + "_"):
            base_label = label
            remainder = normalized[len(prefix) :].lstrip("_")
            break

    if base_label:
        mods: list[str] = []
        for token, mod_label in PIPELINE_MODIFIERS:
            if token in remainder and mod_label not in mods:
                mods.append(mod_label)
        if mods:
            return f"{base_label} ({' + '.join(mods)}) pipeline test"
        return f"{base_label} pipeline test"

    return f"{clean.replace('_', ' ')} media test"


def extract_subject_tokens(rel_posix: str) -> list[str]:
    p = Path(rel_posix)
    stem = p.stem
    if UUID_RE.match(stem):
        stem = ""
    raw_parts = list(p.parts[1:-1]) + ([stem] if stem else [])
    subjects: list[str] = []
    for chunk in raw_parts:
        cleaned = re.sub(r"\(\d+\)", " ", chunk)
        tokens = re.split(r"[_\-\s\.]+", cleaned)
        filtered = [
            tok.lower()
            for tok in tokens
            if tok
            and not tok.isdigit()
            and not DIM_TOKEN_RE.match(tok)
            and not re.match(r"^\d+(?:s|sec|mb|k|fps|hz|px)$", tok.lower())
            and tok.lower() not in NOISE_TOKENS
        ]
        if filtered:
            phrase = " ".join(filtered)
            if phrase not in subjects:
                subjects.append(phrase)
    return subjects[:6]


def infer_role(rel_posix: str) -> str | None:
    lower = rel_posix.lower()
    parts = lower.split("/")
    stem = Path(lower).stem
    if "negative" in parts:
        return "negative validation fixture"
    if "positive" in parts:
        return "positive validation fixture"
    if "mask" in stem:
        return "mask input"
    if "output" in parts or stem.endswith("_output"):
        return "reference output"
    if any(k in stem for k in ("input", "guide", "init")):
        return "input/conditioning asset"
    return None


def generate_default_semantics(
    rel_posix: str,
    category: str,
    asset_type: str,
    specs: dict,
    sidecar_caption: str | None,
) -> tuple[str, list[str], list[str]]:
    cat_desc = describe_category(category)
    role = infer_role(rel_posix)
    stem = Path(rel_posix).stem
    readable_name = "reference sample" if UUID_RE.match(stem) else re.sub(r"[_\-]+", " ", stem).strip()
    ext_upper = Path(rel_posix).suffix.lstrip(".").upper()

    detail_bits: list[str] = []
    if asset_type == "image":
        if specs.get("width") and specs.get("height"):
            detail_bits.append(f"{specs['width']}x{specs['height']}")
        if specs.get("has_alpha"):
            detail_bits.append("transparent/alpha")
    elif asset_type == "audio":
        if specs.get("duration_seconds") is not None:
            detail_bits.append(f"{specs['duration_seconds']}s")
        if specs.get("sample_rate"):
            detail_bits.append(f"{specs['sample_rate']}Hz")
    elif asset_type == "video":
        if specs.get("width") and specs.get("height"):
            detail_bits.append(f"{specs['width']}x{specs['height']}")
        if specs.get("duration_seconds") is not None:
            detail_bits.append(f"{specs['duration_seconds']}s")
        if specs.get("has_audio") is True:
            detail_bits.append("with audio")
        elif specs.get("has_audio") is False:
            detail_bits.append("silent")
    elif asset_type == "archive" and specs.get("file_count") is not None:
        detail_bits.append(f"{specs['file_count']} files")

    if ext_upper:
        detail_bits.append(ext_upper)
    spec_suffix = f" ({', '.join(detail_bits)})" if detail_bits else ""

    embedded_title = specs.get("_embedded_title")
    type_label = "3D model" if asset_type == "3d" else asset_type.capitalize()
    role_prefix = f"{role.capitalize()} " if role else f"{type_label} "
    if sidecar_caption:
        description = f"{role_prefix}'{readable_name}' for {cat_desc}: {sidecar_caption}{spec_suffix}."
    elif embedded_title and embedded_title.lower() not in readable_name.lower():
        description = f"{role_prefix}'{readable_name}' ({embedded_title}) for {cat_desc}{spec_suffix}."
    else:
        description = f"{role_prefix}'{readable_name}' for {cat_desc}{spec_suffix}."

    contains = extract_subject_tokens(rel_posix)
    if embedded_title and embedded_title.lower() not in {c.lower() for c in contains}:
        if not embedded_title.lower().startswith("audio_"):
            contains.append(embedded_title.lower())
    if specs.get("has_alpha") and "transparent background" not in contains and "transparent" in rel_posix.lower():
        contains.append("transparent background")

    tags: list[str] = []
    for candidate in [
        asset_type,
        ext_upper.lower(),
        category.strip().lower().replace(" ", "_"),
        *(p.lower() for p in Path(rel_posix).parts[1:-1]),
    ]:
        if candidate and candidate not in tags and candidate != "root":
            tags.append(candidate)
    if role:
        role_tag = role.split()[0]
        if role_tag not in tags:
            tags.append(role_tag)
    if specs.get("has_alpha") and "alpha" not in tags:
        tags.append("alpha")

    return description, contains, tags


def find_sidecar_caption(file_path: Path, asset_type: str) -> str | None:
    if asset_type != "image":
        return None
    txt_sibling = file_path.with_suffix(".txt")
    if txt_sibling.is_file():
        _, is_ptr = get_size_and_pointer_status(txt_sibling)
        if not is_ptr:
            try:
                text = txt_sibling.read_text(encoding="utf-8", errors="replace").strip()
                if text and len(text) <= 500:
                    return re.sub(r"\s+", " ", text)
            except OSError:
                pass
    return None


def validate_entry_fields(path_str: str, entry: dict, root_dir: Path) -> None:
    str_or_none = ("alt_text", "caption", "transcript", "language", "text_preview")
    for field in str_or_none:
        if field in entry and entry[field] is not None and not isinstance(entry[field], str):
            raise ValueError(f"{INVENTORY_FILE}: '{field}' on '{path_str}' must be a string or null")

    if not isinstance(entry.get("description"), str) or not entry["description"].strip():
        raise ValueError(f"{INVENTORY_FILE}: 'description' on '{path_str}' must be a non-empty string")

    for list_field in ("contains", "tags"):
        val = entry.get(list_field)
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ValueError(f"{INVENTORY_FILE}: '{list_field}' on '{path_str}' must be a list of strings")

    for extra_str in ("transcript_path", "source", "license", "notes"):
        if extra_str in entry and entry[extra_str] is not None and not isinstance(entry[extra_str], str):
            raise ValueError(f"{INVENTORY_FILE}: '{extra_str}' on '{path_str}' must be a string")

    t_path = entry.get("transcript_path")
    if isinstance(t_path, str) and t_path and not (root_dir / t_path).is_file():
        raise ValueError(f"{INVENTORY_FILE}: transcript_path '{t_path}' on '{path_str}' does not exist")


def load_existing_inventory(root_dir: Path) -> dict[str, dict]:
    inv_path = root_dir / INVENTORY_FILE
    if not inv_path.is_file():
        return {}
    data = json.loads(inv_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("assets"), list):
        raise ValueError(f"{INVENTORY_FILE} must be a JSON object with an 'assets' list")
    by_path: dict[str, dict] = {}
    for item in data["assets"]:
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            by_path[item["path"]] = item
    return by_path


def assemble_entry(
    file_path: Path,
    root_dir: Path,
    storage: str,
    size_bytes: int,
    existing: dict | None,
    probed_specs: dict | None,
    refresh_auto: bool,
) -> dict:
    rel = file_path.relative_to(root_dir)
    path_str = rel.as_posix()
    category = rel.parts[0] if len(rel.parts) > 1 else "root"
    asset_type, mime_type = ASSET_TYPES[file_path.suffix.lower()]

    reuse_specs = existing is not None and existing.get("size_bytes") == size_bytes and probed_specs is None
    specs = existing if reuse_specs else (probed_specs or {})

    sidecar_caption = find_sidecar_caption(file_path, asset_type)
    default_desc, default_contains, default_tags = generate_default_semantics(
        path_str, category, asset_type, specs, sidecar_caption
    )

    use_existing_semantics = existing is not None and not refresh_auto
    description = (
        existing["description"]
        if (use_existing_semantics and isinstance(existing.get("description"), str) and existing["description"].strip())
        else default_desc
    )
    contains = (
        existing["contains"]
        if (use_existing_semantics and isinstance(existing.get("contains"), list))
        else default_contains
    )
    tags = (
        existing["tags"]
        if (use_existing_semantics and isinstance(existing.get("tags"), list))
        else default_tags
    )
    # Hand-written fields (alt_text, transcript, language) are never auto-generated, so --refresh-auto keeps them.
    manual = existing or {}
    # alt_text describes the pixels; drop it when the file content changed so it is not silently stale.
    alt_text = manual.get("alt_text") if manual.get("size_bytes") == size_bytes else None

    entry: dict = {
        "path": path_str,
        "url": build_asset_url(path_str, storage),
        "storage": storage,
        "type": asset_type,
        "mime": mime_type,
        "category": category,
        "size_bytes": size_bytes,
    }

    if asset_type == "image":
        entry["width"] = specs.get("width")
        entry["height"] = specs.get("height")
        entry["has_alpha"] = specs.get("has_alpha")
        entry["description"] = description
        entry["alt_text"] = alt_text
        entry["caption"] = (
            existing.get("caption")
            if (use_existing_semantics and "caption" in existing)
            else sidecar_caption
        )
        entry["contains"] = contains
        entry["tags"] = tags
    elif asset_type == "audio":
        entry["duration_seconds"] = specs.get("duration_seconds")
        entry["sample_rate"] = specs.get("sample_rate")
        entry["channels"] = specs.get("channels")
        entry["description"] = description
        entry["transcript"] = manual.get("transcript")
        entry["language"] = manual.get("language")
        entry["contains"] = contains
        entry["tags"] = tags
    elif asset_type == "video":
        entry["width"] = specs.get("width")
        entry["height"] = specs.get("height")
        entry["duration_seconds"] = specs.get("duration_seconds")
        entry["frame_rate"] = specs.get("frame_rate")
        entry["has_audio"] = specs.get("has_audio")
        entry["description"] = description
        entry["transcript"] = manual.get("transcript")
        entry["language"] = manual.get("language")
        entry["contains"] = contains
        entry["tags"] = tags
    elif asset_type in {"document", "subtitle"}:
        entry["text_preview"] = (
            existing.get("text_preview")
            if (use_existing_semantics and existing.get("size_bytes") == size_bytes and "text_preview" in existing)
            else specs.get("text_preview")
        )
        entry["description"] = description
        if asset_type == "subtitle":
            entry["language"] = manual.get("language")
        entry["contains"] = contains
        entry["tags"] = tags
    elif asset_type == "archive":
        entry["file_count"] = specs.get("file_count")
        entry["description"] = description
        entry["contains"] = contains
        entry["tags"] = tags
    else:  # 3d
        if specs.get("vertex_count") is not None:
            entry["vertex_count"] = specs["vertex_count"]
        entry["description"] = description
        entry["contains"] = contains
        entry["tags"] = tags

    if existing is not None:
        for extra_key in OPTIONAL_EXTRA_STRING_FIELDS:
            if extra_key not in entry and extra_key in existing and existing[extra_key] is not None:
                entry[extra_key] = existing[extra_key]

    validate_entry_fields(path_str, entry, root_dir)
    return entry


def build_inventory(
    root_dir: Path,
    *,
    reprobe: bool = False,
    refresh_auto: bool = False,
    probe_missing: bool = True,
) -> tuple[dict, dict[str, dict]]:
    existing_by_path = load_existing_inventory(root_dir)
    files = scan_files(root_dir)
    rel_paths = [p.relative_to(root_dir).as_posix() for p in files]
    storage_map = detect_storage_map(root_dir, rel_paths)
    sizes: dict[str, int] = {}
    to_probe: list[tuple[str, Path, str]] = []

    for file_path, rel_str in zip(files, rel_paths):
        sz, _ = get_size_and_pointer_status(file_path)
        sizes[rel_str] = sz
        asset_type = ASSET_TYPES[file_path.suffix.lower()][0]
        prev = existing_by_path.get(rel_str)
        needs_probe = reprobe or prev is None or prev.get("size_bytes") != sz
        if probe_missing and needs_probe:
            to_probe.append((rel_str, file_path, asset_type))

    probed_map: dict[str, dict] = {}
    if to_probe:
        def _worker(item: tuple[str, Path, str]) -> tuple[str, dict]:
            r_str, f_path, a_type = item
            return r_str, probe_asset(f_path, a_type)

        with ThreadPoolExecutor(max_workers=8) as pool:
            for r_str, res in pool.map(_worker, to_probe):
                probed_map[r_str] = res

    entries: list[dict] = []
    summary_by_type: dict[str, int] = {}
    for file_path, rel_str in zip(files, rel_paths):
        entry = assemble_entry(
            file_path=file_path,
            root_dir=root_dir,
            storage=storage_map[rel_str],
            size_bytes=sizes[rel_str],
            existing=existing_by_path.get(rel_str),
            probed_specs=probed_map.get(rel_str),
            refresh_auto=refresh_auto,
        )
        entries.append(entry)
        t = entry["type"]
        summary_by_type[t] = summary_by_type.get(t, 0) + 1

    catalog = {
        "schema_version": 1,
        "repository": f"{GITHUB_OWNER}/{GITHUB_REPO}",
        "branch": GITHUB_BRANCH,
        "asset_count": len(entries),
        "summary_by_type": dict(sorted(summary_by_type.items())),
        "assets": entries,
    }
    return catalog, existing_by_path


def render_inventory(catalog: dict) -> str:
    return json.dumps(catalog, indent=2, ensure_ascii=False) + "\n"


def check_working_tree(root_dir: Path) -> int:
    inv_path = root_dir / INVENTORY_FILE
    if not inv_path.is_file():
        print(
            f"ERROR: {INVENTORY_FILE} is missing. Run 'python scripts/update-media-inventory.py' first.",
            file=sys.stderr,
        )
        return 1

    try:
        catalog, existing_by_path = build_inventory(root_dir, probe_missing=False)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"ERROR: Invalid {INVENTORY_FILE}: {exc}", file=sys.stderr)
        return 1

    disk_paths = {e["path"] for e in catalog["assets"]}
    inv_paths = set(existing_by_path.keys())
    missing = sorted(disk_paths - inv_paths)
    orphaned = sorted(inv_paths - disk_paths)
    changed_size = sorted(
        e["path"]
        for e in catalog["assets"]
        if e["path"] in existing_by_path and existing_by_path[e["path"]].get("size_bytes") != e["size_bytes"]
    )

    if missing or orphaned or changed_size:
        print(f"ERROR: {INVENTORY_FILE} is out of sync with repository media assets:", file=sys.stderr)
        if missing:
            sample = ", ".join(missing[:10]) + (f" (+{len(missing) - 10} more)" if len(missing) > 10 else "")
            print(f"  Missing from {INVENTORY_FILE} ({len(missing)}): {sample}", file=sys.stderr)
        if orphaned:
            sample = ", ".join(orphaned[:10]) + (f" (+{len(orphaned) - 10} more)" if len(orphaned) > 10 else "")
            print(f"  Removed from disk but still in {INVENTORY_FILE} ({len(orphaned)}): {sample}", file=sys.stderr)
        if changed_size:
            sample = ", ".join(changed_size[:10])
            print(f"  Modified size_bytes ({len(changed_size)}): {sample}", file=sys.stderr)
        print(
            f"Run 'python scripts/update-media-inventory.py' and stage {INVENTORY_FILE}.",
            file=sys.stderr,
        )
        return 1

    existing_raw = inv_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    rendered = render_inventory(catalog)
    if existing_raw != rendered:
        print(
            f"ERROR: {INVENTORY_FILE} has stale computed fields or formatting. "
            f"Run 'python scripts/update-media-inventory.py' and stage {INVENTORY_FILE}.",
            file=sys.stderr,
        )
        return 1

    print(f"OK: {INVENTORY_FILE} is up to date ({catalog['asset_count']} assets verified).")
    return 0


def check_committed_head(root_dir: Path) -> int:
    try:
        ls_proc = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "HEAD"],
            cwd=root_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"ERROR: Unable to inspect HEAD tree: {exc}", file=sys.stderr)
        return 1

    head_files = ls_proc.stdout.splitlines()
    if INVENTORY_FILE not in head_files:
        print(
            f"ERROR: {INVENTORY_FILE} is not committed in HEAD. "
            f"Run 'python scripts/update-media-inventory.py', commit {INVENTORY_FILE}, and push again.",
            file=sys.stderr,
        )
        return 1

    head_assets = {p for p in head_files if is_supported_rel_path(p)}
    show_proc = subprocess.run(
        ["git", "show", f"HEAD:{INVENTORY_FILE}"],
        cwd=root_dir,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if show_proc.returncode != 0:
        print(f"ERROR: Could not read HEAD:{INVENTORY_FILE}.", file=sys.stderr)
        return 1

    try:
        committed_data = json.loads(show_proc.stdout)
        committed_paths = {item["path"] for item in committed_data.get("assets", []) if "path" in item}
    except (json.JSONDecodeError, TypeError, KeyError) as exc:
        print(f"ERROR: Invalid JSON in HEAD:{INVENTORY_FILE}: {exc}", file=sys.stderr)
        return 1

    missing = sorted(head_assets - committed_paths)
    orphaned = sorted(committed_paths - head_assets)
    if missing or orphaned:
        print("ERROR: Committed HEAD contains assets not matching committed media-inventory.json:", file=sys.stderr)
        if missing:
            sample = ", ".join(missing[:10]) + (f" (+{len(missing) - 10} more)" if len(missing) > 10 else "")
            print(f"  Committed assets missing from {INVENTORY_FILE} ({len(missing)}): {sample}", file=sys.stderr)
        if orphaned:
            sample = ", ".join(orphaned[:10]) + (f" (+{len(orphaned) - 10} more)" if len(orphaned) > 10 else "")
            print(f"  Deleted assets still in committed {INVENTORY_FILE} ({len(orphaned)}): {sample}", file=sys.stderr)
        print(
            f"Run 'python scripts/update-media-inventory.py', commit {INVENTORY_FILE}, and push again.",
            file=sys.stderr,
        )
        return 1

    print(f"OK: HEAD:{INVENTORY_FILE} covers all {len(head_assets)} committed media assets.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help=f"Fail if {INVENTORY_FILE} is missing or out of sync")
    parser.add_argument(
        "--check-committed",
        action="store_true",
        help=f"Fail if committed HEAD:{INVENTORY_FILE} does not cover all assets in HEAD",
    )
    parser.add_argument("--reprobe", action="store_true", help="Re-probe technical media properties for all files")
    parser.add_argument(
        "--refresh-auto",
        action="store_true",
        help="Regenerate default description/contains/tags even for existing entries",
    )
    parser.add_argument("--root", type=Path, default=WORKSPACE_ROOT, help="Repository root directory")
    args = parser.parse_args()
    root_dir = args.root.resolve()

    if args.check:
        rc = check_working_tree(root_dir)
        if rc != 0:
            return rc
    if args.check_committed:
        return check_committed_head(root_dir)
    if args.check:
        return 0

    try:
        catalog, _ = build_inventory(
            root_dir,
            reprobe=args.reprobe,
            refresh_auto=args.refresh_auto,
            probe_missing=True,
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    rendered = render_inventory(catalog)
    inv_path = root_dir / INVENTORY_FILE
    with inv_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(rendered)
    print(f"Wrote {catalog['asset_count']} assets to {INVENTORY_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
