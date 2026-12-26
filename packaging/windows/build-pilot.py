"""Build the offline Windows x64 pilot with NSIS and uv from any supported host."""
from __future__ import annotations

import argparse
from hashlib import sha256
import os
from pathlib import Path
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
import tomllib
from urllib.request import urlretrieve
from zipfile import ZipFile

PYTHON_VERSION = "3.13.17"
PYTHON_ARCHIVE_SHA256 = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"
MSVC_ARCHIVE_SHA256 = "7aca0477c32519e54d888102ecf02495c8c05f83d61858a73bf75958ddc29835"
MSVC_DLL_SHA256 = "dc1a23807996fa7876a73df67568e1d447e11c100bdcd55bd93c16102b342264"
MSVC_URL = ("https://download.visualstudio.microsoft.com/download/pr/abe25094-a33b-4d5d-8ada-f9e2e1bdd7a0/"
            + MSVC_ARCHIVE_SHA256.upper() + "/VC_redist.x64.exe")
PACKAGING = Path(__file__).resolve().parent
ROOT = PACKAGING.parents[1]


def stage_runtime(directory: Path, archive: Path, offline: bool) -> None:
    if sha256(archive.read_bytes()).hexdigest() != PYTHON_ARCHIVE_SHA256:
        raise SystemExit("The Windows Python archive failed SHA-256 verification")
    with ZipFile(archive) as bundled_python:
        bundled_python.extractall(directory)
    (directory / "python313._pth").write_text("python313.zip\n.\nLib/site-packages\nimport site\n", encoding="ascii")
    dependencies = directory / "Lib" / "site-packages"
    command = [
        "uv", "pip", "install", "--target", str(dependencies), "--python-platform", "x86_64-pc-windows-msvc",
        "--python-version", "3.13", "--require-hashes", "--only-binary", ":all:",
        "-r", str(PACKAGING / "runtime-win-x64.txt"),
    ]
    subprocess.run(command + (["--offline"] if offline else []), check=True)
    for scripts in (dependencies / "bin", dependencies / "Scripts"):
        if scripts.is_dir():
            shutil.rmtree(scripts)
    shutil.copytree(ROOT / "src" / "rasp", directory / "rasp", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def stage_msvc_runtime(archive: Path, output: Path, sevenzip: str) -> None:
    data = archive.read_bytes()
    if sha256(data).hexdigest() != MSVC_ARCHIVE_SHA256:
        raise SystemExit("The Microsoft Visual C++ archive failed SHA-256 verification")
    # The pinned Microsoft installer is a WiX Burn bootstrapper. The second
    # cabinet contains the x64 minimum runtime cabinet at member a4.
    offset = 0
    while (offset := data.find(b"MSCF", offset)) != -1:
        size = struct.unpack_from("<I", data, offset + 8)[0]
        if 2_000_000 < size <= len(data) - offset and data[offset + 24:offset + 26] == bytes((3, 1)):
            cabinet = archive.parent / "msvc-payload.cab"
            cabinet.write_bytes(data[offset:offset + size])
            break
        offset += 4
    else:
        raise SystemExit("The expected Microsoft Visual C++ cabinet was not found")
    minimum_cab = cabinet.with_name("msvc-minimum.cab")
    minimum_cab.write_bytes(subprocess.check_output([sevenzip, "x", "-so", str(cabinet), "a4"]))
    dll = subprocess.check_output([sevenzip, "x", "-so", str(minimum_cab), "msvcp140.dll_amd64"])
    if sha256(dll).hexdigest() != MSVC_DLL_SHA256:
        raise SystemExit("The x64 msvcp140.dll failed SHA-256 verification")
    output.write_bytes(dll)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--makensis", default="makensis")
    parser.add_argument("--python-archive", type=Path)
    parser.add_argument("--sevenzip", default="7zz")
    parser.add_argument("--msvc-archive", type=Path)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    if args.offline and (args.python_archive is None or args.msvc_archive is None):
        parser.error("--offline requires --python-archive and --msvc-archive")
    output = args.output.resolve()
    if output.suffix.lower() != ".exe":
        parser.error("--output must end in .exe")
    output.parent.mkdir(parents=True, exist_ok=True)
    with (ROOT / "pyproject.toml").open("rb") as config:
        version = tomllib.load(config)["project"]["version"].partition("a")[0]
    prefix = "/" if os.name == "nt" else "-"
    with TemporaryDirectory(prefix="college-schedule-build-") as temp:
        work = Path(temp)
        archive = args.python_archive or work / "python.zip"
        if args.python_archive is None:
            urlretrieve(f"https://www.python.org/ftp/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-embed-amd64.zip", archive)
        runtime = work / "runtime"
        stage_runtime(runtime, archive, args.offline)
        msvc_archive = work / "vc_redist.x64.exe"
        if args.msvc_archive is None:
            urlretrieve(MSVC_URL, msvc_archive)
        else:
            shutil.copyfile(args.msvc_archive, msvc_archive)
        stage_msvc_runtime(msvc_archive, runtime / "msvcp140.dll", args.sevenzip)
        candidate = work / output.name
        subprocess.run([
            args.makensis, f"{prefix}WX", f"{prefix}INPUTCHARSET", "UTF8",
            f"{prefix}DOUTPUT_FILE={candidate}", f"{prefix}DPAYLOAD_DIR={runtime}",
            f"{prefix}DPRODUCT_VERSION={version}.0", str(PACKAGING / "pilot-installer.nsi"),
        ], check=True)
        shutil.copyfile(candidate, output)
    print(f"{sha256(output.read_bytes()).hexdigest()}  {output.name}")


if __name__ == "__main__":
    main()
