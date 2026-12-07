"""酷狗 dfid 落盘（参照上游 0.8.3）

- 注册成功的 dfid 存到 api/.kugou_dfid.json
- 重启后（内存缓存清空）注册失败，用存下的那份顶上
- 平台判失效（152）时存下的那份也删掉；没存过时注册失败照常报出来
"""

import json

import pytest
import requests

from core.providers._bridge_base import ApiProgramError
from core.providers.kugou import client as kugou_client
from core.providers.kugou.bridge import KuGouApiBridge


def _resp(text: str) -> requests.Response:
    r = requests.Response()
    r.status_code = 200
    r._content = text.encode("utf-8")
    r.encoding = "utf-8"
    return r


class _Session:
    def __init__(self, replies):
        self.replies = list(replies)

    def get(self, *args, **kwargs):
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch):
    # 模块级缓存每个用例重新开始，相当于重启了一次
    monkeypatch.setattr(kugou_client, "_dfid_cache", {})
    monkeypatch.setattr(kugou_client, "_dfid_disk", {})
    monkeypatch.setattr(kugou_client, "_dfid_disk_loaded", False)


def _client(tmp_path, replies):
    c = kugou_client.KuGouClient()
    c._bridge = KuGouApiBridge(bin_dir=tmp_path)
    c._bridge.start = lambda: "http://127.0.0.1:1"
    c.session = _Session(replies)
    return c


def _restart(monkeypatch):
    monkeypatch.setattr(kugou_client, "_dfid_cache", {})
    monkeypatch.setattr(kugou_client, "_dfid_disk", {})
    monkeypatch.setattr(kugou_client, "_dfid_disk_loaded", False)


def test_registered_dfid_saved_and_used_after_restart(tmp_path, monkeypatch):
    c = _client(tmp_path, [_resp('{"status":1,"data":{"dfid":"D1"}}')])
    assert c._ensure_dfid() == "D1"
    saved = json.loads((tmp_path / ".kugou_dfid.json").read_text(encoding="utf-8"))
    assert saved == {"__builtin__": "D1"}

    # 重启后注册失败（平台没给 dfid），用存下的
    _restart(monkeypatch)
    c2 = _client(tmp_path, [_resp('{"status":0,"data":{}}')])
    assert c2._ensure_dfid() == "D1"


def test_no_saved_dfid_raises(tmp_path):
    c = _client(tmp_path, [_resp('{"status":0,"data":{}}')])
    with pytest.raises(ApiProgramError):
        c._ensure_dfid()


def test_invalidate_removes_saved_dfid(tmp_path, monkeypatch):
    c = _client(tmp_path, [_resp('{"status":1,"data":{"dfid":"D1"}}')])
    c._ensure_dfid()
    c._invalidate_dfid()
    saved = json.loads((tmp_path / ".kugou_dfid.json").read_text(encoding="utf-8"))
    assert saved == {}

    # 删掉后再注册失败，就没有可以顶替的了
    _restart(monkeypatch)
    c2 = _client(tmp_path, [_resp('{"status":0,"data":{}}')])
    with pytest.raises(ApiProgramError):
        c2._ensure_dfid()
