"""Update channel: find a newer release, keep its installer only when it is the published file."""
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from game_loop_studio import schema,updates

ROOT = Path(__file__).resolve().parents[1]


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class UpdatesTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.db = schema.init(self.home)
        self.addCleanup(self.db.close)
        self.payload = b"MZ installer bytes"
        self.manifest = {"version":"99.0.0","url":"https://example.invalid/Game Loop Studio Setup 99.exe",
                         "size":len(self.payload),"sha256":hashlib.sha256(self.payload).hexdigest()}

    def test_versions_compare_by_number(self):
        self.assertTrue(updates.newer("0.1.10","0.1.9"))
        self.assertFalse(updates.newer("0.1.3","0.1.3"))
        self.assertTrue(updates.newer("1.0","0.9.9"))

    def test_check_once_a_day_and_remember(self):
        self.assertIsNone(updates.check(self.db,loader=lambda url:self.fail("no url set")))
        updates.put(self.db,updates.URL,"https://example.invalid/latest.json")
        calls = []
        def loader(url):
            calls.append(url)
            return self.manifest
        found = updates.check(self.db,now=1000.0,loader=loader)
        self.assertEqual(found["version"],"99.0.0")
        self.assertEqual(updates.check(self.db,now=2000.0,loader=loader)["version"],"99.0.0")
        self.assertEqual(len(calls),1)                                   # the second look within a day is cached
        older = {**self.manifest,"version":"0.0.1"}
        self.assertIsNone(updates.check(self.db,now=2000.0+updates.DAY,loader=lambda url:older))
        self.assertIsNone(updates.check(self.db,now=2001.0+updates.DAY,loader=loader))

    def test_official_channel_is_opt_in_and_forgets_in_flight_results(self):
        self.assertFalse(updates.setting(self.db, updates.URL))
        updates.enable_official(self.db, True)
        url = updates.RELEASES + "/download/v99.0.0/Game-Loop-Studio-99.0.0-win-x64-setup.exe"
        valid = {**self.manifest, "url": url}
        with self.assertRaisesRegex(ValueError, "官方更新"):
            updates.check(self.db, loader=lambda _: self.manifest)
        self.assertEqual(updates.check(self.db, loader=lambda _: valid), valid)
        def delayed(_url):
            updates.enable_official(self.db, False)
            return valid
        self.assertIsNone(updates.check(self.db, force=True, loader=delayed))
        for name in (updates.URL, updates.FOUND, updates.CHECKED):
            self.assertFalse(updates.setting(self.db, name))
        self.assertIsNone(updates.check(self.db, loader=lambda _: self.fail("disabled network check")))

    def test_larger_than_declared_download_is_removed(self):
        folder = self.home / "downloads"
        with self.assertRaisesRegex(ValueError, "超过"):
            updates.download(self.manifest, folder, opener=lambda *_a, **_k: Response(self.payload + b"x"))
        self.assertFalse(list(folder.iterdir()))

    def test_manifest_must_be_safe(self):
        for bad,needle in (({**self.manifest,"url":"http://x/a.exe"},"https"),({**self.manifest,"sha256":"abc"},"sha256"),
                           ({"version":"1"},"url")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError,needle):
                updates.validate(bad)
        updates.put(self.db,updates.URL,"http://insecure")
        with self.assertRaisesRegex(ValueError,"https"):
            updates.check(self.db,force=True,loader=lambda url:self.manifest)

    def test_download_keeps_only_the_published_file(self):
        target = updates.download(self.manifest,self.home/"dl",opener=lambda req,timeout:Response(self.payload))
        self.assertEqual(target.read_bytes(),self.payload)
        with self.assertRaisesRegex(ValueError,"指纹"):
            updates.download({**self.manifest,"url":"https://example.invalid/other.exe"},self.home/"dl",
                             opener=lambda req,timeout:Response(b"MZ installer bytez"))
        self.assertFalse((self.home/"dl"/"other.exe").exists())
        self.assertFalse(any(p.suffix==".part" for p in (self.home/"dl").iterdir()))


class VersionStampTest(unittest.TestCase):
    def test_an_installer_build_knows_its_version(self):
        from game_loop_studio import packaging,version
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        site = Path(tmp.name)/"site"
        packaging.copy_app(site)
        self.assertEqual((site/"game_loop_studio"/"VERSION").read_text("utf-8").strip(),version())
        self.assertNotEqual(version(),"0")


if __name__ == "__main__":
    unittest.main()
