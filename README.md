# VibePlayer

A sleek dark video player and clip trimmer. Play it, trim it, layer images on it, share it.

Built with Python, PyQt6, VLC and FFmpeg.

## Features

### Player
- Plays MP4, MKV, MOV, AVI, WebM and more
- Resumes videos where you left off
- Speed control from 0.5x to 2x, frame stepping and volume control
- Audio track and subtitle selection, plus loading your own subtitle or audio files
- Screenshots of the current frame
- Fullscreen, and next/previous video in the same folder
- Click to play or pause, double-click for fullscreen, scroll for volume

### Trimming
- Filmstrip timeline with draggable start and end handles
- Drag the top bar to move the whole selection
- Type exact start and end times
- Play or loop the selected clip
- Separate volume sliders for the clip's own sound and the music you add
- Asks "Are you sure?" before you close the app or go back to the library with edits that haven't been exported

### Image layers
Stack as many images (PNG, JPG, WebP, BMP) on top of your video as you like: logos, stickers, watermarks, captions made in another app.

- Click **Add image** (or the "+" lane under the timeline) and pick one or several files
- Each layer gets its own lane on the timeline: drag the bar to move it in time, drag its edges to change when it appears and disappears
- Edit right on the video:
  - drag the image to move it, with snapping to the center and edges and guide lines
  - drag a corner handle to resize (aspect ratio stays locked), or scroll over it
  - double-click for exact start, length, size, position and opacity, plus quick "Move to" spots (corners, center)
  - right-click for change image, duplicate, bring forward, send backward and remove
- Press **Del** to remove the selected layer
- Layers are burned into video and GIF exports, and follow your 9:16 / 1:1 crop. They are skipped for audio-only formats
- Layers belong to the current edit and reset when you open another video

### Export
- MP4 (H.264 or H.265), MOV, MKV, WebM, GIF, MP3, M4A and WAV
- Quality presets, including maximum 10 MB and 25 MB targets
- Original, vertical 9:16 or square 1:1 frame
- Mute the original sound, or add audio: mix it in, replace the original or keep it as a separate track
- Image layers included automatically (the export dialog shows how many)
- Progress bar with cancel, then copy the file or show it in its folder

### Library
- "Your edits", "Recent" and "Folders" tabs with thumbnails and search
- Create your own folders, color code them and drag clips into them
- Box-select or Ctrl+click several files to move, remove or delete them together
- Screenshots tab, with a popup after each capture
- Add video folders from your PC, grouped by folder
- Click a folder's name to collapse or expand it
- Right-click a folder's name to open its location or delete it (asks twice, uses the Recycle Bin)
- Remove videos from Recent to forget them without deleting the file (opening one again adds it back)
- Delete to the Recycle Bin, with a confirmation
- Drag and drop videos or folders onto the window

### Custom shortcuts
Press **H** or **F1** (or click "Shortcuts" in the top bar) to see every shortcut and change it: click a key, then press the one you want. Combinations like `Shift+F` work. If a key is already taken the two actions swap, and **Reset to defaults** puts everything back. Your choices are saved, and the button tooltips update to match.

## Default shortcuts

| Key | Action |
| --- | --- |
| Space | Play / pause |
| Left / Right | Seek 5 seconds |
| , / . | Step one frame |
| 0 - 9 | Jump to 0% - 90% (fixed) |
| I / O | Set clip start / end |
| L | Loop the clip |
| E | Export |
| Up / Down | Volume |
| M | Mute |
| [ / ] | Slower / faster |
| F | Fullscreen |
| Esc | Leave fullscreen or the editor |
| S | Screenshot |
| N / P | Next / previous video |
| Del | Remove the selected image layer |
| F2 | Rename the selected clip (library, fixed) |
| H or F1 | Show and edit shortcuts (fixed) |

## Requirements

- [Python 3](https://www.python.org/downloads/)
- [VLC](https://www.videolan.org/) (same bitness as Python)
- [FFmpeg](https://ffmpeg.org/) on your PATH, for thumbnails and export

## Install on Windows

1. Install FFmpeg: `winget install Gyan.FFmpeg`
2. Download this repository.
3. Run `build_windows.bat`. It offers to install VLC and Python if they're missing, builds the app and adds a Desktop shortcut.

> **Note:** once the build succeeds, the script deletes `vibeplayer.py`, `vibeplayer.ico` and itself, leaving only the `VibePlayer` folder and the shortcut. Keep a copy of the download if you want to rebuild later. If the build fails, nothing is deleted.

## Run from source

```
pip install PyQt6 python-vlc
python vibeplayer.py
```
