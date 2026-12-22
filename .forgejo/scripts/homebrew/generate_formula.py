from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from string import Template

REPO = "cloudiful/git-ai-commit"
FORMULA_PATH = Path("Formula/git-ai-commit.rb")
TEMPLATE_PATH = Path(__file__).with_name("formula.rb.tmpl")

STABLE_TAG = re.compile(r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
SHA256_DIGEST = re.compile(r"^sha256:([0-9a-f]{64})$")
FORMULA_VERSION = re.compile(r'^\s*version "([^"]*)"\s*$', re.MULTILINE)
STABLE_VERSION = (
    r"(?P<major>0|[1-9][0-9]*)"
    r"\.(?P<minor>0|[1-9][0-9]*)"
    r"\.(?P<patch>0|[1-9][0-9]*)"
)
STABLE_URL = re.compile(
    r'^\s*url "https://github\.com/'
    + re.escape(REPO)
    + r"/releases/download/v"
    + STABLE_VERSION
    + r'/(?P<asset>[^"/]+)"\s*$',
    re.MULTILINE,
)

ASSETS = {
    "git-ai-commit-macos-arm64": "MACOS_ARM64",
    "git-ai-commit-linux-amd64": "LINUX_AMD64",
}
EXTRA_ASSETS = (
    "git-ai-commit-linux-amd64-musl",
    "git-ai-commit-windows-amd64.zip",
    "git-ai-commit-windows-amd64.msi",
    "SHA256SUMS",
)
EXPECTED_ASSETS = frozenset(ASSETS) | frozenset(EXTRA_ASSETS)
ARCHIVE_SUFFIX = ".tar.zst"
ARCHIVE_ASSETS = frozenset(
    {
        "git-ai-commit-macos-arm64.tar.zst",
        "git-ai-commit-linux-amd64.tar.zst",
        "git-ai-commit-linux-amd64-musl.tar.zst",
        "git-ai-commit-windows-amd64.zip",
        "git-ai-commit-windows-amd64.msi",
        "SHA256SUMS",
    }
)


class FormulaError(Exception):
    pass


def parse_version(tag: str) -> tuple[int, int, int]:
    match = STABLE_TAG.fullmatch(tag or "")
    if not match:
        raise FormulaError(
            f"release tag must be stable vMAJOR.MINOR.PATCH: {tag!r}"
        )
    return tuple(int(part) for part in match.groups())


def format_version(version: tuple[int, int, int]) -> str:
    return "v" + ".".join(str(part) for part in version)


def expected_download_url(tag: str, asset: str) -> str:
    return (
        f"https://github.com/{REPO}/releases/download/"
        f"{tag}/{asset}"
    )


def validate_release(
    release: object, tag: str | None = None
) -> tuple[tuple[int, int, int], dict[str, str]]:
    if not isinstance(release, dict):
        raise FormulaError("release metadata must be a JSON object")

    release_tag = release.get("tag_name")
    version = parse_version(str(release_tag))
    if tag is not None and release_tag != tag:
        raise FormulaError(
            f"release tag {release_tag!r} does not match requested tag {tag!r}"
        )
    if release.get("draft") is not False:
        raise FormulaError(f"release {release_tag} is a draft or has no draft flag")
    if release.get("prerelease") is not False:
        raise FormulaError(
            f"release {release_tag} is a prerelease or has no prerelease flag"
        )

    assets = release.get("assets")
    if not isinstance(assets, list):
        raise FormulaError(f"release {release_tag} has no asset list")

    by_name: dict[str, dict] = {}
    for asset in assets:
        if not isinstance(asset, dict):
            raise FormulaError(f"release {release_tag} contains a malformed asset")
        name = asset.get("name")
        if not isinstance(name, str) or not name:
            raise FormulaError(f"release {release_tag} contains an unnamed asset")
        if name in by_name:
            raise FormulaError(f"duplicate release asset: {name}")
        by_name[name] = asset

    names = set(by_name)
    if names == ARCHIVE_ASSETS:
        expected_assets = ARCHIVE_ASSETS
        archive = True
    elif names == EXPECTED_ASSETS:
        expected_assets = EXPECTED_ASSETS
        archive = False
    else:
        archive = any(name.endswith(ARCHIVE_SUFFIX) for name in names)
        expected_assets = ARCHIVE_ASSETS if archive else EXPECTED_ASSETS
        details = []
        missing = sorted(expected_assets - names)
        unexpected = sorted(names - expected_assets)
        if missing:
            details.append("missing " + ", ".join(missing))
        if unexpected:
            details.append("unexpected " + ", ".join(unexpected))
        raise FormulaError(
            "release assets do not match the expected set (" + "; ".join(details) + ")"
        )

    formula_assets = {
        (name + ARCHIVE_SUFFIX if archive else name): prefix
        for name, prefix in ASSETS.items()
    }

    values: dict[str, str] = {}
    for name in sorted(expected_assets):
        asset = by_name[name]
        if asset.get("state") != "uploaded":
            raise FormulaError(
                f"release asset {name} is not uploaded: {asset.get('state')!r}"
            )

        digest = asset.get("digest")
        digest_match = SHA256_DIGEST.fullmatch(digest if isinstance(digest, str) else "")
        if not digest_match:
            raise FormulaError(
                f"release asset {name} has no sha256 digest: {digest!r}"
            )

        url = asset.get("browser_download_url")
        expected = expected_download_url(str(release_tag), name)
        if url != expected:
            raise FormulaError(
                f"release asset {name} has unexpected download URL: {url!r}"
            )

        if name in formula_assets:
            prefix = formula_assets[name]
            values[f"{prefix}_URL"] = expected
            values[f"{prefix}_SHA256"] = digest_match.group(1)

    if archive:
        values["INSTALL_LINE"] = 'bin.install "git-ai-commit"'
    else:
        values["INSTALL_LINE"] = (
            'bin.install Dir["git-ai-commit-*"].first => "git-ai-commit"'
        )

    return version, values


def render_formula(
    release: object, tag: str | None = None
) -> tuple[tuple[int, int, int], str]:
    version, values = validate_release(release, tag)
    template = Template(TEMPLATE_PATH.read_text(encoding="utf-8"))
    text = template.substitute(values)
    if not text.endswith("\n"):
        text += "\n"
    return version, text


def existing_version(text: str) -> tuple[int, int, int]:
    versions: set[tuple[int, int, int]] = set()
    assets: set[str] = set()
    kinds: set[bool] = set()
    for match in STABLE_URL.finditer(text):
        url_version = "v{}.{}.{}".format(
            match.group("major"), match.group("minor"), match.group("patch")
        )
        versions.add(parse_version(url_version))
        asset = match.group("asset")
        archive = asset.endswith(ARCHIVE_SUFFIX)
        kinds.add(archive)
        if archive:
            asset = asset[: -len(ARCHIVE_SUFFIX)]
        assets.add(asset)

    if not versions:
        raise FormulaError("existing formula has no canonical release download URL")
    if len(kinds) > 1:
        raise FormulaError("existing formula mixes raw and tar.zst download URLs")
    if len(versions) > 1:
        listed = ", ".join(sorted(format_version(item) for item in versions))
        raise FormulaError(
            f"existing formula mixes release versions in download URLs: {listed}"
        )

    missing = sorted(set(ASSETS) - assets)
    unexpected = sorted(assets - set(ASSETS))
    if missing or unexpected:
        details = []
        if missing:
            details.append("missing " + ", ".join(missing))
        if unexpected:
            details.append("unexpected " + ", ".join(unexpected))
        raise FormulaError(
            "existing formula canonical release URLs do not match the expected "
            "assets (" + "; ".join(details) + ")"
        )

    url_version = versions.pop()
    declared = FORMULA_VERSION.search(text)
    if declared is not None:
        try:
            declared_version = parse_version("v" + declared.group(1))
        except FormulaError as error:
            raise FormulaError(
                f"existing formula version is invalid: {error}"
            ) from error
        if declared_version != url_version:
            raise FormulaError(
                "existing formula declares version "
                f"{format_version(declared_version)} but its download URLs use "
                f"{format_version(url_version)}"
            )

    return url_version


def check_existing_formula(
    text: str, version: tuple[int, int, int], overwrite: bool = False
) -> None:
    current = existing_version(text)
    if current > version:
        raise FormulaError(
            f"refusing to downgrade existing {format_version(current)} "
            f"formula to {format_version(version)}"
        )
    if current == version and not overwrite:
        raise FormulaError(
            f"existing formula already declares {format_version(version)} "
            "with different content"
        )


def write_formula(path: Path, text: str) -> None:
    fd, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=".git-ai-commit-", suffix=".rb"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def load_release(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise FormulaError(f"cannot read {path}: {error}") from error
    except json.JSONDecodeError as error:
        raise FormulaError(f"invalid JSON in {path}: {error}") from error


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Render the git-ai-commit Homebrew formula."
    )
    parser.add_argument("--tag", help="stable release tag, for example v0.1.17")
    parser.add_argument(
        "--tap", type=Path, help="tap checkout to write Formula/git-ai-commit.rb in"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the formula without writing to the tap",
    )
    parser.add_argument(
        "--release-json",
        type=Path,
        required=True,
        help="read release metadata from this snapshot JSON file",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    overwrite = os.environ.get("OVERWRITE_RELEASE", "").strip().lower() in ("true", "1")
    try:
        release = load_release(args.release_json)
        version, text = render_formula(release, args.tag)

        formula_path = None
        existing_text = None
        if args.tap is not None:
            formula_path = args.tap / FORMULA_PATH
            if formula_path.exists():
                existing_text = formula_path.read_text(encoding="utf-8")
                if existing_text != text:
                    check_existing_formula(existing_text, version, overwrite)
            elif not formula_path.parent.is_dir():
                raise FormulaError(
                    f"not a tap checkout (missing {formula_path.parent}): {args.tap}"
                )

        if args.dry_run:
            sys.stdout.write(text)
            return 0

        if formula_path is None:
            raise FormulaError("--tap is required unless --dry-run is set")
        if existing_text == text:
            print(f"unchanged {formula_path}")
            return 0

        write_formula(formula_path, text)
        print(f"wrote {formula_path}")
        return 0
    except FormulaError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
