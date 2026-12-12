import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import update

class PinTests(unittest.TestCase):
    def test_pin_survives_three_newer_releases(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t); site=root/'site'; site.mkdir()
            url='https://github.com/test/app/releases/download/v1/app.ipa'
            v=dict(version='1',downloadURL=url,size=100,date='2026-01-01T00:00:00Z')
            app=dict(bundleIdentifier='test.app',name='App',developerName='test',versions=[v],subtitle='test')
            src=dict(identifier='test',apps=[app])
            (site/'source.json').write_text(json.dumps(src))
            (site/'source_mirror.json').write_text(json.dumps(update.mirror_feed(src,src)))
            (root/'version_pins.json').write_text(json.dumps({'test.app':url}))
            row=dict(owner='test',repo='app')
            entries=[]
            for n in range(2,5):
                u=f'https://github.com/test/app/releases/download/v{n}/app.ipa'
                e=dict(bundle='test.app',version=str(n),name='App',minOS='',date=f'2026-01-0{n}T00:00:00Z')
                entries.append((u,dict(size=100),e))
            with patch.object(update,'catalog_with_extras',return_value=[row]), patch.object(update,'process_repo',return_value=(entries,0,'')):
                direct,mirror=update.sync(site)
            self.assertEqual(direct['apps'][0]['versions'],[v])
            self.assertEqual(mirror['apps'][0]['versions'][0]['downloadURL'],update.MIRROR+url)
    def test_missing_pin_fails_closed(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)/'version_pins.json'
            p.write_text(json.dumps({'test.app':'https://github.com/test/app/releases/download/v1/app.ipa'}))
            with self.assertRaises(ValueError): update.apply_version_pins({'apps':[]},p)
