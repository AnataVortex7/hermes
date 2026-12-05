import os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import wa_version  # noqa: E402

WEB = 'x{"client_revision":1054751086,"y":1}'
GO = "var waVersion = WAVersionContainer{2, 3000, 1099000000}"


def fetcher(web=WEB, go=GO):
    def fetch(url, timeout=12):
        body = web if "whatsapp.com" in url else go
        if isinstance(body, Exception):
            raise body
        return body
    return fetch


class VersionTests(unittest.TestCase):
    def test_newest_of_all_sources_wins(self):
        self.assertEqual(wa_version.resolve(fetch=fetcher()), "2.3000.1099000000")

    def test_works_when_web_whatsapp_is_blocked(self):
        self.assertEqual(wa_version.resolve(fetch=fetcher(web=OSError("403"))), "2.3000.1099000000")

    def test_rejected_versions_are_skipped(self):
        self.assertEqual(wa_version.resolve(exclude={"2.3000.1099000000"}, fetch=fetcher()), "2.3000.1054751086")
        self.assertIsNone(wa_version.resolve(exclude={"2.3000.1099000000", "2.3000.1054751086"}, fetch=fetcher()))

    def test_nothing_reachable_gives_none(self):
        self.assertIsNone(wa_version.resolve(fetch=fetcher(OSError("x"), OSError("y"))))

    def test_write_creates_the_file_the_go_patch_reads(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"WHATSAPP_VERSION_FILE": os.path.join(d, "v.txt")}):
                wa_version.write("2.3000.1")
                self.assertEqual(open(wa_version.version_file()).read().strip(), "2.3000.1")


if __name__ == "__main__":
    unittest.main()
