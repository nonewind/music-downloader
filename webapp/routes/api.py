"""JSON API 路由

接口列表（仅列常用主路径；完整路由见本文件 @api_bp.route 定义）：
- GET    /api/playlists           获取关注的歌单列表
- POST   /api/playlists           添加歌单（支持分享链接自动解析 ID）
- POST   /api/link                用链接添加：单曲/专辑直接下载，歌单走关注（支持分享短链）
- PUT    /api/playlists/<pid>     更新歌单设置（启用/limit）
- DELETE /api/playlists/<pid>     取消关注
- POST   /api/sync/<pid>          立即同步某歌单
- POST   /api/sync-all            同步所有已启用歌单
- GET    /api/songs               分页查询下载历史
- DELETE /api/songs/<pk>          删除记录（?delete_file=1 同时删除该行记录指向的本地音乐文件）
- POST   /api/songs/batch-delete  批量删除记录（{"pks":[...], "delete_file":bool}）
- POST   /api/retry               重试失败歌曲（支持单首/全部，可带 platform 限定平台）
- GET    /api/tasks               分页获取在途任务（?page&per_page，默认 50 条，最多 200）
- GET    /api/tasks/status        在途任务汇总（全站轮询用：各状态数量、正在下的那首、整批进度、失败数）
- POST   /api/tasks/<pk>/pause    暂停指定下载任务（保留 .part 断点）
- POST   /api/tasks/<pk>/resume   继续指定下载任务（断点续传）
- POST   /api/tasks/<pk>/prioritize 优先下载：等待中的任务排到其它等待中的歌前面
- DELETE /api/tasks/<pk>          删除指定下载任务（中止传输并清理临时文件）
- POST   /api/tasks/pause-all     暂停全部下载任务
- POST   /api/tasks/resume-all    继续全部下载任务
- GET    /api/stats               获取统计数据（原总览页用；0.10.0.0 起页面不再调用，接口保留）
- GET    /api/settings            获取配置
- PUT    /api/settings            保存配置
- GET    /api/ncm/status          获取内置网易云API服务状态
- POST   /api/ncm/start           启动内置网易云API服务
- POST   /api/ncm/stop            停止内置网易云API服务
- GET    /api/qq/status           获取内置QQ音乐API服务状态
- POST   /api/qq/start            启动内置QQ音乐API服务
- POST   /api/qq/stop             停止内置QQ音乐API服务
- POST   /api/qq/qr/create        生成QQ音乐扫码登录二维码（login_type: qq/wx）
- POST   /api/qq/qr/check         轮询QQ音乐扫码登录状态（成功含 cookie）
- POST   /api/ncm/qr/create       生成网易云扫码登录二维码
- POST   /api/ncm/qr/check        轮询网易云扫码登录状态（成功含 cookie）
- POST   /api/accounts/<aid>/test 测试账号登录（netease/qq 平台）
- POST   /api/organize/scan       触发后台扫描任务，立即返回 job_id
- GET    /api/organize/jobs/<id>  查询整理任务进度与结果摘要
- GET    /api/organize/state      整理总览：活跃任务/最近扫描/索引统计
- GET    /api/organize/files      本地音频文件索引分页列表
- GET    /api/organize/duplicates 重复文件分组（基于索引 + 惰性哈希）
- POST   /api/organize/clean      清理选中的重复文件（回收站/直接删除）
"""

import logging
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path
import json as _json
from urllib.parse import urljoin, urlparse

import requests

from flask import Blueprint, current_app, jsonify, request, Response
from sqlalchemy import func

from models import Account, Playlist, Setting, Song, DownloadTask, db, get_api_base_url, PLATFORMS, PLATFORM_NAMES, vip_text_for, ACTIVE_TASK_STATUSES, ORGANIZER_JOB_ACTIVE_STATUSES, OrganizerJob, OrganizerCleanItem, LocalAudioFile
from core.providers._bridge_base import ApiProgramError
from core.providers.base import MusicProvider
from routes.mcp import apply_mcp_port
from access import (TOKEN_SETTING_KEY, forbidden_untrusted, get_access_token,
                    is_trusted_request, lan_ipv4, parse_web_bind, set_token_cookie,
                    token_from_env)
from core.organizer import FileEntry, group_duplicates, read_easy_tags, track_no_of, year_of
from organizer_manager import OrganizerBusyError
from library import (LibraryBusyError, album_folder_for, album_rows, ensure_not_busy,
                     execute_plans, file_problem, find_empty_dirs, plan_album_edit,
                     plan_move_songs, remove_empty_dirs, split_album_dir, suggest_placement)
from paths import current_output_dir
from task_manager import (
    SyncError,
    UPGRADE_BATCH_LIMIT,
    UPGRADE_COOLDOWN_DAYS,
    _month_start,
    find_upgrade_candidates,
)
from core.providers.netease.parse_links import parse_netease_link, parse_playlist_id
from core.providers.kugou import bridge as kugou_bridge
from core.providers.kugou.client import register_gcid
from core.providers.kugou.parse_links import parse_kugou_link, parse_kugou_playlist_id, parse_kugou_share
from core.providers.qq.parse_links import parse_qq_link, parse_qq_playlist_id
from core.providers import get_provider
from core.providers.netease import bridge
from core.providers.qq import bridge as qq_bridge

api_bp = Blueprint("api", __name__)
logger = logging.getLogger(__name__)


def _monthly_counts(account_ids) -> dict[int, int]:
    """批量统计账号本月成功下载数（一次 GROUP BY，无记录的账号不在结果中）"""
    ids = list(account_ids)
    if not ids:
        return {}
    return dict(db.session.query(Song.account_id, func.count(Song.id)).filter(
        Song.account_id.in_(ids),
        Song.status == "success",
        Song.downloaded_at >= _month_start(),
    ).group_by(Song.account_id).all())


def _monthly_downloaded(account_id: int) -> int:
    """统计账号本月成功下载数"""
    return _monthly_counts([account_id]).get(account_id, 0)


def _refresh_account_info(acc: Account, cookie: str | None = None) -> str:
    """刷新账号信息：昵称、会员类型、会员到期时间

    netease / qq 平台支持自动刷新；酷狗等平台跳过。

    Args:
        acc: 账号对象（会被原地修改，但不 commit）
        cookie: 用指定 cookie 测试；None 时用 acc.cookie

    Returns:
        提示信息：空串=正常；非空=部分成功提示（如 QQ 昵称未取到）
    """
    if acc.platform in ("qq", "kugou"):
        return _refresh_user_info_account(acc, cookie, acc.platform)
    if acc.platform != "netease":
        return ""
    use_cookie = cookie if cookie is not None else (acc.cookie or "")
    if not use_cookie:
        return ""
    try:
        client = _create_client(cookie=use_cookie)
        info = client.get_account_info()
        if info.get("code") == 200:
            a = info.get("account") or {}
            p = info.get("profile") or {}
            # profile 为空即匿名态（/user/account 未登录也返回 code=200）：
            # 不覆盖账号原有信息，返回错误提示让用户重新扫码/检查 cookie
            if not p:
                logger.warning("网易云 Cookie 未生效(profile=null): %s", acc.name)
                return "Cookie 未生效，请重新扫码获取"
            # 昵称权威字段在 profile.nickname（account 无 nickname，userName
            # 是登录名非昵称）。⚠️ account.vipType 不可信：新版黑胶 SVIP 账号
            # 该字段恒返 11（上游老编码已弃用），SVIP 标识仅在 profile.vipType=110
            # 与 /vip/info 的 redplus 包（vipCode=300）中，故此处先按 account.vipType
            # 兜底，再在下方用 vip_package=="redplus" 修正为 12
            acc.nickname = (p.get("nickname") or "").strip() or (a.get("userName") or "")
            acc.vip_type = int(a.get("vipType") or 0)
            acc.last_check_at = datetime.now()
        # 获取会员到期时间（接口失败则不更新该字段）
        vip_info = client.get_vip_info()
        if vip_info:
            # SVIP 修正：redplus = 黑胶SVIP（vipCode=300）。account.vipType 对
            # SVIP 账号恒返 11，若不修正会错误显示为「黑胶VIP」
            if vip_info.get("vip_package") == "redplus":
                acc.vip_type = 12
            expire_ms = vip_info.get("expire_time")
            if expire_ms:
                try:
                    acc.vip_expire_at = datetime.fromtimestamp(int(expire_ms) / 1000)
                except (TypeError, ValueError, OSError, OverflowError):
                    pass
    except Exception as e:
        logger.warning("刷新账号信息失败 (%s): %s", acc.name, e)
    return ""


def _apply_user_info(acc: Account, info: dict, keep_nickname: bool) -> None:
    """把 QQ/酷狗 get_user_info 的归一结果写回账号（不 commit）

    keep_nickname: 上游昵称为空时保留存量昵称（QQ 新服务端无昵称接口）
    """
    if info.get("nickname") or not keep_nickname:
        acc.nickname = info.get("nickname") or ""
    acc.vip_type = info.get("vip_type") or 0
    acc.vip_expire_at = None
    expire_ts = info.get("vip_expire_ts") or 0
    if expire_ts > 0:
        try:
            acc.vip_expire_at = datetime.fromtimestamp(expire_ts)
        except (TypeError, ValueError, OSError, OverflowError):
            pass
    acc.last_check_at = datetime.now()


def _refresh_user_info_account(acc: Account, cookie: str | None, platform: str) -> str:
    """刷新 QQ音乐 / 酷狗音乐 账号信息（会员等级、到期时间、昵称）

    QQ 调 /user/get_vip_info、酷狗调 /user/detail。cookie 无效或接口异常时
    保留账号原有信息不覆盖（避免误清空），记日志返回空提示。

    Returns:
        提示信息：空串=完全正常
    """
    use_cookie = cookie if cookie is not None else (acc.cookie or "")
    if not use_cookie:
        return ""
    label = PLATFORM_NAMES.get(platform, platform)
    try:
        info = _create_client(cookie=use_cookie, platform=platform).get_user_info()
        if not info.get("ok"):
            logger.warning("刷新%s账号信息失败 (%s): %s", label, acc.name, info.get("msg"))
            return ""
        _apply_user_info(acc, info, keep_nickname=(platform == "qq"))
        return info.get("msg") or ""
    except Exception as e:
        logger.warning("刷新%s账号信息失败 (%s): %s", label, acc.name, e)
    return ""


def _get_task_manager():
    return current_app.config["TASK_MANAGER"]


def _create_client(cookie: str = "", platform: str = "netease") -> MusicProvider:
    """创建指定平台的 Provider（返回 provider，自动按平台应用 API 服务地址设置）

    API 地址按平台分流：qq → use_custom_qq_api_url + qq_api_base_url
    （为空走内置 qqmusic-api bridge）；kugou → use_custom_kugou_api_url +
    kugou_api_base_url（为空走内置 kugou-api bridge）；netease → 现有
    自定义 API URL 逻辑（为空走内置 bridge）。
    """
    p = get_provider(platform)
    p.set_custom_base_url(get_api_base_url(platform))
    if cookie:
        p.set_cookie(cookie)
    return p


def _get_client(platform: str = "netease") -> MusicProvider:
    """用第一个启用的指定平台账号 cookie 创建 provider（用于发现页/添加歌单等公开接口）

    无启用账号时用空 cookie。
    """
    acc = Account.query.filter_by(platform=platform, enabled=True).order_by(Account.sort_order, Account.id).first()
    cookie = acc.cookie if acc else ""
    return _create_client(cookie=cookie or "", platform=platform)


def _req_platform() -> str:
    """从请求中读取平台标识（POST 取 body.platform，GET 取 query.platform）

    非白名单值一律回退 netease（单点防御：download_single_song 不经
    get_provider 校验，脏值会一路落库污染 DownloadTask/Song.platform）。
    """
    if request.method == "POST":
        data = _json_body()
        p = (data.get("platform") or "").strip().lower() or "netease"
    else:
        p = (request.args.get("platform") or "").strip().lower() or "netease"
    return p if p in PLATFORMS else "netease"


def _safe_int(value, default: int, lo: int | None = None, hi: int | None = None) -> int:
    """安全解析整数：非法值返回 default，可选范围限制"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    if lo is not None and n < lo:
        n = lo
    if hi is not None and n > hi:
        n = hi
    return n


def _json_body() -> dict:
    """安全解析 JSON 请求体；非对象（数组/字符串/非法 JSON）一律返回空 dict"""
    data = request.get_json(force=True, silent=True)
    return data if isinstance(data, dict) else {}


# ======================================================================
# 歌单管理
# ======================================================================
@api_bp.route("/playlists")
def get_playlists():
    """获取已关注的歌单列表"""
    playlists = Playlist.query.order_by(Playlist.created_at).all()
    return jsonify({"code": 0, "data": [p.to_dict() for p in playlists]})


@api_bp.route("/playlists", methods=["POST"])
def add_playlist():
    """添加歌单

    请求体：
        {"source": "3778678" 或 "https://music.163.com/playlist?id=xxx" 或榜单ID,
         "type": "official" 或 "user",
         "limit": 100,
         "platform": "netease" / "qq" / "kugou"}
    """
    data = _json_body()
    # 找歌页卡片「关注」发来的 source 是数字 ID，手动添加发来的是文字，统一转成文字
    source = str(data.get("source") or "").strip()
    pl_type = data.get("type", "user")
    limit = _safe_int(data.get("limit", 100), 100, lo=1, hi=9999)
    platform = (data.get("platform") or "").strip().lower() or "netease"

    # platform 显式白名单（与 add_account 同款）：platform 会原样入库并经
    # 前端 innerHTML 输出，脏值既有 XSS 面、也会污染复合主键维度
    if platform not in PLATFORMS:
        return jsonify({"code": 1, "msg": f"不支持的平台: {platform}，可选: {PLATFORM_NAMES}"}), 400

    if not source:
        return jsonify({"code": 1, "msg": "请输入歌单 ID 或链接"})
    return _add_playlist(source, pl_type, limit, platform)


def _add_playlist(source: str, pl_type: str, limit: int, platform: str):
    """按平台解析歌单 ID 并关注（添加歌单与 /api/link 的歌单链接共用）

    source 为歌单 ID 或链接原文（已 strip、非空），platform 已过白名单。
    """
    # 链接解析按平台分流（QQ disstid / 酷狗 rankid 与网易云 ID 均为纯数字，可共用 int 主键）
    if platform == "qq":
        pid = parse_qq_playlist_id(source)
    elif platform == "kugou":
        # 分享短链 / zlist 长链优先（含 gcid 参数或可展开），
        # 未命中回退 rankid / PC 歌单链接 / 纯数字解析
        parsed = parse_kugou_share(source)
        if parsed:
            pid = parsed["id"]
            # 预写 specialid/合成 id → gcid 缓存：详情拉取与每日同步直接命中
            register_gcid(pid, parsed["gcid"])
        else:
            pid = parse_kugou_playlist_id(source)
    else:
        pid = parse_playlist_id(source)
    if pid is None:
        return jsonify({"code": 1, "msg": "无法解析歌单 ID，请检查输入"})

    # 检查是否已存在（同平台同 ID 视为重复）；按纯主键维度取行，
    # 同 ID 已被另一平台占用时给出明确提示而非 commit 时 IntegrityError 500
    existing_any = db.session.get(Playlist, pid)
    if existing_any:
        if existing_any.platform == platform:
            return jsonify({"code": 1, "msg": f"歌单已存在: {existing_any.name}"})
        return jsonify({"code": 1,
                        "msg": f"ID {pid} 已被平台「{PLATFORM_NAMES.get(existing_any.platform, existing_any.platform)}」的歌单占用"}), 400

    # 拉取歌单信息确认有效
    try:
        client = _get_client(platform)
        detail = client.get_playlist_detail(pid, limit=1)
        if not detail:
            # QQ 榜单（pid<10000，判据来源 qq/client.py get_playlist_detail
            # 分流规则，两处须保持同步）区分「非歌曲类榜单」与真无效 ID：
            # 专辑/有声/MV 类榜单上游详情顶层 songs 恒为空，是产品层不支持
            # 而非 Cookie/ID 问题，给明确文案避免误导排查
            if platform == "qq" and pid < 10000:
                meta = client.get_toplist_meta(pid)
                if meta.get("exists") and not meta.get("has_songs"):
                    return jsonify({"code": 1, "msg":
                        f"「{meta.get('name') or pid}」为专辑/非歌曲类榜单，"
                        "无歌曲列表，无法添加"})
            if platform == "kugou":
                # 中性文案：不暴露 gcid 内部术语，兼容「歌单失效/空歌单/私密」
                return jsonify({"code": 1, "msg":
                    f"酷狗歌单 {pid} 暂无法获取内容（歌单可能已失效或为空），"
                    "可在酷狗网页版打开确认后重试"})
            return jsonify({"code": 1, "msg": "无法获取歌单信息，请检查 ID 或 Cookie"})
        # 上游歌单名为空（键存在值为 null）时不再回落 str(pid)：Playlist.name 是
        # nullable=False，"18398083374" 这种无名记录同样是脏数据，明确拒绝更一致
        name = detail.get("name")
        if not (name or "").strip():
            return jsonify({"code": 1, "msg": "上游返回歌单信息为空"}), 200
        track_count = detail.get("track_count", 0)
    except ValueError as e:
        return jsonify({"code": 1, "msg": str(e)})
    except Exception as e:
        return jsonify({"code": 1, "msg": f"获取歌单信息失败: {e}"})

    pl = Playlist(
        id=pid,
        platform=platform,
        name=name,
        type=pl_type,
        enabled=True,
        limit_count=limit,
        track_count=track_count,
    )
    db.session.add(pl)
    db.session.commit()
    logger.info("添加歌单: %s (id=%s)", name, pid)
    return jsonify({"code": 0, "data": pl.to_dict(), "msg": f"已添加: {name}"})


# ======================================================================
# 用链接添加：单曲 / 专辑直接下载，歌单走关注
# ======================================================================
# 与酷狗短链展开同一个 UA（parse_links._SHARE_UA，2026-09-30 实测可用）
_LINK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_LINK_MAX_HOPS = 5


def _link_platform(url: str) -> str | None:
    """按链接域名认平台；不是三个平台的域名返回 None

    逐跳跟随短链时每一跳都用本函数校验（只访问本平台域名）。
    """
    host = (urlparse(url).hostname or "").lower()
    if host == "163cn.tv" or host == "163.com" or host.endswith(".163.com"):
        return "netease"
    elif host == "qq.com" or host.endswith(".qq.com"):
        return "qq"
    elif host == "kugou.com" or host.endswith(".kugou.com"):
        return "kugou"
    else:
        return None


def _parse_link(platform: str, url: str) -> tuple[str, str] | None:
    """按平台认链接类型：("song" | "album" | "playlist", ID)，认不出返回 None"""
    if platform == "netease":
        return parse_netease_link(url)
    elif platform == "qq":
        return parse_qq_link(url)
    else:
        return parse_kugou_link(url)


def _follow_link(url: str, platform: str) -> tuple[str, str, str] | None:
    """跟随短链跳转，直到某一跳认得出类型

    手动逐跳（不自动跟随）：每一跳先校验仍是本平台域名，再看认不认得出；
    认得出就停，不再往下请求（酷狗歌单短链的第一跳就带 gcid 参数）。
    网络异常向上抛，由路由报给用户。

    Returns:
        (类型, ID, 认出时的链接)；跳到别的域名 / 不再跳转 / 超过跳数 → None
    """
    session = requests.Session()
    session.trust_env = False
    session.headers.update({"User-Agent": _LINK_UA})
    current = url
    for _ in range(_LINK_MAX_HOPS):
        # 第一步：请求当前这一跳，拿跳转目标
        resp = session.get(current, allow_redirects=False, timeout=8)
        location = resp.headers.get("Location")
        if not (300 <= resp.status_code < 400) or not location:
            return None
        next_url = urljoin(current, location)
        # 第二步：跳到别的域名就停（只访问本平台域名）
        if _link_platform(next_url) != platform:
            logger.info("短链跳到了别的域名，已停止: %s → %s", url, next_url)
            return None
        # 第三步：认得出就停
        found = _parse_link(platform, next_url)
        if found:
            kind, item_id = found
            return kind, item_id, next_url
        current = next_url
    return None


class LinkError(Exception):
    """链接认不出或打不开（原因给用户看）"""


def _resolve_link(url: str) -> tuple[str, str, str, str]:
    """认一个链接：平台 + 类型 + ID

    Returns:
        (平台, 类型 "song" / "album" / "playlist", ID, 认出时的链接)；
        短链跟随后仍认不出类型时类型为 "playlist"、ID 为空（交给歌单解析）
    Raises:
        LinkError: 不是三个平台的链接，或短链打不开
    """
    # 第一步：按域名认平台
    platform = _link_platform(url)
    if platform is None:
        raise LinkError("认不出这个链接，支持网易云、QQ音乐、酷狗的链接")

    # 第二步：认链接类型；认不出就当短链跟随跳转再认
    found = _parse_link(platform, url)
    if found:
        kind, item_id = found
        return platform, kind, item_id, url
    try:
        followed = _follow_link(url, platform)
    except requests.RequestException as e:
        raise LinkError(f"短链打开失败: {e}") from e
    if followed:
        kind, item_id, link = followed
        return platform, kind, item_id, link
    return platform, "playlist", "", url


def _song_title_artist(platform: str, song_id: str) -> tuple[str, str, str]:
    """取一首歌的（歌名, 歌手, 专辑）；没找到抛 LinkError"""
    try:
        details = _get_client(platform).get_song_detail([song_id])
    except Exception as e:
        raise LinkError(f"获取歌曲信息失败: {e}") from e
    meta = details[0]
    if not meta["title"]:
        raise LinkError("没找到这首歌，请检查链接或歌曲 ID")
    return meta["title"], meta["artist"], meta["album"]


@api_bp.route("/link/parse", methods=["POST"])
def parse_link():
    """只认链接、不下载：给 MCP 用，AI 先看清是哪首歌再决定下不下

    请求体：{"source": 链接或分享文案}
    返回 data：{"platform", "kind": song/album/playlist, "id"}，
        单曲另带 name / artists / album；不是单曲时 msg 说明
    """
    data = _json_body()
    source = str(data.get("source") or "").strip()
    # 第一步：取文字里的第一个链接
    m = re.search(r"https?://[^\s\"'<>]+", source)
    if not m:
        return jsonify({"code": 1, "msg": "没找到链接，请给歌曲的分享链接或分享文案"})

    # 第二步：认平台和类型
    try:
        platform, kind, item_id, source_link = _resolve_link(m.group(0))
    except LinkError as e:
        return jsonify({"code": 1, "msg": str(e)})
    if not item_id:
        return jsonify({"code": 1, "msg": "认不出这个链接是单曲、专辑还是歌单"})
    info = {"platform": platform, "kind": kind, "id": item_id}

    # 第三步：单曲查歌名歌手；专辑和歌单只说明类型，不做任何操作
    if kind != "song":
        what = "专辑" if kind == "album" else "歌单"
        return jsonify({"code": 0, "data": info,
                        "msg": f"这是{what}链接，不是单曲。要下载整张专辑或关注歌单请用「用链接添加」"})
    try:
        name, artists, album = _song_title_artist(platform, item_id)
    except LinkError as e:
        return jsonify({"code": 1, "msg": str(e)})
    info.update(name=name, artists=artists, album=album)
    return jsonify({"code": 0, "data": info, "msg": f"单曲：{artists} - {name}"})


@api_bp.route("/link", methods=["POST"])
def add_by_link():
    """用链接添加：单曲 / 专辑链接直接下载，歌单链接走关注

    请求体：
        {"source": 链接或分享文案或歌单 ID,
         "platform": 纯数字 ID 时用的平台（有链接时按域名认平台）,
         "type": "official" / "user", "limit": 100}（type/limit 只对歌单有效）
    返回：{"code":0, "msg":"..."}（歌单链接的返回与 POST /api/playlists 相同）
    """
    data = _json_body()
    source = str(data.get("source") or "").strip()
    pl_type = data.get("type", "user")
    limit = _safe_int(data.get("limit", 100), 100, lo=1, hi=9999)
    platform = (data.get("platform") or "").strip().lower() or "netease"
    if platform not in PLATFORMS:
        return jsonify({"code": 1, "msg": f"不支持的平台: {platform}，可选: {PLATFORM_NAMES}"}), 400
    if not source:
        return jsonify({"code": 1, "msg": "请粘贴链接或输入歌单 ID"})

    # 第一步：取文字里的第一个链接；没有链接（纯 ID）按所选平台当歌单
    m = re.search(r"https?://[^\s\"'<>]+", source)
    if not m:
        return _add_playlist(source, pl_type, limit, platform)
    url = m.group(0)

    # 第二、三步：认平台和类型（链接的平台优先于下拉框）
    try:
        platform, kind, item_id, link = _resolve_link(url)
    except LinkError as e:
        return jsonify({"code": 1, "msg": str(e)})
    logger.info("用链接添加: 平台 %s 类型 %s ID %s", platform, kind, item_id)

    # 第四步：按类型交给已有的路径
    if kind == "playlist":
        # 认不出类型（ID 为空）时用原文走歌单解析，保留原有能识别的歌单写法
        return _add_playlist(link if item_id else source, pl_type, limit, platform)

    tm = _get_task_manager()
    if kind == "album":
        try:
            result = tm.download_album(item_id, "", platform=platform)
        except (ValueError, ApiProgramError) as e:
            return jsonify({"code": 1, "msg": str(e)})
        if result["total"] == 0:
            return jsonify({"code": 1, "msg": "没拿到这张专辑的歌曲，请检查链接或账号"})
        msg = (f"专辑共 {result['total']} 首：入队 {result['enqueued']}，排除 {result['excluded']}，"
               f"跳过(已下载/进行中/曾失败) {result['skipped']}")
        return jsonify({"code": 0, "msg": msg})

    # 单曲：先取歌名歌手（任务记录与下载页展示用），取不到就是链接或接口有问题
    try:
        name, artists, _ = _song_title_artist(platform, item_id)
    except LinkError as e:
        return jsonify({"code": 1, "msg": str(e)})
    # fee 未知按 VIP 传（与音质升级同一约定：VIP 账号能下免费歌，反之不行）
    task_id = tm.download_single_song(item_id, name, artists, 1, platform=platform)
    if task_id is not None:
        return jsonify({"code": 0, "data": {"task_id": task_id}, "msg": f"已加入下载队列: {name}"})
    # 没入队：正在下载就给出那个任务号，否则就是已经下过
    active_pk = tm.active_task_pk(item_id, platform)
    if active_pk is not None:
        return jsonify({"code": 1, "data": {"task_id": active_pk},
                        "msg": f"「{name}」已在下载队列里"})
    return jsonify({"code": 1, "msg": f"「{name}」已经下载过"})


@api_bp.route("/playlists/<int:pid>", methods=["PUT"])
def update_playlist(pid: int):
    """更新歌单设置（enabled / limit_count / name）"""
    # platform 优先从 body 取、缺失回退 query（向后兼容，老脚本不传 platform
    # 仍按原逻辑 db.session.get(Playlist, pid)），避免同 ID 跨平台歌单混淆。
    # 统一走 _json_body()（silent=True + isinstance 归一）：原
    # request.get_json(force=True) 在空体/非法 JSON 时抛 BadRequest，
    # Flask 返回 HTML 400 页，前端 resp.json() 抛 SyntaxError
    body = _json_body()
    platform = (body.get("platform") or request.args.get("platform") or "").strip()
    pl = (Playlist.query.filter_by(id=pid, platform=platform).first()
          if platform else db.session.get(Playlist, pid))
    if not pl:
        return jsonify({"code": 1, "msg": "歌单不存在"})

    # 统一用 body（非 dict 时为空 dict），避免 data 为 list/标量时下标或 .get 崩 500
    if "enabled" in body:
        pl.enabled = bool(body["enabled"])
    if "limit_count" in body:
        pl.limit_count = _safe_int(body["limit_count"], pl.limit_count, lo=1, hi=9999)
    if "name" in body:
        # 拒绝空/None：Playlist.name 是 NOT NULL，None 会抛 IntegrityError 500
        new_name = (body.get("name") or "").strip()
        if not new_name:
            return jsonify({"code": 1, "msg": "歌单名不能为空"})
        pl.name = new_name
    db.session.commit()
    return jsonify({"code": 0, "data": pl.to_dict()})


@api_bp.route("/playlists/<int:pid>", methods=["DELETE"])
def delete_playlist(pid: int):
    """取消关注歌单（不删除已下载的歌曲记录）"""
    # DELETE 无 body，platform 从 query 取；缺失时回退纯主键查询（向后兼容）
    platform = request.args.get("platform", "").strip()
    pl = (Playlist.query.filter_by(id=pid, platform=platform).first()
          if platform else db.session.get(Playlist, pid))
    if not pl:
        return jsonify({"code": 1, "msg": "歌单不存在"})
    name = pl.name
    db.session.delete(pl)
    db.session.commit()
    logger.info("删除歌单: %s (id=%s)", name, pid)
    return jsonify({"code": 0, "msg": f"已删除: {name}"})


# ======================================================================
# 同步
# ======================================================================
@api_bp.route("/sync/<int:pid>", methods=["POST"])
def sync_playlist(pid: int):
    """立即同步某个歌单"""
    pl = db.session.get(Playlist, pid)
    if not pl:
        return jsonify({"code": 1, "msg": "歌单不存在"})
    tm = _get_task_manager()
    # 兜底为业务错误码：上游/解析层意外异常时前端能正常提示，而不是弹 HTML 报错页
    try:
        count = tm.sync_playlist(pid)
    except SyncError as e:
        # 正在同步 / 拉不到歌单内容：原因直接给用户看
        return jsonify({"code": 1, "msg": str(e)})
    except Exception as e:
        logger.exception("同步歌单 %s 失败: %s", pid, e)
        return jsonify({"code": 1, "msg": f"同步失败: {e}"}), 200
    return jsonify({"code": 0, "msg": f"已加入 {count} 首新歌到下载队列"})


@api_bp.route("/sync-all", methods=["POST"])
def sync_all():
    """同步所有已启用的歌单

    有歌单没同步成功时返回 code 1，msg 里同时写已加入的数量和每个失败歌单的原因
    """
    tm = _get_task_manager()
    try:
        count, problems = tm.sync_all()
    except Exception as e:
        logger.exception("同步全部歌单失败: %s", e)
        return jsonify({"code": 1, "msg": f"同步失败: {e}"}), 200
    if problems:
        msg = f"已加入 {count} 首新歌到下载队列；" + "；".join(problems)
        return jsonify({"code": 1, "msg": msg})
    return jsonify({"code": 0, "msg": f"已加入 {count} 首新歌到下载队列"})


# ======================================================================
# 下载历史
# ======================================================================
def _history_row(task, song) -> dict:
    """组装 /api/songs 的一行响应（字段名与历史版本一致，前端零改动）。

    "从 Song 借来的历史属性"（quality/file_path/file_size）改为任务行
    下载时刻快照优先：任务行快照列为空（存量行/失败/跳过）时回退 JOIN 的
    Song，保持升级前行为；两者皆无则为空串/0，不编造。
    """
    display_status = "success" if task.status == "done" else task.status
    # 获取平台信息：优先从 task 获取，其次从 song 获取，最后默认为 netease
    platform = task.platform or (song.platform if song else "netease") or "netease"
    return {
        "id": task.song_id,
        "pk": task.pk,
        "platform": platform,
        "platform_name": PLATFORM_NAMES.get(platform, platform),
        "name": task.song_name,
        "artists": task.artists,
        "album": song.album if song else "",
        "duration_ms": song.duration_ms if song else 0,
        "quality": task.quality or (song.quality if song else ""),
        "file_path": task.file_path or (song.file_path if song else ""),
        "file_size": task.file_size or (song.file_size if song else 0),
        "playlist_id": task.playlist_id,
        "playlist_name": task.playlist_name,
        "downloaded_at": task.updated_at.strftime("%Y-%m-%d %H:%M:%S") if task.updated_at else None,
        "status": display_status,
        "error_msg": task.error_msg,
        "account_id": task.account_id,
        "kind": task.kind or "normal",
    }


def _attach_file_states(data: list[dict]) -> None:
    """为下载历史行附加 file_state（ORG-04 下载页文件状态徽章）

    file_state 是索引派生数据，代表最近一次扫描时该路径的磁盘状态
    （LocalAudioFile.status）：
    - 仅 done 任务（响应 display_status=="success"）且 file_path 非空的行
      参与查询：索引命中 → 对应状态（active/trashed/cleaned/missing），
      未命中 → "unknown"（未入索引）；
    - 其余行（在途/失败/跳过/无文件路径）file_state=None，前端不渲染徽章。

    单条 IN 查询建 path→status 映射（去重后一次命中本页全部行）；只读索引
    表，不改任何写路径，也不影响 /api/songs 既有分页与过滤逻辑。
    """
    for row in data:
        row["file_state"] = None
    paths: list[str] = []
    seen: set[str] = set()
    for row in data:
        p = row.get("file_path")
        if row.get("status") == "success" and p and p not in seen:
            seen.add(p)
            paths.append(p)
    if not paths:
        return
    state_by_path = dict(
        db.session.query(LocalAudioFile.path, LocalAudioFile.status)
        .filter(LocalAudioFile.path.in_(paths))
        .all()
    )
    for row in data:
        if row.get("status") == "success" and row.get("file_path"):
            row["file_state"] = state_by_path.get(row["file_path"], "unknown")


@api_bp.route("/songs")
def get_songs():
    """分页查询下载历史

    数据源改为 download_tasks 表（支持同一首歌在多个歌单多条记录）。
    通过 LEFT JOIN songs 表补充文件信息（file_path/file_size/quality）。
    done 行额外附加 file_state（索引派生，见 _attach_file_states）。

    参数：
        page (默认 1)
        per_page (默认 20)
        status (可选: success/failed/skipped)
        keyword (可选: 搜索歌名/歌手)
        kind (可选: normal/upgrade，任务类型；失败重试栏用 kind=normal
              只统计「全部重试」能处理的失败记录)
    """
    # page 设上限：偏移量太大时数据库报溢出错误
    page = _safe_int(request.args.get("page", 1), 1, lo=1, hi=100000)
    per_page = _safe_int(request.args.get("per_page", 20), 20, lo=1, hi=500)
    status = request.args.get("status", "")
    keyword = request.args.get("keyword", "").strip()

    # download_tasks.status: done/skipped/failed/pending/downloading/paused
    # 前端筛选 status: success/failed/skipped
    # 映射：success → done, skipped → skipped, failed → failed
    # 注意：无筛选时不按状态过滤，因此在途任务（pending/downloading/paused）
    # 也会出现在下载历史「全部」视图，display_status 原样为 paused
    # JOIN 补 platform 条件：两平台并存后防止跨平台 song_id 撞号导致文件信息张冠李戴
    query = db.session.query(
        DownloadTask, Song
    ).outerjoin(
        Song, db.and_(DownloadTask.song_id == Song.id, DownloadTask.platform == Song.platform)
    )

    # 白名单映射：未列出的值显式 400，避免 "?status=pending" 这类未知值
    # 静默不进入任何分支 → 返回全部记录，与调用方语义正好相反
    status_map = {"success": "done", "skipped": "skipped", "failed": "failed"}
    if status:
        mapped = status_map.get(status)
        if mapped is None:
            return jsonify({"code": 1,
                            "msg": f"无效的 status 参数: {status}"
                                   f"（可选: success/skipped/failed）"}), 400
        query = query.filter(DownloadTask.status == mapped)

    kind = request.args.get("kind", "")
    if kind:
        if kind not in ("normal", "upgrade"):
            return jsonify({"code": 1,
                            "msg": f"无效的 kind 参数: {kind}（可选: normal/upgrade）"}), 400
        query = query.filter(DownloadTask.kind == kind)

    if keyword:
        like = f"%{keyword}%"
        query = query.filter(
            db.or_(DownloadTask.song_name.like(like), DownloadTask.artists.like(like))
        )

    query = query.order_by(DownloadTask.updated_at.desc())

    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    data = []
    for task, song in pagination.items:
        data.append(_history_row(task, song))
    # 下载页文件状态（ORG-04）：done 行附加索引派生的 file_state 徽章数据
    _attach_file_states(data)

    return jsonify({
        "code": 0,
        "data": data,
        "total": pagination.total,
        "pages": pagination.pages,
        "page": page,
    })


@api_bp.route("/songs/failed", methods=["DELETE"])
def delete_all_failed_songs():
    """清除所有下载失败记录（download_tasks + songs 两表）

    失败记录不涉及 pending/downloading 任务，无竞态风险；
    失败记录无本地音乐文件，无需处理文件删除。
    清除后该歌曲可重新下载（songs 表 failed 去重记录已删）。
    """
    task_count = DownloadTask.query.filter_by(status="failed").delete(synchronize_session=False)
    song_count = Song.query.filter_by(status="failed").delete(synchronize_session=False)
    db.session.commit()
    logger.info("批量清除失败记录: tasks=%d, songs=%d", task_count, song_count)
    return jsonify({
        "code": 0,
        "msg": f"已清除 {task_count} 条失败记录",
        "task_count": task_count,
        "song_count": song_count,
    })


def _same_file_path(a: str, b: str) -> bool:
    """判断两个路径是否指向同一文件（归一化 ..、分隔符与软链接后比较）"""
    try:
        return Path(a).resolve() == Path(b).resolve()
    except (OSError, ValueError):
        return a == b


def _delete_song_record(pk: int, delete_file: bool) -> tuple[bool, str]:
    """删除单条下载记录的核心逻辑（单条删除与批量删除共用）

    Returns:
        (是否删除成功, 提示消息)。语义与 DELETE /api/songs/<pk> 完全一致：
        - 仅删记录（delete_file=False）：删除该条 download_tasks 记录；若该歌曲
          (song_id, platform) 没有其他 done 任务引用，则一并删除 songs 表记录，
          使重新下载不再被"已下载"去重拦截；
        - delete_file=True（按行删除，v0.7.7.1 起一行一档）：删除该行快照
          file_path 指向的本地文件（快照为空时回退 Song.file_path，兼容存量行），
          只删除选中的这一行任务记录（不再级联删除同曲其他历史行）；Song 联动：
          无剩余任务行则删 Song 行；被删文件正是 Song 当前指向的文件时，改指
          剩余最新 done 行的非空快照（无可用快照则保持悬空，由文件丢失放行
          重下机制兜底）；其余情况 Song 不动。文件删除失败不阻断记录删除。
        - 两种模式均要求该歌曲无未结束任务（pending/downloading/paused），
          避免与下载中的 worker 竞态（任务行/Song 行被删后 worker 状态更新落空）。
    """
    task = db.session.get(DownloadTask, pk)
    if not task:
        return False, "记录不存在"

    # 前置阻断：该歌曲存在未结束的任务（含本记录自身）时禁止删除，
    # 两种模式共用——级联删除会删掉进行中的任务行，仅删记录则本行
    # 就是进行中的任务，均会与 worker 竞态导致状态更新落空
    active = DownloadTask.query.filter(
        DownloadTask.song_id == task.song_id,
        DownloadTask.platform == task.platform,
        DownloadTask.status.in_(ACTIVE_TASK_STATUSES),
    ).first()
    if active:
        # 按实际状态区分提示：paused 任务并非"正在下载"，
        # 笼统说"正在下载中"会让用户困惑该去哪里处理
        if active.status == "paused":
            return False, "该歌曲存在已暂停的下载任务，请先在「下载任务」中继续或删除后再删除记录"
        return False, "该歌曲正在下载中，请等待完成后再删除"

    song = Song.query.filter_by(id=task.song_id, platform=task.platform).first()

    if delete_file:

        # 待删文件：优先取选中行的快照（v0.7.7.1 起一行一档，删的应是
        # 这一行当时下载的文件）；存量行快照为空时回退 Song 指向的文件
        # （旧版行为兼容，不回填不编造）
        target_path = task.file_path or (song.file_path if song else "")

        file_msg = ""
        if not target_path:
            file_msg = "（无关联音乐文件）"
        else:
            ok, err = _delete_song_file(target_path)
            if err:
                # 白名单拦截 / 文件占用等：文件未删，记录照删——按行删除
                # 只影响选中这一行，不像旧版级联那样会放大误删面
                logger.warning("删除音乐文件未成功（记录照删）: pk=%s path=%s: %s",
                               pk, target_path, err)
                file_msg = f"（音乐文件未删除：{err}）"
            else:
                file_msg = "和音乐文件" if ok else "（音乐文件已不存在）"

        # 只删除选中的这一行（不再级联删除同曲其他历史行）
        log_ctx = (task.artists, task.song_name, task.song_id, task.platform)
        db.session.delete(task)

        # Song 联动：
        # - 无剩余任务行：删 Song，使重新下载不被"已下载"去重拦截；
        # - 有剩余行且被删文件正是 Song 当前指向：改指剩余最新 done 行的
        #   非空快照（按 updated_at/created_at 取最新）；无可用快照则
        #   Song.file_path 保持悬空，由文件丢失放行重下机制兜底；
        # - 有剩余行但删的是旧档位文件：Song 不动。
        if song:
            remaining = DownloadTask.query.filter(
                DownloadTask.pk != pk,
                DownloadTask.song_id == task.song_id,
                DownloadTask.platform == task.platform,
            ).all()
            if not remaining:
                db.session.delete(song)
            elif (target_path and song.file_path
                  and _same_file_path(target_path, song.file_path)):
                latest_done = DownloadTask.query.filter(
                    DownloadTask.pk != pk,
                    DownloadTask.song_id == task.song_id,
                    DownloadTask.platform == task.platform,
                    DownloadTask.status == "done",
                ).order_by(DownloadTask.updated_at.desc(),
                           DownloadTask.created_at.desc(),
                           DownloadTask.pk.desc()).all()
                pick = next((t for t in latest_done if t.file_path), None)
                if pick:
                    song.file_path = pick.file_path
                    song.file_size = pick.file_size or 0
                    song.quality = pick.quality or ""
                    logger.info("Song 改指剩余最新 done 行快照: song_id=%s platform=%s -> %s",
                                task.song_id, task.platform, pick.file_path)
                else:
                    logger.info("剩余行无可用文件快照，Song.file_path 保持悬空"
                                "(song_id=%s, platform=%s)，文件丢失放行重下机制会兜底",
                                task.song_id, task.platform)
        db.session.commit()

        logger.info("删除下载记录(含文件): pk=%s %s - %s (song_id=%s, platform=%s, 文件=%s)",
                    pk, *log_ctx, target_path or "-")
        return True, f"已删除 1 条记录{file_msg}"

    # ---- 仅删除记录：单条删除 ----

    # 是否还有其他 done 任务引用同一首歌（多歌单场景）
    other_done = DownloadTask.query.filter(
        DownloadTask.pk != pk,
        DownloadTask.song_id == task.song_id,
        DownloadTask.platform == task.platform,
        DownloadTask.status == "done",
    ).first()

    db.session.delete(task)
    # 清理 songs 记录：
    # - 无其他 done 任务引用：success/failed 记录一并删除（方案 A 核心，
    #   删除后 download_single_song 等去重查询不再命中，可重新下载）
    # - 仍有其他 done 任务引用：保留 success 记录（其他历史行的
    #   file_path/quality 靠它 JOIN 补充），仅清理 failed 记录
    if song and (not other_done or song.status != "success"):
        db.session.delete(song)
    # commit 后对象过期，日志字段需提前取出
    log_ctx = (task.artists, task.song_name, task.song_id, task.platform)
    db.session.commit()

    logger.info("删除下载记录: pk=%s %s - %s (song_id=%s, platform=%s)",
                pk, *log_ctx)
    return True, "已删除"


@api_bp.route("/songs/<int:pk>", methods=["DELETE"])
def delete_song(pk: int):
    """删除下载记录（按 download_tasks.pk 删除）

    可选 query 参数：
        delete_file=1  同时删除该行记录快照指向的本地音乐文件（快照为空时
                       回退 Song.file_path）；仅删除选中这一行，同曲其他
                       历史行保留（Song 按 _delete_song_record 规则联动）

    行为说明见 _delete_song_record（单条/批量删除共用）。
    """
    delete_file = request.args.get("delete_file") in ("1", "true", "True")
    ok, msg = _delete_song_record(pk, delete_file)
    return jsonify({"code": 0 if ok else 1, "msg": msg})


@api_bp.route("/songs/batch-delete", methods=["POST"])
def batch_delete_songs():
    """批量删除下载记录

    请求体：{"pks": [task.pk, ...], "delete_file": bool}
    逐条复用单删逻辑——文件删除不可回滚，不做整批事务，单条失败
    （如该歌曲正在下载）跳过并继续其余；上限 500 条防误传超大列表。
    """
    data = _json_body()
    pks = data.get("pks")
    if not isinstance(pks, list) or not pks:
        return jsonify({"code": 1, "msg": "缺少 pks 列表"})
    delete_file = data.get("delete_file") in (True, "true", 1, "1")

    deleted, first_err = 0, ""
    for raw in pks[:500]:
        try:
            pk = int(raw)
        except (TypeError, ValueError):
            continue
        ok, msg = _delete_song_record(pk, delete_file)
        if ok:
            deleted += 1
        elif not first_err:
            first_err = msg

    msg = f"已删除 {deleted} 条"
    if first_err:
        msg += f"（部分未删除：{first_err}）"
    return jsonify({"code": 0, "deleted": deleted, "msg": msg})


def _resolve_output_dir() -> Path:
    """解析下载输出目录（规则见 paths.output_dir_path，resolve 后返回）"""
    return current_output_dir()


def _delete_song_file(file_path: str) -> tuple[bool, str]:
    """删除本地音乐文件

    Returns:
        (是否实际删除了文件, 错误信息)。err 非空表示不应继续删库。
        文件本来就不存在时返回 (False, "")，视为可继续删库。
    """
    try:
        path = Path(file_path).resolve()
    except (OSError, ValueError) as e:
        return False, f"无效的文件路径（{e}）"

    # 安全校验：只允许删除下载目录内的文件，防止误删任意路径
    out_dir = _resolve_output_dir()
    if not path.is_relative_to(out_dir):
        return False, "文件不在下载目录内，为安全起见未删除"

    if not path.exists():
        return False, ""

    try:
        path.unlink()
        return True, ""
    except OSError as e:
        # Windows 下文件被占用（如正在播放）会走到这里
        logger.warning("删除音乐文件失败: %s (%s)", path, e)
        return False, str(e)


# ======================================================================
# 重试
# ======================================================================
@api_bp.route("/retry", methods=["POST"])
def retry_failed():
    """重试失败的歌曲

    请求体：
        {"song_ids": [1,2,3]}  指定重试
        {"song_ids": [1,2,3], "platform": "netease"}  指定平台重试
        {} 或 {"song_ids": null}  全部重试
    不传 platform 时行为与旧版一致（全部平台）；传 platform 时仅重试该平台
    （Song 为 (id, platform) 复合主键，同 id 双平台并存时避免误重试）
    """
    data = _json_body()
    song_ids = data.get("song_ids")
    platform = (data.get("platform") or "").strip() or None
    tm = _get_task_manager()
    count = tm.retry_failed(song_ids, platform)
    if count == 0:
        return jsonify({"code": 0, "msg": "没有需要重试的歌曲"})
    return jsonify({"code": 0, "msg": f"已加入 {count} 首到重试队列"})


# ======================================================================
# 任务进度
# ======================================================================
@api_bp.route("/tasks")
def get_tasks():
    """分页获取在途任务（pending + downloading + paused）

    参数：page（默认 1）、per_page（默认 50，最多 200）
    返回：
        data        这一页的任务，按实际下载顺序排
        total / pages / page / per_page  分页信息
        其余字段同 /api/tasks/status（counts、has_active、paused_all、
        downloading、batch_done、batch_total、failed_count）
    """
    # page 设上限：偏移量太大时数据库报溢出错误
    page = _safe_int(request.args.get("page", 1), 1, lo=1, hi=100000)
    per_page = _safe_int(request.args.get("per_page", 50), 50, lo=1, hi=200)
    tm = _get_task_manager()
    summary = tm.get_task_summary()
    tasks = tm.get_active_tasks(page=page, per_page=per_page)
    total = summary["total"]
    pages = (total + per_page - 1) // per_page
    return jsonify({
        "code": 0,
        "data": tasks,
        "page": page,
        "pages": pages,
        "per_page": per_page,
        **summary,
    })


@api_bp.route("/tasks/status")
def get_tasks_status():
    """在途任务汇总（全站轮询用，返回内容和任务数量无关）"""
    tm = _get_task_manager()
    return jsonify({"code": 0, **tm.get_task_summary()})


@api_bp.route("/tasks/<int:pk>")
def get_task(pk: int):
    """查一个任务的状态、进度和结果（MCP 拿下载时返回的 task_id 来查）

    status：pending 等待中 / downloading 下载中 / paused 已暂停 /
            done 下好了 / failed 失败（error_msg 是原因）/ skipped 跳过
    """
    task = db.session.get(DownloadTask, pk)
    if not task:
        return jsonify({"code": 1, "msg": "任务不存在"})
    return jsonify({"code": 0, "data": task.to_dict()})


@api_bp.route("/tasks/<int:pk>/pause", methods=["POST"])
def pause_task(pk: int):
    """暂停指定下载任务"""
    tm = _get_task_manager()
    ok, msg = tm.pause_task(pk)
    return jsonify({"code": 0 if ok else 1, "msg": msg})


@api_bp.route("/tasks/<int:pk>/resume", methods=["POST"])
def resume_task(pk: int):
    """继续（恢复）指定已暂停任务"""
    tm = _get_task_manager()
    ok, msg = tm.resume_task(pk)
    return jsonify({"code": 0 if ok else 1, "msg": msg})


@api_bp.route("/tasks/<int:pk>/prioritize", methods=["POST"])
def prioritize_task(pk: int):
    """优先下载：等待中的任务排到其它等待中的歌前面（不打断正在下载的）"""
    tm = _get_task_manager()
    ok, msg = tm.prioritize_task(pk)
    return jsonify({"code": 0 if ok else 1, "msg": msg})


@api_bp.route("/tasks/<int:pk>", methods=["DELETE"])
def delete_task(pk: int):
    """删除指定下载任务

    下载中的任务会被中止，残留 .part 临时文件由 worker 收尾清理。
    注意与 DELETE /api/songs/<pk> 的区别：本接口删的是"任务"，
    不动 songs 表（下载历史记录）。
    """
    tm = _get_task_manager()
    ok, msg = tm.delete_task(pk)
    return jsonify({"code": 0 if ok else 1, "msg": msg})


@api_bp.route("/tasks/pause-all", methods=["POST"])
def pause_all_tasks():
    """暂停全部在途任务"""
    tm = _get_task_manager()
    n = tm.pause_all()
    return jsonify({"code": 0, "msg": f"已暂停 {n} 个任务" if n else "没有可暂停的任务"})


@api_bp.route("/tasks/resume-all", methods=["POST"])
def resume_all_tasks():
    """继续全部已暂停任务"""
    tm = _get_task_manager()
    n = tm.resume_all()
    return jsonify({"code": 0, "msg": f"已继续 {n} 个任务" if n else "没有已暂停的任务"})


# ======================================================================
# 统计数据
# ======================================================================
@api_bp.route("/stats")
def get_stats():
    """统计数据（原总览页用；0.10.0.0 起总览页取消，页面不再调用，接口保留）"""
    total = Song.query.count()
    success = Song.query.filter_by(status="success").count()
    failed = Song.query.filter_by(status="failed").count()
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_count = Song.query.filter(
        Song.downloaded_at >= today,
        Song.status == "success",
    ).count()
    active_playlists = Playlist.query.filter_by(enabled=True).count()
    total_playlists = Playlist.query.count()

    # 当前队列数
    pending = DownloadTask.query.filter_by(status="pending").count()
    downloading = DownloadTask.query.filter_by(status="downloading").count()

    return jsonify({
        "code": 0,
        "data": {
            "total": total,
            "success": success,
            "failed": failed,
            "today": today_count,
            "active_playlists": active_playlists,
            "total_playlists": total_playlists,
            "pending": pending,
            "downloading": downloading,
        }
    })


# ======================================================================
# 设置
# ======================================================================
@api_bp.route("/settings")
def get_settings():
    """获取配置"""
    from models import DEFAULT_SETTINGS
    data = {}
    for key in DEFAULT_SETTINGS:
        data[key] = Setting.get(key, DEFAULT_SETTINGS[key])
    # 平台音质迁移：未单独设置 level_<platform> 时回填旧全局 level，
    # 避免用户在设置页点保存时把旧音质配置静默覆盖为默认值
    legacy_level = Setting.get("level", "exhigh") or "exhigh"
    if legacy_level not in _VALID_LEVELS:
        # 旧档位（如 higher 192k，新 UI 已不支持）迁移到最近的高档位，
        # 避免设置页 select 无此选项显示空白
        legacy_level = "exhigh"
    for p in PLATFORMS:
        if not data.get(f"level_{p}"):
            data[f"level_{p}"] = legacy_level
    # 访问令牌只回报状态，永不回显明文
    data["access_token_enabled"] = bool(get_access_token())
    data["access_token_from_env"] = token_from_env()
    # 本机内网地址：设置页「复制 SKILL」用来填 MCP 地址
    data["lan_ip"] = lan_ipv4()
    return jsonify({"code": 0, "data": data})


# 数值型设置项的合法区间（web_port 是 host:port 字符串，刻意不在表内）
_NUMERIC_SETTINGS = {
    "ncm_api_port":             (1024, 65535),
    "qq_api_port":              (1024, 65535),
    "kugou_api_port":           (1024, 65535),
    "max_retries":              (1, 10),
    "default_playlist_limit":   (1, 9999),
    "hourly_limit_per_account": (0, 10000),
    "sync_jitter":              (0, 3600),
    "qq_keepalive_hours":       (0, 24),
}

# 音质档位设置项（档位值沿用网易云语义）与合法值域
# 三平台共用值域：各平台下拉为其子集（QQ 独有 ogg640，网易云独有
# jyeffect/dolby/vivid/sky，酷狗沿用普通档）；未列出的档位会在保存时
# 被重置为空串，新增档位必须同步补进本表
_LEVEL_SETTINGS = {"level_netease", "level_qq", "level_kugou"}
_VALID_LEVELS = {
    "standard", "exhigh", "lossless", "hires",
    "jymaster", "ogg640", "jyeffect", "dolby", "vivid", "sky",
}

# 自定义 API 服务地址类设置项：下载/同步/账号测试会把全部账号 Cookie 作为
# 请求头发往该地址，保存时必须校验协议与主机名（防指向攻击者服务器窃取 Cookie）
_URL_SETTINGS = {"custom_api_url", "qq_api_base_url", "kugou_api_base_url"}


def _validate_api_url(key: str, value: str) -> str:
    """校验自定义 API URL：非空时必须 http/https 协议且带主机名

    Returns:
        错误提示；空串表示合法
    """
    if key not in _URL_SETTINGS or not value:
        return ""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(value)
    except ValueError:
        return f"{key} 不是合法的 URL"
    if parts.scheme not in ("http", "https"):
        return f"{key} 仅支持 http/https 协议"
    if not parts.netloc:
        return f"{key} 缺少主机名（形如 http://127.0.0.1:45602）"
    return ""


# 仅可信来源（本机 / 网关 / 令牌）可修改的设置项：
# - 自定义 API 地址与其开关：全部账号 Cookie 会发往该地址
# - output_dir：音乐整理的删除/移动操作以下载目录为边界
# - web_port / mcp_port：监听地址（改为对外监听即扩大暴露面）
# - mcp_allow_public：MCP 端口允许外网连接
_TRUSTED_ONLY_SETTINGS = _URL_SETTINGS | {
    "use_custom_api_url", "use_custom_qq_api_url", "use_custom_kugou_api_url",
    "output_dir", "web_port", "mcp_port", "mcp_allow_public",
}


def _is_sensitive_change(key: str, value) -> bool:
    """该字段提交值是否构成敏感变更（设置页每次全量提交，未改动的字段不算）

    - URL：清空不算（清空只会让请求回到内置服务）
    - use_custom_* / mcp_allow_public：只有打开算
    - 其他：值与库内不同即算
    """
    from models import DEFAULT_SETTINGS
    new = str(value if value is not None else "").strip()
    cur = Setting.get(key, DEFAULT_SETTINGS.get(key, ""))
    if key in _URL_SETTINGS:
        return bool(new) and new != cur.strip()
    if key.startswith("use_custom_") or key == "mcp_allow_public":
        return new == "true" and cur != "true"
    return new != str(cur).strip()


@api_bp.route("/settings", methods=["PUT"])
def save_settings():
    """保存配置（设置全局生效）

    请求体：key-value 字典，仅更新提交的字段。
    web_port 修改后需重启服务才生效。
    三个 API 服务端口只在程序启动时读取，修改后需重启程序生效。
    """
    from models import DEFAULT_SETTINGS
    data = _json_body()
    if not isinstance(data, dict):          # 保留原防御（_json_body 已保证 dict，此检查恒真，0 成本）
        return jsonify({"code": 1, "msg": "请求体必须是 JSON 对象"}), 400
    allowed = set(DEFAULT_SETTINGS.keys())
    # 开关类设置统一为 "true"/"false"：读取侧一律按 == "true" 判定，直接
    # str(True) 得到 "True" 会让裸 API 调用方的开关被静默视为关闭。
    # 必须先于敏感项判定：否则 JSON true 以 "True" 参与比较，被判为
    # "未打开"而绕过可信来源校验，随后又按 "true" 落库
    data = {k: ("true" if v else "false") if isinstance(v, bool) else v
            for k, v in data.items()}

    # 敏感项变更仅限可信来源（整次请求拒绝，避免部分保存造成状态不一致）
    sensitive = sorted(k for k in _TRUSTED_ONLY_SETTINGS
                       if k in data and _is_sensitive_change(k, data[k]))
    if sensitive and not is_trusted_request():
        logger.warning("拒绝来自 %s 的敏感设置修改: %s", request.remote_addr, ", ".join(sensitive))
        return forbidden_untrusted("修改 " + "、".join(sensitive) + " ")

    # 自定义 API URL 校验：非法直接拒绝保存（白名单 keys 之外的 URL 类字段不受影响）
    for key in _URL_SETTINGS:
        if key in data:
            url_err = _validate_api_url(key, str(data[key] or "").strip())
            if url_err:
                return jsonify({"code": 1, "msg": url_err}), 400

    # 监听地址格式不对直接拒绝（MCP 端口留空表示关闭）
    bind_labels = {"web_port": ("Web 服务监听地址", "*:45600"), "mcp_port": ("MCP 端口", "*:45604")}
    for key, (label, example) in bind_labels.items():
        if key not in data:
            continue
        raw = str(data[key]).strip()
        if key == "mcp_port" and raw == "":
            continue
        try:
            parse_web_bind(raw)
        except ValueError:
            return jsonify({"code": 1, "msg": f"{label}格式不对：{raw}，应为 主机:端口，如 {example}"}), 400

    port_changed = False
    mcp_port_changed = False
    # API 服务端口只在程序启动时读取（不再提供手动启停），改了只提示重启
    api_port_changed = False
    warns = []
    for key, value in data.items():
        if key not in allowed:
            continue
        if key in _NUMERIC_SETTINGS:
            lo, hi = _NUMERIC_SETTINGS[key]
            try:
                n = int(str(value).strip())
            except (TypeError, ValueError):
                n = int(DEFAULT_SETTINGS[key])
                warns.append(f"{key} 已回退为默认值 {n}")
            if n < lo:
                n = lo
                warns.append(f"{key} 已钳制到下限 {lo}")
            elif n > hi:
                n = hi
                warns.append(f"{key} 已钳制到上限 {hi}")
            value = str(n)
        elif key in _LEVEL_SETTINGS and str(value) not in _VALID_LEVELS:
            # 非法档位重置为空（读取时回退旧全局 level）
            value = ""
            warns.append(f"{key} 档位值非法已重置")
        if key == "web_port" and str(value) != Setting.get("web_port", ""):
            port_changed = True
        if key == "mcp_port" and str(value) != Setting.get("mcp_port", ""):
            mcp_port_changed = True
        if key in ("ncm_api_port", "qq_api_port", "kugou_api_port") \
                and str(value) != Setting.get(key, ""):
            api_port_changed = True
        Setting.set(key, str(value))

    # 刷新调度
    tm = _get_task_manager()
    tm.refresh_schedule()
    msg = "设置已保存"
    if port_changed:
        msg += "（Web监听地址修改需重启服务生效）"
    if mcp_port_changed:
        msg += "；" + apply_mcp_port(current_app._get_current_object())
    if api_port_changed:
        msg += "（API服务端口修改需重启程序生效）"
    if warns:
        msg += "；" + "；".join(warns)
    return jsonify({"code": 0, "msg": msg})


@api_bp.route("/settings/access-token", methods=["PUT"])
def save_access_token():
    """设置/清除访问令牌（仅可信来源）

    请求体：{"token": "<新令牌>"}；空串表示关闭令牌校验。
    成功时给调用方写入新令牌的 cookie，避免设置后立即把自己锁在门外。
    令牌由环境变量 ACCESS_TOKEN 提供时不可在此修改。
    """
    if not is_trusted_request():
        return forbidden_untrusted("修改访问令牌")
    if token_from_env():
        return jsonify({"code": 1, "msg": "访问令牌由环境变量 ACCESS_TOKEN 提供，请修改环境变量后重启"}), 400
    token = str(_json_body().get("token") or "").strip()
    if token and len(token) < 8:
        return jsonify({"code": 1, "msg": "访问令牌至少 8 个字符"}), 400
    Setting.set(TOKEN_SETTING_KEY, token)
    msg = "访问令牌已设置" if token else "访问令牌已关闭"
    # MCP 端口开没开取决于有没有令牌，配了 MCP 端口就按新令牌重新开关
    if Setting.get("mcp_port", "").strip():
        msg += "；" + apply_mcp_port(current_app._get_current_object())
    resp = jsonify({"code": 0, "msg": msg})
    if token:
        set_token_cookie(resp, token)
    logger.info("访问令牌已%s（来源 %s）", "设置" if token else "关闭", request.remote_addr)
    return resp


# ======================================================================
# 内置 API 服务控制（ncm / qq / kugou 三平台同构，表驱动注册）
# ----------------------------------------------------------------------
#   GET  /api/<prefix>/status   服务状态（服务由程序启动时及用到时自动拉起，
#                               不提供手动启停接口）
# ======================================================================
# 路由前缀 → (bridge 模块, 服务中文名)。bridge 模块在请求时取 get_bridge()，
# 保证始终拿到 main() 按用户配置创建的单例
_BRIDGE_SERVICES = {
    "ncm": (bridge, "网易云API服务"),
    "qq": (qq_bridge, "QQ音乐API服务"),
    "kugou": (kugou_bridge, "酷狗音乐API服务"),
}


def _register_bridge_routes(prefix: str, bridge_mod, label: str) -> None:
    def status():
        return jsonify({"code": 0, "data": bridge_mod.get_bridge().status()})

    api_bp.add_url_rule(f"/{prefix}/status", f"{prefix}_status", status)


for _prefix, (_mod, _label) in _BRIDGE_SERVICES.items():
    _register_bridge_routes(_prefix, _mod, _label)


# ======================================================================
# 扫码登录
# ----------------------------------------------------------------------
# 返回 status（三平台统一酷狗语义）：0=二维码过期 1=等待扫码 2=已扫码待确认
# 3=用户拒绝授权（仅 QQ） 4=成功（含 cookie）
# ======================================================================
def _qr_call(platform: str, log_label: str, action: str, call, shape):
    """扫码接口公共骨架：建客户端 → 调用 → ok 判定 → 组装 data；异常转业务错误码

    Args:
        action: 失败文案前缀（"二维码生成" / "状态查询"）
        call: client -> 上游结果 dict
        shape: 上游结果 dict -> 响应 data
    """
    try:
        r = call(_create_client(platform=platform))
        if not r.get("ok"):
            return jsonify({"code": 1, "msg": r.get("msg", f"{action}失败")})
        return jsonify({"code": 0, "data": shape(r)})
    except Exception as e:
        logger.exception("%s扫码%s失败: %s", log_label, action, e)
        return jsonify({"code": 1, "msg": f"{action}失败: {e}"})


def _qr_check_shape(r: dict) -> dict:
    out = {"status": r.get("status", 0)}
    if r.get("cookie"):
        out["cookie"] = r["cookie"]
    return out


def _key_qr_shape(r: dict) -> dict:
    return {"key": r.get("key", ""), "qr_img": r.get("qr_img", "")}


def _register_key_qr_routes(prefix: str, platform: str, log_label: str) -> None:
    """key 型扫码（网易云 / 酷狗）：create 返回 key，check 以 {"key"} 轮询"""
    def create():
        return _qr_call(platform, log_label, "二维码生成",
                        lambda c: c.create_qr_login(), _key_qr_shape)

    def check():
        key = (_json_body().get("key") or "").strip()
        if not key:
            return jsonify({"code": 1, "msg": "缺少二维码 key"})
        return _qr_call(platform, log_label, "状态查询",
                        lambda c: c.check_qr_login(key), _qr_check_shape)

    api_bp.add_url_rule(f"/{prefix}/qr/create", f"{prefix}_qr_create", create, methods=["POST"])
    api_bp.add_url_rule(f"/{prefix}/qr/check", f"{prefix}_qr_check", check, methods=["POST"])


_register_key_qr_routes("ncm", "netease", "网易云")
_register_key_qr_routes("kugou", "kugou", "酷狗")


def _qq_login_type() -> str | None:
    """QQ 扫码登录方式（缺省 qq）；非法值返回 None"""
    login_type = (_json_body().get("login_type") or "qq").strip().lower()
    return login_type if login_type in ("qq", "wx") else None


@api_bp.route("/qq/qr/create", methods=["POST"])
def qq_qr_create():
    """生成QQ音乐扫码登录二维码（请求体：{"login_type": "qq" | "wx"}，缺省 qq）"""
    login_type = _qq_login_type()
    if login_type is None:
        return jsonify({"code": 1, "msg": "login_type 仅支持 qq / wx"})
    return _qr_call("qq", "QQ音乐", "二维码生成",
                    lambda c: c.create_qr_login(login_type),
                    lambda r: {"identifier": r.get("identifier", ""),
                               "login_type": r.get("login_type", login_type),
                               "qr_img": r.get("qr_img", "")})


@api_bp.route("/qq/qr/check", methods=["POST"])
def qq_qr_check():
    """轮询QQ音乐扫码登录状态（请求体：{"login_type": "qq" | "wx", "identifier": "..."}）"""
    identifier = (_json_body().get("identifier") or "").strip()
    if not identifier:
        return jsonify({"code": 1, "msg": "缺少二维码 identifier"})
    login_type = _qq_login_type()
    if login_type is None:
        return jsonify({"code": 1, "msg": "login_type 仅支持 qq / wx"})
    return _qr_call("qq", "QQ音乐", "状态查询",
                    lambda c: c.check_qr_login(login_type, identifier), _qr_check_shape)


# ======================================================================
# 账号管理（多账号）
# ======================================================================
@api_bp.route("/accounts")
def get_accounts():
    """获取所有账号列表（按平台+sort_order排序，含本月下载量）

    可选参数：platform=netease/qq/kugou，仅返回指定平台账号。
    """
    platform = request.args.get("platform", "").strip()
    if platform and platform in PLATFORMS:
        accounts = Account.query.filter_by(platform=platform).order_by(Account.sort_order, Account.id).all()
    else:
        accounts = Account.query.order_by(Account.platform, Account.sort_order, Account.id).all()
    counts = _monthly_counts(a.id for a in accounts)
    data = [acc.to_dict(monthly_downloaded=counts.get(acc.id, 0)) for acc in accounts]
    return jsonify({"code": 0, "data": data})


@api_bp.route("/accounts", methods=["POST"])
def add_account():
    """添加账号

    请求体：{"platform", "name", "cookie", "quota_limit"}
    platform: netease(网易云,默认) / qq(QQ音乐) / kugou(酷狗音乐)
    网易云/QQ/酷狗添加后自动测试登录，回填昵称/会员信息；其他平台暂不自动登录。
    """
    data = _json_body()
    # 统一 (x or "") 归一：JSON 传 null 时 .get 的默认值不生效，直接 .strip() 会 500
    platform = (data.get("platform") or "netease").strip() or "netease"
    if platform not in PLATFORMS:
        return jsonify({"code": 1, "msg": f"不支持的平台: {platform}，可选: {PLATFORM_NAMES}"})
    name = (data.get("name") or "").strip()
    cookie = (data.get("cookie") or "").strip()
    quota_limit = _safe_int(data.get("quota_limit", 0), 0, lo=0, hi=1000000)

    if not name:
        return jsonify({"code": 1, "msg": "请填写账号别名"})

    # Cookie 核心字段强校验：网易云 MUSIC_U / QQ uin / 酷狗 token
    if platform == "netease":
        if not cookie or "MUSIC_U" not in cookie:
            return jsonify({"code": 1, "msg": "Cookie 必须包含 MUSIC_U"})
    if platform == "qq":
        # 兼容网页 Cookie（uin/qqmusic_key）与新版服务端字段（musicid/musickey）
        if not cookie or ("uin" not in cookie and "musicid" not in cookie):
            return jsonify({"code": 1, "msg": "Cookie 必须包含 uin（或 musicid）"})
    if platform == "kugou":
        if not cookie or "token" not in cookie:
            return jsonify({"code": 1, "msg": "Cookie 必须包含 token（酷狗登录态核心字段）"})

    # 新账号的 sort_order = 当前平台内最大值 + 1
    max_order = db.session.query(db.func.max(Account.sort_order)).filter(
        Account.platform == platform
    ).scalar() or 0
    acc = Account(
        platform=platform,
        name=name,
        cookie=cookie,
        quota_limit=quota_limit,
        sort_order=max_order + 1,
        enabled=True,
        last_check_at=datetime.now() if platform in ("netease", "qq", "kugou") else None,
    )
    # 网易云/QQ/酷狗自动刷新账号信息
    refresh_hint = ""
    if platform in ("netease", "qq", "kugou"):
        refresh_hint = _refresh_account_info(acc, cookie=cookie)
    db.session.add(acc)
    db.session.commit()
    platform_name = PLATFORM_NAMES.get(platform, platform)
    extra = f" ({acc.nickname})" if acc.nickname else ""
    logger.info("添加账号: [%s] %s (nickname=%s, vip=%s, sort_order=%d)", platform_name, name, acc.nickname, acc.vip_type, acc.sort_order)
    msg = f"已添加: [{platform_name}] {name}" + extra
    if refresh_hint:
        msg += f"；{refresh_hint}"
    return jsonify({
        "code": 0,
        "data": acc.to_dict(monthly_downloaded=0),
        "msg": msg,
    })


@api_bp.route("/accounts/<int:aid>", methods=["PUT"])
def update_account(aid: int):
    """更新账号信息

    请求体：{"name","cookie","quota_limit","enabled"} 中任意字段
    platform 在添加后不可修改；cookie 非空时重新测试登录（仅网易云）。
    """
    acc = db.session.get(Account, aid)
    if not acc:
        return jsonify({"code": 1, "msg": "账号不存在"})

    data = _json_body()
    if "name" in data:
        # 拒绝空/None：Account.name 是 NOT NULL，None 会抛 IntegrityError 500
        new_name = (data.get("name") or "").strip()
        if not new_name:
            return jsonify({"code": 1, "msg": "账号别名不能为空"})
        acc.name = new_name
    if "quota_limit" in data:
        acc.quota_limit = _safe_int(data["quota_limit"], acc.quota_limit, lo=0, hi=1000000)
    if "enabled" in data:
        acc.enabled = bool(data["enabled"])
    if "cookie" in data and data["cookie"]:
        acc.cookie = data["cookie"]
        _refresh_account_info(acc)

    db.session.commit()
    return jsonify({
        "code": 0,
        "data": acc.to_dict(monthly_downloaded=_monthly_downloaded(acc.id)),
    })


@api_bp.route("/accounts/<int:aid>", methods=["DELETE"])
def delete_account(aid: int):
    """删除账号（已下载记录的 account_id 置 NULL，不删歌曲）"""
    acc = db.session.get(Account, aid)
    if not acc:
        return jsonify({"code": 1, "msg": "账号不存在"})
    name = acc.name
    # 解除歌曲和任务的关联。
    # 在途任务（pending/downloading/paused）刻意保留 account_id：worker 完成后
    # 会把 account_id 写回，此刻清空既丢失归属又会产生"已删除账号"的悬空引用；
    # 已完成/失败/跳过任务是终结态，解绑安全
    Song.query.filter_by(account_id=aid).update({"account_id": None})
    DownloadTask.query.filter(
        DownloadTask.account_id == aid,
        ~DownloadTask.status.in_(ACTIVE_TASK_STATUSES),
    ).update({"account_id": None}, synchronize_session=False)
    db.session.delete(acc)
    db.session.commit()
    logger.info("删除账号: %s (id=%s)", name, aid)
    return jsonify({"code": 0, "msg": f"已删除: {name}"})


@api_bp.route("/accounts/<int:aid>/move", methods=["POST"])
def move_account(aid: int):
    """调整账号使用顺序（与同平台相邻账号交换 sort_order）

    请求体：{"direction": "up"|"down"}
    """
    acc = db.session.get(Account, aid)
    if not acc:
        return jsonify({"code": 1, "msg": "账号不存在"})
    direction = _json_body().get("direction", "")
    if direction not in ("up", "down"):
        return jsonify({"code": 1, "msg": "direction 必须为 up 或 down"})

    # 按平台内 sort_order 升序拿到同平台账号
    all_acc = Account.query.filter_by(platform=acc.platform).order_by(Account.sort_order, Account.id).all()
    idx = next((i for i, a in enumerate(all_acc) if a.id == aid), -1)
    if idx < 0:
        return jsonify({"code": 1, "msg": "账号不存在"})

    if direction == "up":
        if idx == 0:
            return jsonify({"code": 1, "msg": "已是该平台第一个账号"})
        target = all_acc[idx - 1]
    else:
        if idx == len(all_acc) - 1:
            return jsonify({"code": 1, "msg": "已是该平台最后一个账号"})
        target = all_acc[idx + 1]

    # 交换 sort_order
    acc.sort_order, target.sort_order = target.sort_order, acc.sort_order
    db.session.commit()
    logger.info("账号顺序调整: [%s] %s <-> %s", acc.platform, acc.name, target.name)
    return jsonify({"code": 0, "msg": "顺序已更新"})


@api_bp.route("/accounts/import", methods=["POST"])
def import_accounts():
    """导入账号信息（JSON 格式）

    请求体：{"accounts":[{"platform","name","cookie","nickname","vip_type","vip_expire_at",
                         "quota_limit","sort_order","enabled"}, ...]}
    platform 缺省为 netease；旧版导出文件无 platform 字段时自动归为网易云。
    返回：{"code":0, "data":{"imported":N, "skipped":N, "total":N}, "msg":"..."}
    """
    data = _json_body()
    accounts = data.get("accounts") or []
    if not isinstance(accounts, list):
        return jsonify({"code": 1, "msg": "accounts 字段必须是数组"})

    imported = 0
    skipped = 0
    for a in accounts:
        # 元素类型守卫：list 内混入 str/数字时 a.get(...) 抛 AttributeError → 500
        if not isinstance(a, dict):
            skipped += 1
            continue
        name = (a.get("name") or "").strip()
        cookie = (a.get("cookie") or "").strip()
        if not name or not cookie:
            skipped += 1
            continue
        platform = (a.get("platform") or "netease").strip() or "netease"
        if platform not in PLATFORMS:
            platform = "netease"
        # 跳过同平台+同名已存在的账号（避免重复导入）
        if Account.query.filter_by(platform=platform, name=name).first():
            skipped += 1
            continue
        # enabled 归一：键存在值为 null 时 .get 默认值不生效（返回 None 写进
        # Boolean 列），显式把 None 视作默认 True
        enabled_raw = a.get("enabled")
        enabled = bool(True if enabled_raw is None else enabled_raw)
        acc = Account(
            platform=platform,
            name=name,
            cookie=cookie,
            nickname=(a.get("nickname") or ""),
            vip_type=_safe_int(a.get("vip_type", 0), 0, lo=0),
            quota_limit=_safe_int(a.get("quota_limit", 0), 0, lo=0, hi=1000000),
            sort_order=_safe_int(a.get("sort_order", 0), 0, lo=0),
            enabled=enabled,
        )
        # 解析会员到期时间
        expire_str = a.get("vip_expire_at")
        if expire_str:
            try:
                acc.vip_expire_at = datetime.strptime(expire_str, "%Y-%m-%d %H:%M:%S")
            except (ValueError, TypeError):
                pass
        db.session.add(acc)
        imported += 1
    db.session.commit()

    msg = f"共 {len(accounts)} 个：导入 {imported}，跳过(无 cookie/同名) {skipped}"
    logger.info("导入账号: %s", msg)
    return jsonify({
        "code": 0,
        "data": {"imported": imported, "skipped": skipped, "total": len(accounts)},
        "msg": msg,
    })


@api_bp.route("/accounts/export")
def export_accounts():
    """导出所有账号信息为 JSON 文件（含 cookie，敏感）

    仅限可信来源（本机回环 / 飞牛网关 / 有效访问令牌），见 webapp/access.py
    """
    if not is_trusted_request():
        logger.warning("拒绝来自 %s 的账号导出请求（非本机且无有效访问令牌）", request.remote_addr)
        return forbidden_untrusted("导出账号（含全部平台 Cookie）")
    accounts = Account.query.order_by(Account.platform, Account.sort_order, Account.id).all()
    payload = {
        "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "version": current_app.config.get("APP_VERSION", ""),
        "accounts": [
            {
                "platform": a.platform,
                "name": a.name,
                "cookie": a.cookie or "",
                "nickname": a.nickname or "",
                "vip_type": a.vip_type,
                "vip_expire_at": a.vip_expire_at.strftime("%Y-%m-%d %H:%M:%S") if a.vip_expire_at else None,
                "quota_limit": a.quota_limit,
                "sort_order": a.sort_order,
                "enabled": a.enabled,
            }
            for a in accounts
        ],
    }
    filename = f"accounts_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    body = _json.dumps(payload, ensure_ascii=False, indent=2)
    resp = Response(body, mimetype="application/json")
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    logger.info("导出账号信息: %d 个账号", len(accounts))
    return resp


@api_bp.route("/accounts/<int:aid>/test", methods=["POST"])
def test_account_login(aid: int):
    """测试指定账号的登录状态，并刷新会员信息

    netease / qq / kugou 平台支持登录测试；其他平台返回暂不支持。
    """
    acc = db.session.get(Account, aid)
    if not acc:
        return jsonify({"code": 1, "msg": "账号不存在"})

    if acc.platform not in PLATFORMS:
        return jsonify({
            "code": 1,
            "msg": f"该平台（{PLATFORM_NAMES.get(acc.platform, acc.platform)}）暂不支持登录测试",
        })

    try:
        client = _create_client(cookie=acc.cookie, platform=acc.platform)
        if acc.platform == "netease":
            info = client.get_account_info()
            ok = info.get("code") == 200
        else:
            # QQ 调 /user/get_vip_info，酷狗调 /user/detail
            info = client.get_user_info()
            ok = bool(info.get("ok"))
        if not ok:
            return jsonify({"code": 1, "msg": f"Cookie 无效: {info.get('msg', '未知错误')}"})
        # 刷新昵称/会员类型/到期时间
        hint = _refresh_account_info(acc)
        db.session.commit()
        msg = f"登录成功: {acc.nickname or '未知'} ({vip_text_for(acc.platform, acc.vip_type)})"
        if acc.platform == "kugou":
            # 实测 VIP 下载能力（高音质是否生效），帮用户确认登录凭证是否完整
            try:
                cap = client.test_download_capability()
                if cap.get("msg"):
                    msg += f"；下载实测: {cap['msg']}"
            except Exception as e:
                logger.warning("酷狗下载能力实测失败 (%s): %s", acc.name, e)
        if hint:
            msg += f"；{hint}"
        return jsonify({
            "code": 0,
            "msg": msg,
            "data": acc.to_dict(monthly_downloaded=_monthly_downloaded(acc.id)),
        })
    except ApiProgramError as e:
        # 接口程序问题：原因自带「接口程序连不上/返回异常」，与 Cookie 无效区分
        return jsonify({"code": 1, "msg": str(e)})
    except Exception as e:
        return jsonify({"code": 1,
                        "msg": f"连接{PLATFORM_NAMES.get(acc.platform, acc.platform)}API服务失败: {e}"})


@api_bp.route("/accounts/stats")
def accounts_stats():
    """所有账号的本月下载统计（总览页账号卡片用）"""
    accounts = Account.query.filter_by(enabled=True).order_by(Account.platform, Account.sort_order, Account.id).all()
    counts = _monthly_counts(a.id for a in accounts)
    data = []
    for acc in accounts:
        downloaded = counts.get(acc.id, 0)
        data.append({
            "id": acc.id,
            "platform": acc.platform,
            "platform_name": PLATFORM_NAMES.get(acc.platform, acc.platform),
            "name": acc.name,
            "nickname": acc.nickname,
            "vip_type": acc.vip_type,
            "vip_text": vip_text_for(acc.platform, acc.vip_type),
            "vip_expire_at": acc.vip_expire_at.strftime("%Y-%m-%d %H:%M:%S") if acc.vip_expire_at else None,
            "monthly_downloaded": downloaded,
            "quota_limit": acc.quota_limit,
            "unlimited": acc.quota_limit == 0,
        })
    return jsonify({"code": 0, "data": data})


# ======================================================================
# 发现接口（排行榜 / 热门歌单 / 分类）
# ======================================================================
@api_bp.route("/discover/toplists")
def discover_toplists():
    """获取官方排行榜列表"""
    try:
        client = _get_client(_req_platform())
        lists = client.get_toplists()
        return jsonify({"code": 0, "data": lists})
    except Exception as e:
        logger.exception("获取排行榜失败: %s", e)
        return jsonify({"code": 1, "msg": str(e)})


@api_bp.route("/discover/playlists")
def discover_playlists():
    """获取热门/分类歌单（支持分页）

    参数：
        cat: 分类名（默认"全部"）
        limit: 每页数量（默认 20）
        order: hot / new
        page: 页码（从 1 开始，默认 1）
    返回：
        {data: [...], total, page, limit, pages}
    """
    cat = request.args.get("cat", "全部")
    limit = _safe_int(request.args.get("limit", 20), 20, lo=1, hi=100)
    order = request.args.get("order", "hot")
    page = _safe_int(request.args.get("page", 1), 1, lo=1, hi=10000)
    offset = (page - 1) * limit
    try:
        client = _get_client(_req_platform())
        playlists, total = client.get_hot_playlists(cat=cat, limit=limit, order=order, offset=offset)
        pages = (total + limit - 1) // limit if limit > 0 else 0
        return jsonify({
            "code": 0,
            "data": playlists,
            "total": total,
            "page": page,
            "limit": limit,
            "pages": pages,
        })
    except Exception as e:
        logger.exception("获取热门歌单失败: %s", e)
        return jsonify({"code": 1, "msg": str(e)})


@api_bp.route("/discover/categories")
def discover_categories():
    """获取所有歌单分类"""
    try:
        client = _get_client(_req_platform())
        cats = client.get_playlist_categories()
        # 只返回分类名列表，前端用
        names = [c["name"] for c in cats if c.get("name")]
        return jsonify({"code": 0, "data": names})
    except Exception as e:
        logger.exception("获取歌单分类失败: %s", e)
        # 回退到常用分类
        fallback = ["全部", "华语", "流行", "摇滚", "民谣", "电子", "说唱", "轻音乐", "爵士", "乡村", "古典"]
        return jsonify({"code": 0, "data": fallback})


def _song_flags(ids: list[str], platform: str) -> dict:
    """查本地库得出一批歌曲的已下载/在途/失败标记（搜索结果与行状态刷新共用）

    Returns:
        downloaded_ids        success 歌曲列表
        active_ids            在途任务（pending/downloading/paused）歌曲列表
        paused_ids            在途任务里已暂停的歌曲列表（active_ids 的子集）
        failed                {song_id: 失败原因}（仅 failed 记录；在途优先，不算失败）
        downloaded_qualities  {song_id: 档位}（空档位不入映射，前端省略展示）
    """
    if not ids:
        return {"downloaded_ids": [], "active_ids": [], "paused_ids": [], "failed": {},
                "downloaded_qualities": {}}
    with db.session.no_autoflush:
        rows = db.session.query(Song.id, Song.quality).filter(
            Song.id.in_(ids), Song.platform == platform, Song.status == "success"
        ).all()
        active_rows = db.session.query(DownloadTask.song_id, DownloadTask.status).filter(
            DownloadTask.song_id.in_(ids),
            DownloadTask.platform == platform,
            DownloadTask.status.in_(ACTIVE_TASK_STATUSES),
        ).all()
        active_ids = [r[0] for r in active_rows]
        active = set(active_ids)
        failed_rows = db.session.query(Song.id, Song.error_msg).filter(
            Song.id.in_(ids), Song.platform == platform, Song.status == "failed"
        ).all()
    return {
        "downloaded_ids": [r[0] for r in rows],
        "active_ids": active_ids,
        "paused_ids": [r[0] for r in active_rows if r[1] == "paused"],
        "failed": {r[0]: (r[1] or "") for r in failed_rows if r[0] not in active},
        "downloaded_qualities": {r[0]: r[1] for r in rows if r[1]},
    }


@api_bp.route("/discover/search", methods=["POST"])
def discover_search():
    """搜索歌曲或专辑（展示用，不下载，不应用排除过滤）

    请求体：{"keyword":"周杰伦", "type":"song|artist|album", "limit":50, "offset":0}
        - type=song/artist: 搜索单曲（type=1）
        - type=album: 搜索专辑（type=10）

    返回歌曲模式：
        {"code":0, "data":{"items":[{"id","name","artists","album","fee","downloaded"}],
                            "total":N, "page":P, "pages":P, "type":"song"}}
    返回专辑模式：
        {"code":0, "data":{"items":[{"id","name","artist","size","publish_time"}],
                            "total":N, "page":P, "pages":P, "type":"album"}}
    """
    data = _json_body()
    keyword = (data.get("keyword") or "").strip()
    platform = _req_platform()
    search_type = (data.get("type") or "song").strip()
    if search_type not in ("song", "artist", "album"):
        search_type = "song"
    limit = _safe_int(data.get("limit", 50), 50, lo=1, hi=100)
    offset = _safe_int(data.get("offset", 0), 0, lo=0)
    page = offset // limit + 1 if limit > 0 else 1
    if not keyword:
        return jsonify({"code": 1, "msg": "请输入搜索关键词"})

    try:
        client = _get_client(platform)
        if search_type == "album":
            res = client.search_albums(keyword, limit=limit, offset=offset)
            items = res.get("items") or []
            total = res.get("total", 0)
            pages = (total + limit - 1) // limit if limit > 0 else 0
            return jsonify({
                "code": 0,
                "data": {
                    "items": items,
                    "total": total,
                    "page": page,
                    "pages": pages,
                    "type": "album",
                },
            })
        else:
            res = client.search_songs(keyword, limit=limit, offset=offset)
            items = res.get("items") or []
            total = res.get("total", 0)
            pages = (total + limit - 1) // limit if limit > 0 else 0
    except Exception as e:
        logger.exception("搜索失败: %s", e)
        return jsonify({"code": 1, "msg": str(e)})

    # 标记已下载/进行中/失败（仅歌曲模式需要）
    result_items, downloaded_qualities = _mark_song_items(items, platform)
    return jsonify({
        "code": 0,
        "data": {
            "items": result_items,
            "total": total,
            "page": page,
            "pages": pages,
            "type": "song",
            # 新增字段（TASK-04b）：已下载歌曲音质映射，原字段不动向后兼容
            "downloaded_qualities": downloaded_qualities,
        },
    })


def _mark_song_items(items: list[dict], platform: str) -> tuple[list[dict], dict]:
    """给一批歌曲行打上已下载/失败标记（搜索结果与歌单详情共用）

    song_id 统一 str + platform 维度查询。
    Returns:
        (带 downloaded/queued/paused/failed/fail_msg 字段的新行列表, downloaded_qualities)
        downloaded 只表示下过（success）；在下载队列里的看 queued（排队或下载中）
        和 paused（已暂停）。页面不用再拿全部任务比对就能显示排队中/已暂停
    """
    flags = _song_flags([str(t["id"]) for t in items if t.get("id")], platform)
    success_ids = set(flags["downloaded_ids"])
    paused_ids = set(flags["paused_ids"])
    queued_ids = set(flags["active_ids"]) - paused_ids
    failed_map = flags["failed"]

    result_items = []
    for t in items:
        t2 = dict(t)
        # 统一 str 化后比较：网易云 search_songs 返回 int id，不 str 化会恒 False
        sid_str = str(t.get("id"))
        t2["downloaded"] = sid_str in success_ids
        t2["queued"] = sid_str in queued_ids
        t2["paused"] = sid_str in paused_ids
        t2["failed"] = sid_str in failed_map
        t2["fail_msg"] = failed_map.get(sid_str, "")
        result_items.append(t2)
    return result_items, flags["downloaded_qualities"]


# 歌单详情一次最多展示的歌曲数（与 /discover/song-flags 的 ids 上限一致，
# 行状态刷新能覆盖整张列表）
_PLAYLIST_DETAIL_LIMIT = 200


@api_bp.route("/discover/playlist-detail")
def discover_playlist_detail():
    """榜单/热门歌单详情：歌曲列表 + 已下载标记（展示用，不下载、不关注）

    参数：platform, id（榜单 ID 或歌单 ID，三平台 get_playlist_detail 都按 ID 自动分流）
    返回 data：
        name, track_count（歌单实际总数，可能大于返回条数）,
        items[{id,name,artists,album?,fee?,downloaded,failed,fail_msg}],
        downloaded_qualities
    """
    platform = _req_platform()
    # 1. 校验 ID（三平台的歌单/榜单 ID 都是数字）
    try:
        pid = int(request.args.get("id", ""))
    except ValueError:
        return jsonify({"code": 1, "msg": "歌单 ID 不正确"}), 400

    # 2. 取歌曲列表
    try:
        client = _get_client(platform)
        detail = client.get_playlist_detail(pid, limit=_PLAYLIST_DETAIL_LIMIT)
    except Exception as e:
        logger.exception("获取歌单详情失败: %s", e)
        return jsonify({"code": 1, "msg": str(e)})
    if not detail:
        return jsonify({"code": 1, "msg": "没有取到这个歌单的歌曲列表"})

    # 3. 打已下载标记
    tracks = detail["tracks"][:_PLAYLIST_DETAIL_LIMIT]
    items, downloaded_qualities = _mark_song_items(tracks, platform)
    return jsonify({
        "code": 0,
        "data": {
            "name": detail["name"],
            "track_count": detail["track_count"],
            "items": items,
            "downloaded_qualities": downloaded_qualities,
        },
    })


@api_bp.route("/discover/song-flags", methods=["POST"])
def discover_song_flags():
    """批量刷新歌曲的已下载/进行中/失败标记（仅查本地库，不触发平台搜索）

    发现页在队列活跃→空闲跃迁时调用（app.js 广播 md:queue-idle）：
    已入队歌曲的行状态由此落到终态，无需重新搜索平台接口。

    请求体：{"platform":"qq", "ids":["001xxx", ...]}（ids 上限 200）
    返回 data：
        downloaded_ids   success 歌曲列表
        active_ids       在途任务（pending/downloading/paused）歌曲列表
        paused_ids       其中已暂停的歌曲列表
        failed           {song_id: 失败原因}（仅 failed 记录）
        downloaded_qualities  {song_id: 档位}（确认框文案用）
    """
    data = _json_body()
    platform = _req_platform()
    ids_raw = data.get("ids")
    ids = []
    if isinstance(ids_raw, list):
        ids = [str(i) for i in ids_raw if str(i).strip()][:200]
    return jsonify({"code": 0, "data": _song_flags(ids, platform)})


@api_bp.route("/discover/search-download", methods=["POST"])
def discover_search_download():
    """搜索并批量下载当前页歌曲（应用搜索场景的排除过滤）

    请求体：{"keyword":"周杰伦", "limit":50, "offset":0}
    返回：{"code":0, "data":{"enqueued","excluded","skipped","total"}, "msg":"..."}
    """
    data = _json_body()
    keyword = (data.get("keyword") or "").strip()
    limit = _safe_int(data.get("limit", 50), 50, lo=1, hi=100)
    offset = _safe_int(data.get("offset", 0), 0, lo=0)
    if not keyword:
        return jsonify({"code": 1, "msg": "请输入搜索关键词"})

    tm = _get_task_manager()
    try:
        result = tm.search_and_download(keyword, limit=limit, offset=offset, platform=_req_platform())
    except ValueError as e:
        return jsonify({"code": 1, "msg": str(e)})
    msg = (f"共 {result['total']} 首：入队 {result['enqueued']}，排除 {result['excluded']}，"
           f"跳过(已下载/进行中/曾失败) {result['skipped']}")
    return jsonify({"code": 0, "data": result, "msg": msg})


@api_bp.route("/discover/album-download", methods=["POST"])
def discover_album_download():
    """下载专辑内全部歌曲（应用搜索场景的排除过滤）

    请求体：{"album_id":"123" 或 "0041WVfh2vtlJE", "album_name":"范特西", "platform":...}
    album_id 字符串透传：netease 为数字 ID，QQ 为 albummid（非数字字符串）
    返回：{"code":0, "data":{"enqueued","excluded","skipped","total"}, "msg":"..."}
    """
    data = _json_body()
    album_id = (data.get("album_id") or "").strip() or None
    album_name = (data.get("album_name") or "").strip()
    if not album_id:
        return jsonify({"code": 1, "msg": "缺少 album_id"})

    tm = _get_task_manager()
    try:
        result = tm.download_album(album_id, album_name, platform=_req_platform())
    except ValueError as e:
        return jsonify({"code": 1, "msg": str(e)})
    msg = (f"专辑共 {result['total']} 首：入队 {result['enqueued']}，排除 {result['excluded']}，"
           f"跳过(已下载/进行中/曾失败) {result['skipped']}")
    return jsonify({"code": 0, "data": result, "msg": msg})


@api_bp.route("/discover/download-song", methods=["POST"])
def discover_download_song():
    """下载单首歌曲（用户主动选择，不应用排除过滤）

    请求体：{"song_id":"123" 或 "003rJSwm3TechU", "name":"...", "artists":"...",
            "fee":0, "platform":..., "force":false}
    song_id 字符串透传：netease 为数字 ID，QQ 为 songmid（非数字字符串）
    force=true 时已下载成功的歌曲仍重新入队（前端二次确认后使用），
    正在下载中的任务仍会被拦截
    name 不传时按 song_id 查歌名歌手（MCP 只给平台和 ID 时）
    返回 data：{"task_id": 任务 pk}，用 GET /api/tasks/<pk> 查进度和结果；
    已在队列里时 code=1，data 里是那个任务的 task_id
    """
    data = _json_body()
    song_id = data.get("song_id")
    song_id = str(song_id).strip() if song_id is not None else ""
    name = (data.get("name") or "").strip()
    artists = (data.get("artists") or "").strip()
    fee = _safe_int(data.get("fee", 0), 0, lo=0, hi=100)
    force = data.get("force") in (True, "true", 1, "1")
    if not song_id:
        return jsonify({"code": 1, "msg": "缺少 song_id"})
    platform = _req_platform()
    # 没给歌名：查一次（QQ、酷狗下载时不再查歌名，空歌名会被判失败）
    if not name:
        try:
            name, artists, _ = _song_title_artist(platform, song_id)
        except LinkError as e:
            return jsonify({"code": 1, "msg": str(e)})

    tm = _get_task_manager()
    task_id = tm.download_single_song(song_id, name, artists, fee, platform=platform, force=force)
    if task_id is not None:
        return jsonify({"code": 0, "data": {"task_id": task_id}, "msg": f"已加入下载队列: {name}"})
    # 没入队：正在下载就给出那个任务号（force 时只可能是这种）
    active_pk = tm.active_task_pk(song_id, platform)
    if active_pk is not None:
        return jsonify({"code": 1, "data": {"task_id": active_pk},
                        "msg": f"「{name}」已在下载队列里"})
    # 否则就是已经下过
    return jsonify({"code": 1, "msg": f"「{name}」已经下载过；要重新下载，请带上 force=true"})


# ======================================================================
# 音质升级（UPG-02/03）
# ======================================================================
@api_bp.route("/upgrade/candidates")
def upgrade_candidates():
    """可升级歌曲清单（候选规则见 task_manager.find_upgrade_candidates）

    query：platform、offset（默认 0）、limit（默认 200，上限 500）
    响应 data：
        target_level   当前平台音质设置（候选判定基准）
        total / items  候选总数与本页条目；item.spec 为本地文件索引中的实际
                       规格（未扫描入索引为 null，仅作参考，不参与判定）
        recent         近 cooldown_days 天升级任务结果计数
                       {done, skipped, failed, active}
        cooldown_days / batch_limit  前端提示用常量
    """
    platform = _req_platform()
    offset = _safe_int(request.args.get("offset"), 0, lo=0)
    limit = _safe_int(request.args.get("limit"), 200, lo=1, hi=500)
    target, cands = find_upgrade_candidates(platform)
    page = cands[offset:offset + limit]

    paths = [s.file_path for s in page if s.file_path]
    specs = {}
    if paths:
        for f in LocalAudioFile.query.filter(LocalAudioFile.path.in_(paths),
                                             LocalAudioFile.status == "active"):
            specs[f.path] = {
                "ext": f.ext,
                "lossless": bool(f.lossless),
                "bitrate_kbps": f.bitrate_kbps,
                "sample_rate": f.sample_rate,
                "bits_per_sample": f.bits_per_sample,
            }
    items = [{
        "song_id": s.id,
        "platform": s.platform,
        "name": s.name,
        "artists": s.artists,
        "album": s.album,
        "quality": s.quality,
        "file_path": s.file_path,
        "file_size": s.file_size,
        "downloaded_at": s.downloaded_at.strftime("%Y-%m-%d %H:%M:%S") if s.downloaded_at else None,
        "spec": specs.get(s.file_path),
    } for s in page]

    since = datetime.now() - timedelta(days=UPGRADE_COOLDOWN_DAYS)
    rows = db.session.query(DownloadTask.status, func.count()).filter(
        DownloadTask.platform == platform,
        DownloadTask.kind == "upgrade",
        DownloadTask.updated_at >= since,
    ).group_by(DownloadTask.status).all()
    recent = {"done": 0, "skipped": 0, "failed": 0, "active": 0}
    for status, n in rows:
        key = "active" if status in ACTIVE_TASK_STATUSES else status
        if key in recent:
            recent[key] += n

    return jsonify({"code": 0, "data": {
        "platform": platform,
        "target_level": target,
        "total": len(cands),
        "items": items,
        "recent": recent,
        "cooldown_days": UPGRADE_COOLDOWN_DAYS,
        "batch_limit": UPGRADE_BATCH_LIMIT,
    }})


@api_bp.route("/upgrade/enqueue", methods=["POST"])
def upgrade_enqueue():
    """批量提交音质升级任务

    请求体：{"platform": "netease", "song_ids": ["123", ...]}
    单次上限 UPGRADE_BATCH_LIMIT 首；入队前逐首复核候选规则，不满足的计入
    skipped。账号额度、小时限额与账号调度沿用普通下载，不另开通道。
    """
    data = _json_body()
    song_ids = data.get("song_ids")
    if not isinstance(song_ids, list) or not song_ids:
        return jsonify({"code": 1, "msg": "缺少 song_ids 列表"})
    ids = [str(i).strip() for i in song_ids if str(i).strip()]
    if len(set(ids)) > UPGRADE_BATCH_LIMIT:
        return jsonify({"code": 1, "msg": f"单次最多升级 {UPGRADE_BATCH_LIMIT} 首"})
    result = _get_task_manager().enqueue_upgrades(ids, platform=_req_platform())
    msg = f"已加入 {result['queued']} 首升级任务"
    if result["skipped"]:
        msg += f"，{result['skipped']} 首已不满足升级条件"
    return jsonify({"code": 0, "msg": msg, "data": result})


# ======================================================================
# 音乐整理（重复文件扫描 / 回收站清理）
# ----------------------------------------------------------------------
# 用户手动触发的独立功能，不与下载流程联动：scan 只读文件，clean 按白名单
# 移入回收站（或设置开启后直接删除），并按需把 Song.file_path 联动重指。
# ======================================================================
def _organize_validate_path(raw: str, out_dir: Path) -> tuple[Path | None, str]:
    """校验整理清理涉及的路径（白名单思路与 _delete_song_file 同款，此处
    覆盖「删除」与「repair 保留」两侧）：
    resolve 后必须位于下载目录内、不得位于回收站 .trash 内、必须是存在的文件。

    Returns:
        (解析后的绝对路径, 失败原因)。通过时原因返回空串。
    """
    raw = (raw or "").strip()
    if not raw:
        return None, "空路径"
    try:
        path = Path(raw).resolve()
    except (OSError, ValueError) as e:
        return None, f"无效路径（{e}）"
    if not path.is_relative_to(out_dir):
        return None, "路径不在下载目录内"
    try:
        rel_parts = path.relative_to(out_dir).parts
    except ValueError:
        return None, "路径不在下载目录内"
    if ".trash" in rel_parts:
        return None, "路径位于回收站 .trash 内"
    if not path.exists():
        return None, "文件不存在"
    if not path.is_file():
        return None, "不是文件"
    return path, ""


def _move_to_trash(path: Path, out_dir: Path) -> Path:
    """把文件移入下载目录下的 .trash 回收站（目录自动创建）

    同名冲突时在扩展名前追加时间戳后缀 `_YYYYmmddHHMMSS`；同一秒仍冲突
    （极端场景）再追加 `_N` 序号，保证回收站既有文件不被覆盖。

    Returns:
        移动后的实际落点路径
    """
    trash_dir = out_dir / ".trash"
    trash_dir.mkdir(parents=True, exist_ok=True)
    target = trash_dir / path.name
    if target.exists():
        ts = datetime.now().strftime("%Y%m%d%H%M%S")
        target = trash_dir / f"{path.stem}_{ts}{path.suffix}"
        n = 1
        while target.exists():
            target = trash_dir / f"{path.stem}_{ts}_{n}{path.suffix}"
            n += 1
    shutil.move(str(path), str(target))
    return target


# ======================================================================
# 音乐整理（后台扫描任务 / 本地文件索引 / 重复分组）
# ----------------------------------------------------------------------
# ORG-01：scan 由同步执行改为后台任务（OrganizerManager 单 worker 串行），
# 本端点只入队并立即返回 job_id；进度经 /organize/jobs/<id> 轮询，
# 结果经 /organize/duplicates 读取。
# ORG-03：clean 同步清理实现移入 OrganizerManager（逐文件计划落
# organizer_clean_items，执行重验 + 回收站/直删 + Song 关联修复），本端点
# 同样只入队返回 job_id。_organize_validate_path / _move_to_trash 保留在
# 本文件（单一实现点，manager 执行期惰性导入）。
# ======================================================================
_ORGANIZE_FILE_STATUSES = ("active", "missing", "trashed", "cleaned")


def _organize_row_item(row, out_dir: Path) -> dict:
    """LocalAudioFile 行 → 整理接口 item 字段（files 与 duplicates 共用）"""
    p = Path(row.path)
    try:
        rel = p.relative_to(out_dir).as_posix()
    except ValueError:
        rel = p.as_posix()
    return {
        "id": row.id,
        "path": row.path,
        "rel": rel,
        "filename": p.name,
        "ext": row.ext,
        "size": row.size,
        "mtime": row.mtime,
        "status": row.status,
        "lossless": bool(row.lossless),
        "duration_ms": row.duration_ms,
        "bitrate_kbps": row.bitrate_kbps,
        "sample_rate": row.sample_rate,
        "channels": row.channels,
        "bits_per_sample": row.bits_per_sample,
        "title": row.title,
        "artist": row.artist,
        "album": row.album,
        "song_id": row.song_id,
        "platform": row.platform,
    }


def _organize_job_dict(job) -> dict:
    """OrganizerJob 行 → 前端 dict（时间格式与 DownloadTask.to_dict 一致）"""
    try:
        result = _json.loads(job.result) if job.result else None
    except (TypeError, ValueError):
        result = None                            # 脏数据原样置 None，不让接口 500
    return {
        "id": job.id,
        "job_type": job.job_type,
        "status": job.status,
        "progress": job.progress,
        "processed": job.processed,
        "total": job.total,
        "error_msg": job.error_msg,
        "result": result,
        "created_at": job.created_at.strftime("%Y-%m-%d %H:%M:%S") if job.created_at else None,
        "started_at": job.started_at.strftime("%Y-%m-%d %H:%M:%S") if job.started_at else None,
        "finished_at": job.finished_at.strftime("%Y-%m-%d %H:%M:%S") if job.finished_at else None,
    }


@api_bp.route("/organize/scan", methods=["POST"])
def organize_scan():
    """触发后台扫描任务（立即返回不等待执行）

    响应 data：{"job_id": int, "status": "pending"}
    重复提交（已有 pending/running 整理任务）与下载目录不存在均返回 code:1。
    """
    if current_app.config.get("ORGANIZER_MANAGER") is None:
        return jsonify({"code": 1, "msg": "整理服务未初始化"})
    try:
        job = current_app.config["ORGANIZER_MANAGER"].submit_scan()
    except OrganizerBusyError as e:
        return jsonify({"code": 1, "msg": str(e)})
    except ValueError as e:
        return jsonify({"code": 1, "msg": str(e)})
    return jsonify({"code": 0, "data": {"job_id": job.id, "status": job.status}})


@api_bp.route("/organize/jobs/<int:job_id>")
def organize_job_detail(job_id: int):
    """查询整理任务详情（进度 / result JSON 摘要）

    clean 任务额外内联 items（逐文件计划与结果，≤1000 条）：
    [{path, keep_path, status, error_msg, trash_dest, finished_at}]
    """
    job = db.session.get(OrganizerJob, job_id)
    if job is None:
        return jsonify({"code": 1, "msg": "任务不存在"})
    job_data = _organize_job_dict(job)
    if job.job_type == "clean":
        items = OrganizerCleanItem.query.filter_by(job_id=job.id)\
            .order_by(OrganizerCleanItem.id).all()
        job_data["items"] = [
            {
                "path": i.path,
                "keep_path": i.keep_path,
                "status": i.status,
                "error_msg": i.error_msg,
                "trash_dest": i.trash_dest,
                "finished_at": i.finished_at.strftime("%Y-%m-%d %H:%M:%S") if i.finished_at else None,
            }
            for i in items
        ]
    return jsonify({"code": 0, "data": {"job": job_data}})


@api_bp.route("/organize/state")
def organize_state():
    """整理总览：活跃任务 / 最近一次扫描与清理（任意终态）/ 索引统计"""
    active = OrganizerJob.query.filter(
        OrganizerJob.status.in_(ORGANIZER_JOB_ACTIVE_STATUSES),
    ).order_by(OrganizerJob.id.desc()).first()
    last_scan = OrganizerJob.query.filter(
        OrganizerJob.job_type == "scan",
        OrganizerJob.status.notin_(ORGANIZER_JOB_ACTIVE_STATUSES),
    ).order_by(OrganizerJob.id.desc()).first()
    last_clean = OrganizerJob.query.filter(
        OrganizerJob.job_type == "clean",
        OrganizerJob.status.notin_(ORGANIZER_JOB_ACTIVE_STATUSES),
    ).order_by(OrganizerJob.id.desc()).first()
    return jsonify({
        "code": 0,
        "data": {
            "active_job": _organize_job_dict(active) if active else None,
            "last_scan": _organize_job_dict(last_scan) if last_scan else None,
            "last_clean": _organize_job_dict(last_clean) if last_clean else None,
            "index": {
                "total": LocalAudioFile.query.count(),
                "active": LocalAudioFile.query.filter_by(status="active").count(),
                "missing": LocalAudioFile.query.filter_by(status="missing").count(),
            },
        },
    })


@api_bp.route("/organize/files")
def organize_files():
    """本地音频文件索引分页列表

    query：status（默认 active，all=不过滤）、offset（默认 0）、limit（默认 200，上限 500）
    """
    out_dir = _resolve_output_dir()
    status = (request.args.get("status") or "active").strip().lower()
    offset = _safe_int(request.args.get("offset"), 0, lo=0)
    limit = _safe_int(request.args.get("limit"), 200, lo=1, hi=500)

    query = LocalAudioFile.query
    if status != "all":
        query = query.filter(LocalAudioFile.status == status)
    total = query.count()
    rows = query.order_by(LocalAudioFile.path).offset(offset).limit(limit).all()
    return jsonify({
        "code": 0,
        "data": {
            "total": total,
            "items": [_organize_row_item(r, out_dir) for r in rows],
        },
    })


def _organize_downloads_index() -> tuple[dict[str, int], dict[str, DownloadTask]]:
    """下载历史索引（只读任务表，ORG-02）：resolve 后路径 → (命中任务数, 最新任务)

    最新判定与 api 内既有"最新快照"规则一致（updated_at → created_at → pk
    降序）；resolve 失败（OSError/ValueError）的行跳过。
    """
    counts: dict[str, int] = {}
    latest: dict[str, DownloadTask] = {}
    tasks = DownloadTask.query.filter(
        DownloadTask.file_path != "",
        DownloadTask.status == "done",
    ).order_by(DownloadTask.updated_at.desc(), DownloadTask.created_at.desc(),
               DownloadTask.pk.desc()).all()
    for t in tasks:
        try:
            key = str(Path(t.file_path).resolve())
        except (OSError, ValueError):
            continue
        counts[key] = counts.get(key, 0) + 1
        latest.setdefault(key, t)               # 排序后先遇到的是最新任务
    return counts, latest


def _organize_downloads_item(path: str, counts: dict[str, int],
                             latest: dict[str, DownloadTask]) -> dict:
    """单文件下载历史摘要：{"count": 命中任务数, "latest": 最新任务或 None}

    created_at 序列化格式与 /api/tasks（DownloadTask.to_dict）一致。
    """
    try:
        key = str(Path(path).resolve())
    except (OSError, ValueError):
        return {"count": 0, "latest": None}
    t = latest.get(key)
    return {
        "count": counts.get(key, 0),
        "latest": {
            "task_id": t.pk,
            "song_name": t.song_name,
            "quality": t.quality,
            "created_at": t.created_at.strftime("%Y-%m-%d %H:%M:%S") if t.created_at else None,
        } if t is not None else None,
    }


@api_bp.route("/organize/duplicates")
def organize_duplicates():
    """重复文件分组（基于索引中的 active 行）

    与扫描共用 group_duplicates（ORG-02 语义）：确定身份组按
    (platform, song_id)，仅有裸 song_id 的进 same_id_candidate 候选组，
    identical 按字节级；SHA1 经 content_hash 惰性缓存（命中不读盘，新算
    结果回写行）。组排序沿用 group_duplicates 现状（items 数降序 → 组内
    最大 size 降序）。每组携带 platform/song_id/reason；每个 item 附
    downloads（该路径命中的下载历史计数与最新任务摘要，只读任务表）。
    """
    out_dir = _resolve_output_dir()
    rows = LocalAudioFile.query.filter_by(status="active").all()
    entries = [
        FileEntry(
            path=Path(r.path), size=r.size, mtime=r.mtime, ext=r.ext,
            song_id=r.song_id, platform=r.platform, title=r.title,
            artist=r.artist, album=r.album,
            duration_ms=r.duration_ms, bitrate_kbps=r.bitrate_kbps,
            sample_rate=r.sample_rate, channels=r.channels,
            bits_per_sample=r.bits_per_sample, lossless=r.lossless,
        )
        for r in rows
    ]
    hash_cache = {r.path: r.content_hash for r in rows if r.content_hash}
    groups = group_duplicates(entries, hash_cache=hash_cache)
    # 新算出的哈希回写索引行，下次分组免读盘
    rows_by_path = {r.path: r for r in rows}
    hash_dirty = False
    for p, digest in hash_cache.items():
        row = rows_by_path.get(p)
        if row is not None and row.content_hash != digest:
            row.content_hash = digest
            hash_dirty = True
    if hash_dirty:
        db.session.commit()

    dl_counts, dl_latest = _organize_downloads_index()
    items_by_path = {}
    for r in rows:
        item = _organize_row_item(r, out_dir)
        item["downloads"] = _organize_downloads_item(r.path, dl_counts, dl_latest)
        items_by_path[r.path] = item
    data_groups = [
        {
            "group_type": g.group_type,
            "platform": g.platform,
            "song_id": g.song_id,
            "recommended": g.recommended,
            "reason": g.reason,
            "items": [items_by_path[str(e.path)] for e in g.items],
        }
        for g in groups
    ]
    return jsonify({"code": 0, "data": {"groups": data_groups}})


@api_bp.route("/organize/clean", methods=["POST"])
def organize_clean():
    """清理选中的重复音乐文件（ORG-03 后台任务化）

    请求体：{"delete_paths": [...], "repair": {"<被删路径>": "<保留路径>"}}
    只入队立即返回 job_id；逐文件重验、移入回收站
    与 Song 关联修复由 OrganizerManager._execute_clean 执行，逐文件结果经
    /organize/jobs/<id> 的 items 读取，repair/clear 摘要在 job.result。
    """
    manager = current_app.config.get("ORGANIZER_MANAGER")
    if manager is None:
        return jsonify({"code": 1, "msg": "整理服务未初始化"})
    data = _json_body()
    try:
        job = manager.submit_clean(
            data.get("delete_paths"), data.get("repair"))
    except OrganizerBusyError as e:
        return jsonify({"code": 1, "msg": str(e)})
    except ValueError as e:
        return jsonify({"code": 1, "msg": str(e)})
    return jsonify({"code": 0, "data": {"job_id": job.id, "status": job.status}})


# ======================================================================
# 音乐库（歌手 → 专辑 → 歌曲）
# ----------------------------------------------------------------------
# 按文件夹分组，不按标签分组：标签里的合唱写法（"周杰伦/林迈可"）会把同一
# 张专辑拆成好几个歌手，而文件夹就是下载时按专辑歌手建的。
# 相对下载目录恰好三段（歌手/专辑/歌曲）的文件进目录树，其余算「未归位」。
# ======================================================================
def _library_dir_ok(rel: str) -> bool:
    """专辑位置参数检查（外部输入只在这里查一次）：

    必须是「歌手文件夹/专辑文件夹」恰好两段，且不能是 . / .. / 隐藏目录（.trash）
    """
    parts = rel.split("/")
    if len(parts) != 2:
        return False
    for part in parts:
        if part == "" or part.startswith("."):
            return False
    return True


def _library_album_sort_key(album: dict) -> tuple:
    """专辑排序：有年份的按年份从新到旧在前，没年份的按名字在后"""
    if album["year"]:
        return (0, -int(album["year"]), album["name"])
    return (1, 0, album["name"])


@api_bp.route("/library/tree")
def library_tree():
    """音乐库目录树：歌手 → 专辑（每张带首数、大小、是否全无损、年份）

    只读索引里 active 的行，不读磁盘。
    """
    out_dir = _resolve_output_dir()
    rows = LocalAudioFile.query.filter_by(status="active").all()

    # 步骤 1：按「歌手文件夹 / 专辑文件夹」累计
    artists: dict[str, dict[str, dict]] = {}
    unplaced = 0
    for r in rows:
        path = Path(r.path)
        # 改过下载目录、还没重新扫描时，索引里会留着旧目录的行，不算进音乐库
        if not path.is_relative_to(out_dir):
            continue
        parts = path.relative_to(out_dir).parts
        if len(parts) != 3:
            unplaced += 1
            continue
        artist_dir, album_dir = parts[0], parts[1]
        albums = artists.setdefault(artist_dir, {})
        album = albums.get(album_dir)
        if album is None:
            name, year = split_album_dir(album_dir)
            album = {
                "dir": f"{artist_dir}/{album_dir}",
                "name": name,
                "year": year,
                "count": 0,
                "size": 0,
                "lossless": True,
            }
            albums[album_dir] = album
        album["count"] += 1
        album["size"] += r.size
        if not r.lossless:
            album["lossless"] = False

    # 步骤 2：整理成列表；歌手按歌曲数从多到少
    artist_list = []
    for artist_dir, albums in artists.items():
        album_list = sorted(albums.values(), key=_library_album_sort_key)
        song_count = sum(a["count"] for a in album_list)
        artist_list.append({
            "name": artist_dir,
            "albums": album_list,
            "count": song_count,
        })
    artist_list.sort(key=lambda a: (-a["count"], a["name"]))

    return jsonify({
        "code": 0,
        "data": {
            "artists": artist_list,
            "unplaced": unplaced,
        },
    })


@api_bp.route("/library/album")
def library_album():
    """一张专辑（一个专辑文件夹）里的歌，按曲序排

    query：dir = 「歌手文件夹/专辑文件夹」（目录树里给的 dir 原样传回）。
    曲序和年份索引里没有，打开时现读文件（一张专辑最多十几首）。
    """
    out_dir = _resolve_output_dir()
    rel = (request.args.get("dir") or "").strip()
    if not _library_dir_ok(rel):
        return jsonify({"code": 1, "msg": "专辑位置不对"}), 400
    parts = rel.split("/")
    album_path = out_dir / parts[0] / parts[1]

    # 步骤 1：取这个文件夹下（不含子文件夹）的 active 行
    rows = album_rows(album_path)
    if not rows:
        return jsonify({"code": 1, "msg": "这张专辑里没有歌，可以重新扫描后再看"})

    # 步骤 2：逐首现读曲序、年份、专辑歌手
    items = []
    file_year = ""
    albumartist = ""
    for r in rows:
        item = _organize_row_item(r, out_dir)
        tags = read_easy_tags(Path(r.path))
        item["track"] = track_no_of(tags)
        item["albumartist"] = tags.get("albumartist", "")
        items.append(item)
        if not file_year:
            file_year = year_of(tags)
        if not albumartist:
            albumartist = item["albumartist"]

    # 步骤 3：有曲序的按曲序在前，没曲序的按文件名在后
    def sort_key(it):
        if it["track"]:
            return (0, it["track"], it["filename"])
        return (1, 0, it["filename"])
    items.sort(key=sort_key)

    name, folder_year = split_album_dir(parts[1])
    return jsonify({
        "code": 0,
        "data": {
            "dir": rel,
            "artist": parts[0],
            "name": name,
            # 年份先取文件夹名上的，没有再用文件标签里的
            "year": folder_year or file_year,
            # 专辑歌手先取标签里的，没有就用歌手文件夹名（改专辑信息时的初始值）
            "albumartist": albumartist or parts[0],
            "items": items,
        },
    })


_YEAR_RE = re.compile(r"^\d{4}$")


@api_bp.route("/library/album/edit", methods=["POST"])
def library_album_edit():
    """改专辑信息（专辑名 / 专辑歌手 / 年份），文件夹可跟着改名

    请求体：{"dir": "歌手/专辑 (2005)",
             "changes": {"album": "...", "albumartist": "...", "year": "2005"}（只传改了的）,
             "move_folder": true, "preview": true}
    preview=true 只返回计划不动文件；false 按同一份计划执行。
    """
    out_dir = _resolve_output_dir()
    data = _json_body()
    rel = str(data.get("dir") or "").strip()
    raw_changes = data.get("changes")
    move_folder = bool(data.get("move_folder"))
    preview = bool(data.get("preview"))

    # 步骤 1：检查输入（只在这里查一次）
    if not _library_dir_ok(rel):
        return jsonify({"code": 1, "msg": "专辑位置不对"}), 400
    if not isinstance(raw_changes, dict):
        return jsonify({"code": 1, "msg": "没有要改的内容"}), 400
    changes = {}
    for key in ("album", "albumartist", "year"):
        if key in raw_changes:
            changes[key] = str(raw_changes[key] or "").strip()
    if not changes:
        return jsonify({"code": 1, "msg": "没有要改的内容"}), 400
    if "album" in changes and not changes["album"]:
        return jsonify({"code": 1, "msg": "专辑名不能为空"}), 400
    if "albumartist" in changes and not changes["albumartist"]:
        return jsonify({"code": 1, "msg": "专辑歌手不能为空"}), 400
    if "year" in changes and changes["year"] and not _YEAR_RE.match(changes["year"]):
        return jsonify({"code": 1, "msg": "年份要写四位数字，或者留空"}), 400

    # 步骤 2：算计划
    try:
        ensure_not_busy()
    except LibraryBusyError as e:
        return jsonify({"code": 1, "msg": str(e)})
    plans = plan_album_edit(out_dir, rel, changes, move_folder)
    if not plans:
        return jsonify({"code": 1, "msg": "这张专辑里没有歌，可以重新扫描后再看"})
    new_dir = plans[0].dst.parent.relative_to(out_dir).as_posix()

    # 步骤 3：预览只返回计划
    if preview:
        return jsonify({"code": 0, "data": {
            "new_dir": new_dir,
            "plans": [_library_plan_dict(p, out_dir) for p in plans],
        }})

    # 步骤 4：执行
    return _library_results_reply(new_dir, execute_plans(out_dir, plans))


def _library_plan_dict(plan, out_dir: Path) -> dict:
    """FilePlan → 预览用 dict（路径相对下载目录）"""
    return {
        "from": plan.src.relative_to(out_dir).as_posix(),
        "to": plan.dst.relative_to(out_dir).as_posix(),
        "moved": plan.dst != plan.src,
        "tags": plan.tag_diff,
        "skip": plan.skip,
    }


def _library_results_reply(new_dir: str, results: list[dict]):
    """执行结果统一回复：改好几首、失败几首"""
    done = sum(1 for r in results if r["status"] == "done")
    failed = sum(1 for r in results if r["status"] == "failed")
    msg = f"改好 {done} 首"
    if failed:
        msg += f"，{failed} 首失败"
    return jsonify({"code": 0, "msg": msg, "data": {"new_dir": new_dir, "results": results}})


@api_bp.route("/library/songs/move", methods=["POST"])
def library_songs_move():
    """把选中的歌移到别的专辑（全选就是合并专辑；也用于把未归位文件放进专辑）

    请求体：{"paths": [绝对路径...], "target_dir": "歌手/专辑",
             "retag": true（专辑名/专辑歌手/年份改成和目标专辑一样）, "preview": true}
    移到新专辑时不传 target_dir，改传 "new_artist"、"new_album"（歌手名、专辑名）：
    这位歌手下已有同名专辑就合进去，没有就新建文件夹。
    """
    out_dir = _resolve_output_dir()
    data = _json_body()
    raw_paths = data.get("paths")
    target_rel = str(data.get("target_dir") or "").strip()
    new_artist = str(data.get("new_artist") or "").strip()
    new_album = str(data.get("new_album") or "").strip()
    retag = bool(data.get("retag"))
    preview = bool(data.get("preview"))

    # 步骤 1：检查输入（只在这里查一次）
    to_new_album = not target_rel
    if to_new_album:
        if not new_artist or not new_album:
            return jsonify({"code": 1, "msg": "歌手名和专辑名都要填"}), 400
        target_rel = album_folder_for(out_dir, new_artist, new_album)
    if not _library_dir_ok(target_rel):
        return jsonify({"code": 1, "msg": "目标专辑位置不对"}), 400
    if not isinstance(raw_paths, list) or not raw_paths:
        return jsonify({"code": 1, "msg": "没有选歌"}), 400
    srcs = []
    for raw in raw_paths:
        path, reason = _organize_validate_path(str(raw), out_dir)
        if path is None:
            return jsonify({"code": 1, "msg": f"{Path(str(raw)).name}：{reason}"}), 400
        srcs.append(path)
    target_path = out_dir.joinpath(*target_rel.split("/"))
    if not to_new_album and not target_path.is_dir():
        return jsonify({"code": 1, "msg": "目标专辑文件夹不存在，可以重新扫描后再选"}), 400

    # 步骤 2：算计划；预览只返回计划
    try:
        ensure_not_busy()
    except LibraryBusyError as e:
        return jsonify({"code": 1, "msg": str(e)})
    plans = plan_move_songs(out_dir, srcs, target_rel, retag)
    if preview:
        return jsonify({"code": 0, "data": {
            "new_dir": target_rel,
            "plans": [_library_plan_dict(p, out_dir) for p in plans],
        }})

    # 步骤 3：执行
    return _library_results_reply(target_rel, execute_plans(out_dir, plans))


@api_bp.route("/library/unplaced")
def library_unplaced():
    """未归位文件：不在「歌手/专辑/歌曲」三层结构里的，附「文件有问题」说明"""
    out_dir = _resolve_output_dir()
    items = []
    for r in _library_unplaced_rows(out_dir):
        path = Path(r.path)
        item = _organize_row_item(r, out_dir)
        try:
            item["problem"] = file_problem(path)
        except OSError as e:
            item["problem"] = f"读不了：{e}"
        items.append(item)
    return jsonify({"code": 0, "data": {"items": items}})


def _library_unplaced_rows(out_dir: Path) -> list[LocalAudioFile]:
    """未归位的索引行：在下载目录里、但不是「歌手/专辑/歌曲」三层的"""
    rows = []
    for r in LocalAudioFile.query.filter_by(status="active").order_by(LocalAudioFile.path).all():
        path = Path(r.path)
        if not path.is_relative_to(out_dir):
            continue
        if len(path.relative_to(out_dir).parts) == 3:
            continue
        rows.append(r)
    return rows


@api_bp.route("/library/unplaced/suggest")
def library_unplaced_suggest():
    """按标签给未归位文件出归位建议：同一（歌手, 专辑）一组，页面上可以改名后再归位"""
    out_dir = _resolve_output_dir()
    paths = [Path(r.path) for r in _library_unplaced_rows(out_dir)]
    groups, skipped = suggest_placement(paths)
    return jsonify({"code": 0, "data": {"groups": groups, "skipped": skipped}})


@api_bp.route("/library/unplaced/place", methods=["POST"])
def library_unplaced_place():
    """按分组把未归位文件挪进「歌手/专辑」（只挪位置，不改标签、不改文件名）

    请求体：{"groups": [{"artist": 歌手名, "album": 专辑名, "paths": [绝对路径...]}],
             "preview": true}
    """
    out_dir = _resolve_output_dir()
    data = _json_body()
    raw_groups = data.get("groups")
    preview = bool(data.get("preview"))

    # 步骤 1：检查输入（只在这里查一次）
    if not isinstance(raw_groups, list) or not raw_groups:
        return jsonify({"code": 1, "msg": "没有要归位的文件"}), 400
    targets = []
    for g in raw_groups:
        if not isinstance(g, dict):
            return jsonify({"code": 1, "msg": "分组格式不对"}), 400
        artist = str(g.get("artist") or "").strip()
        album = str(g.get("album") or "").strip()
        raw_paths = g.get("paths")
        if not artist or not album:
            return jsonify({"code": 1, "msg": "每组的歌手名和专辑名都要填"}), 400
        if not isinstance(raw_paths, list) or not raw_paths:
            return jsonify({"code": 1, "msg": f"{artist} / {album}：没有文件"}), 400
        target_rel = album_folder_for(out_dir, artist, album)
        if not _library_dir_ok(target_rel):
            return jsonify({"code": 1, "msg": f"{artist} / {album}：名字不能用作文件夹"}), 400
        srcs = []
        for raw in raw_paths:
            path, reason = _organize_validate_path(str(raw), out_dir)
            if path is None:
                return jsonify({"code": 1, "msg": f"{Path(str(raw)).name}：{reason}"}), 400
            srcs.append(path)
        targets.append((target_rel, srcs))

    # 步骤 2：算计划（每组一份，拼起来）；预览只返回计划
    try:
        ensure_not_busy()
    except LibraryBusyError as e:
        return jsonify({"code": 1, "msg": str(e)})
    plans = []
    for target_rel, srcs in targets:
        plans.extend(plan_move_songs(out_dir, srcs, target_rel, retag=False))
    if preview:
        return jsonify({"code": 0, "data": {
            "new_dir": "",
            "plans": [_library_plan_dict(p, out_dir) for p in plans],
        }})

    # 步骤 3：执行
    return _library_results_reply("", execute_plans(out_dir, plans))


@api_bp.route("/library/empty-dirs")
def library_empty_dirs():
    """空文件夹（整棵都没有文件的，只列最上层）"""
    out_dir = _resolve_output_dir()
    dirs = [d.relative_to(out_dir).as_posix() for d in find_empty_dirs(out_dir)]
    return jsonify({"code": 0, "data": {"dirs": dirs}})


@api_bp.route("/library/empty-dirs/remove", methods=["POST"])
def library_empty_dirs_remove():
    """删掉空文件夹（只删整棵都没有文件的；当场重新找一遍，不信任页面上的旧列表）"""
    out_dir = _resolve_output_dir()
    try:
        ensure_not_busy()
    except LibraryBusyError as e:
        return jsonify({"code": 1, "msg": str(e)})
    removed = remove_empty_dirs(out_dir)
    return jsonify({"code": 0, "msg": f"删掉 {removed} 个空文件夹", "data": {"removed": removed}})
