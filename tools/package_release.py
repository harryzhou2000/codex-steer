"""Build portable artifacts and checksums from the repository root."""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
import zipfile
from importlib.metadata import distribution
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from codex_steer import __version__  # noqa: E402
from codex_steer.install import RUNTIME, skill_files, zipapp  # noqa: E402


def main():
    args = argparse.ArgumentParser()
    args.add_argument("--windows", action="store_true", help="Also build the native Windows executable.")
    args.add_argument("--no-isolation", action="store_true", help="Use preinstalled build dependencies.")
    options = args.parse_args()
    if options.windows and sys.platform != "win32":
        args.error("--windows must run on Windows")
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    flags = ["--no-isolation"] if options.no_isolation else []
    subprocess.run([sys.executable, "-m", "build", *flags], cwd=ROOT, check=True)
    archive = dist / "codex-steer.pyz"
    archive.write_bytes(zipapp())
    archive.chmod(0o755)
    with zipfile.ZipFile(dist / "codex-steer-skill.zip", "w") as output:
        for name, data in skill_files().items():
            output.writestr(zipfile.ZipInfo("codex-steer/" + name), data)
    if options.windows:
        work = ROOT / ".build/packager"
        work.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "PyInstaller",
                "--noconfirm",
                "--onedir",
                "--noupx",
                "--contents-directory",
                RUNTIME,
                "--name",
                "codex-steer",
                "--distpath",
                str(work / "windows"),
                "--workpath",
                str(work),
                "--specpath",
                str(work),
                "--add-data",
                str(ROOT / "codex_steer/skills") + ":codex_steer/skills",
                "--exclude-module",
                "pip",
                str(ROOT / "steer.py"),
            ],
            cwd=ROOT,
            check=True,
        )
        bundle = work / "windows/codex-steer"
        with zipfile.ZipFile(
            dist / "codex-steer-windows-x64.zip", "w", compression=zipfile.ZIP_DEFLATED
        ) as output:
            for item in sorted(bundle.rglob("*")):
                if item.is_file():
                    output.write(item, item.relative_to(bundle))
            output.write(ROOT / "README.md", "README.md")
            output.write(Path(sys.base_prefix) / "LICENSE.txt", "licenses/Python.txt")
            bootloader = distribution("pyinstaller")
            for path in bootloader.files or ():
                if path.name in {"COPYING.txt", "LICENSE"} and ".dist-info" in str(path):
                    output.write(bootloader.locate_file(path), "licenses/PyInstaller.txt")
    files = [
        archive,
        dist / "codex-steer-skill.zip",
        dist / f"codex_steer-{__version__}-py3-none-any.whl",
        dist / f"codex_steer-{__version__}.tar.gz",
    ]
    if options.windows:
        files.append(dist / "codex-steer-windows-x64.zip")
    with (dist / "SHA256SUMS").open("w", encoding="utf-8", newline="\n") as checks:
        for path in sorted(files):
            checks.write(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n")


if __name__ == "__main__":
    main()
