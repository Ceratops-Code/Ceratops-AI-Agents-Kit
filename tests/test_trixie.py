"""Trixie's desktop package and installers; no test uses the user's pet directory."""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import zlib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "codex-pet" / "Trixie"
SHELLS = ("bash", "powershell") if os.name == "nt" else ("bash",)


def test_trixie_atlases() -> None:
    """The manifest must select the native transparent PNG, not the editing master."""
    assert "Trixie" in {item.name for item in PACKAGE.parent.iterdir() if item.is_dir()}
    pet = json.loads((PACKAGE / "pet.json").read_text(encoding="utf-8"))
    assert (pet["id"], pet["displayName"], pet["spriteVersionNumber"]) == ("trixie", "Trixie", 2)
    assert pet["spritesheetPath"] == "spritesheet.png"

    for filename, size in ((pet["spritesheetPath"], (1536, 2288)), ("spritesheet-6144x9152.png", (6144, 9152))):
        with (PACKAGE / filename).open("rb") as png:
            assert png.read(8) == b"\x89PNG\r\n\x1a\n", filename
            assert struct.unpack(">I4s", png.read(8)) == (13, b"IHDR"), filename
            header = png.read(13)
            assert struct.unpack(">I", png.read(4))[0] == zlib.crc32(b"IHDR" + header)
            width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", header)
            assert (width, height) == size, filename
            assert (depth, color, compression, filtering) == (8, 6, 0, 0), filename  # 8-bit RGBA
            assert interlace in (0, 1)

            # At the first pixel every PNG row filter predicts zero. Decode just
            # that pixel to distinguish a transparent margin from an opaque RGBA sheet.
            probe = zlib.decompressobj()
            first_pixel = bytearray()
            while True:
                chunk_size, kind = struct.unpack(">I4s", png.read(8))
                data = png.read(chunk_size)
                (crc,) = struct.unpack(">I", png.read(4))
                assert len(data) == chunk_size and crc == zlib.crc32(data, zlib.crc32(kind)), (filename, kind)
                if kind == b"IDAT" and len(first_pixel) < 5:
                    first_pixel.extend(probe.decompress(data, 5 - len(first_pixel)))
                if kind == b"IEND":
                    assert chunk_size == 0 and not png.read(1)
                    break
            assert len(first_pixel) == 5 and first_pixel[0] <= 4 and first_pixel[4] == 0, filename


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("state", (
    "fresh", "upgrade", "stage-empty", "stage-manifest", "stage-complete",
    "previous-removed", "target-moved", "published", "wrong-atlas",
))
def test_trixie_install(tmp_path: Path, shell: str, state: str) -> None:
    """Run the real installer against disposable on-disk states of the directory swap."""
    home = tmp_path / "Codex home"
    pets, backups = home / "pets", home / "pet-backups"
    target, stage, previous = pets / "trixie", pets / ".trixie-install", backups / "trixie.previous"
    package = PACKAGE
    script = "install.sh" if shell == "bash" else "install.ps1"
    native_files = ("pet.json", "spritesheet.png")
    # The old format is opaque to the installer. Distinct bytes reveal if it
    # silently keeps the wrong backup or rotates the same version twice.
    old_files = {"pet.json": b'{"id":"trixie","spritesheetPath":"spritesheet.webp"}', "spritesheet.webp": b"old sheet"}
    sentinel = pets / "other-pet" / "keep"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_bytes(b"unrelated pet")

    if state not in ("fresh", "target-moved", "published"):
        target.mkdir()
        for name, contents in old_files.items():
            (target / name).write_bytes(contents)
    if state not in ("fresh", "previous-removed"):
        previous.mkdir(parents=True)
        if state in ("target-moved", "published"):
            for name, contents in old_files.items():
                (previous / name).write_bytes(contents)
        else:
            (previous / "earlier").write_bytes(b"older backup")
    if state in ("stage-empty", "stage-manifest", "stage-complete", "previous-removed", "target-moved"):
        stage.mkdir()
        if state != "stage-empty":
            shutil.copyfile(PACKAGE / "pet.json", stage / "pet.json")
        if state not in ("stage-empty", "stage-manifest"):
            shutil.copyfile(PACKAGE / "spritesheet.png", stage / "spritesheet.png")
    if state == "published":
        target.mkdir()
        for name in native_files:
            shutil.copyfile(PACKAGE / name, target / name)
    if state == "wrong-atlas":
        package = tmp_path / "bad package"
        package.mkdir()
        shutil.copyfile(PACKAGE / script, package / script)
        shutil.copyfile(PACKAGE / "spritesheet.png", package / "spritesheet.png")
        manifest = json.loads((PACKAGE / "pet.json").read_text(encoding="utf-8"))
        manifest["spritesheetPath"] = "spritesheet-6144x9152.png"
        (package / "pet.json").write_text(json.dumps(manifest), encoding="utf-8")

    env = {**os.environ, "CODEX_HOME": home.as_posix()}
    env.pop("BASH_ENV", None)
    if shell == "powershell":
        executable = shutil.which("powershell")
        assert executable, "Windows PowerShell is required to test install.ps1"
        command = [executable, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                   "-File", str(package / script), "-InstallRoot", str(home)]
    else:
        if state == "fresh":
            # Git must check out this script with Unix line endings even on Windows.
            attr = subprocess.check_output(["git", "-C", str(REPO), "check-attr", "-z", "eol", "--",
                                            "codex-pet/Trixie/install.sh"])
            assert attr.split(b"\0")[1:3] == [b"eol", b"lf"]
        if os.name == "nt":
            # PATH may contain the WSL launcher. Locate Bash shipped with the active Git for Windows instead.
            exec_path = subprocess.check_output(["git", "--exec-path"], text=True).strip()
            executable = next((str(p / "bin/bash.exe") for p in Path(exec_path).parents if (p / "bin/bash.exe").is_file()), None)
        else:
            executable = shutil.which("bash")
        assert executable, "Bash is required to test install.sh"
        command = [executable, "--noprofile", "--norc", (package / script).as_posix()]

    runs = 2 if state in ("fresh", "upgrade") else 1
    for attempt in range(runs):
        before = {p: p.stat().st_mtime_ns for d in (target, previous) if d.is_dir() for p in d.iterdir()}
        result = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, errors="replace", timeout=30, check=False)
        diagnostic = f"{command!r} exited {result.returncode}; stdout: {result.stdout or '<empty>'}; stderr: {result.stderr or '<empty>'}"
        assert not stage.exists() and sentinel.read_bytes() == b"unrelated pet", diagnostic
        if state == "wrong-atlas":
            assert result.returncode != 0 and "spritesheetPath" in result.stderr, diagnostic
            assert {p.name: p.read_bytes() for p in target.iterdir()} == old_files
            assert {p.name: p.read_bytes() for p in previous.iterdir()} == {"earlier": b"older backup"}
            return
        assert result.returncode == 0, diagnostic
        assert {p.name for p in target.iterdir()} == set(native_files)
        assert all((target / name).read_bytes() == (PACKAGE / name).read_bytes() for name in native_files)
        if state == "fresh":
            assert not previous.exists()
        else:
            assert {p.name: p.read_bytes() for p in previous.iterdir()} == old_files
        if attempt or state == "published":
            assert all(p.stat().st_mtime_ns == stamp for p, stamp in before.items())
