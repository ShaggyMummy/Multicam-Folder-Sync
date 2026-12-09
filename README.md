# multicam-folder-sync

Sync folders of camera clips by audio and write a timeline file that DaVinci Resolve 18.6 can turn into a multicam clip.

**Problem it solves:** Resolve 18.6 (the last version that runs on a 2013 Mac Pro, macOS 12.7.6) has no scripting call for
waveform sync or for creating multicam clips (`AutoSyncAudio` arrived in 19.1, `CreateMulticamClip` in 21.1). This tool does the
sync itself and writes an FCPXML 1.8 timeline; Resolve's own *Convert Compound Clips (Timelines) to Multicam Clips* does the rest.
Built for live-production shoots: 6 or 9 cameras, each recording one or many files (Zoom Q2n-4K, Canon HF R800, Panasonic GH4,
Blackmagic ATEM ISO). Your media is only read.

Status: **0.6.0**. The sync math is still the 0.2 engine. 0.5 fills empty angle stretches with SMPTE bars. 0.6 can reopen a timeline and rewrite it without syncing again, and it can write a Multicam-Preview timeline that matches the multiview grid. The stacked timeline stays the default. The direct multicam clip is verified in Resolve 18.6 Studio. See "Unverified".

## Setup

Needs Python 3.10+, numpy, and `ffmpeg` + `ffprobe` on PATH. The window also needs PySide6 (see requirements.txt: 6.7 or 6.8, both of which run on Monterey 12 with Python 3.10).

macOS (2013 Mac Pro, Monterey 12.7.6):
1. Python 3.10 from python.org (macOS installer). `python3 --version` should say 3.10 or newer.
2. `python3 -m pip install -r requirements.txt` (numpy, and PySide6 for the window). The command-line tool only imports numpy.
3. ffmpeg: either `brew install ffmpeg`, or (faster on Monterey, where Homebrew may build from source) download the static
   `ffmpeg` and `ffprobe` zips from https://evermeet.cx/ffmpeg/ (Intel builds), copy both to `/usr/local/bin`, and allow them the
   first time (right-click > Open).
Linux: `sudo apt install ffmpeg python3-numpy` (or your distro's equivalent). No other dependencies; nothing to build.

Missing ffmpeg/ffprobe gives an error with install hints; bad folders give a plain message (see below).

## Folder naming rule

Point the tool at a **parent folder** of numbered angle folders:

```
gig/
  1 Q2n Left/   2 Q2n Drums/   3 Q2n Right/
  4 Canon Left/ 5 Canon Center/ 6 Canon Right/
```

- The **leading number** is the angle number: reading order across the multicam viewer, 1 top-left, 2 top-middle, 3 top-right,
  4-6 middle row, 7-9 bottom row.
- **Grid:** Resolve picks the viewer grid itself from the angle count: 3x3 for up to 9 angles, 4x4 for 10 to 16. The tool does not
  draw a grid in the file; `--dry-run` and the summary print the layout it expects, so you can check it. More than 16 angles
  prints a warning (Resolve's viewer limit).
- Duplicate numbers are an **error** (`1 Left` and `01 Left`). Folders without a leading number are ignored with a warning.
- If numbers are not 1..N (say you use 1-3 and 5-7), Resolve numbers angles by position, so folder 5 becomes angle 4. The tool
  warns; rename folders if you need exact grid cells.
- Clips in a folder (`.mp4 .mov .mts .m2ts .mxf .mkv .avi .mpg .m4v`) are sorted naturally by name (`C2` before `C10`). Hidden
  files (`._*`) are skipped.

## Usage

```
python3 multicam_sync.py /path/to/gig --ref 5 -o gig.fcpxml
python3 multicam_sync.py /path/to/gig --ref 5 --dry-run        # print the map, grid and sync results, write nothing
```

The window does the same job. From the repo folder: `python3 gui.py`. On Linux, `packaging/run_linux.sh` makes a virtualenv and starts it. See "Desktop window" below.

`--ref N` (required) is the folder number of the reference angle, e.g. the center cam. Output next to `-o`:

| file | what |
|---|---|
| `gig.fcpxml` | the timeline: one video track per angle, audio kept on each clip |
| `gig_sync_report.csv` | per clip: angle, status, position, timeline offset (s and frames), confidence (PSR), probes ok, drift, method, notes |
| `gig_sync_report.txt` | the same as a readable summary, with the angle map and grid |
| `gig.mcsync.json` | the sync plan, so the timeline can be revised without syncing again |
| `gig_multicam_experimental.fcpxml` | only with `--multicam-clip` (or the older `--experimental-multicam`). A real multicam clip. Verified in Resolve 18.6 Studio on macOS Monterey. The stacked file is still the main one |
| `gig_multicam_preview.fcpxml` | only with `--preview-timeline`. An editable grid in its own file, plus a transparent PNG overlay |

Options (all optional): `--fps 29.97` force the timeline rate (default: from the reference clip; 23.976/24/25/29.97/30/50/59.94/60
supported); `--overrides FILE` manual positions; `--ref-placement auto|timecode|creation|sequential`; `--min-psr 8`; `--low-conf-psr 12`; `--probe-spacing 300`; `--no-order-check`; `--debug-probes`;
`--probe-seconds 30`; `--min-overlap 3`; `--rate 4000`; `--reverse-lanes` / `--no-reverse-lanes`; `--dtd FCPXMLv1_8.dtd` (validate the output, using
xmllint or lxml); `--cache-dir`/`--no-cache`; `--jobs N`; `--multicam-clip` (alias `--experimental-multicam`);
`--preview-timeline`; `--revise file.fcpxml` (rewrite without syncing; a gig folder on that command relinks moved media);
`--revise-in-place`; `--name`.

## Resolve 18.6 steps (exact)

1. **File > Import > Timeline...**, choose `gig.fcpxml` (leave "Automatically import source clips into media pool" on).
2. In the Media Pool, right-click the imported timeline > **Duplicate Timeline**.
3. Right-click the **duplicate** > **Convert Compound Clips (Timelines) to Multicam Clips**. This cannot be undone, which is why you duplicate first.
4. Check the angles (see Unverified), then edit with the multicam clip.

Studio only: the window's **Send to Resolve** button calls `MediaPool.ImportTimelineFromFile` on the open project when Resolve Studio's scripting module is installed (the usual Mac, Linux, and Windows paths, or `RESOLVE_SCRIPT_API`). The button stays disabled, with a tooltip, when that file is not on disk. The check does not connect to Resolve. The import itself runs in a short-lived child process so a Resolve that is not answering cannot freeze the window. 18.6 still cannot waveform-sync or create the multicam clip from the script; after the import you still duplicate the timeline and run Convert Compound Clips (Timelines) to Multicam Clips.

The FCPXML wraps `<event>` in `<library location="file:///…/">`. The location is the gig folder (the parent of the angle folders) as a file URL: percent-encoded, with a trailing slash. Resolve 18.6 refused the previous file with `Unable to find inherited value for key "library"`. The wrapper validates against the FCPXML 1.8 DTD.

## How sync and placement work

1. **Probe** every clip with `ffprobe`: frame rate (snapped to 23.976 / 24 / 25 / 29.97 / 30 / 50 / 59.94 / 60), size, duration,
   audio, timecode, creation_time.
2. **Extract audio**: `ffmpeg` decodes the first audio track straight to **mono, 4 kHz, 16-bit** (about 29 MB per hour). Full-rate
   audio is never loaded into Python. Extracted audio is cached in `~/.cache/multicam-folder-sync` (use `--no-cache` to avoid it).
3. **Lay out the reference angle** (`--ref`): if every reference clip has a container **timecode**, positions come from it; else
   from **creation_time** (only if clips do not overlap); else the clips are placed **back-to-back using the length of their
   AUDIO** (not the container duration). Consecutive file numbers (00034, 00035, ...) are detected as **spanned recording** (e.g.
   GH2 AVCHD splitting at 4 GB) and treated as one continuous signal; the report says so. Reference clips are only moved by audio
   when the evidence is strong and consistent (see step 6); the move (bridging delta) is printed.
4. **Slices ("probes")**: a clip up to 37 s is matched whole; a longer one gets 30 s slices (`--probe-seconds`) at the start, middle
   and end (5 if over 40 min), plus a verification slice about every 5 min (`--probe-spacing`) in a later pass. Each slice is
   matched against **every** reference clip with block-wise **GCC-PHAT cross-correlation** (numpy FFT, overlap-save, 100 Hz to
   0.45x rate; three peaks kept per reference clip, not just the best), so 3 h clips cost little memory.
5. **Consensus in global timeline coordinates**: every peak of every slice is converted to "this clip would start at X seconds on
   the timeline" (reference position + local offset), so a clip that spans two or three reference files is judged against all of
   them as one signal. Votes are clustered (tolerance 1 s + 300 ppm of the clip length, to allow camera clock drift); the cluster with the
   most independent supporting slices wins (ties: summed PSR), position = weighted median. Spurious peaks (repeated music, loops, noise) are
   outvoted instead of vetoing the clip. Overlapping slices do not count as independent. Slices that agree are shown as probes ok
   `k/n`, the rest as outliers in the debug log.
6. **Per-camera order**: clips of one camera must be in file-name order and must not overlap. A dynamic-programming chain picks the
   best-supported consistent set; a clip that conflicts with its neighbours is searched again **only between the neighbours'
   positions** (more slices, lower but never-lone threshold). If it still conflicts it is flagged with the reason ("lies before
   MVI_0316", "overlaps ...", "ambiguous: two positions fit equally"). `--no-order-check` turns this off. Reference refinement
   from clips matching two reference files (the audio bridge) is only applied if it explains more slices than the unmoved layout.
7. **Confidence = peak-to-sidelobe ratio (PSR)**: Unrelated audio scores about 5-7; real matches score 15 to 250. Below
   `--min-psr` (default 8) a clip is **flagged and left out** (never guessed). A clip placed with best PSR under `--low-conf-psr`
   (default 12) or by a single slice is **placed but marked LOW** in the report: check it in Resolve. Clips with no audio or silent
   audio are flagged. Drift (slice positions spreading along a long clip) is reported in ms and ppm; the clip is placed at the median.
8. **Timeline**: the earliest placed clip becomes timeline zero. Each angle is one lane; gaps are real gaps. Remaining overlaps
   between consecutive clips of one angle are trimmed in the timeline (media untouched) with a note.

`--debug-probes` writes `<output name>_probes.txt` (also in `--dry-run`): for every slice of every clip, which reference clip it matched, the
implied global position, PSR, and whether it agreed with the chosen position. Send that file when a placement looks wrong.

## What changed in 0.2 (Union Jaxx field report)

Root causes found by reasoning on the report (the real files were not available): (1) one spurious but high-PSR peak, e.g. a
repeated passage, counted against the consensus and any disagreement over 1 s flagged the clip; (2) each slice was compared to
one reference clip at a time, so clips spanning several GH2 files could never agree; (3) reference clips were moved on the strength of a single best
clip/slice pair, and sequential placement used container duration, so "audio bridging" dragged all reference files to 1540 s
spacing; (4) the 1 s tolerance ignored clock drift on 3 h clips; (5) no per-camera ordering constraint. Fixes are steps 3-6 above.

Clips whose frame rate differs from the timeline's are still placed but warned about (Resolve conforms them). `--fps` overrides
the timeline rate.

## Desktop window

`python3 gui.py`

![The window: angle grid, settings, and the per-clip results](docs/screenshots/window.png)

- Choose the gig folder with Browse, or drop the folder on the window. An output path is optional; the default is `<gig folder>/<gig name>.fcpxml`.
- The angle map is the 3×3 or 4×4 grid Resolve's multicam viewer uses, reading order, with each folder's name and clip count. Click a tile to make it the reference.
- The window opens under 900 px tall so it fits a 1080p display, and it still resizes. Sync settings sit beside the angle grid. The header, date, and timecode live on the **Multiview** tab.
- The angle grid and the settings are the same height. Tiles grow to fill the grid and stay a short, wide shape.
- The settings are the CLI options you actually change: fps override, minimum PSR, low-confidence PSR, probe spacing, order check, reverse lanes, Multicam clip (direct), Multicam-Preview timeline, an overrides file, the debug probe log, and the audio cache.
- **Open timeline…** loads a file this tool wrote. **Write revision** saves a new `*_revN.fcpxml` without running audio sync. **Re-sync selected** syncs one clip again, or the flagged clips if nothing is selected.
- **Dry run** and **Sync & write** run on a worker thread, with a progress bar, a live log, and **Cancel**.
- The results table is one row per clip: angle, file, status (OK green, LOW amber, FLAG red), timeline position as timecode, PSR, slices that agreed, drift, and notes. "Show only LOW and flagged" hides the OK rows.
- Select a flagged or LOW row and **Write override for selected…** to store a manual position (seconds on the reference timeline) or an exclusion in the overrides file. The next sync picks that file up.
- **Open output folder** and **Open report** use the system file manager. The last folder and the settings are remembered in `~/.config/multicam-folder-sync/gui.json`.
- Paths with spaces and non-ASCII names are fine; nothing is passed through a shell.

## Revising a timeline

`python3 multicam_sync.py --revise gig.fcpxml`

Reads the sync plan and writes `gig_rev2.fcpxml` (then `gig_rev3`, and so on) without running audio sync. `--revise-in-place` overwrites the file you named. `--output` picks the path.

The plan is stored in `gig.mcsync.json` next to the FCPXML: placements, paths, frame rate, PSR, settings, and the tool version. The FCPXML also carries a hash of that plan in the sequence metadata, after the spine, which keeps the file valid. A file from 0.2–0.5 has no sidecar. The clips are read out of the FCPXML, PSR is unknown, and positions are timeline seconds (the earliest clip is 0), not the reference-zero seconds an overrides file uses. The results table shows those rows as **loaded**.

Pass a gig folder to relink media that moved: `python3 multicam_sync.py --revise gig.fcpxml /new/gig`. Folders match by name and files by name.

A flag you type replaces the saved setting. A flag you leave out stays as it was, so a revise does not turn bars on or reverse the lanes unless you ask. `--multicam-clip`, `--preview-timeline`, `--reverse-lanes`, `--no-reverse-lanes`, `--fill-bars`, `--no-fill-bars`, `--bars-mode`, `--ref`, and `--overrides` work that way.

## Multicam clip (direct)

`--multicam-clip` also writes `gig_multicam_experimental.fcpxml` (the filename is unchanged so older notes still find it). `--experimental-multicam` is the same flag. Joshua confirmed this file imports and plays in Resolve 18.6 Studio on macOS Monterey. The stacked timeline is still the default and the main file. You still import that one, duplicate it, and run Convert Compound Clips (Timelines) to Multicam Clips when you want the usual route.

## Multicam-Preview timeline

`--preview-timeline`, or the checkbox **Also write Multicam-Preview timeline**, writes `gig_multicam_preview.fcpxml` and `gig_multicam_preview.png`. It is a second file on purpose. Resolve 18.6 imports one timeline per Import Timeline pass; a file with several projects only offers them in a menu, and older builds offered just the last one. A separate file leaves the stacked timeline you already import alone.

The sequence is the multiview frame (1920×1160 with the shipped preset, or whatever header and footer you set), at the timeline frame rate. Each angle is its own lane with the same sync as the main timeline, scaled onto its tile with `adjust-transform`. Position is a percentage of the frame height (100 is the full height), origin at the center, positive Y up. Resolve multiplies an imported position by the clip's conform-fit fraction, so the file pre-divides by that fraction. Scale is a multiplier on the fitted picture, which puts a 16:9 camera on the 16:9 tile from the same layout the Multiview tab draws.

Empty stretches follow the bars option. Audio is the reference angle only. Other angles are set to -96 dB, because Resolve 18.6 does not reliably mute a plain asset-clip with `srcEnable="video"` alone.

Camera names are not burned into the video. The PNG is the full frame, transparent over the grid, with the header and footer and the tile names. A tile name is the folder name with the leading number removed: `05 GH2 Center` becomes `GH2 Center`, including separators like `05_`, `05-`, and `05.`. The same names are the default on the ffmpeg multiview. The old `1  Folder name` label is the **Number and name** choice on the Multiview tab, off by default. Tile labels there are a checkbox, with font size (0 is automatic), position in the tile, and a box.

Timecode is not in the PNG. The preview file includes a static FCP title at the timecode item as a placement guide. It does not count. If Resolve shows it as a missing title, delete it. The running counter is your Movable Timecode Fusion title (Text+, clip-relative). The sync report prints Position X/Y (center, 0–1, Y up), Size as a fraction of the frame height, Font, Prefix, and Start TC. Start TC is the timecode at frame 0, so `00:00:00:00` lands on the reference angle's first frame. Pre-roll is a negative Start TC, for example `-00:00:12:05`.

## Multiview render

Optional, after a real sync (not a dry run). A checkbox in the window, or `--multiview` on the command line. ffmpeg writes one mp4 of every angle in the same 3×3 or 4×4 grid of **16:9 tiles**, with a black header band above the grid (and an optional footer). Each tile is labeled with its angle number and folder name. The soundtrack is the reference angle. A gap is black with **NO INPUT**.

The picture is taller than 16:9 because of the bands. A 9-angle full render is 1920×1160 with the shipped preset (80 px header). Preview mode is exactly half of that, 960×580, at a low bitrate. On a Mac, ffmpeg's VideoToolbox H.264 encoder is used when that build lists `h264_videotoolbox` (with a software fallback). Everywhere else the encoder is libx264 `veryfast`. One ffmpeg process reads the sources and writes the mp4.

```
python3 multicam_sync.py /path/to/gig --ref 5 -o gig.fcpxml --multiview
python3 multicam_sync.py /path/to/gig --ref 5 --multiview --multiview-preview
python3 multicam_sync.py /path/to/gig --ref 5 --multiview --layout presets/three-ribbon.json
```

![Multiview tab: to-scale preview of the header and the 16:9 grid](docs/screenshots/multiview.png)

**Layout.** The Multiview tab draws the output frame to scale: gray 16:9 tiles, the header and footer, and every text item in the chosen font. The line under the drawing is the real output size (`Full 1920×1160    Preview 960×580`). That drawing and the filter graph call the same `compute_layout()`, so a header that is 80 px in the preview is 80 px in the file. **Render still** writes one ffmpeg frame of black tiles if you want to see the rasterizer agree.

Items are a list you can edit, add, and remove. Nothing in the burn is fixed:

- a text item (the shipped preset says "Three Ribbon Studios", on the left — change the words),
- a date item (format M-D-YY by default, taken from the gig folder name when it contains a date, otherwise today),
- one timecode item. Its text is an optional prefix in front of the digits. The preset leaves the prefix **empty**, so the burn is `00:00:00:00`, not a label in front of it. Type a prefix if you want one.

Each item has its own font size, color, background box, zone (header, footer, or over the grid), snap (left, center, right), and x/y offsets. The font menu lists the system fonts; the chosen family is mapped to a font file with fontconfig or, on a Mac, CoreText, and falls back to the bundled DejaVu Sans. Save and load the whole look as JSON. `presets/three-ribbon.json` is the shipped default.

**Timecode** is one counter for the whole picture, not per tile. `00:00:00:00`, or whatever you put in the start field, is the first frame of the reference angle's **first file**. It runs across spanned files at the timeline rate (non-drop: 30 frame numbers per timecode second at 29.97). Footage before that frame shows a leading minus, for example `-00:00:12:05`, and is not clamped. A start of `01:00:00:00` counts down through a short pre-roll (`00:59:47:19`) and only shows a minus if the count passes zero.

`--header-pct` and `--footer-pct` override the band heights. `--overlay-text` replaces the text item. `--tc-prefix` sets the prefix when you want one.

## Overrides (manual positions)

A JSON or CSV file passed with `--overrides`. Keys are `<folder name>/<file name>` (or just the file name). Positions are in
seconds on the **reference timeline** as printed in the report (`position_s`; the first reference clip is 0). See
`overrides.example.json` and `.csv`. `{"exclude": true}` leaves a clip out. Overridden clips are not analysed.

```
{"3 Right/R0002.MP4": 70.0, "4 Canon/MVI_0003.MP4": {"exclude": true}}
```

## SMPTE bars in empty stretches

On by default in the window (checkbox **Fill empty stretches with SMPTE bars**) and on the command line. `--no-fill-bars` leaves the old gaps. `--fill-bars` turns them back on.

Every angle lane is filled from the start of the timeline to the end: the hole before that angle's first clip, the holes between its clips, and the hole after its last clip. The bars are on that same lane, so Convert Compound Clips (Timelines) to Multicam Clips still maps folder 1 to angle 1, and an angle with no footage still occupies its slot. The filler clips are named `BARS - 04 GH2 Left`. They meet the real clips on a frame boundary and do not cover them.

**clip (default).** ffmpeg writes one short SMPTE HD bars movie, about ten seconds, at the timeline size and frame rate, next to the FCPXML:

```
<output folder>/_multicam_sync/SMPTE_bars_1080p23976.mov
```

A longer gap repeats that file. It is ProRes 422 Proxy (`prores_ks`) when ffmpeg has that encoder, otherwise DNxHR LB. Both are intraframe and play in Resolve 18.6 on Monterey without a plugin. The audio is **silent stereo**, not the SMPTE 1 kHz tone, so a gap does not beep. The audio stream is there so the angle does not lose its audio patch on the bars stretches. The file is reused if you sync the same size and rate again.

**generator (experimental).** `--bars-mode generator` does not write a movie. Each gap is an FCPXML `<video>` pointing at FCP's Color Bars Motion template (`~/Generators.localized/.../Color Bars.motn`). Resolve might map that to its own SMPTE generator, or the clip may come in offline. The ProRes file is the one to trust.

The multiview movie is separate. Empty tiles stay black with **NO INPUT** unless you tick **Empty tiles: SMPTE bars** (or pass the gaps option in code). That does not change the timeline.

## Lane order, and why (UNVERIFIED until tested in Resolve)

Angle 1 (folder 1) is written on the **primary storyline = V1**, angle 2 on lane 1 = V2, and so on up to the highest folder.
Reasoning: Resolve names video tracks bottom-up, and *Convert Compound Clips (Timelines) to Multicam Clips* is expected to make
each video track an angle in track order, so V1 becomes Angle 1. If Resolve turns out to order angles top-down instead, run with
`--reverse-lanes` (angle 1 on the top track). An angle with no placed clips leaves an empty track, which may shift later angles,
so the tool warns about it.

## What changed in 0.3

The sync decisions are unchanged. The FCPXML now has a `<library>` element around the event, because Resolve 18.6 rejected the 0.2 file. The window, the multiview, and Send to Resolve are new. `--multiview` and the overlay / timecode flags are off unless you ask for them, so a plain sync command writes the same files as 0.2 (plus the library wrapper inside the FCPXML).

## What changed in 0.5

Empty stretches of every angle — before the first clip, between clips, and after the last clip — can be SMPTE bars. The default is a short ProRes 422 Proxy movie reused from `_multicam_sync/`. An experimental FCP generator mode is off unless you ask for it. The multiview still uses black and NO INPUT unless you opt in.

## What changed in 0.4

The window is shorter: sync settings sit beside the angle grid, and the burn layout is on its own tab, so the default window fits a 1080p display. The multiview is a 16:9 tile grid plus a header band. The shipped preset puts the studio name on the left, the date in the middle, and a bare timecode on the right. Every one of those is editable, including an optional prefix in front of the digits. The preview and ffmpeg share one layout function.

## Verified in Resolve 18.6 Studio

The Multicam clip (direct) file imports and plays on macOS Monterey. Joshua confirmed that. The stacked timeline is still the one to use for the usual duplicate-and-convert route.

## Unverified: Joshua to check in Resolve 18.6 Studio

1. The FCPXML imports without the "library" error (it validates against Apple's FCPXML 1.8 DTD, and the event is now inside `<library>`; Resolve is the real test).
2. **Angle order** after the convert step: folder 1 is Angle 1 (else `--reverse-lanes`).
3. Several clips on one track of the converted multicam all appear on that angle (not just the first clip).
4. Audio on each angle survives the conversion; the multicam clip's audio source is what you expect.
5. Connected lanes with gaps import cleanly (the structure is: angle 1 on the spine with gaps, other angles connected to it).
6. Container timecode starts (Zoom/Blackmagic files) are handled by Resolve as written in the asset `start`.
7. Real-world confidence: PSR numbers on real room-mic audio (the test audio is synthetic, so real scores will be lower).
8. The multiview: labels readable (folder name without the leading number), NO INPUT in the gaps, reference audio in the right place, and the burned timecode at the first frame of the reference's first file (negative during pre-roll).
9. Send to Resolve, with Studio open and a project current. The free version has no scripting module; the button should stay disabled there.
10. Multicam-Preview: import `*_multicam_preview.fcpxml` on its own. Tiles should sit on the same grid as the Multiview tab, the overlay names should be readable, and only the reference angle should be heard. The static title is only a guide. The report's Position X/Y, Size, and Start TC are what the Movable Timecode Fusion title needs.

## Tests

```
python3 -m unittest discover -s tests -v        # needs ffmpeg; the GUI smoke test uses QT_QPA_PLATFORM=offscreen
MCSYNC_SLOW=1 python3 -m unittest discover -s tests -v   # adds the 70-minute engine test
```

The extra tests cover the engine progress callback, cancellation, the per-clip result rows, the overrides writer, drawtext escaping, the multiview filter graph (including a negative timecode of `-00:00:12:05`), a short synthetic multiview render, and an offscreen open of the window.

Synthetic media (shared noise soundtracks, known offsets) covers: multiple clips per angle, a missing segment, an angle starting
before the reference, a clip with unrelated audio (flagged), a clip with no audio (flagged), timecode and back-to-back reference
placement, a reference gap bridged by audio, mixed frame rates, spaces and unicode in paths, overrides, folder rules, a missing
ffmpeg message, and DTD validation (`tests/data/FCPXMLv1_8.dtd`, Apple's file) of both outputs. v0.2 regression tests (tests/test_multicam_sync.py, class UnionJaxxRegression and friends): a spanned reference of 8 back-to-back files
(with a repeated loop passage), long target clips spanning 2-3 reference files, a single 3 h-class clip longer than the whole reference,
a camera whose clips must stay in order (non-monotonic match is re-searched/flagged), spurious high-PSR peaks outvoted, low-PSR clips
placed but marked LOW, clock drift, and the cluster/consensus functions on their own. The slow test correlates a 70 minute
reference with a 25 minute clip that starts 17 minutes in.

## Files

`multicam_sync.py` (the tool), `gui.py` (the window), `multiview.py`, `mvlayout.py` (the shared frame math), `presets/three-ribbon.json`, `resolve_send.py`, `tests/`, `fonts/DejaVuSans.ttf`, `QUICKSTART.md`, `overrides.example.*`, `requirements.txt`, `packaging/`. Based on the FCPXML writer of
the ATEM converter in `/workspace/auto-switcher/atem_to_multicam.py`, but standalone (stdlib + numpy, plus PySide6 for the window).

## Packaging

On the Mac, `packaging/build_macos.sh` builds an unsigned `dist/Multicam Folder Sync.app` with PyInstaller. Gatekeeper will block the first ordinary double-click. Right-click the app, choose Open, and confirm Open. ffmpeg is not inside the app; it still has to be on PATH (`/usr/local/bin` is fine).

On Linux, `packaging/run_linux.sh` is the way to start the window. An AppImage is not produced here: it needs a desktop packaging run on the machine that will use it, and the shell script is the supported path. No accounts, no signing service, no secrets.
