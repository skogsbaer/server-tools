#!/usr/bin/env python3
#Checks for updates that are not handled by unattended-upgrades 

from __future__ import annotations
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

thisDir = os.path.dirname(os.path.abspath(__file__))
topDir = os.path.abspath(os.path.join(thisDir, ".."))

DOCKER_HUB_API = "https://hub.docker.com/v2/repositories"

verbose = False


def info(msg: str) -> None:
    if verbose:
        ts = datetime.now().replace(microsecond=0).isoformat()
        print(f"{ts}: {msg}", flush=True)


def run(cmd: list[str], timeoutSec: float | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeoutSec, check=False)


def fetchJson(url: str, timeoutSec: float = 15) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeoutSec) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# Pinned Docker image checks (docker-compose.yml, traefik/docker-compose.yml)
# ---------------------------------------------------------------------------

@dataclass
class ImageRef:
    raw: str  # the image reference as it appears in a compose file, e.g. "postgres:18.6-alpine"
    source: str  # the compose file it was found in (for reporting purposes)

    def splitTag(self) -> tuple[str, str]:
        (repo, sep, tag) = self.raw.rpartition(":")
        return (repo, tag) if sep else (self.raw, "latest")

    def dockerHubRepoPath(self) -> str | None:
        (repo, _tag) = self.splitTag()
        parts = repo.split("/")
        if len(parts) == 1:
            return f"library/{parts[0]}"  # official image, e.g. "postgres" -> "library/postgres"
        if len(parts) == 2 and "." not in parts[0] and ":" not in parts[0]:
            return repo  # "namespace/repo", e.g. "certbot/certbot"
        return None  # a dot/colon in the first component means a non-Docker-Hub registry host


def parseComposeImages(path: str) -> list[ImageRef]:
    """Extracts the values of all uncommented `image:` entries from a compose file."""
    result: list[ImageRef] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            m = re.match(r"image:\s*(\S+)\s*$", stripped)
            if m:
                result.append(ImageRef(raw=m.group(1), source=path))
    return result


def getTagDigest(repoPath: str, tag: str) -> str | None:
    url = f"{DOCKER_HUB_API}/{repoPath}/tags/{tag}"
    try:
        return fetchJson(url).get("digest")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


_VERSION_RE = re.compile(r"^(v?)(\d+(?:\.\d+)*)(.*)$")


def _parseVersionTag(tag: str) -> tuple[str, tuple[int, ...], str] | None:
    """Splits a tag like 'v3.7.13' or '18.6-alpine' into (prefix, version tuple, suffix)."""
    m = _VERSION_RE.match(tag)
    if not m:
        return None
    try:
        version = tuple(int(p) for p in m.group(2).split("."))
    except ValueError:
        return None
    return (m.group(1), version, m.group(3))


@dataclass
class NewerTag:
    name: str
    sameSeries: bool  # same version except for the last (patch) component


def getNewerTags(repoPath: str, currentTag: str, pageSize: int = 100) -> list[NewerTag]:
    """Returns tags of the same shape as currentTag (same optional 'v' prefix and
    same suffix, e.g. '-alpine') that have a higher version number, newest first.
    `sameSeries` marks tags that only bump the last version component (e.g. a
    patch release of the same major.minor line), as opposed to a new major/minor
    release that may need more careful review."""
    parsedCurrent = _parseVersionTag(currentTag)
    if parsedCurrent is None:
        return []
    (prefix, currentVersion, suffix) = parsedCurrent
    url = f"{DOCKER_HUB_API}/{repoPath}/tags?page_size={pageSize}&ordering=last_updated"
    try:
        results: list[dict[str, Any]] = fetchJson(url).get("results", [])
    except urllib.error.HTTPError:
        return []
    newer: list[tuple[tuple[int, ...], NewerTag]] = []
    for entry in results:
        name = entry.get("name")
        if not name or name == currentTag:
            continue
        parsedCandidate = _parseVersionTag(name)
        if parsedCandidate is None:
            continue
        (candPrefix, candVersion, candSuffix) = parsedCandidate
        if candPrefix == prefix and candSuffix == suffix and candVersion > currentVersion:
            sameSeries = (len(candVersion) == len(currentVersion)
                          and candVersion[:-1] == currentVersion[:-1])
            newer.append((candVersion, NewerTag(name=name, sameSeries=sameSeries)))
    newer.sort(key=lambda p: p[0], reverse=True)
    return [tag for (_version, tag) in newer]


@dataclass
class ImageUpdateState:
    digests: dict[str, str] = field(default_factory=dict[str, str])

    @staticmethod
    def load(path: str) -> ImageUpdateState:
        if not os.path.exists(path):
            return ImageUpdateState()
        with open(path, encoding="utf-8") as f:
            digests: dict[str, str] = json.load(f).get("digests", {})
        return ImageUpdateState(digests=digests)

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"digests": self.digests}, f, indent=2)


def checkPinnedImages(composeFiles: list[str], state: ImageUpdateState) -> list[str]:
    messages: list[str] = []
    for composeFile in composeFiles:
        for imageRef in parseComposeImages(composeFile):
            (_repo, tag) = imageRef.splitTag()
            if tag == "latest":
                continue  # not pinned, `docker compose pull` already tracks upstream
            repoPath = imageRef.dockerHubRepoPath()
            if repoPath is None:
                continue
            info(f"Checking {imageRef.raw} (from {composeFile}) for updates ...")
            try:
                digest = getTagDigest(repoPath, tag)
                newerTags = getNewerTags(repoPath, tag)
            except (urllib.error.URLError, TimeoutError) as e:
                messages.append(f"- {imageRef.raw} ({composeFile}): could not check Docker Hub: {e}")
                continue
            if digest is not None:
                previous = state.digests.get(imageRef.raw)
                if previous is not None and previous != digest:
                    messages.append(
                        f"- {imageRef.raw} ({composeFile}): the image behind this tag was "
                        f"rebuilt upstream (digest changed). Run 'docker compose pull' and "
                        f"review before restarting the affected service."
                    )
                state.digests[imageRef.raw] = digest
            patchTags = [t.name for t in newerTags if t.sameSeries]
            otherTags = [t.name for t in newerTags if not t.sameSeries]
            if patchTags:
                messages.append(
                    f"- {imageRef.raw} ({composeFile}): patch update(s) of the same series "
                    f"available: {', '.join(patchTags[:5])}. Likely low-risk; consider bumping "
                    f"after testing."
                )
            if otherTags:
                messages.append(
                    f"- {imageRef.raw} ({composeFile}): newer major/minor release(s) available: "
                    f"{', '.join(otherTags[:5])}. Review the changelog before bumping."
                )
    return messages


# ---------------------------------------------------------------------------
# Host apt checks
# ---------------------------------------------------------------------------

def checkRebootRequired() -> str | None:
    if not os.path.exists("/var/run/reboot-required"):
        return None
    pkgsFile = "/var/run/reboot-required.pkgs"
    if os.path.exists(pkgsFile):
        with open(pkgsFile, encoding="utf-8") as f:
            pkgs = ", ".join(f.read().split())
        return f"A reboot is required (packages: {pkgs}). Unattended-upgrades never reboots automatically."
    return "A reboot is required. Unattended-upgrades never reboots automatically."


_APT_INST_RE = re.compile(r"^Inst (\S+) \[.*?\] \(([^)]*)\)")


def checkPendingAptUpgrades() -> list[str]:
    """Simulates a dist-upgrade and returns packages that have no distinct
    security pocket available (so unattended-upgrades won't touch them
    automatically), e.g. Docker Engine packages from Docker's own apt repo.
    Assumes the package lists are reasonably fresh (apt-daily.timer already
    refreshes them on a normal Ubuntu host)."""
    result = run(["apt-get", "-s", "dist-upgrade"], timeoutSec=120)
    other: list[str] = []
    for line in result.stdout.splitlines():
        m = _APT_INST_RE.match(line)
        if not m:
            continue
        (pkg, pocketInfo) = m.groups()
        if "-security" not in pocketInfo:
            other.append(pkg)
    return other


# ---------------------------------------------------------------------------
# Custom image checks: build staleness + pip-audit on its frozen Python deps
# ---------------------------------------------------------------------------

def checkCustomImageAge(image: str, maxAgeDays: int) -> str | None:
    result = run(["docker", "image", "inspect", "-f", "{{.Created}}", image], timeoutSec=30)
    if result.returncode != 0:
        return f"Image '{image}' was not found locally; skipped freshness check."
    created = result.stdout.strip()
    # Docker reports RFC3339 timestamps with up to 9 fractional digits;
    # datetime.fromisoformat only supports up to 6, so truncate.
    normalized = re.sub(r"(\.\d{6})\d*Z$", r"\1+00:00", created).replace("Z", "+00:00")
    try:
        createdAt = datetime.fromisoformat(normalized)
    except ValueError:
        return f"Could not parse build date '{created}' of image '{image}'."
    age = datetime.now(createdAt.tzinfo) - createdAt
    if age > timedelta(days=maxAgeDays):
        return (
            f"Image '{image}' was last built {age.days} days ago (on {createdAt.date()}). "
            f"Consider rebuilding it ('docker build -t {image} .') to pick up apt security "
            f"updates for its base image, then test and redeploy."
        )
    return None


def checkPipAudit(image: str, pipAuditBin: str, ignoredPackages: set[str], timeoutSec: int) -> list[str]:
    freeze = run(["docker", "run", "--rm", "--entrypoint", "python3", image, "-m", "pip", "freeze"],
                 timeoutSec=60)
    if freeze.returncode != 0:
        return [f"Could not extract installed Python packages from image '{image}': "
                f"{freeze.stderr.strip()}"]

    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
        f.write(freeze.stdout)
        frozenPath = f.name
    try:
        try:
            audit = run([pipAuditBin, "-r", frozenPath, "--format", "json", "--progress-spinner", "off"],
                        timeoutSec=timeoutSec)
        except FileNotFoundError:
            return [f"'{pipAuditBin}' is not installed; skipped Python dependency vulnerability check "
                     f"(install via 'pipx install pip-audit')."]
        except subprocess.TimeoutExpired:
            return [f"'{pipAuditBin}' timed out after {timeoutSec}s; skipped Python dependency "
                     f"vulnerability check."]
    finally:
        os.remove(frozenPath)

    try:
        deps: list[dict[str, Any]] = json.loads(audit.stdout).get("dependencies", [])
    except json.JSONDecodeError:
        return [f"Could not parse '{pipAuditBin}' output: {audit.stderr.strip() or audit.stdout.strip()}"]

    messages: list[str] = []
    ignoredCount = 0
    for dep in deps:
        name = dep.get("name")
        version = dep.get("version")
        vulns: list[dict[str, Any]] = dep.get("vulns") or []
        if not name or not vulns:
            continue
        if name.lower() in ignoredPackages:
            ignoredCount += 1
            continue
        ids: list[str] = []
        fixVersions: set[str] = set()
        for vuln in vulns:
            vulnId = vuln.get("id")
            if vulnId and vulnId not in ids:
                ids.append(vulnId)
            fixVersions.update(vuln.get("fix_versions") or [])
        shownIds = ", ".join(ids[:5]) + (f", +{len(ids) - 5} more" if len(ids) > 5 else "")
        fixInfo = f" Fix available: {', '.join(sorted(fixVersions))}." if fixVersions else " No fix available yet."
        messages.append(f"- {name} {version}: {len(ids)} known vulnerabilities ({shownIds}).{fixInfo}")
    if ignoredCount:
        messages.append(f"({ignoredCount} package(s) with known findings suppressed via --ignore-pip-package)")
    return messages


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------

def buildReport(composeFiles: list[str], customImage: str, maxImageAgeDays: int, state: ImageUpdateState,
                 pipAuditBin: str, ignoredPipPackages: set[str], pipAuditTimeoutSec: int,
                 skipPipAudit: bool) -> str | None:
    sections: list[str] = []

    reboot = checkRebootRequired()
    if reboot:
        sections.append("Reboot:\n" + reboot)

    info("Checking pending apt packages ...")
    pendingPkgs = checkPendingAptUpgrades()
    if pendingPkgs:
        sections.append(
            "Pending apt packages without a distinct security pocket (not auto-installed by "
            "unattended-upgrades; review manually, e.g. Docker Engine):\n" + ", ".join(pendingPkgs)
        )

    imageMessages = checkPinnedImages(composeFiles, state)
    if imageMessages:
        sections.append("Pinned Docker images:\n" + "\n".join(imageMessages))

    info(f"Checking build age of image '{customImage}' ...")
    customImageMsg = checkCustomImageAge(customImage, maxImageAgeDays)
    if customImageMsg:
        sections.append("Custom image freshness:\n" + customImageMsg)

    if not skipPipAudit:
        info(f"Running pip-audit against image '{customImage}' ...")
        pipAuditMessages = checkPipAudit(customImage, pipAuditBin, ignoredPipPackages, pipAuditTimeoutSec)
        if pipAuditMessages:
            sections.append(f"Python dependency vulnerabilities in image '{customImage}':\n"
                             + "\n".join(pipAuditMessages))

    return "\n\n".join(sections) if sections else None


def main() -> int:
    global verbose
    parser = argparse.ArgumentParser(
        description="Check for updates not covered by unattended-upgrades and report an error "
                    "(non-zero exit) if there is something to look at")
    parser.add_argument("--custom-image", default="praktomat",
                         help="name of the custom-built image to check for staleness and "
                              "Python dependency vulnerabilities (default: praktomat)")
    parser.add_argument("--compose-file", dest="composeFiles", action="append",
                         help="compose file to scan for pinned images (may be given multiple times); "
                              "defaults to this repo's docker-compose.yml and traefik/docker-compose.yml")
    parser.add_argument("--state-file", default=os.path.join(os.path.expanduser("~"),
                                                              ".praktomat_check_updates_state.json"),
                         help="where to persist previously seen image digests")
    parser.add_argument("--max-image-age-days", type=int, default=30,
                         help="warn if the custom image is older than this many days (default: 30)")
    parser.add_argument("--pip-audit-bin", default="pip-audit",
                         help="path to the pip-audit executable (default: 'pip-audit', resolved via "
                              "PATH; use an absolute path if cron's PATH doesn't include it, e.g. "
                              "after 'pipx install pip-audit')")
    parser.add_argument("--pip-audit-timeout", type=int, default=300,
                         help="timeout in seconds for the pip-audit run (default: 300)")
    parser.add_argument("--ignore-pip-package", dest="ignoredPipPackages", action="append", default=[],
                         help="package name (case-insensitive) whose pip-audit findings should be "
                              "suppressed, e.g. for a dependency that is deliberately pinned to an "
                              "older version; may be given multiple times")
    parser.add_argument("--skip-pip-audit", action="store_true",
                         help="skip the pip-audit check entirely (e.g. if pip-audit isn't installed)")
    parser.add_argument("--verbose", action="store_true",
                         help="print progress messages (discarded on a clean run by e.g. `chronic`)")
    args = parser.parse_args()
    verbose = args.verbose

    composeFiles = args.composeFiles or [
        os.path.join(topDir, "docker-compose.yml"),
        os.path.join(topDir, "traefik", "docker-compose.yml"),
    ]
    ignoredPipPackages = {p.lower() for p in args.ignoredPipPackages}

    info("New check-updates run ...")
    state = ImageUpdateState.load(args.state_file)
    try:
        report = buildReport(composeFiles, args.custom_image, args.max_image_age_days, state,
                              args.pip_audit_bin, ignoredPipPackages, args.pip_audit_timeout,
                              args.skip_pip_audit)
    finally:
        state.save(args.state_file)

    if report is None:
        info("Nothing to report.")
        return 0

    print(report)
    return 1


if __name__ == "__main__":
    sys.exit(main())
