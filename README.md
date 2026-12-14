# VibePlayer

A sleek dark video player and clip trimmer. Play it, trim it, share it.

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

### Export
- MP4 (H.264 or H.265), MOV, MKV, WebM, GIF, MP3, M4A and WAV
- Quality presets, including maximum 10 MB and 25 MB targets
- Original, vertical 9:16 or square 1:1 frame
- Mute the original sound, or add audio: mix it in, replace the original or keep it as a separate track
- Progress bar with cancel, then copy the file or show it in its folder

### Library
- "Your edits", "Recent" and "Folders" tabs with thumbnails and search
- Create your own folders, color code them and drag clips into them
- Box-select or Ctrl+click several files to move, hide or delete them together
- Screenshots tab, with a popup after each capture
- Add video folders from your PC, grouped by folder
- Click a folder's name to collapse or expand it
- Right-click a folder's name to open its location or delete it (asks twice, uses the Recycle Bin)
- Hide videos from Recent without deleting them, and bring them back with "Show hidden"
- Delete to the Recycle Bin, with a confirmation
- Drag and drop videos or folders onto the window

## Shortcuts

| Key | Action |
| --- | --- |
| Space | Play / pause |
| Left / Right | Seek 5 seconds |
| , / . | Step one frame |
| 0 - 9 | Jump to 0% - 90% |
| I / O | Set clip start / end |
| L | Loop the clip |
| E | Export |
| Up / Down | Volume |
| M | Mute |
| [ / ] | Slower / faster |
| F | Fullscreen |
| Esc | Leave fullscreen |
| S | Screenshot |
| N / P | Next / previous video |
| H or F1 | Show all shortcuts |

## Requirements

- [Python 3](https://www.python.org/downloads/)
- [VLC](https://www.videolan.org/) (same bitness as Python)
- [FFmpeg](https://ffmpeg.org/) on your PATH, for thumbnails and export

## Install on Windows

1. Install FFmpeg: `winget install Gyan.FFmpeg`
2. Download this repository.
3. Run `build_windows.bat`. It offers to install VLC and Python if they're missing, builds the app and adds a Desktop shortcut.

## Run from source

```
pip install PyQt6 python-vlc
python vibeplayer.py
```
