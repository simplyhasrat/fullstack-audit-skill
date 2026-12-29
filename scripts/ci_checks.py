#!/usr/bin/env python3
"""Repo checks that CI runs on every push and pull request.

Three things, all offline and stdlib-only so they run the same on a
laptop as in GitHub Actions:

1. ``fullstack-audit/SKILL.md`` frontmatter: ``name`` and
   ``description`` exist, ``name`` matches the folder name, and the
   description is under 1024 characters.
2. ``fullstack-audit.skill`` matches the ``fullstack-audit/`` folder
   (same files, same bytes, ``evals/`` excluded), so the packaged
   skill never drifts from the source. Editing ``SKILL.md`` without
   repackaging fails here.
3. Smoke test: ``recon.py`` runs clean on every eval app under
   ``fullstack-audit/evals/*/files/*`` and reports more than 0 files.

Run from the repo root: ``python scripts/ci_checks.py``
"""

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = ROOT / "fullstack-audit"
SKILL_FILE = ROOT / "fullstack-audit.skill"
MAX_DESCRIPTION = 1024


def _load_package_skill():
    """Load sibling package_skill.py without modifying sys.path."""
    pkg_path = Path(__file__).resolve().with_name("package_skill.py")
    spec = importlib.util.spec_from_file_location("package_skill", pkg_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {pkg_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


package_skill = _load_package_skill()


def _unquote_scalar(value):
    """Strip matching quotes and decode escapes for double-quoted strings."""
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return re.sub(r'\\(["\\])', r"\1", value[1:-1])
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1]
    return value


def _collect_block_scalar(lines, start_idx, indicator):
    """Read a YAML > or | block scalar starting after the header line."""
    raw_lines = []
    idx = start_idx
    while idx < len(lines):
        line = lines[idx]
        if not line[:1].isspace() and line.strip() == "---":
            break
        if line.strip() == "":
            raw_lines.append("")
            idx += 1
            continue
        if not line[:1].isspace():
            break
        raw_lines.append(line)
        idx += 1

    while raw_lines and raw_lines[-1] == "":
        raw_lines.pop()

    if indicator == ">":
        paragraphs = []
        current = []
        for line in raw_lines:
            if line == "":
                if current:
                    paragraphs.append(" ".join(current))
                    current = []
            else:
                current.append(line.strip())
        if current:
            paragraphs.append(" ".join(current))
        return "\n".join(paragraphs), idx

    # Literal block scalar '|': preserve internal newlines and relative indent.
    base_indent = min(
        (len(line) - len(line.lstrip()) for line in raw_lines if line),
        default=0,
    )
    stripped = [line[base_indent:] if line else "" for line in raw_lines]
    return "\n".join(stripped), idx


def parse_frontmatter(text):
    """Return frontmatter fields of a markdown file.

    Supports flat ``key: value`` pairs (quoted or unquoted, with ``\"``
    escape decoding for double-quoted strings) as well as ``>`` folded
    and ``|`` literal block scalars. A missing or unterminated block
    returns an empty dict.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fields = {}
    idx = 1
    while idx < len(lines):
        line = lines[idx]
        if not line[:1].isspace() and line.strip() == "---":
            return fields
        key, sep, value = line.partition(":")
        if not sep or line[:1].isspace():
            idx += 1
            continue
        key = key.strip()
        value = value.strip()
        if value in (">", "|"):
            fields[key], idx = _collect_block_scalar(lines, idx + 1, value)
            continue
        fields[key] = _unquote_scalar(value)
        idx += 1
    return {}


def check_frontmatter(skill_dir=SKILL_DIR):
    """Validate SKILL.md frontmatter; return a list of problems."""
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        return [f"{skill_md} is missing"]
    fields = parse_frontmatter(skill_md.read_text(encoding="utf-8"))
    problems = []
    name = fields.get("name", "")
    description = fields.get("description", "")
    if not name:
        problems.append("SKILL.md frontmatter has no name")
    elif name != skill_dir.name:
        problems.append(
            f"SKILL.md name {name!r} does not match folder {skill_dir.name!r}"
        )
    if not description:
        problems.append("SKILL.md frontmatter has no description")
    elif len(description) >= MAX_DESCRIPTION:
        problems.append(
            f"SKILL.md description is {len(description)} characters, "
            f"must be under {MAX_DESCRIPTION}"
        )
    return problems


def source_files(skill_dir=SKILL_DIR):
    """Map of packaged path -> bytes for everything that ships.

    Reuses ``package_skill.collect_files()`` as the single source of truth
    for file inclusion, junk exclusion, and deterministic POSIX ordering.
    """
    return {
        arcname: path.read_bytes()
        for arcname, path in package_skill.collect_files(skill_dir)
    }


def check_skill_sync(skill_dir=SKILL_DIR, skill_file=SKILL_FILE):
    """Verify the .skill zip matches the source folder byte for byte."""
    if not skill_file.is_file():
        return [f"{skill_file} is missing"]
    expected = source_files(skill_dir)
    try:
        with zipfile.ZipFile(skill_file) as archive:
            names = [n for n in archive.namelist() if not n.endswith("/")]
            packed = {name: archive.read(name) for name in names}
    except zipfile.BadZipFile:
        return [f"{skill_file} is not a valid zip archive"]
    problems = []
    # A duplicated entry would hide the stale copy behind the fresh one
    # in the dict above, so flag it instead of silently passing.
    for name in sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"{name} appears more than once in the .skill")
    for name in sorted(set(expected) - set(packed)):
        problems.append(f"{name} is in {skill_dir.name}/ but not in the .skill")
    for name in sorted(set(packed) - set(expected)):
        problems.append(f"{name} is in the .skill but not in {skill_dir.name}/")
    for name in sorted(set(expected) & set(packed)):
        if expected[name] != packed[name]:
            problems.append(
                f"{name} differs between {skill_dir.name}/ and the .skill "
                "(repackage it)"
            )
    return problems


def eval_apps(skill_dir=SKILL_DIR):
    """Every sample app the smoke test should run recon.py on."""
    apps = []
    for files_dir in sorted((skill_dir / "evals").glob("*/files")):
        apps.extend(p for p in sorted(files_dir.iterdir()) if p.is_dir())
    return apps


def smoke_recon(skill_dir=SKILL_DIR):
    """Run recon.py on each eval app; validate JSON inventory and SARIF 2.1.0."""
    recon = skill_dir / "scripts" / "recon.py"
    problems = []
    apps = eval_apps(skill_dir)
    if not apps:
        return ["no eval apps found under fullstack-audit/evals/*/files/*"]
    for app in apps:
        with tempfile.TemporaryDirectory() as tmp:
            json_out = Path(tmp) / "recon.json"
            sarif_out = Path(tmp) / "recon.sarif"
            try:
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(recon),
                        str(app),
                        "--json",
                        str(json_out),
                        "--sarif",
                        str(sarif_out),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                problems.append(f"recon.py timed out on {app.name}")
                continue
            if proc.returncode != 0:
                problems.append(
                    f"recon.py failed on {app.name}: {proc.stderr.strip()[:300]}"
                )
                continue
            try:
                data = json.loads(json_out.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                problems.append(f"recon.py wrote no valid JSON for {app.name}: {exc}")
                continue
            total = data.get("inventory", {}).get("total", 0)
            if not total:
                problems.append(f"recon.py reported 0 files for {app.name}")

            try:
                sarif = json.loads(sarif_out.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                problems.append(f"recon.py wrote no valid SARIF for {app.name}: {exc}")
                continue
            if not isinstance(sarif, dict):
                problems.append(
                    f"recon.py SARIF for {app.name} is not a JSON object"
                )
                continue
            if sarif.get("version") != "2.1.0":
                problems.append(
                    f"recon.py SARIF for {app.name} has version "
                    f"{sarif.get('version')!r}, expected '2.1.0'"
                )
            if not isinstance(sarif.get("runs"), list):
                problems.append(
                    f"recon.py SARIF for {app.name} has invalid or missing 'runs' list"
                )
    return problems


_LINK_TARGET_RE = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")
_LOCAL_PATH_RE = re.compile(
    r"(?:<skill-dir>/)?((?:references|scripts)/[^\s`'\"),:;]+)"
)


def check_skill_links(skill_dir=SKILL_DIR):
    """Verify local references/ and scripts/ paths cited in SKILL.md exist."""
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        return [f"{skill_md} is missing"]

    text = skill_md.read_text(encoding="utf-8")
    candidates = []
    for match in _LINK_TARGET_RE.finditer(text):
        target = match.group(1)
        if "://" in target or target.startswith(("mailto:", "#")):
            continue
        target = target.split("#", 1)[0].removeprefix("<skill-dir>/")
        if target.startswith(("references/", "scripts/")):
            candidates.append(target)

    for code in re.findall(r"`([^`]+)`", text):
        for part in code.split():
            if "://" in part:
                continue
            m = _LOCAL_PATH_RE.search(part)
            if m:
                candidates.append(m.group(1))

    root_resolved = skill_dir.resolve()
    problems = []
    for rel_path in dict.fromkeys(candidates):
        if rel_path.endswith("/") or any(ch in rel_path for ch in "<>*?"):
            continue
        target_path = (skill_dir / rel_path).resolve()
        if not target_path.is_relative_to(root_resolved) or not target_path.is_file():
            problems.append(f"SKILL.md references missing file: {rel_path}")
    return problems


_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")
_CITED_PATH_RE = re.compile(
    r"(?:<skill-dir>/)?((?:references|scripts)/[^\s`'\"),:;]+|(?<![A-Za-z0-9_./-])[A-Za-z0-9_-]+\.md(?![A-Za-z0-9_]))"
)


def _inside_skill(path, skill_dir):
    try:
        return path.resolve().is_relative_to(skill_dir.resolve())
    except OSError:
        return False


def check_stack_docs_registered(skill_dir=SKILL_DIR):
    """Every references/stacks/*.md file must be cited in SKILL.md."""
    skill_md = skill_dir / "SKILL.md"
    stacks_dir = skill_dir / "references" / "stacks"
    if not skill_md.is_file():
        return [f"{skill_md} is missing"]
    if not stacks_dir.is_dir():
        return [f"{stacks_dir} is missing"]
    text = skill_md.read_text(encoding="utf-8")
    problems = []
    for path in sorted(stacks_dir.glob("*.md")):
        cited = f"references/stacks/{path.name}"
        if cited not in text and path.name not in text:
            problems.append(f"orphan stack doc not registered in SKILL.md: {cited}")
    return problems


def check_reference_links(skill_dir=SKILL_DIR):
    """Verify local links and cited paths inside references/**/*.md resolve."""
    references = skill_dir / "references"
    if not references.is_dir():
        return [f"{references} is missing"]
    problems = []
    for md_path in sorted(references.rglob("*.md")):
        text = md_path.read_text(encoding="utf-8")
        candidates = []
        for match in _MD_LINK_RE.finditer(text):
            target = match.group(1)
            if "://" in target or target.startswith(("mailto:", "#")):
                continue
            candidates.append(target.split("#", 1)[0])
        for match in _CITED_PATH_RE.finditer(text):
            candidates.append(match.group(1))
        for raw in dict.fromkeys(candidates):
            if not raw or raw.endswith("/") or any(ch in raw for ch in "<>*?"):
                continue
            if raw.startswith(("references/", "scripts/")):
                target = (skill_dir / raw).resolve()
            else:
                target = (md_path.parent / raw).resolve()
            rel = md_path.relative_to(skill_dir).as_posix()
            if not _inside_skill(target, skill_dir):
                problems.append(f"{rel} references path outside skill: {raw}")
            elif not target.exists():
                problems.append(f"{rel} references missing path: {raw}")
    return problems


def check_eval_cases(skill_dir=SKILL_DIR):
    """Every eval directory needs case.yaml, prompt.md, a grader, and an app."""
    evals = skill_dir / "evals"
    if not evals.is_dir():
        return [f"{evals} is missing"]
    problems = []
    cases = [path for path in sorted(evals.iterdir()) if path.is_dir()]
    if not cases:
        return ["no eval cases found under fullstack-audit/evals/"]
    for case in cases:
        rel = case.relative_to(skill_dir).as_posix()
        if not (case / "case.yaml").is_file():
            problems.append(f"{rel} is missing case.yaml")
        if not (case / "prompt.md").is_file():
            problems.append(f"{rel} is missing prompt.md")
        graders = list((case / "graders").glob("*.md")) if (case / "graders").is_dir() else []
        if not graders:
            problems.append(f"{rel} is missing graders/*.md")
        files_dir = case / "files"
        apps = [path for path in files_dir.iterdir() if path.is_dir()] if files_dir.is_dir() else []
        if not apps:
            problems.append(f"{rel} is missing files/* app")
    return problems


def main():
    checks = [
        ("SKILL.md frontmatter", check_frontmatter),
        ("SKILL.md local links", check_skill_links),
        ("stack docs registered", check_stack_docs_registered),
        ("reference internal links", check_reference_links),
        ("eval case structure", check_eval_cases),
        (".skill package sync", check_skill_sync),
        ("recon.py smoke test", smoke_recon),
    ]
    failed = False
    for label, check in checks:
        problems = check()
        if problems:
            failed = True
            print(f"FAIL {label}")
            for problem in problems:
                print(f"  - {problem}")
        else:
            print(f"ok   {label}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
