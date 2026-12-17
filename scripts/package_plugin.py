"""Build the standalone PyMOL Plugin Manager archive with the standard library."""

from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    """Package only client sources, icons and the client guide."""
    plugin = ROOT / "rfd4_pymol"
    target = ROOT / "dist" / "rfd4_pymol.zip"
    target.parent.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as staging:
        archive = Path(staging) / target.name
        with ZipFile(archive, "w", compression=ZIP_DEFLATED) as bundle:
            for pattern in ("*.py", "widgets/*.py", "icons/*.png", "README.md"):
                for path in sorted(plugin.glob(pattern)):
                    bundle.write(path, path.relative_to(ROOT).as_posix())
        archive.replace(target)
    print(target)


if __name__ == "__main__":
    main()
