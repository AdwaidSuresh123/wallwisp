import logging
import multiprocessing as mp
import os
import subprocess
import sys
import tempfile
import threading
from gettext import gettext as _

# TODO: Port to Gtk4/adwaita someday...
import gi
import requests
import setproctitle

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
import yt_dlp
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk
from pydbus import SessionBus

from wallwisp.commons import (
    AUTOSTART_DESKTOP_PATH,
    CONFIG_KEY_AUTO_UPSCALE,
    CONFIG_KEY_BLUR_RADIUS,
    CONFIG_KEY_DATA_SOURCE,
    CONFIG_KEY_FIRST_TIME,
    CONFIG_KEY_LOCK_SCREEN,
    CONFIG_KEY_LOCK_VIDEO,
    CONFIG_KEY_MODE,
    CONFIG_KEY_MUTE,
    CONFIG_KEY_MUTE_WHEN_MAXIMIZED,
    CONFIG_KEY_PAUSE_WHEN_MAXIMIZED,
    CONFIG_KEY_STATIC_WALLPAPER,
    CONFIG_KEY_VOLUME,
    CONFIG_PATH,
    DBUS_NAME_SERVER,
    LOGGER_NAME,
    MODE_STREAM,
    MODE_VIDEO,
    MODE_WEBPAGE,
    PROJECT,
    TRANSLATION_DOMAIN,
    VIDEO_WALLPAPER_DIR,
)
from wallwisp.gui.gui_utils import (
    PREVIEW_HOVER_DELAY_MS,
    REALESRGAN_BIN,
    THUMBNAIL_HEIGHT,
    UPDATE_BUNDLE,
    UPDATE_DOT_COLOR,
    VideoPreview,
    analyze_loop,
    debounce,
    download_update,
    get_thumbnail,
    gpu_compute_apps,
    install_update,
    latest_release_tag,
    lock_screen_supported,
    parse_version,
    probe_video,
    relaunch_when_closed,
    rotate_video,
    set_lock_extension,
    smooth_loop_video,
    upscale_video,
)
from wallwisp.monitor import Monitors
from wallwisp.utils import (
    ConfigUtil,
    get_video_paths,
    init_translations,
    is_flatpak,
    is_gnome,
    is_wayland,
    setup_autostart,
)

logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(LOGGER_NAME)

APP_ID = f"{PROJECT}.gui"
APP_TITLE = "Wallwisp"
APP_UI_RESOURCE_PATH = "/io/github/adwaidsuresh123/Wallwisp/control.ui"


class ControlPanel(Gtk.Application):
    def __init__(self, version, *args, **kwargs):
        super().__init__(
            *args,
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.FLAGS_NONE,
            **kwargs,
        )
        setproctitle.setproctitle(mp.current_process().name)
        # Builder init
        self.builder = Gtk.Builder()
        self.builder.set_application(self)
        self.builder.set_translation_domain(TRANSLATION_DOMAIN)
        self.builder.add_from_resource(APP_UI_RESOURCE_PATH)
        # Handlers declared in `control.ui``
        signals = {
            "on_volume_changed": self.on_volume_changed,
            "on_streaming_activate": self.on_streaming_activate,
            "on_web_page_activate": self.on_web_page_activate,
            "on_blur_radius_changed": self.on_blur_radius_changed,
        }
        self.builder.connect_signals(signals)

        # Variables init
        self.version = version
        self.window = None
        self.server = None
        self.icon_view = None
        self.video_paths = None
        self.all_key = "all"
        self.busy = {}  # video path -> status shown in its label while a job runs
        self.failed = set()  # (video path, mtime) of failed jobs, skipped by the auto scan
        self.upscale_lock = threading.Lock()
        self.hover_idx = None  # grid index under the pointer
        self.hover_timer = 0
        self.preview = None  # VideoPreview playing in the hovered thumbnail
        self.preview_shown = None  # frame the preview last put in the grid
        self.preview_still = None  # thumbnail to put back
        self.update_tag = None  # newer GitHub release, e.g. "v1.2.0"
        self.update_button = None
        self.update_dot = None
        self.lock_supported = lock_screen_supported()
        self.lock_item = None  # "Set as Lock Screen" in the video menu

        self.is_autostart = os.path.isfile(AUTOSTART_DESKTOP_PATH)

        self._connect_server()
        self._load_config()

        # initialize monitors
        self.monitors = Monitors()
        # get video paths
        video_paths = self.config[CONFIG_KEY_DATA_SOURCE]
        for monitor in self.monitors.get_monitors():
            # check if monitor exists in paths
            if monitor in video_paths:
                self.monitors.get_monitor(monitor).set_wallpaper(video_paths[monitor])
            else:
                self.monitors.get_monitor(monitor).set_wallpaper(video_paths["Default"])

        self._setup_context_menu()  # setup context menu: monitors and video actions

    def _connect_server(self):
        try:
            self.server = SessionBus().get(DBUS_NAME_SERVER)
        except GLib.Error:
            logger.error("[GUI] Couldn't connect to server")

    def _setup_context_menu(self):
        self.contextMenu_monitors = Gtk.Menu()
        self.contextMenu_monitors.show_all()

        for monitor_name, monitor in self.monitors.get_monitors().items():
            item = Gtk.MenuItem(label=_("Set For {monitor}").format(monitor=monitor_name))
            item.connect("activate", self.on_set_as, monitor)
            self.contextMenu_monitors.append(item)

        # add all option
        item = Gtk.MenuItem(label=_("Set For All"))
        item.connect("activate", self.on_set_as, self.all_key)
        self.contextMenu_monitors.append(item)
        if self.lock_supported:
            self.lock_item = Gtk.MenuItem()
            self.lock_item.connect("activate", self.on_set_lock_screen)
            self.contextMenu_monitors.append(self.lock_item)

        self.contextMenu_monitors.append(Gtk.SeparatorMenuItem())
        for label, transpose in (
            (_("Rotate Clockwise"), "clock"),
            (_("Rotate Counter-clockwise"), "cclock"),
        ):
            item = Gtk.MenuItem(label=label)
            item.connect("activate", lambda _item, t=transpose: self.on_rotate(t))
            self.contextMenu_monitors.append(item)
        for label, handler in ((_("AI Upscale"), self.on_upscale), (_("Smooth Loop"), self.on_smooth_loop)):
            item = Gtk.MenuItem(label=label)
            item.connect("activate", handler)
            self.contextMenu_monitors.append(item)

    def _load_config(self):
        self.config = ConfigUtil().load()

    def _save_config(self):
        ConfigUtil().save(self.config)

    @debounce(1)
    def _save_config_delay(self):
        self._save_config()

    def do_startup(self):
        Gtk.Application.do_startup(self)

        actions = [
            (
                "local_video_dir",
                lambda *_: subprocess.run(["xdg-open", os.path.realpath(VIDEO_WALLPAPER_DIR)]),
            ),
            ("local_video_refresh", self._reload_icon_view),
            ("local_video_apply", self.on_local_video_apply),
            ("rotate_clockwise", lambda *_: self.on_rotate("clock")),
            ("rotate_counterclockwise", lambda *_: self.on_rotate("cclock")),
            ("upscale", self.on_upscale),
            ("update", self.on_update),
            ("local_web_page_apply", self.on_local_web_page_apply),
            ("play_pause", self.on_play_pause),
            ("feeling_lucky", self.on_feeling_lucky),
            (
                "config",
                lambda *_: subprocess.run(["xdg-open", os.path.realpath(CONFIG_PATH)]),
            ),
            ("about", self.on_about),
            ("quit", self.on_quit),
        ]

        for action_name, handler in actions:
            action = Gio.SimpleAction.new(action_name, None)
            action.connect("activate", handler)
            self.add_action(action)

        # Buttons for the selected video, left of "Open folder" / "Refresh".
        video_header = self.builder.get_object("image2").get_parent().get_parent()
        for icon_name, tooltip, action_name in (
            ("zoom-in-symbolic", _("AI Upscale to screen size"), "app.upscale"),
            ("object-rotate-right-symbolic", _("Rotate Clockwise"), "app.rotate_clockwise"),
            ("object-rotate-left-symbolic", _("Rotate Counter-clockwise"), "app.rotate_counterclockwise"),
        ):
            button = Gtk.Button.new_from_icon_name(icon_name, Gtk.IconSize.BUTTON)
            button.set_tooltip_text(tooltip)
            button.set_action_name(action_name)
            button.set_valign(Gtk.Align.CENTER)
            video_header.pack_end(button, False, True, 0)
            button.show()

        statefuls = [
            ("mute", self.config[CONFIG_KEY_MUTE], self.on_mute),
            ("autostart", self.is_autostart, self.on_autostart),
            (
                "static_wallpaper",
                self.config[CONFIG_KEY_STATIC_WALLPAPER],
                self.on_static_wallpaper,
            ),
            (
                "pause_when_maximized",
                self.config[CONFIG_KEY_PAUSE_WHEN_MAXIMIZED],
                self.on_pause_when_maximized,
            ),
            (
                "mute_when_maximized",
                self.config[CONFIG_KEY_MUTE_WHEN_MAXIMIZED],
                self.on_mute_when_maximized,
            ),
            ("auto_upscale", self._is_auto_upscale(), self.on_auto_upscale),
            ("lock_screen", self.config.get(CONFIG_KEY_LOCK_SCREEN, False), self.on_lock_screen),
        ]

        for action_name, state, handler in statefuls:
            action = Gio.SimpleAction.new_stateful(
                action_name, None, GLib.Variant.new_boolean(state)
            )
            action.connect("change-state", handler)
            self.add_action(action)

        # Auto-upscale switch and Update button, below the other quick toggles.
        anchor = self.builder.get_object("ToggleMuteWhenMaximized")
        quick_toggles = anchor.get_parent()

        def add_below(above, button):
            quick_toggles.pack_start(button, False, True, 0)
            quick_toggles.reorder_child(button, quick_toggles.child_get_property(above, "position") + 1)
            button.show()

        button = Gtk.ModelButton(text=_("Auto AI upscale new videos"), action_name="app.auto_upscale")
        button.set_tooltip_text(_("Upscale new videos smaller than the screen with Real-ESRGAN (GPU)"))
        add_below(anchor, button)
        if self.lock_supported:
            lock_button = Gtk.ModelButton(
                text=_("Video on lock screen"), action_name="app.lock_screen"
            )
            lock_button.set_tooltip_text(
                _("Play the wallpaper on the lock screen, as a blurred still behind the password")
            )
            add_below(button, lock_button)
            button = lock_button
            if self.config.get(CONFIG_KEY_LOCK_SCREEN, False):  # updates it after an app update
                self._start_lock_extension(True, notify=False)
        if is_flatpak():  # an update installs the release's Flatpak bundle
            self.update_button = Gtk.ModelButton(action_name="app.update")
            add_below(button, self.update_button)
            self._setup_update_dot()
            self._set_update_label(_("Check for updates"))
            threading.Thread(target=self._check_update, args=(False,), daemon=True).start()

        if is_wayland():
            self.builder.get_object("TogglePauseWhenMaximized").set_visible(False)
            self.builder.get_object("ToggleMuteWhenMaximized").set_visible(False)

        if not is_gnome():
            # Disable static wallpaper functionality for non-GNOME DE
            self.builder.get_object("ToggleStaticWallpaper").set_visible(False)
            self.builder.get_object("LabelBlurRadius").set_visible(False)
            self.builder.get_object("SpinBlurRadius").set_visible(False)

        self.icon_view: Gtk.IconView = self.builder.get_object("IconView")
        self.icon_view.set_pixbuf_column(0)
        self.icon_view.set_text_column(1)
        self.icon_view.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.icon_view.connect("button-press-event", self.on_icon_view_button_press)
        self.icon_view.connect("motion-notify-event", self.on_icon_view_motion)
        self.icon_view.connect("leave-notify-event", self.on_icon_view_leave)

        self._reload_all_widgets()

    def do_activate(self):
        if self.window is None:
            self.window: Gtk.ApplicationWindow = self.builder.get_object("ApplicationWindow")
            self.window.set_title("Wallwisp")
            self.window.set_application(self)
            self.window.set_position(Gtk.WindowPosition.CENTER)
        self.window.present()

        if self.server is None:
            self._show_error(_("Couldn't connect to server"))

        if self.config[CONFIG_KEY_FIRST_TIME]:
            self._show_welcome()
            self.config[CONFIG_KEY_FIRST_TIME] = False
            self._save_config()

    def _show_welcome(self):
        # Welcome dialog
        dialog = Gtk.MessageDialog(
            parent=self.window,
            modal=True,
            destroy_with_parent=True,
            text=_("Welcome to Wallwisp 🤗"),
            message_type=Gtk.MessageType.INFO,
            #    secondary_text="You can bring up the Menu by <b>Right click</b> on the desktop",
            secondary_text=_(
                "Quickstart for adding local videos:\n"
                " ・Click the folder icon to open the Wallwisp folder\n"
                " ・Put your videos there\n"
                " ・Click the refresh button"
            ),
            secondary_use_markup=True,
            buttons=Gtk.ButtonsType.OK,
        )
        dialog.run()
        dialog.destroy()

    def _show_message(self, text, secondary_text=None, message_type=Gtk.MessageType.INFO):
        dialog = Gtk.MessageDialog(
            parent=self.window,
            modal=True,
            destroy_with_parent=True,
            text=text,
            message_type=message_type,
            secondary_text=secondary_text,
            buttons=Gtk.ButtonsType.OK,
        )
        dialog.run()
        dialog.destroy()

    def _show_error(self, error):
        self._show_message(_("Oops!"), error, Gtk.MessageType.ERROR)

    def _show_note(self, note):
        self._show_message(note)

    def _show_no_video_selected(self):
        self._show_message(
            _("No Video Selected"), _("There are no video selected.\nPlease choose one first.")
        )

    def on_local_video_apply(self, *_args):
        selected = self.icon_view.get_selected_items()
        if len(selected) != 0:
            self._popup_video_menu()
        else:
            self._show_no_video_selected()

    def _popup_video_menu(self):
        if self.lock_item is not None:
            video_path = self.video_paths[self.icon_view.get_selected_items()[0].get_indices()[0]]
            is_lock = video_path == self.config.get(CONFIG_KEY_LOCK_VIDEO)
            self.lock_item.set_label(
                _("Remove from Lock Screen") if is_lock else _("Set as Lock Screen")
            )
        self.contextMenu_monitors.show_all()
        self.contextMenu_monitors.popup(None, None, None, None, 0, Gtk.get_current_event_time())

    def on_set_as(self, widget, monitor):
        index = self.icon_view.get_selected_items()[0].get_indices()[0]
        video_path = self.video_paths[index]
        logger.info(f"[GUI] Local Video Set To {video_path} For Monitor {monitor}")
        self.config[CONFIG_KEY_MODE] = MODE_VIDEO
        paths = self.config[CONFIG_KEY_DATA_SOURCE] if not None else []
        # all option
        if monitor == self.all_key:
            for name, monitor in self.monitors.get_monitors().items():
                paths[name] = video_path
                monitor.set_wallpaper(video_path)
        else:
            paths[monitor.name] = video_path
            self.monitors.get_monitor(monitor.name).set_wallpaper(video_path)

        # also update the Default video
        paths["Default"] = video_path
        self.config[CONFIG_KEY_DATA_SOURCE] = paths
        self._save_config()
        if self.server is not None:
            self.server.video(video_path, monitor.name)

    def on_set_lock_screen(self, *_args):
        video_path = self._selected_video()
        if video_path is None:
            return
        previous = self.config.get(CONFIG_KEY_LOCK_VIDEO)
        self.config[CONFIG_KEY_LOCK_VIDEO] = "" if video_path == previous else video_path
        logger.info(f"[GUI] Lock screen video: {self.config[CONFIG_KEY_LOCK_VIDEO]}")
        self._save_config()
        for path in (previous, video_path):
            self._refresh_label(path)
        action = self.lookup_action("lock_screen")
        if self.config[CONFIG_KEY_LOCK_VIDEO] and not action.get_state():
            action.change_state(GLib.Variant.new_boolean(True))

    def _selected_video(self):
        selected = self.icon_view.get_selected_items()
        if not selected:
            self._show_no_video_selected()
            return None
        return self.video_paths[selected[0].get_indices()[0]]

    def on_rotate(self, transpose):
        video_path = self._selected_video()
        if video_path is None or video_path in self.busy:
            return
        logger.info(f"[GUI] Rotate {transpose}: {video_path}")
        progress = self._progress(video_path, _("rotating {pct}%"))
        self._start_job(video_path, _("rotating…"), rotate_video, video_path, transpose, progress)

    def on_upscale(self, *_args):
        video_path = self._selected_video()
        if video_path is None or video_path in self.busy:
            return
        if REALESRGAN_BIN is None:
            self._show_error(_("Real-ESRGAN (realesrgan-ncnn-vulkan) is not installed."))
            return
        self._start_upscale(video_path, auto=False)

    def on_smooth_loop(self, *_args):
        video_path = self._selected_video()
        if video_path is None or video_path in self.busy:
            return
        logger.info(f"[GUI] Smooth loop: {video_path}")

        def job():
            plan = analyze_loop(video_path)
            if plan is None:
                return _("{name} already loops smoothly.").format(name=os.path.basename(video_path))
            smooth_loop_video(video_path, plan, self._progress(video_path, _("smoothing loop {pct}%")))

        self._start_job(video_path, _("checking loop…"), job)

    def _screen_size(self):
        """Largest monitor size in device pixels."""
        display = Gdk.Display.get_default()
        sizes = []
        for i in range(display.get_n_monitors()):
            monitor = display.get_monitor(i)
            rect, scale = monitor.get_geometry(), monitor.get_scale_factor()
            sizes.append((rect.width * scale, rect.height * scale))
        return max(sizes, key=lambda s: s[0] * s[1])

    def _start_upscale(self, video_path, auto):
        if video_path in self.busy:  # queued twice by overlapping scans
            return False
        logger.info(f"[GUI] Upscale (auto={auto}): {video_path}")
        screen_width, screen_height = self._screen_size()

        def job():
            with self.upscale_lock:  # one GPU job at a time
                apps = gpu_compute_apps() if auto else []
                if apps:
                    logger.info(f"[GUI] GPU in use by {apps}, auto upscale postponed: {video_path}")
                    return
                upscale_video(
                    video_path,
                    screen_width,
                    screen_height,
                    progress=self._progress(video_path, _("upscaling {pct}%")),
                )

        self._start_job(video_path, _("waiting to upscale…"), job)
        return False

    def _auto_scan(self, video_paths, screen_width, screen_height):
        """Queue every landscape video smaller than the screen for AI upscaling.

        Portrait videos are skipped: they are usually sideways and get picked up once rotated.
        """
        if REALESRGAN_BIN is None or gpu_compute_apps():
            return
        for video_path in video_paths:
            try:
                if video_path in self.busy or (video_path, os.path.getmtime(video_path)) in self.failed:
                    continue
                info = probe_video(video_path)
                width, height = int(info["width"]), int(info["height"])
            except (OSError, subprocess.CalledProcessError, KeyError, ValueError):
                continue
            if width >= height and (width < screen_width or height < screen_height):
                GLib.idle_add(self._start_upscale, video_path, True)

    def _start_job(self, video_path, status, func, *args):
        self.busy[video_path] = status
        self._set_status(video_path, status)
        self.hold()  # finish in the background if the window is closed
        thread = threading.Thread(target=self._job_worker, args=(video_path, func, args))
        thread.daemon = True
        thread.start()

    def _job_worker(self, video_path, func, args):
        """Run a job; a string it returns is shown to the user as a note (nothing was changed)."""
        error, note = None, None
        try:
            note = func(*args)
        except subprocess.CalledProcessError as e:
            error = "\n".join((e.stderr or "").strip().splitlines()[-3:]) or str(e)
        except Exception as e:  # report anything, so the job always releases its video
            error = str(e)
        GLib.idle_add(self._on_job_done, video_path, error, note)

    def _on_job_done(self, video_path, error, note):
        del self.busy[video_path]
        self.release()
        if note:
            self._reload_icon_view()
            self._show_note(note)
            return False
        if error:
            if os.path.isfile(video_path):  # don't auto-retry this version of the file
                self.failed.add((video_path, os.path.getmtime(video_path)))
            self._reload_icon_view()
            self._show_error(
                _("Failed to process {name}:\n{error}").format(
                    name=os.path.basename(video_path), error=error
                )
            )
            return False
        self._reload_icon_view()
        # Restart the player if the changed video is on screen now.
        config = ConfigUtil().load()
        if (
            self.server is not None
            and config[CONFIG_KEY_MODE] == MODE_VIDEO
            and video_path in config[CONFIG_KEY_DATA_SOURCE].values()
        ):
            self.server.reload()
        return False

    def _progress(self, video_path, status):
        """Callback for job threads: show `status` (with a {pct} field) in the video's label."""
        return lambda pct: GLib.idle_add(self._set_status, video_path, status.format(pct=pct))

    def _set_status(self, video_path, status):
        if video_path not in self.busy:
            return False
        self.busy[video_path] = status
        self._refresh_label(video_path)
        return False

    def _refresh_label(self, video_path):
        if video_path in self.video_paths:
            self.icon_view.get_model()[self.video_paths.index(video_path)][1] = self._video_label(
                video_path
            )

    def _video_label(self, video_path):
        name = os.path.basename(video_path)
        if self.lock_supported and video_path == self.config.get(CONFIG_KEY_LOCK_VIDEO):
            name = _("{name} (lock screen)").format(name=name)
        if video_path in self.busy:
            return _("{name} ({status})").format(name=name, status=self.busy[video_path])
        return name

    def on_local_web_page_apply(self, *_args):
        file_chooser: Gtk.FileChooserButton = self.builder.get_object("FileChooser")
        choose: Gio.File = file_chooser.get_file()
        if choose is None:
            self._show_error(_("Please choose a HTML file"))
            return
        file_path = choose.get_path()
        logger.info(f"[GUI] Local Webpage: {file_path}")
        self.config[CONFIG_KEY_MODE] = MODE_WEBPAGE
        self.config[CONFIG_KEY_DATA_SOURCE]["Default"] = (
            file_path  #! we dont want to break the config, webpage and stream modes will kept in Default source
        )
        self._save_config()
        if self.server is not None:
            self.server.webpage(choose.get_path())

    def on_play_pause(self, *_):
        if self.server is None:
            return
        prev_state = self.server.is_paused_by_user
        self.server.is_paused_by_user = not prev_state
        if not prev_state:
            self.server.pause_playback()
        else:
            self.server.start_playback()

    def on_feeling_lucky(self, *_):
        if self.server is not None:
            self.server.feeling_lucky()

    def set_mute_toggle_icon(self):
        toggle_icon: Gtk.Image = self.builder.get_object("ToggleMuteIcon")
        volume, is_mute = self.config[CONFIG_KEY_VOLUME], self.config[CONFIG_KEY_MUTE]
        if volume == 0 or is_mute:
            icon_name = "audio-volume-muted-symbolic"
        elif volume < 30:
            icon_name = "audio-volume-low-symbolic"
        elif volume < 60:
            icon_name = "audio-volume-medium-symbolic"
        else:
            icon_name = "audio-volume-high-symbolic"
        toggle_icon.set_from_icon_name(icon_name=icon_name, size=0)

    def set_scale_volume_sensitive(self):
        scale = self.builder.get_object("ScaleVolume")
        if self.config[CONFIG_KEY_MUTE]:
            scale.set_sensitive(False)
        else:
            scale.set_sensitive(True)

    def set_spin_blur_radius_sensitive(self):
        spin = self.builder.get_object("SpinBlurRadius")
        if self.config[CONFIG_KEY_STATIC_WALLPAPER]:
            spin.set_sensitive(True)
        else:
            spin.set_sensitive(False)

    def on_volume_changed(self, adjustment):
        self.config[CONFIG_KEY_VOLUME] = int(adjustment.get_value())
        logger.info(f"[GUI] Volume: {self.config[CONFIG_KEY_VOLUME]}")
        self._save_config_delay()
        if self.server is not None:
            self.server.volume = self.config[CONFIG_KEY_VOLUME]
        self.set_mute_toggle_icon()

    def on_blur_radius_changed(self, adjustment):
        self.config[CONFIG_KEY_BLUR_RADIUS] = int(adjustment.get_value())
        logger.info(f"[GUI] Blur radius: {self.config[CONFIG_KEY_BLUR_RADIUS]}")
        self._save_config_delay()
        if self.server is not None:
            self.server.blur_radius = self.config[CONFIG_KEY_BLUR_RADIUS]

    def on_mute(self, action, state):
        action.set_state(state)
        self.config[CONFIG_KEY_MUTE] = bool(state)
        logger.info(f"[GUI] {action.get_name()}: {state}")
        self._save_config()
        if self.server is not None:
            self.server.is_mute = self.config[CONFIG_KEY_MUTE]
        self.set_mute_toggle_icon()
        self.set_scale_volume_sensitive()

    def on_autostart(self, action, state):
        action.set_state(state)
        self.is_autostart = bool(state)
        logger.info(f"[GUI] {action.get_name()}: {state}")
        setup_autostart(state)

    def on_static_wallpaper(self, action, state):
        action.set_state(state)
        self.config[CONFIG_KEY_STATIC_WALLPAPER] = bool(state)
        logger.info(f"[GUI] {action.get_name()}: {state}")
        self._save_config()
        if self.server is not None:
            self.server.is_static_wallpaper = self.config[CONFIG_KEY_STATIC_WALLPAPER]
        self.set_spin_blur_radius_sensitive()

    def on_pause_when_maximized(self, action, state):
        action.set_state(state)
        self.config[CONFIG_KEY_PAUSE_WHEN_MAXIMIZED] = bool(state)
        logger.info(f"[GUI] {action.get_name()}: {state}")
        self._save_config()
        if self.server is not None:
            self.server.is_pause_when_maximized = self.config[CONFIG_KEY_PAUSE_WHEN_MAXIMIZED]

    def _is_auto_upscale(self):
        return self.config.get(CONFIG_KEY_AUTO_UPSCALE, True)

    def on_auto_upscale(self, action, state):
        action.set_state(state)
        self.config[CONFIG_KEY_AUTO_UPSCALE] = bool(state)
        logger.info(f"[GUI] {action.get_name()}: {state}")
        self._save_config()
        if state:
            self._reload_icon_view()  # upscale what was skipped while it was off

    def on_lock_screen(self, action, state):
        action.set_state(state)
        self.config[CONFIG_KEY_LOCK_SCREEN] = bool(state)
        logger.info(f"[GUI] {action.get_name()}: {state}")
        self._save_config()
        self._start_lock_extension(bool(state), notify=True)

    def _start_lock_extension(self, enabled, notify):
        threading.Thread(
            target=self._set_lock_extension, args=(enabled, notify), daemon=True
        ).start()

    def _set_lock_extension(self, enabled, notify):
        restart, error = False, None
        try:
            restart = set_lock_extension(enabled)
        except subprocess.CalledProcessError as e:
            error = (e.stderr or "").strip() or str(e)
        except (GLib.Error, OSError, ValueError) as e:
            error = str(e)
        if error:
            logger.error(f"[GUI] Lock screen extension: {error}")
        if notify:
            GLib.idle_add(self._on_lock_extension_set, restart, error)

    def _on_lock_extension_set(self, restart, error):
        if error:
            self._show_error(
                _("Couldn't set up the lock screen video:\n{error}").format(error=error)
            )
        elif restart:
            self._show_message(
                _("Restart GNOME Shell to finish"),
                _("Press Alt+F2, type r and press Enter. On Wayland, log out and back in instead."),
            )
        return False

    def on_mute_when_maximized(self, action, state):
        action.set_state(state)
        self.config[CONFIG_KEY_MUTE_WHEN_MAXIMIZED] = bool(state)
        logger.info(f"[GUI] {action.get_name()}: {state}")
        self._save_config()
        if self.server is not None:
            self.server.is_mute_when_maximized = self.config[CONFIG_KEY_MUTE_WHEN_MAXIMIZED]

    def on_about(self, *_):
        self.builder.add_from_resource(APP_UI_RESOURCE_PATH)
        about_dialog: Gtk.AboutDialog = self.builder.get_object("AboutDialog")
        about_dialog.set_transient_for(self.window)
        about_dialog.set_version(self.version)
        about_dialog.set_modal(True)
        about_dialog.present()

    def _check_url(self, url):
        # Check if the url is valid
        try:
            response = requests.get(url)
        except requests.exceptions.RequestException as e:
            logger.error(f"[GUI] Failed to access {url}. Error:\n{e}")
            self._show_error(_("Failed to access {url}. Error:\n{error}").format(url=url, error=e))
            return False
        if response.status_code >= 400:
            logger.error(f"[GUI] Failed to access {url}. Error code: {response.status_code}")
            self._show_error(
                _("Failed to access {url}. Error code: {code}").format(
                    url=url, code=response.status_code
                )
            )
            return False
        return True

    def _check_yt_dlp(self, raw_url):
        # Check if the url is valid (yt_dlp)
        try:
            with yt_dlp.YoutubeDL({"noplaylist": True}) as ydl:
                ydl.extract_info(raw_url, download=False)
        except yt_dlp.utils.DownloadError as e:
            s = " ".join(str(e).split(" ")[1:])
            logger.error(f"[GUI] Failed to stream {raw_url}. Error:\n{s}")
            self._show_error(
                _("Failed to stream {url}. Error:\n{error}").format(url=raw_url, error=s)
            )
            return False
        return True

    def on_streaming_activate(self, entry: Gtk.Entry, *_):
        url = entry.get_text()
        if not self._check_yt_dlp(url):
            return
        logger.info(f"[GUI] Streaming: {url}")
        self.config[CONFIG_KEY_MODE] = MODE_STREAM
        self.config[CONFIG_KEY_DATA_SOURCE]["Default"] = (
            url  #! we dont want to break the config, webpage and stream modes will kept in Default source
        )
        self._save_config()
        if self.server is not None:
            self.server.stream(url)

    def on_web_page_activate(self, entry: Gtk.Entry, *_):
        url = entry.get_text()
        if not self._check_url(url):
            return
        logger.info(f"[GUI] Webpage: {url}")
        self.config[CONFIG_KEY_MODE] = MODE_WEBPAGE
        self.config[CONFIG_KEY_DATA_SOURCE]["Default"] = (
            url  #! we dont want to break the config, webpage and stream modes will kept in Default source
        )
        self._save_config()
        if self.server is not None:
            self.server.webpage(url)

    def on_icon_view_button_press(self, widget, event):
        if event.button == Gdk.BUTTON_SECONDARY:  # Right click
            path_info = widget.get_path_at_pos(event.x, event.y)
            if path_info is not None:
                tree_path = Gtk.TreePath(path_info[0])
                self.icon_view.grab_focus()
                widget.select_path(tree_path)
                self._popup_video_menu()
                return True
        return False

    def _setup_update_dot(self):
        """Red dot on the ☰ button, shown while an update is available."""
        menu_button = self.builder.get_object("menubutton1")
        icon = menu_button.get_child()
        menu_button.remove(icon)
        overlay = Gtk.Overlay()
        overlay.add(icon)
        self.update_dot = Gtk.Box(halign=Gtk.Align.END, valign=Gtk.Align.START, no_show_all=True)
        self.update_dot.get_style_context().add_class("update-dot")
        overlay.add_overlay(self.update_dot)
        menu_button.add(overlay)
        overlay.show()
        css = Gtk.CssProvider()
        css.load_from_data(
            f".update-dot {{ background-color: {UPDATE_DOT_COLOR}; border-radius: 50%;"
            " min-width: 8px; min-height: 8px; }".encode()
        )
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

    def _set_update_label(self, text, dot=False):
        label = GLib.markup_escape_text(text)
        if dot:
            label += f' <span foreground="{UPDATE_DOT_COLOR}">●</span>'
        self.update_button.set_property("text", label)
        self.update_button.set_property("use-markup", True)  # setting the text turns markup off
        self.update_dot.set_visible(dot)
        return False

    def on_update(self, *_args):
        if self.update_tag is None:
            self._set_update_label(_("Checking for updates…"))
            threading.Thread(target=self._check_update, args=(True,), daemon=True).start()
        elif self.busy:
            self._show_message(_("Wait for the running video jobs to finish, then update."))
        else:
            self.lookup_action("update").set_enabled(False)
            self.hold()  # finish even if the window is closed
            threading.Thread(target=self._install_update, daemon=True).start()

    def _check_update(self, manual):
        tag, error = None, None
        try:
            latest = latest_release_tag()
            if parse_version(latest) > parse_version(self.version):
                tag = latest
        except (requests.RequestException, KeyError, ValueError) as e:
            error = str(e)
        GLib.idle_add(self._on_update_checked, tag, error, manual)

    def _on_update_checked(self, tag, error, manual):
        self.update_tag = tag
        if tag:
            self._set_update_label(_("Update to {version}").format(version=tag), dot=True)
        else:
            self._set_update_label(_("Check for updates"))
        if manual and error:
            self._show_error(_("Couldn't check for updates:\n{error}").format(error=error))
        elif manual and not tag:
            self._show_message(_("Wallwisp {version} is the latest version.").format(version=self.version))
        return False

    def _install_update(self):
        error = None
        try:
            with tempfile.TemporaryDirectory(dir=GLib.get_user_cache_dir()) as tmp_dir:
                bundle = os.path.join(tmp_dir, UPDATE_BUNDLE)
                download_update(
                    self.update_tag,
                    bundle,
                    lambda pct: GLib.idle_add(
                        self._set_update_label, _("Downloading update… {pct}%").format(pct=pct)
                    ),
                )
                GLib.idle_add(self._set_update_label, _("Installing update…"))
                install_update(bundle)
            relaunch_when_closed()
        except subprocess.CalledProcessError as e:
            error = (e.stderr or "").strip() or str(e)
        except (requests.RequestException, OSError, ValueError) as e:
            error = str(e)
        GLib.idle_add(self._on_update_installed, error)

    def _on_update_installed(self, error):
        self.release()
        if error is None:
            self.on_quit()  # the relauncher starts the new version once this one has exited
            return False
        self.lookup_action("update").set_enabled(True)
        self._set_update_label(_("Update to {version}").format(version=self.update_tag), dot=True)
        self._show_error(_("Update failed:\n{error}").format(error=error))
        return False

    def on_icon_view_motion(self, widget, event):
        tree_path = widget.get_path_at_pos(event.x, event.y)
        idx = tree_path.get_indices()[0] if tree_path else None
        if idx != self.hover_idx:
            self._stop_preview()
            self.hover_idx = idx
            if idx is not None:
                self.hover_timer = GLib.timeout_add(PREVIEW_HOVER_DELAY_MS, self._start_preview)
        return False

    def on_icon_view_leave(self, *_args):
        self._stop_preview()
        self.hover_idx = None
        return False

    def _start_preview(self):
        self.hover_timer = 0
        still = self.icon_view.get_model()[self.hover_idx][0]
        try:
            self.preview = VideoPreview(
                self.video_paths[self.hover_idx], still.get_width(), still.get_height(), self._show_preview_frame
            )
        except OSError as e:
            logger.debug("[Preview] %s", e)
        return False

    def _show_preview_frame(self, preview, pixbuf):
        if preview is self.preview:
            row = self.icon_view.get_model()[self.hover_idx]
            if row[0] is not self.preview_shown:  # first frame, or the thumbnail loaded meanwhile
                self.preview_still = row[0]
            row[0] = self.preview_shown = pixbuf
        return False

    def _stop_preview(self):
        if self.hover_timer:
            GLib.source_remove(self.hover_timer)
            self.hover_timer = 0
        if self.preview is not None:
            self.preview.stop()
            self.preview = None
        if self.preview_shown is not None:
            row = self.icon_view.get_model()[self.hover_idx]
            if row[0] is self.preview_shown:
                row[0] = self.preview_still
            self.preview_shown = None

    def on_quit(self, *_):
        if self.server is not None:
            try:
                self.server.quit()
            except GLib.Error:
                # Ignore NoReply error
                pass
        self.quit()

    def _reload_all_widgets(self):
        self._reload_icon_view()
        self.set_mute_toggle_icon()
        self.set_scale_volume_sensitive()
        self.set_spin_blur_radius_sensitive()
        toggle_mute: Gtk.ToggleButton = self.builder.get_object("ToggleMute")
        toggle_mute.set_state = self.config[CONFIG_KEY_MUTE]

        scale_volume: Gtk.Scale = self.builder.get_object("ScaleVolume")
        adjustment_volume: Gtk.Adjustment = self.builder.get_object("AdjustmentVolume")
        # Temporary block signal
        adjustment_volume.handler_block_by_func(self.on_volume_changed)
        scale_volume.set_value(self.config[CONFIG_KEY_VOLUME])
        adjustment_volume.handler_unblock_by_func(self.on_volume_changed)

        spin_blur_radius: Gtk.Scale = self.builder.get_object("SpinBlurRadius")
        adjustment_blur: Gtk.Adjustment = self.builder.get_object("AdjustmentBlur")
        # Temporary block signal
        adjustment_blur.handler_block_by_func(self.on_blur_radius_changed)
        spin_blur_radius.set_value(self.config[CONFIG_KEY_BLUR_RADIUS])
        adjustment_blur.handler_unblock_by_func(self.on_blur_radius_changed)

        toggle_mute: Gtk.ToggleButton = self.builder.get_object("ToggleAutostart")
        toggle_mute.set_state = self.is_autostart

    def _reload_icon_view(self, *_):
        self._stop_preview()
        self.hover_idx = None
        self.video_paths = get_video_paths()
        list_store = Gtk.ListStore(GdkPixbuf.Pixbuf, str)
        self.icon_view.set_model(list_store)
        for idx, video_path in enumerate(self.video_paths):
            pixbuf = Gtk.IconTheme().get_default().load_icon("video-x-generic", THUMBNAIL_HEIGHT, 0)
            list_store.append([pixbuf, self._video_label(video_path)])
            thread = threading.Thread(target=get_thumbnail, args=(video_path, list_store, idx))
            thread.daemon = True
            thread.start()
        if self._is_auto_upscale():
            thread = threading.Thread(
                target=self._auto_scan, args=(list(self.video_paths), *self._screen_size())
            )
            thread.daemon = True
            thread.start()


def _find_gresource(pkgdatadir):
    """Locate wallwisp.gresource: the launcher-provided prefix first, then the
    standard XDG data dirs (so `python -m wallwisp` works for any install)."""
    candidates = [os.path.join(pkgdatadir, "wallwisp.gresource")]
    candidates += [
        os.path.join(d, "wallwisp", "wallwisp.gresource")
        for d in (GLib.get_user_data_dir(), *GLib.get_system_data_dirs())
    ]
    return next((c for c in candidates if os.path.isfile(c)), None)


def main(version="devel", pkgdatadir="/usr/share/wallwisp", localedir="/usr/share/locale"):
    init_translations(localedir)
    gresource = _find_gresource(pkgdatadir)
    if gresource is None:
        logger.error("[GUI] Couldn't find wallwisp.gresource. Is Wallwisp installed?")
        return
    Gio.Resource.load(gresource)._register()
    Gtk.IconTheme.get_default().add_resource_path("/io/github/adwaidsuresh123/Wallwisp/icons")

    app = ControlPanel(version)
    app.run(sys.argv)


if __name__ == "__main__":
    main()
