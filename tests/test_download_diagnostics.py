"""下载失败原因说清楚（搬上游 0.8.4 的做法）

覆盖：
- 下载重试用完时 Downloader.last_error 留下末次原因，大小不足是 SizeMismatchError
- _describe_download_failure 的三种文案
- QQ 会员资格按权益标志和到期时间判定，等级残留不算会员
- QQ 取链结果码透传到 err
"""

import time
from pathlib import Path

from core import downloader
from core.providers.qq import client as qq_client
import task_manager


class FakeResponse:
    def __init__(self, chunks, headers=None):
        self.status_code = 200
        self.headers = dict(headers or {})
        self._chunks = list(chunks)

    def raise_for_status(self):
        pass

    def close(self):
        pass

    def iter_content(self, chunk_size):
        return iter(self._chunks)


def test_size_mismatch_kept_as_last_error(tmp_path: Path, monkeypatch):
    """实际大小比声称的小很多 → 重试用完返回 None，last_error 是 SizeMismatchError"""
    monkeypatch.setattr(downloader.requests, "get",
                        lambda *a, **k: FakeResponse([b"x" * 1000]))
    dl = downloader.Downloader(output_dir=tmp_path, max_retries=1)

    outcome = dl.download("http://example.com/a.mp3", None, "a.mp3", expected_size=100000)

    assert outcome is None
    assert isinstance(dl.last_error, downloader.SizeMismatchError)
    assert dl.last_error.expected == 100000
    assert dl.last_error.actual == 1000
    text = task_manager._describe_download_failure(dl, 2)
    assert text == "试听片段或音源不完整（常见原因：会员未生效或权益不足）（已尝试 2 个账号）"


def test_other_failure_shows_last_error(tmp_path: Path, monkeypatch):
    """网络失败 → 文案里带上末次错误"""
    def boom(*a, **k):
        raise downloader.requests.ConnectionError("连接被重置")

    monkeypatch.setattr(downloader.requests, "get", boom)
    dl = downloader.Downloader(output_dir=tmp_path, max_retries=1)

    assert dl.download("http://example.com/a.mp3", None, "a.mp3") is None
    text = task_manager._describe_download_failure(dl, 1)
    assert text == "下载失败（重试耗尽）[连接被重置]（已尝试 1 个账号）"


def test_no_last_error_keeps_old_text(tmp_path: Path):
    dl = downloader.Downloader(output_dir=tmp_path)
    assert task_manager._describe_download_failure(dl, 3) == "下载失败（重试耗尽）（已尝试 3 个账号）"


def test_last_error_reset_on_next_success(tmp_path: Path, monkeypatch):
    """下一次成功时 last_error 清空"""
    data = b"y" * 2048
    monkeypatch.setattr(downloader.requests, "get",
                        lambda *a, **k: FakeResponse([data], {"Content-Length": str(len(data))}))
    dl = downloader.Downloader(output_dir=tmp_path, max_retries=1)
    dl.last_error = RuntimeError("上次的")

    assert dl.download("http://example.com/b.mp3", None, "b.mp3", expected_size=len(data))
    assert dl.last_error is None


# ----------------------------------------------------------------------
# QQ 会员资格
# ----------------------------------------------------------------------

NOW = 1_800_000_000


def test_qq_vip_expired_level_left_is_not_vip():
    """过期账号绿钻等级还在（Lv.6），没有权益、到期时间已过 → 非会员"""
    result = {"identity": {"level": 6, "vip": 0}, "userinfo": {"expire": NOW - 10}}
    assert qq_client._resolve_vip_status(result, now_ts=NOW) == (0, 0)


def test_qq_vip_active_by_expire_time():
    result = {"identity": {"level": 4}, "userinfo": {"expire": (NOW + 86400) * 1000}}
    assert qq_client._resolve_vip_status(result, now_ts=NOW) == (4, NOW + 86400)


def test_qq_vip_flag_without_expire():
    """没有到期信息但有权益标志 → 会员，等级缺失时记 1"""
    result = {"identity": {"vip": 1}, "userinfo": {}}
    assert qq_client._resolve_vip_status(result, now_ts=NOW) == (1, 0)


def test_qq_vip_level_only_is_not_vip():
    """只有等级、没有权益也没有到期时间 → 非会员"""
    result = {"identity": {"level": 6}, "userinfo": {}}
    assert qq_client._resolve_vip_status(result, now_ts=NOW) == (0, 0)


# ----------------------------------------------------------------------
# QQ 取链结果码
# ----------------------------------------------------------------------

def test_qq_url_result_code_passed_as_err(monkeypatch):
    """104003 → err 写“无权限”；降到 128 还是拿不到时保留降级那次的原因"""
    cli = qq_client.QqClient.__new__(qq_client.QqClient)

    def fake_request(path, body=None, timeout=None):
        if path == "/song/get_cdn_dispatch":
            return {"sip": ["http://cdn/"]}
        return {"data": [{"mid": "m1", "purl": "", "result": 104003}]}

    monkeypatch.setattr(cli, "_request", fake_request, raising=False)
    out = cli.get_song_urls(["m1"], level="lossless")

    assert out[0]["url"] is None
    assert out[0]["err"] == "无权限（账号权益不足）"


def test_qq_url_unknown_code_and_ok():
    assert qq_client._url_err_text(0) == ""
    assert qq_client._url_err_text(104013) == "播放设备受限"
    assert qq_client._url_err_text(5) == "取链失败(result=5)"
