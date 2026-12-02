"""Build the same content fingerprints used by Flask for public static URLs."""
import hashlib
import json
from pathlib import Path

directory = Path(__file__).resolve().parent
static_root = directory.parents[1] / "static"
versions = {
    path.relative_to(static_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    for path in sorted(static_root.rglob("*"))
    if path.is_file() and not path.is_symlink() and not path.name.startswith(".")
}
(directory / "asset-versions.generated.json").write_text(json.dumps(versions) + "\n")
