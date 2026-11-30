# Trixie Codex Pet

Trixie is an emerald triceratops companion packaged in the Codex v2 pet format.

## The two pet atlases

- [spritesheet.png](spritesheet.png) is the **1536 × 2288** atlas that Codex loads. Each cell is 192 × 208 pixels. [pet.json](pet.json) points to this file.
- [spritesheet-6144x9152.png](spritesheet-6144x9152.png) is the **6144 × 9152** master. Each cell is 768 × 832 pixels. Keep it for editing; do not install it in place of the runtime atlas.

[All Rows.png](<All Rows.png>) is a separate **12672 × 9344** comparison sheet, not an installable atlas. It keeps all 11 rows of each master at their original resolution. The earlier V2 with the bounding run is on the left; the V2 with the original run, wrist wave, and tongue gesture is on the right. Row labels sit between the two sheets, outside the artwork.

Both files have 8 columns and 11 rows. The first nine rows hold 57 animation frames. The third row uses the previous Trixie's eight-frame leftward run, with only the purple edge tint removed. The second row mirrors each frame separately for rightward movement, in the same order. The last two rows hold 16 look directions, clockwise from up in 22.5° steps. Unused cells are transparent.

Row 4 keeps Trixie’s paw raised throughout the greeting. Frames 1–3 repeat the same inward wrist pose (420 ms total); frame 4 turns the wrist outward (280 ms). On a repeat, the wrist turns inward again without dropping the paw.

Row 5 uses Codex’s five-frame `jumping` slot for a different gesture: Trixie looks at you, sticks out her tongue, and pulls it back in without leaving the ground. Its first and last frames match. All five share the same four back spikes.

All four greeting frames contain high-resolution paw artwork. To export those frames, average each 4 × 4 block with premultiplied alpha. Row 5 was assembled from the 2172 × 724 tongue artwork; reduce its occupied cells separately with Lanczos filtering and premultiplied alpha, removing faint detached edge specks. Clear RGB in fully transparent output pixels. All other cells, including the original run, preserve each runtime pixel as a 4 × 4 block; use nearest-neighbor sampling for those.

## Install

From this directory on Windows:

```powershell
.\install.ps1
```

From this directory with Bash:

```bash
bash ./install.sh
```

Both installers copy only `pet.json` and `spritesheet.png` to `$CODEX_HOME/pets/trixie` (default: `~/.codex/pets/trixie`). On update they move the previous installation to `$CODEX_HOME/pet-backups/trixie.previous`. Running the installer again with the same files leaves that backup untouched.

The installers do not restart Codex or change your selected pet. If the old art is still visible, open **Settings → Pets**, click **Refresh**, and select Trixie if needed.

## Test without installing

From the repository root, run:

```sh
uv run --project scripts --locked python scripts/testing/run-tests.py tests/test_trixie.py
```

The tests check both PNGs and exercise installation, updates, and interrupted updates in temporary directories. They use PowerShell and Git Bash on Windows, and Bash on macOS and Linux. They do not touch your installed pet.
