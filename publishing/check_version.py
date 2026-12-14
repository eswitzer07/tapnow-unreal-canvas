"""Check that manifest.json's version and the newest CHANGELOG.md entry agree.

Unreal Canvas installs a plugin from a git tag. Set RELEASE_TAG (vX.Y.Z) to check a tag too.
"""
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    version = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))["version"]
    entry = re.search(r"^## \[([^\]]+)\]", (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), re.M)
    problems = []
    if not entry or entry.group(1) != version:
        problems.append(f"CHANGELOG.md's newest entry is {entry.group(1) if entry else 'missing'}, "
                        f"manifest.json says {version}")
    tag = os.environ.get("RELEASE_TAG", "")
    if tag and tag != f"v{version}":
        problems.append(f"release tag {tag} is not v{version}")
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    print(f"version {version} matches the changelog")
    return 0


if __name__ == "__main__":
    sys.exit(main())
