# Trixie Codex Pet

Trixie is an emerald triceratops companion packaged in the Codex v2 pet format.

## The two transparent PNGs

- [spritesheet.png](spritesheet.png) is the **1536 × 2288** atlas that Codex loads. Each cell is 192 × 208 pixels. [pet.json](pet.json) points to this file.
- [spritesheet-6144x9152.png](spritesheet-6144x9152.png) is the **6144 × 9152** master. Each cell is 768 × 832 pixels. Keep it for editing; do not install it in place of the runtime atlas.

Both files have 8 columns and 11 rows. The first nine rows hold 57 animation frames. The third row uses the previous Trixie's eight-frame leftward run, with only the purple edge tint removed. The second row mirrors each frame separately for rightward movement, in the same order. The last two rows hold 16 look directions, clockwise from up in 22.5° steps. Unused cells are transparent.

The previous run was available at the native 192 × 208 cell size. Its pixels are preserved as 4 × 4 blocks in the large sheet, like the other rows. To reproduce the runtime atlas from this master, reduce it to 1536 × 2288 with nearest-neighbor sampling.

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
