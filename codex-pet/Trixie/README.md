# Trixie Codex Pet

Trixie is an emerald triceratops companion packaged in the Codex v2 pet format.

## The two pet atlases

- [spritesheet.png](spritesheet.png) is the **1536 × 2288** atlas that Codex
  loads. Each cell is 192 × 208 pixels. [pet.json](pet.json) points to this
  file.
- [spritesheet-6144x9152.png](spritesheet-6144x9152.png) is the
  **6144 × 9152** master. Each cell is 768 × 832 pixels. Keep it for editing;
  do not install it in place of the runtime atlas.

[All Rows.png](<All Rows.png>) is a **19200 × 10368** reference sheet, not an
installable atlas. Read it left to right: the original bounding-run version,
the version with the tongue gesture, then the final version with the
front-facing hop and ready nod. The first two panels retain their original
pixels and headings; the panel marked **FINAL TRIXIE V2** is an exact copy of
the current 11-row master. Below the first two panels are the original and
continuous eight-frame bounds. These bonus strips do not play in the pet.

The installable atlas and editing master each have 8 columns and 11 rows. The
first nine rows hold 57 animation frames. In row 1 Trixie sleeps and breathes
without getting up. Rows 2 and 3 use the earlier eight-frame run in opposite
directions, with the purple edge tint removed and the same reduced scale in
both. The last two rows hold 16 look directions, clockwise from up in 22.5°
steps, at one shared scale. Unused cells are transparent.

In row 4 Trixie faces the viewer and waves, with the other front leg planted.
Frames 1–3 repeat the same inward wrist pose (420 ms total); frame 4 turns the
wrist outward (280 ms).

In row 5 Trixie hops toward the viewer with her beak closed. She crouches,
raises both front paws while the rear paws push, leaves the ground, lands on
the front paws first, then settles on all four.

In row 7 she looks at the viewer and tilts her head right and left while
waiting for input. In row 8 she taps her front paws in turn while a task is
running. In row 9 she looks straight ahead, raises her head in frames 2–3, and
lowers it back to level in frames 4–5. In frame 6 only her gaze shifts down
and to screen-left. The first five frames last 150 ms each; she holds the
final glance for 280 ms.

Use the supplied native PNG for installation. The master combines artwork from
different source resolutions; a single nearest-neighbour reduction of the
whole master is not the approved native atlas. For future edits, keep one
scale and ground reference per animation and preserve transparency when
resampling.

## Install

From this directory on Windows:

```powershell
.\install.ps1
```

From this directory with Bash:

```bash
bash ./install.sh
```

Both installers copy only `pet.json` and `spritesheet.png` to
`$CODEX_HOME/pets/trixie` (default: `~/.codex/pets/trixie`). On update they
move the previous installation to `$CODEX_HOME/pet-backups/trixie.previous`.
Running the installer again with the same files leaves that backup untouched.

The installers do not restart Codex or change your selected pet. If the old
art is still visible, open **Settings → Pets**, click **Refresh**, and select
Trixie if needed.

## Test without installing

From the repository root, run:

```sh
uv run --project scripts --locked python scripts/testing/run-tests.py tests/test_trixie.py
```

The tests check both PNGs and exercise installation, updates, and interrupted
updates in temporary directories. They use PowerShell and Git Bash on Windows,
and Bash on macOS and Linux. They do not touch your installed pet.
