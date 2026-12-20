"""Compare a v-prefixed release tag with the package and runtime versions."""

import argparse
import ast
import json
import re
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 with the existing pytest dependencies
    import tomli as tomllib


ROOT = Path(__file__).resolve().parents[1]


def python_version(path: Path, name: str) -> str:
    """Read the constant without importing the package or any of its dependencies."""
    nodes = ast.parse(path.read_text(encoding="utf-8")).body
    values = [
        node.value for node in nodes if isinstance(node, ast.Assign)
        for target in node.targets if isinstance(target, ast.Name) and target.id == name
    ]
    if len(values) != 1:
        raise ValueError(f"Expected one assignment to {name} in {path}")
    return ast.literal_eval(values[0])


def versions(root: Path) -> dict[str, str]:
    sdk = root / "sdk/typescript"
    lock = json.loads((sdk / "package-lock.json").read_text(encoding="utf-8"))
    # version.ts contains just one exported literal. Never interpolate the tag into a pattern.
    ts = re.fullmatch(
        r"""\s*export\s+const\s+SDK_VERSION\s*=\s*(["'])([^"'\r\n]+)\1\s*;?\s*""",
        (sdk / "src/version.ts").read_text(encoding="utf-8"),
    )
    if not ts:
        raise ValueError("Expected an exported SDK_VERSION literal in sdk/typescript/src/version.ts")
    result = {
        "sdk/typescript/package.json": json.loads((sdk / "package.json").read_text(encoding="utf-8"))["version"],
        "sdk/typescript/package-lock.json": lock["version"],
        "sdk/typescript/package-lock.json (root package)": lock["packages"][""]["version"],
        "sdk/typescript/src/version.ts": ts[2],
    }
    for path, name in (
        ("sdk/python/agent_tracedown/tracer.py", "SDK_VERSION"),
        ("server/tracedown_server/__init__.py", "__version__"),
    ):
        result[path] = python_version(root / path, name)
    for path in ("sdk/python/pyproject.toml", "server/pyproject.toml"):
        with (root / path).open("rb") as file:
            result[path] = tomllib.load(file)["project"]["version"]
    return result


def check_version(tag: str, root: Path = ROOT) -> None:
    if not tag.startswith("v") or len(tag) == 1:
        raise ValueError(f"Expected a v-prefixed version tag, got {tag!r}")
    mismatches = [f"{path} has {value!r}" for path, value in versions(root).items() if value != tag[1:]]
    if mismatches:
        raise ValueError(f"Version mismatch for {tag!r}\n" + "\n".join(mismatches))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    try:
        check_version(parser.parse_args().tag)
    except ValueError as error:
        raise SystemExit(str(error))
