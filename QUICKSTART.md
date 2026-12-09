# Quickstart: morning trial (Mac Pro 2013, macOS Monterey 12.7.6, Resolve 18.6 Studio)

**What it does:** reads a folder of numbered camera folders, syncs every clip to your reference camera by audio, and writes
one `.fcpxml` timeline (one video track per camera, folder 1 on V1). You import it into Resolve and convert it to a
multicam clip. Your media is only read, never changed.

## 1. Install (once, ~10 minutes)
1. Python 3.10 from python.org (https://www.python.org/downloads/macos/, "macOS 64-bit universal2 installer"). Check:
   `python3 --version`
2. numpy and, for the window, PySide6: `python3 -m pip install -r requirements.txt`
   (PySide6 6.7 or 6.8; both run on Monterey 12 with Python 3.10.)
3. ffmpeg + ffprobe. On Monterey the easiest is static builds (Homebrew may compile from source, which takes hours):
   download the **ffmpeg** and **ffprobe** zips from https://evermeet.cx/ffmpeg/ , unzip, and copy both files to
   `/usr/local/bin`. First run: right-click each file > Open (Gatekeeper). Or: `brew install ffmpeg` if you prefer.
   Check: `ffmpeg -version && ffprobe -version`
4. Unzip `multicam-folder-sync.zip` somewhere, e.g. `~/multicam-folder-sync`, and `cd` into it.

## 2. Folder layout
```
MyGig/
  1 Q2n Left/     clips sorted by name (C0001.MP4, C0002.MP4, ...)
  2 Q2n Drums/
  3 Q2n Right/
  4 Canon Left/
  5 Canon Center/   <- e.g. the reference (--ref 5)
  6 Canon Right/
```
The leading number is the angle number: 1 top-left, 2 top-middle, 3 top-right, 4-6 middle row, 7-9 bottom row
(3x3 grid, up to 9 angles; 10-16 angles use a 4x4 grid in the same reading order). Folders without a number are ignored.

## 3. Run
The window, if you want it: `python3 gui.py`. Drop the gig folder on it, click the reference tile, then Dry run or Sync & write.

Or the command line. First a dry run (writes nothing, shows the angle map, grid and sync results):
```
python3 multicam_sync.py ~/Movies/MyGig --ref 5 --dry-run
```
Then for real:
```
python3 multicam_sync.py ~/Movies/MyGig --ref 5 -o ~/Movies/MyGig_synced.fcpxml
```
It writes `MyGig_synced.fcpxml`, `MyGig_synced_sync_report.csv` and `..._sync_report.txt` next to it.
Add `--multiview` to also write a synced grid video with a header band (`--multiview-preview` for the half-size file). The timecode in that header is just the digits unless you set `--tc-prefix`. Time before the reference's first frame shows as `-00:00:12:05`, not as zero.
A 1-hour, 6-camera gig takes a few minutes (most of it is ffmpeg reading the files). Re-runs are faster (audio is cached).

Read the summary first:
- every clip should say `OK` with a PSR (confidence) well above 8; `LOW` clips are placed but weak: check them in Resolve; `FLAG` clips are left out of the timeline (the reason is printed);
- the grid printout should match how you want the multicam viewer laid out.

## 4. In Resolve 18.6 Studio
1. **File > Import > Timeline...** and pick the `.fcpxml` (leave "automatically import source clips" ticked).
2. In the Media Pool, right-click the new timeline > **Duplicate Timeline** (the next step cannot be undone).
3. Right-click the **duplicate** > **Convert Compound Clips (Timelines) to Multicam Clips**.
4. Open the multicam clip in the Source viewer / a new timeline and check:
   - **Angle order:** angle 1 is the camera from folder 1 (top-left), angle 2 from folder 2, ... If it is reversed or
     scrambled, re-run with `--reverse-lanes` and tell me.
   - **Sync:** clap or a loud hit lines up on every angle, in the first, middle and last minutes of the show.
   - **Split recordings:** the clips of one camera are still all there, in order, on that angle.
   - **Audio:** each angle has its sound.
5. Try cutting with it (Cut page or Edit page, multicam viewer).

## 5. If something is off, send me
- the `*_sync_report.txt` and `*.csv` (they contain the offsets and warnings),
- the probe log: re-run with `--debug-probes` and send `*_probes.txt` (every slice's match, position and PSR),
- a screenshot of Resolve's import dialog or error, or of the multicam angles list,
- what you expected vs. what happened (e.g. "angle 3 and 4 swapped", "angle 5 is 2 s late"),
- your `ffprobe -hide_banner <one clip from each camera>` output (frame rate, audio, timecode),
- The direct multicam file is verified. `--multicam-clip` (or the older `--experimental-multicam`) writes
  `*_multicam_experimental.fcpxml`, which imported in Resolve 18.6 Studio on macOS Monterey.
  The stacked `*.fcpxml` is still the main file.

Quick fixes: clip left out because it's quiet or partly overlapping -> `--min-psr 6` or a manual position (see README
"Overrides"). Wrong frame rate -> `--fps 29.97`.
