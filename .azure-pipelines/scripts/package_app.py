#!/usr/bin/env python3
"""Build a deterministic deployment ZIP and SHA-256 release manifest for an App Service directory.

Supports two packaging modes across the monorepo:
1. Explicit allowlist mode (`--include-file ...`), ideal for small Python apps like `snapshot-proxy`.
2. Directory tree mode (when `--include-file` is omitted), ideal for prebuilt Node.js apps like
   `sonic-build` and `azure-pipelines-wrapper` (including production `node_modules` while excluding
   dev/test/editor metadata).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

DEFAULT_EXCLUDED_SEGMENTS = frozenset(
    {
        ".git",
        ".github",
        ".vscode",
        "__pycache__",
        ".pytest_cache",
        ".nyc_output",
        "coverage",
        "test",
        "tests",
        "venv",
        ".venv",
        "antenv",
        "dist",
    }
)

FORBIDDEN_ARCHIVE_PATTERNS = (
    re.compile(r"(^|/)(\.git|\.vscode|__pycache__|\.pytest_cache)(/|$)"),
    re.compile(r"\.py[cod]$"),
    re.compile(r"(^|/)\.env(\..+)?$"),
    re.compile(r"\\"),
    re.compile(r"(^|/)\.\.(/|$)"),
)

TEXT_LF_EXTENSIONS = frozenset({".py", ".txt", ".json", ".yml", ".yaml", ".sh", ".js", ".mjs", ".cjs"})
TEXT_LF_FILENAMES = frozenset({".deployment"})

SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]+$")
HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
DETERMINISTIC_ZIP_TIMESTAMP = (2025, 1, 1, 0, 0, 0)


def resolve_git_sha(repo_dir: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def compute_sha256(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def collect_package_files(source_dir: Path, include_files: list[str] | None) -> list[str]:
    if include_files:
        collected: list[str] = []
        for rel_item in include_files:
            rel_posix = rel_item.replace("\\", "/").strip("/")
            candidate = source_dir / Path(rel_posix)
            if not candidate.is_file() or candidate.is_symlink():
                raise FileNotFoundError(f"Required runtime file missing or symlinked: {candidate}")
            collected.append(rel_posix)
        return sorted(set(collected))

    collected = []
    for item in source_dir.rglob("*"):
        if item.is_symlink() or not item.is_file():
            continue
        rel_parts = item.relative_to(source_dir).parts
        if any(part in DEFAULT_EXCLUDED_SEGMENTS for part in rel_parts):
            continue
        rel_posix = "/".join(rel_parts)
        if any(p.search(rel_posix) for p in FORBIDDEN_ARCHIVE_PATTERNS):
            continue
        if rel_posix.endswith((".md", ".zip", ".sha256")) or rel_posix.startswith("test_"):
            continue
        collected.append(rel_posix)

    if not collected:
        raise ValueError(f"No runtime files collected from {source_dir}")
    return sorted(collected)


def validate_zip_archive(
    zip_path: Path,
    source_dir_name: str,
    required_root_files: list[str],
) -> list[str]:
    parent_prefix_re = re.compile(rf"^{re.escape(source_dir_name)}/")
    with zipfile.ZipFile(zip_path, "r") as zf:
        corrupt_member = zf.testzip()
        if corrupt_member is not None:
            raise ValueError(f"Corrupt ZIP entry detected: {corrupt_member}")

        names = zf.namelist()
        for name in names:
            if parent_prefix_re.search(name):
                raise ValueError(f"ZIP entry '{name}' erroneously includes parent directory '{source_dir_name}/'")
            for pattern in FORBIDDEN_ARCHIVE_PATTERNS:
                if pattern.search(name):
                    raise ValueError(f"Forbidden entry '{name}' matched pattern '{pattern.pattern}'")

        missing = [item for item in required_root_files if item not in names]
        if missing:
            raise ValueError(f"ZIP archive is missing required files: {missing}")

        return names


def should_normalize_lf(rel_posix: str) -> bool:
    path_obj = Path(rel_posix)
    return path_obj.name in TEXT_LF_FILENAMES or path_obj.suffix.lower() in TEXT_LF_EXTENSIONS


def build_package(
    *,
    app_name: str,
    source_dir: Path,
    output_dir: Path,
    build_id: str,
    commit_sha: str,
    include_files: list[str] | None = None,
    runtime: str = "",
) -> dict[str, object]:
    if not SAFE_TOKEN_RE.match(app_name):
        raise ValueError(f"Invalid app_name '{app_name}'; only [A-Za-z0-9._-] characters are allowed.")
    if not SAFE_TOKEN_RE.match(build_id):
        raise ValueError(f"Invalid build_id '{build_id}'; only [A-Za-z0-9._-] characters are allowed.")
    if not HEX_SHA_RE.match(commit_sha):
        raise ValueError(f"Invalid commit_sha '{commit_sha}'; expected 7-40 hex characters.")

    source_dir = source_dir.resolve()
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Application directory does not exist: {source_dir}")

    files_to_pack = collect_package_files(source_dir, include_files)
    short_sha = commit_sha[:12].lower()
    version = f"{build_id}-{short_sha}"
    package_name = f"{app_name}-{version}.zip"
    embedded_metadata = {
        "application": app_name,
        "version": version,
        "buildId": build_id,
        "commitSha": commit_sha.lower(),
        "shortSha": short_sha,
        "runtime": runtime,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    zip_path = output_dir / package_name
    sha_path = output_dir / f"{package_name}.sha256"
    manifest_path = output_dir / "release-manifest.json"

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel_posix in files_to_pack:
            if rel_posix == "release-metadata.json":
                continue
            full_path = source_dir / Path(rel_posix)
            file_bytes = full_path.read_bytes()
            if should_normalize_lf(rel_posix):
                file_bytes = file_bytes.replace(b"\r\n", b"\n")
            info = zipfile.ZipInfo(filename=rel_posix, date_time=DETERMINISTIC_ZIP_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            mode = 0o100755 if rel_posix.endswith(".sh") else 0o100644
            info.external_attr = mode << 16
            zf.writestr(info, file_bytes)

        meta_info = zipfile.ZipInfo(filename="release-metadata.json", date_time=DETERMINISTIC_ZIP_TIMESTAMP)
        meta_info.compress_type = zipfile.ZIP_DEFLATED
        meta_info.create_system = 3
        meta_info.external_attr = 0o100644 << 16
        zf.writestr(meta_info, (json.dumps(embedded_metadata, indent=2) + "\n").encode("utf-8"))

    archived_files = validate_zip_archive(
        zip_path,
        source_dir_name=source_dir.name,
        required_root_files=include_files or [],
    )
    sha256_hex = compute_sha256(zip_path)
    sha_path.write_text(f"{sha256_hex}  {package_name}\n", encoding="utf-8", newline="\n")

    manifest: dict[str, object] = {
        "schemaVersion": 1,
        "application": app_name,
        "version": version,
        "buildId": build_id,
        "commitSha": commit_sha.lower(),
        "shortSha": short_sha,
        "runtime": runtime,
        "packageFileName": package_name,
        "packageSizeBytes": zip_path.stat().st_size,
        "sha256": sha256_hex,
        "fileCount": len(archived_files),
        "files": archived_files if len(archived_files) <= 50 else archived_files[:50],
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    return manifest


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-name", required=True, help="Logical application identifier (e.g. snapshotproxy).")
    parser.add_argument("--source-dir", type=Path, required=True, help="Application source directory.")
    parser.add_argument("--output-dir", type=Path, required=True, help="Output directory for ZIP and manifest.")
    parser.add_argument(
        "--include-file",
        action="append",
        dest="include_files",
        default=None,
        help="Relative file path inside --source-dir to include (repeatable). Omit to package filtered directory tree.",
    )
    parser.add_argument("--runtime", default="", help="Optional runtime label recorded in release-manifest.json.")
    parser.add_argument("--build-id", default=os.environ.get("BUILD_BUILDID", "local"))
    parser.add_argument("--commit-sha", default=os.environ.get("BUILD_SOURCEVERSION", ""))
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = Path(__file__).resolve().parents[2]
    commit_sha = args.commit_sha or resolve_git_sha(repo_root)
    manifest = build_package(
        app_name=args.app_name,
        source_dir=args.source_dir,
        output_dir=args.output_dir,
        build_id=str(args.build_id),
        commit_sha=commit_sha,
        include_files=args.include_files,
        runtime=args.runtime,
    )
    print(
        f"Packaged {manifest['packageFileName']} "
        f"({manifest['packageSizeBytes']} bytes, files={manifest['fileCount']}, sha256={manifest['sha256']})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
