import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from qr_sync import (
    MappingConflictError,
    Page,
    QrSynchronizer,
    WikiJsApi,
    build_mapping,
    normalize_api_url,
    render_catalog,
    render_redirect_map,
)


class FakeApi:
    def __init__(self, pages, contents):
        self.pages = pages
        self.contents = contents
        self.fetches = []
        self.updates = []

    def list_pages(self):
        return self.pages

    def get_page_content(self, page):
        self.fetches.append(page.id)
        return self.contents[page.id]

    def update_page_content(self, page, content, render):
        self.updates.append((page.id, content, render))
        self.contents[page.id] = content


class QrSyncTests(unittest.TestCase):
    def test_api_url_normalization(self):
        self.assertEqual(normalize_api_url("http://localhost:3000"), "http://localhost:3000/_api")
        self.assertEqual(normalize_api_url("http://localhost:3000/_api/"), "http://localhost:3000/_api")

    def test_list_pages_walks_folders_and_uses_pagination(self):
        api = WikiJsApi("http://localhost:3000", "site-id", "token", "en")
        requests = []

        def fake_get_json(path, query=None):
            requests.append((path, query))
            parent = (query or {}).get("parentPath", "")
            offset = (query or {}).get("offset", 0)
            if parent == "":
                return [
                    {"type": "folder", "folderPath": "", "fileName": "tools"},
                    {"type": "page", "id": "p1", "folderPath": "", "fileName": "start",
                     "title": "Start", "locale": "en", "updatedAt": "1"},
                ]
            if parent == "tools" and offset == 0:
                return [
                    {"type": "page", "id": "p2", "folderPath": "tools", "fileName": "mill",
                     "title": "Mill", "locale": "en", "updatedAt": "2"}
                ]
            return []

        api._get_json = fake_get_json
        pages = api.list_pages()

        self.assertEqual([page.path for page in pages], ["start", "tools/mill"])
        self.assertEqual(len(requests), 2)

    def test_page_source_request_uses_bearer_auth_and_content_query(self):
        api = WikiJsApi("http://127.0.0.1:3000", "site-id", "secret-token", "en")
        page = Page("page-id", "equipment/tool", "Tool", "en", "1")

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self):
                return b'{"content":"HQR12"}'

        with patch("qr_sync.urllib.request.urlopen", return_value=FakeResponse()) as urlopen:
            content = api.get_page_content(page)

        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "http://127.0.0.1:3000/_api/sites/site-id/pages/page-id"
            "?withContent=true&locale=en",
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer secret-token")
        self.assertEqual(content, "HQR12")

    def test_catalog_update_uses_write_token_and_rendered_content(self):
        api = WikiJsApi(
            "http://127.0.0.1:3000",
            "site-id",
            "read-token",
            "en",
            "write-token",
        )
        page = Page("page-id", "qr", "QR codes", "en", "1")

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self):
                return b'{"ok":true}'

        with patch("qr_sync.urllib.request.urlopen", return_value=FakeResponse()) as urlopen:
            api.update_page_content(page, "# QR codes", "<h1>QR codes</h1>")

        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "PATCH")
        self.assertEqual(
            request.full_url,
            "http://127.0.0.1:3000/_api/sites/site-id/pages/page-id",
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer write-token")
        self.assertEqual(
            json.loads(request.data),
            {
                "content": "# QR codes",
                "render": "<h1>QR codes</h1>",
                "reasonForChange": "Refresh QR code mapping",
            },
        )

    def test_catalog_starts_with_last_updated_line(self):
        content, rendered = render_catalog(
            {
                "HQR12": {
                    "path": "equipment/tool",
                    "title": "Tool",
                }
            },
            "https://wiki.example.test",
        )

        self.assertIn("# QR code mapping\n\n**Last updated:** ", content)
        self.assertIn(
            "<h1>QR code mapping</h1>\n"
            '<p>Last updated: <time datetime="',
            rendered,
        )

    def test_sync_generates_map_and_excludes_catalog_page(self):
        pages = [
            Page("1", "equipment/tool", "A <tool>", "en", "1"),
            Page("2", "qr", "QR catalog", "en", "1"),
        ]
        api = FakeApi(
            pages,
            {
                "1": "QR-ID: HQR12 and hqr3",
                "2": "Catalog repeats HQR12",
            },
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir)
            reloads = []
            sync = QrSynchronizer(
                api,
                output,
                "https://wiki.example.test",
                "https://wiki.example.test/not-found",
                {"qr"},
                {},
                lambda: reloads.append(True),
            )

            self.assertTrue(sync.sync_once())
            config = (output / "redirect-map.conf").read_text(encoding="utf-8")
            mapping = (output / "mapping.html").read_text(encoding="utf-8")
            data = json.loads((output / "qr-map.json").read_text(encoding="utf-8"))

        self.assertIn('"/HQR12" "https://wiki.example.test/equipment/tool";', config)
        self.assertIn('"/HQR3" "https://wiki.example.test/equipment/tool";', config)
        self.assertIn("A &lt;tool&gt;", mapping)
        self.assertEqual(set(data), {"HQR12", "HQR3"})
        self.assertEqual(reloads, [True])

    def test_sync_updates_existing_wiki_catalog_page(self):
        pages = [
            Page("1", "equipment/tool", "A <tool>", "en", "1"),
            Page("2", "qr", "QR codes", "en", "1"),
        ]
        api = FakeApi(pages, {"1": "HQR12", "2": "Old catalog"})
        with tempfile.TemporaryDirectory() as temp_dir:
            sync = QrSynchronizer(
                api,
                Path(temp_dir),
                "https://wiki.example.test",
                "https://wiki.example.test/not-found",
                {"qr"},
                {},
                catalog_path="qr",
            )
            sync.sync_once()

        self.assertEqual(len(api.updates), 1)
        page_id, content, rendered = api.updates[0]
        self.assertEqual(page_id, "2")
        self.assertIn("[HQR12](https://wiki.example.test/equipment/tool)", content)
        self.assertIn(">A &lt;tool&gt;</a>", rendered)
        self.assertEqual(api.contents["2"], content)

    def test_duplicate_failure_is_published_with_last_valid_map(self):
        pages = [
            Page("1", "equipment/tool-a", "Tool A", "en", "1"),
            Page("2", "equipment/tool-b", "Tool B", "en", "1"),
            Page("3", "qr", "QR codes", "en", "1"),
        ]
        api = FakeApi(
            pages,
            {"1": "HQR12", "2": "HQR12", "3": "Old catalog"},
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir)
            (output / "qr-map.json").write_text(
                json.dumps(
                    {
                        "HQR8": {
                            "path": "equipment/old-tool",
                            "title": "Old tool",
                            "url": "https://wiki.example.test/equipment/old-tool",
                        }
                    }
                ),
                encoding="utf-8",
            )
            sync = QrSynchronizer(
                api,
                output,
                "https://wiki.example.test",
                "https://wiki.example.test/not-found",
                {"qr"},
                {},
                catalog_path="qr",
            )

            with self.assertRaises(MappingConflictError) as raised:
                sync.sync_once()
            sync.report_failure(raised.exception)

        self.assertEqual(len(api.updates), 1)
        _, content, rendered = api.updates[0]
        self.assertIn(r"HQR12: equipment/tool\-a, equipment/tool\-b", content)
        self.assertIn("[HQR8](https://wiki.example.test/equipment/old-tool)", content)
        self.assertIn("HQR12: equipment/tool-a, equipment/tool-b", rendered)
        self.assertNotIn("Old catalog", content)

    def test_sync_reuses_cache_when_page_has_not_changed(self):
        page = Page("1", "equipment/tool", "Tool", "en", "1")
        api = FakeApi([page], {"1": "HQR12"})
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir)
            sync = QrSynchronizer(
                api,
                output,
                "https://wiki.example.test",
                "https://wiki.example.test/not-found",
                set(),
                {},
            )
            sync.sync_once()
            sync.sync_once()

        self.assertEqual(api.fetches, ["1"])

    def test_sync_does_not_cache_pages_without_updated_at(self):
        page = Page("1", "equipment/tool", "Tool", "en", "")
        api = FakeApi([page], {"1": "HQR12"})
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir)
            sync = QrSynchronizer(
                api,
                output,
                "https://wiki.example.test",
                "https://wiki.example.test/not-found",
                set(),
                {},
            )
            sync.sync_once()
            sync.sync_once()

        self.assertEqual(api.fetches, ["1", "1"])

    def test_duplicate_code_aborts_without_overwriting_existing_map(self):
        pages = [
            Page("1", "equipment/tool-a", "Tool A", "en", "1"),
            Page("2", "equipment/tool-b", "Tool B", "en", "1"),
        ]
        api = FakeApi(pages, {"1": "HQR12", "2": "HQR12"})
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir)
            redirect_map = output / "redirect-map.conf"
            redirect_map.write_text("default old;\n", encoding="utf-8")
            sync = QrSynchronizer(
                api,
                output,
                "https://wiki.example.test",
                "https://wiki.example.test/not-found",
                set(),
                {},
            )

            with self.assertRaises(MappingConflictError):
                sync.sync_once()

            self.assertEqual(redirect_map.read_text(encoding="utf-8"), "default old;\n")

    def test_duplicate_override_must_select_a_page_that_has_the_code(self):
        pages = [
            Page("1", "equipment/tool-a", "Tool A", "en", "1"),
            Page("2", "equipment/tool-b", "Tool B", "en", "1"),
        ]
        api = FakeApi(pages, {"1": "HQR12", "2": "HQR12"})
        mapping, _ = build_mapping(
            pages,
            {},
            api,
            set(),
            {"HQR12": "equipment/tool-b"},
        )

        self.assertEqual(mapping["HQR12"]["path"], "equipment/tool-b")

    def test_override_to_page_without_code_is_rejected(self):
        pages = [Page("1", "equipment/tool-a", "Tool A", "en", "1")]
        api = FakeApi(pages, {"1": "HQR12"})

        with self.assertRaisesRegex(ValueError, "not found on any page"):
            build_mapping(pages, {}, api, set(), {"HQR13": "equipment/tool-a"})

    def test_page_paths_are_url_encoded(self):
        mapping = {"HQR1": {"path": "equipment/øving machine", "title": "Tool"}}
        config = render_redirect_map(
            mapping,
            "https://wiki.example.test",
            "https://wiki.example.test/not-found",
        )

        self.assertIn("equipment/%C3%B8ving%20machine", config)


if __name__ == "__main__":
    unittest.main()
