import hashlib
import json
import logging
import math
import os
import shutil
import statistics
import subprocess
import tempfile
import threading
import time
from fractions import Fraction

import gi

gi.require_version("GnomeDesktop", "4.0")
import requests
from gi.repository import GdkPixbuf, Gio, GLib, GnomeDesktop
from PIL import Image, ImageChops, ImageStat
from pydbus import SessionBus
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from wallwisp.commons import LOGGER_NAME, PROJECT, RELEASES_URL
from wallwisp.utils import is_flatpak

logger = logging.getLogger(LOGGER_NAME)

VP9_CRF = "18"
VP9_CPU_USED = "4"

# Real-ESRGAN ncnn-vulkan laid out as its release zip unpacks: the binary with models/ beside it.
REALESRGAN_BIN = shutil.which("realesrgan-ncnn-vulkan")
REALESRGAN_MODELS = (
    os.path.join(os.path.dirname(os.path.realpath(REALESRGAN_BIN)), "models") if REALESRGAN_BIN else None
)
# Video model: steadier from frame to frame than realesrgan-x4plus, and much faster.
REALESRGAN_MODEL = "realesr-animevideov3"
REALESRGAN_SCALES = (2, 3, 4)
# The default Vulkan device list can miss the NVIDIA GPU; pin its ICD when present.
NVIDIA_VULKAN_ICD = "/usr/lib/x86_64-linux-gnu/GL/vulkan/icd.d/nvidia_icd.json"
# Brief CUDA users that are not real GPU work: GStreamer's registry scan probes the NVIDIA
# plugins when building its plugin cache (e.g. alongside the first thumbnails).
GPU_IGNORED_PROCESSES = {"gst-plugin-scanner"}
# Untagged video: VLC assumes BT.709 above SD height, BT.601 otherwise.
SD_MAX_HEIGHT = 576
COLOR_MATRIX = {"bt709": "bt709", "smpte170m": "bt601", "bt470bg": "bt601", "bt2020nc": "bt2020"}

# Seamless-loop check. At the wrap, clean loops measured up to ~3x the median
# frame-to-frame change and broken ones 10-107x.
SEAM_JUMP_FACTOR = 5
XFADE_SEC = 1.0
XFADE_MAX_FRACTION = 0.25  # of the clip length
LOOP_ANALYSIS_WIDTH = 160
# Black frame, as ffmpeg blackdetect defines it by default: at least 98% of its pixels
# darker than 10% of full range (the analysis frames are full-range gray).
BLACK_PIXEL = round(0.10 * 255)
BLACK_FRAME_RATIO = 0.98

THUMBNAIL_HEIGHT = 96
# Hover preview: the video, looped, played in its thumbnail.
PREVIEW_FPS = 12
PREVIEW_HOVER_DELAY_MS = 250

# Updates: each GitHub release carries this Flatpak bundle and a "<bundle>.sha256" beside it.
UPDATE_BUNDLE = "wallwisp.flatpak"
UPDATE_DOT_COLOR = "#e01b24"
HTTP_TIMEOUT_SEC = 30
HTTP_RETRIES = 3

# Lock-screen video: a GNOME Shell extension shipped in assets/lockscreen, installed into the
# user's extensions folder on the host.
LOCK_EXTENSION_DIR = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "assets", "lockscreen"
)
LOCK_EXTENSION_FILES = ("metadata.json", "extension.js")
with open(os.path.join(LOCK_EXTENSION_DIR, "metadata.json")) as _f:
    LOCK_EXTENSION = json.load(_f)


def _vp9_args():
    return [
        "-c:v", "libvpx-vp9", "-crf", VP9_CRF, "-b:v", "0", "-row-mt", "1",
        "-deadline", "good", "-cpu-used", VP9_CPU_USED,
    ]


def _run(cmd):
    return subprocess.run(cmd, check=True, capture_output=True, text=True)


def _host(cmd):
    """`cmd` run on the host, outside the Flatpak sandbox."""
    return ["flatpak-spawn", "--host"] + cmd if is_flatpak() else cmd


def _reencode_in_place(video_path, ffmpeg_args, out_sec, progress=None):
    """Re-encode a video with `ffmpeg_args` (filters) to VP9 without audio, replacing it.

    `progress`, if given, is called with the percentage done of the `out_sec`-long output.
    """
    # Temp dir beside the video so the final replace is an atomic rename.
    with tempfile.TemporaryDirectory(dir=os.path.dirname(video_path)) as tmp_dir:
        output = os.path.join(tmp_dir, os.path.basename(video_path))
        log_path = os.path.join(tmp_dir, "ffmpeg.log")
        cmd = (
            ["ffmpeg", "-v", "error", "-y", "-i", video_path]
            + ffmpeg_args
            + _vp9_args()
            + ["-an", "-sn", "-dn", "-progress", "pipe:1", "-nostats", output]
        )
        with open(log_path, "w") as log:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=log, text=True)
            for line in proc.stdout:
                key, _, value = line.strip().partition("=")
                if progress and key == "out_time_us" and value.isdigit() and out_sec > 0:
                    progress(min(99, int(int(value) / 1e4 / out_sec)))
            proc.wait()
        if proc.returncode != 0:
            with open(log_path) as log:
                raise subprocess.CalledProcessError(proc.returncode, cmd, stderr=log.read())
        os.replace(output, video_path)


def rotate_video(video_path, transpose, progress=None):
    """Rotate a video file in place by 90 degrees.

    `transpose` is ffmpeg's transpose direction: "clock" or "cclock". Video is
    re-encoded to VP9 at high quality; audio is dropped (wallpapers play silent).
    `progress` is as in _reencode_in_place(). Raises subprocess.CalledProcessError on
    failure, leaving the original untouched.
    """
    out_sec = float(probe_video(video_path).get("duration", 0))
    _reencode_in_place(video_path, ["-vf", f"transpose={transpose}"], out_sec, progress)


def _frame_rate(info):
    return info["avg_frame_rate"] if info.get("avg_frame_rate", "0/0") != "0/0" else info["r_frame_rate"]


def analyze_loop(video_path):
    """Plan to make a video loop seamlessly, or None if it already does.

    The plan is {"start", "end"}: frame range that drops black frames at either end (dark
    or fading footage is kept), and {"xfade"}: seconds over which the end is crossfaded
    into the start, 0 when the last-to-first jump is no bigger than a few normal frame steps.
    """
    info = probe_video(video_path)
    width, height = int(info["width"]), int(info["height"])
    w, h = LOOP_ANALYSIS_WIDTH, max(2, round(height * LOOP_ANALYSIS_WIDTH / width / 2) * 2)
    raw = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-i", video_path, "-vf", f"scale={w}:{h},format=gray",
            "-vsync", "passthrough", "-f", "rawvideo", "-",
        ],
        check=True, capture_output=True,
    ).stdout
    size = w * h
    frames = [Image.frombytes("L", (w, h), raw[k:k + size]) for k in range(0, len(raw) - size + 1, size)]
    n = len(frames)
    if n < 3:
        return None

    def is_black(frame):
        return sum(frame.histogram()[:BLACK_PIXEL]) >= BLACK_FRAME_RATIO * size

    start, end = 0, n
    while start < n - 1 and is_black(frames[start]):
        start += 1
    while end - 1 > start and is_black(frames[end - 1]):
        end -= 1
    if end - start < 3:
        return None

    def diff(a, b):
        return ImageStat.Stat(ImageChops.difference(a, b)).mean[0]

    step = statistics.median(diff(frames[k - 1], frames[k]) for k in range(start + 1, end))
    seam = diff(frames[end - 1], frames[start])
    length = (end - start) / float(Fraction(_frame_rate(info)))
    xfade = min(XFADE_SEC, length * XFADE_MAX_FRACTION) if seam > SEAM_JUMP_FACTOR * step else 0
    if start == 0 and end == n and not xfade:
        return None
    return {"start": start, "end": end, "xfade": round(xfade, 3)}


def smooth_loop_video(video_path, loop_plan, progress=None):
    """Apply an analyze_loop() plan to a video file in place (VP9, no audio).

    `progress` is as in _reencode_in_place().
    """
    fps = float(Fraction(_frame_rate(probe_video(video_path))))
    start, end, xfade = loop_plan["start"], loop_plan["end"], loop_plan["xfade"]
    length = (end - start) / fps
    graph = f"[0:v]trim=start_frame={start}:end_frame={end},setpts=PTS-STARTPTS,"
    if xfade:
        # Play from `xfade` on and fade the last `xfade` seconds into the first ones,
        # so the end leads straight into the frame the loop restarts on.
        graph += (
            f"split[a][b];[a]trim=start={xfade},setpts=PTS-STARTPTS[main];"
            f"[b]trim=end={xfade},setpts=PTS-STARTPTS[head];"
            f"[main][head]xfade=transition=fade:duration={xfade}:offset={length - 2 * xfade:.3f},"
        )
    _reencode_in_place(
        video_path,
        ["-filter_complex", graph + "format=yuv420p[v]", "-map", "[v]"],
        length - xfade,
        progress,
    )


def probe_video(video_path):
    """ffprobe fields of the first video stream (width, height, frame rates, color_space) and the file duration."""
    out = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,avg_frame_rate,r_frame_rate,color_space:format=duration",
            "-of", "default=noprint_wrappers=1", video_path,
        ],
        check=True, capture_output=True, text=True,
    ).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def cover_size(width, height, screen_width, screen_height):
    """Smallest even size with the video's aspect ratio that covers the screen."""
    factor = max(screen_width / width, screen_height / height)
    return math.ceil(width * factor / 2) * 2, math.ceil(height * factor / 2) * 2


def gpu_compute_apps():
    """"pid, name" of processes holding a CUDA context on an NVIDIA GPU, e.g. a benchmark.

    Empty when the GPU is free or nvidia-smi is unavailable.
    """
    cmd = _host(["nvidia-smi", "--query-compute-apps=pid,process_name", "--format=csv,noheader"])
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    return [
        line for line in result.stdout.strip().splitlines()
        if os.path.basename(line.split(",", 1)[-1].strip()) not in GPU_IGNORED_PROCESSES
    ]


def upscale_video(video_path, screen_width, screen_height, progress=None):
    """AI-upscale a video file in place with Real-ESRGAN so that it covers the screen.

    `progress`, if given, is called with the percentage of frames upscaled so far.
    Output is VP9 at high quality; audio is dropped (wallpapers play silent). Raises
    subprocess.CalledProcessError on failure, leaving the original untouched.
    """
    info = probe_video(video_path)
    width, height = int(info["width"]), int(info["height"])
    out_width, out_height = cover_size(width, height, screen_width, screen_height)
    needed = max(out_width / width, out_height / height)
    scale = next((s for s in REALESRGAN_SCALES if s >= needed), REALESRGAN_SCALES[-1])
    matrix = COLOR_MATRIX.get(
        info.get("color_space"), "bt709" if height > SD_MAX_HEIGHT else "bt601"
    )
    fps = _frame_rate(info)

    with tempfile.TemporaryDirectory(dir=GLib.get_user_cache_dir()) as tmp_dir:
        frames, upscaled = os.path.join(tmp_dir, "in"), os.path.join(tmp_dir, "up")
        os.makedirs(frames)
        os.makedirs(upscaled)
        _run(
            [
                "ffmpeg", "-v", "error", "-i", video_path,
                "-vf", f"scale=in_color_matrix={matrix}:in_range=tv,format=rgb24",
                "-vsync", "passthrough", os.path.join(frames, "%06d.png"),
            ]
        )
        total = max(len(os.listdir(frames)), 1)

        env = dict(os.environ)
        if os.path.isfile(NVIDIA_VULKAN_ICD):
            env["VK_ICD_FILENAMES"] = NVIDIA_VULKAN_ICD
        cmd = [
            REALESRGAN_BIN, "-i", frames, "-o", upscaled, "-m", REALESRGAN_MODELS,
            "-n", REALESRGAN_MODEL, "-s", str(scale),
        ]
        # Log to a file: its per-tile progress output would fill an unread pipe.
        log_path = os.path.join(tmp_dir, "realesrgan.log")
        with open(log_path, "w") as log:
            esr = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT)
            while esr.poll() is None:
                if progress:
                    progress(100 * len(os.listdir(upscaled)) // total)
                time.sleep(1)
        if esr.returncode != 0:
            with open(log_path) as log:
                raise subprocess.CalledProcessError(esr.returncode, cmd, stderr=log.read())

        output = os.path.join(tmp_dir, os.path.basename(video_path))
        _run(
            [
                "ffmpeg", "-v", "error", "-framerate", fps, "-i", os.path.join(upscaled, "%06d.png"),
                "-vf", f"scale={out_width}:{out_height}:flags=lanczos+accurate_rnd+full_chroma_int"
                ":out_color_matrix=bt709:out_range=tv,format=yuv420p",
                "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
                "-color_range", "tv",
            ]
            + _vp9_args()
            + ["-an", "-sn", "-dn", output]
        )
        shutil.move(output, video_path)


def _generate_thumbnail_flatpak(filename):
    # Inside Flatpak, DesktopThumbnailFactory runs the thumbnailer via
    # `flatpak-spawn --sandbox`, where glycin (which writes the PNG on
    # recent GNOME runtimes) can't spawn its own sandboxed loader — nested
    # sandboxes are blocked, so every thumbnail fails. Run the bundled
    # thumbnailer directly instead; glycin's single-level sandbox then
    # works via the org.freedesktop.Flatpak portal.
    with tempfile.TemporaryDirectory() as tmp_dir:
        output = os.path.join(tmp_dir, "thumbnail.png")
        subprocess.run(
            ["totem-video-thumbnailer", "-s", "256", filename, output],
            check=True,
            timeout=60,
        )
        return GdkPixbuf.Pixbuf.new_from_file(output)


def generate_thumbnail(filename):
    """Generate and cache a thumbnail. Returns its path, or None if one can't
    be produced (e.g. no usable thumbnailer, or it failed)."""
    factory = GnomeDesktop.DesktopThumbnailFactory()
    mtime = os.path.getmtime(filename)
    file = Gio.file_new_for_path(filename)
    uri = file.get_uri()
    info = file.query_info("standard::content-type", Gio.FileQueryInfoFlags.NONE, None)
    mime_type = info.get_content_type()

    cached = factory.lookup(uri, mtime)
    if cached is not None:
        return cached

    if not factory.can_thumbnail(uri, mime_type, mtime):
        return None

    if is_flatpak():
        pixbuf = _generate_thumbnail_flatpak(filename)
    else:
        pixbuf = factory.generate_thumbnail(uri, mime_type)
    if pixbuf is None:
        return None

    factory.save_thumbnail(pixbuf, uri, mtime)
    return factory.lookup(uri, mtime)


def get_thumbnail(video_path, list_store, idx):
    # Best-effort: a preview thumbnail must never crash the GUI. On failure the
    # generic video icon set by the caller stays in place. (In the Flatpak the
    # sandboxed thumbnailer can fail; that's fine, we just skip the preview.)
    try:
        info = Gio.File.new_for_path(video_path).query_info(
            "thumbnail::path,thumbnail::is-valid", Gio.FileQueryInfoFlags.NONE, None
        )
        # A file replaced in place (e.g. rotated) keeps its URI: skip its stale thumbnail.
        is_valid = not info.has_attribute("thumbnail::is-valid") or info.get_attribute_boolean(
            "thumbnail::is-valid"
        )
        cached = info.get_attribute_byte_string("thumbnail::path") if is_valid else None
        thumbnail = cached or generate_thumbnail(video_path)
        if thumbnail:
            list_store[idx][0] = GdkPixbuf.Pixbuf.new_from_file_at_size(thumbnail, -1, THUMBNAIL_HEIGHT)
    except (GLib.Error, OSError, subprocess.SubprocessError) as e:
        logger.debug("[Thumbnail] Skipped %s: %s", os.path.basename(video_path), e)


class VideoPreview:
    """Plays a video, looped, as `width` x `height` pixbufs (cropped to fill) at PREVIEW_FPS.

    `on_frame(preview, pixbuf)` is called in the main loop for each frame until `stop()`.
    """

    def __init__(self, video_path, width, height, on_frame):
        cmd = [
            "ffmpeg", "-v", "error", "-stream_loop", "-1", "-i", video_path, "-an",
            "-vf", f"fps={PREVIEW_FPS},scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height}",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ]
        self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        threading.Thread(target=self._play, args=(width, height, on_frame), daemon=True).start()

    def _play(self, width, height, on_frame):
        # ffmpeg blocks on the full pipe, so it decodes only as fast as frames are shown.
        frame_bytes = width * height * 3
        period = 1 / PREVIEW_FPS
        due = time.monotonic()
        with self._proc as proc:
            while len(data := proc.stdout.read(frame_bytes)) == frame_bytes:
                pixbuf = GdkPixbuf.Pixbuf.new_from_bytes(
                    GLib.Bytes.new(data), GdkPixbuf.Colorspace.RGB, False, 8, width, height, width * 3
                )
                time.sleep(max(0.0, due - time.monotonic()))
                GLib.idle_add(on_frame, self, pixbuf)
                due = max(due + period, time.monotonic())

    def stop(self):
        self._proc.kill()


def parse_version(text):
    """"v1.2.3" or "1.2.3" -> (1, 2, 3). ValueError if it isn't a version."""
    return tuple(int(part) for part in text.removeprefix("v").split("."))


def _http():
    """A requests session that retries: some networks drop TLS handshakes to GitHub's asset host."""
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=Retry(total=HTTP_RETRIES, backoff_factor=0.5)))
    return session


def latest_release_tag():
    """Tag of the newest GitHub release, from the /releases/latest redirect.

    Not the REST API: its anonymous rate limit is easily used up behind a shared IP.
    """
    response = _http().head(f"{RELEASES_URL}/latest", allow_redirects=False, timeout=HTTP_TIMEOUT_SEC)
    response.raise_for_status()
    return response.headers["Location"].rstrip("/").rsplit("/", 1)[-1]


def download_update(tag, path, progress):
    """Download release `tag`'s bundle to `path`, checked against its published SHA-256.

    `progress` is called with the percentage downloaded.
    """
    url = f"{RELEASES_URL}/download/{tag}/{UPDATE_BUNDLE}"
    http = _http()
    checksum = http.get(f"{url}.sha256", timeout=HTTP_TIMEOUT_SEC)
    checksum.raise_for_status()
    digest = hashlib.sha256()
    with http.get(url, stream=True, timeout=HTTP_TIMEOUT_SEC) as response, open(path, "wb") as f:
        response.raise_for_status()
        total = int(response.headers.get("Content-Length", 0))
        for chunk in response.iter_content(1 << 20):
            f.write(chunk)
            digest.update(chunk)
            if total:
                progress(100 * f.tell() // total)
    if checksum.text.split()[:1] != [digest.hexdigest()]:
        raise ValueError(f"{UPDATE_BUNDLE} doesn't match its published SHA-256")


def install_update(bundle_path):
    """Install a bundle with the host's flatpak, into the installation this copy runs from.

    Skipped if another build is already installed there (updated but not restarted yet).
    """
    info = GLib.KeyFile()
    info.load_from_file("/.flatpak-info", GLib.KeyFileFlags.NONE)
    user = info.get_string("Instance", "app-path").startswith(os.path.expanduser("~/"))
    flatpak = ["flatpak-spawn", "--host", "flatpak"]
    installation = "--user" if user else "--system"
    installed = _run(flatpak + ["info", installation, "--show-commit", PROJECT]).stdout.strip()
    if installed == info.get_string("Instance", "app-commit"):
        _run(flatpak + ["install", installation, "--noninteractive", "-y", bundle_path])


def relaunch_when_closed():
    """Start Wallwisp again on the host (detached) once every running instance has exited."""
    script = (
        'for i in $(seq 60); do flatpak ps --columns=application | grep -qx "$0" || break; sleep 0.5; done; '
        'exec flatpak run "$0"'
    )
    # No pipes: the relaunched app would hold them open and the call would never return.
    subprocess.run(
        ["flatpak-spawn", "--host", "setsid", "-f", "sh", "-c", script, PROJECT],
        check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _shell_extensions():
    return SessionBus().get("org.gnome.Shell.Extensions", "/org/gnome/Shell/Extensions")


def lock_screen_supported():
    """Whether the running GNOME Shell is a version the lock-screen extension supports."""
    try:
        version = _shell_extensions().ShellVersion
    except GLib.Error:
        return False
    return version.split(".")[0] in LOCK_EXTENSION["shell-version"]


def _edit_shell_list(key, uuid, add):
    """Add `uuid` to, or remove it from, the GNOME Shell extension list setting `key`."""
    text = _run(_host(["gsettings", "get", "org.gnome.shell", key])).stdout.strip()
    uuids = GLib.Variant.parse(GLib.VariantType("as"), text, None, None).unpack()
    uuids = [u for u in uuids if u != uuid] + ([uuid] if add else [])
    value = GLib.Variant("as", uuids).print_(False)
    _run(_host(["gsettings", "set", "org.gnome.shell", key, value]))


def set_lock_extension(enabled):
    """Install and enable, or disable, the lock-screen extension.

    Returns True if GNOME Shell must restart to run the installed version: it loads extensions
    only at startup.
    """
    shell = _shell_extensions()
    uuid = LOCK_EXTENSION["uuid"]
    if not enabled:
        if not shell.DisableExtension(uuid):  # not loaded: just keep it from starting
            _edit_shell_list("enabled-extensions", uuid, add=False)
        return False
    loaded = shell.GetExtensionInfo(uuid).get("version")
    if loaded != LOCK_EXTENSION["version"]:
        # Writes stdin to file $1 of extension $0 in the user's extensions folder.
        write = (
            'd="${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$0" '
            '&& mkdir -p "$d" && cat > "$d/$1"'
        )
        for name in LOCK_EXTENSION_FILES:
            with open(os.path.join(LOCK_EXTENSION_DIR, name)) as f:
                subprocess.run(
                    _host(["sh", "-c", write, uuid, name]),
                    input=f.read(), check=True, capture_output=True, text=True,
                )
    if not shell.EnableExtension(uuid):  # not loaded: enable it for the next start
        _edit_shell_list("disabled-extensions", uuid, add=False)
        _edit_shell_list("enabled-extensions", uuid, add=True)
    return loaded != LOCK_EXTENSION["version"]


def debounce(wait_time):
    """
    Decorator that will debounce a function so that it is called after wait_time seconds
    If it is called multiple times, will wait for the last call to be debounced and run only this one.
    Reference:
    https://github.com/salesforce/decorator-operations/blob/master/decoratorOperations/debounce_functions/debounce.py
    """

    def decorator(function):
        def debounced(*args, **kwargs):
            def call_function():
                debounced._timer = None
                return function(*args, **kwargs)

            if debounced._timer is not None:
                debounced._timer.cancel()

            debounced._timer = threading.Timer(wait_time, call_function)
            debounced._timer.start()

        debounced._timer = None
        return debounced

    return decorator
