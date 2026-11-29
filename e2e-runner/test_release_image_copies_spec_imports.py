"""Every file the release specs import is copied into the release runner image.

`frontend/tests/release/security-controls.spec.ts` imported
`frontend/src/test/security-response-policy.ts`, which `e2e-runner/Dockerfile` did not
copy. Playwright stopped loading the suite, and every browser journey of the 0.1.1
campaign (run 46304826448) and the nightly read BLOCKED with "no recorded execution".
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "e2e-runner" / "Dockerfile"
SPECS = ROOT / "frontend" / "tests" / "release"
RELATIVE_IMPORT = re.compile(r"""(?:from|import)\s*\(?\s*['"](\.{1,2}/[^'"]+)['"]""")


def _copied_sources() -> list[str]:
    """Repository paths the final image stage copies from the build context."""
    stages = DOCKERFILE.read_text(encoding="utf-8").split("\nFROM ")
    sources = []
    for line in stages[-1].splitlines():
        parts = line.split()
        if parts[:1] == ["COPY"] and not any(p.startswith("--from=") for p in parts):
            sources += [p.rstrip("/") for p in parts[1:-1] if not p.startswith("--")]
    return sources


def _resolve(importer: Path, spec: str) -> Path:
    target = (importer.parent / spec).resolve()
    for candidate in (target, *(target.with_name(target.name + ext) for ext in (".ts", ".tsx", ".js", ".mjs"))):
        if candidate.is_file():
            return candidate
    raise AssertionError(f"{importer.relative_to(ROOT)} imports {spec}, which does not exist")


def _imported_files() -> set[Path]:
    pending = sorted(SPECS.rglob("*.ts"))
    seen: set[Path] = set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        for spec in RELATIVE_IMPORT.findall(current.read_text(encoding="utf-8")):
            pending.append(_resolve(current, spec))
    return seen


def _covered(path: Path, sources: list[str]) -> bool:
    relative = path.relative_to(ROOT).as_posix()
    return any(relative == source or relative.startswith(source + "/") for source in sources)


IGNOREFILE = ROOT / "e2e-runner" / "Dockerfile.dockerignore"


def _pattern(glob: str) -> re.Pattern[str]:
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] == "*":
            out, i = out + "[^/]*", i + 1
        else:
            out, i = out + re.escape(glob[i]), i + 1
    return re.compile(out)


def _in_build_context(relative: str) -> bool:
    """The ignore file's verdict for ``relative``: the last matching line wins.

    A line also matches every path under a directory it names, as an exclusion of
    the directory excludes what it holds (the allow-list re-includes each level).
    """
    included = True
    for raw in IGNOREFILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        regex = _pattern(line[1:] if negate else line)
        parts = relative.split("/")
        prefixes = ["/".join(parts[: n + 1]) for n in range(len(parts))]
        if any(regex.fullmatch(p) for p in prefixes):
            included = negate
    return included


def test_every_file_the_release_specs_import_is_in_the_image():
    sources = _copied_sources()
    missing = sorted(p.relative_to(ROOT).as_posix() for p in _imported_files() if not _covered(p, sources))

    assert missing == [], f"add a COPY to e2e-runner/Dockerfile for: {missing}"


def test_every_file_the_release_specs_import_is_in_the_build_context():
    ignored = sorted(
        p.relative_to(ROOT).as_posix() for p in _imported_files()
        if not _in_build_context(p.relative_to(ROOT).as_posix())
    )

    assert ignored == [], f"re-include in e2e-runner/Dockerfile.dockerignore: {ignored}"


def test_the_ignore_reading_matches_the_allow_list():
    assert _in_build_context("frontend/tests/release/session.spec.ts")
    assert _in_build_context("frontend/package.json")
    assert not _in_build_context("frontend/src/App.tsx")
    assert not _in_build_context("backend/app/main.py")
    assert not _in_build_context("frontend/node_modules/x/index.js")


def test_the_guard_sees_the_policy_module_import():
    """The import that broke the campaign is found, so the guard is not vacuous."""
    imported = {p.relative_to(ROOT).as_posix() for p in _imported_files()}

    assert "frontend/src/test/security-response-policy.ts" in imported
