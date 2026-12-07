// 下载页：两个标签，「正在下载」放任务，「下载记录」放记录（一行一条）
//
// 依赖全局工具（app.js 先于本脚本加载）：api()（统一 APP_BASE/401/业务码，
// 默认 15s timeout，本页全部走默认）、showToast()、uiConfirm()（Promise 确认框，
// 替代原生 confirm）、get_quality_name()、fmtDateTime()、fmtSizeBytes()、
// window.PLATFORM_META。渲染全部由 Alpine 模板绑定（x-for/x-text），本文件
// 不拼任何 innerHTML（x-text 输出天然免转义）。
//
// 刷新策略：本页不自己轮询。全站状态轮询（app.js，本页调成 1 秒）每轮
// 发 md:queue-status 事件，带各状态数量和正在下的那首：
//   - 数量、正在下的那首或已完成数变了 → 重新拉当前这一页任务
//   - 都没变 → 只把正在下那首的进度写进列表，不发请求
// 任务列表分页（每页 50 首），队列再长也只拉一页。
// 重试/重新下载会创建新任务，对应操作成功后立即 loadTasks() 刷新任务区。

// 分页按钮窗口：prev + 首页 + 前省略号(cur-3>2) + 当前±2 + 后省略号(cur+3<pages-1)
// + 末页 + next；pages<=1 不渲染（与 ui.pagination 宏同型，任务和记录两处分页共用）
function pagerWindow(cur, pages) {
    if (!pages || pages <= 1) return [];
    const items = [
        { type: "prev", p: cur - 1, label: "\u00ab" },
        { type: "num", p: 1, label: "1" },
    ];
    if (cur - 3 > 2) items.push({ type: "gap", label: "\u2026" });
    const start = Math.max(2, cur - 2);
    const end = Math.min(pages - 1, cur + 2);
    for (let i = start; i <= end; i++) items.push({ type: "num", p: i, label: String(i) });
    if (cur + 3 < pages - 1) items.push({ type: "gap", label: "\u2026" });
    items.push({ type: "num", p: pages, label: String(pages) });
    items.push({ type: "next", p: cur + 1, label: "\u00bb" });
    return items;
}

// 点分页按钮要不要翻页（省略号、到头的上一页/下一页、当前页都不翻）
function pagerTarget(it, cur, pages) {
    if (it.type === "gap") return null;
    if (it.type === "prev" && cur <= 1) return null;
    if (it.type === "next" && cur >= pages) return null;
    if (it.type === "num" && it.p === cur) return null;
    return it.p;
}

function historyPage() {
    // 状态徽章映射（任务区与历史表共用；paused 为 0.7.0 新增：用户暂停）
    const STATUS_META = {
        success:     { text: "成功",   cls: "ui-badge-success" },
        done:        { text: "完成",   cls: "ui-badge-success" },
        failed:      { text: "失败",   cls: "ui-badge-danger" },
        skipped:     { text: "已下载", cls: "ui-badge-muted" },
        downloading: { text: "下载中", cls: "ui-badge-info" },
        pending:     { text: "等待中", cls: "ui-badge-warning" },
        paused:      { text: "已暂停", cls: "ui-badge-warning" },
    };

    // 文件状态徽章映射（ORG-04）：file_state 由后端按本地音频文件索引派生，
    // 代表最近一次扫描时该路径的磁盘状态；仅 done（success）行携带，
    // null/缺字段 → fileStateMeta 返回 null（不渲染徽章，优雅降级）
    const FILE_STATE_META = {
        active:  { text: "文件在库", cls: "ui-badge-success" },
        trashed: { text: "已回收站", cls: "ui-badge-warning" },
        cleaned: { text: "已删除",   cls: "ui-badge-muted" },
        missing: { text: "文件不在", cls: "ui-badge-danger" },
        unknown: { text: "未入索引", cls: "ui-badge-muted" },
    };

    return {
        // 当前标签：run 正在下载 / his 下载记录（进页面时有任务就看正在下载）
        tab: "run",

        // ---- 任务区状态 ----
        tasks: [],               // 当前这一页的任务
        taskPage: 1,
        taskPages: 0,
        taskPerPage: 50,
        taskTotal: 0,            // 全部在途任务数（标签上的数字）
        counts: { pending: 0, downloading: 0, paused: 0 },   // 全部在途任务各状态数量
        pausedAll: false,        // 服务端全局暂停标记（随每轮状态校正）
        taskBusy: new Set(),     // 进行中的任务操作（"pk:action"），按钮防重
        allOpsBusy: false,       // 暂停全部/继续全部请求进行中
        _taskSig: "",            // 上次拉列表时的状态指纹，变了才重新拉

        // ---- 历史区状态 ----
        songs: [],
        total: 0,
        allTotal: 0,             // 不带筛选的记录总数（标签上的数字）
        page: 1,
        pages: 1,
        perPage: 20,
        statusFilter: "",
        keyword: "",
        loadingSongs: false,
        failedCount: 0,          // 库内失败记录总数（驱动失败重试栏显隐）
        checked: new Set(),      // 勾选行 pk（每次列表刷新后重置，与旧行为一致）
        deleting: null,          // 三选 Modal 目标：单删 {id,name,artists} / 批删 {ids:[pk]}
        failInfo: null,          // 失败原因弹窗内容 {name,artists,reason}
        redownloadBusy: null,    // 重新下载进行中的行 pk
        retryAllBusy: false,
        clearFailedBusy: false,

        // ---- 音质升级弹窗（UPG-04）----
        upPlatform: "netease",
        upLoading: false,
        upItems: [],             // 已加载的候选（分页追加）
        upTotal: 0,
        upTarget: "",            // 当前平台音质设置（候选判定基准）
        upRecent: null,          // 近 N 天升级结果计数 {done, skipped, failed, active}
        upCooldown: 7,
        upLimit: 100,            // 单次批量上限（服务端下发）
        upChecked: new Set(),    // 勾选的 song_id
        upBusy: false,

        // 防重入：上一次请求未返回时不并发，记下来回来后再拉一次
        _loadingTasks: false,
        _reloadTasks: false,

        // Alpine 组件初始化
        async init() {
            await this.loadTasks();
            // 没有任务时直接看下载记录
            if (!this.taskTotal) {
                this.tab = "his";
            }
            this.loadSongs();
            // 全站状态轮询在本页改成 1 秒一次，靠它的事件刷新任务区
            window.setTaskStatusInterval(1000);
            window.addEventListener("md:queue-status", (e) => this.onQueueStatus(e.detail));
        },

        // 状态指纹：数量、正在下的那首、这一批已完成数。任何一个变了，
        // 说明有任务进出队列或换了一首在下，当前页的内容就可能变了
        statusSig(s) {
            const c = s.counts;
            const cur = s.downloading ? s.downloading.pk : 0;
            return [c.pending, c.downloading, c.paused, cur, s.batch_done, s.paused_all].join(",");
        },

        // 全站轮询每轮的汇总：变了就重新拉当前页，没变只更新进度
        onQueueStatus(s) {
            if (this.statusSig(s) !== this._taskSig) {
                this.loadTasks();
                return;
            }
            if (!s.downloading) return;
            const t = this.tasks.find(x => x.pk === s.downloading.pk);
            if (t) t.progress = s.downloading.progress;
        },

        // ============================================================
        // 活跃任务区
        // ============================================================
        // kind=upgrade 的 skipped 是「没取到更高音质」而非「已下载」，单独文案
        statusMeta(status, kind) {
            if (kind === "upgrade" && status === "skipped") {
                return { text: "未升级", cls: "ui-badge-muted" };
            }
            return STATUS_META[status] || { text: status, cls: "ui-badge-muted" };
        },

        // done 行的文件状态徽章（file_state 缺失/非 success 行返回 null 不渲染）
        fileStateMeta(s) {
            if (!s || s.status !== "success" || !s.file_state) return null;
            return FILE_STATE_META[s.file_state] || null;
        },

        // 任务操作防重：Set 存 "pk:action"，操作中的按钮 is-loading
        taskOpBusy(pk, action) {
            return this.taskBusy.has(pk + ":" + action);
        },
        // 该任务有任意操作进行中 → 整行按钮禁用（与旧版行级禁用一致）
        taskLocked(pk) {
            for (const k of this.taskBusy) {
                if (k.startsWith(pk + ":")) return true;
            }
            return false;
        },

        // 全局按钮可用性按列表重算（与旧版一致）：
        // 暂停全部：无"可暂停"任务时禁用；继续全部：有已暂停任务或处于
        // 全局暂停态时启用（便于清除全局标记）
        // 正在下载标签上方的数量：下载中 / 等待中 / 已暂停（全部任务，不只这一页）
        countStatus(status) {
            return this.counts[status];
        },

        get canPauseAll() {
            return this.counts.pending + this.counts.downloading > 0;
        },
        get canResumeAll() {
            return this.counts.paused > 0 || this.pausedAll;
        },

        // 加载一页任务（不传 page 就是当前页）。Alpine 按 pk 键控 diff 渲染：
        // 服务端状态（暂停/继续、进度、错误信息）每次校正徽章与按钮——包括被
        // 「暂停全部」或另一浏览器页签改变的情况
        async loadTasks(page) {
            if (page) this.taskPage = page;
            // 上一次还没回来：记下来，等它回来再拉一次（翻页不会丢）
            if (this._loadingTasks) {
                this._reloadTasks = true;
                return;
            }
            this._loadingTasks = true;
            this._reloadTasks = false;
            try {
                const params = new URLSearchParams({ page: this.taskPage, per_page: this.taskPerPage });
                const data = await api("/api/tasks?" + params.toString());
                // 当前页的任务都走完了（比如最后一页下完了），退到还有任务的最后一页
                if (!data.data.length && data.pages > 0 && this.taskPage > data.pages) {
                    this._loadingTasks = false;
                    await this.loadTasks(data.pages);
                    return;
                }
                this.tasks = data.data;
                this.taskPages = data.pages;
                this.taskTotal = data.total;
                this.counts = data.counts;
                this.pausedAll = data.paused_all;
                this._taskSig = this.statusSig(data);
            } catch (e) {
                console.error("加载任务失败:", e);
            } finally {
                this._loadingTasks = false;
            }
            if (this._reloadTasks) await this.loadTasks();
        },

        // 单任务 暂停/继续/优先下载/删除（action: pause|resume|prioritize|delete；删除需确认）
        async taskAction(t, action) {
            if (this.taskLocked(t.pk)) return;
            if (action === "delete") {
                const ok = await uiConfirm({
                    title: "删除任务",
                    message: "确定删除该下载任务？\n正在下载的任务会立即停止，已下载的临时文件会被清理。",
                    confirmText: "删除",
                    danger: true,
                });
                if (!ok) return;
            }
            const key = t.pk + ":" + action;
            this.taskBusy.add(key);
            try {
                const data = action === "delete"
                    ? await api(`/api/tasks/${t.pk}`, { method: "DELETE" })
                    : await api(`/api/tasks/${t.pk}/${action}`, { method: "POST" });
                showToast(data.msg, "下载任务");
                await this.loadTasks();
            } catch (e) {
                showToast(e.message, "错误");
            } finally {
                this.taskBusy.delete(key);
            }
        },

        // 暂停全部：当前下载中的会立即停止，已下载部分保留（继续时断点续传）
        async pauseAll() {
            if (this.allOpsBusy) return;
            const ok = await uiConfirm({
                title: "暂停全部",
                message: "确定暂停全部下载任务？\n当前正在下载的任务会立即停止，已下载部分保留，继续时可断点续传。",
                confirmText: "暂停全部",
            });
            if (!ok) return;
            this.allOpsBusy = true;
            try {
                const data = await api("/api/tasks/pause-all", { method: "POST" });
                showToast(data.msg, "暂停");
                await this.loadTasks();     // 由 loadTasks 重算按钮可用性
            } catch (e) {
                showToast(e.message, "错误");
            } finally {
                this.allOpsBusy = false;
            }
        },

        // 继续全部（与旧语义一致：无确认）
        async resumeAll() {
            if (this.allOpsBusy) return;
            this.allOpsBusy = true;
            try {
                const data = await api("/api/tasks/resume-all", { method: "POST" });
                showToast(data.msg, "继续");
                await this.loadTasks();
            } catch (e) {
                showToast(e.message, "错误");
            } finally {
                this.allOpsBusy = false;
            }
        },

        // ============================================================
        // 下载历史
        // ============================================================
        async loadSongs(page) {
            if (page) this.page = page;
            if (this.loadingSongs) return;
            this.loadingSongs = true;
            try {
                const params = new URLSearchParams({ page: this.page, per_page: this.perPage });
                if (this.statusFilter) params.set("status", this.statusFilter);
                const kw = this.keyword.trim();
                if (kw) params.set("keyword", kw);
                const data = await api("/api/songs?" + params.toString());
                this.songs = data.data || [];
                this.total = data.total || 0;
                this.pages = data.pages || 1;
                // 标签上的总数不跟筛选变：没筛选时就是 total，筛选时另查一次
                if (!this.statusFilter && !kw) {
                    this.allTotal = this.total;
                } else {
                    const allData = await api("/api/songs?per_page=1");
                    this.allTotal = allData.total || 0;
                }
                // 勾选随刷新重置（与旧版每次加载后全不勾一致）
                this.checked = new Set();
                // 失败重试栏：只要库内存在失败记录就显示（不依赖当前筛选），
                // 让用户在任何视图下都能看到并处理失败记录。只计 kind=normal：
                // 升级失败不改动原成功记录，「全部重试」处理不了，计入会与
                // 实际重试数不符（升级失败的歌会重新出现在音质升级候选中）
                try {
                    const failedData = await api("/api/songs?status=failed&kind=normal&per_page=1");
                    this.failedCount = failedData.total || 0;
                } catch (_) {
                    this.failedCount = 0;   // 查询失败不影响主列表，默认隐藏
                }
            } catch (e) {
                showToast(e.message, "错误");
            } finally {
                this.loadingSongs = false;
            }
        },

        // 查询（关键词回车触发）
        search() {
            this.loadSongs(1);
        },

        // 点状态筛选片：立即生效
        setStatus(status) {
            if (status === this.statusFilter) return;
            this.statusFilter = status;
            this.loadSongs(1);
        },

        // 记录行第三行小字：平台 · 音质 · 大小 · 下载时间 · 来源歌单
        songMeta(s) {
            const parts = [];
            parts.push(this.platName(s));
            const quality = get_quality_name(s.quality);
            if (quality) parts.push(quality);
            if (s.file_size) parts.push(fmtSizeBytes(s.file_size));
            if (s.downloaded_at) parts.push(this.fmtSongTime(s.downloaded_at));
            if (s.playlist_name) parts.push(s.playlist_name);
            return parts.join(" · ");
        },

        // ---- 选择：全选与单选联动（半选态由模板 x-effect 驱动） ----
        get allChecked() {
            return this.songs.length > 0 && this.songs.every(s => this.checked.has(s.pk));
        },
        get checkedCount() {
            let n = 0;
            for (const s of this.songs) {
                if (this.checked.has(s.pk)) n++;
            }
            return n;
        },
        // 当前页勾选的 pk 数组（批量删除入参；pk 为 download_tasks 主键）
        get selectedPks() {
            return this.songs.filter(s => this.checked.has(s.pk)).map(s => s.pk);
        },
        toggleAll(on) {
            this.checked = on ? new Set(this.songs.map(s => s.pk)) : new Set();
        },
        toggleCheck(s, on) {
            if (on) this.checked.add(s.pk);
            else this.checked.delete(s.pk);
        },

        // ---- 分页：ui-pagination 组件类（窗口算法见文件头 pagerWindow） ----
        get pagerItems() {
            return pagerWindow(this.page, this.pages);
        },
        gotoPage(it) {
            const p = pagerTarget(it, this.page, this.pages);
            if (p) this.loadSongs(p);
        },
        get taskPagerItems() {
            return pagerWindow(this.taskPage, this.taskPages);
        },
        gotoTaskPage(it) {
            const p = pagerTarget(it, this.taskPage, this.taskPages);
            if (p) this.loadTasks(p);
        },

        // ---- 展示辅助 ----
        platName(s) {
            const meta = window.PLATFORM_META[s.platform];
            return (meta && meta.name) || s.platform_name || s.platform;
        },
        // 服务端 downloaded_at 已是 "YYYY-MM-DD HH:MM:SS" 显示格式：直接展示
        //（绕开部分内核不解析空格日期的问题）；其余形状交给 fmtDateTime
        fmtSongTime(v) {
            if (typeof v === "string" && /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(v)) return v;
            return fmtDateTime(v);
        },

        // ---- 失败原因弹窗 ----
        showFail(s) {
            this.failInfo = { name: s.name, artists: s.artists, reason: s.error_msg || "未知原因" };
            this.$store.modals.failReason = true;
        },

        // ---- 单条重试：song_id 字符串透传（QQ songmid 为非数字字符串，
        //      parseInt 会截断）；platform 一并提交（Song 为 (id, platform)
        //      复合主键，同 id 双平台并存时避免误重试） ----
        async retrySong(s) {
            try {
                const data = await api("/api/retry", {
                    method: "POST",
                    body: JSON.stringify({ song_ids: [String(s.id)], platform: s.platform || "" }),
                });
                showToast(data.msg, "重试");
                await this.loadTasks();     // 重试产生新任务：刷新任务区
                this.loadSongs(this.page);
            } catch (e) {
                showToast(e.message, "错误");
            }
        },

        // ---- 重新下载：快照档位已知时明确告知原档位与降档保护；快照为空
        //      （存量记录）退回原文案。仅文案不同：请求参数不变（force 语义不变） ----
        async redownload(s) {
            if (this.redownloadBusy !== null) return;
            const qName = get_quality_name(s.quality || "");
            const ok = qName
                ? await uiConfirm({
                    title: "重新下载",
                    message: `该记录为「${qName}」音质，将按当前设置重新下载？\n若实际取得音质低于已有文件，任务将自动跳过保护。`,
                    confirmText: "重新下载",
                })
                : await uiConfirm({
                    title: "重新下载",
                    message: `《${s.name}》已下载过，重新下载？`,
                    confirmText: "重新下载",
                });
            if (!ok) return;
            this.redownloadBusy = s.pk;
            try {
                // fee 未知按 VIP 传：VIP 账号能下免费歌，按免费传则 VIP 歌会被卡
                const data = await api("/api/discover/download-song", {
                    method: "POST",
                    body: JSON.stringify({
                        song_id: String(s.id), name: s.name, artists: s.artists,
                        fee: 1, platform: s.platform || "", force: true,
                    }),
                });
                showToast(data.msg, "重新下载");
                await this.loadTasks();     // 重新下载产生新任务
            } catch (e) {
                showToast(e.message, "错误");
            } finally {
                this.redownloadBusy = null;
            }
        },

        // ---- 删除单条：成功记录 → 三选 Modal（可选是否连音乐文件一起删）；
        //      失败/跳过记录无有效音乐文件 → 直接确认删除 ----
        async deleteSongClick(s) {
            if (s.status === "success") {
                this.deleting = { id: s.pk, name: s.name, artists: s.artists };
                this.$store.modals.delSong = true;
                return;
            }
            const ok = await uiConfirm({
                title: "删除记录",
                message: "确定删除这条记录？",
                confirmText: "删除",
                danger: true,
            });
            if (ok) await this.doDeleteSong(s.pk, false);
        },

        // 删除下载记录（deleteFile=true 时同时删除该记录指向的本地音乐文件）
        async doDeleteSong(pk, deleteFile) {
            try {
                const url = deleteFile ? `/api/songs/${pk}?delete_file=1` : `/api/songs/${pk}`;
                const data = await api(url, { method: "DELETE" });
                showToast(data.msg || "已删除", "删除");
                await this.loadSongs(this.page);    // 刷新当前页
            } catch (e) {
                showToast(e.message, "错误");
            }
        },

        // ---- 批量删除：含成功记录 → 三选 Modal；否则直接确认 ----
        async batchDeleteClick() {
            const pks = this.selectedPks;
            if (!pks.length) return;
            const hasSuccess = this.songs.some(s => this.checked.has(s.pk) && s.status === "success");
            if (hasSuccess) {
                this.deleting = { ids: pks };
                this.$store.modals.delSong = true;
                return;
            }
            const ok = await uiConfirm({
                title: "批量删除",
                message: `确定删除选中的 ${pks.length} 条记录？`,
                confirmText: "删除",
                danger: true,
            });
            if (ok) await this.doBatchDelete(pks, false);
        },

        async doBatchDelete(pks, deleteFile) {
            try {
                const data = await api("/api/songs/batch-delete", {
                    method: "POST",
                    body: JSON.stringify({ pks, delete_file: deleteFile }),
                });
                showToast(data.msg, "批量删除");
                await this.loadSongs(this.page);    // 刷新当前页
            } catch (e) {
                showToast(e.message, "错误");
            }
        },

        // 三选 Modal 按钮（deleting 目标：{id} 单删 / {ids} 批删）
        async delSongRecordOnly() {
            const t = this.deleting;
            this.deleting = null;
            this.$store.modals.delSong = false;
            if (!t) return;
            if (t.ids) await this.doBatchDelete(t.ids, false);
            else await this.doDeleteSong(t.id, false);
        },
        async delSongWithFile() {
            const t = this.deleting;
            this.deleting = null;
            this.$store.modals.delSong = false;
            if (!t) return;
            if (t.ids) await this.doBatchDelete(t.ids, true);
            else await this.doDeleteSong(t.id, true);
        },

        // ---- 失败重试栏 ----
        async retryAll() {
            if (this.retryAllBusy) return;
            const ok = await uiConfirm({
                title: "全部重试",
                message: "确定重试所有失败歌曲？",
                confirmText: "重试",
            });
            if (!ok) return;
            this.retryAllBusy = true;
            try {
                const data = await api("/api/retry", { method: "POST", body: JSON.stringify({}) });
                showToast(data.msg, "重试");
                await this.loadTasks();     // 全部重试产生新任务
            } catch (e) {
                showToast(e.message, "错误");
            } finally {
                this.retryAllBusy = false;
            }
        },

        // 清除所有失败记录：重置筛选到默认并刷新
        async clearFailed() {
            if (this.clearFailedBusy) return;
            const ok = await uiConfirm({
                title: "清除失败记录",
                message: "确定清除所有失败记录？此操作不可恢复，清除后这些歌曲可重新下载。",
                confirmText: "清除",
                danger: true,
            });
            if (!ok) return;
            this.clearFailedBusy = true;
            try {
                const data = await api("/api/songs/failed", { method: "DELETE" });
                showToast(data.msg, "清除");
                this.statusFilter = "";
                this.keyword = "";
                this.page = 1;
                this.perPage = 20;
                await this.loadSongs();
            } catch (e) {
                showToast(e.message, "错误");
            } finally {
                this.clearFailedBusy = false;
            }
        },

        // ============================================================
        // 音质升级（UPG-04）：候选清单 → 勾选 → 批量入队。判定口径为
        // 下载记录的交付档位；「实际规格」来自音乐整理的文件索引，仅作参考
        // ============================================================
        openUpgrade() {
            this.$store.modals.upgrade = true;
            this.loadUpgrade();
        },
        async loadUpgrade(append) {
            if (this.upLoading) return;
            this.upLoading = true;
            const offset = append ? this.upItems.length : 0;
            try {
                const qs = "platform=" + encodeURIComponent(this.upPlatform) + "&offset=" + offset + "&limit=200";
                const d = (await api("/api/upgrade/candidates?" + qs)).data;
                this.upItems = append ? this.upItems.concat(d.items) : d.items;
                if (!append) this.upChecked = new Set();
                this.upTotal = d.total;
                this.upTarget = d.target_level;
                this.upRecent = d.recent;
                this.upCooldown = d.cooldown_days;
                this.upLimit = d.batch_limit;
            } catch (e) {
                showToast(e.message, "错误");
            } finally {
                this.upLoading = false;
            }
        },
        // 目标档位在比较序外（杜比等）时后端返回空候选，前端给出原因
        get upTargetComparable() {
            return !["jyeffect", "dolby", "vivid", "sky", "ogg640"].includes(this.upTarget);
        },
        get upCheckedCount() {
            return this.upChecked.size;
        },
        get upAllChecked() {
            return this.upItems.length > 0 && this.upItems.every(it => this.upChecked.has(it.song_id));
        },
        upToggleAll(on) {
            this.upChecked = on ? new Set(this.upItems.map(it => it.song_id)) : new Set();
        },
        upToggle(it, on) {
            if (on) this.upChecked.add(it.song_id);
            else this.upChecked.delete(it.song_id);
        },
        // 一键选前 N 首（N=单次上限），大库下免得逐个勾
        upSelectFirst() {
            this.upChecked = new Set(this.upItems.slice(0, this.upLimit).map(it => it.song_id));
        },
        fmtSpec(sp) {
            if (!sp) return "未扫描";
            const ext = (sp.ext || "").toUpperCase();
            if (sp.lossless) {
                const parts = [];
                if (sp.bits_per_sample) parts.push(sp.bits_per_sample + "bit");
                if (sp.sample_rate) parts.push((sp.sample_rate / 1000).toFixed(1).replace(/\.0$/, "") + "kHz");
                return (ext + " " + parts.join("/")).trim();
            }
            return (ext + " " + (sp.bitrate_kbps ? sp.bitrate_kbps + "kbps" : "")).trim();
        },
        async submitUpgrade() {
            const n = this.upCheckedCount;
            if (!n || n > this.upLimit || this.upBusy) return;
            const ok = await uiConfirm({
                title: "音质升级",
                message: `将按当前设置（${get_quality_name(this.upTarget)}）重新下载选中的 ${n} 首歌曲，最多消耗 ${n} 次下载额度。\n` +
                         `取不到更高音质的歌曲会自动跳过、不覆盖原文件，${this.upCooldown} 天内不再列入候选。`,
                confirmText: "开始升级",
            });
            if (!ok) return;
            this.upBusy = true;
            try {
                const data = await api("/api/upgrade/enqueue", {
                    method: "POST",
                    body: JSON.stringify({ platform: this.upPlatform, song_ids: Array.from(this.upChecked) }),
                });
                showToast(data.msg, "音质升级");
                this.$store.modals.upgrade = false;
                await this.loadTasks();     // 升级产生新任务：刷新任务区
                this.loadSongs(this.page);
            } catch (e) {
                showToast(e.message, "错误");
            } finally {
                this.upBusy = false;
            }
        },
    };
}
