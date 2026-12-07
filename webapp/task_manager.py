"""下载任务调度器

职责：
1. APScheduler 定时扫描已启用的歌单，发现新歌入队
2. 后台下载工作线程串行处理任务队列（避免网易云风控）
3. 多账号管理：接力模式 / 轮询模式
4. 失败任务记录到 songs 表（status=failed），支持重试
5. 进度通过 DownloadTask 表实时更新，前端轮询读取

线程安全说明：
- Flask 多线程下 SQLAlchemy session 需在子线程内创建/销毁
- 使用 app.app_context() 确保子线程内可访问数据库
"""

import logging
import os
import queue
import random
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import case, func

from models import (
    ACTIVE_TASK_STATUSES,
    PLATFORMS,
    PLATFORM_NAMES,
    RUNNABLE_TASK_STATUSES,
    Account,
    DownloadTask,
    FileMd5Cache,
    Playlist,
    Setting,
    Song,
    db,
    get_api_base_url,
)
from core.downloader import (
    DownloadAborted,
    Downloader,
    SizeMismatchError,
    build_filename,
    sanitize_filename,
)
from core.audio_fingerprint import audio_fingerprint
from core.metadata import write_tags
from core.organizer import AUDIO_EXTS
from core.providers._bridge_base import ApiProgramError
from core.providers.base import MusicProvider
from core.providers.netease import NeteaseProvider
from core.providers.qq.client import merge_refreshed_cookie
from core.providers import get_provider
from organizer_manager import register_downloaded_file
from paths import APP_ROOT, output_dir_path

logger = logging.getLogger(__name__)

# 项目根目录（见 paths.APP_ROOT）：解析相对路径的 output_dir / file_path。
# 保留模块级别名供测试 monkeypatch
_ROOT = APP_ROOT

# 所有账号达每小时限额时，暂停下载的时长（秒）
_HOURLY_PAUSE_SECONDS = 1800

# 入队互斥锁（#17）：三处入队入口（_sync_playlist / download_single_song /
# retry_failed）的「查重 → 删旧 → 插入 → put 队列」临界区必须整体原子，
# 否则定时同步与手动重试并发时可产生同歌双 pending 任务（worker 串行处理
# 两次）。锁粒度 = 单首入库动作（indexed 查询 + commit，毫秒级）；歌单同步
# 是一个歌单一次提交（200 首几十毫秒）。队列自身线程安全，put 必须在锁内
# 保证"已入队者必可被查重看到"。
_enqueue_lock = threading.Lock()

# 拉不到歌单内容时的统一原因
_SYNC_FETCH_FAIL_REASON = "无法获取歌单详情（上游无响应或歌单不存在）"


class SyncError(RuntimeError):
    """歌单没同步成功：正在同步中，或拉不到歌单内容（文字直接给用户看）"""


def _song_file_exists(song) -> bool:
    """success 记录对应的文件是否仍在磁盘上。

    file_path 正常为绝对路径；空串/相对路径按历史数据兜底处理：
    相对路径以 _ROOT 为基准。无路径记录视为文件不存在。
    """
    fp = (song.file_path or "").strip()
    if not fp:
        return False
    p = Path(fp)
    if not p.is_absolute():
        p = _ROOT / p
    return p.exists()


def _find_delivered_song(sid: str, platform: str):
    """返回"已成功且文件仍在磁盘"的 Song；无记录/文件丢失返回 None。

    None = 允许入队重下：去重判断从"有 success 记录"升级为
    "success 记录且文件仍在磁盘"，修复文件被手动清理/丢失后歌曲
    被永久卡成"已下载"的问题。调用方须已在 Flask app context 内
    （四处调用点均满足），本函数不再自开 context。
    """
    song = Song.query.filter_by(id=sid, platform=platform, status="success").first()
    if song is None:
        return None
    if _song_file_exists(song):
        return song
    logger.info(
        "歌曲 %s(%s) 有 success 记录但文件已不在磁盘（file_path=%r），允许重新下载",
        sid, platform, song.file_path,
    )
    return None


def _active_task_pk(sid: str, platform: str) -> int | None:
    """该 (song_id, platform) 的在途任务（pending/downloading/paused）的 pk，没有返回 None

    调用方须在 app context 内。
    """
    row = db.session.query(DownloadTask.pk).filter(
        DownloadTask.song_id == sid,
        DownloadTask.platform == platform,
        DownloadTask.status.in_(ACTIVE_TASK_STATUSES),
    ).first()
    if row is None:
        return None
    return row[0]


def _active_task_exists(sid: str, platform: str) -> bool:
    """该 (song_id, platform) 是否已有在途任务

    入队查重的唯一判据：在途任务跨歌单拦截，防止同一首歌重复入队。
    调用方须在 app context 内。
    """
    return _active_task_pk(sid, platform) is not None


# ----------------------------------------------------------------------
# 声音内容去重（v0.9.0.0）
# ----------------------------------------------------------------------
def _find_md5_duplicate(path: Path, out_root: Path):
    """在下载目录内查找与 path "声音部分"完全一致的已有音频文件

    场景：同一首歌被不同专辑/歌单收录为不同 song_id，(id, platform) 去重
    键拦不住，只能在下载完成后按内容识别。比对范围是整个下载目录而非
    songs 表——DB 重置、手动放入、音乐整理挪动过的文件也能命中。

    比的是 audio_fingerprint（只算声音部分，见 core/audio_fingerprint）：
    不同专辑写入的标签/封面不同，整文件 MD5 与文件大小都会不同，因此
    不能按整文件 MD5 比，也不能按大小预筛。

    成本控制：指纹缓存于 FileMd5Cache（(size, mtime) 不一致即失效重算），
    FLAC 指纹只读文件头；首次建缓存后常规下载只需目录遍历 + stat。
    只看 AUDIO_EXTS 扩展名的文件；path 自身不参与比对。

    调用方须在 Flask app context 内（缓存表读写）。返回命中文件 Path，
    无重复返回 None。顺带清理已消失文件的孤儿缓存行。
    """
    try:
        st = path.stat()
    except OSError:
        return None
    new_fp = audio_fingerprint(path)
    if new_fp is None:
        return None

    cache = {r.path: r for r in db.session.query(FileMd5Cache).all()}

    def _remember(fstr, cst, digest):
        row = cache.get(fstr)
        if row is None:
            row = FileMd5Cache(path=fstr)
            db.session.add(row)
            cache[fstr] = row
        row.size, row.mtime, row.md5 = cst.st_size, cst.st_mtime, digest

    # 本次文件自身也入缓存：它是后续下载完成时的比对候选
    _remember(str(path), st, new_fp)

    dup = None
    for dirpath, _dirnames, filenames in os.walk(out_root):
        for fn in filenames:
            if Path(fn).suffix.lower() not in AUDIO_EXTS:
                continue   # 跳过 .part / 歌词 / 封面等非音频文件
            fp = Path(dirpath) / fn
            if fp == path:
                continue
            fstr = str(fp)
            try:
                cst = fp.stat()
            except OSError:
                continue
            row = cache.get(fstr)
            if row is not None and row.size == cst.st_size and row.mtime == cst.st_mtime:
                digest = row.md5 or ""
            else:
                # 读不出指纹（空文件/损坏）记空串，同样缓存，避免每次重读
                digest = audio_fingerprint(fp) or ""
                _remember(fstr, cst, digest)
            if digest and digest == new_fp:
                dup = fp
                break
        if dup is not None:
            break
    # 文件被移动/删除后遗留的孤儿缓存行
    for fstr, row in list(cache.items()):
        if not Path(fstr).exists():
            db.session.delete(row)
    db.session.commit()
    return dup


def should_block_downgrade(existing_song, actual_level: str) -> tuple[bool, str]:
    """force 重下时判断是否应阻止降级覆盖已有文件。

    规则（治理决策表）：
    - 无已有 success 记录 / 已有记录文件已丢失 → 放行（文件丢失不比较）
    - 已有 quality 或 actual_level 任一不在 QUALITY_ORDER（链外档位，
      无法可靠比较）→ 放行
    - actual_level 严格低于已有 quality（按 QUALITY_ORDER 序，index 小=档高）
      → 阻止
    - 升级 / 同级 → 放行

    纯函数：DB 查询在调用侧（_download_with_account），本函数只依据
    existing_song 对象与 actual_level 判定，便于单测（参照
    _find_delivered_song 先例）。调用契约：existing_song 为按
    status="success" 过滤的 Song 记录或 None。

    Returns:
        (是否阻止, 说明文案)；放行时文案为空串。
    """
    if existing_song is None:
        return False, ""
    if not _song_file_exists(existing_song):
        return False, ""
    order = MusicProvider.QUALITY_ORDER
    old_level = existing_song.quality or ""
    if old_level not in order or actual_level not in order:
        return False, ""
    if order.index(actual_level) > order.index(old_level):
        return True, (
            f"音质降级保护：磁盘已有 {old_level} 音质文件，"
            f"本次实际档位 {actual_level} 较低，已阻止覆盖下载"
        )
    return False, ""


def should_skip_upgrade(existing_song, actual_level: str,
                        quality_key=None) -> tuple[bool, str]:
    """音质升级任务（DownloadTask.kind=upgrade）判断本次取流是否值得下载。

    比 should_block_downgrade 更严：升级任务只为提升而来，同级重下只会
    白耗额度、原样覆盖文件。规则（治理决策表）：
    - 无已有 success 记录 / 已有记录文件已丢失 → 放行（等同普通补下）
    - 已有 quality 或 actual_level 任一不在 QUALITY_ORDER → 跳过
      （无法确认是提升，保守不消耗额度）
    - actual_level 同级或低于已有 quality → 跳过
    - 传入 quality_key（Provider.quality_key）且两档映射到同一平台请求值
      （如 QQ hires/lossless 同为 flac）→ 跳过：名义更高、文件不变
    - 严格更高 → 放行

    纯函数，调用契约同 should_block_downgrade。

    Returns:
        (是否跳过, 说明文案)；放行时文案为空串。
    """
    if existing_song is None:
        return False, ""
    if not _song_file_exists(existing_song):
        return False, ""
    order = MusicProvider.QUALITY_ORDER
    old_level = existing_song.quality or ""
    if old_level not in order or actual_level not in order:
        return True, (
            f"无更高音质：已有档位 {old_level or '未知'} 与本次档位 "
            f"{actual_level or '未知'} 无法比较，未下载"
        )
    if order.index(actual_level) >= order.index(old_level) or (
            quality_key is not None and quality_key(actual_level) == quality_key(old_level)):
        return True, (
            f"无更高音质：磁盘已有 {old_level}，本次最高只取到 {actual_level}，未下载"
        )
    return False, ""


# ----------------------------------------------------------------------
# 音质升级候选与入队（UPG-02/03）
# ----------------------------------------------------------------------
UPGRADE_COOLDOWN_DAYS = 7      # 升级被跳过（无更高音源）后的冷却期，期内不再列为候选
UPGRADE_BATCH_LIMIT = 100      # 单次批量升级上限，防止一次性打满账号额度
UPGRADE_SOURCE_NAME = "音质升级"  # 升级任务的来源名（下载历史「来源歌单」列）


def upgrade_target_level(platform: str) -> str:
    """平台当前音质设置（与 _process_task 同款回退：未单独设置时用旧全局 level）"""
    return Setting.get(f"level_{platform}", "") or Setting.get("level", "exhigh")


def find_upgrade_candidates(platform: str, song_ids=None, now: datetime | None = None):
    """列出可升级歌曲，返回 (目标档位, [Song])，按下载时间新→旧排序。

    候选 = success 记录且文件仍在磁盘、Song.quality（交付档位，与降级保护
    同一口径）在 QUALITY_ORDER 内且低于目标档位，并排除：
    - 与目标档位映射到同一平台请求值的档位（QQ hires/lossless 同为 flac）
    - 有在途任务（pending/downloading/paused）
    - 冷却期内升级任务被 skipped（该账号池拿不到更高音源）
    目标档位在 QUALITY_ORDER 外（如 dolby）无法比较，返回空列表。
    song_ids 非 None 时只在这些 ID 内筛选（入队前复核用）。
    调用方须在 app context 内。
    """
    target = upgrade_target_level(platform)
    order = MusicProvider.QUALITY_ORDER
    if target not in order:
        return target, []
    quality_key = get_provider(platform).quality_key
    target_key = quality_key(target)
    lower = [lv for lv in order[order.index(target) + 1:] if quality_key(lv) != target_key]
    if not lower:
        return target, []

    query = Song.query.filter(
        Song.platform == platform,
        Song.status == "success",
        Song.quality.in_(lower),
    )
    if song_ids is not None:
        ids = list({str(i) for i in song_ids})
        if not ids:
            return target, []
        query = query.filter(Song.id.in_(ids))
    songs = query.order_by(Song.downloaded_at.desc()).all()
    if not songs:
        return target, []

    # 在途与冷却集合按平台整体查询（两者行数都很小），避免对全库 ID 做超长 IN
    busy = {r[0] for r in db.session.query(DownloadTask.song_id).filter(
        DownloadTask.platform == platform,
        DownloadTask.status.in_(ACTIVE_TASK_STATUSES),
    )}
    since = (now or datetime.now()) - timedelta(days=UPGRADE_COOLDOWN_DAYS)
    cooling = {r[0] for r in db.session.query(DownloadTask.song_id).filter(
        DownloadTask.platform == platform,
        DownloadTask.kind == "upgrade",
        DownloadTask.status == "skipped",
        DownloadTask.updated_at >= since,
    )}
    return target, [s for s in songs
                    if s.id not in busy and s.id not in cooling and _song_file_exists(s)]


def _month_start() -> datetime:
    """本月 1 号 0 点（用于额度统计）"""
    now = datetime.now()
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _hour_start() -> datetime:
    """当前自然小时的 0 分 0 秒（用于每小时限额统计）"""
    now = datetime.now()
    return now.replace(minute=0, second=0, microsecond=0)


def _setting_int(key: str, default: int) -> int:
    """读取整型设置项；坏值记日志并回退默认值。"""
    try:
        return int(Setting.get(key, str(default)))
    except (TypeError, ValueError):
        logger.warning("设置项 %s 值非法，回退默认 %s", key, default)
        return default


def _safe_int(value, default: int) -> int:
    """安全解析整数：非数字/None 返回 default

    fee 列在 SQLite 动态类型下可能存任意文本，重试统计不容忍脏值中断
    （int() 抛 ValueError 会穿透 retry_failed 的歌曲遍历，整个重试请求 500）。
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _describe_download_failure(downloader, tried_n: int) -> str:
    """downloader.download() 返回 None 时的失败文案

    download() 重试耗尽只返回 None，末次原因在 downloader.last_error。
    大小不足单独归类：酷狗对非 VIP 账号的 VIP 歌会返回「声称完整
    fileSize、实际仅 60 秒试听」的直链且 is_trial 恒为 False，只能在
    下载阶段靠大小校验发现。其余失败把末次错误附在固定前缀之后。
    """
    suffix = f"（已尝试 {tried_n} 个账号）"
    err = downloader.last_error
    # 第一步：大小不足单独说明
    if isinstance(err, SizeMismatchError):
        return f"试听片段或音源不完整（常见原因：会员未生效或权益不足）{suffix}"
    # 第二步：其他失败附上末次错误
    detail = str(err).strip() if err is not None else ""
    if detail:
        return f"下载失败（重试耗尽）[{detail}]{suffix}"
    return f"下载失败（重试耗尽）{suffix}"


def _fetch_meta_with_retry(client, sid: str, write_lyric: bool, retries: int = 1):
    """获取歌曲详情与歌词；空结果短暂等待后重试（默认 1 次）

    上游接口偶发瞬时失败会静默返回空（设计上不阻断下载），导致封面/
    歌词等元数据缺失；此处对空结果做一次兜底重试，仍为空则按现状继续。

    Returns:
        (meta, lyric, tlyric)：meta 为详情 dict（可能为空），歌词为字符串
    """
    meta, lyric, tlyric = {}, "", ""
    for attempt in range(retries + 1):
        if attempt:
            time.sleep(1)
        details = client.get_song_detail([sid])
        meta = details[0] if details else {}
        if write_lyric:
            # 歌词接口出问题不影响下载：记日志，这首不带歌词照样下
            try:
                info = client.get_lyric(sid)
            except ApiProgramError as e:
                logger.warning("歌曲 %s 取歌词失败，不带歌词继续下载: %s", sid, e)
                info = {"lrc": "", "tlyric": ""}
            lyric = info["lrc"]
            tlyric = info["tlyric"]
        detail_ok = bool(meta.get("title") or meta.get("album") or meta.get("cover_url"))
        lyric_ok = (not write_lyric) or bool(lyric)
        if detail_ok and lyric_ok:
            break
    return meta, lyric, tlyric


def _parse_sync_times(raw: str) -> list[tuple[int, int]]:
    """解析 "03:00,09:00,21:00" 为 [(3,0),(9,0),(21,0)]

    非法格式会被跳过，返回去重后的列表（按时间顺序）。
    """
    result = []
    seen = set()
    for part in (raw or "").split(","):
        part = part.strip()
        m = re.match(r"^(\d{1,2}):(\d{1,2})$", part)
        if not m:
            continue
        h, mi = int(m.group(1)), int(m.group(2))
        if h > 23 or mi > 59:
            continue
        if (h, mi) in seen:
            continue
        seen.add((h, mi))
        result.append((h, mi))
    result.sort()
    return result


class AccountSelector:
    """账号选择器：管理多账号下载调度

    接力模式（fallback）：维护当前账号指针，达额度或失败时切换到下一个
    轮询模式（round_robin）：维护全局计数器，每个新任务按顺序分配账号

    账号会被跳过的条件（任一满足）：
    - 月额度已满（quota_limit>0 且本月成功数已达）
    - 小时限额已满（hourly_limit>0 且本自然小时成功数已达）
    """

    def __init__(self, app):
        self.app = app
        self._lock = threading.Lock()
        # 接力模式：当前账号 ID 指针（None 表示尚未初始化）
        self._fallback_current_id: int | None = None
        # 轮询模式：全局计数器
        self._rr_counter = 0

    def _get_enabled_accounts(self, platform: str = "netease") -> list[Account]:
        """获取指定平台所有启用的账号（按 sort_order 升序排序）"""
        with self.app.app_context():
            return Account.query.filter_by(platform=platform, enabled=True).order_by(Account.sort_order, Account.id).all()

    def _filter_by_vip_preference(self, accounts: list[Account], prefer_non_vip: bool, fee: int) -> list[Account]:
        """按 VIP 偏好过滤账号列表

        - prefer_non_vip=False：不做过滤，返回原列表
        - prefer_non_vip=True + fee=1（VIP 歌曲）：只保留 VIP 账号（vip_type>0）
        - prefer_non_vip=True + fee!=1（非 VIP 歌曲）：优先非 VIP 账号；
          若无非 VIP 账号，回退到 VIP 账号（避免无账号可用）
        """
        if not prefer_non_vip:
            return accounts
        if fee == 1:
            # VIP 歌曲：只用 VIP 账号
            vip_acc = [a for a in accounts if a.vip_type > 0]
            return vip_acc if vip_acc else accounts  # 无 VIP 账号回退到全部
        # 非 VIP 歌曲：优先非 VIP 账号
        non_vip = [a for a in accounts if a.vip_type == 0]
        return non_vip if non_vip else accounts  # 无非 VIP 账号回退到全部

    def _hourly_limit(self) -> int:
        """读取每小时单账号下载限额配置（0=不限制）"""
        with self.app.app_context():
            return _setting_int("hourly_limit_per_account", 50)

    def is_quota_exceeded(self, account_id: int) -> bool:
        """检查账号本月是否已达额度

        quota_limit == 0 表示不限制，永远不超
        """
        with self.app.app_context():
            acc = db.session.get(Account, account_id)
            if not acc or acc.quota_limit <= 0:
                return False
            month_start = _month_start()
            count = db.session.query(func.count(Song.id)).filter(
                Song.account_id == account_id,
                Song.status == "success",
                Song.downloaded_at >= month_start,
            ).scalar() or 0
            return count >= acc.quota_limit

    def is_hourly_exceeded(self, account_id: int) -> bool:
        """检查账号当前自然小时是否已达下载上限

        hourly_limit == 0 表示不限制
        """
        limit = self._hourly_limit()
        if limit <= 0:
            return False
        with self.app.app_context():
            hour_start = _hour_start()
            count = db.session.query(func.count(Song.id)).filter(
                Song.account_id == account_id,
                Song.status == "success",
                Song.downloaded_at >= hour_start,
            ).scalar() or 0
            return count >= limit

    def _is_available(self, account_id: int) -> bool:
        """账号是否可用（月额度和小时限额均未满）"""
        return not self.is_quota_exceeded(account_id) and not self.is_hourly_exceeded(account_id)

    def any_monthly_available(self, platform: str = "netease") -> bool:
        """指定平台是否存在「启用且月额度未满」的账号

        用于区分两种无可用账号场景：
        - 全部启用账号月额度都满 → 任务应终态化（否则与 all_hourly_limited
          的 continue 语义组合成"等待→重入队→再等待"的无限循环）；
        - 存在月额度未满但小时限额满的账号 → 任务应等待恢复。
        无启用账号时返回 False（无论额度状态都无账号可用）。
        """
        return any(not self.is_quota_exceeded(a.id)
                   for a in self._get_enabled_accounts(platform=platform))

    def all_hourly_limited(self, platform: str = "netease") -> bool:
        """指定平台所有启用账号是否都因小时限额满而不可用

        用于决定是否触发 30 分钟暂停。月额度满的账号不算"因小时限额满"。
        返回 False 的情况：无账号、或至少有一个账号月额度未满但小时限额也未满。
        """
        accounts = self._get_enabled_accounts(platform=platform)
        if not accounts:
            return False
        for a in accounts:
            # 月额度满的账号本来就不能用，不计入
            if self.is_quota_exceeded(a.id):
                continue
            # 月额度未满但小时限额未满 → 还有可用账号
            if not self.is_hourly_exceeded(a.id):
                return False
        # 所有"月额度未满"的账号都因小时限额满 → 触发暂停
        return True

    def pick_for_fallback(self, prefer_non_vip: bool = False, fee: int = 0, platform: str = "netease") -> Account | None:
        """接力模式：取当前账号，若不可用则切到下一个

        Args:
            prefer_non_vip: 是否优先非VIP账号
            fee: 歌曲费用类型（1=VIP歌曲）
            platform: 平台标识，默认 netease

        Returns:
            可用的 Account，全部不可用返回 None
        """
        with self._lock:
            accounts = self._get_enabled_accounts(platform=platform)
            if not accounts:
                return None
            # 按 VIP 偏好过滤
            accounts = self._filter_by_vip_preference(accounts, prefer_non_vip, fee)
            if not accounts:
                return None

            # 初始化指针
            if self._fallback_current_id is None:
                self._fallback_current_id = accounts[0].id

            # 从当前指针开始遍历一轮
            ids = [a.id for a in accounts]
            try:
                start_idx = ids.index(self._fallback_current_id)
            except ValueError:
                start_idx = 0
                self._fallback_current_id = ids[0]

            for offset in range(len(ids)):
                idx = (start_idx + offset) % len(ids)
                aid = ids[idx]
                if self._is_available(aid):
                    self._fallback_current_id = aid
                    with self.app.app_context():
                        return db.session.get(Account, aid)
            return None

    def switch_to_next(self, current_id: int, prefer_non_vip: bool = False, fee: int = 0, platform: str = "netease",
                       exclude: set[int] | None = None) -> Account | None:
        """接力模式：强制切到下一个账号（失败时调用）

        Args:
            current_id: 当前账号 ID
            prefer_non_vip: 是否优先非VIP账号
            fee: 歌曲费用类型（1=VIP歌曲）
            platform: 平台标识，默认 netease
            exclude: 已尝试过的账号 ID 集合（防止接力链路无限递归）

        Returns:
            下一个可用账号，无则 None
        """
        with self._lock:
            accounts = self._get_enabled_accounts(platform=platform)
            if not accounts:
                return None
            accounts = self._filter_by_vip_preference(accounts, prefer_non_vip, fee)
            if not accounts:
                return None
            ids = [a.id for a in accounts]
            if exclude:
                ids = [i for i in ids if i not in exclude]
                if not ids:
                    return None
            try:
                idx = ids.index(current_id)
            except ValueError:
                idx = -1
            # 从下一个开始遍历一圈
            for offset in range(1, len(ids) + 1):
                next_idx = (idx + offset) % len(ids)
                aid = ids[next_idx]
                if self._is_available(aid):
                    self._fallback_current_id = aid
                    with self.app.app_context():
                        return db.session.get(Account, aid)
            return None

    def pick_for_round_robin(self, prefer_non_vip: bool = False, fee: int = 0, platform: str = "netease") -> Account | None:
        """轮询模式：按计数器取下一个账号，跳过不可用的

        Args:
            prefer_non_vip: 是否优先非VIP账号
            fee: 歌曲费用类型（1=VIP歌曲）
            platform: 平台标识，默认 netease

        Returns:
            可用 Account，全部不可用返回 None
        """
        with self._lock:
            accounts = self._get_enabled_accounts(platform=platform)
            if not accounts:
                return None
            accounts = self._filter_by_vip_preference(accounts, prefer_non_vip, fee)
            if not accounts:
                return None
            ids = [a.id for a in accounts]
            n = len(ids)
            for offset in range(n):
                idx = (self._rr_counter + offset) % n
                aid = ids[idx]
                if self._is_available(aid):
                    self._rr_counter = (idx + 1) % n
                    with self.app.app_context():
                        return db.session.get(Account, aid)
            return None


class TaskManager:
    """下载任务管理器：调度 + 下载工作线程 + 多账号"""

    def __init__(self, app):
        self.app = app
        self._task_queue: queue.Queue[int] = queue.Queue()  # 存放 DownloadTask.pk
        self._worker_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._scheduler = BackgroundScheduler()
        self._started = False
        self._account_selector = AccountSelector(app)
        # ------------------------------------------------------------------
        # 用户任务控制（暂停 / 继续 / 删除）共享状态
        # ------------------------------------------------------------------
        # _control_lock 保护下面两个字段
        self._control_lock = threading.Lock()
        # pk -> 中止原因（"pause" / "delete"）。刻意按 pk 逐一登记，而不是只记
        # 一个"当前任务"：worker 在「原子认领数据库状态」与「进入传输循环」之间
        # 存在一个窗口，只按"当前任务"比对会把落在窗口内的暂停/删除请求丢掉。
        self._abort: dict[int, str] = {}
        self._pause_all = False
        # 「这一批」见过的任务 pk：队列从空变成有任务算一批开始，清空算结束。
        # 下载条用它算整批进度（已完成 / 总数）；只在内存里，重启后从头算
        self._batch_pks: set[int] = set()
        # 「优先下载」的任务 pk，按点击顺序排，先点的先下。worker 每取
        # 一首前先看这里，所以不打断正在下的那首。原来的队列条目留着，轮到时
        # 任务已不是 pending，会被状态守门跳过。只在内存里，重启后按加入顺序
        self._next_pks: list[int] = []
        # 歌单同步锁：每个歌单一把（_acquire_sync_lock），_sync_locks_guard 只保护字典本身
        self._sync_locks_guard = threading.Lock()
        self._sync_locks: dict[int, threading.Lock] = {}

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> None:
        """启动调度器和工作线程"""
        if self._started:
            return
        self._started = True
        self._stop_event.clear()
        self._reset_control_state()
        # 重建下载队列（队列是进程内对象，不恢复会导致遗留任务永不处理）
        self._recover_tasks()

        self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True, name="download-worker")
        self._worker_thread.start()

        self._scheduler.start()
        self._refresh_schedule()
        logger.info("TaskManager 已启动")

    def _reset_control_state(self) -> None:
        """重置内存控制状态（start 时调用）

        _abort / _pause_all 都是进程内状态，刻意不持久化：
        重启后视为「未暂停」，避免用户忘记解除而任务永久停摆。
        单任务的 paused 状态由数据库持久，重启后仍可通过「继续」恢复。
        """
        with self._control_lock:
            self._abort.clear()
            self._pause_all = False

    def _recover_tasks(self) -> None:
        """启动时重建下载队列

        队列是进程内 queue.Queue，进程重启不会自动恢复。若不在此重建，
        上次退出时残留在库里的 pending/downloading 任务将永远不被处理
        （前端一直显示"等待中"）。

        - downloading：视为上次进程被中断的任务，回退为 pending 后重新入队
        - pending：直接重新入队
        - paused：**刻意排除**。它是用户的显式状态，重启后应保持暂停，
          等用户在界面上点「继续」（否则用户暂停的任务会被静默跑掉）
        """
        with self.app.app_context():
            tasks = DownloadTask.query.filter(
                DownloadTask.status.in_(RUNNABLE_TASK_STATUSES)
            ).order_by(DownloadTask.created_at).all()
            reset = 0
            pks: list[int] = []
            for t in tasks:
                if t.status == "downloading":
                    t.status = "pending"
                    t.progress = 0
                    reset += 1
                pks.append(t.pk)
            if reset:
                db.session.commit()
        for pk in pks:
            self._task_queue.put(pk)
        if pks:
            logger.info(
                "启动恢复：重新入队 %d 个任务（其中 %d 个中断任务回退为 pending）",
                len(pks), reset,
            )

    def stop(self) -> None:
        if not self._started:
            return
        self._stop_event.set()
        self._scheduler.shutdown(wait=False)
        self._started = False
        logger.info("TaskManager 已停止")

    def _refresh_schedule(self) -> None:
        """根据设置重建定时任务（同步 cron + QQ cookie 保活 cron）

        - sync_times: "03:00,09:00,21:00" → 每个时间点一个 cron job
        - sync_jitter: 触发后随机延迟 0~N 秒再执行
        - qq_keepalive_hours: QQ cookie 保活间隔（小时，0=关闭）
        """
        with self.app.app_context():
            enabled = Setting.get("auto_sync_enabled", "true") == "true"
            times_raw = Setting.get("sync_times", "03:00,09:00,21:00")
            jitter = _setting_int("sync_jitter", 600)
            keepalive_hours = _setting_int("qq_keepalive_hours", 6)

        # 清掉旧的同步任务（旧版单 job id=auto_sync + 新版多 job auto_sync_N）
        try:
            self._scheduler.remove_job("auto_sync")
        except Exception:
            pass
        for j in self._scheduler.get_jobs():
            if j.id.startswith("auto_sync_"):
                self._scheduler.remove_job(j.id)

        if not enabled:
            logger.info("定时同步已禁用")
            return

        time_points = _parse_sync_times(times_raw)
        if not time_points:
            logger.warning("定时同步已启用但 sync_times 解析为空，未添加任务: %s", times_raw)
            return

        for i, (h, mi) in enumerate(time_points):
            self._scheduler.add_job(
                self._sync_all_playlists_with_jitter,
                "cron",
                hour=h,
                minute=mi,
                second=0,
                args=[jitter],
                id=f"auto_sync_{i}",
                replace_existing=True,
            )
        logger.info(
            "定时同步已启用，共 %d 个时间点: %s，抖动 0~%ds",
            len(time_points),
            ", ".join(f"{h:02d}:{mi:02d}" for h, mi in time_points),
            jitter,
        )

        # QQ cookie 保活（v0.9.0.0）：每 N 小时整点刷新 musickey（0=关闭）。
        # 网页 cookie 的 key 名义 60 天但需持续续期（不刷约 1 天失效）；
        # cron hour="*/N" 复用已注册的 cron trigger，无需新增 hidden import
        try:
            self._scheduler.remove_job("cookie_keepalive")
        except Exception:
            pass
        if keepalive_hours >= 1:
            self._scheduler.add_job(
                self._qq_cookie_keepalive,
                "cron",
                hour=f"*/{min(keepalive_hours, 24)}",
                minute=0,
                second=0,
                id="cookie_keepalive",
                replace_existing=True,
            )
            logger.info("QQ cookie 保活已启用：每 %d 小时刷新一次", keepalive_hours)
        else:
            logger.info("QQ cookie 保活已关闭（qq_keepalive_hours=0）")

    def _qq_cookie_keepalive(self) -> None:
        """QQ 账号 cookie 保活：调桥接服务刷新 musickey 并写回账号

        网页 cookie 的刷新字段（psrf_qqrefresh_token 等）经 QqClient.
        set_cookie 透传服务端；换发的新 musickey/refresh_token 经
        merge_refreshed_cookie 合并回原始 Cookie 串后持久化（保留其余
        登录态相关字段）。刷新失败只记日志——失效会在取流时暴露，
        届时账号页重新扫码即可；cookie 缺少刷新字段的账号同样在此暴露。
        """
        with self.app.app_context():
            accounts = Account.query.filter_by(platform="qq", enabled=True).order_by(
                Account.sort_order, Account.id).all()
            if not accounts:
                return
            logger.info("QQ cookie 保活开始，共 %d 个启用账号", len(accounts))
            for acc in accounts:
                try:
                    p = get_provider("qq")
                    p.set_cookie(acc.cookie or "")
                    cred = p.refresh_credential()
                    if cred:
                        new_cookie = merge_refreshed_cookie(acc.cookie or "", cred)
                        if new_cookie:
                            acc.cookie = new_cookie
                        acc.last_check_at = datetime.now()
                        db.session.commit()
                        if new_cookie:
                            logger.info("QQ cookie 自动续期成功: %s", acc.name)
                        else:
                            logger.debug("QQ cookie 保活检查完成（服务端未换发）: %s", acc.name)
                    else:
                        logger.warning(
                            "QQ cookie 自动续期失败: %s（刷新接口无返回——cookie 可能已失效，"
                            "或缺少 psrf_qqrefresh_token 等刷新字段），请在账号管理页重新扫码",
                            acc.name)
                except Exception as e:
                    logger.warning("QQ cookie 自动续期异常 (%s): %s", acc.name, e)

    def _sync_all_playlists_with_jitter(self, jitter: int = 0) -> None:
        """带抖动延迟的同步入口（供 cron 调用）

        先随机延迟 0~jitter 秒（jitter<=0 时不延迟），再执行同步。
        延迟期间若服务停止会被打断（_stop_event 置位后线程退出）。
        """
        if jitter and jitter > 0:
            delay = random.randint(0, jitter)
            logger.info("定时同步触发，抖动延迟 %ds 后执行", delay)
            # 分段 sleep 以便及时响应停止
            end = time.time() + delay
            while time.time() < end:
                if self._stop_event.is_set():
                    logger.info("抖动延迟期间服务停止，放弃本次同步")
                    return
                time.sleep(min(1.0, end - time.time()))
        self._sync_all_playlists()

    # ------------------------------------------------------------------
    # 客户端构建
    # ------------------------------------------------------------------
    def _get_client_for_account(self, account: Account) -> NeteaseProvider:
        """用指定账号的 cookie 创建 provider（仅用已传入 cookie，不查库）

        P1 薄包装：返回已注入凭证与 API 地址的 provider。
        按账号所属平台分发（API 地址按平台分流：qq → 自定义URL或内置
        qqmusic-api bridge；netease → 自定义URL或内置 bridge）。
        """
        p = get_provider(account.platform or "netease")
        p.set_cookie(account.cookie or "")
        with self.app.app_context():
            p.set_custom_base_url(get_api_base_url(account.platform or "netease"))
        return p

    def _get_client_default(self, platform: str = "netease") -> NeteaseProvider:
        """用第一个启用的指定平台账号 cookie 创建 provider

        用于同步歌单等公开接口。无启用账号时用空 cookie。
        此函数被调度线程调用（_sync_all_playlists 等），后台线程无 request
        context，Account.query 必须包 app_context。
        API 地址按平台分流：qq → 自定义URL或内置 qqmusic-api bridge；
        netease → 自定义 API/内置 bridge。
        """
        with self.app.app_context():
            acc = Account.query.filter_by(platform=platform, enabled=True).order_by(Account.sort_order, Account.id).first()
            cookie = acc.cookie if acc else ""
            custom_url = get_api_base_url(platform)
        p = get_provider(platform)
        p.set_cookie(cookie or "")
        p.set_custom_base_url(custom_url)
        return p

    def _get_downloader(self) -> tuple[Downloader, bool, str]:
        """构建下载器与文件名/目录相关设置

        Returns:
            (Downloader, include_album, dir_layout)。worker 线程无 app
            context，全部设置必须在唯一的 context 块里一并读出，
            裸调 Setting.get 会抛 RuntimeError（见 PR #7 评论）
        """
        with self.app.app_context():
            output_dir = Setting.get("output_dir", "downloads")
            max_retries = _setting_int("max_retries", 3)
            overwrite = Setting.get("overwrite_existing", "false") == "true"
            include_album = Setting.get("filename_include_album", "true") == "true"
            dir_layout = Setting.get("dir_layout", "artist_album")
        p = output_dir_path(output_dir, root=_ROOT)
        return (Downloader(output_dir=p, max_retries=max_retries, overwrite=overwrite),
                include_album, dir_layout)

    # ------------------------------------------------------------------
    # 同步歌单
    # ------------------------------------------------------------------
    def _sync_all_playlists(self) -> None:
        """定时任务：扫描所有已启用的歌单，把新歌加入下载队列"""
        _total, problems = self.sync_all()
        for msg in problems:
            logger.warning("定时同步：%s", msg)

    def _acquire_sync_lock(self, playlist_id: int):
        """取「单个歌单同步」锁，不等待；拿到返回锁，正在同步返回 None

        按歌单各一把锁：不同歌单可以同时同步，同一歌单的定时同步和手动同步
        撞上时后来的直接放弃，不叠加。调用方必须 try/finally 释放。
        """
        with self._sync_locks_guard:
            lock = self._sync_locks.get(playlist_id)
            if lock is None:
                lock = threading.Lock()
                self._sync_locks[playlist_id] = lock
        if lock.acquire(blocking=False):
            return lock
        return None

    def _sync_playlist(self, client: NeteaseProvider, playlist_id: int, platform: str = "netease") -> int:
        """同步单个歌单：拉取歌曲列表，过滤已下载，入队

        Args:
            client: Provider 实例
            playlist_id: 歌单 ID
            platform: 平台标识，默认 netease

        Returns:
            新加入下载队列的歌曲数

        Raises:
            SyncError: 歌单正在同步，或拉不到歌单内容

        去重用的数据一次查出（原来每首歌查 3~4 次库），新任务一个事务写入
        （原来每首一次提交），200 首的歌单从几秒降到几十毫秒。
        """
        with self.app.app_context():
            pl = db.session.get(Playlist, playlist_id)
            if not pl:
                return 0
            limit = pl.limit_count
            pl_name = pl.name

        lock = self._acquire_sync_lock(playlist_id)
        if lock is None:
            raise SyncError(f"歌单「{pl_name}」正在同步，请稍后再试")
        try:
            return self._sync_playlist_locked(client, playlist_id, platform, pl_name, limit)
        finally:
            lock.release()

    def _sync_playlist_locked(self, client: NeteaseProvider, playlist_id: int, platform: str,
                              pl_name: str, limit: int) -> int:
        """_sync_playlist 的正文（已拿到该歌单的同步锁）"""
        # 第 1 步：拉歌单内容。拉不到要报出来，不能报成「已加入 0 首新歌」
        try:
            detail = client.get_playlist_detail(playlist_id, limit=limit)
        except Exception as e:
            logger.exception("拉取歌单 %s 详情失败: %s", pl_name, e)
            raise SyncError(f"歌单「{pl_name}」同步失败：{_SYNC_FETCH_FAIL_REASON}") from e
        if not detail:
            logger.warning("拉取歌单 %s 详情为空", pl_name)
            raise SyncError(f"歌单「{pl_name}」同步失败：{_SYNC_FETCH_FAIL_REASON}")
        tracks = detail.get("tracks") or []

        with self.app.app_context():
            # 第 2 步：过滤不是字典的元素和没有 id 的占位曲目
            # 上游返回 str/None 元素时 .get 会抛错，整个歌单本轮就中断了；
            # 无 id 的曲目会让 "None" 进入 Song 主键，把该歌永久卡成"已下载"
            valid: list[tuple[str, dict]] = []
            for t in tracks:
                if not isinstance(t, dict):
                    continue
                sid = str(t.get("id") or "")
                if not sid:
                    logger.warning("歌单 %s 存在无 id 曲目，已跳过: name=%r", pl_name, t.get("name"))
                    continue
                valid.append((sid, t))
            sids = [sid for sid, _ in valid]

            # 第 3 步：一次查出去重要用的集合
            delivered_ids = set()
            for song in Song.query.filter(Song.id.in_(sids), Song.platform == platform,
                                          Song.status == "success"):
                # 有成功记录但文件已经不在盘上的，允许重新下载
                if _song_file_exists(song):
                    delivered_ids.add(song.id)
                else:
                    logger.info("歌曲 %s(%s) 有 success 记录但文件已不在磁盘（file_path=%r），允许重新下载",
                                song.id, platform, song.file_path)
            same_song = DownloadTask.song_id.in_(sids) & (DownloadTask.platform == platform)
            active_ids = {r[0] for r in db.session.query(DownloadTask.song_id).filter(
                same_song, DownloadTask.status.in_(ACTIVE_TASK_STATUSES))}
            in_playlist_ids = {r[0] for r in db.session.query(DownloadTask.song_id).filter(
                same_song, DownloadTask.playlist_id == playlist_id)}
            failed_in_playlist_ids = {r[0] for r in db.session.query(DownloadTask.song_id).filter(
                same_song, DownloadTask.playlist_id == playlist_id, DownloadTask.status == "failed")}
            keywords = self._exclude_keywords() if self._exclude_enabled("playlist") else []

            # 第 4 步：逐首分类（已下载 → 在途 → 本歌单失败过 → 排除关键字 → 新歌）
            skipped_tasks: list[DownloadTask] = []
            new_tasks: list[DownloadTask] = []
            seen: set[str] = set()       # 同一首歌在歌单里出现两次只算一次
            excluded_count = 0
            failed_skipped = 0
            for sid, t in valid:
                if sid in seen:
                    continue
                seen.add(sid)
                tname = t.get("name") or ""
                tartists = t.get("artists") or ""
                if sid in delivered_ids:
                    # 已下载：在当前歌单记录一条"已下载"任务（不重复下载）
                    if sid not in in_playlist_ids:
                        skipped_tasks.append(DownloadTask(
                            platform=platform, song_id=sid, song_name=tname, artists=tartists,
                            playlist_id=playlist_id, playlist_name=pl_name,
                            status="skipped", progress=100,
                        ))
                    continue
                # 全局在途去重（跨歌单拦截，防止重复下载）
                if sid in active_ids:
                    continue
                # 同歌单内已有 failed 终态 → 自动同步不再重试
                # （限定本歌单：A 歌单失败过的歌，B 歌单首次同步仍可尝试；手动 /api/retry 不受影响）
                if sid in failed_in_playlist_ids:
                    failed_skipped += 1
                    continue
                if self._should_exclude(tname, tartists, keywords):
                    excluded_count += 1
                    logger.info("歌单同步跳过(命中排除关键字): %s - %s", tartists, tname)
                    continue
                new_tasks.append(DownloadTask(
                    platform=platform, song_id=sid, song_name=tname, artists=tartists,
                    playlist_id=playlist_id, playlist_name=pl_name,
                    status="pending", fee=t.get("fee", 0),
                ))

            # 第 5 步：一个事务写入，提交后再入队（#17：锁内重查在途，防止和
            # 手动下载、重试同时入队同一首歌）
            with _enqueue_lock:
                new_sids = [t.song_id for t in new_tasks]
                now_active = {r[0] for r in db.session.query(DownloadTask.song_id).filter(
                    DownloadTask.song_id.in_(new_sids), DownloadTask.platform == platform,
                    DownloadTask.status.in_(ACTIVE_TASK_STATUSES))}
                new_tasks = [t for t in new_tasks if t.song_id not in now_active]
                pl = db.session.get(Playlist, playlist_id)
                if pl:
                    pl.track_count = detail.get("track_count", len(tracks))
                    pl.last_synced_at = datetime.now()
                db.session.add_all(skipped_tasks)
                db.session.add_all(new_tasks)
                db.session.commit()
                for t in new_tasks:
                    self._task_queue.put(t.pk)

            logger.info("歌单 [%s] 新增 %d 首到下载队列（排除 %d 首，曾失败跳过 %d 首）",
                        pl_name, len(new_tasks), excluded_count, failed_skipped)
            return len(new_tasks)

    def sync_playlist(self, playlist_id: int, platform: str = "netease") -> int:
        """同步单个歌单

        Args:
            playlist_id: 歌单 ID
            platform: 平台标识（歌单记录已有平台时以记录为准）

        Returns:
            新增到下载队列的歌曲数

        Raises:
            SyncError: 歌单正在同步，或拉不到歌单内容
        """
        # 优先从 Playlist 记录读取平台归属
        with self.app.app_context():
            pl = db.session.get(Playlist, playlist_id)
            if pl:
                platform = pl.platform or platform or "netease"
        client = self._get_client_default(platform=platform)
        return self._sync_playlist(client, playlist_id, platform=platform)

    def sync_all(self, platform: str = "netease") -> tuple[int, list[str]]:
        """同步所有已启用的歌单

        Args:
            platform: 平台标识（歌单记录已有平台时以记录为准）

        Returns:
            (新增到下载队列的歌曲总数, 没同步成功的歌单各一句原因)
        """
        with self.app.app_context():
            playlists = Playlist.query.filter_by(enabled=True).all()
            pl_list = [(p.id, p.name, p.platform or platform or "netease") for p in playlists]
        if not pl_list:
            logger.info("没有已启用的歌单，跳过同步")
            return 0, []
        # 按平台分组，每组用对应平台的默认客户端
        groups: dict[str, list[tuple[int, str]]] = {}
        for pl_id, pl_name, pl_platform in pl_list:
            groups.setdefault(pl_platform, []).append((pl_id, pl_name))
        total = 0
        problems: list[str] = []
        for plat, group in groups.items():
            client = self._get_client_default(platform=plat)
            for pl_id, pl_name in group:
                # 单歌单容错：一个坏歌单不得让「同步全部」整批中断
                try:
                    total += self._sync_playlist(client, pl_id, platform=plat)
                except SyncError as e:
                    problems.append(str(e))
                except Exception as e:
                    logger.exception("同步歌单 %s 失败: %s", pl_name, e)
                    problems.append(f"歌单「{pl_name}」同步失败：{e}")
        return total, problems

    # ------------------------------------------------------------------
    # 排除关键字过滤 + 搜索下载
    # ------------------------------------------------------------------
    def _exclude_keywords(self) -> list[str]:
        """读取排除关键字配置（英文逗号分隔，去掉空白和空项）"""
        keywords_str = Setting.get("exclude_keywords", "")
        return [k.strip() for k in keywords_str.split(",") if k.strip()]

    def _should_exclude(self, name: str, artists: str, keywords: list[str]) -> bool:
        """检查歌曲是否命中排除关键字

        对每个关键字做大小写不敏感子串匹配，同时检查歌名和歌手名，命中任意
        一个返回 True。keywords 由调用方在循环外读一次（_exclude_keywords）。
        """
        haystack = f"{name} {artists}".lower()
        return any(kw.lower() in haystack for kw in keywords)

    def _exclude_enabled(self, scope: str) -> bool:
        """检查指定场景是否启用排除过滤

        Args:
            scope: "playlist" 或 "search"

        Returns:
            True 表示该场景应应用排除过滤

        说明：
            exclude_scope 配置为逗号分隔字符串（如 "playlist,search"）。
            兼容旧值 "both"（自动当作两者都启用）。
        """
        setting_scope = Setting.get("exclude_scope", "playlist,search")
        # 兼容旧值 both
        if setting_scope == "both":
            return True
        # 按逗号分割成列表，去除空白，检查 scope 是否在列表中
        scopes = [s.strip() for s in setting_scope.split(",") if s.strip()]
        return scope in scopes

    def _enqueue_tracks(self, tracks: list, pl_name: str, platform: str, label: str) -> dict:
        """搜索/专辑批量入队（应用 search 场景排除过滤）

        逐首过滤：排除关键字 → 已下载且文件在盘 → 在途任务 → 同命名空间
        （playlist_id 恒为 None，搜索与专辑共享）已有 failed 终态不再自动重试；
        其余在 _enqueue_lock 内重查在途后入队（#17 入队原子性）。

        Returns:
            {"enqueued": int, "excluded": int, "skipped": int, "total": int}
        """
        total = len(tracks)
        enqueued = excluded = skipped = 0
        with self.app.app_context():
            keywords = self._exclude_keywords() if self._exclude_enabled("search") else []
            for t in tracks:
                if not isinstance(t, dict):
                    continue
                sid = str(t["id"]) if t.get("id") else ""
                if not sid:
                    continue
                tname = t.get("name") or ""
                tartists = t.get("artists") or ""
                if self._should_exclude(tname, tartists, keywords):
                    excluded += 1
                    logger.info("%s跳过(命中排除关键字): %s - %s", label, tartists, tname)
                    continue
                if (_find_delivered_song(sid, platform)
                        or _active_task_exists(sid, platform)
                        or DownloadTask.query.filter(
                            DownloadTask.song_id == sid,
                            DownloadTask.platform == platform,
                            DownloadTask.playlist_id.is_(None),
                            DownloadTask.status == "failed",
                        ).first()):
                    skipped += 1
                    continue
                if self._enqueue_new_task(sid, platform, tname, tartists, None, pl_name,
                                          t.get("fee", 0)):
                    enqueued += 1
                else:
                    skipped += 1
        return {"enqueued": enqueued, "excluded": excluded, "skipped": skipped, "total": total}

    def _enqueue_new_task(self, sid: str, platform: str, name: str, artists: str,
                          pl_id: int | None, pl_name: str, fee) -> bool:
        """锁内重查在途任务后插入 pending 任务并入队（#17）；已有在途返回 False

        调用方须在 app context 内。
        """
        with _enqueue_lock:
            if _active_task_exists(sid, platform):
                return False
            task = DownloadTask(
                platform=platform,
                song_id=sid,
                song_name=name,
                artists=artists,
                playlist_id=pl_id,
                playlist_name=pl_name,
                status="pending",
                fee=fee,
            )
            db.session.add(task)
            db.session.commit()
            self._task_queue.put(task.pk)
        return True

    def search_and_download(self, keyword: str, limit: int = 50, offset: int = 0, platform: str = "netease") -> dict:
        """搜索歌手歌曲并入队下载（规则见 _enqueue_tracks）

        Returns:
            {"enqueued": int, "excluded": int, "skipped": int, "total": int}
        """
        client = self._get_client_default(platform=platform)
        tracks = client.search_songs(keyword, limit=limit, offset=offset).get("items") or []
        result = self._enqueue_tracks(tracks, f"搜索: {keyword}", platform, "搜索下载")
        logger.info(
            "搜索 [%s] 共 %d 首：入队 %d，排除 %d，跳过(已下载/进行中/曾失败) %d",
            keyword, result["total"], result["enqueued"], result["excluded"], result["skipped"],
        )
        return result

    def download_album(self, album_id: str, album_name: str = "", platform: str = "netease") -> dict:
        """下载专辑内全部歌曲（规则见 _enqueue_tracks）

        Args:
            album_id: 专辑 ID（str：netease 为数字 ID，QQ 为 albummid 字符串）
            album_name: 专辑名（用于任务记录）

        Returns:
            {"enqueued": int, "excluded": int, "skipped": int, "total": int}
        """
        client = self._get_client_default(platform=platform)
        tracks = client.get_album_songs(album_id) or []
        pl_name = f"专辑: {album_name}" if album_name else f"专辑ID: {album_id}"
        result = self._enqueue_tracks(tracks, pl_name, platform, "专辑下载")
        logger.info(
            "专辑 [%s](id=%s) 共 %d 首：入队 %d，排除 %d，跳过(已下载/进行中/曾失败) %d",
            album_name, album_id, result["total"], result["enqueued"], result["excluded"],
            result["skipped"],
        )
        return result

    def download_single_song(self, song_id: str, name: str, artists: str, fee: int = 0,
                             platform: str = "netease", force: bool = False) -> int | None:
        """下载单首歌曲（用户主动选择，不应用排除过滤）

        Args:
            song_id: 歌曲ID（str：netease 为数字 ID，QQ 为 songmid 字符串）
            name: 歌曲名
            artists: 歌手名
            fee: 费用类型（0=免费 1=VIP 4=购买专辑 8=低音质免费）
            platform: 平台标识，默认 netease
            force: 已下载成功仍重新入队（前端二次确认后使用；
                活跃任务仍拦截，防止重复入队）

        Returns:
            入队任务的 pk（MCP 用它查进度）；已下载（force=False 时）或正在下载中返回 None
        """
        # 白名单收敛（防御绕过路由直达本方法的调用方）：脏平台值不落库
        platform = platform or "netease"
        if platform not in PLATFORMS:
            platform = "netease"
        song_id = str(song_id)
        with self.app.app_context(), _enqueue_lock:
            # force 重新下载仅跳过"已下载且文件仍在磁盘"拦截；下方活跃任务拦截
            # 对 force 同样生效（避免同一首歌并发下载两次）
            if not force:
                existing = _find_delivered_song(song_id, platform)
                if existing:
                    return None
            if _active_task_exists(song_id, platform):
                return None
            task = DownloadTask(
                platform=platform,
                song_id=song_id,
                song_name=name,
                artists=artists,
                playlist_id=None,
                playlist_name="搜索单曲",
                status="pending",
                fee=fee,
            )
            db.session.add(task)
            db.session.commit()
            self._task_queue.put(task.pk)
            task_pk = task.pk
        logger.info("单首下载入队: %s - %s (id=%s)", artists, name, song_id)
        return task_pk

    def active_task_pk(self, song_id: str, platform: str) -> int | None:
        """这首歌在途任务的 pk（单曲没能入队时，告诉调用方它已在哪个任务里）"""
        with self.app.app_context():
            return _active_task_pk(str(song_id), platform)

    def enqueue_upgrades(self, song_ids: list[str], platform: str = "netease") -> dict:
        """批量提交音质升级任务（UPG-03）

        入队前在锁内按候选规则逐首复核（文件在盘、档位仍低于设置、无在途
        任务、不在冷却期），不满足的计入 skipped。任务 kind=upgrade：执行时
        取到的档位须严格更高才下载（见 should_skip_upgrade）。fee 未知按 VIP
        传（与下载页「重新下载」同一约定：VIP 账号能下免费歌，反之不行）。

        Returns:
            {"queued": 入队数, "skipped": 未入队数, "target_level": 目标档位}
        """
        platform = platform if platform in PLATFORMS else "netease"
        requested = {str(i) for i in song_ids}
        with self.app.app_context(), _enqueue_lock:
            target, cands = find_upgrade_candidates(platform, song_ids=requested)
            tasks = []
            for s in cands:
                task = DownloadTask(
                    platform=platform,
                    song_id=s.id,
                    song_name=s.name,
                    artists=s.artists,
                    playlist_id=None,
                    playlist_name=UPGRADE_SOURCE_NAME,
                    status="pending",
                    fee=1,
                    kind="upgrade",
                )
                db.session.add(task)
                tasks.append(task)
            db.session.commit()
            for task in tasks:
                self._task_queue.put(task.pk)
        logger.info("音质升级入队: 平台 %s 目标 %s，入队 %d 首，跳过 %d 首",
                    platform, target, len(tasks), len(requested) - len(tasks))
        return {"queued": len(tasks), "skipped": len(requested) - len(tasks),
                "target_level": target}

    # ------------------------------------------------------------------
    # 重试
    # ------------------------------------------------------------------
    def retry_failed(self, song_ids: list[str] | None = None, platform: str | None = None) -> int:
        """重试失败歌曲

        Args:
            song_ids: 仅重试指定歌曲 ID（None=全部）
            platform: 仅重试指定平台（None=全部平台）。Song 是 (id, platform)
                复合主键，同 id 跨平台是合法状态，不带平台维度过滤会误命中
                另一平台的同号歌
        """
        with self.app.app_context():
            query = Song.query.filter_by(status="failed")
            if platform:
                query = query.filter(Song.platform == platform)
            if song_ids:
                query = query.filter(Song.id.in_([str(s) for s in song_ids]))
            failed_songs = query.all()

            count = 0
            for song in failed_songs:
                platform = song.platform or "netease"
                # 入队原子性（#17）：单首「查重 → 删旧记录 → 插入 → put」整体互斥
                with _enqueue_lock:
                    if _active_task_exists(song.id, platform):
                        continue
                    # 删除该(歌曲,平台,歌单)的旧失败/跳过记录，重试后只保留最新一条
                    # （下载历史按 download_tasks 展示，旧失败行不删会与新建任务并存）
                    # 删除前先取原 fee，重试任务保留 VIP 标记（丢 fee 会导致 VIP 歌选错账号）
                    old_rows = (
                        DownloadTask.song_id == song.id,
                        DownloadTask.platform == platform,
                        DownloadTask.status.in_(["failed", "skipped"]),
                        DownloadTask.playlist_id == song.playlist_id
                        if song.playlist_id is not None else DownloadTask.playlist_id.is_(None),
                    )
                    fee_rows = db.session.query(DownloadTask.fee).filter(*old_rows).all()
                    fee = next((_safe_int(f[0], 0) for f in fee_rows if f[0] is not None), 0)
                    DownloadTask.query.filter(*old_rows).delete(synchronize_session=False)
                    task = DownloadTask(
                        platform=platform,
                        song_id=song.id,
                        song_name=song.name,
                        artists=song.artists,
                        playlist_id=song.playlist_id,
                        playlist_name=song.source_name or "",
                        status="pending",
                        fee=fee,
                    )
                    db.session.add(task)
                    db.session.commit()
                    self._task_queue.put(task.pk)
                count += 1

            logger.info("重试 %d 首失败歌曲", count)
            return count

    # ------------------------------------------------------------------
    # 下载工作线程
    # ------------------------------------------------------------------
    def _worker_loop(self) -> None:
        logger.info("下载工作线程已启动")
        while not self._stop_event.is_set():
            # 第 1 步：先取「优先下载」的任务
            with self._control_lock:
                if self._next_pks:
                    next_pk = self._next_pks.pop(0)
                else:
                    next_pk = None
            # 第 2 步：没有优先的，再按加入顺序从队列取
            if next_pk is not None:
                pk = next_pk
                from_queue = False
            else:
                try:
                    pk = self._task_queue.get(timeout=1)
                except queue.Empty:
                    continue
                from_queue = True
            try:
                self._process_task(pk)
            except DownloadAborted:
                # 用户主动中止（暂停/删除）：正常控制流，不得改写任务状态。
                # 若无此分支，会被下面的 except Exception 捕获并调用
                # _mark_failed_by_pk，把 paused 任务错误地改写为 failed
                logger.info("任务 %s 已被用户中止", pk)
            except ApiProgramError as e:
                # 接口程序连不上/返回异常：原因原样写进任务（不加「处理异常」前缀），
                # 不换账号重试——换号对接口程序问题无意义
                logger.error("任务 %s 失败（接口程序问题）: %s", pk, e)
                self._mark_failed_by_pk(pk, str(e))
            except Exception as e:
                logger.exception("处理任务 %s 异常: %s", pk, e)
                try:
                    self._mark_failed_by_pk(pk, f"处理异常: {e}")
                except Exception:
                    logger.exception("标记任务 %s 失败状态时再次异常", pk)
            finally:
                # 只有从队列取出的才要回报队列
                if from_queue:
                    self._task_queue.task_done()

    # ------------------------------------------------------------------
    # 用户任务控制：暂停 / 继续 / 删除
    # ------------------------------------------------------------------
    def _mark_abort(self, pk: int, reason: str) -> None:
        """登记中止原因（"pause" / "delete"）

        登记的生命周期约束（新增登记路径必须满足其中一条，否则 _abort
        注册表会泄漏；pk 被 SQLite rowid 复用时可能误中止新任务）：
        ① 任务即将被下载循环消费（status=downloading）：由 _process_task 的
           try/finally 统一清理；
        ② 任务不会进入传输循环（status=pending/paused）：登记方必须保证存在
           匹配的 _clear_abort（现状：_process_task 状态守门两处已显式清理）。
        当前仅 pause_task / pause_all / delete_task(downloading) 三处登记，
        均满足上述之一；非这两类生命周期必须同时注册清理。
        """
        with self._control_lock:
            self._abort[pk] = reason

    def _clear_abort(self, pk: int) -> None:
        with self._control_lock:
            self._abort.pop(pk, None)

    def _consume_abort(self, task_pk: int, cleanup_path: Path | None = None,
                       default_reason: str = "pause") -> None:
        """消费中止登记并做收尾

        - delete：删除残留文件（.part 或本次任务产出的成品），避免孤儿文件
        - pause ：保留残留文件，供后续 Range 断点续传
        两种情况都**不改任务状态**：暂停状态由控制接口写入，删除则由接口删行。

        Args:
            cleanup_path: 需要清理的文件路径；None 表示此刻尚无文件产物
                （如取流前就被中止）。仅 delete 且路径非空时才会删除。
            default_reason: 登记缺失时假定的原因。任务行已消失（被删除）时
                调用方应传 "delete"，否则会按 pause 语义保留下一个孤儿文件
        """
        with self._control_lock:
            reason = self._abort.pop(task_pk, default_reason)
        if reason == "delete" and cleanup_path is not None:
            try:
                cleanup_path.unlink(missing_ok=True)
                logger.info("删除任务：已清理文件 %s", cleanup_path)
            except OSError as e:
                logger.warning("删除任务：清理文件失败 %s: %s", cleanup_path, e)
        elif reason == "pause":
            logger.info("任务已暂停：保留断点文件，等待续传 pk=%s", task_pk)

    def _download_abort_check(self, task_pk: int):
        """构造传给 Downloader 的中止检查回调

        刻意闭包捕获 task_pk（而不是查询"当前正在跑哪个任务"）：接力模式下
        会递归换账号重下，必须始终针对同一个任务判断中止。
        """
        return lambda: task_pk in self._abort

    def _process_task(self, task_pk: int) -> None:
        """处理单个下载任务（支持多账号）"""
        with self.app.app_context():
            task = db.session.get(DownloadTask, task_pk)
            if not task:
                # 任务行已消失（已被删除）：丢弃本 pk 的残留中止登记。必须清理：
                # SQLite 会复用已删除行的 rowid，残留的 "delete" 登记会让一个
                # 恰好复用了同一 pk 的新任务被误中止，并永久卡在 downloading
                self._clear_abort(task_pk)
                return
            # 状态守门①：非 pending 一律跳过。
            # 出现非 pending 有三种可能：用户已暂停/删除；本 pk 被重复入队
            # （「继续」会再次入队，而旧的队列条目可能仍在）而任务已完成；
            # 全局暂停时被就地转为 paused。三者都应放弃处理。
            if task.status != "pending":
                if task.status == "paused":
                    # 顺手清掉暂停时登记的中止标记：该任务未在传输，
                    # 标记不会被下载循环消费，留着会在注册表里泄漏。
                    # 仅对 paused 清理：status=downloading 说明同一 pk 的另一
                    # 个队列条目正在传输，此刻清理会把它的中止标记一并抹掉
                    self._clear_abort(task_pk)
                return
            # 状态守门②：全局暂停中。就地转为 paused 而不是跳过，
            # 让任务在界面上明确显示为「已暂停」而非一直「等待中」
            if self._pause_all:
                task.status = "paused"
                db.session.commit()
                # 「暂停全部」会给本 pk 登记中止标记，而本任务并未进入传输
                # 循环去消费它；此处一并清理，避免注册表泄漏
                self._clear_abort(task_pk)
                return

            # 先把后续要用的字段读出来：下面用条件 UPDATE 认领后 session
            # 会过期，若此时任务行已被删除，惰性刷新会抛 ObjectDeletedError
            sid = task.song_id
            sname = task.song_name
            artists = task.artists
            pl_id = task.playlist_id
            pl_name = task.playlist_name
            fee = task.fee or 0
            platform = task.platform or "netease"

            # 读取配置（音质按平台独立设置；未单独设置时回退旧全局 level 兼容迁移）
            level = Setting.get(f"level_{platform}", "") or Setting.get("level", "exhigh")
            quality_fallback = Setting.get("enable_quality_fallback", "true") == "true"
            md5_dedup = Setting.get("download_md5_dedup", "true") == "true"
            write_meta = Setting.get("write_metadata", "true") == "true"
            write_lyric = Setting.get("write_lyric", "true") == "true"
            mode = Setting.get("download_mode", "fallback")
            prefer_non_vip = Setting.get("prefer_non_vip", "false") == "true"

            # 原子认领：条件 UPDATE + rowcount，替代原先的「读→改→提交」。
            # 后者在并发下会把用户刚写入的 paused 覆盖回 downloading，
            # 导致「点了暂停但任务照跑」
            claimed = db.session.query(DownloadTask).filter(
                DownloadTask.pk == task_pk,
                DownloadTask.status == "pending",
            ).update({"status": "downloading", "progress": 0}, synchronize_session=False)
            db.session.commit()
            if not claimed:
                # 认领失败：状态在窗口内被第三方改掉（暂停全部/暂停/删除）。
                # 若最终状态仍是 downloading，说明是同一 pk 的另一个队列条目
                # 正在传输，必须保留它的中止标记；否则（paused / 行已被删除）
                # 清理本 pk 的残留登记，避免注册表随任务数增长而泄漏
                left = db.session.query(DownloadTask.status).filter(
                    DownloadTask.pk == task_pk).scalar()
                if left != "downloading":
                    self._clear_abort(task_pk)
                return

        try:
            # 选择账号（按 VIP 偏好过滤）
            if mode == "round_robin":
                account = self._account_selector.pick_for_round_robin(prefer_non_vip, fee, platform=platform)
            else:
                # 接力模式
                account = self._account_selector.pick_for_fallback(prefer_non_vip, fee, platform=platform)

            if not account:
                # 先排除「平台下根本没有启用账号」：any_monthly_available 对它
                # 与「全部额度满」同返回 False，不先区分会误报「月额度已满」，
                # 把用户引去调额度配置
                if not self._account_selector._get_enabled_accounts(platform=platform):
                    self._mark_failed(task_pk, sid, sname, artists, pl_id, pl_name,
                                      f"未配置可用的{PLATFORM_NAMES.get(platform, platform)}账号，"
                                      f"请在「账号管理」添加或启用账号后重试",
                                      platform=platform)
                    return
                # 无可用账号三级判定：
                # ① 全部启用账号月额度都满 → 终态化（跨月后手动重试可恢复）；
                #    若此处不拦截，all_hourly_limited 会因循环内 continue 返回
                #    True，任务陷入"等待30分钟→重入队→再等待"的死循环
                # ② 有月额度未满账号但小时限额满 → 等待恢复后自动继续
                # ③ 其余（无账号/月额度满且无小时限满账号）→ 失败
                if not self._account_selector.any_monthly_available(platform=platform):
                    self._mark_failed_by_pk(task_pk, "全部账号月额度已满，请跨月后重试或调整账号额度配置")
                    return
                if self._account_selector.all_hourly_limited(platform=platform):
                    self._wait_for_hourly_quota(task_pk, platform)
                    return
                self._mark_failed(task_pk, sid, sname, artists, pl_id, pl_name, "无可用账号（全部达额度或未配置）", platform=platform)
                return

            # 轮询模式：单账号失败不切换，直接标记失败；
            # 接力模式：失败或达额度时切换到下一个账号
            self._download_with_account(task_pk, account, sid, sname, artists, pl_id, pl_name,
                                        level, write_meta, write_lyric,
                                        switch_on_fail=(mode != "round_robin"),
                                        prefer_non_vip=prefer_non_vip, fee=fee,
                                        quality_fallback=quality_fallback,
                                        md5_dedup=md5_dedup)
        finally:
            # 本次传输已结束：清掉残留的中止登记，避免注册表随任务数增长。
            # 各中止分支内已用 _consume_abort 消费过一次，此处重复清理安全
            self._clear_abort(task_pk)

    def _wait_for_hourly_quota(self, task_pk: int, platform: str) -> None:
        """所有账号自然小时限额已满时挂起任务，等待限额恢复

        三条退出路径，粒度不同：
        - 中止登记 5s：暂停必须立即让出 worker，否则最长要等
          _HOURLY_PAUSE_SECONDS 才响应
        - 任务行回查 5s：删除路径刻意不留中止登记（避免 rowid 复用时误伤新
          任务），只能靠主键点查发现"行已没了"；PK 点查极廉价，且本循环只在
          「所有账号小时限额已满」这种罕见状态下运行，不会成为热点
        - 限额复查 60s：每次复查都要扫全部账号（多次查询），
          降到 5s 会让数据库查询量增加 12 倍，收益却很小
        """
        logger.warning(
            "所有账号当前自然小时下载限额已满，任务等待限额恢复（最长 %d 秒）",
            _HOURLY_PAUSE_SECONDS,
        )
        # 先把任务状态回退为 pending 并写入提示（前端任务列表可见），
        # 避免前端一直显示 downloading
        with self.app.app_context():
            t = db.session.get(DownloadTask, task_pk)
            if t is None:
                # 任务在认领后已被删除：无需等待，直接收尾
                self._consume_abort(task_pk, default_reason="delete")
                return
            if t.status == "downloading":
                # 仅在仍是"下载中"时回退。若用户此刻已点暂停（状态已是
                # paused），这里覆盖成 pending 会把暂停状态吃掉
                t.status = "pending"
                t.progress = 0
                t.error_msg = "所有账号小时限额已满，等待恢复后自动继续"
                db.session.commit()

        deadline = time.time() + _HOURLY_PAUSE_SECONDS
        next_quota_check = 0.0
        aborted = False
        # 仅在循环内未留下中止登记（即"行已被删除"）时才作为收尾依据
        default_reason = "pause"
        while time.time() < deadline and not self._stop_event.is_set():
            if self._abort.get(task_pk):
                aborted = True
                break
            # 任务行被删除：删除路径不留中止登记，只能靠回查主键发现。
            # 不查会导致 worker 一直等到 _HOURLY_PAUSE_SECONDS 结束，
            # 单线程 worker 被白占，后续所有任务集体停摆
            with self.app.app_context():
                if db.session.get(DownloadTask, task_pk) is None:
                    aborted = True
                    default_reason = "delete"
                    break
            now = time.time()
            if now >= next_quota_check:
                next_quota_check = now + 60.0
                if not self._account_selector.all_hourly_limited(platform=platform):
                    break                                   # 自然小时切换/有账号恢复，提前结束
            self._stop_event.wait(5.0)

        if aborted:
            # 用户暂停/删除：不再入队。暂停状态已由接口写入，删除已删行
            self._consume_abort(task_pk, default_reason=default_reason)
            return

        # 重新入队前清掉提示（中止路径不清，保留 paused 任务的原有提示）
        with self.app.app_context():
            t = db.session.get(DownloadTask, task_pk)
            if t is None:
                return                                      # 任务已被删除，不入队
            if t.status != "pending":
                return                                      # 期间被暂停，交给「继续」处理
            if t.error_msg:
                t.error_msg = ""
                db.session.commit()
        # 等待结束后把任务重新放回队列
        self._task_queue.put(task_pk)

    def _download_with_account(
        self,
        task_pk: int,
        account: Account,
        sid: str,
        sname: str,
        artists: str,
        pl_id: int | None,
        pl_name: str,
        level: str,
        write_meta: bool,
        write_lyric: bool,
        switch_on_fail: bool,
        prefer_non_vip: bool = False,
        fee: int = 0,
        tried: set[int] | None = None,
        quality_fallback: bool = True,
        md5_dedup: bool = True,
        abort_check=None,
    ) -> None:
        """用指定账号下载一首歌

        Args:
            switch_on_fail: True=接力模式（失败时切换下一个账号重试），False=轮询模式（失败直接标记）
            prefer_non_vip: 是否优先非VIP账号
            fee: 歌曲费用类型（1=VIP歌曲）
            tried: 本次接力链路已尝试的账号 ID 集合（递归透传，防止无限切换）
            quality_fallback: 目标档取不到流时是否沿音质链向低档回退
            md5_dedup: 下载完成后是否做 MD5 内容去重（回退与库内重复的文件）
            abort_check: 用户中止检查回调（暂停/删除任务）；递归换号时透传同一个，
                保证始终针对同一任务判断。为 None 时按 task_pk 自行构造
        """
        tried = tried if tried is not None else set()
        tried.add(account.id)
        if abort_check is None:
            abort_check = self._download_abort_check(task_pk)
        client = self._get_client_for_account(account)
        logger.info("下载 [%s - %s] 使用账号: %s", artists, sname, account.name)

        def try_next_account(why: str) -> bool:
            """接力模式：换下一个同平台可用账号重下本任务（排除本链路已尝试账号）

            Returns:
                True=已换号并完成递归处理（调用方直接 return）；
                False=轮询模式或无可换账号（调用方继续走终态逻辑）
            """
            if not switch_on_fail:
                return False
            next_acc = self._account_selector.switch_to_next(
                account.id, prefer_non_vip, fee,
                platform=account.platform or "netease", exclude=tried)
            if not next_acc or next_acc.id == account.id:
                return False
            logger.info("账号 %s %s，切换到 %s 重试", account.name, why, next_acc.name)
            self._download_with_account(task_pk, next_acc, sid, sname, artists, pl_id, pl_name,
                                        level, write_meta, write_lyric, switch_on_fail=True,
                                        prefer_non_vip=prefer_non_vip, fee=fee, tried=tried,
                                        quality_fallback=quality_fallback,
                                        md5_dedup=md5_dedup,
                                        abort_check=abort_check)
            return True

        # 中止检查点（取流前）：get_song_url_with_fallback 可能沿音质链多次往返，
        # 且 provider 内部无取消钩子，先消费一次中止请求让暂停响应更及时
        if abort_check():
            self._consume_abort(task_pk)
            return

        # 获取下载链接（quality_fallback 开启时沿音质链逐档回退，取实际生效档）
        if quality_fallback:
            url_info, actual_level = client.get_song_url_with_fallback(str(sid), level)
        else:
            url_info_list = client.get_song_urls([str(sid)], level=level)
            url_info = url_info_list[0] if url_info_list else {}
            actual_level = level
        url = url_info.get("url")

        # 试听片段禁止下载：网易云 freeTrialInfo 命中时 url 非空但仅片段，
        # 视同取流失败处理（换更高权益账号可能拿到完整音源）；
        # QQ/酷狗 is_trial 恒为 False，不受影响
        if not url or url_info.get("is_trial"):
            # 失败原因分类（诊断字段经 _transform 透传）：
            # err 非空=接口/鉴权级失败；code=-110=真无音源；is_trial=试听片段
            err = url_info.get("err") or ""
            code = url_info.get("code")
            if err:
                reason = f"取流失败[{err}]"
            elif code == -110:
                reason = "无音源（已下架或版权限制）"
            elif url_info.get("is_trial"):
                reason = "试听片段（会员未生效或权益不足）"
            else:
                reason = "无可用音源"
            if code == -110 and not err:
                # 无音源与账号/音质均无关：换号重试无意义，直接终态
                self._mark_failed(task_pk, sid, sname, artists, pl_id, pl_name,
                                  reason, account_id=account.id, platform=account.platform)
                return
            # 接力模式：切换下一个账号（限定同平台账号池，排除已尝试过的账号）
            if try_next_account(f"失败({reason})"):
                return
            self._mark_failed(task_pk, sid, sname, artists, pl_id, pl_name,
                              f"{reason}（已尝试 {len(tried)} 个账号）", account_id=account.id, platform=account.platform)
            return

        # 音质降级防破坏保护（TASK-04a）：磁盘已有更高音质的 success 交付文件时，
        # 阻止本次更低档位的流覆盖它——force 重下绕过了 _find_delivered_song 拦截，
        # 同扩展名场景（hires/lossless 同为 .flac、128/320 同为 .mp3）目标文件
        # 存在但大小不符会触发下载器"原子替换"，静默删掉旧的高音质文件。
        # 位置在取流成功判定之后：取流失败时无覆盖风险，保留原有换号/失败语义；
        # 非 force 路径走到这里必然"文件已丢失"（文件在盘的已被拦截），
        # should_block_downgrade 对其天然放行，规则无需区分 force。
        with self.app.app_context():
            existing_song = Song.query.filter_by(
                id=str(sid), platform=account.platform, status="success").first()
            kind = db.session.query(DownloadTask.kind).filter(
                DownloadTask.pk == task_pk).scalar()
            if kind == "upgrade":
                # 升级任务（UPG-01）：本次档位须严格高于已有文件，同级重下只会白耗额度
                block, why = should_skip_upgrade(existing_song, actual_level,
                                                 quality_key=getattr(client, "quality_key", None))
            else:
                block, why = should_block_downgrade(existing_song, actual_level)

        if block and kind == "upgrade":
            # 当前账号拿不到更高档位：接力模式换下一个账号再取流（取流不计额度，
            # 高权益账号可能拿得到）；轮询模式或已无可换账号才终态 skipped
            if try_next_account(f"取不到更高音质({actual_level})"):
                return
            why = f"{why}（已尝试 {len(tried)} 个账号）"

        if block:
            # 不下载、不写盘、不动 Song；任务终态 skipped（保护性跳过，
            # 非失败，不走 _mark_failed）。skipped 不在 ACTIVE_TASK_STATUSES，
            # 自动从活跃列表消失；历史 tab 经 _history_row 展示 why 文案
            with self.app.app_context():
                cur = db.session.get(DownloadTask, task_pk)
                if cur is not None and cur.status == "paused":
                    # 与 _mark_failed 同款守卫：暂停请求恰好落在判定与写库之间时
                    # 以 paused 为准（paused 可继续，skipped 是终态）
                    return
                if cur is not None:
                    cur.status = "skipped"
                    cur.progress = 100
                    cur.error_msg = why
                    db.session.commit()
            logger.info("%s - %s 保护性跳过（任务 pk=%s → skipped）：%s",
                        artists, sname, task_pk, why)
            return

        # 只有有 url 时才取扩展名和大小
        ext = url_info.get("ext", "mp3")
        size = url_info.get("size")

        # 中止检查点（元数据前）：_fetch_meta_with_retry 内部含重试与 sleep，
        # 在此抢一次判断可把暂停的最坏延迟从"多次重试"压到"单次请求"
        if abort_check():
            self._consume_abort(task_pk)
            return

        # 获取歌曲详情与歌词（空结果瞬时重试兜底）
        meta, lyric, tlyric = _fetch_meta_with_retry(client, str(sid), write_lyric)
        cover_url = meta.get("cover_url", "")
        album_name = meta.get("album", "")
        duration_ms = meta.get("duration_ms", 0)
        year = meta.get("year", "")

        # 歌名权威化：详情接口的 title 是纯歌名（酷狗歌单上游 name 为
        # 「歌手 - 歌名」合并串，实测 /krm/audio 返回纯歌名），非空时
        # 覆盖任务记录——文件名/标签/Song 入库随之统一（零额外请求，
        # 详情本来就要取封面；QQ 无单曲详情接口时 title 为空自然回退）
        if (meta.get("title") or "").strip():
            sname = meta["title"].strip()

        # 关键字段守门：权威曲名为空 = 上游脏数据（解析层已把 null 归一为 ""）。
        # 判失败而非静默兜底：在下载历史留一条明确记录，优于产出
        # 「未知歌手 - 未知歌曲.mp3」这类无名文件。
        # 位置必须在 meta 标题覆盖之后：此处 sname 才是最终落盘/入库用名；
        # 且每次重试都会重新拉 /song/detail，上游恢复后手动重试即可成功。
        # 传 sname or "" / artists or ""：语义明确（真正的数据防御在 _mark_failed 入口归一）。
        if not (sname or "").strip():
            self._mark_failed(task_pk, sid, sname or "", artists or "",
                              pl_id, pl_name, "上游返回值为空，下载失败",
                              account_id=account.id, platform=account.platform)
            return

        # 主歌手 = 第一个歌手（下载子目录）。优先任务记录的 artists
        # （三平台均含全部歌手；分隔符不统一：网易云/QQ 用 '/'，酷狗
        # 搜索链路用 '、'，故按 [/、] 拆分），取不到回退 meta.artist
        # （酷狗为 '、' 连接的全部歌手，同样拆第一个），再回退 群星
        # （QQ 无单曲详情接口时 meta 为空占位，不回退会全落 群星/）
        _source_artists = artists or (meta.get("artist") or "")
        primary_artist = re.split(r"[/、]", _source_artists)[0].strip() \
            if _source_artists.strip() else ""
        primary_artist = sanitize_filename(primary_artist) if primary_artist else "群星"

        # 下载文件（文件名保留全部歌手：build_filename(artists, sname)；
        # filename_include_album 开启时附加专辑名，同歌手同名不同版本
        # 不再生成同名文件互相冲突/被同名跳过误判为已下载。
        # 三个设置均由 _get_downloader 在 app context 内读出带回——
        # 本函数运行于 worker 线程，context 已在 _process_task 内退出，
        # 此处不可再裸调 Setting.get）
        downloader, include_album, dir_layout = self._get_downloader()

        # 子目录：artist = /歌手/（旧版结构）；artist_album = /歌手/专辑 (年份)/。
        # 专辑名缺失（单曲/EP）用歌名当专辑目录——各平台单曲的专辑字段通常
        # 就等于歌名，取不到专辑数据时同样成立。(年份) 仅 artist_album 模式
        # 附加，用于区分同名不同版本的专辑/EP；存量迁移目录无年份（Song 表
        # 不存年份），与新下载的带年份目录共存
        if dir_layout == "artist_album":
            album_dir = (album_name or "").strip() or sname
            if (year or "").strip():
                album_dir = f"{album_dir} ({year.strip()})"
            sub_dir = f"{primary_artist}/{album_dir}"
            # 专辑目录内文件名为「歌名-歌曲ID」：目录已承载歌手/专辑信息，
            # 歌曲ID 平台内唯一，天然消除一切同名冲突（含同专辑同名曲、
            # 同名不同版本 EP），可视为文件名层面的终极去重
            filename = (f"{sanitize_filename(sname)}-{sanitize_filename(str(sid))}"
                        f".{(ext or 'mp3').lower()}")
        else:
            sub_dir = primary_artist
            filename = build_filename(artists, sname, ext, album_name if include_album else "")

        # 路径超长截断保护：artist_album 文件名尾部即「-歌曲ID」，截断时保留
        # 该后缀避免同名曲混淆；artist 布局文件名不含 ID，无需保护
        protected_suffix = f"-{sanitize_filename(str(sid))}" if dir_layout == "artist_album" else ""

        last = {"pct": -1, "ts": 0.0}

        def progress_cb(downloaded: int, total: int | None) -> None:
            if not total:
                return
            now = time.time()
            pct = int(downloaded * 100 / total)
            # 进度变化 ≥1% 或距上次写库 ≥0.5s 时更新（配合前端 0.5s 轮询）
            if pct - last["pct"] >= 1 or now - last["ts"] >= 0.5:
                last["pct"] = pct
                last["ts"] = now
                with self.app.app_context():
                    t = db.session.get(DownloadTask, task_pk)
                    if t:
                        t.progress = min(99, pct)
                        t.account_id = account.id
                        db.session.commit()

        try:
            outcome = downloader.download(
                url=url,
                sub_dir=sub_dir,
                filename=filename,
                expected_size=size,
                progress_callback=progress_cb,
                abort_check=abort_check,
                protected_suffix=protected_suffix,
            )
        except DownloadAborted as e:
            # 用户暂停/删除：正常控制流。不改任务状态、不计失败，
            # delete 时清理残留文件，pause 时保留 .part 供断点续传
            self._consume_abort(task_pk, e.part_path)
            return
        except OSError as e:
            logger.error("下载 %s - %s 时 [Errno %d]: %s", artists, sname, e.errno or 0, e)
            self._mark_failed(task_pk, sid, sname, artists, pl_id, pl_name,
                              f"下载异常 [Errno {e.errno}]: {e}", account_id=account.id, platform=account.platform)
            return

        path = outcome.path if outcome else None
        # produced=False 表示命中"目标已存在且大小相符"提前返回，
        # 该文件早于本次任务就存在，删除任务时不得删除它
        produced = outcome.produced if outcome else False

        if not path:
            if try_next_account("下载失败"):
                return
            self._mark_failed(task_pk, sid, sname, artists, pl_id, pl_name,
                              _describe_download_failure(downloader, len(tried)),
                              account_id=account.id, platform=account.platform)
            return

        # 写入元数据
        # write_meta 与 write_lyric 是两个独立开关，各自透传给 write_tags、
        # 在写入器内部各管各的字段块：元数据（标题/封面/音轨…）只受
        # write_meta 约束，歌词只受 write_lyric 约束。此前整个 write_tags 被
        # write_meta 单点门控，导致只勾「嵌入歌词」不勾「写入元数据」时歌词
        # 永远进不了文件；且 write_lyric 在落盘阶段从未被引用（它只作用于
        # _fetch_meta_with_retry 的取词门控）。
        if write_meta or write_lyric:
            write_tags(
                path,
                {
                    "title": sname,
                    "artist": artists,
                    "album": album_name,
                    "year": year,
                    "cover_url": cover_url,
                    "lyric": lyric,
                    "tlyric": tlyric,
                    "track_no": meta.get("track_no", 0),
                    "disc_no": meta.get("disc_no", 0),
                    "albumartist": meta.get("albumartist", ""),
                },
                write_lyric=write_lyric,
                write_meta=write_meta,
            )

        # 标记成功（记录 account_id 用于额度统计）
        with self.app.app_context():
            # 删除竞态终检：上面的 write_tags 含封面下载与标签写入，耗时可达
            # 数秒，期间任务行可能已被 delete_task 删除。此时若照常入库，会产生
            # "幽灵 success 记录"——下载历史（以 download_tasks 为数据源）里
            # 看不到它，却通过歌曲去重阻断该歌重新下载。
            # 放在同一事务内把窗口从"秒级"压到"毫秒级"（残余 TOCTOU 见方案 B11）
            gone = db.session.get(DownloadTask, task_pk) is None
            if gone or self._abort.get(task_pk) == "delete":
                # gone=True 说明任务行已消失（删除已提交），此时本次产出的文件
                # 必然是孤儿，default_reason 传 delete 才能把它清掉
                self._consume_abort(task_pk, path if produced else None,
                                    default_reason="delete" if gone else "pause")
                return

            # 声音内容去重（v0.9.0.0）：声音部分与库内已有文件完全一致时回退本次下载。
            # 仅对 produced=True（本次真实写盘）生效——produced=False 是命中
            # 已存在文件提前返回，它本身就是库内文件，无需再查。
            # 回退动作：删新文件 → 清理本次新建的空目录（专辑/歌手层，逐层
            # 尝试 rmdir，非空自然保留）→ 任务终态 skipped（与音质保护 skip
            # 同款历史呈现，原因文案带命中对象）→ 本次 Song 记录指向库内已有
            # 文件（否则无 success 记录会让下次歌单同步再次下载同一首，
            # 形成"下载→回退→再下载"的额度浪费循环）
            if produced and md5_dedup:
                dup = _find_md5_duplicate(path, Path(downloader.output_dir))
                if dup is not None:
                    cur = db.session.get(DownloadTask, task_pk)
                    if cur is not None and cur.status == "paused":
                        # 与保护性跳过同款守卫：暂停恰好落在判定与写库之间时
                        # 以 paused 为准（paused 可继续，skipped 是终态）；
                        # 文件留给暂停→继续流程接管
                        return
                    matched = Song.query.filter_by(
                        file_path=str(dup), status="success").first()
                    try:
                        path.unlink()
                    except OSError as e:
                        logger.warning("MD5 去重回退：删除本次文件失败 %s: %s", path, e)
                    root = Path(downloader.output_dir).resolve()
                    parent = path.parent
                    for _ in range(2):   # artist_album 两层（专辑+歌手）；artist 布局第二层即根
                        try:
                            if parent == root or root not in parent.resolve().parents:
                                break
                            parent.rmdir()   # 目录非空抛 OSError，保留
                        except OSError:
                            break
                        parent = parent.parent
                    hit_label = (
                        f"《{matched.name} - {matched.artists}》[{matched.platform}]"
                        if matched else f"库内文件 {dup.name}"
                    )
                    why = (f"声音内容与库内重复（MD5 一致）：命中{hit_label}，"
                           "本次下载已回退，复用库内文件")
                    Song.query.filter_by(id=sid, platform=account.platform,
                                         status="failed").delete()
                    db.session.merge(Song(
                        id=sid,
                        platform=account.platform,
                        name=sname,
                        artists=artists or "",
                        album=album_name or "",
                        duration_ms=duration_ms or 0,
                        quality=(matched.quality if matched else actual_level) or actual_level,
                        file_path=str(dup),
                        file_size=dup.stat().st_size if dup.exists() else 0,
                        playlist_id=pl_id,
                        source_name=pl_name or "",
                        status="success",
                        account_id=account.id,
                        downloaded_at=datetime.now(),
                    ))
                    task = db.session.get(DownloadTask, task_pk)
                    if task is not None:
                        task.status = "skipped"
                        task.progress = 100
                        task.account_id = account.id
                        task.error_msg = why
                        if task.song_name != sname:
                            task.song_name = sname
                    db.session.commit()
                    logger.info("MD5 去重命中，已回退本次下载: %s - %s，命中 %s（任务 pk=%s → skipped）",
                                artists, sname, dup, task_pk)
                    return

            Song.query.filter_by(id=sid, platform=account.platform, status="failed").delete()
            song = Song(
                id=sid,
                platform=account.platform,
                name=sname,
                artists=artists or "",
                album=album_name or "",
                duration_ms=duration_ms or 0,
                quality=actual_level,
                file_path=str(path),
                file_size=path.stat().st_size if path.exists() else 0,
                playlist_id=pl_id,
                source_name=pl_name or "",
                status="success",
                account_id=account.id,
                # 显式写入：merge 到已有 success 行（force 重下/音质升级）时列
                # default 不生效，旧时间会让本次下载漏计月/小时额度
                downloaded_at=datetime.now(),
            )
            db.session.merge(song)

            task = db.session.get(DownloadTask, task_pk)
            if task:
                task.status = "done"
                task.progress = 100
                task.account_id = account.id
                # 下载时刻音质/文件快照：/api/songs 以任务行为准回放本次
                # 下载的 quality/file_path/file_size，避免同一首歌重下覆盖
                # 唯一 Song 记录后，N 条历史行全显示最新音质。与 Song 构造处
                # 同款写法；同时覆盖"真实写盘"与"命中已存在文件（produced=
                # False）"两条路径——跳过路径反映本次确认的文件。失败路径
                # （_mark_failed）与歌单同步 skipped 行不写，quality 留空默认值
                task.quality = actual_level
                task.file_path = str(path)
                task.file_size = path.stat().st_size if path.exists() else 0
                # 同步权威歌名（下载历史显示；歌单任务原名可能是合并串）
                if task.song_name != sname:
                    task.song_name = sname
                db.session.commit()

            # 登记进本地文件索引（下载历史显示「文件在库」，不必等扫描）。
            # 下载本身已提交成功，登记失败只记警告，不能把完成的任务拖成失败
            if path.exists():
                try:
                    register_downloaded_file(path, account.platform, str(sid))
                except Exception as e:
                    db.session.rollback()
                    logger.warning("下载完成登记索引失败 %s: %s", path, e)
            logger.info("任务完成: %s - %s (账号: %s)", artists, sname, account.name)

    def _mark_failed(
        self,
        task_pk: int,
        sid: str,
        name: str,
        artists: str,
        pl_id: int | None,
        pl_name: str,
        reason: str,
        account_id: int | None = None,
        platform: str = "netease",
    ) -> None:
        """标记任务为失败，并记录到 songs 表

        Args:
            platform: 平台标识，默认 netease
        """
        # 入口归一（单点防御全部调用方）：song_name 列可为 NULL，而 Song.name /
        # Song.artists 都是 NOT NULL——None 会在下面 merge(Song(...)) 处抛
        # IntegrityError，且异常早于 task.status="failed"，使任务停在 downloading
        # 且无失败记录。此处收敛后，任何调用方传 None（含 task.song_name 为 NULL
        # 的 _mark_failed_by_pk 转发路径）都安全。
        name = name or ""
        artists = artists or ""
        # platform 是 Song 复合主键一部分（NOT NULL）、source_name 列可 NULL：
        # None 会在 merge(Song(...)) 抛 IntegrityError，且异常早于
        # task.status="failed"，使任务永久卡在 downloading 且无失败记录
        pl_name = pl_name or ""
        platform = platform or "netease"
        with self.app.app_context():
            # 用户的暂停请求可能恰好落在「本例已注定失败」与「写库」之间：
            # 此时以 paused 为准，songs 失败记录与任务行都不写，保持两者一致。
            # 任务不会被卡死：失败路径已清掉 .part，用户点「继续」即重新下载
            cur = db.session.get(DownloadTask, task_pk)
            if cur is not None and cur.status == "paused":
                logger.info("任务 %s 已处于暂停状态，跳过失败标记（%s）", task_pk, reason)
                return
            # 按 (id, platform) 查询（N1 复合主键后天然防跨平台撞号）：
            # 已有 success 记录时不覆盖（跳过 delete + merge），只更新任务行
            existing = Song.query.filter_by(id=sid, platform=platform).first()
            if existing is None or existing.status != "success":
                Song.query.filter_by(id=sid, platform=platform).delete()
                song = Song(
                    id=sid,
                    platform=platform,
                    name=name,
                    artists=artists,
                    playlist_id=pl_id,
                    source_name=pl_name,
                    status="failed",
                    error_msg=reason,
                    account_id=account_id,
                )
                db.session.merge(song)

            task = db.session.get(DownloadTask, task_pk)
            if task:
                task.status = "failed"
                task.error_msg = reason
                task.account_id = account_id
                db.session.commit()
            logger.warning("任务失败: %s - %s (%s)", artists, name, reason)

    def _mark_failed_by_pk(self, task_pk: int, reason: str) -> None:
        with self.app.app_context():
            task = db.session.get(DownloadTask, task_pk)
            if not task:
                return
            sid = task.song_id
            sname = task.song_name
            artists = task.artists
            pl_id = task.playlist_id
            pl_name = task.playlist_name
            account_id = task.account_id
            platform = task.platform or "netease"
        self._mark_failed(task_pk, sid, sname, artists, pl_id, pl_name, reason, account_id=account_id, platform=platform)

    # ------------------------------------------------------------------
    # 用户任务控制接口（供 routes/api.py 调用）
    # ------------------------------------------------------------------
    def pause_task(self, pk: int) -> tuple[bool, str]:
        """暂停单个任务

        返回值 (是否成功, 面向用户的提示)。
        对"等待中"的任务只能在队列里保留 pk、等 worker 认领时跳过
        （queue.Queue 无删除指定元素的能力）；对"下载中"的任务则靠
        _abort 登记让下载循环在下一个分块退出。
        """
        # 必须先登记再去改库：worker 并发认领时，若先改库后登记，
        # 认领后的分块循环可能抢在登记之前完成首次判断而漏掉中止
        self._mark_abort(pk, "pause")
        with self.app.app_context():
            task = db.session.get(DownloadTask, pk)
            if not task:
                self._clear_abort(pk)
                return False, "任务不存在"
            if task.status not in RUNNABLE_TASK_STATUSES:
                self._clear_abort(pk)
                return False, f"任务当前状态（{task.status}）不可暂停"
            # progress 刻意保留：让用户看到任务停在哪里；
            # error_msg 清空：原提示（如"小时限额已满，等待恢复后自动继续"）
            # 在暂停后已不成立，留着会误导
            DownloadTask.query.filter(DownloadTask.pk == pk).update(
                {"status": "paused", "error_msg": ""}, synchronize_session=False)
            db.session.commit()
        logger.info("任务已暂停: pk=%s", pk)
        return True, "已暂停"

    def resume_task(self, pk: int) -> tuple[bool, str]:
        """继续（恢复）单个已暂停任务

        会顺带解除全局暂停标记：用户点「继续」就是想让它跑，
        否则会出现"点了继续但任务纹丝不动"的困惑。
        """
        with self.app.app_context():
            task = db.session.get(DownloadTask, pk)
            if not task:
                return False, "任务不存在"
            if task.status != "paused":
                return False, f"任务当前状态（{task.status}）不可继续"
            task.status = "pending"
            task.error_msg = ""
            task.progress = 0
            db.session.commit()
        # 顺序要求：必须先清中止标记再入队，否则 worker 立即取到任务时
        # 仍会看到残留标记而再次中止
        self._clear_abort(pk)
        with self._control_lock:
            self._pause_all = False
        self._task_queue.put(pk)
        logger.info("任务已继续: pk=%s", pk)
        return True, "已继续"

    def prioritize_task(self, pk: int) -> tuple[bool, str]:
        """优先下载：把等待中的任务排到其它等待中的歌前面

        不打断正在下载的那首。多首优先时按点击顺序，先点的先下；
        已经优先过的再点一次，位置不变。
        """
        # 第 1 步：只有等待中的任务能优先
        with self.app.app_context():
            task = db.session.get(DownloadTask, pk)
            if not task:
                return False, "任务不存在"
            if task.status != "pending":
                return False, f"任务当前状态（{task.status}）不可优先下载"
        # 第 2 步：排到优先列表末尾（已在列表里就不动）
        with self._control_lock:
            if pk not in self._next_pks:
                self._next_pks.append(pk)
        logger.info("任务已设为优先: pk=%s", pk)
        return True, "已设为优先"

    def delete_task(self, pk: int) -> tuple[bool, str]:
        """删除单个任务

        正在下载的任务会被中止，其残留 .part 由 worker 收尾清理；
        接口本身不等 worker 结束（避免 HTTP 请求被长时间阻塞）。
        """
        with self.app.app_context():
            task = db.session.get(DownloadTask, pk)
            if not task:
                return False, "任务不存在"
            status = task.status
            if status not in ACTIVE_TASK_STATUSES:
                return False, f"任务已结束（{status}），无需删除"
            if status == "downloading":
                # 登记删除原因：worker 中止后会删掉 .part（暂停则保留）
                self._mark_abort(pk, "delete")
            else:
                # 未在传输：清掉暂停时留下的登记，避免注册表泄漏
                self._clear_abort(pk)
            DownloadTask.query.filter(DownloadTask.pk == pk).delete(synchronize_session=False)
            db.session.commit()
        # 删掉的歌不算这一批「已完成」，直接从这一批里去掉（总数跟着减）。
        # 也从优先下载里去掉：SQLite 会复用已删除行的 pk，留着会让新任务被误插队
        with self._control_lock:
            self._batch_pks.discard(pk)
            if pk in self._next_pks:
                self._next_pks.remove(pk)
        logger.info("任务已删除: pk=%s (原状态 %s)", pk, status)
        return True, "已删除任务"

    def pause_all(self) -> int:
        """暂停全部在途任务，返回受影响数量"""
        with self._control_lock:
            self._pause_all = True
        with self.app.app_context():
            pks = [r[0] for r in db.session.query(DownloadTask.pk).filter(
                DownloadTask.status.in_(RUNNABLE_TASK_STATUSES)).all()]
            for p in pks:
                # 逐一登记而不是只登记"当前正在下载的那个"：与「暂停全部」
                # 并发的 worker 可能正处于「认领状态 → 进入传输」的窗口内，
                # 此刻它尚未成为"当前任务"，只登记一个会漏掉它 —— 表现为
                # 界面显示已暂停、文件却仍在下载
                self._mark_abort(p, "pause")
            if pks:
                DownloadTask.query.filter(DownloadTask.pk.in_(pks)).update(
                    {"status": "paused"}, synchronize_session=False)
                db.session.commit()
        logger.info("已暂停全部任务：%d 个", len(pks))
        return len(pks)

    def resume_all(self) -> int:
        """继续全部已暂停任务，返回受影响数量"""
        with self._control_lock:
            self._pause_all = False
        with self.app.app_context():
            pks = [r[0] for r in db.session.query(DownloadTask.pk).filter(
                DownloadTask.status == "paused").order_by(DownloadTask.created_at).all()]
            if pks:
                DownloadTask.query.filter(DownloadTask.pk.in_(pks)).update(
                    {"status": "pending", "progress": 0, "error_msg": ""},
                    synchronize_session=False)
                db.session.commit()
        for pk in pks:
            self._clear_abort(pk)
            self._task_queue.put(pk)
        logger.info("已继续全部任务：%d 个", len(pks))
        return len(pks)

    def is_globally_paused(self) -> bool:
        """全局暂停标记（内存态，不跨进程重启保留）"""
        with self._control_lock:
            return self._pause_all

    # ------------------------------------------------------------------
    # 状态查询
    # ------------------------------------------------------------------
    def get_active_tasks(self, page: int = 1, per_page: int | None = None) -> list[dict]:
        """在途任务（pending + downloading + paused），按实际下载顺序排

        顺序：正在下的在最前，然后是优先的（按点击顺序），其余按加入顺序。
        per_page 为 None 时返回全部；否则只返回第 page 页。
        """
        with self.app.app_context():
            with self._control_lock:
                next_pks = list(self._next_pks)
            # 第 1 步：排序键。正在下的 0，点过优先还在等的 1，其余 2
            is_prioritized = DownloadTask.pk.in_(next_pks) & (DownloadTask.status == "pending")
            rank = case(
                (DownloadTask.status == "downloading", 0),
                (is_prioritized, 1),
                else_=2,
            )
            order = [rank]
            # 优先的按点击顺序（没有优先的歌时不需要这一列）
            if next_pks:
                click_order = case({pk: i for i, pk in enumerate(next_pks)},
                                   value=DownloadTask.pk, else_=0)
                order.append(click_order)
            order += [DownloadTask.created_at, DownloadTask.pk]

            # 第 2 步：查当前页
            query = DownloadTask.query.filter(
                DownloadTask.status.in_(ACTIVE_TASK_STATUSES)
            ).order_by(*order)
            if per_page is not None:
                query = query.offset((page - 1) * per_page).limit(per_page)
            tasks = query.all()

            # 第 3 步：关联账号名（一次查询建映射，避免逐任务查账号）
            acc_ids = {t.account_id for t in tasks if t.account_id}
            names = dict(db.session.query(Account.id, Account.name).filter(
                Account.id.in_(acc_ids)).all()) if acc_ids else {}
            result = []
            for t in tasks:
                d = t.to_dict()
                d["account_name"] = names.get(t.account_id)
                # 已点过「优先下载」、还在等待的，下载页显示「优先」
                d["prioritized"] = t.pk in next_pks and t.status == "pending"
                result.append(d)
            return result

    def get_task_summary(self) -> dict:
        """在途任务的汇总，给全站 2 秒一次的状态轮询用

        返回内容和在途任务数量无关，只有几个数：
            counts        各状态数量 {pending, downloading, paused}
            total         在途任务总数
            has_active    有没有没暂停的在途任务（导航栏和下载条用）
            paused_all    是否处于「暂停全部」
            downloading   正在下的那首 {pk, platform, song_id, song_name, artists, progress}，没有为 None
            batch_done / batch_total  这一批已完成数和总数
            failed_count  失败记录数（只计 kind=normal，和下载记录页失败重试栏口径一致）
        """
        with self.app.app_context():
            # 第 1 步：各状态数量
            counts = {status: 0 for status in ACTIVE_TASK_STATUSES}
            rows = db.session.query(DownloadTask.status, func.count(DownloadTask.pk)).filter(
                DownloadTask.status.in_(ACTIVE_TASK_STATUSES)
            ).group_by(DownloadTask.status).all()
            for status, n in rows:
                counts[status] = n

            # 第 2 步：正在下的那首
            current = DownloadTask.query.filter_by(status="downloading").first()
            downloading = None
            if current:
                downloading = {
                    "pk": current.pk,
                    "platform": current.platform,
                    "song_id": current.song_id,
                    "song_name": current.song_name,
                    "artists": current.artists,
                    "progress": current.progress,
                }

            # 第 3 步：整批进度要全部在途任务的 pk
            active_pks = [pk for (pk,) in db.session.query(DownloadTask.pk).filter(
                DownloadTask.status.in_(ACTIVE_TASK_STATUSES))]
            failed_count = DownloadTask.query.filter_by(status="failed", kind="normal").count()

        batch_done, batch_total = self.batch_counts(active_pks)
        return {
            "counts": counts,
            "total": len(active_pks),
            "has_active": counts["pending"] + counts["downloading"] > 0,
            "paused_all": self.is_globally_paused(),
            "downloading": downloading,
            "batch_done": batch_done,
            "batch_total": batch_total,
            "failed_count": failed_count,
        }

    def batch_counts(self, active_pks: list[int]) -> tuple[int, int]:
        """这一批的（已完成数, 总数）。

        每次查活跃任务时调用：把当前活跃任务并进这一批；活跃任务为空说明
        这一批结束，清空重来。已完成 = 这一批里已经不在活跃列表里的任务
        （下完、失败、跳过或被删都算）。
        """
        with self._control_lock:
            # 第 1 步：队列空了，这一批结束
            if not active_pks:
                self._batch_pks = set()
                return 0, 0
            # 第 2 步：并入当前活跃任务，再数已经离开队列的
            self._batch_pks |= set(active_pks)
            total = len(self._batch_pks)
            done = total - len(active_pks)
            return done, total

    def refresh_schedule(self) -> None:
        self._refresh_schedule()
