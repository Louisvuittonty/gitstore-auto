#!/usr/bin/env python3
"""Incrementally refresh the two ESign feeds without losing the last good data."""

import argparse
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import ipa_metadata
import upstream

ROOT = Path(__file__).resolve().parent
MIRROR = 'https://gh-proxy.com/'
CATEGORIES = {
    'media': ('Entertainment', '#FF2D55'), 'game': ('Games', '#FF9500'),
    'ai': ('Productivity', '#34C759'), 'productivity': ('Productivity', '#34C759'),
    'dev': ('Developer', '#0A84FF'),
}


def clean(value, maxlen=200):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ''
    return ' '.join(str(value).split())[:maxlen]


def iso(value):
    if not value:
        return ''
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
    except (ValueError, OverflowError):
        pass
    return ''


def repo_key(url):
    """Extract the public release origin; never accept an arbitrary host."""
    if not isinstance(url, str):
        return None
    u = urlsplit(url)
    if (u.scheme, u.netloc) != ('https', 'github.com') or u.query or u.fragment:
        return None
    m = re.fullmatch(r'/([\w.-]+)/([\w.-]+)/releases/download/.+/[^/]+\.ipa', u.path, re.I | re.ASCII)
    return '/'.join(m.groups()).lower() if m else None


def key_for_row(row):
    return f"{row['owner']}/{row['repo']}".lower()


def catalog_with_extras(path):
    rows = upstream.fetch_catalog()
    if not rows:
        raise ValueError('the iOS catalog is empty; no source was changed')
    if not path.exists():
        return rows
    extras = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(extras, list):
        raise ValueError(f'{path.name}: expected a list of repositories')
    by_key = {key_for_row(row): row for row in rows}
    seen = set()
    for i, row in enumerate(extras, 1):
        where = f'{path.name}: entry {i}'
        if not isinstance(row, dict) or not upstream._valid_repo(row.get('owner'), row.get('repo')):
            raise ValueError(f'{where}: invalid GitHub owner or repository')
        for field in ('description', 'category', 'iconURL'):
            if field in row and not isinstance(row[field], str):
                raise ValueError(f'{where}: expected a string for {field}')
        if 'iconURL' in row:
            image = urlsplit(row['iconURL'])
            if image.scheme != 'https' or not image.hostname or image.username is not None:
                raise ValueError(f'{where}: iconURL must be a public HTTPS URL')
        key = key_for_row(row)
        if key in seen:
            raise ValueError(f'{where}: duplicate extra repository')
        seen.add(key)
        # Only query a project once if the upstream catalog later lists it too.
        by_key[key] = {**by_key.get(key, {}), **row}
    return list(by_key.values())


def icon_for(row):
    if row.get('iconURL'):
        return row['iconURL']
    uid = row.get('ownerUid')
    if uid and str(uid).isdigit():
        avatar = f'https://cdn.jsdelivr.net/gh/in-face/github_imgs@main/avatars/avatar-{uid}.webp'
    else:
        avatar = 'https://github.com/' + quote(row['owner'], safe='') + '.png'
    return 'https://wsrv.nl/?url=' + quote(avatar, safe='') + '&w=160&h=160&output=png&fit=cover'


def read_feed(path, mirrored=False):
    src = json.loads(path.read_text(encoding='utf-8'))
    apps = src.get('apps') if isinstance(src, dict) else None
    if not (isinstance(apps, list) and apps and src.get('identifier')):
        raise ValueError(f'{path.name}: empty or invalid starting feed')
    seen = set()
    for app in apps:
        bid = app['bundleIdentifier']
        versions = app['versions']
        if not bid or bid in seen or not versions:
            raise ValueError(f'{path.name}: duplicate bundle ID or empty versions')
        seen.add(bid)
        for v in versions:
            url = v['downloadURL']
            origin = url.removeprefix(MIRROR) if mirrored else url
            if not repo_key(origin) or type(v['size']) is not int or v['size'] < 1 or not iso(v['date']):
                raise ValueError(f'{path.name}: invalid version for {bid}')
    return src


def baseline_index(src):
    by_url = {}
    for app in src['apps']:
        for v in app['versions']:
            by_url[v['downloadURL']] = (app, v)
    return by_url


def read_cache(path):
    if not path.exists():
        return {}
    obj = json.loads(path.read_text(encoding='utf-8'))
    if obj.get('version') != 1 or not isinstance(obj.get('assets'), dict):
        raise ValueError('state.json has an unsupported format')
    return obj['assets']


def process_repo(row, by_url, cache):
    try:
        assets = upstream.fetch_versions(row['owner'], row['repo'])
    except Exception as exc:
        # Avoid including remote response bodies or temporary signed asset links in logs.
        return [], None, f'{key_for_row(row)}: listing failed ({type(exc).__name__})'
    out = []
    metadata_failures = 0
    for asset in assets:
        url, size = asset['url'], asset['size']
        if not repo_key(url) or type(size) is not int or size < 1:
            metadata_failures += 1
            continue
        published = iso(asset['date'])
        revised = iso(asset.get('asset_updated'))
        if not published:
            metadata_failures += 1
            continue
        stamp = [size, published, revised]
        prev = cache.get(url) or {}
        prior = by_url.get(url)
        same_revision = prev.get('stamp') == stamp and prev.get('bundle') and prev.get('version')
        seed_match = not prev and prior is not None and prior[1]['size'] == size and iso(prior[1]['date']) == published
        if same_revision:
            entry = prev
        elif seed_match:
            app, version = prior
            entry = {'stamp': stamp, 'bundle': app['bundleIdentifier'], 'name': app['name'],
                     'version': version['version'], 'minOS': version.get('minOSVersion', ''),
                     'date': version['date']}
        else:
            try:
                info = ipa_metadata.read_info(url, size)
                bundle = clean(info.get('CFBundleIdentifier'), 255)
                version = clean(info.get('CFBundleShortVersionString')) or clean(info.get('CFBundleVersion'))
                if not bundle or not version:
                    raise ValueError('missing bundle ID or version')
                min_os = clean(info.get('MinimumOSVersion'))
                if not re.fullmatch(r'\d+(?:\.\d+)*', min_os):
                    min_os = ''
                entry = {'stamp': stamp, 'bundle': bundle, 'version': version,
                         'name': clean(info.get('CFBundleDisplayName')) or clean(info.get('CFBundleName')) or row['repo'],
                         'minOS': min_os, 'date': max(published, revised)}
            except Exception:
                metadata_failures += 1
                continue
        out.append((url, asset, entry))
    return out, metadata_failures, ''


def new_app(row, entry):
    description = clean(row.get('description'), 2500) or entry['name']
    category, tint = CATEGORIES.get(row.get('category'), ('Utilities', '#8E8E93'))
    return {'bundleIdentifier': entry['bundle'], 'name': entry['name'],
            'developerName': row['owner'], 'description': description,
            'iconURL': icon_for(row), 'category': category, 'tintColor': tint,
            'versions': [], 'subtitle': '', 'localizedDescription': description, 'screenshots': []}


def merge(src, confirmed, cache):
    initial = {a['bundleIdentifier']: a for a in src['apps']}
    apps = {bid: {**a, 'versions': list(a['versions'])} for bid, a in initial.items()}
    owners = {bid: repo_key(a['versions'][0]['downloadURL']) for bid, a in initial.items()}
    by_url = baseline_index(src)
    for row, matches in confirmed:
        for url, asset, entry in matches:
            cache[url] = entry
            bid, origin = entry['bundle'], repo_key(url)
            if bid in owners and owners[bid] != origin:
                # Do not combine unrelated projects with a coincidentally shared ID.
                continue
            prior = by_url.get(url)
            if prior and prior[0]['bundleIdentifier'] != bid:
                old_bid = prior[0]['bundleIdentifier']
                apps[old_bid]['versions'] = [v for v in apps[old_bid]['versions'] if v['downloadURL'] != url]
            if bid not in apps:
                owners[bid] = origin
                apps[bid] = new_app(row, entry)
            app = apps[bid]
            old = prior[1] if prior and prior[0]['bundleIdentifier'] == bid else None
            if old and (old['version'], old['size'], old['date'], old.get('minOSVersion') or '') == (
                entry['version'], asset['size'], entry['date'], entry['minOS']
            ):
                continue
            note = f"{app['name']} {entry['version']}"
            if tag := clean(asset.get('tag')):
                note += f'（{tag}）'
            version = {'version': entry['version'], 'date': entry['date'], 'downloadURL': url,
                       'size': asset['size'], 'localizedDescription': note}
            if entry['minOS']:
                version['minOSVersion'] = entry['minOS']
            app['versions'] = [v for v in app['versions'] if v['downloadURL'] != url] + [version]
    result = []
    for app in apps.values():
        versions = {}
        for v in sorted(app['versions'], key=lambda v: iso(v['date']), reverse=True):
            versions.setdefault(v['version'], v)
        if not versions:
            continue
        old = initial.get(app['bundleIdentifier'])
        # Keep the existing history depth when the seed already has more than three entries.
        keep = max(3, len(old['versions'])) if old else 3
        app['versions'] = list(versions.values())[:keep]
        if not old or len(old['versions']) != len(app['versions']):
            app['subtitle'] = f"{app['developerName']} · {len(app['versions'])} 个版本"
        result.append(app)
    result.sort(key=lambda a: a['name'].lower())
    if not result:
        raise ValueError('refusing to save an empty source')
    return {**src, 'apps': result}


def mirror_feed(direct, old_mirror):
    return {**old_mirror, 'apps': [
        {**a, 'versions': [{**v, 'downloadURL': MIRROR + v['downloadURL']} for v in a['versions']]}
        for a in direct['apps']
    ]}


def save_if_changed(path, old, new, *, sorted_keys=False):
    if old == new:
        return
    tmp = path.with_name(path.name + '.tmp')
    try:
        tmp.write_text(json.dumps(new, ensure_ascii=False, indent=1, sort_keys=sorted_keys) + '\n', encoding='utf-8')
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def apply_version_pins(src, path):
    """Keep explicitly selected official assets across automatic refreshes."""
    if not path.exists():
        return src
    pins = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(pins, dict) or any(not isinstance(k, str) or not repo_key(v) for k, v in pins.items()):
        raise ValueError('version_pins.json: invalid bundle or official IPA URL')
    apps = []
    found = set()
    for app in src['apps']:
        bid = app['bundleIdentifier']
        if bid in pins:
            versions = [v for v in app['versions'] if v['downloadURL'] == pins[bid]]
            if len(versions) != 1:
                raise ValueError('pinned IPA missing from source; refusing to replace it')
            app = {**app, 'versions': versions, 'subtitle': f"{app['developerName']} · 1 个版本"}
            found.add(bid)
        apps.append(app)
    if found != set(pins):
        raise ValueError('pinned bundle missing from source')
    return {**src, 'apps': apps}


def sync(site, *, dry_run=False, repos=(), jobs=8):
    direct_path = site / 'source.json'
    mirror_path = site / 'source_mirror.json'
    state_path = site.parent / 'state.json'
    old = read_feed(direct_path)
    old_mirror = read_feed(mirror_path, mirrored=True)
    cache = read_cache(state_path)
    rows = catalog_with_extras(site.parent / 'extra_repos.json')
    if repos:
        requested = {r.lower() for r in repos}
        rows = [r for r in rows if key_for_row(r) in requested]
        missing = requested - {key_for_row(r) for r in rows}
        if missing:
            raise ValueError('requested repo was not present in the iOS catalog or extra_repos.json')
    pinned = apply_version_pins(old, site.parent / 'version_pins.json')
    by_url = baseline_index(pinned)
    ok = []
    failures = []
    rejected = 0
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        results = pool.map(lambda r: process_repo(r, by_url, cache), rows)
        for row, (entries, misses, error) in zip(rows, results):
            if error:
                failures.append(error)
            else:
                rejected += misses
                ok.append((row, entries))
    if not any(entries for _, entries in ok):
        raise RuntimeError('no valid IPA records were confirmed; the last good source was kept')
    new_cache = dict(cache)
    pin_path = site.parent / 'version_pins.json'
    pins = json.loads(pin_path.read_text(encoding='utf-8')) if pin_path.exists() else {}
    ok = [(row, [item for item in entries
                 if item[2]['bundle'] not in pins or item[0] == pins[item[2]['bundle']]])
          for row, entries in ok]
    direct = apply_version_pins(merge(pinned, ok, new_cache), pin_path)
    mirrored = mirror_feed(direct, old_mirror)
    if len(new_cache) > 3000:
        ordered = sorted(new_cache.items(), key=lambda p: p[1]['date'], reverse=True)
        new_cache = dict(ordered[:3000])
    counts = sum(len(a['versions']) for a in direct['apps'])
    nchanged = sum(a != b for a, b in zip(direct['apps'], old['apps'])) if direct != old else 0
    print(f'{len(ok)}/{len(rows)} repos queried; {rejected} unavailable IPA candidate(s); '
          f'{len(direct["apps"])} apps, {counts} versions; '
          f'feed {"changed" if nchanged or direct != old else "unchanged"}.')
    if failures:
        print(f'Kept last known data for {len(failures)} repo query failure(s): ' + '; '.join(failures[:8]))
    if not dry_run:
        save_if_changed(direct_path, old, direct)
        save_if_changed(mirror_path, old_mirror, mirrored)
        save_if_changed(state_path, {'version': 1, 'assets': cache} if state_path.exists() else None,
                        {'version': 1, 'assets': new_cache}, sorted_keys=True)
    return direct, mirrored


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', type=Path, default=ROOT / 'site')
    parser.add_argument('--dry-run', action='store_true', help='print results without changing any files')
    parser.add_argument('--repo', action='append', default=[], metavar='OWNER/REPO', help='limit to a listed project; repeatable')
    parser.add_argument('--jobs', type=int, choices=range(1, 13), default=8, metavar='1–12')
    args = parser.parse_args()
    try:
        sync(args.site, dry_run=args.dry_run, repos=args.repo, jobs=args.jobs)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        print(f'Update stopped ({type(exc).__name__}): {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
