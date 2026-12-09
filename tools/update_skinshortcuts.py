#!/usr/bin/env python3
"""Stage the newest published Skin Shortcuts GitHub release in Later/."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile

from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET


UPSTREAM_REPO = "MikeSiLVO/script.skinshortcuts"
ADDON_ID = "script.skinshortcuts"

RELEASES_API = (
    f"https://api.github.com/repos/{UPSTREAM_REPO}/releases?per_page=100"
)

ASSET_API_BASE = (
    f"https://api.github.com/repos/{UPSTREAM_REPO}/releases/assets"
)

LATER_DIR = Path("Later")
NOW_ADDON_DIR = Path("Now") / ADDON_ID

USER_AGENT = "LongTime-SkinShortcuts-Updater"


def github_request(url: str, *, binary: bool = False):
    headers = {
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }

    if binary:
        headers["Accept"] = "application/octet-stream"
    else:
        headers["Accept"] = "application/vnd.github+json"

    return urllib.request.Request(url, headers=headers)


def fetch_json(url: str):
    request = github_request(url)

    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            return json.loads(response.read().decode("utf-8"))

    except urllib.error.HTTPError as exc:
        detail = exc.read(1000).decode("utf-8", "replace")
        raise RuntimeError(
            f"GitHub API returned HTTP {exc.code}: {detail}"
        ) from exc

    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Could not retrieve valid GitHub release metadata: {exc}"
        ) from exc


def release_timestamp(release):
    """Use publication time to identify the topmost visible release."""

    raw = release.get("published_at") or release.get("created_at")

    if not isinstance(raw, str) or not raw:
        return datetime.min.replace(tzinfo=timezone.utc)

    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def top_release():
    data = fetch_json(RELEASES_API)

    if not isinstance(data, list) or not data:
        raise RuntimeError(
            "The upstream GitHub Releases API returned no releases."
        )

    published = [
        item for item in data
        if isinstance(item, dict) and item.get("draft") is not True
    ]

    if not published:
        raise RuntimeError("No published upstream releases were returned.")

    # Include pre-releases. Do not use GitHub's 'Latest' flag.
    release = max(
        published,
        key=lambda item: (
            release_timestamp(item),
            int(item.get("id") or 0),
        ),
    )

    assets = release.get("assets")

    if not isinstance(assets, list):
        raise RuntimeError(
            "The topmost upstream release does not contain a valid assets list."
        )

    matches = [
        asset for asset in assets
        if (
            isinstance(asset, dict)
            and isinstance(asset.get("name"), str)
            and re.fullmatch(
                r"script\.skinshortcuts-[0-9A-Za-z.+~_-]+\.zip",
                asset["name"],
                re.IGNORECASE,
            )
        )
    ]

    if len(matches) != 1:
        raise RuntimeError(
            f"Topmost release {release.get('tag_name', '<unknown>')} "
            f"must contain exactly one {ADDON_ID}-*.zip asset; "
            f"found {len(matches)}. Refusing to fall back to an older release."
        )

    return release, matches[0]


def parse_digest(asset):
    digest = asset.get("digest")

    if not isinstance(digest, str) or not re.fullmatch(
        r"sha256:[0-9a-fA-F]{64}", digest
    ):
        raise RuntimeError(
            "GitHub did not provide a valid SHA-256 digest for the upstream ZIP."
        )

    return digest.split(":", 1)[1].lower()


def download_asset(asset, expected_sha256, expected_size, destination):
    asset_id = asset.get("id")

    if not isinstance(asset_id, int) or asset_id <= 0:
        raise RuntimeError(
            "The upstream release asset has an invalid GitHub asset ID."
        )

    url = f"{ASSET_API_BASE}/{asset_id}"
    request = github_request(url, binary=True)

    digest = hashlib.sha256()
    size = 0

    try:
        with (
            urllib.request.urlopen(request, timeout=120) as response,
            destination.open("wb") as output,
        ):
            while True:
                block = response.read(1024 * 1024)

                if not block:
                    break

                output.write(block)
                digest.update(block)
                size += len(block)

    except urllib.error.HTTPError as exc:
        detail = exc.read(1000).decode("utf-8", "replace")
        raise RuntimeError(
            f"GitHub asset download returned HTTP {exc.code}: {detail}"
        ) from exc

    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError(
            f"Could not download the upstream release ZIP: {exc}"
        ) from exc

    actual_sha256 = digest.hexdigest()

    if size != expected_size:
        raise RuntimeError(
            f"Downloaded ZIP size mismatch: expected {expected_size}, "
            f"received {size}."
        )

    if actual_sha256 != expected_sha256:
        raise RuntimeError(
            f"Downloaded ZIP SHA-256 mismatch: expected {expected_sha256}, "
            f"received {actual_sha256}."
        )

    if size == 0:
        raise RuntimeError("The upstream release ZIP is empty.")


def kodi_version_order(character):
    if character == "~":
        return -1

    if character.isalpha():
        return ord(character)

    return ord(character) + 256


def compare_versions(a, b):
    """Match the Kodi/Debian-style ordering used by LongTime's repo tools."""

    while a or b:
        text_a = re.match(r"\D*", a).group(0)
        text_b = re.match(r"\D*", b).group(0)

        a = a[len(text_a):]
        b = b[len(text_b):]

        for index in range(max(len(text_a), len(text_b))):
            order_a = (
                kodi_version_order(text_a[index])
                if index < len(text_a)
                else 0
            )

            order_b = (
                kodi_version_order(text_b[index])
                if index < len(text_b)
                else 0
            )

            if order_a != order_b:
                return -1 if order_a < order_b else 1

        num_a = re.match(r"\d*", a).group(0)
        num_b = re.match(r"\d*", b).group(0)

        a = a[len(num_a):]
        b = b[len(num_b):]

        value_a = int(num_a or 0)
        value_b = int(num_b or 0)

        if value_a != value_b:
            return -1 if value_a < value_b else 1

    return 0


def validate_zip(path):
    """Validate ZIP safety and return the version in its addon.xml."""

    try:
        archive = zipfile.ZipFile(path, "r")
    except (OSError, zipfile.BadZipFile) as exc:
        raise RuntimeError(
            f"Upstream asset is not a readable ZIP: {exc}"
        ) from exc

    with archive:
        infos = archive.infolist()
        files = [info for info in infos if not info.is_dir()]

        if not files:
            raise RuntimeError("Upstream ZIP contains no files.")

        seen = set()
        roots = set()

        for info in infos:
            raw = info.filename

            if "\\" in raw:
                raise RuntimeError(
                    f"ZIP contains a backslash path: {raw}"
                )

            normalized = raw.rstrip("/")

            if not normalized:
                continue

            if normalized.startswith("/") or re.match(
                r"^[A-Za-z]:", normalized
            ):
                raise RuntimeError(
                    f"ZIP contains an absolute path: {raw}"
                )

            parts = PurePosixPath(normalized).parts

            if ".." in parts or any(
                part in ("", ".") for part in parts
            ):
                raise RuntimeError(
                    f"ZIP contains an unsafe path: {raw}"
                )

            if any(part.startswith(".") for part in parts):
                raise RuntimeError(
                    f"ZIP contains a hidden path: {raw}"
                )

            if any(
                part.casefold() in {
                    "__pycache__",
                    "__macosx",
                    ".git",
                    ".svn",
                }
                for part in parts
            ):
                raise RuntimeError(
                    f"ZIP contains packaging junk: {raw}"
                )

            basename = parts[-1].casefold()

            if (
                basename in {
                    ".ds_store",
                    "thumbs.db",
                    "desktop.ini",
                    "ehthumbs.db",
                }
                or basename.endswith((".pyc", ".pyo"))
            ):
                raise RuntimeError(
                    f"ZIP contains packaging junk: {raw}"
                )

            folded = normalized.casefold()

            if folded in seen:
                raise RuntimeError(
                    f"ZIP contains a duplicate path: {raw}"
                )

            seen.add(folded)

            mode = (info.external_attr >> 16) & 0xFFFF

            if stat.S_ISLNK(mode):
                raise RuntimeError(
                    f"ZIP contains a symbolic link: {raw}"
                )

            # The add-on's top-level directory entry is allowed.
            if (
                info.is_dir()
                and len(parts) == 1
                and parts[0] == ADDON_ID
            ):
                roots.add(parts[0])
                continue

            if len(parts) < 2:
                raise RuntimeError(
                    f"ZIP file is outside the add-on root folder: {raw}"
                )

            roots.add(parts[0])

        if roots != {ADDON_ID}:
            raise RuntimeError(
                f"ZIP must contain only the top-level folder "
                f"{ADDON_ID}/; found: {sorted(roots)}"
            )

        bad_member = archive.testzip()

        if bad_member is not None:
            raise RuntimeError(
                f"ZIP CRC validation failed at {bad_member}."
            )

        addon_xml_path = f"{ADDON_ID}/addon.xml"

        if addon_xml_path not in archive.namelist():
            raise RuntimeError(
                f"Upstream ZIP is missing {addon_xml_path}."
            )

        try:
            root = ET.fromstring(archive.read(addon_xml_path))
        except ET.ParseError as exc:
            raise RuntimeError(
                f"Upstream addon.xml is invalid XML: {exc}"
            ) from exc

        if root.tag != "addon" or root.attrib.get("id") != ADDON_ID:
            raise RuntimeError(
                "Upstream ZIP's addon.xml has the wrong add-on ID."
            )

        version = root.attrib.get("version", "")

        if not re.fullmatch(
            r"[0-9A-Za-z][0-9A-Za-z.+~_-]{0,99}", version
        ):
            raise RuntimeError(
                f"Upstream addon.xml has an invalid or unsafe version: {version!r}"
            )

        return version


def inspect_local_package(path):
    try:
        with zipfile.ZipFile(path, "r") as archive:
            bad_member = archive.testzip()

            if bad_member is not None:
                raise RuntimeError(
                    f"{path} failed ZIP CRC validation at {bad_member}."
                )

            names = [
                name for name in archive.namelist()
                if not name.endswith("/")
            ]

            roots = {
                name.split("/", 1)[0] for name in names
            }

            if (
                roots != {ADDON_ID}
                or f"{ADDON_ID}/addon.xml" not in names
            ):
                raise RuntimeError(
                    f"{path} does not have the expected "
                    f"{ADDON_ID}/addon.xml structure."
                )

            root = ET.fromstring(
                archive.read(f"{ADDON_ID}/addon.xml")
            )

            addon_id = root.attrib.get("id", "")
            version = root.attrib.get("version", "")

            if (
                root.tag != "addon"
                or addon_id != ADDON_ID
                or not version
            ):
                raise RuntimeError(
                    f"{path} contains invalid add-on metadata."
                )

            return addon_id, version

    except (OSError, zipfile.BadZipFile, ET.ParseError) as exc:
        raise RuntimeError(
            f"Could not inspect existing package {path}: {exc}"
        ) from exc


def current_local_version():
    candidates = sorted(
        NOW_ADDON_DIR.glob(f"{ADDON_ID}-*.zip")
    )

    candidates += sorted(
        LATER_DIR.glob(f"{ADDON_ID}-*.zip")
    )

    if not candidates:
        raise RuntimeError(
            f"Could not find the current {ADDON_ID} ZIP "
            f"in Now/{ADDON_ID}/ or Later/."
        )

    versions = []

    for path in candidates:
        addon_id, version = inspect_local_package(path)

        if addon_id == ADDON_ID:
            versions.append(version)

    if not versions:
        raise RuntimeError(
            f"No valid {ADDON_ID} package was found in Now/ or Later/."
        )

    return max(
        versions,
        key=lambda value: VersionSortKey(value),
    )


class VersionSortKey:
    """Use LongTime's Kodi-compatible version comparator with max()."""

    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value

    def __lt__(self, other):
        return compare_versions(self.value, other.value) < 0

    def __eq__(self, other):
        return (
            isinstance(other, VersionSortKey)
            and compare_versions(self.value, other.value) == 0
        )


def write_summary(message):
    print(message)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")

    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(message.rstrip() + "\n")


def set_output(name, value):
    output_path = os.environ.get("GITHUB_OUTPUT")

    if output_path:
        with open(output_path, "a", encoding="utf-8") as output:
            output.write(f"{name}={value}\n")


def main():
    set_output("changed", "false")

    release, asset = top_release()

    expected_sha256 = parse_digest(asset)
    expected_size = asset.get("size")

    if not isinstance(expected_size, int) or expected_size <= 0:
        raise RuntimeError(
            "The upstream release asset has an invalid size."
        )

    tag = str(release.get("tag_name") or "")
    release_name = str(
        release.get("name") or tag or "Unnamed release"
    )
    asset_name = str(asset.get("name") or "")
    prerelease = bool(release.get("prerelease"))

    with tempfile.TemporaryDirectory(
        prefix="longtime-skinshortcuts-"
    ) as temporary:
        downloaded = Path(temporary) / asset_name

        download_asset(
            asset,
            expected_sha256,
            expected_size,
            downloaded,
        )

        upstream_version = validate_zip(downloaded)
        local_version = current_local_version()

        comparison = compare_versions(
            upstream_version,
            local_version,
        )

        if comparison <= 0:
            reason = (
                "already present"
                if comparison == 0
                else "local package is newer"
            )

            write_summary(
                "### Skin Shortcuts upstream release check\n"
                f"No change detected. Top upstream release is "
                f"`{upstream_version}` ({release_name}); "
                f"LongTime's highest package is "
                f"`{local_version}` ({reason}).\n"
                f"- Upstream tag: `{tag}`\n"
                f"- Pre-release: `{str(prerelease).lower()}`\n"
                f"- Asset: `{asset_name}`\n"
                f"- Size: `{expected_size:,}` bytes\n"
                f"- SHA-256: `{expected_sha256}`\n"
            )

            return 0

        LATER_DIR.mkdir(parents=True, exist_ok=True)

        destination = (
            LATER_DIR / f"{ADDON_ID}-{upstream_version}.zip"
        )

        if destination.exists():
            raise RuntimeError(
                "Refusing to overwrite an existing staged package: "
                f"{destination}"
            )

        destination.write_bytes(downloaded.read_bytes())

        # Validate the exact ZIP bytes that will be committed.
        staged_version = validate_zip(destination)

        staged_sha256 = hashlib.sha256(
            destination.read_bytes()
        ).hexdigest()

        if (
            staged_version != upstream_version
            or staged_sha256 != expected_sha256
        ):
            destination.unlink(missing_ok=True)

            raise RuntimeError(
                "The staged Skin Shortcuts package failed "
                "its final version/hash check."
            )

        set_output("changed", "true")
        set_output("zip_path", destination.as_posix())

        write_summary(
            "### Skin Shortcuts updated from upstream\n"
            f"- Release: `{release_name}`\n"
            f"- Release tag: `{tag}`\n"
            f"- Pre-release: `{str(prerelease).lower()}`\n"
            f"- Add-on version: `{local_version}` → "
            f"`{upstream_version}`\n"
            f"- Asset: `{asset_name}`\n"
            f"- Size: `{expected_size:,}` bytes\n"
            f"- SHA-256: `{expected_sha256}`\n"
            f"- Staged ZIP: `{destination.as_posix()}`\n"
            "The following repository build will publish it in "
            "Now/ and archive the superseded version.\n"
        )

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"::error::{error}", file=sys.stderr)
        raise SystemExit(1)
