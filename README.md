<p align="center"><img src="res/wallwisp.svg" width="192"></p>

<h1 align="center">Wallwisp</h1>

<p align="center">Live video wallpapers for Linux, with AI upscaling, rotation and smooth loops.</p>

![Wallwisp choosing a video wallpaper](res/screenshot-1.png)

## Features

New in Wallwisp:

- **AI upscaling.** Videos smaller than your screen are upscaled once with [Real-ESRGAN](https://github.com/xinntao/Real-ESRGAN) on your GPU (Vulkan), so they stay sharp. Automatic for new videos (can be switched off in the menu) or on demand with the 🔍 button. It waits while another program is using the GPU.
- **Rotate** sideways videos clockwise or counter-clockwise.
- **Smooth Loop.** Right-click a video and choose *Smooth Loop*: black frames at the ends are trimmed and the end is crossfaded into the start, so the loop has no visible jump.
- **Silent playback.** Wallpapers play without sound, which also removes the short freeze at the loop point.
- **Hover previews.** Rest the pointer on a video and its thumbnail plays it, looped, until you move away.
- **In-app updates.** A red dot on the ☰ button means a new release is out; *Update* in that menu installs it and restarts Wallwisp.

Inherited from Hidamari:

- Autostart after login
- Pause when a window is maximized or full screen (X11)
- Blurred still frame applied as the GNOME background
- Hardware-accelerated decoding (VLC)
- Multi-monitor support
- Streams (yt-dlp) and web pages as wallpapers
- "I'm feeling lucky" random wallpaper

## Install

Wallwisp is a Flatpak. Download `wallwisp.flatpak` from the [latest release](https://github.com/AdwaidSuresh123/wallwisp/releases/latest), then run:

```bash
flatpak install --user wallwisp.flatpak
```

The GNOME runtime it needs comes from [Flathub](https://flatpak.org/setup/), so set that up first if you haven't.

Wallwisp checks for a new release each time you open its window. When one is out, a red dot appears on the ☰ button: choose **Update** in that menu and Wallwisp downloads, installs and restarts itself.

Versions before 1.2.0 have no Update button. Update those once from a terminal, then choose *Quit Wallwisp* in the ☰ menu and open Wallwisp again:

```bash
cd /tmp && curl -fL --retry 3 -O https://github.com/AdwaidSuresh123/wallwisp/releases/latest/download/wallwisp.flatpak -O https://github.com/AdwaidSuresh123/wallwisp/releases/latest/download/wallwisp.flatpak.sha256 && sha256sum -c wallwisp.flatpak.sha256 && flatpak install --user -y wallwisp.flatpak
```

If the wallpaper stops shortly after you close Wallwisp's window, allow it to run in the background:

```bash
flatpak permission-set background background io.github.adwaidsuresh123.Wallwisp yes
```

## Use

1. Click the folder button and put your videos in `~/Videos/Wallwisp`, then click Refresh.
2. Select a video and click **Apply**.
3. Right-click a video for **Rotate**, **AI Upscale** and **Smooth Loop**. The ☰ menu has the other options, including autostart and automatic upscaling.

Processing (rotate, upscale, smooth) replaces the video file with the new version. Keep your originals somewhere else if you want them.

## Build from source

```bash
git clone --recurse-submodules https://github.com/AdwaidSuresh123/wallwisp.git
cd wallwisp
flatpak install --user flathub org.gnome.Sdk//50 org.flatpak.Builder
flatpak run --command=flatpak-builder org.flatpak.Builder --force-clean --repo=.flatpak/repo \
  build-flatpak pkgs/flatpak/io.github.adwaidsuresh123.Wallwisp.json
flatpak build-bundle .flatpak/repo wallwisp.flatpak io.github.adwaidsuresh123.Wallwisp
flatpak install --user wallwisp.flatpak
```

Install with your system's `flatpak` as above rather than with `--install` inside the Builder app: from inside its sandbox the launcher path can end up wrong and the app won't appear in your app menu.

See [docs/dev.md](docs/dev.md) for development notes.

## Credits and license

Wallwisp is a fork of [Hidamari](https://github.com/jeffshee/hidamari) by [Jeff Shee](https://github.com/jeffshee) and its [contributors](https://github.com/jeffshee/hidamari/graphs/contributors). Thank you!

Changes from Hidamari 3.7, made by Adwaid Suresh in November 2026: new name and logo, AI upscaling, rotation, Smooth Loop, silent playback, hover previews, in-app updates, and related fixes.

Wallwisp is free software under the [GNU General Public License v3.0 or later](COPYING).

Bundled components:

| Component | License |
|---|---|
| [Real-ESRGAN](https://github.com/xinntao/Real-ESRGAN) models | BSD-3-Clause |
| [Real-ESRGAN-ncnn-vulkan](https://github.com/xinntao/Real-ESRGAN-ncnn-vulkan) | MIT |
| [ncnn](https://github.com/Tencent/ncnn) | BSD-3-Clause |
| [glslang](https://github.com/KhronosGroup/glslang) | BSD-3-Clause, BSD-2-Clause, MIT, Apache-2.0 |
| [libwebp](https://chromium.googlesource.com/webm/libwebp) | BSD-3-Clause |
| [VLC](https://www.videolan.org/) (libVLC) | LGPL-2.1-or-later |

Some interface icons are by [Freepik](https://www.freepik.com) from [Flaticon](https://www.flaticon.com).
