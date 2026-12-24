"""按用户和站点监控累计上传量，按独立周期通过 MP 通知渠道汇总进度。"""
from copy import deepcopy
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import ceil
import re
from threading import Event, Lock, RLock
from time import monotonic
from urllib.parse import urljoin, urlparse

from apscheduler.triggers.cron import CronTrigger
from app.sdk import scheduler as scheduler_sdk
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.network import RequestUtils
from app.sdk.plugin import _PluginBase
from app.db.oper.site import SiteOper
from app.schemas.types import MessageType

from .core import (TZ, DataError, initial_tb, label, notification_texts, parse_mteam_profile,
                   parse_nexus_profile, parse_tasks, progress, record_upload, task_defaults, upload_stats)
from .ui import config_form, details_page
from .vertex import Vertex, prepare_changes

DEFAULTS = {"enabled": False, "notify": True, "onlyonce": False, "check_cron": "*/15 * * * *", "notify_cron": "0 * * * *",
            "vertex_url": "", "vertex_username": "", "vertex_password": "", "vertex_cookie": "",
            **task_defaults()}
VERTEX_CACHE_SECONDS = 60
REQUEST_INTERVAL = 2
RETRY_DELAYS = (5, 10)
RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504}
MAX_RETRY_WAIT = 60
API_BASE = "https://api.m-team.cc/api"


class _RetryableRequestError(DataError):
    """仅临时网络失败进入重试，凭据和资料解析错误直接结束。"""
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class _CheckStopped(Exception):
    """停止当前查询，不把主动停止记成用户查询失败。"""


def _retry_after(response):
    raw = (getattr(response, "headers", None) or {}).get("Retry-After")
    if not isinstance(raw, str):
        return None
    try:
        if raw.strip().isdigit():
            return int(raw.strip())
        deadline = parsedate_to_datetime(raw)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        return max(0, ceil((deadline - datetime.now(timezone.utc)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None


def adapter_for(site):
    """馒头使用官方 API，其余选定站点使用 NexusPHP 资料页模板。"""
    host = (urlparse(str(site.url or "")).hostname or "").lower()
    return "mteam" if host in ("m-team.cc", "m-team.io") or host.endswith((".m-team.cc", ".m-team.io")) else "nexusphp"


class UploadProgressMonitor(_PluginBase):
    """填写初始上传量及任务总量，按本次任务计算进度。"""
    plugin_name = "上传量进度监控"
    plugin_desc = "监控上传量，管理 Vertex RSS，达标后自动停用关联任务。"
    plugin_icon = "https://raw.githubusercontent.com/bctjo/MoviePilot-Plugins/main/plugins.v3/uploadprogressmonitor/icon.png"
    plugin_version = "0.3.1"
    plugin_author = "bctjo"
    author_url = "https://github.com/bctjo"
    plugin_config_prefix = "uploadprogressmonitor_"
    plugin_order = 100
    auth_level = 1

    def __init__(self):
        super().__init__()
        self._lock, self._stop = Lock(), Event()
        self._config, self._tasks = deepcopy(DEFAULTS), []
        self._config_lock, self._changes = RLock(), {}
        self._invalidate_vertex_cache()
        self._config_error = self._notice = None

    def init_plugin(self, config=None):
        """重配不打断已启动的一轮；停用或重载会通知当前任务停止。"""
        with self._config_lock:
            self._configure(config or {})

    def _configure(self, supplied):
        current = {key: deepcopy(supplied.get(key, value)) for key, value in DEFAULTS.items()}
        self._config_error = self._notice = None
        changes = {}
        # 旧配置的 cron 同时控制检查和推送，保留之前的推送时间。
        if "notify_cron" not in supplied and supplied.get("cron"):
            current["notify_cron"] = supplied["cron"]
        submitted = any(key.endswith("_rss_url") and value for key, value in supplied.items())
        try:
            period = "检查"
            CronTrigger.from_crontab(current["check_cron"], timezone=TZ)
            if current["notify"]:
                period = "推送"
                CronTrigger.from_crontab(current["notify_cron"], timezone=TZ)
            tasks = parse_tasks(current)
            if submitted and not current["enabled"]:
                raise DataError("请启用插件后重新提交 RSS 链接")
            changes = prepare_changes(current, supplied, tasks)
            if submitted and not changes:
                raise DataError("请启用对应的监控任务并勾选 RSS 后重新提交链接")
            if current["enabled"] and not tasks:
                raise DataError("请至少添加一个完整且启用的监控任务")
        except DataError as error:
            tasks, self._config_error = [], str(error)
        except (ValueError, TypeError, AttributeError):
            tasks, self._config_error = [], f"{period}周期无效，请填写五位 cron 表达式"
        once = current["onlyonce"]
        current["onlyonce"] = False
        if once or submitted:
            # 立即移除一次性链接，防止插件重载、定时检查重复提交。
            if self.update_config(deepcopy(current)) is False:
                changes = {}
                self._config_error = "一次性配置清理失败，未执行，请重新保存"
        self._config, self._tasks, self._changes = current, tasks, changes
        self._invalidate_vertex_cache()
        if not self.get_state():
            self._stop.set()
        elif self._stop.is_set():
            self._stop = Event()
        self._clear_once_job()
        if self.get_state() and (once or changes or any(t["initial_bytes"] is None for t in tasks)):
            try:
                added = scheduler_sdk.add_plugin_once_job(self.__class__.__name__, "check_once", self.run_check,
                                                          "上传量立即检查", delay_seconds=3)
            except Exception as error:
                added = False
                logger.warning(f"上传量进度监控：一次性任务调度异常（{type(error).__name__}）")
            if not added:
                self._notice = "立即检查未能加入宿主调度器，请稍后重试"
                logger.warning("上传量进度监控：" + self._notice)
        elif self.get_state() and current["vertex_url"]:
            # 提前读取展示字段。调度器不可用时仍可在首次打开界面时获取。
            try:
                scheduler_sdk.add_plugin_once_job(self.__class__.__name__, "vertex_list", self._warm_vertex,
                                                  "读取 Vertex 任务列表", delay_seconds=1)
            except Exception as error:
                logger.warning(f"上传量进度监控：Vertex 列表预读未调度（{type(error).__name__}）")
        logger.info(f"上传量进度监控：配置已保存，启用={self.get_state()}，任务={len(tasks)}，推送={bool(current['notify'])}")
        if self._config_error:
            logger.warning("上传量进度监控：" + self._config_error)

    def get_state(self):
        return bool(self._config["enabled"] and not self._config_error)

    @staticmethod
    def get_command():
        return []

    def get_api(self):
        return []

    def get_service(self):
        """检查与推送分开调度，同一分钟先启动检查。"""
        if not self.get_state():
            return []
        services = [{"id": "UploadProgressMonitor.Check", "name": "上传量进度检查",
                     "trigger": CronTrigger.from_crontab(self._config["check_cron"], timezone=TZ),
                     "func": self.run_check, "kwargs": {}}]
        if self._config["notify"]:
            minute, hour, day, month, weekday = self._config["notify_cron"].split()
            services.append({"id": "UploadProgressMonitor.Notify", "name": "上传量进度推送",
                             "trigger": CronTrigger(minute=minute, hour=hour, day=day, month=month,
                                                    day_of_week=weekday, second=1, timezone=TZ),
                             "func": self.run_notify, "kwargs": {}})
        return services

    def stop_service(self):
        self._stop.set()
        self._clear_once_job()
        logger.info("上传量进度监控：停止请求已记录，当前网络请求结束后退出")

    def _clear_once_job(self):
        """宿主正在停止时，清理失败也不阻止插件记录停止信号。"""
        try:
            scheduler_sdk.remove_plugin_once_job(self.__class__.__name__, "check_once")
            scheduler_sdk.remove_plugin_once_job(self.__class__.__name__, "vertex_list")
        except Exception as error:
            logger.warning(f"上传量进度监控：一次性任务清理异常（{type(error).__name__}）")

    @staticmethod
    def _now():
        return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")

    def _persist(self, result, stage):
        result["stage"], result["updated_at"] = stage, self._now()
        self.save_data("last_result", result)
        logger.info("上传量进度监控：" + stage)

    @staticmethod
    def _html(response):
        """优先使用页面声明的编码，兼容 NexusPHP 的旧中文页面。"""
        content = getattr(response, "content", None)
        if isinstance(content, bytes):
            if len(content) > 5_000_000:
                raise DataError("用户详情页超过解析大小限制")
            match = re.search(br'charset\s*=\s*["\x27]?([A-Za-z0-9_-]+)', content[:4096], re.I)
            encoding = match.group(1).decode("ascii") if match else "utf-8"
            try:
                return content.decode(encoding)
            except (LookupError, UnicodeDecodeError):
                raise DataError("用户详情页编码无法识别") from None
        body = getattr(response, "text", None)
        if not isinstance(body, str):
            raise DataError("站点未返回有效的用户详情页")
        return body

    def _read_user(self, site, uid):
        """请求只查询资料，不跟随重定向，不记录凭据和原始页面。"""
        adapter = adapter_for(site)
        headers = {"User-Agent": site.ua or "MoviePilot/UploadProgressMonitor"}
        options = {"headers": headers, "proxies": settings.PROXY if site.proxy else None,
                   "timeout": 30, "verify": True}
        if adapter == "mteam":
            if not site.apikey:
                raise DataError("该馒头站点未配置 API Key")
            headers.update({"x-api-key": site.apikey, "Accept": "application/json"})
        else:
            parsed = urlparse(str(site.url or ""))
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise DataError("请在 MP 站点管理中配置有效的 HTTPS 站点地址")
            if not site.cookie:
                raise DataError("该站点未配置 Cookie，请先在 MP 站点管理中配置")
            options["cookies"] = site.cookie
            headers["Accept"] = "text/html"
        started = monotonic()
        logger.info(f"上传量进度监控：开始查询站点 ID {site.id}，UID {uid}（超时 30 秒）")
        try:
            client = RequestUtils(**options)
            response = (client.post_res(API_BASE + "/member/profile", params={"uid": uid}, allow_redirects=False)
                        if adapter == "mteam" else
                        client.get_res(urljoin(str(site.url).rstrip("/") + "/", "userdetails.php"),
                                       params={"id": uid}, allow_redirects=False))
        except OSError as error:
            raise _RetryableRequestError(f"网络请求异常（{type(error).__name__}）") from None
        except Exception as error:
            raise DataError(f"网络请求异常（{type(error).__name__}）") from None
        logger.info(f"上传量进度监控：站点 ID {site.id}，UID {uid}，HTTP {response.status_code if response is not None else '无响应'}，耗时 {monotonic() - started:.1f} 秒")
        if response is None:
            raise _RetryableRequestError("站点请求失败或超时")
        if response.status_code in RETRYABLE_HTTP:
            raise _RetryableRequestError(f"站点返回 HTTP {response.status_code}", _retry_after(response))
        if response.status_code != 200:
            raise DataError(f"站点返回 HTTP {response.status_code}，请检查地址、Cookie 或访问限制")
        if adapter == "nexusphp":
            return parse_nexus_profile(self._html(response), uid)
        try:
            payload = response.json()
        except ValueError:
            raise DataError("馒头 API 未返回有效 JSON") from None
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            raise DataError("馒头 API 拒绝请求，请检查该站点 API Key 和资料访问权限")
        return parse_mteam_profile(payload.get("data"), uid)

    def _read_user_with_retry(self, site, uid, stop):
        """每账号最多三次查询；等待可被本轮的停止信号打断。"""
        attempts = len(RETRY_DELAYS) + 1
        for attempt in range(1, attempts + 1):
            if stop.is_set():
                raise _CheckStopped()
            try:
                sample = self._read_user(site, uid)
            except _RetryableRequestError as error:
                if stop.is_set():
                    raise _CheckStopped() from None
                if error.retry_after is not None and error.retry_after > MAX_RETRY_WAIT:
                    raise DataError(f"{error}，站点要求等待 {error.retry_after} 秒，本轮不再重试") from None
                if attempt == attempts:
                    raise DataError(f"{error}（已尝试 {attempts} 次）") from None
                delay = max(RETRY_DELAYS[attempt - 1], error.retry_after or 0)
                logger.warning(f"上传量进度监控：站点 ID {site.id}，UID {uid}，{error}；{delay} 秒后重试（第 {attempt + 1}/{attempts} 次）")
                if stop.wait(delay):
                    raise _CheckStopped() from None
            else:
                if attempt > 1:
                    logger.info(f"上传量进度监控：站点 ID {site.id}，UID {uid}，重试成功（第 {attempt}/{attempts} 次）")
                return sample

    def run_check(self):
        """定时及立即检查只更新进度和 Vertex 状态。"""
        if not self.get_state() or not self._lock.acquire(blocking=False):
            logger.info("上传量进度监控：未启用、配置无效或已有任务运行，本次跳过")
            return
        with self._config_lock:
            tasks, config, stop = deepcopy(self._tasks), self._config, self._stop
        started = monotonic()
        result = {"status": "running", "rows": [], "total": len(tasks), "error": None,
                  "updated_at": self._now()}
        try:
            self._persist(result, "开始检查上传量")
            self._scan(result, tasks, stop, config)
        except DataError as error:
            result["error"] = str(error)
        except Exception as error:
            result["error"] = f"本轮任务异常（{type(error).__name__}）"
        finally:
            try:
                result["status"] = "stopped" if stop.is_set() else "failed" if result["error"] else "completed"
                result["elapsed_seconds"] = round(monotonic() - started, 1)
                if stop.is_set():
                    result["error"] = "本轮已停止，未检查的任务不计入已完成"
                self._persist(result, f"本轮结束，已检查 {len(result['rows'])}/{len(tasks)} 项，耗时 {result['elapsed_seconds']} 秒")
            finally:
                self._lock.release()

    def run_notify(self):
        """遇到检查进行中，等完整结果写入后再读。推送本身不访问站点或 Vertex。"""
        stop = self._stop
        with self._lock:
            if stop.is_set() or not self.get_state() or not self._config["notify"]:
                return
            result = self.get_data("last_result") or {}
            rows = result.get("rows") or []
            # 任务被移除、换人或修改目标后，等新一轮检查，避免发送旧账号数据。
            if (result.get("status") != "completed" or not rows or len(rows) != len(self._tasks)
                    or any(any(row.get(k) != v for k, v in task.items()) for row, task in zip(rows, self._tasks))):
                logger.info("上传量进度监控：暂无与当前任务匹配的完整结果，跳过推送")
                return
        try:
            messages = notification_texts(result)
            for index, message in enumerate(messages, 1):
                if stop.is_set() or not self._config["notify"]:
                    return
                self.post_message(mtype=MessageType.SiteMessage, title="上传量进度监控", text=message)
                logger.info(f"上传量进度监控：已提交 MP 进度汇总 {index}/{len(messages)}")
        except Exception as error:
            logger.warning(f"上传量进度监控：推送失败（{type(error).__name__}）")

    def _capture_initial(self, task, uploaded, config, stop):
        """在启用 RSS 之前持久化起点，后续沿用手填任务相同的计算和展示逻辑。"""
        with self._config_lock:
            if stop.is_set() or config is not self._config:
                raise DataError("配置已更改，本次未记录起点")
            prefix = f"task_{task['slot']}_"
            saved = dict(config, **{prefix + "initial": initial_tb(uploaded), prefix + "initial_unit": "TB"})
            tasks = parse_tasks(saved)
            if self.update_config(deepcopy(saved)) is False:
                raise DataError("初始上传量保存失败，未启用 RSS")
            config.update(saved)
            self._tasks = tasks
            task.update(next(item for item in tasks if item["key"] == task["key"]))

    def _sync_vertex(self, row, state, config, stop):
        """仅对本轮成功查询的用户执行联动，单条失败不影响上传量及其它任务。"""
        def cancelled():
            return stop.is_set() or config is not self._config

        if not row["vertex_ids"] or cancelled():
            return
        changes = self._changes
        feeds = config[f"task_{row['slot']}_vertex_feeds"]
        completed = row["status"] == "completed"
        done = state.setdefault("vertex_done", [])
        row["vertex"] = []
        pending = []
        for task_id in row["vertex_ids"]:
            if completed and task_id in done and task_id not in changes:
                row["vertex"].append(f"{task_id} 已处理")
            elif completed or task_id in changes:
                pending.append(task_id)
        if not pending:
            return
        try:
            with Vertex(config) as vertex:
                for task_id in pending:
                    if cancelled():
                        return
                    try:
                        # 上次写入可能已成功、但确认请求超时。达标后只允许核对链接并停用。
                        url = None if completed else changes.get(task_id)
                        action = vertex.change(task_id, url, feeds.get(task_id), cancelled)
                        changes.pop(task_id, None)
                        if completed:
                            done.append(task_id)
                        row["vertex"].append(f"{task_id} {action}")
                    except DataError as error:
                        row["vertex"].append(f"{task_id} 失败：{error}")
        except DataError as error:
            row["vertex"].append(f"联动失败：{error}")
        except Exception:
            row["vertex"].append("联动失败，请检查 Vertex 连接和任务配置")
        finally:
            # 不论写入结果是否确认，下一次打开页面都重新核对远端。
            with self._config_lock:
                if config is self._config:
                    self._invalidate_vertex_cache()
        logger.info("上传量进度监控：Vertex " + "，".join(row["vertex"]))

    def _scan(self, result, tasks, stop, config):
        """按任务绑定的站点逐人查询，一个用户失败不阻断其它用户。"""
        sites = {str(site.id): site for site in SiteOper().list_order_by_pri()}
        previous = self.get_data("last_success") or {}
        if not isinstance(previous, dict):
            previous = {}
        states = {task["key"]: previous[task["key"]] for task in tasks if task["key"] in previous}
        history = self.get_data("upload_history")
        if not isinstance(history, dict):
            history = {}
        history = {key: history[key] for key in states if key in history}
        for index, task in enumerate(tasks, 1):
            if stop.is_set() or (index > 1 and stop.wait(REQUEST_INTERVAL)):
                break
            site = sites.get(str(task["site_id"]))
            old = previous.get(task["key"], {})
            if not isinstance(old, dict):
                old = {}
            row = dict(task, site_name=label(site.name) if site else f"站点 ID {task['site_id']}",
                       status="error", error=None, checked_at=self._now())
            self._persist(result, f"正在查询 {index}/{len(tasks)}：{row['site_name']}，UID {task['uid']}")
            try:
                if site is None:
                    raise DataError("绑定站点不存在，请在任务配置中重新选择")
                sample = self._read_user_with_retry(site, task["uid"], stop)
                if task["initial_bytes"] is None:
                    self._capture_initial(task, sample["uploaded_bytes"], config, stop)
                    row.update(task)
                row.update(sample, checked_at=self._now())
                row.update(progress(sample, task["initial_bytes"], task["total_bytes"], task["target_bytes"]))
                if old.get("uploaded_bytes") is not None:
                    row["delta_bytes"] = sample["uploaded_bytes"] - old["uploaded_bytes"]
                    if row["delta_bytes"] < 0:
                        row["warning"] = "累计上传量较上次下降，请核实站点统计"
                same_goal = (old.get("initial_bytes") == task["initial_bytes"] and old.get("total_bytes") == task["total_bytes"])
                points = record_upload(row, old if same_goal else {}, history.get(task["key"]))
                history[task["key"]] = points
                row.update(upload_stats(points, row["remaining_bytes"]))
                row["completed_at"] = ((old.get("completed_at") if same_goal else None)
                                       or self._now()) if row["status"] == "completed" else None
                states[task["key"]] = {key: row.get(key) for key in ("username", "uploaded_bytes", "initial_bytes", "total_bytes", "completed_at")}
                state = states[task["key"]]
                state["checked_at"] = row["checked_at"]
                if same_goal and row["status"] == "completed":
                    state["vertex_done"] = [i for i in old.get("vertex_done", []) if i in task["vertex_ids"]]
                self._sync_vertex(row, state, config, stop)
            except _CheckStopped:
                break
            except DataError as error:
                row["status"] = "error"
                row["error"] = str(error)
            except Exception as error:
                row["status"] = "error"
                row["error"] = f"查询异常（{type(error).__name__}）"
            if row["status"] == "error" and old.get("uploaded_bytes") is not None:
                row.update(last_uploaded_bytes=old["uploaded_bytes"], last_success_at=old.get("checked_at", "—"))
            result["rows"].append(row)
            self.save_data("last_success", states)
            state_label = {"pending": "待完成", "completed": "已完成", "error": "查询失败"}[row["status"]]
            self._persist(result, f"已检查 {index}/{len(tasks)}：{row['site_name']}，UID {task['uid']}，{state_label}")
        # 较大的历史记录每轮只写一次，不放入详情或通知快照。
        self.save_data("upload_history", history)

    def _invalidate_vertex_cache(self):
        """替换读锁，使配置变更前发出的慢请求无法重新填入旧缓存。"""
        self._vertex_cache = None
        self._vertex_read_lock = Lock()

    def _warm_vertex(self):
        if self.get_state() and not self._stop.is_set():
            self._vertex_options()

    def _vertex_options(self):
        """两个页面只缓存非敏感列表字段，远程读写不占用配置锁。"""
        with self._config_lock:
            config, read_lock = self._config, self._vertex_read_lock
        if not config.get("vertex_url"):
            return [], None
        with read_lock:
            if read_lock is not self._vertex_read_lock:
                return [], "Vertex 状态已变更，请重新打开页面"
            cached = self._vertex_cache
            if cached and monotonic() < cached[0]:
                return deepcopy(cached[1]), None
            started = monotonic()
            try:
                with Vertex(config) as vertex:
                    options = vertex.options()
            except DataError as error:
                return [], str(error)
            except Exception:
                return [], "无法读取 Vertex RSS 任务，请检查连接配置"
            with self._config_lock:
                if read_lock is not self._vertex_read_lock:
                    return [], "Vertex 状态已变更，请重新打开页面"
                self._vertex_cache = monotonic() + VERTEX_CACHE_SECONDS, deepcopy(options)
            logger.info(f"上传量进度监控：已读取 {len(options)} 条 Vertex RSS，耗时 {monotonic() - started:.2f} 秒")
            return options, None

    def get_form(self):
        sites = []
        for site in SiteOper().list_order_by_pri():
            host = (urlparse(str(site.url)).hostname or "").lower()
            kind = "馒头 API" if adapter_for(site) == "mteam" else "Audiences" if host == "audiences.me" or host.endswith(".audiences.me") else "通用 NexusPHP"
            sites.append({"title": f"{label(site.name)} · {kind}", "value": str(site.id)})
        options, warning = self._vertex_options()
        defaults = deepcopy(DEFAULTS)
        defaults["notify_cron"] = self._config["notify_cron"]
        return config_form(sites, self._config_error or self._notice or warning, options, self._config), defaults

    def get_page(self):
        options, warning = self._vertex_options()
        if self._config.get("vertex_url") and not warning:
            live = {item["value"]: item for item in options}
            for task in self._tasks:
                feeds = self._config[f"task_{task['slot']}_vertex_feeds"]
                for task_id in task["vertex_ids"]:
                    if task_id not in live:
                        options.append({"value": task_id, "title": "任务不存在", "enabled": None, "note": "请重新绑定"})
                    elif task_id in self._changes:
                        live[task_id]["note"] = "等待替换"
                    elif feeds.get(task_id) and feeds[task_id] != live[task_id]["feed"]:
                        live[task_id]["note"] = "链接不符，请核对"
        return details_page(self.get_data("last_result") or {}, self._config_error or self._notice or warning,
                            options, self._tasks)
