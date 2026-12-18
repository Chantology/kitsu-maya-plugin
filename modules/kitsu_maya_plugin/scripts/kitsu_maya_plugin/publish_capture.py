"""Publish Capture for Maya: capture a frame range of the scene as an
H.264 MP4 (render resolution, shot camera, viewport color management,
timeline audio, optional burn-ins), name it per the studio's review-file
convention and publish it to Kitsu as the task's new revision.

The pipeline itself is shared with the other DCC plugins and copied
unchanged: capture_job.py (render -> audio -> encode -> Kitsu state
machine), ffmpeg_encode.py, capture_burnins.py and the Qt dialog
capture_ui.py. Maya's part is maya_capture.py (defaults, preflight, the
playblast host adapter) and this module, which gathers what the dialog
shows and builds the job from the artist's choices.

Maya has no built-in H.264 encoder (playblasts are AVI or images only),
so ffmpeg is required: from the panel's "ffmpeg" setting, else the
system PATH. Without one the capture stops with a clear message before
the dialog opens.

Kept separate from the panel's single-frame Publish on purpose: naming
conventions are one of the most studio-specific parts of a pipeline —
see capture_naming.py.
"""

import os

from . import capture_job, capture_naming, ffmpeg_encode, maya_capture, maya_scene, settings
from .capture_ui import CaptureDialog
from .qt import exec_dialog
from .versioning import parse_version_number


class PublishCaptureError(Exception):
    """A specific, user-facing reason the capture can't start."""


def ensure_ready(panel):
    """Raise PublishCaptureError with a clear reason if `panel` isn't in
    a state Publish Capture can work from (open, logged in, task
    detected); otherwise return normally."""
    if not (panel and panel.session and panel.project):
        raise PublishCaptureError(
            "Open the Kitsu panel, log in, and detect a task first."
        )
    if not (panel.task and panel.task_breadcrumb):
        raise PublishCaptureError("Detect a task before exporting a capture.")


def prepare(panel):
    """Everything checked and gathered before the dialog opens. Returns a
    context dict whose "info" is capture_ui's `info`; raises
    PublishCaptureError when the capture can't run."""
    ensure_ready(panel)
    scene_path = maya_scene.scene_path()
    if not scene_path:
        raise PublishCaptureError(
            "This scene has not been saved yet, so it has no version "
            "number or output folder to use."
        )
    try:
        ffmpeg = ffmpeg_encode.find_ffmpeg(settings.load().get("ffmpeg_path", ""))
        maya_capture.preflight_capture()
    except (ffmpeg_encode.FFmpegError, maya_capture.MayaCaptureError) as exc:
        raise PublishCaptureError(str(exc)) from exc

    user = panel.current_user
    if user is None:
        try:
            user = panel.session.current_user()
        except Exception as exc:
            raise PublishCaptureError(f"Could not resolve the logged-in user: {exc}") from exc

    revision = parse_version_number(scene_path)
    show_name = panel.project.get("name", "")
    filename = capture_naming.build_capture_filename(
        show_name, panel.task_breadcrumb, panel.task_context, revision, user
    )
    output_path = os.path.join(os.path.dirname(scene_path), "capture", f"{filename}.mp4")

    # One quick request, so the dialog can already say whether this
    # version will overwrite something on Kitsu.
    existing, existing_error = [], None
    try:
        existing = panel.session.previews_for_revision(panel.task, revision)
    except Exception as exc:  # noqa: BLE001 - shown in the dialog, not fatal
        existing_error = str(exc)

    defaults = maya_capture.capture_defaults()
    info = dict(defaults)
    info.update(
        {
            "filename": filename,
            "output_path": output_path,
            "revision": revision,
            "encoder": "ffmpeg (Houdini's bundled hffmpeg)"
            if os.path.basename(ffmpeg).lower().startswith("hffmpeg")
            else "ffmpeg",
            "encoder_note": "",
            "existing_previews": existing,
            "existing_error": existing_error,
        }
    )
    return {
        "info": info,
        "ffmpeg": ffmpeg,
        "user_token": capture_naming.user_initials(user),
        "show": show_name,
    }


def start_job(panel, context, options):
    """Build the CaptureJob for the artist's choices (capture_ui's
    `start_job` contract). The dialog ticks it."""
    info = context["info"]
    breadcrumb = list(panel.task_breadcrumb or [])
    spec = capture_job.CaptureSpec(
        output_path=info["output_path"],
        first_frame=options["first_frame"],
        last_frame=options["last_frame"],
        fps=info["fps"],
        width=info["width"],
        height=info["height"],
        burnins=options["burnins"],
        burnin_context={
            "filename": info["filename"],
            "show": context["show"],
            "entities": breadcrumb[:-1],
            "task_type": breadcrumb[-1] if breadcrumb else "",
            "version": info["revision"],
            "user": context["user_token"],
            "camera": info["camera"],
        },
        include_audio=True,
    )
    publish = capture_job.KitsuPublish(
        panel.session,
        panel.task,
        options["status"],
        options["comment"],
        info["revision"],
        replace=options["replace"],
    )
    host = maya_capture.CaptureHost(info["width"], info["height"])
    return capture_job.CaptureJob(host, spec, context["ffmpeg"], publish)


def run_dialog(panel):
    """Show the Publish Capture dialog for `panel` and run the capture the
    artist confirms. Raises PublishCaptureError before the dialog opens
    when the capture can't run. Returns the finished CaptureJob, or None
    if the dialog was closed without starting one."""
    context = prepare(panel)
    try:
        statuses = panel.session.all_task_statuses(panel.project)
    except Exception as exc:
        raise PublishCaptureError(f"Could not load task statuses: {exc}") from exc

    dialog = CaptureDialog(
        context["info"],
        statuses,
        lambda options: start_job(panel, context, options),
        parent=panel,
    )
    exec_dialog(dialog)
    job = dialog.job
    if job is not None and job.uploaded:
        try:
            panel._load_comments()  # show the new revision
        except Exception:  # noqa: BLE001 - the capture itself succeeded
            pass
    if job is not None and job.stage == "done":
        message = f"Published {os.path.basename(job.spec.output_path)}"
        panel._set_status(message, is_error=bool(job.warnings))
    elif job is not None and job.stage == "failed":
        panel._set_status(f"Capture failed: {job.error}", is_error=True)
    return job
