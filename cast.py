"""H3 Cast — save/load character and location assets and compose them into
MiniMax H3 reference conditioning, without the Plan v2 machinery.

Four nodes:

  H3CastMember       Create / Load / Update a persistent character asset: up to 9
                     view images + a voice clip + a text description, stored as a
                     plain folder (manifest.json + images/ + audio/). The on-disk
                     format is manifest-compatible with ComfyUI-MiniMax-H3-Guide's
                     Reference Sheets (schema_version 1, same root), so sheets made
                     with either pack load in both.

  H3SceneAsset       Create / Load / Update a persistent location/background
                     asset: up to 9 view images + a text description, stored the
                     same way as H3CastMember but with no voice clip, under a
                     sibling root. Added 2026-08-27.

  H3CastToVideo      Take up to 3 cast members (+ an optional scene_asset and/or
                     raw scene_images, e.g. room renders), fan every view/voice
                     into MiniMaxH3ReferenceToVideo's native ref pathway with
                     correct <Picture i>/<Audio j> tag numbering, auto-write the
                     character-and-location-intro prompt prefix, and return the
                     native conditioning + latent. The user prompt just refers to
                     characters and locations by name.

  H3CastToVideoExtend  Same idea as H3CastToVideo, but for continuing a prior
                     clip: wraps MiniMaxH3VideoExtend instead of
                     MiniMaxH3ReferenceToVideo, since VideoExtend takes raw
                     ref_images/context directly and has no cast-aware
                     equivalent of its own. Added 2026-08-11. Needs
                     MiniMaxH3VideoExtend + MiniMaxH3EncodeAV, neither part of
                     stock/public MiniMax H3 support -- see
                     ComfyUI-MiniMax-H3-Extend (a separate, dependent pack;
                     the AV-encode node used to be vendored here but moved
                     there, since it's an extend/continuation concern rather
                     than a cast/character one).

Storage roots:
  <comfy user dir>/default/minimax_h3/reference_sheets/   (characters; override
    with MINIMAX_H3_REFERENCE_SHEETS_DIR, same env var the Guide pack uses)
  <comfy user dir>/default/minimax_h3/scene_sheets/        (locations; override
    with MINIMAX_H3_SCENE_SHEETS_DIR)
"""

import hashlib
import json
import math
import os
import re
import uuid
from pathlib import Path

import torch

import comfy.utils
import folder_paths

SCHEMA_VERSION = 1
MEMBER_VERSION = 1
NO_SAVED = "(none -- unused in Create mode)"
MAX_IMAGES = 9   # H3 ref_images slot cap
MAX_AUDIO = 3    # H3 ref_audios slot cap


# ---------------------------------------------------------------- storage

def _root() -> Path:
    override = os.environ.get("MINIMAX_H3_REFERENCE_SHEETS_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return Path(folder_paths.get_user_directory()).resolve() / "default" / "minimax_h3" / "reference_sheets"


def _scenes_root() -> Path:
    override = os.environ.get("MINIMAX_H3_SCENE_SHEETS_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return Path(folder_paths.get_user_directory()).resolve() / "default" / "minimax_h3" / "scene_sheets"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")
    return s or "member"


def _read_manifest(sheet_dir: Path) -> dict:
    with (sheet_dir / "manifest.json").open("r", encoding="utf-8") as f:
        m = json.load(f)
    if not isinstance(m, dict) or m.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Unsupported manifest at {sheet_dir}")
    if not isinstance(m.get("assets"), list):
        raise ValueError(f"Manifest has no assets: {sheet_dir}")
    return m


def _records(root: Path) -> list:
    if not root.is_dir():
        return []
    out = []
    for mp in sorted(root.glob("*/manifest.json")):
        try:
            m = _read_manifest(mp.parent)
        except (ValueError, OSError, json.JSONDecodeError):
            continue
        out.append({"option": f"{m['name']} [{str(m['id'])[:8]}]", "dir": mp.parent, "manifest": m})
    return sorted(out, key=lambda r: r["option"].casefold())


def _options(root: Path, none_label: str) -> list:
    # none_label is always first, not just a fallback for an empty list --
    # confirmed 2026-08-11: operation="Create" doesn't read the saved-entry
    # widget at all, but ComfyUI validates every COMBO widget's value against
    # the *current* options list unconditionally regardless of which
    # operation branch actually uses it. A graph built where any saved entry
    # existed always serializes some real entry's name into that widget;
    # submitted against a different environment's storage (a different saved
    # set), that name is no longer in the list and validation fails outright,
    # even though Create mode never looks at it. Always offering this
    # sentinel gives Create-mode graphs a value that's valid everywhere.
    return [none_label] + [r["option"] for r in _records(root)]


def _find(root: Path, selection: str) -> dict:
    for r in _records(root):
        if selection in (r["option"], r["dir"].name, str(r["manifest"]["id"])):
            return r
    raise ValueError(f"Saved entry not found: {selection!r}")


def _write_manifest(sheet_dir: Path, manifest: dict):
    tmp = sheet_dir / "manifest.json.tmp"
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
    os.replace(tmp, sheet_dir / "manifest.json")


def _save_image(sheet_dir: Path, image, index: int) -> dict:
    """image: [1,H,W,C] float 0-1 -> images/view_<n>.png; returns a manifest asset."""
    from PIL import Image as PILImage
    import numpy as np

    (sheet_dir / "images").mkdir(parents=True, exist_ok=True)
    arr = (image[0].clamp(0, 1).cpu().numpy() * 255.0).round().astype(np.uint8)
    name = f"images/view_{index}.png"
    path = sheet_dir / name
    PILImage.fromarray(arr).save(path)
    return {"key": f"image-{index}", "kind": "image", "file": name, "description": "",
            "suggested_role": "", "group_key": "main", "source_name": "", "sha256": _sha256(path)}


def _save_audio(sheet_dir: Path, audio: dict, index: int) -> dict:
    # stdlib 16-bit PCM WAV writer -- this venv's torchaudio.save delegates to
    # torchcodec, which is not installed, and a stdlib path has no deps to break
    import wave

    (sheet_dir / "audio").mkdir(parents=True, exist_ok=True)
    name = f"audio/voice_{index}.wav"
    path = sheet_dir / name
    wav = audio["waveform"][0].cpu().clamp(-1.0, 1.0)  # [C, S]
    pcm = (wav * 32767.0).round().to(torch.int16).transpose(0, 1).contiguous()  # [S, C]
    with wave.open(str(path), "wb") as f:
        f.setnchannels(pcm.shape[1])
        f.setsampwidth(2)
        f.setframerate(int(audio["sample_rate"]))
        f.writeframes(pcm.numpy().tobytes())
    return {"key": f"audio-{index}", "kind": "audio", "file": name, "description": "",
            "suggested_role": "", "group_key": "main", "source_name": "", "sha256": _sha256(path)}


def _load_image(path: Path):
    from PIL import Image as PILImage, ImageOps
    import numpy as np

    with PILImage.open(path) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        arr = np.asarray(im, dtype=np.float32) / 255.0
    return torch.from_numpy(arr).unsqueeze(0)


def _load_audio(path: Path) -> dict:
    import wave

    if path.suffix.casefold() == ".wav":
        import numpy as np
        with wave.open(str(path), "rb") as f:
            ch, sw, sr = f.getnchannels(), f.getsampwidth(), f.getframerate()
            raw = f.readframes(f.getnframes())
        if sw == 2:
            samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        elif sw == 4:
            samples = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
        elif sw == 1:
            samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
        else:
            raise ValueError(f"Unsupported WAV sample width: {sw} bytes")
        wav_t = torch.from_numpy(samples.reshape(-1, ch).T.copy())
        return {"waveform": wav_t.unsqueeze(0), "sample_rate": int(sr)}
    # non-WAV audio saved by other packs into the same sheet format
    from comfy_extras.nodes_audio import load as comfy_load_audio
    waveform, sr = comfy_load_audio(str(path))
    return {"waveform": waveform.unsqueeze(0), "sample_rate": int(sr)}


def _trim_voice(audio: dict, start_s: float, dur_s: float) -> dict:
    """Non-destructive trim clamped to H3's audio-reference budget (2-15s)."""
    if dur_s <= 0:
        return audio
    dur_s = max(2.0, min(15.0, float(dur_s)))
    sr = int(audio["sample_rate"])
    wav = audio["waveform"]
    n = wav.shape[-1]
    a = min(max(0, round(float(start_s) * sr)), max(0, n - 1))
    b = min(n, a + round(dur_s * sr))
    if a == 0 and b == n:
        return audio
    return {"waveform": wav[..., a:b].clone(), "sample_rate": sr}


def _roster_hash(root: Path) -> str:
    if not root.is_dir():
        return "empty"
    h = hashlib.sha256()
    for mp in sorted(root.glob("*/manifest.json")):
        h.update(mp.parent.name.encode())
        h.update(str(mp.stat().st_mtime_ns).encode())
    return h.hexdigest()


def _build_cast_refs(members, scene_images, scene_description, scene_asset, max_views_per_member,
                      include_voices, audio_vae):
    """Shared by H3CastToVideo and H3CastToVideoExtend: fan cast members'
    views/voices + scene reference images into ref_image_N/ref_audio_N dicts
    with matching <Picture i>/<Audio j> intro lines, cast members first then
    scene (both callers' downstream ref_images ordering must match this,
    since the intro text is generated here but the ref dict is consumed
    elsewhere). A connected scene_asset (from H3SceneAsset) and directly
    connected scene_images both contribute, scene_asset's views first;
    scene_description, if non-empty, overrides scene_asset's saved
    description for this call only. Returns (ref_images, ref_audios,
    intro_lines, notes)."""

    ref_images, ref_audios = {}, {}
    intro, notes = [], []
    pic = 0  # <Picture i> counter (no keyframes in this node, so 1-based from our refs)
    aud = 0  # <Audio j> counter (no ref videos here, so voices number from 1)

    for m in members:
        views = m["images"][:max_views_per_member]
        dropped = len(m["images"]) - len(views)
        room = MAX_IMAGES - len(ref_images)
        if len(views) > room:
            dropped += len(views) - room
            views = views[:room]
        if not views:
            notes.append(f"{m['name']}: no image slots left, member skipped entirely")
            continue
        tags = []
        for v in views:
            pic += 1
            ref_images[f"ref_image_{pic}"] = v
            tags.append(f"<Picture {pic}>")
        line = f"{', '.join(tags)}: {m['name']}"
        if m.get("description"):
            line += f" -- {m['description']}"
        if include_voices and m.get("voice") is not None:
            if len(ref_audios) < MAX_AUDIO:
                aud += 1
                ref_audios[f"ref_audio_{aud}"] = m["voice"]
                line += f" <Audio {aud}> is {m['name']}'s voice."
            else:
                notes.append(f"{m['name']}: voice dropped, all {MAX_AUDIO} audio slots taken")
        intro.append(line)
        if dropped:
            notes.append(f"{m['name']}: {dropped} view(s) dropped (max_views_per_member / 9-slot cap)")

    if scene_asset is not None and (not isinstance(scene_asset, dict) or scene_asset.get("version") != MEMBER_VERSION):
        raise ValueError("scene_asset must come from an H3 Scene Asset node.")
    scene_view_list = list(scene_asset["images"]) if scene_asset is not None else []
    if scene_images is not None:
        scene_view_list.extend(scene_images[i:i + 1] for i in range(scene_images.shape[0]))
    if scene_view_list:
        scene_tags = []
        for view in scene_view_list:
            if len(ref_images) >= MAX_IMAGES:
                notes.append(f"scene: {len(scene_view_list) - len(scene_tags)} image(s) dropped, 9-slot cap")
                break
            pic += 1
            ref_images[f"ref_image_{pic}"] = view
            scene_tags.append(f"<Picture {pic}>")
        if scene_tags:
            desc = (
                scene_description.strip() if scene_description.strip()
                else scene_asset.get("description", "").strip() if scene_asset
                else ""
            ) or "the location where this scene takes place."
            intro.append(f"{', '.join(scene_tags)}: {desc}")

    return ref_images, ref_audios, intro, notes


def _require_native(native_module, class_name):
    """A missing class here means this ComfyUI's MiniMax H3 support genuinely
    doesn't have it (confirmed 2026-08-11: MiniMaxH3VideoExtend isn't in
    stock/public MiniMax H3 support, only kat3ri/ComfyUI's fork) -- no
    graceful-degradation trick can substitute for a primitive that doesn't
    exist, so fail with an actionable message instead of a bare AttributeError."""
    cls = getattr(native_module, class_name, None)
    if cls is None:
        raise RuntimeError(
            f"This ComfyUI's comfy_extras/nodes_minimax_h3.py has no {class_name} -- "
            "it isn't part of stock/public MiniMax H3 support, only kat3ri/ComfyUI's "
            "fork (feat/minimax-h3-video-extend branch or later). Run this node on "
            "that fork, or on an install with an equivalent native node."
        )
    return cls


# ---------------------------------------------------------------- nodes

class H3CastMember:
    """Create/Load/Update one persistent character: views + voice + description."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "operation": (["Load", "Create", "Update"], {"default": "Load"}),
                "saved_member": (_options(_root(), NO_SAVED),),
                "name": ("STRING", {"default": ""}),
                "description": ("STRING", {"multiline": True, "default": "",
                                           "tooltip": "Character description used verbatim in the auto-written prompt intro -- appearance, wardrobe, personality."}),
            },
            "optional": {
                "image_1": ("IMAGE",), "image_2": ("IMAGE",),
                "image_3": ("IMAGE",), "image_4": ("IMAGE",),
                "voice": ("AUDIO", {"tooltip": "Voice sample saved with the character (used as an <Audio j> reference at compose time)"}),
                "voice_start_seconds": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 3600.0, "step": 0.1}),
                "voice_duration_seconds": ("FLOAT", {"default": 10.0, "min": 2.0, "max": 15.0, "step": 0.5,
                                                     "tooltip": "H3 audio references are budgeted at 15s max"}),
                "confirm_update": ("BOOLEAN", {"default": False,
                                               "tooltip": "Safety latch: Update appends connected media to the saved member only when this is on"}),
            },
        }

    RETURN_TYPES = ("H3_CAST_MEMBER", "IMAGE", "STRING")
    RETURN_NAMES = ("cast_member", "views", "report")
    FUNCTION = "run"
    CATEGORY = "MiniMax H3/cast"

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        return _roster_hash(_root())

    def run(self, operation, saved_member, name, description,
            image_1=None, image_2=None, image_3=None, image_4=None,
            voice=None, voice_start_seconds=0.0, voice_duration_seconds=10.0,
            confirm_update=False):
        connected = [i for i in (image_1, image_2, image_3, image_4) if i is not None]

        if operation == "Create":
            if not name.strip():
                raise ValueError("Create needs a character name.")
            if not connected:
                raise ValueError("Create needs at least one view image connected.")
            member_id = str(uuid.uuid4())
            sheet_dir = _root() / f"{_slug(name)}--{member_id[:8]}"
            sheet_dir.mkdir(parents=True, exist_ok=False)
            assets = [_save_image(sheet_dir, img, i + 1) for i, img in enumerate(connected)]
            if voice is not None:
                assets.append(_save_audio(sheet_dir, _trim_voice(voice, voice_start_seconds,
                                                                 voice_duration_seconds), 1))
            _write_manifest(sheet_dir, {
                "schema_version": SCHEMA_VERSION, "id": member_id, "name": name.strip(),
                "description": description.strip(), "tags": [], "assets": assets,
            })
            manifest = _read_manifest(sheet_dir)
            report = f"Created '{name.strip()}' ({len(connected)} views"
            report += ", voice)" if voice is not None else ")"
        elif operation == "Update":
            rec = _find(_root(), saved_member)
            sheet_dir, manifest = rec["dir"], rec["manifest"]
            if not confirm_update:
                raise ValueError("Update is a write -- switch confirm_update on to append the connected media.")
            imgs_have = sum(1 for a in manifest["assets"] if a["kind"] == "image")
            auds_have = sum(1 for a in manifest["assets"] if a["kind"] == "audio")
            if imgs_have + len(connected) > MAX_IMAGES:
                raise ValueError(f"Member already has {imgs_have} views; cap is {MAX_IMAGES}.")
            for i, img in enumerate(connected):
                manifest["assets"].append(_save_image(sheet_dir, img, imgs_have + i + 1))
            if voice is not None:
                if auds_have >= MAX_AUDIO:
                    raise ValueError(f"Member already has {auds_have} audio clips; cap is {MAX_AUDIO}.")
                manifest["assets"].append(_save_audio(sheet_dir, _trim_voice(
                    voice, voice_start_seconds, voice_duration_seconds), auds_have + 1))
            if description.strip():
                manifest["description"] = description.strip()
            _write_manifest(sheet_dir, manifest)
            report = f"Updated '{manifest['name']}' (+{len(connected)} views" + \
                     (", +voice)" if voice is not None else ")")
        else:  # Load
            rec = _find(_root(), saved_member)
            sheet_dir, manifest = rec["dir"], rec["manifest"]
            report = f"Loaded '{manifest['name']}'"

        images, voice_out = [], None
        for a in manifest["assets"]:
            p = sheet_dir / a["file"]
            if a["kind"] == "image" and len(images) < MAX_IMAGES:
                images.append(_load_image(p))
            elif a["kind"] == "audio" and voice_out is None:
                voice_out = _load_audio(p)
        if voice_out is not None and operation == "Load":
            voice_out = _trim_voice(voice_out, voice_start_seconds, voice_duration_seconds)
        if not images:
            raise ValueError(f"'{manifest['name']}' has no view images on disk.")

        member = {"version": MEMBER_VERSION, "name": manifest["name"],
                  "description": manifest.get("description", ""),
                  "images": images, "voice": voice_out}

        # preview batch: resize everything to the first view's canvas
        h, w = images[0].shape[1], images[0].shape[2]
        preview = torch.cat([
            img if (img.shape[1], img.shape[2]) == (h, w)
            else comfy.utils.common_upscale(img.movedim(-1, 1), w, h, "lanczos", "center").movedim(1, -1)
            for img in images
        ])
        report += f" -- {len(images)} views" + (", voice loaded" if voice_out is not None else ", no voice")
        return (member, preview, report)


class H3SceneAsset:
    """Create/Load/Update one persistent location/background: up to 4 view
    images + a text description, stored the same way H3CastMember stores
    characters (manifest.json + images/) but under a sibling root and with no
    voice clip. Plug the loaded scene_asset into H3CastToVideo /
    H3CastToVideoExtend's scene_asset input to reuse a saved location instead
    of reconnecting raw scene_images + scene_description each time; both can
    still be connected together, in which case they combine."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "operation": (["Load", "Create", "Update"], {"default": "Load"}),
                "saved_scene": (_options(_scenes_root(), NO_SAVED),),
                "name": ("STRING", {"default": ""}),
                "description": ("STRING", {"multiline": True, "default": "",
                                           "tooltip": "Location description used verbatim in the auto-written prompt intro -- setting, mood, key details."}),
            },
            "optional": {
                "image_1": ("IMAGE",), "image_2": ("IMAGE",),
                "image_3": ("IMAGE",), "image_4": ("IMAGE",),
                "confirm_update": ("BOOLEAN", {"default": False,
                                               "tooltip": "Safety latch: Update appends connected images to the saved location only when this is on"}),
            },
        }

    RETURN_TYPES = ("H3_SCENE_ASSET", "IMAGE", "STRING")
    RETURN_NAMES = ("scene_asset", "views", "report")
    FUNCTION = "run"
    CATEGORY = "MiniMax H3/cast"

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        return _roster_hash(_scenes_root())

    def run(self, operation, saved_scene, name, description,
            image_1=None, image_2=None, image_3=None, image_4=None,
            confirm_update=False):
        connected = [i for i in (image_1, image_2, image_3, image_4) if i is not None]
        root = _scenes_root()

        if operation == "Create":
            if not name.strip():
                raise ValueError("Create needs a location name.")
            if not connected:
                raise ValueError("Create needs at least one view image connected.")
            scene_id = str(uuid.uuid4())
            sheet_dir = root / f"{_slug(name)}--{scene_id[:8]}"
            sheet_dir.mkdir(parents=True, exist_ok=False)
            assets = [_save_image(sheet_dir, img, i + 1) for i, img in enumerate(connected)]
            _write_manifest(sheet_dir, {
                "schema_version": SCHEMA_VERSION, "id": scene_id, "name": name.strip(),
                "description": description.strip(), "tags": [], "assets": assets,
            })
            manifest = _read_manifest(sheet_dir)
            report = f"Created '{name.strip()}' ({len(connected)} views)"
        elif operation == "Update":
            rec = _find(root, saved_scene)
            sheet_dir, manifest = rec["dir"], rec["manifest"]
            if not confirm_update:
                raise ValueError("Update is a write -- switch confirm_update on to append the connected images.")
            imgs_have = sum(1 for a in manifest["assets"] if a["kind"] == "image")
            if imgs_have + len(connected) > MAX_IMAGES:
                raise ValueError(f"Location already has {imgs_have} views; cap is {MAX_IMAGES}.")
            for i, img in enumerate(connected):
                manifest["assets"].append(_save_image(sheet_dir, img, imgs_have + i + 1))
            if description.strip():
                manifest["description"] = description.strip()
            _write_manifest(sheet_dir, manifest)
            report = f"Updated '{manifest['name']}' (+{len(connected)} views)"
        else:  # Load
            rec = _find(root, saved_scene)
            sheet_dir, manifest = rec["dir"], rec["manifest"]
            report = f"Loaded '{manifest['name']}'"

        images = []
        for a in manifest["assets"]:
            if a["kind"] == "image" and len(images) < MAX_IMAGES:
                images.append(_load_image(sheet_dir / a["file"]))
        if not images:
            raise ValueError(f"'{manifest['name']}' has no view images on disk.")

        scene = {"version": MEMBER_VERSION, "name": manifest["name"],
                 "description": manifest.get("description", ""), "images": images}

        # preview batch: resize everything to the first view's canvas
        h, w = images[0].shape[1], images[0].shape[2]
        preview = torch.cat([
            img if (img.shape[1], img.shape[2]) == (h, w)
            else comfy.utils.common_upscale(img.movedim(-1, 1), w, h, "lanczos", "center").movedim(1, -1)
            for img in images
        ])
        report += f" -- {len(images)} views"
        return (scene, preview, report)


class H3CastToVideo:
    """Compose cast members (+ scene refs) into native MiniMax H3 ref conditioning."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "clip": ("CLIP",),
                "vae": ("VAE",),
                "prompt": ("STRING", {"multiline": True, "dynamicPrompts": True,
                                      "tooltip": "Refer to characters by NAME -- the <Picture i>/<Audio j> intro lines are written for you (see final_prompt output)"}),
                "width": ("INT", {"default": 1344, "min": 32, "max": 8192, "step": 32}),
                "height": ("INT", {"default": 768, "min": 32, "max": 8192, "step": 32}),
                "length": ("INT", {"default": 124, "min": 5, "max": 3600, "step": 17}),
                "max_views_per_member": ("INT", {"default": 3, "min": 1, "max": 9,
                                                 "tooltip": "Views taken per cast member, in saved order. 9 total image slots are shared by all members + scene images."}),
                "auto_intro": ("BOOLEAN", {"default": True,
                                           "tooltip": "Write the '<Picture 1>, <Picture 2>: Name -- description' intro lines automatically"}),
            },
            "optional": {
                "audio_vae": ("VAE",),
                "cast_1": ("H3_CAST_MEMBER",),
                "cast_2": ("H3_CAST_MEMBER",),
                "cast_3": ("H3_CAST_MEMBER",),
                "scene_asset": ("H3_SCENE_ASSET", {"tooltip": "A saved location/background from H3 Scene Asset. Combines with scene_images if both are connected."}),
                "scene_images": ("IMAGE", {"tooltip": "Extra reference images of the location/scene (e.g. room renders); batch = one ref slot per frame. Combines with scene_asset if both are connected."}),
                "scene_description": ("STRING", {"multiline": True, "default": "",
                                                  "tooltip": "What's actually in the scene -- used verbatim in the intro line instead of scene_asset's saved description or the generic 'the location where this scene takes place.' placeholder. Concrete detail here (like Plan v2's Image Reference description) is what actually anchors the model to the background; leave blank to use scene_asset's saved description, if any."}),
                "include_voices": ("BOOLEAN", {"default": True}),
                "ref_image_size": (["match", "max"], {"default": "match"}),
                "ref_spacing": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 50.0, "step": 0.5}),
                "ref_strength": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0, "step": 0.01}),
                "ref_decay": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 1.0, "step": 0.01}),
                "ref_ramp": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 50.0, "step": 0.5}),
                "guide_video": ("IMAGE", {"tooltip": "Control/guide video as an IMAGE batch at 24 fps (e.g. a Blender render of the camera move). Needs >=5 frames; trimmed to the 17k+5 grid and to `length`, and resized to the nearest valid canvas. Rides the native ref_video_1 slot."}),
                "guide_video_audio": ("AUDIO", {"tooltip": "Soundtrack belonging to guide_video. Requires audio_vae."}),
                "guide_strength": ("FLOAT", {"default": -1.0, "min": -1.0, "max": 1.0, "step": 0.01,
                                            "tooltip": "Adherence for guide_video only, separate from ref_strength (which keeps covering the cast reference images). Lower = the camera move survives but the model is freer frame to frame, without loosening identity. -1 follows ref_strength."}),
                "temporal_stretch": ("FLOAT", {"default": 1.0, "min": 1.0, "max": 100.0, "step": 0.5}),
                "first_frame": ("IMAGE", {"tooltip": "Pin the opening frame. Start a shot from a known image instead of chaining an extend to reach it."}),
                "last_frame": ("IMAGE", {"tooltip": "Pin the closing frame, so the next shot can start where this one lands without an extend in between."}),
                "world_latent": ("LATENT", {"tooltip": "Scene/world latent carried as persistent context (same input as MiniMaxH3ReferenceToVideo). Holds the location steady across shots without extending from the previous clip."}),
                "world_frames": ("INT", {"default": 2, "min": 1, "max": 64, "tooltip": "How many latent frames of world_latent to attend to."}),
                "world_strength": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0, "step": 0.01}),
                "world_static_time": ("BOOLEAN", {"default": True, "tooltip": "Hold the world rows at a fixed time coordinate so they read as scene, not motion."}),
            },
        }

    RETURN_TYPES = ("CONDITIONING", "LATENT", "STRING", "STRING")
    RETURN_NAMES = ("positive", "latent", "final_prompt", "report")
    FUNCTION = "run"
    CATEGORY = "MiniMax H3/cast"

    def run(self, clip, vae, prompt, width, height, length, max_views_per_member, auto_intro,
            audio_vae=None, cast_1=None, cast_2=None, cast_3=None, scene_asset=None, scene_images=None,
            scene_description="", include_voices=True, ref_image_size="match", ref_spacing=1.0,
            ref_strength=1.0, ref_decay=0.0, ref_ramp=0.0, temporal_stretch=1.0,
            first_frame=None, last_frame=None, world_latent=None, world_frames=2,
            world_strength=1.0, world_static_time=True, guide_video=None, guide_video_audio=None,
            guide_strength=-1.0):
        members = [m for m in (cast_1, cast_2, cast_3) if m is not None]
        if not members and scene_images is None and guide_video is None:
            raise ValueError("Connect at least one cast member, scene_images, or guide_video.")
        for m in members:
            if not isinstance(m, dict) or m.get("version") != MEMBER_VERSION:
                raise ValueError("cast inputs must come from an H3 Cast Member node.")

        ref_images, ref_audios, intro, notes = _build_cast_refs(
            members, scene_images, scene_description, scene_asset, max_views_per_member, include_voices, audio_vae)

        if ref_audios and audio_vae is None:
            raise ValueError("Cast voices are connected -- plug the MiniMax H3 audio VAE into audio_vae "
                             "(or switch include_voices off).")

        final_prompt = ("\n".join(intro) + "\n\n" + prompt) if (auto_intro and intro) else prompt

        # native ref_videos/ref_video_audios are Autogrow dicts keyed
        # ref_video_N / ref_video_audio_N, paired by index (nodes_minimax_h3.py:319-323)
        ref_videos, ref_video_audios = {}, {}
        if guide_video is not None:
            if guide_video.shape[0] < 5:
                raise ValueError(f"guide_video has {guide_video.shape[0]} frames; "
                                 "MiniMax H3 reference videos need at least 5 (~0.2s at 24 fps).")
            ref_videos["ref_video_1"] = guide_video
            if guide_video_audio is not None:
                if audio_vae is None:
                    raise ValueError("guide_video_audio is connected -- plug the MiniMax H3 audio "
                                     "VAE into audio_vae (or leave guide_video_audio empty).")
                ref_video_audios["ref_video_audio_1"] = guide_video_audio
        elif guide_video_audio is not None:
            raise ValueError("guide_video_audio is connected without guide_video.")

        import inspect
        import comfy_extras.nodes_minimax_h3 as native
        kwargs = dict(
            clip=clip, vae=vae, audio_vae=audio_vae, prompt=final_prompt,
            width=width, height=height, length=length,
            temporal_stretch=temporal_stretch,
            ref_image_size=ref_image_size, ref_spacing=ref_spacing, ref_strength=ref_strength,
            ref_decay=ref_decay, ref_ramp=ref_ramp,
            ref_images=ref_images or None, ref_audios=ref_audios or None,
            ref_videos=ref_videos or None, ref_video_audios=ref_video_audios or None,
            ref_video_strength=guide_strength,
            first_frame=first_frame, last_frame=last_frame,
            world_latent=world_latent, world_frames=world_frames,
            world_strength=world_strength, world_static_time=world_static_time,
        )
        native_cls = _require_native(native, "MiniMaxH3ReferenceToVideo")
        # stay usable on ComfyUI builds whose native node predates some knobs
        # (e.g. temporal_stretch exists only on the kat3ri fork): drop unknown
        # kwargs rather than TypeError-ing, and say so in the report
        supported = set(inspect.signature(native_cls.execute).parameters)
        dropped = [k for k in kwargs if k not in supported]
        for k in dropped:
            if kwargs[k] not in (None, 1.0, 0.0, -1.0, True, 2):
                notes.append(f"{k} not supported by this ComfyUI's H3 nodes -- ignored")
            kwargs.pop(k)
        result = native_cls.execute(**kwargs)
        values = getattr(result, "result", result)
        conditioning, latent = values[0], values[1]

        report = f"{len(ref_images)}/{MAX_IMAGES} image slots, {len(ref_audios)}/{MAX_AUDIO} audio slots"
        pinned = [n for n, v in (("first_frame", first_frame), ("last_frame", last_frame),
                                 ("world_latent", world_latent),
                                 ("guide_video", guide_video)) if v is not None]
        if pinned:
            report += " | " + ", ".join(pinned)
        if notes:
            report += "\n" + "\n".join(notes)
        return (conditioning, latent, final_prompt, report)


class H3CastToVideoExtend:
    """Cast members (+ scene refs) as identity/scene references for a
    MiniMax H3 continuation, wrapping MiniMaxH3VideoExtend the same way
    H3CastToVideo wraps MiniMaxH3ReferenceToVideo -- MiniMaxH3VideoExtend has
    no width/height/temporal_stretch of its own (inherited from
    context_latent), so this node doesn't expose those either."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "clip": ("CLIP",),
                "vae": ("VAE",),
                "context_latent": ("LATENT", {"tooltip": "AV latent output from a prior MiniMax H3 generation to continue from"}),
                "prompt": ("STRING", {"multiline": True, "dynamicPrompts": True,
                                      "tooltip": "Refer to characters by NAME -- the <Picture i>/<Audio j> intro lines are written for you (see final_prompt output)"}),
                "length": ("INT", {"default": 124, "min": 5, "max": 3600, "step": 17}),
                "max_views_per_member": ("INT", {"default": 3, "min": 1, "max": 9,
                                                 "tooltip": "Views taken per cast member, in saved order. 9 total image slots are shared by all members + scene images."}),
                "auto_intro": ("BOOLEAN", {"default": True,
                                           "tooltip": "Write the '<Picture 1>, <Picture 2>: Name -- description' intro lines automatically"}),
            },
            "optional": {
                "audio_vae": ("VAE",),
                "cast_1": ("H3_CAST_MEMBER",),
                "cast_2": ("H3_CAST_MEMBER",),
                "cast_3": ("H3_CAST_MEMBER",),
                "scene_asset": ("H3_SCENE_ASSET", {"tooltip": "A saved location/background from H3 Scene Asset. Combines with scene_images if both are connected."}),
                "scene_images": ("IMAGE", {"tooltip": "Extra reference images of the location/scene (e.g. room renders); batch = one ref slot per frame. Combines with scene_asset if both are connected."}),
                "scene_description": ("STRING", {"multiline": True, "default": "",
                                                  "tooltip": "What's actually in the scene -- used verbatim in the intro line instead of scene_asset's saved description or the generic 'the location where this scene takes place.' placeholder. Leave blank to use scene_asset's saved description, if any."}),
                "include_voices": ("BOOLEAN", {"default": True}),
                "context_frames": ("INT", {"default": 2, "min": 1, "max": 64,
                                           "tooltip": "Trailing latent frames of context_latent carried over as context"}),
                "context_strength": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0, "step": 0.01}),
                "context_static_time": ("BOOLEAN", {"default": False}),
                "pin_last_frame": ("BOOLEAN", {"default": True}),
                "first_frame": ("IMAGE", {"tooltip": "Hard-pin this call's frame 0 (e.g. the prior clip's real last output frame) instead of pin_last_frame's decode"}),
                "last_frame": ("IMAGE", {"tooltip": "Pin this continuation segment's own final frame to an exact image, e.g. to land precisely on a known next shot/keyframe. Not supported by the fork's native MiniMaxH3VideoExtend -- silently dropped there (see report); supported when running against ComfyUI-MiniMax-H3-Extend's backport."}),
                "world_latent": ("LATENT",),
                "world_frames": ("INT", {"default": 2, "min": 1, "max": 64}),
                "world_strength": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0, "step": 0.01}),
                "world_static_time": ("BOOLEAN", {"default": False}),
                "ref_image_size": (["match", "max"], {"default": "match"}),
                "ref_spacing": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 50.0, "step": 0.5}),
                "ref_strength": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0, "step": 0.01}),
                "ref_decay": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 1.0, "step": 0.01}),
                "guide_video": ("IMAGE", {"tooltip": "Control/guide video as an IMAGE batch at 24 fps (e.g. a Blender render of the camera move). Needs >=5 frames; trimmed to the 17k+5 grid and to `length`, and resized to the nearest valid canvas. Rides the native ref_video_1 slot."}),
                "guide_video_audio": ("AUDIO", {"tooltip": "Soundtrack belonging to guide_video. Requires audio_vae."}),
                "guide_strength": ("FLOAT", {"default": -1.0, "min": -1.0, "max": 1.0, "step": 0.01,
                                            "tooltip": "Adherence for guide_video only, separate from ref_strength (which keeps covering the cast reference images). Lower = the camera move survives but the model is freer frame to frame, without loosening identity. -1 follows ref_strength."}),
                "ref_ramp": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 50.0, "step": 0.5}),
            },
        }

    RETURN_TYPES = ("CONDITIONING", "LATENT", "STRING", "STRING")
    RETURN_NAMES = ("positive", "latent", "final_prompt", "report")
    FUNCTION = "run"
    CATEGORY = "MiniMax H3/cast"

    def run(self, clip, vae, context_latent, prompt, length, max_views_per_member, auto_intro,
            audio_vae=None, cast_1=None, cast_2=None, cast_3=None, scene_asset=None, scene_images=None,
            scene_description="", include_voices=True, context_frames=2, context_strength=1.0,
            context_static_time=False, pin_last_frame=True, first_frame=None, last_frame=None,
            world_latent=None, world_frames=2, world_strength=1.0, world_static_time=False,
            ref_image_size="match", ref_spacing=1.0, ref_strength=1.0, ref_decay=0.0, ref_ramp=0.0,
            guide_video=None, guide_video_audio=None, guide_strength=-1.0):
        members = [m for m in (cast_1, cast_2, cast_3) if m is not None]
        if not members and scene_images is None and guide_video is None:
            raise ValueError("Connect at least one cast member, scene_images, or guide_video.")
        for m in members:
            if not isinstance(m, dict) or m.get("version") != MEMBER_VERSION:
                raise ValueError("cast inputs must come from an H3 Cast Member node.")

        ref_images, ref_audios, intro, notes = _build_cast_refs(
            members, scene_images, scene_description, scene_asset, max_views_per_member, include_voices, audio_vae)

        if ref_audios and audio_vae is None:
            raise ValueError("Cast voices are connected -- plug the MiniMax H3 audio VAE into audio_vae "
                             "(or switch include_voices off).")

        final_prompt = ("\n".join(intro) + "\n\n" + prompt) if (auto_intro and intro) else prompt

        # native ref_videos/ref_video_audios are Autogrow dicts keyed
        # ref_video_N / ref_video_audio_N, paired by index (nodes_minimax_h3.py:319-323)
        ref_videos, ref_video_audios = {}, {}
        if guide_video is not None:
            if guide_video.shape[0] < 5:
                raise ValueError(f"guide_video has {guide_video.shape[0]} frames; "
                                 "MiniMax H3 reference videos need at least 5 (~0.2s at 24 fps).")
            ref_videos["ref_video_1"] = guide_video
            if guide_video_audio is not None:
                if audio_vae is None:
                    raise ValueError("guide_video_audio is connected -- plug the MiniMax H3 audio "
                                     "VAE into audio_vae (or leave guide_video_audio empty).")
                ref_video_audios["ref_video_audio_1"] = guide_video_audio
        elif guide_video_audio is not None:
            raise ValueError("guide_video_audio is connected without guide_video.")

        import inspect
        import comfy_extras.nodes_minimax_h3 as native
        kwargs = dict(
            clip=clip, vae=vae, audio_vae=audio_vae, context_latent=context_latent, prompt=final_prompt,
            length=length, context_frames=context_frames, context_strength=context_strength,
            context_static_time=context_static_time, pin_last_frame=pin_last_frame, first_frame=first_frame,
            last_frame=last_frame, world_latent=world_latent, world_frames=world_frames, world_strength=world_strength,
            world_static_time=world_static_time,
            ref_image_size=ref_image_size, ref_spacing=ref_spacing, ref_strength=ref_strength,
            ref_decay=ref_decay, ref_ramp=ref_ramp,
            ref_images=ref_images or None, ref_audios=ref_audios or None,
            ref_videos=ref_videos or None, ref_video_audios=ref_video_audios or None,
            ref_video_strength=guide_strength,
        )
        native_cls = _require_native(native, "MiniMaxH3VideoExtend")
        # same graceful-degradation approach as H3CastToVideo -- stay usable
        # on ComfyUI builds whose native node predates some knobs
        supported = set(inspect.signature(native_cls.execute).parameters)
        dropped = [k for k in kwargs if k not in supported]
        for k in dropped:
            if kwargs[k] not in (None, 1.0, 0.0, -1.0, False, 2):
                notes.append(f"{k} not supported by this ComfyUI's H3 nodes -- ignored")
            kwargs.pop(k)
        result = native_cls.execute(**kwargs)
        values = getattr(result, "result", result)
        conditioning, latent = values[0], values[1]

        report = f"{len(ref_images)}/{MAX_IMAGES} image slots, {len(ref_audios)}/{MAX_AUDIO} audio slots"
        if notes:
            report += "\n" + "\n".join(notes)
        return (conditioning, latent, final_prompt, report)


NODE_CLASS_MAPPINGS = {
    "H3CastMember": H3CastMember,
    "H3SceneAsset": H3SceneAsset,
    "H3CastToVideo": H3CastToVideo,
    "H3CastToVideoExtend": H3CastToVideoExtend,
}
NODE_DISPLAY_NAME_MAPPINGS = {
    "H3CastMember": "H3 Cast Member (Save/Load)",
    "H3SceneAsset": "H3 Scene Asset (Save/Load)",
    "H3CastToVideo": "MiniMax H3 Cast to Video",
    "H3CastToVideoExtend": "MiniMax H3 Cast to Video (Extend)",
}
