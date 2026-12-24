"""宿主、HTTP、调度和通知边界均使用替身，不访问真实客户或站点。"""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
from threading import Event, Lock, RLock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import app.plugins.uploadprogressmonitor as module
from app.plugins.uploadprogressmonitor import DEFAULTS, UploadProgressMonitor
from app.plugins.uploadprogressmonitor.core import DataError, UNITS

TB = UNITS["TB"]


def task(slot=1, **overrides):
    values = {"visible": True, "enabled": True, "site_id": "10", "uid": "77", "initial": "0", "initial_unit": "TB", "total": "5", "total_unit": "TB", "label": "客户 A"}
    values.update(overrides)
    return {f"task_{slot}_{key}": value for key, value in values.items()}


def site(site_id=10, name="馒头", url="https://kp.m-team.cc"):
    return SimpleNamespace(id=site_id, name=name, url=url, apikey="private-api-key", cookie="private-cookie",
                           ua="Test/MoviePilot", proxy=False)


class NoWait:
    def is_set(self):
        return False

    def wait(self, seconds):
        return False

    def set(self):
        pass


@pytest.fixture
def plugin(monkeypatch):
    instance = object.__new__(UploadProgressMonitor)
    instance._lock, instance._stop = Lock(), Event()
    instance._config_lock = RLock()
    instance._config, instance._tasks = deepcopy(DEFAULTS), []
    instance._config_error = instance._notice = None
    data = {}
    instance.get_data = lambda key: deepcopy(data.get(key))
    instance.save_data = lambda key, value: data.__setitem__(key, deepcopy(value))
    instance.update_config, instance.post_message = Mock(), Mock()
    monkeypatch.setattr(module, "SiteOper", Mock(return_value=SimpleNamespace(list_order_by_pri=lambda: [site(), site(20, "Audiences", "https://audiences.me/")])))
    monkeypatch.setattr(module.scheduler_sdk, "add_plugin_once_job", Mock(return_value=True))
    monkeypatch.setattr(module.scheduler_sdk, "remove_plugin_once_job", Mock())
    instance.init_plugin(dict(DEFAULTS, enabled=True, **task()))
    instance._stop = NoWait()
    return instance


def sample(uploaded=2 * TB, username="sample"):
    return {"username": username, "uploaded_bytes": uploaded}


def test_default_schedules_and_once_use_host_scheduler(plugin):
    check, notify = plugin.get_service()
    assert "minute='*/15'" in str(check["trigger"]) and check["func"] == plugin.run_check
    assert "minute='0'" in str(notify["trigger"]) and notify["func"] == plugin.run_notify
    assert check["id"] != notify["id"]
    plugin.init_plugin(dict(DEFAULTS, enabled=True, onlyonce=True, **task()))
    module.scheduler_sdk.add_plugin_once_job.assert_called_once()
    assert plugin.update_config.call_args.args[0]["onlyonce"] is False


def test_invalid_configuration_and_failed_once_scheduling_do_not_start_network(plugin):
    plugin._read_user = Mock()
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(initial="bad")))
    assert not plugin.get_state() and plugin.get_service() == []
    plugin.run_check()
    plugin._read_user.assert_not_called()
    module.scheduler_sdk.add_plugin_once_job.side_effect = RuntimeError("private-cookie")
    plugin.init_plugin(dict(DEFAULTS, enabled=True, onlyonce=True, **task()))
    assert plugin.get_state() and plugin._notice and "private" not in plugin._notice


def test_multiple_checks_do_not_notify_until_separate_push(plugin):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(), **task(2, uid="78")))
    plugin._read_user = Mock(side_effect=[sample(2 * TB), sample(5 * TB)] * 2)
    plugin.run_check()
    plugin.run_check()
    plugin.run_notify()
    assert plugin._read_user.call_count == 4 and plugin.post_message.call_count == 1
    text = plugin.post_message.call_args.kwargs["text"]
    assert "【待完成】" in text and "【已完成】" in text
    assert "当前上传量：2.00 TB" in text and "目标上传量：5.00 TB" in text


def test_same_uid_different_site_uses_each_tasks_site_credentials(plugin):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(), **task(2, site_id="20")))
    plugin._read_user = Mock(return_value=sample())
    plugin.run_check()
    calls = plugin._read_user.call_args_list
    assert [(call.args[0].id, call.args[1]) for call in calls] == [(10, 77), (20, 77)]


def test_failed_user_is_separate_from_completed_and_other_users_continue(plugin):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(), **task(2, uid="78")))
    plugin._read_user = Mock(side_effect=[RuntimeError("private-cookie"), sample(6 * TB)])
    plugin.run_check()
    plugin.run_notify()
    result = plugin.get_data("last_result")
    assert [row["status"] for row in result["rows"]] == ["error", "completed"]
    assert "private-cookie" not in repr(result)
    assert "【查询失败】" in plugin.post_message.call_args.kwargs["text"]


def test_failed_refresh_shows_last_good_value_but_never_completed_status(plugin):
    plugin._read_user = Mock(return_value=sample(6 * TB))
    plugin.run_check()
    plugin._read_user.side_effect = DataError("Cookie 失效")
    plugin.run_check()
    plugin.run_notify()
    row = plugin.get_data("last_result")["rows"][0]
    assert row["status"] == "error" and row["last_uploaded_bytes"] == 6 * TB
    assert "【已完成】" not in plugin.post_message.call_args.kwargs["text"]
    assert "上次成功" in plugin.post_message.call_args.kwargs["text"]


def test_counter_decrease_reverts_completion_and_warns(plugin):
    plugin._read_user = Mock(side_effect=[sample(6 * TB), sample(TB)])
    plugin.run_check()
    plugin.run_check()
    row = plugin.get_data("last_result")["rows"][0]
    assert row["status"] == "pending" and row["delta_bytes"] == -5 * TB
    assert row["warning"] and row["completed_at"] is None


def test_editing_goal_recomputes_completion_without_old_delivery_state(plugin):
    plugin._read_user = Mock(return_value=sample(6 * TB))
    plugin.run_check()
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(total="10")))
    plugin.run_check()
    row = plugin.get_data("last_result")["rows"][0]
    assert row["target_bytes"] == 10 * TB and row["status"] == "pending"
    assert row["completed_at"] is None


def test_task_volume_recomputes_progress_after_reconfigure_and_reaches_notifications(plugin):
    plugin._read_user = Mock(return_value=sample(44 * TB))
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(initial="40", total="10")))
    plugin.run_check()
    plugin.run_notify()
    row = plugin.get_data("last_result")["rows"][0]
    assert row["initial_bytes"] == 40 * TB and row["percent"] == 40
    assert row["task_uploaded_bytes"] == 4 * TB
    page = repr(plugin.get_page())
    assert "50.00 TB" in page and "40.0%" in page
    assert "本次已完成：4.00 TB" in plugin.post_message.call_args.kwargs["text"]
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(initial="40", total="20")))
    plugin.run_check()
    row = plugin.get_data("last_result")["rows"][0]
    assert row["initial_bytes"] == 40 * TB and row["percent"] == 20
    assert row["target_bytes"] == 60 * TB


def test_changing_initial_and_total_resets_completion_even_with_same_target(plugin):
    plugin._read_user = Mock(return_value=sample(6 * TB))
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(initial="3", total="2")))
    plugin._now = Mock(return_value="2026-10-27 10:00:00")
    plugin.run_check()
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(initial="2", total="3")))
    plugin._now = Mock(return_value="2026-10-27 11:00:00")
    plugin.run_check()
    row = plugin.get_data("last_result")["rows"][0]
    assert row["completed_at"] == "2026-10-27 11:00:00"
    plugin._now = Mock(return_value="2026-10-27 12:00:00")
    plugin.run_check()
    assert plugin.get_data("last_result")["rows"][0]["completed_at"] == "2026-10-27 11:00:00"


def test_notification_submission_status_is_hidden(plugin):
    plugin._read_user = Mock(return_value=sample())
    plugin.run_check()
    plugin.run_notify()
    assert plugin.post_message.call_count == 1
    assert "已提交" not in repr(plugin.get_page())


@pytest.mark.parametrize("amount,expected_text", [
    ("5.020", "+10.24 GB"), ("5.010", "0.00 B"), ("5.000", "—"),
])
def test_nexus_recent_upload_after_second_success(plugin, monkeypatch, amount, expected_text):
    def response(value):
        body = (f'<h1><a href="userdetails.php?id=77">sample</a></h1>'
                f'<table><tr><td>上传量</td><td>{value} TB</td></tr></table>')
        return SimpleNamespace(status_code=200, content=body.encode())
    client = Mock()
    client.get_res.side_effect = [response("5.010"), response(amount)]
    monkeypatch.setattr(module, "RequestUtils", Mock(return_value=client))
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(site_id="20", total="10")))
    plugin._now = lambda: "2026-10-27 10:00:00"
    plugin.run_check()
    assert plugin.get_data("last_result")["rows"][0].get("delta_bytes") is None
    plugin._now = lambda: "2026-10-27 10:15:00"
    plugin.run_check()
    plugin.run_notify()
    row = plugin.get_data("last_result")["rows"][0]
    expected = (int((Decimal(amount) * TB).to_integral_value(rounding=ROUND_CEILING))
                - int((Decimal("5.010") * TB).to_integral_value(rounding=ROUND_CEILING)))
    assert row["delta_bytes"] == expected
    assert bool(row.get("warning")) == (expected < 0)
    assert expected_text in repr(plugin.get_page())
    message = plugin.post_message.call_args.kwargs["text"]
    assert f"近 1 小时：{expected_text}" in message and f"近 24 小时：{expected_text}" in message
    assert "较上次：" not in message and not row["stalled"]
    assert row["hour_bytes"] == (expected if expected >= 0 else None)
    assert "仅 15 分钟" not in message and "仅 15 分钟" not in repr(plugin.get_page())


def test_upgrade_reuses_last_success_and_survives_restart_and_failure(plugin):
    old = dict(sample(TB), checked_at="2026-10-27 10:00:00", initial_bytes=0, total_bytes=5 * TB)
    plugin.save_data("last_success", {"10:77": old})
    plugin._read_user = Mock(side_effect=[sample(2 * TB), DataError("限流"), sample(3 * TB)])
    plugin._now = lambda: "2026-10-27 10:30:00"
    plugin.run_check()
    first = plugin.get_data("last_result")["rows"][0]
    assert first["hour_bytes"] == TB and first["eta_seconds"] == 5400
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task()))
    plugin._now = lambda: "2026-10-27 10:45:00"
    plugin.run_check()
    assert len(plugin.get_data("upload_history")["10:77"]) == 2
    plugin._now = lambda: "2026-10-27 11:00:00"
    plugin.run_check()
    plugin.run_notify()
    assert plugin._read_user.call_count == 3
    page, message = repr(plugin.get_page()), plugin.post_message.call_args.kwargs["text"]
    for output in (page, message):
        assert "近 1 小时" in output and "近 24 小时" in output and "预计完成" in output
        assert "+2.00 TB" in output and "仅 1 小时" not in output and "约 1 小时后" in output
        assert "较上次变化" not in output and "检查时间" not in output
    assert "最近检查" in page and page.count("2026-10-27 11:00:00") == 1
    assert "██████░░░░" in message
    assert len(plugin.get_data("upload_history")["10:77"]) == 3


def test_stall_only_for_pending_after_full_hour_and_recovers(plugin):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(), **task(2, uid="78")))
    plugin._read_user = Mock(side_effect=[sample(TB), sample(6 * TB)] * 3 + [sample(2 * TB), sample(6 * TB)])
    for time, stalled in [("10:00:00", False), ("10:59:59", False), ("11:00:00", True), ("11:15:00", False)]:
        plugin._now = lambda: "2026-10-27 " + time
        plugin.run_check()
        plugin.run_notify()
        rows = plugin.get_data("last_result")["rows"]
        assert rows[0]["stalled"] is stalled and not rows[1]["stalled"]
        assert rows[1]["eta_seconds"] is None
        page = repr(plugin.get_page())
        assert ("1 小时无增长" in page and "text-error" in page) is stalled
        assert plugin.post_message.call_args.kwargs["text"].count("1 小时无增长") == int(stalled)
    assert plugin.post_message.call_count == 4


def test_changed_task_does_not_inherit_rate_or_stall(plugin):
    plugin._read_user = Mock(return_value=sample(2 * TB))
    plugin._now = lambda: "2026-10-27 10:00:00"
    plugin.run_check()
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(initial="1", total="4")))
    plugin._now = lambda: "2026-10-27 11:00:00"
    plugin.run_check()
    row = plugin.get_data("last_result")["rows"][0]
    assert not row["stalled"] and row["hour_bytes"] is row["day_bytes"] is row["eta_seconds"] is None
    assert len(plugin.get_data("upload_history")["10:77"]) == 1


def test_nexus_failed_round_keeps_last_success_for_next_delta(plugin):
    before = sample(5 * TB)
    after = sample(6 * TB)
    plugin._read_user = Mock(side_effect=[before, DataError("站点限流"), after])
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(site_id="20", total="10")))
    plugin.run_check()
    plugin.run_check()
    assert plugin.get_data("last_result")["rows"][0]["status"] == "error"
    assert plugin.get_data("last_success")["20:77"]["uploaded_bytes"] == 5 * TB
    plugin.run_check()
    row = plugin.get_data("last_result")["rows"][0]
    assert row["status"] == "pending" and row["delta_bytes"] == TB


def test_deleted_site_does_not_query_another_site(plugin, monkeypatch):
    monkeypatch.setattr(module, "SiteOper", Mock(return_value=SimpleNamespace(list_order_by_pri=lambda: [])))
    plugin._read_user = Mock()
    plugin.run_check()
    plugin._read_user.assert_not_called()
    assert plugin.get_data("last_result")["rows"][0]["status"] == "error"


def test_mteam_request_has_api_key_and_never_cookie_or_redirect(plugin, monkeypatch):
    response = SimpleNamespace(status_code=200, json=lambda: {"code": "0", "data": {"id": 77, "username": "sample", "memberCount": {"uploaded": str(5 * TB)}}})
    client = Mock()
    client.post_res.return_value = response
    factory = Mock(return_value=client)
    monkeypatch.setattr(module, "RequestUtils", factory)
    assert plugin._read_user(site(), 77)["uploaded_bytes"] == 5 * TB
    options = factory.call_args.kwargs
    assert options["headers"]["x-api-key"] == "private-api-key" and "cookies" not in options
    assert options["verify"] is True and options["timeout"] == 30
    client.post_res.assert_called_once_with(module.API_BASE + "/member/profile", params={"uid": 77}, allow_redirects=False)


def test_nexus_uses_selected_cookie_and_user_detail_not_site_owner(plugin, monkeypatch):
    body = '<div><strong>上传量</strong>: 99 TB</div><h1><a href="userdetails.php?id=77">sample</a></h1><table><tr><td>上传量</td><td>5.01 TB</td></tr></table>'
    client = Mock()
    client.get_res.return_value = SimpleNamespace(status_code=200, content=body.encode())
    factory = Mock(return_value=client)
    monkeypatch.setattr(module, "RequestUtils", factory)
    result = plugin._read_user(site(20, "Audiences", "https://audiences.me/"), 77)
    assert result["uploaded_bytes"] < 6 * TB
    assert factory.call_args.kwargs["cookies"] == "private-cookie"
    assert "x-api-key" not in factory.call_args.kwargs["headers"]
    client.get_res.assert_called_once_with("https://audiences.me/userdetails.php", params={"id": 77}, allow_redirects=False)


def test_audiences_card_response_is_accepted_via_normal_request_path(plugin, monkeypatch):
    body = ('<div class="ud-page"><div class="ud-hero__name"><a href="userdetails.php?id=77">card-user</a></div>'
            '<div class="ud-row"><div class="ud-row__label">UID</div><div class="ud-row__value">77</div></div>'
            '<div class="ud-row"><div class="ud-row__label">上传量</div><div class="ud-row__value">6.125 TB</div></div></div>')
    client = Mock()
    client.get_res.return_value = SimpleNamespace(status_code=200, content=body.encode())
    factory = Mock(return_value=client)
    monkeypatch.setattr(module, "RequestUtils", factory)
    sample = plugin._read_user(site(20, "Audiences", "https://audiences.me/"), 77)
    assert sample["username"] == "card-user" and sample["uploaded_bytes"] == 6 * TB + TB // 8
    assert factory.call_args.kwargs["cookies"] == "private-cookie"


def test_nexus_visible_goal_completes_in_saved_result_and_notification(plugin, monkeypatch):
    client = Mock()
    client.get_res.return_value = nexus_response("5.300")
    monkeypatch.setattr(module, "RequestUtils", Mock(return_value=client))
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(site_id="20", initial="0.3", total="5")))
    plugin.run_check()
    plugin.run_notify()
    row = plugin.get_data("last_result")["rows"][0]
    assert row["status"] == "completed" and row["percent"] == 100
    assert row["remaining_bytes"] == 0 and row["completed_at"]
    assert plugin.get_data("last_success")["20:77"]["uploaded_bytes"] == row["target_bytes"]
    message = plugin.post_message.call_args.kwargs["text"]
    assert "【已完成】" in message and "【待完成】" not in message
    assert "100.0%" in repr(plugin.get_page())


def test_nexus_old_chinese_encoding_and_missing_cookie_are_handled(plugin, monkeypatch):
    body = '<meta charset="gb18030"><h1>示例</h1><table><tr><td>上传量</td><td>5.01 TB</td></tr></table>'
    assert "上传量" in plugin._html(SimpleNamespace(content=body.encode("gb18030")))
    selected = site(20, "Audiences", "https://audiences.me")
    selected.cookie = ""
    factory = Mock()
    monkeypatch.setattr(module, "RequestUtils", factory)
    with pytest.raises(DataError, match="Cookie"):
        plugin._read_user(selected, 77)
    factory.assert_not_called()


@pytest.mark.parametrize("status", [302, 403, 429, 500])
def test_http_failures_never_become_completed_or_follow_redirects(plugin, monkeypatch, status):
    client = Mock()
    client.get_res.return_value = SimpleNamespace(status_code=status)
    monkeypatch.setattr(module, "RequestUtils", Mock(return_value=client))
    with pytest.raises(DataError, match="HTTP"):
        plugin._read_user(site(20, "Audiences", "https://audiences.me"), 77)
    assert client.get_res.call_args.kwargs["allow_redirects"] is False


def test_transport_exceptions_do_not_expose_credentials(plugin, monkeypatch):
    factory = Mock(side_effect=RuntimeError("private-api-key private-cookie"))
    monkeypatch.setattr(module, "RequestUtils", factory)
    with pytest.raises(DataError) as captured:
        plugin._read_user(site(), 77)
    assert "private" not in str(captured.value) and "RuntimeError" in str(captured.value)


def nexus_response(amount="2.000", uid=77):
    body = (f'<h1><a href="userdetails.php?id={uid}">sample</a></h1>'
            f'<table><tr><td>上传量</td><td>{amount} TB</td></tr></table>')
    return SimpleNamespace(status_code=200, content=body.encode())


def retry_stop():
    return Mock(is_set=Mock(return_value=False), wait=Mock(return_value=False))


@pytest.mark.parametrize("site_id", ["10", "20"])
def test_retry_recovers_from_no_response_and_server_error_once_per_user(plugin, monkeypatch, site_id):
    success = (SimpleNamespace(status_code=200, json=lambda: {"code": "0", "data": {
        "id": 77, "memberCount": {"uploaded": 2 * TB}}}) if site_id == "10" else nexus_response())
    client = Mock()
    method = client.post_res if site_id == "10" else client.get_res
    method.side_effect = [None, SimpleNamespace(status_code=503), success]
    factory = Mock(return_value=client)
    monkeypatch.setattr(module, "RequestUtils", factory)
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(site_id=site_id)))
    plugin._stop = stop = retry_stop()
    plugin.run_check()
    plugin.run_notify()
    result = plugin.get_data("last_result")
    assert len(result["rows"]) == 1 and result["rows"][0]["status"] == "pending"
    assert result["rows"][0]["uploaded_bytes"] == 2 * TB
    assert method.call_count == 3 and [call.args[0] for call in stop.wait.call_args_list] == [5, 10]
    assert all(call.kwargs["timeout"] == 30 for call in factory.call_args_list)
    assert plugin.post_message.call_count == 1 and "【查询失败】" not in plugin.post_message.call_args.kwargs["text"]


def test_exhausted_retries_keep_previous_success_and_continue_next_user(plugin, monkeypatch):
    client = Mock()
    client.get_res.side_effect = [None, None, None, nexus_response("6.000", uid=78)]
    monkeypatch.setattr(module, "RequestUtils", Mock(return_value=client))
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(site_id="20"), **task(2, site_id="20", uid="78")))
    previous = dict(sample(), checked_at="2026-10-27 20:00:00")
    plugin.save_data("last_success", {"20:77": previous})
    plugin._stop = stop = retry_stop()
    plugin.run_check()
    plugin.run_notify()
    rows = plugin.get_data("last_result")["rows"]
    assert [row["status"] for row in rows] == ["error", "completed"]
    assert "已尝试 3 次" in rows[0]["error"] and rows[0]["last_uploaded_bytes"] == 2 * TB
    assert plugin.get_data("last_success")["20:77"] == previous
    assert client.get_res.call_count == 4 and plugin.post_message.call_count == 1
    assert [call.args[0] for call in stop.wait.call_args_list] == [5, 10, module.REQUEST_INTERVAL]


@pytest.mark.parametrize("error", [TimeoutError("private-cookie"), ConnectionError("private-api-key")])
def test_transport_io_errors_retry_without_logging_secrets(plugin, monkeypatch, error):
    client = Mock()
    client.get_res.side_effect = [error, nexus_response()]
    monkeypatch.setattr(module, "RequestUtils", Mock(return_value=client))
    monkeypatch.setattr(module, "logger", Mock())
    stop = retry_stop()
    result = plugin._read_user_with_retry(site(20, "Audiences", "https://audiences.me"), 77, stop)
    assert result["uploaded_bytes"] == 2 * TB and client.get_res.call_count == 2
    stop.wait.assert_called_once_with(5)
    assert "private" not in repr(module.logger.mock_calls)


@pytest.mark.parametrize("response", [
    SimpleNamespace(status_code=403), SimpleNamespace(status_code=404),
    SimpleNamespace(status_code=200, content=b'<form action="takelogin.php"></form>'),
    SimpleNamespace(status_code=200, content=b'<h1>sample</h1><p>hidden</p>'),
])
def test_permanent_http_login_and_profile_errors_are_not_retried(plugin, monkeypatch, response):
    client = Mock()
    client.get_res.return_value = response
    monkeypatch.setattr(module, "RequestUtils", Mock(return_value=client))
    stop = retry_stop()
    with pytest.raises(DataError):
        plugin._read_user_with_retry(site(20, "Audiences", "https://audiences.me"), 77, stop)
    assert client.get_res.call_count == 1
    stop.wait.assert_not_called()


def test_mteam_business_auth_error_is_not_retried(plugin, monkeypatch):
    client = Mock()
    client.post_res.return_value = SimpleNamespace(status_code=200, json=lambda: {"code": "401", "message": "private-api-key"})
    monkeypatch.setattr(module, "RequestUtils", Mock(return_value=client))
    stop = retry_stop()
    with pytest.raises(DataError, match="API 拒绝"):
        plugin._read_user_with_retry(site(), 77, stop)
    assert client.post_res.call_count == 1
    stop.wait.assert_not_called()


@pytest.mark.parametrize("reenable", [False, True])
def test_stop_during_retry_wait_aborts_round_without_restarting_request(plugin, monkeypatch, reenable):
    client = Mock()
    client.get_res.return_value = None
    monkeypatch.setattr(module, "RequestUtils", Mock(return_value=client))
    config = dict(DEFAULTS, enabled=True, **task(site_id="20"))
    plugin.init_plugin(config)
    class StopOnWait(Event):
        def wait(self, timeout=None):
            plugin.init_plugin(dict(config, enabled=False))
            if reenable:
                plugin.init_plugin(config)
            return self.is_set()
    plugin._stop = old_stop = StopOnWait()
    plugin.run_check()
    plugin.run_notify()
    result = plugin.get_data("last_result")
    assert old_stop.is_set() and result["status"] == "stopped" and result["rows"] == []
    assert client.get_res.call_count == 1 and not plugin._lock.locked()
    plugin.post_message.assert_not_called()
    if reenable:
        assert plugin._stop is not old_stop and not plugin._stop.is_set()


@pytest.mark.parametrize("header,delay", [
    ("12", 12), ("Tue, 27 Oct 2026 21:00:20 GMT", 20), ("invalid", 5), ("7200", None),
])
def test_retry_respects_retry_after_and_defers_long_server_waits(plugin, monkeypatch, header, delay):
    client = Mock()
    client.get_res.side_effect = [SimpleNamespace(status_code=429, headers={"Retry-After": header}), nexus_response()]
    monkeypatch.setattr(module, "RequestUtils", Mock(return_value=client))
    fixed_now = datetime(2026, 10, 27, 21, tzinfo=timezone.utc)
    monkeypatch.setattr(module, "datetime", SimpleNamespace(now=lambda tz: fixed_now))
    stop = retry_stop()
    selected = site(20, "Audiences", "https://audiences.me")
    if delay is None:
        with pytest.raises(DataError, match="本轮不再重试"):
            plugin._read_user_with_retry(selected, 77, stop)
        assert client.get_res.call_count == 1
        stop.wait.assert_not_called()
    else:
        assert plugin._read_user_with_retry(selected, 77, stop)["uploaded_bytes"] == 2 * TB
        stop.wait.assert_called_once_with(delay)
        assert client.get_res.call_count == 2


def test_reconfigure_keeps_current_round_snapshot(plugin):
    def reading(_site, uid):
        plugin.init_plugin(dict(DEFAULTS, enabled=True, notify=False, **task(total="10")))
        return sample(6 * TB)
    plugin._read_user = Mock(side_effect=reading)
    plugin.run_check()
    plugin.run_notify()
    assert plugin.get_data("last_result")["rows"][0]["status"] == "completed"
    plugin.post_message.assert_not_called()


def test_stop_preserves_partial_progress_without_sending_incomplete_summary(plugin):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **task(), **task(2, uid="78")))
    class FastEvent(Event):
        def wait(self, timeout=None):
            return self.is_set()
    plugin._stop = FastEvent()
    def reading(_site, uid):
        plugin._stop.set()
        return sample()
    plugin._read_user = Mock(side_effect=reading)
    plugin.run_check()
    plugin.run_notify()
    result = plugin.get_data("last_result")
    assert result["status"] == "stopped" and len(result["rows"]) == 1
    plugin.post_message.assert_not_called()


def test_lock_blocks_overlapping_hourly_runs(plugin):
    plugin._read_user = Mock()
    plugin._lock.acquire()
    try:
        plugin.run_check()
    finally:
        plugin._lock.release()
    plugin._read_user.assert_not_called()


def test_config_and_details_keep_credentials_out_and_usernames_as_text(plugin):
    form, defaults = plugin.get_form()
    assert "onClick" in repr(form) and "task_1_site_id" in repr(form)
    assert defaults["check_cron"] == "*/15 * * * *" and defaults["notify_cron"] == "0 * * * *"
    assert "private-api-key" not in repr(form) and "private-cookie" not in repr(form)
    plugin._read_user = Mock(return_value=sample(username="<script>alert(1)</script>"))
    plugin.run_check()
    page = plugin.get_page()
    assert "<script>alert(1)</script>" in repr(page)
    assert "'html'" not in repr(page)


VERTEX = {"vertex_url": "https://vertex.test/base/", "vertex_username": "test",
          "vertex_password": "test-password"}
FEED = "https://site.test/rss?passkey=private-rss"
OTHER = "https://site.test/rss?passkey=private-other"


@pytest.fixture
def vertex(monkeypatch):
    """模拟 Vertex 的全量覆盖接口和带私密字段的列表返回。"""
    import app.plugins.uploadprogressmonitor.vertex as adapter

    records = {name: {"id": name, "alias": f"任务-{name}", "enable": name != "a",
                      "rssUrls": ["https://old.test/private-old"], "clientArr": ["d1"],
                      "acceptRules": ["r1"], "cookie": "secret-cookie", "unknown": {"keep": True}}
               for name in ("a", "b", "c")}
    client = Mock()

    def response(data=None):
        return SimpleNamespace(status_code=200, json=lambda: {"success": True, "data": data})

    def get(url, allow_redirects):
        assert not allow_redirects and url == "https://vertex.test/base/api/rss/list"
        return response(deepcopy(list(records.values())))

    def post(url, json, allow_redirects):
        assert not allow_redirects
        if url.endswith("/user/login"):
            assert json["username"] == "test" and json["password"] == "dfb450efddbb5387197c84460623675b"
        else:
            assert url == "https://vertex.test/base/api/rss/modify"
            records[json["id"]] = deepcopy(json)
        return response()

    client.get_res.side_effect, client.post_res.side_effect = get, post
    factory = Mock(return_value=client)
    monkeypatch.setattr(adapter, "RequestUtils", factory)
    return SimpleNamespace(records=records, client=client, factory=factory,
                           writes=lambda: [c.kwargs["json"] for c in client.post_res.call_args_list
                                           if c.args[0].endswith("/rss/modify")])


def test_vertex_batch_capture_preserves_exact_bytes_and_stops_once(plugin, vertex):
    original = deepcopy(vertex.records)
    start = 2 ** 54 + 13
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(
        initial="", vertex_ids=["a", "b"], rss_url=FEED)))
    module.scheduler_sdk.add_plugin_once_job.assert_called_once()
    assert "private-rss" not in repr(plugin.update_config.call_args)
    plugin._read_user = Mock(side_effect=[sample(start), sample(start + 5 * TB)] + [sample(start + 6 * TB)] * 2)
    plugin.run_check()
    plugin.run_notify()
    saved = plugin.update_config.call_args.args[0]
    assert module.parse_tasks(saved)[0]["initial_bytes"] == start
    first = plugin.get_data("last_result")["rows"][0]
    assert first["percent"] == 0 and first["target_bytes"] == start + 5 * TB
    assert vertex.records["a"] == dict(original["a"], rssUrls=[FEED], enable=True)
    assert vertex.records["b"] == dict(original["b"], rssUrls=[FEED], enable=True)
    assert vertex.records["c"] == original["c"]
    assert "已替换并启用" in plugin.post_message.call_args.kwargs["text"]
    plugin.init_plugin(saved)
    plugin.run_check()
    assert vertex.records["a"]["enable"] is vertex.records["b"]["enable"] is False
    assert vertex.records["c"] == original["c"]
    assert len(vertex.writes()) == 4
    vertex.records["b"]["enable"] = True
    plugin.run_check()
    plugin.run_check()
    plugin.run_notify()
    assert vertex.records["b"]["enable"] and len(vertex.writes()) == 4
    assert vertex.factory.call_args.kwargs["verify"] and vertex.factory.call_args.kwargs["use_session"]
    assert "已处理" in plugin.post_message.call_args.kwargs["text"]
    for output in (saved, plugin.get_page(), plugin.get_form(), plugin.get_data("last_success"),
                   plugin.get_data("last_result"), plugin.post_message.call_args_list):
        assert not any(key in repr(output) for key in ("private-rss", "private-other", "private-old", "secret-cookie"))


def test_vertex_status_and_cookie_without_login(plugin, vertex):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, vertex_cookie="connect.sid=private-session",
                            **task(vertex_ids=["a", "b"])))
    form = repr(plugin.get_form())
    assert "任务-a · a · 停用" in form and "任务-b · b · 启用" in form
    assert "rss_override" not in form and "单独替换" not in form
    assert "task_1_rss_url" in form and "task_1_vertex_ids" in form
    page = repr(plugin.get_page())
    assert "Vertex RSS" in page and "2/3 启用" in page
    assert "private-session" not in form and "test-password" not in form
    assert vertex.factory.call_args.kwargs["cookies"] == "connect.sid=private-session"
    vertex.client.post_res.assert_not_called()
    plugin._read_user = Mock(return_value=sample(2 * TB))
    plugin.run_check()
    vertex.client.post_res.assert_not_called()


def test_rounded_sections_include_headings_and_tables_and_hide_partial_time(plugin, vertex):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(), **task(2, uid="78"), **task(3, uid="79")))
    plugin._read_user = Mock(side_effect=[sample(TB), sample(6 * TB), DataError("未找到"),
                                         sample(2 * TB), sample(6 * TB), DataError("未找到")])
    plugin._now = lambda: "2026-10-27 10:00:00"
    plugin.run_check()
    plugin._now = lambda: "2026-10-27 10:09:00"
    plugin.run_check()
    plugin.run_notify()
    cards = plugin.get_page()[0]["content"]
    assert len(cards) == 5
    for card in cards:
        assert card["component"] == "VCard" and card["props"]["rounded"] == "lg"
        assert "overflow-hidden" in card["props"]["class"]
    for card, title in zip(cards[1:], ("Vertex RSS", "待完成", "已完成", "查询失败")):
        heading, table = card["content"]
        assert title in repr(heading) and table["component"] == "VTable"
    for output in (repr(cards), plugin.post_message.call_args.kwargs["text"]):
        assert "仅 9 分钟" not in output and "+1.00 TB" in output and "约 27 分钟后" in output
    groups = [node for node in plugin.get_form()[0][0]["content"] if node["component"] == "VExpansionPanels"]
    assert len(groups) == 2
    assert all("border-radius" in g["props"]["style"] and "overflow: hidden" in g["props"]["style"] for g in groups)


def test_vertex_profile_failure_then_auto_capture_and_single_selection(plugin, vertex):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(
        initial="", vertex_ids=["a"], rss_url=FEED)))
    plugin._read_user = Mock(side_effect=[DataError("资料不可用"), sample(7 * TB)])
    plugin.run_check()
    vertex.factory.assert_not_called()
    assert plugin.get_data("last_result")["rows"][0]["target_bytes"] is None
    plugin.run_check()
    assert plugin.get_data("last_result")["rows"][0]["initial_bytes"] == 7 * TB
    assert [i["id"] for i in vertex.writes()] == ["a"]


def test_vertex_changed_feed_cannot_disable_reused_task(plugin, vertex):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(
        vertex_ids=["a", "b"], rss_url=FEED)))
    plugin._read_user = Mock(side_effect=[sample(), sample(5 * TB)])
    plugin.run_check()
    assert vertex.records["a"]["rssUrls"] == vertex.records["b"]["rssUrls"] == [FEED]
    vertex.records["a"]["rssUrls"] = [OTHER]
    plugin.run_check()
    plugin.run_notify()
    assert vertex.records["a"]["enable"] and not vertex.records["b"]["enable"]
    assert "订阅链接已变更" in plugin.post_message.call_args.kwargs["text"]


def test_vertex_partial_stop_and_missing_id_retry_independently(plugin, vertex):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(vertex_ids=["a", "b", "c"])))
    b = vertex.records.pop("b")
    plugin._read_user = Mock(return_value=sample(5 * TB))
    plugin.run_check()
    assert plugin.get_data("last_result")["rows"][0]["status"] == "completed"
    assert "任务不存在" in repr(plugin.get_page())
    assert [i["id"] for i in vertex.writes()] == ["c"]
    vertex.records["b"] = b
    plugin.run_check()
    assert [i["id"] for i in vertex.writes()] == ["c", "b"]


def test_vertex_configuration_conflict_or_bad_url_never_writes(plugin, vertex):
    for extra in [task(2, uid="78", vertex_ids=["a"]), {"task_1_rss_url": "file:///private-rss"},
                  {"task_1_vertex_ids": ["../other"]}]:
        plugin.init_plugin({**DEFAULTS, **VERTEX, "enabled": True, **task(vertex_ids=["a"]), **extra})
        assert not plugin.get_state()
        assert "private-rss" not in plugin._config_error
        plugin.run_check()
    vertex.factory.assert_not_called()


def test_vertex_unconfirmed_write_and_transport_errors_are_sanitized(plugin, vertex):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(vertex_ids=["b"])))
    plugin._read_user = Mock(return_value=sample(5 * TB))
    vertex.client.post_res.side_effect = None
    vertex.client.post_res.return_value = SimpleNamespace(status_code=200, json=lambda: {"success": True})
    plugin.run_check()
    plugin.run_notify()
    assert "写入后状态未确认" in plugin.post_message.call_args.kwargs["text"]
    vertex.client.get_res.side_effect = OSError("private-rss")
    plugin.run_check()
    plugin.run_notify()
    assert plugin.get_data("last_result")["rows"][0]["status"] == "completed"
    assert "失败" in plugin.post_message.call_args.kwargs["text"]
    assert "private-rss" not in repr(plugin.get_page()) + repr(plugin.post_message.call_args)


def test_vertex_stop_before_writing_and_baseline_save_failure(plugin, vertex):
    config = dict(DEFAULTS, enabled=True, **VERTEX, **task(initial="", vertex_ids=["a"], rss_url=FEED))
    plugin.init_plugin(config)
    plugin._read_user = Mock(return_value=sample())
    plugin.update_config.return_value = False
    plugin.run_check()
    assert plugin.get_data("last_result")["rows"][0]["status"] == "error"
    vertex.factory.assert_not_called()
    plugin.update_config.return_value = True
    read = vertex.client.get_res.side_effect
    plugin._stop = Event()

    def stop_and_read(*args, **kwargs):
        plugin.stop_service()
        return read(*args, **kwargs)

    vertex.client.get_res.side_effect = stop_and_read
    plugin.run_check()
    assert not vertex.writes()


def test_vertex_binding_without_replacement_checks_original_feed(plugin, vertex):
    plugin.init_plugin(dict(DEFAULTS, **VERTEX))
    original = next(i["feed"] for i in plugin._vertex_options()[0] if i["value"] == "b")
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(
        vertex_ids=["b"], vertex_feeds={"b": original})))
    vertex.records["b"]["rssUrls"] = [OTHER]
    plugin._read_user = Mock(return_value=sample(5 * TB))
    plugin.run_check()
    assert "链接不符" in repr(plugin.get_page())
    assert not vertex.writes()


def test_vertex_reconfigure_during_query_cancels_old_binding(plugin, vertex):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(vertex_ids=["b"])))

    def reconfigure(*args):
        plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(vertex_ids=["c"])))
        return sample(5 * TB)

    plugin._read_user = Mock(side_effect=reconfigure)
    plugin.run_check()
    vertex.factory.assert_not_called()
    plugin._read_user = Mock(return_value=sample(5 * TB))
    plugin.run_check()
    assert [i["id"] for i in vertex.writes()] == ["c"]


def test_vertex_no_start_on_completed_or_disabled_task(plugin, vertex):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(
        vertex_ids=["a"], rss_url=FEED), **task(2, uid="78", enabled=False, vertex_ids=["c"])))
    plugin._read_user = Mock(return_value=sample(5 * TB))
    plugin.run_check()
    plugin.run_notify()
    assert not vertex.writes()
    assert "未停用" in plugin.post_message.call_args.kwargs["text"]


def test_vertex_timeout_after_write_still_allows_stop_on_completion(plugin, vertex):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(vertex_ids=["a"], rss_url=FEED)))
    plugin._read_user = Mock(side_effect=[sample(), sample(5 * TB)])
    post = vertex.client.post_res.side_effect

    def lost_response(*args, **kwargs):
        response = post(*args, **kwargs)
        if args[0].endswith("/rss/modify"):
            raise TimeoutError("private-rss")
        return response

    vertex.client.post_res.side_effect = lost_response
    plugin.run_check()
    assert vertex.records["a"]["enable"]
    vertex.client.post_res.side_effect = post
    plugin.run_check()
    plugin.run_notify()
    assert not vertex.records["a"]["enable"]
    assert "已停用" in plugin.post_message.call_args.kwargs["text"]


def test_custom_and_legacy_periods_and_no_push_on_immediate_check(plugin):
    plugin.init_plugin(dict(enabled=True, cron="5 */2 * * *", onlyonce=True, **task()))
    check, notify = plugin.get_service()
    assert "minute='*/15'" in str(check["trigger"])
    assert "minute='5'" in str(notify["trigger"]) and "hour='*/2'" in str(notify["trigger"])
    assert plugin.get_form()[1]["notify_cron"] == "5 */2 * * *"
    plugin._read_user = Mock(return_value=sample())
    module.scheduler_sdk.add_plugin_once_job.call_args.args[2]()
    plugin.post_message.assert_not_called()
    plugin.init_plugin(dict(enabled=True, check_cron="*/10 * * * *", notify_cron="30 8 * * *", **task()))
    check, notify = plugin.get_service()
    assert "minute='*/10'" in str(check["trigger"])
    assert "minute='30'" in str(notify["trigger"]) and "hour='8'" in str(notify["trigger"])
    notify["func"]()
    assert plugin._read_user.call_count == plugin.post_message.call_count == 1


def test_disabled_notifications_or_changed_tasks_skip_cached_results(plugin):
    plugin.run_notify()
    plugin._read_user = Mock(return_value=sample())
    plugin.run_check()
    plugin.init_plugin(dict(enabled=True, notify=False, notify_cron="", **task()))
    assert len(plugin.get_service()) == 1
    plugin.run_notify()
    plugin.init_plugin(dict(enabled=True, **task(uid="98")))
    plugin.run_notify()
    plugin.post_message.assert_not_called()


@pytest.mark.parametrize("key,title", [("notify_cron", "推送"), ("check_cron", "检查")])
def test_invalid_period_identifies_field(plugin, key, title):
    plugin.init_plugin({**DEFAULTS, "enabled": True, key: "broken", **task()})
    assert not plugin.get_service() and title + "周期无效" in plugin._config_error


def test_vertex_order_matches_chinese_alias_ascending_in_both_views(plugin, vertex):
    aliases = ["0-观测", "0-Unit", "1-测试0-5G", "1-测试5-35G", "2-测试05-10G", "2-测试10-35G"]
    vertex.records.clear()
    for i, alias in enumerate(reversed(aliases)):
        vertex.records[str(i)] = {"id": str(i), "alias": alias, "enable": True}
    plugin.init_plugin(dict(DEFAULTS, **VERTEX))
    assert [o["title"] for o in plugin._vertex_options()[0]] == aliases
    for view in (repr(plugin.get_form()), repr(plugin.get_page())):
        positions = [view.index(alias) for alias in aliases]
        assert positions == sorted(positions)


def test_push_waits_for_complete_check_and_does_not_repeat_vertex(plugin, vertex):
    from concurrent.futures import ThreadPoolExecutor

    entered, finish = Event(), Event()

    def reading(*_):
        entered.set()
        assert finish.wait(3)
        return sample(5 * TB)

    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(vertex_ids=["b"])))
    plugin._read_user = Mock(side_effect=reading)
    with ThreadPoolExecutor(2) as pool:
        scan = pool.submit(plugin.run_check)
        assert entered.wait(3)
        notify = pool.submit(plugin.run_notify)
        plugin.post_message.assert_not_called()
        finish.set()
        scan.result(timeout=3)
        notify.result(timeout=3)
    assert len(vertex.writes()) == 1 and not vertex.records["b"]["enable"]
    assert plugin._read_user.call_count == plugin.post_message.call_count == 1
    assert "已停用" in plugin.post_message.call_args.kwargs["text"]


def test_vertex_list_prefetch_shared_by_pages_expires_and_never_caches_credentials(plugin, vertex, monkeypatch):
    clock = Mock(return_value=100)
    monkeypatch.setattr(module, "monotonic", clock)
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(vertex_ids=["a"])))
    job = module.scheduler_sdk.add_plugin_once_job.call_args.args
    assert job[1] == "vertex_list"
    job[2]()
    options, _ = plugin._vertex_options()
    options[0]["note"] = "temporary"
    plugin.get_form()
    plugin.get_page()
    assert vertex.client.get_res.call_count == 1
    assert vertex.client.post_res.call_count == 1
    assert not any(secret in repr(plugin._vertex_cache) for secret in
                   ("temporary", "private-old", "test-password", "secret-cookie"))
    clock.return_value += 60
    vertex.records["a"]["enable"] = True
    assert "任务-a · a · 启用" in repr(plugin.get_form())
    assert vertex.client.get_res.call_count == 2
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(vertex_ids=["a"])))
    plugin.get_page()
    assert vertex.client.get_res.call_count == 3


def test_vertex_writes_bypass_and_invalidate_display_cache(plugin, vertex):
    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(vertex_ids=["a"])))
    assert "任务-a · a · 停用" in repr(plugin.get_form())
    vertex.records["a"]["enable"] = True
    vertex.records["a"]["unknown"] = {"latest": True}
    plugin._read_user = Mock(return_value=sample(5 * TB))
    plugin.run_check()
    assert vertex.writes()[0]["unknown"] == {"latest": True}
    assert not vertex.records["a"]["enable"]
    assert plugin._vertex_cache is None


def test_vertex_error_is_not_cached(plugin, vertex):
    plugin.init_plugin(dict(DEFAULTS, **VERTEX))
    read = vertex.client.get_res.side_effect
    vertex.client.get_res.side_effect = OSError("private-old")
    assert "Vertex 请求失败" in repr(plugin.get_page())
    vertex.client.get_res.side_effect = read
    assert "任务-a · a · 停用" in repr(plugin.get_form())


def test_short_initial_display_and_plaintext_vertex_fields(plugin, vertex):
    def fields(node):
        yield node.get("props", {})
        for child in node.get("content", []):
            yield from fields(child)

    plugin.init_plugin(dict(DEFAULTS, enabled=True, **VERTEX, **task(initial="", vertex_ids=["a"])))
    start = 7 * TB + 123456789
    plugin._read_user = Mock(return_value=sample(start))
    plugin.run_check()
    saved = plugin.update_config.call_args.args[0]
    form = list(fields(plugin.get_form()[0][0]))
    initial = next(f for f in form if f.get("label") == "初始上传量")
    assert "'7'" in initial["modelValue"] and "onUpdate:modelValue" in initial
    assert module.parse_tasks(saved)[0]["initial_bytes"] == start
    assert module.parse_tasks(saved)[0]["target_bytes"] == start + 5 * TB
    for key, kind in (("task_1_rss_url", "text"), ("vertex_cookie", "text"), ("vertex_password", "password")):
        assert next(f["type"] for f in form if f.get("model") == key) == kind
