#!/usr/bin/env python3
"""Offline structural validator for the FSCR repository.

Checks (all local, no network access):

1. Every JSON schema under ``schemas/`` is a valid Draft 2020-12 schema.
2. Every ``SKILL.md`` has YAML front matter that validates against
   ``schemas/skill-manifest.schema.json`` and declares a unique ``skill_id``.
3. Every tracked ``*.json`` file parses as UTF-8 JSON without a byte-order mark.
4. The ``project/_template`` state and artifact-index templates validate
   against their schemas.
5. Optionally (``--project <id>``), a workspace created by
   ``core/project-mgmt/project-workspace-initializer`` validates against the
   project-state, artifact-index and skill-run schemas.

Known pre-existing manifest failures are listed in
``validate_repo_known_issues.json`` so CI fails only on new regressions.
Entries that no longer fail are reported as stale so the baseline shrinks.

Exit codes: 0 = pass, 1 = validation failures, 2 = usage or setup error.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

try:
    import yaml
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource
except ImportError as exc:  # pragma: no cover - environment guard
    sys.stderr.write(
        f"error: missing dependency ({exc.name}). "
        "Install with: python3 -m pip install pyyaml jsonschema\n"
    )
    sys.exit(2)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_DIR = REPO_ROOT / "schemas"
KNOWN_ISSUES = Path(__file__).with_name("validate_repo_known_issues.json")
FRONT_MATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n", re.S)
TEMPLATE_CHECKS = {
    "project/_template/state/project-state.template.json": "project-state.schema.json",
    "project/_template/artifacts/artifact-index.template.json": "artifact-index.schema.json",
}


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.counts: dict[str, int] = {}

    def error(self, message: str) -> None:
        self.errors.append(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def count(self, key: str, value: int) -> None:
        self.counts[key] = value


def rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def tracked_files(patterns: Iterable[str]) -> list[Path]:
    """Return git-tracked files matching patterns, or a filesystem walk outside git."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--", *patterns],
            cwd=REPO_ROOT,
            check=True,
            capture_output=True,
        ).stdout
        return sorted(REPO_ROOT / p for p in out.decode("utf-8").split("\0") if p)
    except (OSError, subprocess.CalledProcessError):
        found: set[Path] = set()
        for pattern in patterns:
            glob = pattern.replace(":(glob)", "").replace("**/", "")
            found.update(p for p in REPO_ROOT.rglob(glob) if ".git" not in p.parts)
        return sorted(found)


def load_schemas(report: Report) -> tuple[dict[str, dict[str, Any]], Registry]:
    schemas: dict[str, dict[str, Any]] = {}
    resources = []
    for path in sorted(SCHEMA_DIR.glob("*.schema.json")):
        try:
            schema = json.loads(path.read_text(encoding="utf-8"))
            Draft202012Validator.check_schema(schema)
        except Exception as exc:  # noqa: BLE001 - report every schema problem
            report.error(f"{rel(path)}: invalid schema: {exc}")
            continue
        schemas[path.name] = schema
        resource = Resource.from_contents(schema)
        # Register under both the declared $id and the bare filename so relative
        # $refs such as "project-artifact.schema.json" resolve offline.
        if "$id" in schema:
            resources.append((schema["$id"], resource))
        resources.append((path.name, resource))
    report.count("schemas", len(schemas))
    return schemas, Registry().with_resources(resources)


def validator_for(schemas: dict[str, Any], registry: Registry, name: str) -> Draft202012Validator:
    return Draft202012Validator(schemas[name], registry=registry)


def first_errors(validator: Draft202012Validator, instance: Any, limit: int = 3) -> list[str]:
    errors = sorted(validator.iter_errors(instance), key=lambda e: list(e.absolute_path))
    messages = []
    for err in errors[:limit]:
        where = "/".join(str(p) for p in err.absolute_path) or "<root>"
        messages.append(f"{where}: {err.message}")
    return messages


def check_manifests(report: Report, validator: Draft202012Validator, known: set[str]) -> None:
    seen_ids: dict[str, str] = {}
    failing: set[str] = set()
    manifests = tracked_files([":(glob)**/SKILL.md"])
    for path in manifests:
        path_rel = rel(path)
        text = path.read_text(encoding="utf-8")
        match = FRONT_MATTER.match(text)
        if not match:
            failing.add(path_rel)
            if path_rel not in known:
                report.error(f"{path_rel}: missing YAML front matter")
            continue
        try:
            manifest = yaml.safe_load(match.group(1)) or {}
        except yaml.YAMLError as exc:
            failing.add(path_rel)
            if path_rel not in known:
                report.error(f"{path_rel}: front matter is not valid YAML: {exc}")
            continue
        problems = first_errors(validator, manifest)
        if problems:
            failing.add(path_rel)
            if path_rel not in known:
                for problem in problems:
                    report.error(f"{path_rel}: {problem}")
        skill_id = manifest.get("skill_id") if isinstance(manifest, dict) else None
        if isinstance(skill_id, str):
            if skill_id in seen_ids:
                report.error(f"{path_rel}: duplicate skill_id '{skill_id}' (also in {seen_ids[skill_id]})")
            else:
                seen_ids[skill_id] = path_rel
    for stale in sorted(known - failing):
        report.warn(f"known-issues entry now passes and can be removed: {stale}")
    report.count("skill manifests", len(manifests))
    report.count("known manifest issues", len(known & failing))


def check_json_files(report: Report) -> None:
    files = tracked_files([":(glob)**/*.json"])
    for path in files:
        raw = path.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            report.error(f"{rel(path)}: UTF-8 byte-order mark is not allowed")
            continue
        try:
            json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            report.error(f"{rel(path)}: invalid JSON: {exc}")
    report.count("JSON files", len(files))


def load_instance(path: Path) -> Any:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data.pop("$schema", None)  # editor hint, not part of the contract
    return data


def check_templates(report: Report, schemas: dict[str, Any], registry: Registry) -> None:
    for template, schema_name in TEMPLATE_CHECKS.items():
        path = REPO_ROOT / template
        if not path.exists():
            report.error(f"{template}: template is missing")
            continue
        for problem in first_errors(validator_for(schemas, registry, schema_name), load_instance(path)):
            report.error(f"{template}: {problem}")


def check_project(report: Report, schemas: dict[str, Any], registry: Registry, project_id: str) -> None:
    root = REPO_ROOT / "project" / project_id
    if project_id.startswith("_") or not root.is_dir():
        report.error(f"project/{project_id}: workspace not found (create it with initialize_project_workspace.py)")
        return
    targets = [
        (root / "state" / "project-state.json", "project-state.schema.json"),
        (root / "artifacts" / "artifact-index.json", "artifact-index.schema.json"),
    ]
    targets += [(p, "skill-run.schema.json") for p in sorted((root / "state" / "runs").glob("*.json"))]
    for path, schema_name in targets:
        if not path.exists():
            report.error(f"{rel(path)}: required workspace file is missing")
            continue
        try:
            instance = load_instance(path)
        except json.JSONDecodeError as exc:
            report.error(f"{rel(path)}: invalid JSON: {exc}")
            continue
        for problem in first_errors(validator_for(schemas, registry, schema_name), instance):
            report.error(f"{rel(path)}: {problem}")
    state_path = targets[0][0]
    if state_path.exists():
        state = load_instance(state_path)
        if isinstance(state, dict) and state.get("project_id") != project_id:
            report.error(f"{rel(state_path)}: project_id '{state.get('project_id')}' does not match folder '{project_id}'")
    report.count(f"project/{project_id} files", len(targets))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--project",
        action="append",
        default=[],
        metavar="PROJECT_ID",
        help="Also validate project/<PROJECT_ID> created by the workspace initializer. Repeatable.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Ignore the known-issues baseline and report every manifest failure.",
    )
    args = parser.parse_args(argv)

    report = Report()
    schemas, registry = load_schemas(report)
    if "skill-manifest.schema.json" not in schemas:
        sys.stderr.write("error: schemas/skill-manifest.schema.json could not be loaded\n")
        return 2

    known: set[str] = set()
    if not args.strict and KNOWN_ISSUES.exists():
        known = set(json.loads(KNOWN_ISSUES.read_text(encoding="utf-8")).get("skill_manifests", []))

    check_manifests(report, validator_for(schemas, registry, "skill-manifest.schema.json"), known)
    check_json_files(report)
    check_templates(report, schemas, registry)
    for project_id in args.project:
        check_project(report, schemas, registry, project_id)

    summary = ", ".join(f"{v} {k}" for k, v in report.counts.items())
    print(f"Checked: {summary}")
    for warning in report.warnings:
        print(f"WARN  {warning}")
    for error in report.errors:
        print(f"FAIL  {error}")
    if report.errors:
        print(f"\n{len(report.errors)} failure(s).")
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
