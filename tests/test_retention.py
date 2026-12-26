import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from playlist_retention import Retention, StopCleanup, save, record_creation


class RetentionTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.items = {}
        for n in reversed(range(1, 13)):
            day, pid = f"2026-10-{n:02d}", f"p.{n}"
            name = "Daily-" + day
            self.items[pid] = dict(name=name, canEdit=True, description={"standard": f"Auto | {day} | 1 首"})
            save(self.data / f"manifest-{day}.json",
                 dict(date=day, folder=dict(id="p.folder"), playlist=dict(name=name, id=pid),
                      tracks=[{"match": {"id": "99"}}]))
        self.items["p.personal"] = dict(self.items["p.1"])
        self.client = Mock()
        self.client.request.side_effect = self.read
        self.client._headers.side_effect = lambda: {"Music-User-Token": "fake"}
        self.send = Mock(side_effect=self.delete)
        self.parent = "p.folder"
        self.job = Retention(self.client, "p.folder", self.data, "Daily", "Auto", self.web, Mock())
        sleep = patch("playlist_retention.time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def read(self, path, **kwargs):
        if "/children" in path or "/playlists?" in path:
            return 200, {"data": [dict(type="library-playlists", id=p, attributes=a)
                                  for p, a in self.items.items()]}
        return 200, {"data": [dict(attributes=dict(playParams=dict(catalogId="99")))]}

    def web(self, url, method, headers, timeout):
        if method == "DELETE":
            return self.send(url, method=method, headers=headers, timeout=timeout)
        self.assertEqual(method, "GET")
        pid = url.split("?")[0].rsplit("/", 1)[1]
        return 200, {"data": [dict(id=pid, type="library-playlists",
                                   attributes=dict(self.items[pid], canDelete=True),
                                   relationships={"parent": {"data": [{"id": self.parent}]}})]}

    def delete(self, url, method, headers, timeout):
        self.assertEqual(method, "DELETE")
        self.assertTrue(url.startswith("https://amp-api.music.apple.com/v1/me/library/playlists/p."))
        self.assertEqual(headers["media-user-token"], "fake")
        pid = url.split("?")[0].rsplit("/", 1)[1]
        self.assertTrue((self.job.root / f"delete-{pid}.json").exists())
        del self.items[pid]
        return 204, {}

    def execute(self, limit=10):
        return self.job.run(limit, "2026-10-12", "p.12")

    def test_oldest_first_excludes_copy_and_recheck_is_noop(self):
        self.assertEqual(self.execute(), 2)
        self.assertEqual(self.execute(), 0)
        self.assertEqual(set(self.items), {"p.personal"} | {f"p.{i}" for i in range(3, 13)})
        self.assertIn("/p.1?", self.send.call_args_list[0].args[0])
        self.assertEqual(self.send.call_count, 2)

    def test_incomplete_or_protected(self):
        for prop in (dict(canEdit=False), dict(isPublic=True), dict(hasCollaboration=True)):
            with patch.dict(self.items["p.1"], prop), self.assertRaises(StopCleanup):
                self.execute()
        self.items.pop("p.12")
        with self.assertRaises(StopCleanup):
            self.execute()
        self.send.assert_not_called()

    def test_changed_tracks(self):
        for pid in ("p.1", "p.12"):
            def changed(path, **kw):
                if "/" + pid + "/tracks" in path:
                    return 200, {"data": [dict(attributes=dict(playParams=dict(catalogId="77")))]}
                return self.read(path, **kw)
            self.client.request.side_effect = changed
            with self.assertRaises(StopCleanup):
                self.execute()
        self.send.assert_not_called()

    def test_moved_playlist_is_protected(self):
        self.parent = "p.other"
        with self.assertRaises(StopCleanup):
            self.execute()
        self.send.assert_not_called()

    def test_unknown_is_never_replayed(self):
        self.send.side_effect = TimeoutError()
        for _ in range(2):
            with self.assertRaises(StopCleanup):
                self.execute()
        self.send.assert_called_once()

    def test_transient_duplicate_reloads_folder_without_second_delete(self):
        repeated = False
        def response(path, **kwargs):
            nonlocal repeated
            code, body = self.read(path, **kwargs)
            if "/children" in path and not repeated:
                repeated = True
                body["data"].append(body["data"][0])
            return code, body
        self.client.request.side_effect = response
        self.assertEqual(self.execute(11), 1)
        self.assertTrue(repeated)
        self.send.assert_called_once()

    def test_persistent_duplicate_fails_closed(self):
        def response(path, **kwargs):
            code, body = self.read(path, **kwargs)
            body["data"].append(body["data"][0])
            return code, body
        self.client.request.side_effect = response
        with self.assertRaises(StopCleanup):
            self.execute()
        self.send.assert_not_called()

    def test_missing_response_with_verified_removal(self):
        def lost(*args, **kwargs):
            self.delete(*args, **kwargs)
            raise TimeoutError()
        self.send.side_effect = lost
        self.assertEqual(self.execute(11), 1)
        self.send.assert_called_once()

    def test_pending_creation_needs_timestamp_and_track_verification(self):
        (self.data / "manifest-2026-10-12.json").unlink()
        a = self.items["p.12"]
        a["dateAdded"] = "2026-10-12T00:00:00Z"
        record_creation(self.data, "p.folder", "2026-10-12", a["name"], ["99"])
        with self.assertRaises(StopCleanup):
            self.execute()
        self.send.assert_not_called()
        with patch("playlist_retention.time.time", return_value=1791763200):
            record_creation(self.data, "p.folder", "2026-10-12", a["name"], ["99"])
        self.assertEqual(self.execute(12), 0)
        rec = json.loads((self.job.root / "creation-2026-10-12.json").read_text())
        self.assertEqual(rec["id"], "p.12")
