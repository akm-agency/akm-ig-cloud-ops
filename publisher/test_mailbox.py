import hashlib
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from cloud_radar import SiteRadar
from transport import seal


class MailboxTests(unittest.TestCase):
    def exercise(self, already, candidate, key=b"x"*32):
        radar = SiteRadar.__new__(SiteRadar)
        radar.key,radar.entries = key,{}
        good = b"reviewed JPEG"
        path = "frames/test__cloud-001/" + hashlib.sha256(good).hexdigest() + ".enc"
        self.manifest = None
        def request(method, route, **kw):
            result = Mock(status_code=200)
            if method == "PUT" and route == path:
                result.status_code = 409
                result.json.return_value = {"error":"object_conflict"}
            if method == "GET":
                self.assertEqual(path,route)
                result.content = already
            if route == "manifest.json":
                self.manifest = kw["json"]
            return result
        radar.request = request
        radar.update("pulse-cloud",None,{path:candidate})
        return self.manifest["files"][0]

    def test_retry_uses_the_exact_stored_ciphertext(self):
        original = seal(b"reviewed JPEG",b"x"*32)
        retry = seal(b"reviewed JPEG",b"x"*32)
        self.assertNotEqual(original,retry)
        row = self.exercise(original,retry)
        self.assertEqual(hashlib.sha256(original).hexdigest(),row["sha256"])
        self.assertEqual(len(original),row["bytes"])

    def test_corrupt_or_wrong_plaintext_never_reaches_manifest(self):
        good = seal(b"reviewed JPEG",b"x"*32)
        for stored, candidate in ((seal(b"another JPEG",b"x"*32),good),
                                  (good,seal(b"wrong candidate",b"x"*32)),
                                  (seal(b"reviewed JPEG",b"y"*32),good),
                                  (b"unsealed",good)):
            with self.assertRaises(ValueError):
                self.exercise(stored,candidate)
            self.assertIsNone(self.manifest)


if __name__=="__main__":
    unittest.main()
