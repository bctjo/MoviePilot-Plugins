"""Vertex RSS 管理。完整订阅配置仅在当前请求内用于原样回写。"""
from hashlib import md5, sha256
import re
from urllib.parse import urlsplit

from app.sdk.network import RequestUtils

from .core import DataError, label


def http_url(value, *, base=False):
    url = str(value or "").strip()
    try:
        parts = urlsplit(url)
        if (parts.scheme in ("http", "https") and parts.hostname and parts.username is None
                and not parts.fragment and not (base and parts.query) and parts.port != 0
                and not re.search(r"[\s\\\x00-\x1f]", url)):
            return url.rstrip("/") if base else url
    except ValueError:
        pass
    raise DataError("请填写有效的 Vertex 服务地址" if base else "RSS 链接无效，请填写完整的 HTTP(S) 地址")


def feed_key(urls):
    """只保存链接摘要，防止同一 ID 改给其它用户后被旧任务停用。"""
    if not isinstance(urls, list) or not urls or not all(isinstance(url, str) for url in urls):
        return None
    return sha256("\0".join(urls).encode()).hexdigest()


def valid_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value))


def alias_key(item):
    """对应 Vertex 中文界面的别名升序。数字、汉字、拉丁字母分组，常用汉字按拼音排列。"""
    def char_key(char):
        if "\u4e00" <= char <= "\u9fff":
            return 1, char.encode("gb2312", errors="replace")
        return (2 if char.isalpha() else 0), char
    return tuple(map(char_key, item["title"].casefold()))


class Vertex:
    def __init__(self, config):
        self.base = http_url(config.get("vertex_url"), base=True)
        cookie = str(config.get("vertex_cookie") or "").strip()
        self.username = str(config.get("vertex_username") or "").strip()
        self.password = config.get("vertex_password")
        if not cookie and not (self.username and self.password):
            raise DataError("请配置 Vertex 用户名和密码，或填写会话 Cookie")
        self.login = not cookie
        self.client = RequestUtils(headers={"Accept": "application/json", "Content-Type": "application/json"},
                                   cookies=cookie or None, use_session=True, timeout=10, verify=True)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.client.close()

    def _request(self, path, body=None):
        try:
            url = self.base + "/api/" + path
            res = (self.client.get_res(url, allow_redirects=False) if body is None else
                   self.client.post_res(url, json=body, allow_redirects=False))
            if res is None:
                raise DataError("Vertex 无响应，请检查地址和网络")
            if res.status_code in (401, 403):
                raise DataError("Vertex 登录已失效，请检查登录信息")
            if res.status_code != 200:
                raise DataError(f"Vertex 返回 HTTP {res.status_code}")
            payload = res.json()
        except DataError:
            raise
        except Exception:
            raise DataError("Vertex 请求失败或响应格式错误") from None
        if not isinstance(payload, dict) or payload.get("success") is not True:
            if path == "user/login":
                raise DataError("Vertex 登录失败，请检查账号密码，开启两步验证时请使用 Cookie")
            raise DataError("Vertex 拒绝请求，请检查登录信息和任务状态")
        return payload.get("data")

    def tasks(self):
        if self.login:
            # 与 Vertex WebUI 的登录协议一致。
            self._request("user/login", {"username": self.username,
                                         "password": md5(self.password.encode()).hexdigest()})
            self.login = False
        data = self._request("rss/list")
        if not isinstance(data, list):
            raise DataError("Vertex 未返回 RSS 任务列表")
        tasks = {}
        for item in data:
            if (not isinstance(item, dict) or not valid_id(item.get("id")) or item["id"] in tasks
                    or not isinstance(item.get("enable"), bool)):
                raise DataError("Vertex RSS 任务 ID 或状态异常")
            tasks[item["id"]] = item
        return tasks

    def options(self):
        options = [{"value": task["id"], "title": label(task.get("alias")) or task["id"],
                    "enabled": task["enable"], "feed": feed_key(task.get("rssUrls"))}
                   for task in self.tasks().values()]
        return sorted(options, key=alias_key)

    def change(self, task_id, url, expected_feed, cancelled):
        """修改接口覆盖整条记录，每次写入前重新取值，写后重新核对。"""
        task = self.tasks().get(task_id)
        if not task:
            raise DataError("任务不存在，请重新绑定")
        enable = bool(url)
        if not enable and expected_feed and feed_key(task.get("rssUrls")) != expected_feed:
            raise DataError("订阅链接已变更或尚未应用，未停用，请核对")
        if task["enable"] == enable and (not enable or task.get("rssUrls") == [url]):
            return "已启用" if enable else "已停用"
        updated = dict(task, enable=enable)
        if enable:
            updated["rssUrls"] = [url]
            updated.pop("rssUrl", None)
        if cancelled():
            raise DataError("配置已更改或检查停止，未提交")
        self._request("rss/modify", updated)
        saved = self.tasks().get(task_id)
        if not saved or saved["enable"] != enable or (enable and saved.get("rssUrls") != [url]):
            raise DataError("写入后状态未确认，请核对")
        return "已替换并启用" if enable else "已停用"


def prepare_changes(config, submitted, tasks):
    """绑定按 ID 独占。表单里的新链接只进入本次运行的待处理列表。"""
    owners, changes = {}, {}
    for task in tasks:
        slot, ids = task["slot"], task["vertex_ids"]
        if not ids:
            continue
        if not isinstance(ids, list) or not all(valid_id(i) for i in ids):
            raise DataError(f"任务 {slot}：请重新选择 Vertex RSS 任务")
        prefix = f"task_{slot}_"
        common = str(submitted.get(prefix + "rss_url") or "").strip()
        url = http_url(common) if common else None
        feeds = config[prefix + "vertex_feeds"] or {}
        if not isinstance(feeds, dict):
            raise DataError(f"任务 {slot}：请重新绑定 Vertex RSS 任务")
        config[prefix + "vertex_feeds"] = {i: feeds[i] for i in ids if i in feeds}
        for task_id in ids:
            if task_id in owners:
                raise DataError(f"任务 {slot} 和 {owners[task_id]} 绑定了同一条 RSS，请先解除旧绑定或暂停旧任务")
            owners[task_id] = slot
            if url:
                changes[task_id] = url
                config[prefix + "vertex_feeds"][task_id] = feed_key([url])
    return changes
