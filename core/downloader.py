"""歌曲下载器模块

负责：
- 文件名清洗与生成
- 断点续传下载（HTTP Range）
- 失败重试
- 已存在文件跳过
- 协作式中断（用户暂停/删除任务）

注意：下载去重改由数据库（models.Song）处理，本模块只负责文件下载本身。
"""

import logging
import re
import threading
import time
from pathlib import Path
from typing import Callable, NamedTuple

import requests

logger = logging.getLogger(__name__)

# 中止检查回调：返回 True 表示调用方要求立即中止本次下载
AbortCheck = Callable[[], bool]


class DownloadAborted(Exception):
    """用户主动中止下载（暂停 / 删除任务）

    刻意继承 Exception 而非 IOError/OSError：download() 内部对
    OSError / RequestException / 裸 Exception 都有"记日志 + 进重试"的
    处理分支，误继承会让中止被吞掉并最终返回 None（被上层判为下载失败）。

    part_path 指向当前未完成的 .part 临时文件：暂停时调用方保留它以便
    后续 Range 续传，删除任务时调用方负责清理。
    """

    def __init__(self, part_path: Path):
        super().__init__("下载已被用户中止")
        self.part_path = part_path


class _TransferCheckError(IOError):
    """传输完成后的大小校验失败（走重试，按网络类失败记 WARNING）"""


class DownloadOutcome(NamedTuple):
    """下载结果

    produced: True  = 本次调用真正写盘（传输完成后临时文件覆盖目标）
              False = 命中"目标已存在且大小相符"提前返回，未做任何写入

    overwrote: 仅 produced=True 时有意义。True 表示本次替换了一个下载前
        就已存在的文件（大小不符重下 / overwrite 模式）；False 表示目标
        在本次调用前不存在。produced=False（跳过分支）时恒为 False。

    区分二者的原因：提前返回时 path 指向的是调用前就已存在于磁盘上的
    文件，并非本次任务的产物。调用方若要"删除任务时一并清理产物"，
    必须只在 produced=True 时删除，否则会误删用户既有文件。
    """

    path: Path
    produced: bool
    overwrote: bool = False


class SizeMismatchError(_TransferCheckError):
    """文件实际大小小于预期（上游直链为截断/试听音源）

    继承 _TransferCheckError：和原来一样按网络类失败记日志并重试。
    expected / actual 供上层区分「大小不足」与其他失败。
    """

    def __init__(self, expected: int, actual: int):
        super().__init__(f"文件大小不匹配: 期望 {expected}, 实际 {actual}")
        self.expected = expected
        self.actual = actual


_INVALID_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')
_CONTROL_CHARS = re.compile(r"[\x00-\x1f]")

# Windows 保留设备名（大小写不敏感）
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def sanitize_filename(name: str, max_len: int = 80) -> str:
    """清洗文件名：去除非法字符、首尾空格、限制长度"""
    name = _INVALID_CHARS.sub("_", name)
    name = _CONTROL_CHARS.sub("", name)
    name = name.strip().strip(".")
    # 检查 Windows 保留名
    if name.upper() in _WINDOWS_RESERVED:
        name = "_" + name
    if len(name) > max_len:
        name = name[:max_len].rstrip()
    return name or "未知"


def _fit_path(path: Path, max_path_len: int = 240, protected_suffix: str = "") -> Path:
    """如果路径超过 Windows MAX_PATH 限制（260），自动截断文件名

    Args:
        path: 目标路径
        max_path_len: 最大允许路径长度（默认 240，留 20 字符安全余量）
        protected_suffix: 截断保护后缀。非空且文件主名以其结尾时，截断只
            削前部、保留该后缀（如唯一标识 "-12345"），避免截断把尾部
            标识削掉后不同歌曲截成同名文件互相覆盖

    Returns:
        调整后的路径（如无超长则原样返回）
    """
    full = str(path)
    if len(full) <= max_path_len:
        return path

    parent = path.parent
    name = path.name
    stem = path.stem
    suffix = path.suffix

    parent_len = len(str(parent)) + 1
    available = max_path_len - parent_len - len(suffix)

    if available <= 10:
        logger.warning("路径目录部分过长，无法截断文件名: %s", full)
        return path

    # 截断保护：主名以 protected_suffix 结尾时剥离后缀，只截前部，
    # 截完拼回；剥离后剩余预算不足时放弃截断（走下方"返回原路径"分支）
    tail_len = 0
    if protected_suffix and stem.endswith(protected_suffix):
        tail_len = len(protected_suffix)

    if len(stem) > available:
        if tail_len:
            budget = available - tail_len
            if budget <= 10:
                logger.warning(
                    "路径目录部分过长，保护后缀 %r 占用后文件名预算不足，放弃截断: %s",
                    protected_suffix, full,
                )
                return path
            stem = stem[:budget].rstrip() + protected_suffix
        else:
            stem = stem[:available].rstrip()
        truncated = parent / (stem + suffix)
        logger.info("路径过长，截断文件名: %s -> %s", name, truncated.name)
        return truncated

    # 目录部分已占满可用长度、文件名无需截断，但 full 仍超限（父目录本身过长）：
    # 无日志时下游 open() 抛的 OSError 无法归因到"路径过长"，故此处补告警
    logger.warning("路径仍超过 %d 字符上限且无法通过截断文件名解决: %s",
                   max_path_len, full)
    return path


def build_filename(artist: str, title: str, ext: str, album: str = "") -> str:
    """生成文件名：歌手 - 歌名.ext；专辑非空时为 歌手 - 歌名 [专辑].ext

    专辑参与命名：同歌手同名不同版本（录音室/Live/翻唱）仅靠「歌手 - 歌名」
    无法区分，会生成同名文件互相覆盖，或被"同名已存在跳过"误判为已下载
    """
    artist = sanitize_filename(artist) if artist else "未知歌手"
    title = sanitize_filename(title) if title else "未知歌曲"
    name = f"{artist} - {title}"
    if album and album.strip():
        name = f"{name} [{sanitize_filename(album)}]"
    return f"{name}.{(ext or 'mp3').lower()}"


class Downloader:
    """文件下载器，支持断点续传与重试"""

    def __init__(
        self,
        output_dir: str | Path,
        chunk_size: int = 64 * 1024,
        max_retries: int = 3,
        timeout: int = 30,
        overwrite: bool = False,
        max_total_seconds: int = 900,
        idle_timeout: int = 60,
    ):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.chunk_size = chunk_size
        self.max_retries = max_retries
        self.timeout = timeout
        self.overwrite = overwrite
        # 兜底保护：单首下载总时长上限 + 无数据空闲上限，防 CDN 慢速/静默拖死任务
        self.max_total_seconds = max_total_seconds
        self.idle_timeout = idle_timeout
        # download() 重试耗尽返回 None 时的末次异常；成功/提前返回/被中止时为 None。
        # 每次 download() 入口重置。实例按次新建（task_manager._get_downloader），
        # 单 worker 线程使用，无并发共享。
        self.last_error: Exception | None = None

    def _safe_get(self, url: str, headers: dict) -> requests.Response:
        """带 DNS 挂起保护的 GET 请求

        requests 的 timeout 只覆盖 TCP 连接与读取，不覆盖 DNS 解析
        （socket.getaddrinfo 会无限阻塞）。这里把请求放入 daemon 线程，
        外层等待 timeout + 10s，超时视为 DNS/连接挂起并抛 requests.Timeout，
        避免单首歌"永久下载中"拖死整个下载队列。
        """
        box: dict = {}
        done = threading.Event()

        def run() -> None:
            try:
                box["resp"] = requests.get(url, headers=headers, stream=True, timeout=self.timeout)
            except Exception as e:  # 任何异常都回传主流程处理
                box["err"] = e
            finally:
                done.set()

        t = threading.Thread(target=run, daemon=True)
        t.start()
        # 等待 timeout + 10s：请求本身耗时已含 TCP timeout，多出的 10s 用于 DNS 解析
        if not done.wait(self.timeout + 10):
            raise requests.Timeout(f"请求超时（>{self.timeout + 10}s，可能 DNS 解析挂起）: {url}")
        if "err" in box:
            raise box["err"]
        return box["resp"]

    def target_path(self, sub_dir: str | None, filename: str,
                    protected_suffix: str = "") -> Path:
        base = self.output_dir
        if sub_dir:
            # 支持多级子目录（dir_layout=artist_album 时为 "歌手/专辑"）：
            # 必须逐段清洗——整体 sanitize 会把 "/" 替换成 "_" 压平为一级
            for seg in sub_dir.split("/"):
                if seg.strip():
                    base = base / sanitize_filename(seg)
            base.mkdir(parents=True, exist_ok=True)
        path = base / filename
        # 路径长度保护：自动截断过长的文件名（protected_suffix 透传，
        # 保证截断保留尾部标识）
        path = _fit_path(path, protected_suffix=protected_suffix)
        return path

    def download(
        self,
        url: str,
        sub_dir: str | None,
        filename: str,
        expected_size: int | None = None,
        progress_callback=None,
        abort_check: AbortCheck | None = None,
        protected_suffix: str = "",
    ) -> DownloadOutcome | None:
        """下载文件到指定子目录，支持断点续传

        Args:
            url: 音频文件直链
            sub_dir: 子目录（歌单名），None 表示根目录
            filename: 目标文件名
            expected_size: 预期文件大小（字节），用于校验
            progress_callback: 可选的进度回调 callback(downloaded_bytes, total_bytes)
            abort_check: 可选的中止检查回调，返回 True 时立即抛出
                DownloadAborted 并保留 .part（供断点续传）；默认 None = 不可中断
            protected_suffix: 路径过长截断时的保护后缀，透传给 target_path()
                与 .part 临时文件的截断，保证两者截断结果主名一致

        Returns:
            DownloadOutcome（path 为下载完成的文件路径，produced 表示是否本次写盘）；
            失败返回 None（末次原因见 self.last_error）

        Raises:
            DownloadAborted: abort_check 返回 True。此为正常控制流，
                不是错误，调用方不得计入重试与失败统计。
        """
        self.last_error = None
        try:
            target = self.target_path(sub_dir, filename, protected_suffix=protected_suffix)

            if target.exists() and not self.overwrite:
                if expected_size is not None:
                    if abs(target.stat().st_size - expected_size) > 1024:
                        logger.warning("文件已存在但大小不符，重新下载: %s", target.name)
                    else:
                        logger.info("跳过已存在: %s", target.relative_to(self.output_dir))
                        # produced=False：该文件并非本次调用产出（可能早于本次任务存在）
                        return DownloadOutcome(target, False)
                elif target.stat().st_size <= 1024:
                    # 无 expected_size 可校验：≤1024 字节的既有文件视为可疑
                    # （0 字节空文件/残缺残留），与"大小不符"同理走重下
                    logger.warning(
                        "文件已存在但大小可疑（%d 字节，无 expected_size 可校验），"
                        "重新下载: %s", target.stat().st_size, target.name,
                    )
                else:
                    logger.info("跳过已存在: %s", target.relative_to(self.output_dir))
                    return DownloadOutcome(target, False)

            # 检查路径长度，防止临时文件路径溢出
            tmp = target.with_suffix(target.suffix + ".part")
            if len(str(tmp)) > 260:
                logger.warning("临时文件路径过长(%d字符)，尝试截断: %s", len(str(tmp)), tmp)
                # 透传同一 protected_suffix：.part 截断后主名与 target 一致
                tmp = _fit_path(tmp, max_path_len=250, protected_suffix=protected_suffix)

            resume_pos = tmp.stat().st_size if tmp.exists() else 0
        except OSError as e:
            logger.error(
                "下载 %s 预处理阶段失败 [Errno %d]: %s (路径: %s)",
                filename, e.errno or 0, e, filename,
            )
            self.last_error = e
            return None

        def _aborted() -> bool:
            """是否已被要求中止（abort_check 为空时恒为 False）"""
            return abort_check is not None and abort_check()

        for attempt in range(1, self.max_retries + 1):
            try:
                # 中止检查点①：重试循环入口。用户已放弃的任务不应再发起请求
                if _aborted():
                    raise DownloadAborted(tmp)

                headers = {}
                if resume_pos > 0:
                    headers["Range"] = f"bytes={resume_pos}-"

                # 中止检查点②：发起连接前（_safe_get 最长阻塞 timeout+10s，
                # 期间对外部信号无感知，故在其之前抢一次判断）
                if _aborted():
                    raise DownloadAborted(tmp)

                resp = self._safe_get(url, headers)
                if resp.status_code == 416:
                    # 416 表示 Range 越界（文件已完成或范围无效），需先关闭原连接，
                    # 再无 Range 重试，避免在此处重新赋值 resp 导致连接泄漏
                    resp.close()
                    resume_pos = 0
                    headers.pop("Range", None)
                    resp = self._safe_get(url, headers)

                try:
                    resp.raise_for_status()

                    total = int(resp.headers.get("Content-Length", 0))
                    if resume_pos > 0 and resp.status_code == 206:
                        total += resume_pos
                    mode = "ab" if resume_pos > 0 and resp.status_code == 206 else "wb"
                    if mode == "wb":
                        resume_pos = 0

                    downloaded = resume_pos
                    start_ts = time.monotonic()
                    last_activity = start_ts
                    with open(str(tmp), mode) as f:
                        for chunk in resp.iter_content(self.chunk_size):
                            # 中止检查点③：主中断点。64KB 分块粒度，
                            # 暂停/删除的响应延迟通常在 100ms 内
                            if _aborted():
                                raise DownloadAborted(tmp)
                            if chunk:
                                f.write(chunk)
                                downloaded += len(chunk)
                                if progress_callback:
                                    progress_callback(downloaded, total or None)
                            now = time.monotonic()
                            if chunk:
                                last_activity = now
                            # 兜底保护：无进度空闲 / 总时长超限立即中断本次尝试（走重试）
                            elif now - last_activity > self.idle_timeout:
                                raise requests.Timeout(
                                    f"下载空闲超过 {self.idle_timeout}s，中断本次尝试"
                                )
                            if now - start_ts > self.max_total_seconds:
                                raise requests.Timeout(
                                    f"下载总时长超过 {self.max_total_seconds}s，中断本次尝试"
                                )
                finally:
                    resp.close()

                actual = tmp.stat().st_size
                if expected_size and actual < expected_size - 1024:
                    raise SizeMismatchError(expected_size, actual)
                # 上限校验（#29）：actual 显著大于 expected（>1MB 容差，容忍
                # chunked/头部差异）说明上游返回了脏数据/劫持响应，拒绝落盘
                if expected_size and actual > expected_size + 1024 * 1024:
                    raise _TransferCheckError(f"文件大小超出预期: 期望 {expected_size}, 实际 {actual}")

                # overwrote：落盘前目标已存在（本次替换了既有文件，
                # 如大小不符重下 / overwrite 模式），供调用方审计
                overwrote = target.exists()
                tmp.replace(target)
                logger.info("下载完成: %s", target.relative_to(self.output_dir))
                # produced=True：本次调用真正完成了写盘
                return DownloadOutcome(target, True, overwrote)

            except DownloadAborted:
                # 必须置于最前：否则会被下面的 except Exception 捕获 →
                # 记日志 → 进入重试 → 最终 return None，用户的中止被当失败
                raise
            except (requests.RequestException, _TransferCheckError) as e:
                # 网络/校验类失败（可重试的常态）。必须先于 OSError 捕获：
                # RequestException 与 IOError 都是 OSError 子类，顺序反了会被
                # 当作本地文件错误以 ERROR + [Errno 0] 记录，误导排查
                logger.warning(
                    "下载 %s 第 %d/%d 次失败: %s",
                    filename, attempt, self.max_retries, e,
                )
                self.last_error = e
            except OSError as e:
                logger.error(
                    "下载 %s 第 %d/%d 次失败 [Errno %d]: %s (路径: %s)",
                    filename, attempt, self.max_retries, e.errno or 0, e, target,
                )
                self.last_error = e
            except Exception as e:
                logger.error(
                    "下载 %s 第 %d/%d 次失败 [未知异常]: %s (路径: %s)",
                    filename, attempt, self.max_retries, e, target,
                )
                self.last_error = e
            if tmp.exists():
                resume_pos = tmp.stat().st_size
                # 脏 .part 清理（#29）：残留明显超出预期大小（>1MB 容差）时
                # 丢弃续传从零重下，避免在劫持/错误响应的残留文件上继续追加
                if expected_size and resume_pos > expected_size + 1024 * 1024:
                    logger.warning("残留 .part 超出预期大小(%d > %d)，丢弃重下: %s",
                                   resume_pos, expected_size, tmp)
                    tmp.unlink(missing_ok=True)
                    resume_pos = 0
            if attempt < self.max_retries:
                # 中止检查点④：退避等待分段进行。整段 sleep(1.5*attempt) 会让
                # 暂停最多多等 4.5s（max_retries=3 时的最坏情况）
                backoff_end = time.monotonic() + 1.5 * attempt
                while time.monotonic() < backoff_end:
                    if _aborted():
                        raise DownloadAborted(tmp)
                    time.sleep(min(0.2, max(0.0, backoff_end - time.monotonic())))

        logger.error("下载失败，已达最大重试次数: %s", filename)
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        return None
