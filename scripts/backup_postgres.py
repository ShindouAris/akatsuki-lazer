"""Create and validate a PostgreSQL archive from the local Compose stack."""

import argparse
import os
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    path = args.output.resolve()
    if path.exists():
        parser.error("Output file already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    command = ["docker", "compose", "exec", "-T", "postgres"]
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".backup-", delete=False) as archive:
            temporary = Path(archive.name)
            subprocess.run(command + ["pg_dump", "-U", "postgres", "-Fc", "osu"], stdout=archive, cwd=ROOT, check=True)
        with temporary.open("rb") as archive:
            subprocess.run(command + ["pg_restore", "--list"], stdin=archive, cwd=ROOT,
                           stdout=subprocess.DEVNULL, check=True)
        os.link(temporary, path)
        print(f"{path} ({path.stat().st_size:,} bytes)")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
