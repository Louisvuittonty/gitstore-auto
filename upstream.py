"""Read the iOS catalog and public GitHub release asset metadata (no uploads)."""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime
from urllib.parse import unquote

_CATALOG_HOST = "git.hiwiki.org"
_CATALOG_URL = f"https://{_CATALOG_HOST}/zh-CN/platform/ios/_payload.json"
_SLICE = "slice:platform:ios:zh-CN"
_API_HOST = "api.github.com"
_GITHUB = "https://github.com/"
_PER_PAGE = 20
_MAX_PAGES = 2
_MAX_BYTES = 8 * 1024 * 1024
_OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
_REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_ASCII_URL = re.compile(r"[!-~]+")
_URI_PATH = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:@%/-]+")
_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ISO_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:[.][0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _valid_repo(owner, repo):
    return (
        isinstance(owner, str) and _OWNER.fullmatch(owner) is not None
        and isinstance(repo, str) and _REPO.fullmatch(repo) is not None
        and repo not in (".", "..")
    )


def _curl(url, headers, token, host):
    command = [
        "curl", "-q", "--globoff", "--proto", "=https", "--silent", "--compressed",
        "--connect-timeout", "5", "--max-time", "15",
        "--max-filesize", str(_MAX_BYTES), "--user-agent", "gitstore-auto/1.0",
        "--write-out", "\n%{http_code}\n%{redirect_url}",
    ]
    for header in headers:
        command.extend(("--header", header))
    if token:
        command.extend(("--header", "@-"))
    command.extend(("--url", url))
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    try:
        with subprocess.Popen(
            command, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.PIPE if token else subprocess.DEVNULL,
        ) as proc:
            try:
                if token:
                    # No credential in argv, the child's environment, or logs.
                    with proc.stdin:
                        proc.stdin.write(f"Authorization: Bearer {token}\n".encode("ascii"))
                # Cap decoded output even on older curl or chunked/compressed responses.
                output = proc.stdout.read(_MAX_BYTES + 8193)
                if len(output) > _MAX_BYTES + 8192:
                    raise RuntimeError(f"{host}: response too large")
                code = proc.wait(timeout=2)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError(f"{host}: could not complete curl request") from None
    if code == 63:
        raise RuntimeError(f"{host}: response too large")
    if code:
        raise RuntimeError(f"{host}: curl failed (exit {code})")
    try:
        body, status, target = output.rsplit(b"\n", 2)
        status = int(status)
        target = target.decode("ascii")
    except ValueError:
        raise RuntimeError(f"{host}: invalid HTTP response") from None
    if len(body) > _MAX_BYTES:
        raise RuntimeError(f"{host}: response too large")
    return body, status, target


def _get_json(url, host, token=None):
    if token and (host != _API_HOST or not re.fullmatch(r"[!-~]{1,1024}", token)):
        raise RuntimeError("Invalid GitHub authentication configuration")
    headers = ["Accept: application/json"]
    if host == _API_HOST:
        headers = [
            "Accept: application/vnd.github+json", "X-GitHub-Api-Version: 2022-11-28",
        ]
    for hop in range(3):  # Original request plus at most two same-host redirects.
        if (not url.startswith(f"https://{host}/") or not _ASCII_URL.fullmatch(url)
                or "\\" in url or "#" in url):
            raise RuntimeError(f"{host}: refused unsafe redirect or URL")
        body, status, target = _curl(url, headers, token, host)
        if status in (301, 302, 303, 307, 308) and target:
            url = target
            continue
        if status != 200:
            raise RuntimeError(f"{host}: HTTP {status}")
        try:
            return json.loads(body), hop != 0
        except (ValueError, RecursionError):
            raise RuntimeError(f"{host}: invalid JSON response") from None
    raise RuntimeError(f"{host}: too many redirects")


def _decode_catalog(payload) -> list[dict]:
    if not isinstance(payload, list) or not payload:
        raise RuntimeError("iOS catalog: invalid devalue payload")

    def ref(index):
        if type(index) is not int or not 0 <= index < len(payload):
            raise RuntimeError("iOS catalog: invalid devalue reference")
        return payload[index]

    try:
        wrapper = ref(payload[0]["data"])
        if not isinstance(wrapper, list) or len(wrapper) != 2 or wrapper[0] != "ShallowReactive":
            raise RuntimeError("iOS catalog: invalid ShallowReactive wrapper")
        data = ref(wrapper[1])
        section = ref(data[_SLICE])
        rows = ref(section["rows"])
        if not isinstance(rows, list):
            raise RuntimeError("iOS catalog: rows must be a list")
        result = []
        for index in rows:
            row = ref(index)
            if not isinstance(row, dict):
                raise RuntimeError("iOS catalog: invalid row")
            owner, repo, uid, category = (ref(row[k]) for k in ("owner", "repo", "ownerUid", "category"))
            desc_ref = row.get("description", -1)
            description = None if type(desc_ref) is int and desc_ref == -1 else ref(desc_ref)
            if (not _valid_repo(owner, repo) or type(uid) is not int or uid <= 0
                    or not isinstance(category, str) or not category.strip()
                    or (description is not None and not isinstance(description, str))):
                raise RuntimeError("iOS catalog: invalid row fields")
            result.append(dict(owner=owner, repo=repo, ownerUid=uid,
                               description=description or "", category=category))
        return result
    except (KeyError, TypeError):
        raise RuntimeError("iOS catalog: unexpected payload structure") from None


def fetch_catalog() -> list[dict]:
    """Fetch the Nuxt iOS catalog; raise RuntimeError on transport/schema failures."""
    payload, _ = _get_json(_CATALOG_URL, _CATALOG_HOST)
    return _decode_catalog(payload)


def _github_path(url):
    if not isinstance(url, str) or not url.startswith(_GITHUB):
        return []
    path = url[len(_GITHUB):]
    if not _URI_PATH.fullmatch(path) or _BAD_ESCAPE.search(path):
        return []
    parts = path.split("/")
    return parts if len(parts) >= 2 and _valid_repo(*parts[:2]) else []


def _decoded(segment):
    try:
        return unquote(segment, errors="strict")
    except UnicodeError:
        return None


def _iso_time(value):
    if not isinstance(value, str) or not _ISO_TIME.fullmatch(value):
        return ""
    try:
        # Strip fractional seconds for validation on Python 3.8 as well.
        zone = "+00:00" if value.endswith("Z") else value[-6:]
        datetime.fromisoformat(value[:19] + zone)
    except ValueError:
        return ""
    return value


def _asset_record(asset, scope, tag, date):
    if not isinstance(asset, dict) or asset.get("state", "uploaded") != "uploaded":
        return None
    name = asset.get("name")
    size = asset.get("size")
    if (not isinstance(name, str) or len(name) <= 4 or not name.lower().endswith(".ipa")
            or "/" in name or "\\" in name or _CONTROL.search(name)
            or type(size) is not int or size <= 0):
        return None
    url = asset.get("browser_download_url")
    parts = _github_path(url)
    if (len(parts) != 6 or parts[2:4] != ["releases", "download"]
            or (parts[0].lower(), parts[1].lower()) != scope
            or _decoded(parts[4]) != tag or not parts[5].lower().endswith(".ipa")
            or _decoded(parts[5]) != name):
        return None
    return dict(url=url, size=size, date=date, tag=tag, asset_updated=_iso_time(asset.get("updated_at")))


def fetch_versions(owner: str, repo: str) -> list[dict]:
    """Flatten assets from the three newest IPA releases in the bounded search window.

    Query 20 releases and, if necessary, at most one more page. Include published
    prereleases. An empty successful result is distinct from an HTTP/schema error.
    """
    if not _valid_repo(owner, repo):
        raise RuntimeError("Invalid GitHub owner or repository name")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    endpoint = f"https://{_API_HOST}/repos/{owner}/{repo}/releases?per_page={_PER_PAGE}"
    context = f"GitHub releases for {owner}/{repo}"
    releases = {}
    for page in range(1, _MAX_PAGES + 1):
        url = endpoint if page == 1 else f"{endpoint}&page={page}"
        try:
            values, redirected = _get_json(url, _API_HOST, token)
        except RuntimeError as exc:
            raise RuntimeError(f"{context}: {exc}") from None
        if not isinstance(values, list) or len(values) > _PER_PAGE:
            raise RuntimeError(f"{context}: invalid release list")
        for release in values:
            if not isinstance(release, dict) or type(release.get("draft", False)) is not bool:
                raise RuntimeError(f"{context}: invalid release entry")
            if release.get("draft", False):
                continue
            assets, tag, date = (release.get(k) for k in ("assets", "tag_name", "published_at"))
            if (not isinstance(assets, list) or not isinstance(tag, str) or _CONTROL.search(tag)
                    or "\\" in tag or any(p in ("", ".", "..") for p in tag.split("/"))
                    or not _iso_time(date) or len(date) != 20 or not date.endswith("Z")):
                raise RuntimeError(f"{context}: invalid published release metadata")
            scope = (owner.lower(), repo.lower())
            if redirected:
                # GitHub can redirect a renamed repo via its numeric repository ID.
                path = _github_path(release.get("html_url"))
                if path[2:4] == ["releases", "tag"] and _decoded("/".join(path[4:])) == tag:
                    scope = (path[0].lower(), path[1].lower())
            records = [record for asset in assets if (record := _asset_record(asset, scope, tag, date))]
            if records:
                releases.setdefault(tag, records)
        if len(releases) >= 3 or len(values) < _PER_PAGE:
            break
    latest = sorted(releases.values(), key=lambda records: records[0]["date"], reverse=True)[:3]
    return [record for records in latest for record in records]
