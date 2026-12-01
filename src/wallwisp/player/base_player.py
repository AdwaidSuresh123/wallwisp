import logging
import multiprocessing as mp
import sys
from abc import abstractmethod

import gi
import setproctitle

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, Gtk
from pydbus import SessionBus

from wallwisp.commons import DBUS_NAME_PLAYER, LOGGER_NAME, PROJECT
from wallwisp.utils import gnome_desktop_icon_workaround

logger = logging.getLogger(LOGGER_NAME)

APP_ID = f"{PROJECT}.player"


class DummyWindow(Gtk.ApplicationWindow):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)


class BasePlayer(Gtk.Application):
    """
    <node>
    <interface name='io.github.adwaidsuresh123.wallwisp.player'>
        <property name="mode" type="s" access="read"/>
        <property name="data_source" type="s" access="readwrite"/>
        <property name="volume" type="i" access="readwrite"/>
        <property name="is_mute" type="b" access="readwrite"/>
        <property name="is_playing" type="b" access="read"/>
        <method name='pause_playback'/>
        <method name='start_playback'/>
        <method name='quit_player'/>
    </interface>
    </node>
    """

    def __init__(self, *args, **kwargs):
        super().__init__(
            *args, application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE, **kwargs
        )
        setproctitle.setproctitle(mp.current_process().name)
        self.windows = dict()
        # Windows of monitors that went away, by model. A monitor waking from sleep can
        # reconnect; its old window comes back instead of a new one restarting the video.
        self.detached = dict()
        self._monitor_detect()

    def _monitor_detect(self):
        display = Gdk.Display.get_default()
        screen = display.get_default_screen()

        for i in range(display.get_n_monitors()):
            monitor = display.get_monitor(i)
            if monitor not in self.windows:
                self.windows[monitor] = None

        screen.connect("size-changed", self._on_size_changed)
        display.connect("monitor-added", self._on_monitor_added)
        display.connect("monitor-removed", self._on_monitor_removed)

    def new_window(self, gdk_monitor):
        # Override here for different window
        # NOTE: Don't forget to set the application=self, otherwise the application will quit immediately lol
        return DummyWindow(application=self)

    @staticmethod
    def _fit(window, monitor):
        rect = monitor.get_geometry()
        window.set_size_request(rect.width, rect.height)
        window.move(rect.x, rect.y)

    def _on_size_changed(self, *args):
        logger.info("[Player] size-changed")
        for monitor, window in self.windows.items():
            if window:
                self._fit(window, monitor)

    def _on_monitor_added(self, _, gdk_monitor, *args):
        logger.info("[Player] monitor-added")
        if gdk_monitor.get_model() is None:  # GDK's stand-in while no output is on
            return
        window = self.detached.pop(gdk_monitor.get_model(), None)
        if window:
            self._fit(window, gdk_monitor)
            self.windows[gdk_monitor] = window
            return
        self.windows[gdk_monitor] = None
        self.do_activate()

    def _on_monitor_removed(self, _, gdk_monitor, *args):
        logger.info("[Player] monitor-removed")
        window = self.windows.pop(gdk_monitor, None)
        if window:
            self.detached[gdk_monitor.get_model()] = window

    def do_startup(self):
        Gtk.Application.do_startup(self)

    def new_desktop_window(self, monitor, x, y):
        """A desktop-type window of `monitor`'s size at x, y."""
        window = self.new_window(monitor)
        window.set_type_hint(Gdk.WindowTypeHint.DESKTOP)
        rect = monitor.get_geometry()
        window.set_size_request(rect.width, rect.height)
        window.move(x, y)
        return window

    def do_activate(self):
        for monitor in self.windows:
            if not self.windows[monitor]:
                rect = monitor.get_geometry()
                self.windows[monitor] = self.new_desktop_window(monitor, rect.x, rect.y)
            self.windows[monitor].present()
        # Workaround for DING extension
        gnome_desktop_icon_workaround()

    @property
    @abstractmethod
    def mode(self):
        pass

    @property
    @abstractmethod
    def data_source(self):
        pass

    @data_source.setter
    def data_source(self, data_source):
        pass

    @property
    @abstractmethod
    def volume(self):
        pass

    @volume.setter
    def volume(self, volume):
        pass

    @property
    @abstractmethod
    def is_mute(self):
        pass

    @is_mute.setter
    def is_mute(self, is_mute):
        pass

    @property
    @abstractmethod
    def is_playing(self):
        pass

    @abstractmethod
    def pause_playback(self):
        pass

    @abstractmethod
    def start_playback(self):
        pass

    def quit_player(self):
        self.quit()


def main():
    bus = SessionBus()
    app = BasePlayer()
    try:
        bus.publish(DBUS_NAME_PLAYER, app)
    except RuntimeError as e:
        logger.error(e)
    app.run(sys.argv)


if __name__ == "__main__":
    main()
