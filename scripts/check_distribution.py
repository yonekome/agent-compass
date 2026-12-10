"""Check that wheel and source distribution contain only release files."""

import argparse
from email.parser import BytesParser
import re
import tarfile
import zipfile
from pathlib import Path, PurePosixPath


PACKAGE = re.compile(r"agent_compass/(?:providers/)?[a-z_][a-z0-9_]*\.py")
SDIST_ROOT = re.compile(r"agent[_-]compass-[^/]+")
DIST_INFO = re.compile(r"agent_compass-[^/]+\.dist-info")
WHEEL_METADATA = {"METADATA", "WHEEL", "RECORD", "entry_points.txt", "top_level.txt"}
SDIST_METADATA = {"PKG-INFO", "SOURCES.txt", "dependency_links.txt", "entry_points.txt", "top_level.txt"}
SDIST_FILES = {"README.md", "README.en.md", "CHANGELOG.md", "SECURITY.md",
               "LICENSE", "MANIFEST.in", "pyproject.toml", "setup.cfg", "PKG-INFO"}


def verify_entries(entries, *, wheel):
    sources = set()
    for name in entries:
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"unsafe archive path: {name}")
        if not wheel:
            if len(path.parts) < 2 or not SDIST_ROOT.fullmatch(path.parts[0]):
                raise ValueError(f"unexpected source archive root: {name}")
            path = PurePosixPath(*path.parts[1:])
        if PACKAGE.fullmatch(path.as_posix()):
            sources.add(path.as_posix())
            continue
        if wheel:
            allowed = len(path.parts) == 2 and DIST_INFO.fullmatch(path.parts[0]) and path.name in WHEEL_METADATA
            allowed |= len(path.parts) == 3 and DIST_INFO.fullmatch(path.parts[0]) and path.parts[1:] == ("licenses", "LICENSE")
        else:
            allowed = path.as_posix() in SDIST_FILES or (
                len(path.parts) == 2 and path.parts[0] == "agent_compass.egg-info" and path.name in SDIST_METADATA)
        if not allowed:
            raise ValueError(f"unexpected distribution file: {name}")
    return sources


def verify_metadata(raw):
    metadata = BytesParser().parsebytes(raw)
    if (metadata["License-Expression"] != "MIT" or metadata["License-File"] != "LICENSE"
            or metadata["Version"] != "0.1.0a0" or metadata.get_all("Requires-Dist")):
        raise ValueError("unexpected license, Alpha version, or runtime dependency")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    license_bytes = (repo / "LICENSE").read_bytes()
    try:
        wheel, = args.directory.glob("*.whl")
        source, = args.directory.glob("*.tar.gz")
        with zipfile.ZipFile(wheel) as archive:
            metadata, = (name for name in archive.namelist() if name.endswith(".dist-info/METADATA"))
            dist_info = metadata.rsplit("/", 1)[0]
            if archive.read(f"{dist_info}/licenses/LICENSE") != license_bytes:
                raise ValueError("wheel does not contain the repository MIT license")
            verify_metadata(archive.read(metadata))
            wheel_files = verify_entries((entry.filename for entry in archive.infolist() if not entry.is_dir()), wheel=True)
        with tarfile.open(source) as archive:
            members = archive.getmembers()
            if any(not (entry.isfile() or entry.isdir()) for entry in members):
                raise ValueError("source archive contains a non-regular entry")
            licenses = [entry for entry in members if len(PurePosixPath(entry.name).parts) == 2
                        and PurePosixPath(entry.name).name == "LICENSE"]
            from_sdist, = licenses
            if archive.extractfile(from_sdist).read() != license_bytes:
                raise ValueError("sdist license differs from the repository license")
            metadata, = (entry for entry in members if len(PurePosixPath(entry.name).parts) == 2
                         and PurePosixPath(entry.name).name == "PKG-INFO")
            verify_metadata(archive.extractfile(metadata).read())
            source_files = verify_entries((entry.name for entry in members if entry.isfile()), wheel=False)
        expected = {p.relative_to(repo).as_posix() for p in (repo / "agent_compass").rglob("*.py")}
        if not expected or wheel_files != expected or source_files != expected:
            raise ValueError("distribution and source package module lists differ")
    except (OSError, ValueError, KeyError, tarfile.TarError, zipfile.BadZipFile) as exc:
        parser.error(str(exc))
    print(f"Verified wheel and source distribution: {len(expected)} Python modules each")


if __name__ == "__main__":
    main()
