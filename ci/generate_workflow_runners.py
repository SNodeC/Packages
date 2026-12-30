"""Render the runner allowlist used before GitHub Actions assigns a runner."""

import argparse
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from common import namespace


def validate_browse_paths(catalog):
    paths = catalog.get("distribution_browse_paths", {})
    if not isinstance(paths, dict):
        raise ValueError("invalid distribution browse paths")

    for distribution, path in paths.items():
        targets = catalog["targets"]
        if (not any(t["distribution"] == distribution for t in targets) or not isinstance(path, str) or len(path) > 255
                or any(part in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", part) for part in path.split("/"))
                or any(namespace(t).is_relative_to(path) != (t["distribution"] == distribution) for t in targets)):
            raise ValueError(f"invalid browse path for {distribution}")

    return None


def routes(catalog):
    configured = catalog["runners"]
    if {target["runner"] for target in catalog["targets"]} != configured.keys() or not configured:
        raise ValueError("catalog runners must match the labels used by its targets")
    mapping = {}
    for target in catalog["targets"]:
        identifier, label = target["id"], target["runner"]
        if (identifier in mapping or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", identifier)
                or not re.fullmatch(r"[A-Za-z0-9._-]+", label)
                or not re.fullmatch(r"[A-Z0-9]+", configured[label]["runner_arch"])):
            raise ValueError(f"invalid catalog runner route {identifier!r}")
        mapping[identifier] = label
    return f"    runs-on: ${{{{ fromJSON('{json.dumps(mapping, separators=(',', ':'))}')[inputs.target] || 'ubuntu-24.04' }}}}\n"


def update(workflow, route, check):
    text = workflow.read_text()
    before, marker, rest = text.partition("    # BEGIN catalog runner routes\n")
    _, end, after = rest.partition("    # END catalog runner routes\n")
    if not marker or not end:
        raise ValueError(f"missing runner route markers in {workflow.name}")
    generated = before + marker + route + end + after
    if check and generated != text:
        raise SystemExit(f"{workflow.name} runner routes are stale; run python3 ci/generate_workflow_runners.py")
    if not check:
        workflow.write_text(generated)
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    options = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    catalog = json.loads((root / "ci/targets.json").read_text())
    validate_browse_paths(catalog)
    update(root / ".github/workflows/build.yml", routes(catalog), options.check)
    return None


if __name__ == "__main__":
    main()
