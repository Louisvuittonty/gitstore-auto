import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import update


def asset(repo, tag, size=42):
    day = int(tag[1:])
    date = f'2026-12-{day:02}T00:00:00Z'
    return {'url': f'https://github.com/{repo}/releases/download/{tag}/test.ipa',
            'size': size, 'date': date, 'tag': tag, 'asset_updated': date}


def row(repo):
    owner, name = repo.split('/')
    return {'owner': owner, 'repo': name, 'ownerUid': 1, 'description': '示例', 'category': 'tool'}


def example_app(repo, ident):
    records = [asset(repo, t) for t in ('v3', 'v2', 'v1')]
    return {'bundleIdentifier': ident, 'name': 'App ' + repo, 'developerName': repo.split('/')[0],
            'versions': [{'version': a['tag'][1:], 'date': a['date'], 'downloadURL': a['url'],
                          'size': a['size'], 'minOSVersion': '15.0'} for a in records]}


class UpdateTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.site = self.root / 'site'
        self.site.mkdir()
        self.a, self.b = 'OwnerA/RepoA', 'OwnerB/RepoB'
        self.a_id, self.b_id = 'com.test.a', 'com.test.b'
        self.base = {'identifier': 'com.test.direct', 'apps': [example_app(self.a, self.a_id), example_app(self.b, self.b_id)]}
        self.old_mirror = update.mirror_feed(self.base, {'identifier': 'com.test.mirror'})
        for fname, d in [('source.json', self.base), ('source_mirror.json', self.old_mirror)]:
            (self.site / fname).write_text(json.dumps(d), encoding='utf-8')

    def test_new_version_and_partial_outage(self):
        def release_list(owner, repo):
            if owner == 'OwnerB':
                raise RuntimeError('offline')
            return [asset(self.a, 'v4'), asset(self.a, 'v3')]

        with patch.object(update.upstream, 'fetch_catalog', return_value=[row(self.a), row(self.b)]), \
             patch.object(update.upstream, 'fetch_versions', side_effect=release_list), \
             patch.object(update.ipa_metadata, 'read_info', return_value={
                 'CFBundleIdentifier': self.a_id, 'CFBundleShortVersionString': '4', 'MinimumOSVersion': '16.0'}) as ipa:
            direct, mirror = update.sync(self.site, jobs=2)
            ipa.assert_called_once_with(asset(self.a, 'v4')['url'], 42)
            self.assertEqual([v['version'] for v in direct['apps'][0]['versions']], ['4', '3', '2'])
            self.assertEqual(direct['apps'][0]['versions'][0]['minOSVersion'], '16.0')
            self.assertEqual(direct['apps'][1], self.base['apps'][1])
            self.assertEqual(mirror['apps'][0]['versions'][0]['downloadURL'], update.MIRROR + asset(self.a, 'v4')['url'])
            self.assertEqual(mirror['identifier'], 'com.test.mirror')
            again, _ = update.sync(self.site, jobs=1)
            self.assertEqual(again, direct)
            self.assertEqual(ipa.call_count, 1)

    def test_directory_failure_does_not_write(self):
        before = {p: p.read_bytes() for p in self.site.iterdir()}
        with patch.object(update.upstream, 'fetch_catalog', side_effect=RuntimeError('offline')):
            with self.assertRaises(RuntimeError):
                update.sync(self.site)
        self.assertEqual({p: p.read_bytes() for p in self.site.iterdir()}, before)
        self.assertFalse((self.root / 'state.json').exists())

    def test_unreadable_new_asset_keeps_baseline(self):
        with patch.object(update.upstream, 'fetch_catalog', return_value=[row(self.a)]), \
             patch.object(update.upstream, 'fetch_versions', return_value=[asset(self.a, 'v4'), asset(self.a, 'v3')]), \
             patch.object(update.ipa_metadata, 'read_info', side_effect=OSError):
            direct, _ = update.sync(self.site, dry_run=True)
        self.assertEqual(direct, self.base)
        self.assertFalse((self.root / 'state.json').exists())

    def test_extra_repo_is_updated_even_if_absent_from_catalog(self):
        extra_repo = 'OwnerC/RepoC'
        icon = 'https://example.com/icon.png'
        extras = [{**row(extra_repo), 'iconURL': icon}]
        (self.root / 'extra_repos.json').write_text(json.dumps(extras), encoding='utf-8')
        with patch.object(update.upstream, 'fetch_catalog', return_value=[row(self.a), row(self.b)]), \
             patch.object(update.upstream, 'fetch_versions', return_value=[asset(extra_repo, 'v4')]) as listing, \
             patch.object(update.ipa_metadata, 'read_info', return_value={
                 'CFBundleIdentifier': 'com.test.c', 'CFBundleDisplayName': 'New App',
                 'CFBundleShortVersionString': '4', 'MinimumOSVersion': '14.0'}):
            direct, mirror = update.sync(self.site, repos=[extra_repo.lower()])
        listing.assert_called_once_with('OwnerC', 'RepoC')
        app = next(a for a in direct['apps'] if a['bundleIdentifier'] == 'com.test.c')
        self.assertEqual(app['iconURL'], icon)
        self.assertEqual(app['versions'][0]['version'], '4')
        self.assertEqual([a for a in direct['apps'] if a is not app], self.base['apps'])
        self.assertEqual(mirror, update.mirror_feed(direct, self.old_mirror))

    def test_extra_repo_is_not_duplicated_when_upstream_adds_it(self):
        path = self.root / 'extra_repos.json'
        path.write_text(json.dumps([{'owner': 'ownera', 'repo': 'repoa', 'category': 'media'}]), encoding='utf-8')
        with patch.object(update.upstream, 'fetch_catalog', return_value=[row(self.a), row(self.b)]):
            rows = update.catalog_with_extras(path)
        self.assertEqual([update.key_for_row(r) for r in rows], [self.a.lower(), self.b.lower()])
        self.assertEqual(rows[0]['category'], 'media')
        self.assertEqual(rows[0]['ownerUid'], 1)

    def test_origin_validation(self):
        known = asset(self.a, 'v4')['url']
        self.assertEqual(update.repo_key(known), self.a.lower())
        self.assertIsNone(update.repo_key(known.replace('github.com', 'github.com.evil.example')))
        self.assertIsNone(update.repo_key(known.replace('.ipa', '.tipa')))
        self.assertIsNone(update.repo_key(known + '?unexpected=1'))


if __name__ == '__main__':
    unittest.main()
