"""歌单同步提速 + 下载任务分页和轻量状态（参照上游 0.8.3 的做法）

- 歌单同步一次查出去重集合、一次写入，结果和原来逐首判断一致
- 同一歌单同时只能有一个同步；拉不到歌单内容要报失败，不能报“已加入 0 首”
- /api/tasks 分页，顺序按实际下载顺序跨页一致；counts 是全部在途数量
- /api/tasks/status 只回汇总，和任务数量无关
"""

import threading

import pytest

import task_manager
from models import DownloadTask, Playlist, Setting, Song, db


class FakeClient:
    """只实现 get_playlist_detail 的平台客户端替身"""

    def __init__(self, tracks=None, error=None):
        self.tracks = tracks or []
        self.error = error

    def get_playlist_detail(self, playlist_id, limit=None):
        if self.error is not None:
            raise self.error
        return {"name": "测试歌单", "track_count": len(self.tracks), "tracks": self.tracks}


def _track(sid, name=None, artists="歌手"):
    return {"id": sid, "name": name or f"歌{sid}", "artists": artists, "fee": 0}


@pytest.fixture
def tm(webapp_app):
    (app,) = webapp_app
    db.session.add(Playlist(id=100, platform="netease", name="测试歌单", limit_count=500))
    db.session.commit()
    return task_manager.TaskManager(app)


def _tasks_of(playlist_id):
    return {t.song_id: t.status for t in DownloadTask.query.filter_by(playlist_id=playlist_id)}


def test_sync_classifies_like_before(tm, tmp_path):
    """已下载 → 记一条已下载；在途 → 不动；本歌单失败过 → 不再自动重试；
    排除关键字 → 跳过；文件已不在 → 重新下载；同一首出现两次只入队一次"""
    # 已下载且文件在
    f = tmp_path / "a.mp3"
    f.write_bytes(b"x")
    db.session.add(Song(id="1", platform="netease", name="歌1", file_path=str(f), status="success"))
    # 有成功记录但文件不在了
    db.session.add(Song(id="2", platform="netease", name="歌2",
                        file_path=str(tmp_path / "gone.mp3"), status="success"))
    # 别的歌单里正在等
    db.session.add(DownloadTask(platform="netease", song_id="3", playlist_id=None, status="pending"))
    # 本歌单失败过
    db.session.add(DownloadTask(platform="netease", song_id="4", playlist_id=100, status="failed"))
    Setting.set("exclude_keywords", "伴奏")
    Setting.set("exclude_scope", "playlist")
    db.session.commit()

    tracks = [_track("1"), _track("2"), _track("3"), _track("4"),
              _track("5", name="某某（伴奏）"), _track("6"), _track("6"), "坏数据", {"name": "无 id"}]
    added = tm._sync_playlist(FakeClient(tracks), 100)

    assert added == 2
    assert _tasks_of(100) == {"1": "skipped", "2": "pending", "4": "failed", "6": "pending"}
    queued = []
    while not tm._task_queue.empty():
        queued.append(tm._task_queue.get())
    assert sorted(db.session.get(DownloadTask, pk).song_id for pk in queued) == ["2", "6"]
    pl = db.session.get(Playlist, 100)
    assert pl.track_count == len(tracks)
    assert pl.last_synced_at is not None

    # 再同步一次：已下载那条不重复记，新歌已在途不再入队
    assert tm._sync_playlist(FakeClient(tracks), 100) == 0
    assert DownloadTask.query.filter_by(playlist_id=100, song_id="1").count() == 1


def test_sync_fetch_failure_is_reported(tm):
    with pytest.raises(task_manager.SyncError, match="同步失败：无法获取歌单详情"):
        tm._sync_playlist(FakeClient(error=RuntimeError("超时")), 100)

    class EmptyClient:
        def get_playlist_detail(self, playlist_id, limit=None):
            return {}

    with pytest.raises(task_manager.SyncError, match="无法获取歌单详情"):
        tm._sync_playlist(EmptyClient(), 100)


def test_same_playlist_cannot_sync_twice(tm):
    """同步还没结束时再点同步：直接告诉用户正在同步，不叠加"""
    entered = threading.Event()
    release = threading.Event()

    class SlowClient(FakeClient):
        def get_playlist_detail(self, playlist_id, limit=None):
            entered.set()
            release.wait(5)
            return super().get_playlist_detail(playlist_id, limit)

    app = tm.app
    result = {}

    def first():
        with app.app_context():
            result["n"] = tm._sync_playlist(SlowClient([_track("9")]), 100)

    th = threading.Thread(target=first)
    th.start()
    assert entered.wait(5)
    with pytest.raises(task_manager.SyncError, match="正在同步"):
        tm._sync_playlist(FakeClient([_track("9")]), 100)
    release.set()
    th.join(5)
    assert result["n"] == 1
    # 锁已释放，可以再同步
    assert tm._sync_playlist(FakeClient([_track("9")]), 100) == 0


def test_sync_all_collects_problems(tm, monkeypatch):
    db.session.add(Playlist(id=200, platform="netease", name="坏歌单"))
    db.session.commit()

    class Client:
        def get_playlist_detail(self, playlist_id, limit=None):
            if playlist_id == 200:
                raise RuntimeError("没响应")
            return {"track_count": 1, "tracks": [_track("7")]}

    monkeypatch.setattr(tm, "_get_client_default", lambda platform: Client())
    total, problems = tm.sync_all()

    assert total == 1
    assert problems == ["歌单「坏歌单」同步失败：无法获取歌单详情（上游无响应或歌单不存在）"]


# ----------------------------------------------------------------------
# /api/tasks 分页 和 /api/tasks/status
# ----------------------------------------------------------------------

@pytest.fixture
def api(webapp_app):
    from routes.api import api_bp

    (app,) = webapp_app
    app.config["SECRET_KEY"] = "test-secret"
    app.config["TASK_MANAGER"] = task_manager.TaskManager(app)
    app.register_blueprint(api_bp, url_prefix="/api")
    return app.test_client()


def _task(sid, status="pending"):
    t = DownloadTask(platform="netease", song_id=sid, song_name=f"歌{sid}", status=status)
    db.session.add(t)
    db.session.commit()
    return t.pk


def test_tasks_paged_in_download_order(api):
    pks = [_task(str(i)) for i in range(5)]
    downloading = _task("d", status="downloading")
    paused = _task("p", status="paused")
    tm = api.application.config["TASK_MANAGER"]
    tm.prioritize_task(pks[3])

    page1 = api.get("/api/tasks?per_page=3").get_json()
    page2 = api.get("/api/tasks?per_page=3&page=2").get_json()
    page3 = api.get("/api/tasks?per_page=3&page=3").get_json()

    order = [t["pk"] for t in page1["data"] + page2["data"] + page3["data"]]
    # 正在下的最前，然后优先的，其余按加入顺序
    assert order == [downloading, pks[3], pks[0], pks[1], pks[2], pks[4], paused]
    assert page1["total"] == 7
    assert page1["pages"] == 3
    assert page1["counts"] == {"pending": 5, "downloading": 1, "paused": 1}
    assert page1["has_active"] is True
    assert page1["downloading"]["pk"] == downloading


def test_tasks_page_out_of_range_and_huge(api):
    _task("1")
    body = api.get("/api/tasks?page=99999999999999999999&per_page=500").get_json()
    assert body["code"] == 0
    assert body["data"] == []
    assert body["per_page"] == 200


def test_tasks_status_is_summary_only(api):
    for i in range(30):
        _task(str(i))
    _task("x", status="failed")

    body = api.get("/api/tasks/status").get_json()

    assert "data" not in body
    assert body["counts"] == {"pending": 30, "downloading": 0, "paused": 0}
    assert body["total"] == 30
    assert body["failed_count"] == 1
    assert body["downloading"] is None
    assert (body["batch_done"], body["batch_total"]) == (0, 30)
