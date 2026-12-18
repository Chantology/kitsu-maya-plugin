"""Publish Capture's Maya side: scene defaults, preflight and the
capture_job host adapter.

Mirrors the Blender pilot's blender_scene.CaptureHost. Frames come from a
single-frame offscreen image playblast per frame, at the render
resolution, through the shot camera, so the video looks like the
viewport the artist works in (Maya's viewport color management applies
to playblasts as it does on screen). Everything the capture changes on
the model panel and cameras is put back in `end()`.

Which camera is captured, per frame:
1. a Camera Sequencer shot covering that frame (its camera), else
2. the camera the viewport looks through, if it is not one of Maya's
   default persp/top/front/side cameras, else
3. the only renderable non-default camera in the scene (or the only
   non-default camera at all), else
4. the viewport as it is framed (persp).

Audio is the time slider's sound (or the scene's only audio node), cut
to the captured range from its WAV file with Python's `wave` module.
Maya audio nodes can also point at AIFF files; those are left out (the
dialog says so).
"""

import glob
import os
import shutil
import tempfile
import wave

from maya import cmds, mel

from . import maya_scene

# modelEditor flags hidden while capturing (restored afterwards), so the
# video shows the scene the way a render would: no grid, manipulators,
# HUD, cameras, lights, locators, rig controls (NURBS curves), joints or
# selection highlight.
_HIDE_FLAGS = (
    "grid",
    "manipulators",
    "headsUpDisplay",
    "cameras",
    "lights",
    "locators",
    "nurbsCurves",
    "joints",
    "ikHandles",
    "deformers",
    "dynamics",
    "dimensions",
    "handles",
    "pivots",
    "motionTrails",
)
_OFF_FLAGS = ("selectionHiliteDisplay", "wireframeOnShaded")

# Camera attributes the capture sets for a clean, gate-filling frame.
_CAMERA_ATTRS = {
    "overscan": 1.0,
    "displayFilmGate": False,
    "displayResolution": False,
    "displayGateMask": False,
    "displaySafeAction": False,
    "displaySafeTitle": False,
}


class MayaCaptureError(Exception):
    """A specific, user-facing reason a capture can't run."""


# ---------------------------------------------------------------------------
# Scene queries
# ---------------------------------------------------------------------------


def _capture_panel():
    """The model panel the capture renders: the focused one, else the
    first visible one, else None."""
    panel = cmds.getPanel(withFocus=True)
    if panel and cmds.getPanel(typeOf=panel) == "modelPanel":
        return panel
    for candidate in cmds.getPanel(visiblePanels=True) or []:
        if cmds.getPanel(typeOf=candidate) == "modelPanel":
            return candidate
    return None


def _camera_transform(camera):
    """Transform node of `camera` (a transform or a camera shape)."""
    if not camera or not cmds.objExists(camera):
        return None
    if cmds.nodeType(camera) == "camera":
        parents = cmds.listRelatives(camera, parent=True, fullPath=True) or []
        return parents[0] if parents else None
    return cmds.ls(camera, long=True)[0]


def _camera_shape(camera):
    transform = _camera_transform(camera)
    if transform is None:
        return None
    shapes = cmds.listRelatives(transform, shapes=True, type="camera", fullPath=True) or []
    return shapes[0] if shapes else None


def _is_startup_camera(camera):
    shape = _camera_shape(camera)
    return shape is None or bool(cmds.camera(shape, query=True, startupCamera=True))


def _short(node):
    return node.split("|")[-1] if node else ""


def _sequencer_shots():
    """[(start, end, camera transform)] of unmuted Camera Sequencer shots,
    in scene time."""
    shots = []
    for shot in cmds.ls(type="shot") or []:
        try:
            if cmds.shot(shot, query=True, mute=True):
                continue
            camera = _camera_transform(cmds.shot(shot, query=True, currentCamera=True))
            start = cmds.shot(shot, query=True, startTime=True)
            end = cmds.shot(shot, query=True, endTime=True)
        except (RuntimeError, ValueError, TypeError):
            continue
        if camera:
            shots.append((float(start), float(end), camera))
    return sorted(shots)


def _fixed_camera(panel):
    """The camera used when there are no sequencer shots (rule 2 or 3 in
    the module docstring), or None for "the viewport as framed"."""
    if panel:
        viewed = _camera_transform(cmds.modelPanel(panel, query=True, camera=True))
        if viewed and not _is_startup_camera(viewed):
            return viewed
    cameras, renderable = [], []
    for shape in cmds.ls(type="camera", long=True) or []:
        if cmds.camera(shape, query=True, startupCamera=True):
            continue
        cameras.append(_camera_transform(shape))
        if cmds.getAttr(f"{shape}.renderable"):
            renderable.append(cameras[-1])
    # New Maya cameras aren't renderable by default, so a scene with just
    # one shot camera counts too.
    for candidates in (renderable, cameras):
        if len(candidates) == 1:
            return candidates[0]
    return None


def camera_for_frame(frame, shots, fixed):
    for start, end, camera in shots:
        if start <= frame <= end:
            return camera
    return fixed


def color_description():
    try:
        if not cmds.colorManagementPrefs(query=True, cmEnabled=True):
            return "Color management off"
        view = cmds.colorManagementPrefs(query=True, viewTransformName=True)
        return view or ""
    except RuntimeError:
        return ""


def _audio_node():
    """The audio node the capture uses, or None."""
    try:
        slider = mel.eval("$kitsuTmpSlider = $gPlayBackSlider;")
        sound = cmds.timeControl(slider, query=True, sound=True)
    except RuntimeError:
        sound = None
    if sound and cmds.objExists(sound):
        return sound
    nodes = [n for n in cmds.ls(type="audio") or [] if not cmds.getAttr(f"{n}.mute")]
    return nodes[0] if len(nodes) == 1 else None


def audio_description():
    """(description for the dialog, usable) for the capture's audio."""
    node = _audio_node()
    if node is None:
        return "", False
    path = cmds.getAttr(f"{node}.filename") or ""
    name = os.path.basename(path) or node
    if not os.path.isfile(path):
        return f"{name} (file not found, left out)", False
    if os.path.splitext(path)[1].lower() != ".wav":
        return f"{name} (only WAV is supported, left out)", False
    return name, True


def capture_defaults():
    """What a capture uses unless the artist changes the frame range:
    everything comes from the scene's own settings."""
    first, last = maya_scene.playback_range()
    width, height = maya_scene.render_resolution()
    panel = _capture_panel()
    shots = _sequencer_shots()
    if shots:
        camera = "Camera Sequencer shots"
    else:
        fixed = _fixed_camera(panel)
        camera = _short(fixed) if fixed else ""
    audio, _usable = audio_description()
    return {
        "first_frame": first,
        "last_frame": last,
        "fps": float(maya_scene.scene_fps()),
        "width": int(width),
        "height": int(height),
        "camera": camera,
        "color": color_description(),
        "audio": audio,
    }


def preflight_capture():
    """Raise MayaCaptureError if the scene can't be captured right now."""
    if cmds.about(batch=True):
        raise MayaCaptureError("Publish Capture needs Maya's interface (a viewport).")
    if _capture_panel() is None:
        raise MayaCaptureError(
            "No viewport is visible — make sure a model panel is open before capturing."
        )


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------


def cut_wav(source_path, target_path, first_frame, last_frame, fps, offset, source_start, source_end):
    """Write the part of `source_path` heard on scene frames
    first_frame..last_frame to `target_path`, padding with silence where
    the sound doesn't play.

    `offset` is the scene frame the sound starts on; `source_start` /
    `source_end` the frames of the source used (Maya's audio node
    attributes, all in frames)."""
    with wave.open(source_path, "rb") as src:
        params = src.getparams()
        rate = src.getframerate()
        frame_bytes = src.getsampwidth() * src.getnchannels()
        total = src.getnframes()

        def sample_at(scene_frame):
            return int(round((scene_frame - offset + source_start) / fps * rate))

        start = sample_at(first_frame)
        count = int(round((last_frame - first_frame + 1) / fps * rate))
        playable_from = int(round(source_start / fps * rate))
        playable_to = min(total, int(round(source_end / fps * rate))) if source_end > source_start else total

        silence_byte = b"\x80" if src.getsampwidth() == 1 else b"\x00"
        chunks = []
        position, remaining = start, count
        while remaining > 0:
            if position < playable_from or position >= playable_to:
                # Silence up to where the sound starts (or to the end).
                stop = playable_from if position < playable_from else position + remaining
                n = min(remaining, max(1, stop - position))
                chunks.append(silence_byte * (n * frame_bytes))
            else:
                n = min(remaining, playable_to - position)
                src.setpos(position)
                chunks.append(src.readframes(n))
            position += n
            remaining -= n

    with wave.open(target_path, "wb") as out:
        out.setparams(params)
        out.writeframes(b"".join(chunks))


# ---------------------------------------------------------------------------
# Host adapter
# ---------------------------------------------------------------------------


class CaptureHost:
    """capture_job's host adapter for Maya (see the module docstring)."""

    def __init__(self, width, height):
        self.width = int(width)
        self.height = int(height)
        self._panel = None
        self._shots = []
        self._fixed_camera = None
        self._saved = None
        self._blast_dir = None

    def begin(self):
        preflight_capture()
        panel = _capture_panel()
        self._panel = panel
        self._shots = _sequencer_shots()
        self._fixed_camera = None if self._shots else _fixed_camera(panel)

        editor = panel
        saved = {
            "time": cmds.currentTime(query=True),
            "camera": cmds.modelPanel(panel, query=True, camera=True),
            "flags": {},
            "cameras": {},
        }
        for flag in _HIDE_FLAGS + _OFF_FLAGS:
            try:
                saved["flags"][flag] = cmds.modelEditor(editor, query=True, **{flag: True})
            except (RuntimeError, TypeError):
                continue
        self._saved = saved
        for flag in saved["flags"]:
            cmds.modelEditor(editor, edit=True, **{flag: False})

        cameras = {c for _s, _e, c in self._shots}
        if self._fixed_camera:
            cameras.add(self._fixed_camera)
        for camera in cameras:
            shape = _camera_shape(camera)
            if shape is None:
                continue
            values = {}
            for attr, value in _CAMERA_ATTRS.items():
                plug = f"{shape}.{attr}"
                if not cmds.objExists(plug) or cmds.getAttr(plug, lock=True):
                    continue
                values[attr] = cmds.getAttr(plug)
                cmds.setAttr(plug, value)
            saved["cameras"][shape] = values

        self._blast_dir = tempfile.mkdtemp(prefix="kitsu_playblast_")

    def end(self):
        saved, self._saved = self._saved, None
        if self._blast_dir:
            shutil.rmtree(self._blast_dir, ignore_errors=True)
            self._blast_dir = None
        if saved is None:
            return
        panel = self._panel
        errors = []
        for shape, values in saved["cameras"].items():
            for attr, value in values.items():
                try:
                    cmds.setAttr(f"{shape}.{attr}", value)
                except RuntimeError as exc:
                    errors.append(str(exc))
        if panel and cmds.modelPanel(panel, exists=True):
            try:
                cmds.modelPanel(panel, edit=True, camera=saved["camera"])
            except RuntimeError as exc:
                errors.append(str(exc))
            for flag, value in saved["flags"].items():
                try:
                    cmds.modelEditor(panel, edit=True, **{flag: value})
                except RuntimeError as exc:
                    errors.append(str(exc))
        cmds.currentTime(saved["time"], edit=True)
        if errors:
            raise MayaCaptureError("; ".join(errors))

    def render_frame(self, frame, path):
        camera = camera_for_frame(frame, self._shots, self._fixed_camera)
        if camera and _camera_transform(cmds.modelPanel(self._panel, query=True, camera=True)) != camera:
            cmds.modelPanel(self._panel, edit=True, camera=camera)

        prefix = os.path.join(self._blast_dir, "f")
        for old in glob.glob(prefix + "*"):
            os.remove(old)
        cmds.playblast(
            filename=prefix,
            format="image",
            compression="png",
            frame=[frame],
            viewer=False,
            offScreen=True,
            showOrnaments=False,
            percent=100,
            quality=100,
            widthHeight=(self.width, self.height),
            framePadding=4,
            forceOverwrite=True,
            editorPanelName=self._panel,
        )
        produced = sorted(glob.glob(prefix + "*"))
        if not produced:
            raise MayaCaptureError(
                f"Playblast produced no image for frame {frame} — make sure a viewport is visible."
            )
        shutil.move(produced[0], path)

    def mixdown_audio(self, path, first_frame, last_frame):
        _description, usable = audio_description()
        if not usable:
            return False
        node = _audio_node()
        cut_wav(
            cmds.getAttr(f"{node}.filename"),
            path,
            first_frame,
            last_frame,
            float(maya_scene.scene_fps()),
            float(cmds.getAttr(f"{node}.offset")),
            float(cmds.getAttr(f"{node}.sourceStart")),
            float(cmds.getAttr(f"{node}.sourceEnd")),
        )
        return True
