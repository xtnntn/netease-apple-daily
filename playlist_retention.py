"""Keep recent daily playlists. Only the web endpoint can remove a playlist."""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from datetime import date, datetime
from pathlib import Path

WEB = "https://amp-api.music.apple.com"
PLAYLISTS = "/v1/me/library/playlists/"
ID = re.compile(r"p\.[A-Za-z0-9_-]+")


class StopCleanup(RuntimeError):
    pass


def require(ok, reason):
    if not ok:
        raise StopCleanup(reason)


def save(path, data):
    """Write a private, durable record before sending a destructive request."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def record_creation(data_dir, folder_id, day, name, ids):
    # If POST succeeds but the response is lost, bind only after a full readback.
    save(data_dir / "retention" / ("creation-" + day + ".json"),
         dict(folder_id=folder_id, name=name, ids=ids, started=time.time()))


class Retention:
    def __init__(self, client, folder_id, data_dir, prefix, description, send, log):
        require(ID.fullmatch(folder_id or ""), "没有有效的日推文件夹 ID")
        self.client = client
        self.folder = folder_id
        self.data = data_dir
        self.root = data_dir / "retention"
        self.prefix = prefix
        self.description = description
        self.send = send
        self.log = log

    def read(self, path):
        # Retry only reads. The Apple client checks each pagination URL.
        for delay in (0, 1, 3, 5):
            if delay:
                time.sleep(delay)
            try:
                code, body = self.client.request(path, timeout=20)
            except RuntimeError as e:
                if getattr(e, "ambiguous", None) is False:
                    continue
                raise
            if code == 200 and isinstance(body.get("data"), list):
                return body
            if code not in (404, 502, 503, 504):
                break
        raise StopCleanup("Apple Music 读取失败，未继续删除")

    def collection(self, path):
        seen = set()
        while path:
            require(path not in seen and len(seen) < 100, "分页异常")
            seen.add(path)
            page = self.read(path)
            yield from page["data"]
            path = page.get("next")

    def children(self):
        # During propagation Apple may briefly repeat a row. Discard the whole
        # snapshot and start from the first page, without replaying a write.
        for delay in (0, 1, 3, 6):
            if delay:
                time.sleep(delay)
            items = {}
            for row in self.collection(f"/v1/me/library/playlist-folders/{self.folder}/children?limit=100"):
                if row["type"] == "library-playlists":
                    if row["id"] in items:
                        break
                    items[row["id"]] = row["attributes"]
            else:
                return items
        raise StopCleanup("文件夹分页持续出现重复记录")

    def tracks(self, pid, expected, archival_day=None):
        require(ID.fullmatch(pid), "无效歌单 ID")
        rows = list(self.collection(PLAYLISTS + pid + "/tracks?limit=100"))
        require(expected and len(rows) == len(expected), "曲目数有变化，保留歌单")
        for row, key in zip(rows, expected):
            attrs = row["attributes"]
            catalog_id = (attrs.get("playParams") or {}).get("catalogId")
            if str(catalog_id) == key:
                continue
            # A formerly available track can lose playParams. Never override a conflicting ID.
            require(not catalog_id and archival_day, "曲目 ID 有变化，保留歌单")
            m = load(self.data / f"manifest-{archival_day}.json")
            original = next((t["match"] for t in m["tracks"]
                             if str((t.get("match") or {}).get("id")) == key), {})
            require(all(attrs.get(k) and attrs[k] == original.get(k)
                        for k in ("name", "artistName", "albumName")), "曲目信息有变化，保留歌单")
        return rows

    def owned(self, pid, attrs):
        name = attrs.get("name", "")
        match = re.fullmatch(re.escape(self.prefix) + r"-(\d{4}-\d{2}-\d{2})", name)
        if not match or not ID.fullmatch(pid):
            return None
        day = match[1]
        date.fromisoformat(day)
        manifest = self.data / f"manifest-{day}.json"
        receipt = self.root / f"creation-{day}.json"
        m = load(manifest) if manifest.exists() else {}
        rec = None
        if m.get("tracks") and not m.get("skipped"):
            if (m.get("folder") or {}).get("id") != self.folder or m["playlist"]["id"] != pid:
                return None
            if m["date"] != day or m["playlist"]["name"] != name:
                return None
            ids = list(dict.fromkeys(str(t["match"]["id"]) for t in m["tracks"] if t.get("match")))
        elif receipt.exists():
            rec = load(receipt)
            if rec["folder_id"] != self.folder or rec["name"] != name or rec.get("id", pid) != pid:
                return None
            ids = rec["ids"]
            if not rec.get("id"):
                added = datetime.fromisoformat(attrs["dateAdded"].replace("Z", "+00:00")).timestamp()
                if not -5 <= added - rec["started"] <= 120:
                    return None
        else:
            return None
        desc = f"{self.description} | {day} | {len(ids)} 首"
        if (attrs.get("description") or {}).get("standard") not in (desc, desc + " | AI 辅助匹配修正"):
            return None
        if not ids or not all(k.isdigit() for k in ids):
            return None
        if rec and not rec.get("id"):
            self.tracks(pid, ids)
            save(receipt, dict(rec, id=pid))
        return day, pid, ids

    def plan(self, items, keep, today, current):
        require(keep >= 1, "保留数量必须为正数")
        rows = sorted(r for p, a in items.items() if (r := self.owned(p, a)))
        require(rows and rows[-1][:2] == (today, current), "未核实最新日推")
        require(len({r[0] for r in rows}) == len(rows), "存在重复日期")
        self.tracks(current, rows[-1][2])
        return rows[:-keep]

    def verify_target(self, pid, name, headers):
        # Recheck the parent, editability and collaboration status immediately
        # before the write. Never use a URL supplied by a playlist or folder.
        url = WEB + PLAYLISTS + pid + "?include=parent&platform=web"
        for delay in (0, 2, 5):
            if delay:
                time.sleep(delay)
            try:
                code, body = self.send(url, method="GET", headers=headers, timeout=20)
                break
            except (RuntimeError, OSError):
                continue
        else:
            raise StopCleanup("无法连接网页版接口，未发送删除请求")
        require(code == 200 and len(body.get("data", [])) == 1, "无法核对网页版歌单")
        target = body["data"][0]
        attrs = target["attributes"]
        parents = target["relationships"]["parent"]["data"]
        require(target["id"] == pid and target["type"] == "library-playlists"
                and attrs["name"] == name and attrs.get("canDelete") is True
                and attrs.get("canEdit") is True and not attrs.get("isPublic")
                and not attrs.get("hasCollaboration")
                and [p["id"] for p in parents] == [self.folder], "歌单位置或权限已变化")

    def remove(self, row, items):
        day, pid, expected = row
        attrs = items[pid]
        require(attrs.get("canEdit") is True and not attrs.get("isPublic")
                and not attrs.get("hasCollaboration"), "歌单不可编辑、已公开或正在协作")
        require(self.owned(pid, attrs) == row, "歌单归属发生变化")
        journal = self.root / f"delete-{pid}.json"
        require(not journal.exists(), "此歌单已有删除记录，需先核对，禁止重放")
        tracks = self.tracks(pid, expected, day)
        entry = dict(id=pid, date=day, folder_id=self.folder, attributes=attrs,
                     tracks=tracks, started=time.time(), status="pending")
        headers = self.client._headers()
        headers["media-user-token"] = headers.pop("Music-User-Token")
        headers["x-apple-client-version"] = "2642.7.0-external"
        self.verify_target(pid, attrs["name"], headers)
        save(journal, entry)
        code = None
        try:
            code, _ = self.send(WEB + PLAYLISTS + pid + "?art%5Burl%5D=f",
                                method="DELETE", headers=headers, timeout=30)
        except (RuntimeError, OSError):
            self.log(f"{day} 删除响应不明，只读回查")
        entry["http"] = code
        save(journal, entry)
        # The folder index can temporarily return duplicate entries or a 404
        # after deletion. Confirm membership against the library collection.
        expected_ids = set(items) - {pid}
        for delay in (1, 2, 5, 10):
            time.sleep(delay)
            live = {v["id"]: v["attributes"] for v in
                    self.collection("/v1/me/library/playlists?limit=100")
                    if v["type"] == "library-playlists" and v["id"] in items}
            if set(live) == expected_ids:
                break
        require(set(live) == expected_ids, "删除后资料库与预期不符，暂停并保留记录")
        save(journal, dict(entry, status="removed", verified=time.time()))
        self.log(f"已移除日推 {day}，回查通过，HTTP {code}")
        return live

    def run(self, keep, today, current):
        import fcntl
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.root / "cleanup.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            items = self.children()
            plan = self.plan(items, keep, today, current)
            self.log(f"日推保留 {keep} 张，本次待清理 {len(plan)} 张")
            for row in plan:
                items = self.remove(row, items)
            return len(plan)
