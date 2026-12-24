"""job_watchdog + runner running 行的回归测试（2026-10-07）

事故：event_watch 2026-07-30 18:00 卡死在新闻抓取线程池 join，max_instances=1 让之后
21 天（→ 08-20）的触发全被跳过；runner 只在 job 跑完才写 job_runs → 库里零行、零报警。
守的行为：
- runner 开跑即写 status='running' 行，收尾 UPDATE 同一行（不再"跑完才有行"）
- 看门狗三类判据：stale（错过 2 次触发 +15min）/ hung（running 超 max(60min, 3×中位耗时)）
  / event_watch 连续 6 次 fetched=0
- 24h 去重：21 天停摆只在识别时报一次 + 每 24h 提醒一次，绝不每小时刷屏
- 投递失败回滚 claim，下次重试
全部 hermetic：tmp sqlite + tmp MemoryStore，告警发送一律 mock。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from apscheduler.triggers.cron import CronTrigger

from openinvest.core.memory_store import MemoryStore
from openinvest.jobs import job_watchdog
from openinvest.jobs.job_watchdog import find_problems
from openinvest.scheduler import runner

SH = ZoneInfo("Asia/Shanghai")
EW_CRON = "*/30 0-2,8-23 * * *"
EW_JOB = ("event_watch", EW_CRON, "Asia/Shanghai")


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=SH)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "RUN_LOG_DB", tmp_path / "jobs.sqlite")
    runner._ensure_run_log_table()
    # check_same_thread=False：runner 现在在独立线程里跑 job 函数（墙钟超时），job 里读这个连接
    conn = sqlite3.connect(runner.RUN_LOG_DB, check_same_thread=False)
    yield conn
    conn.close()


def _add(conn, job, started, *, secs=15, status="success", output=None):
    conn.execute(
        "INSERT INTO job_runs (job_name, started_at, finished_at, status, output_excerpt) "
        "VALUES (?, ?, ?, ?, ?)",
        (job, started.isoformat(timespec="seconds"),
         None if status == "running" else (started + timedelta(seconds=secs)).isoformat(timespec="seconds"),
         status, output),
    )
    conn.commit()


def _seed_event_watch_until(conn, last: datetime, fetched=200):
    """按真实 cron 种 event_watch 正常运行行，最后一次 = last（含）。"""
    trig = CronTrigger.from_crontab(EW_CRON, timezone="Asia/Shanghai")
    t = trig.get_next_fire_time(None, last - timedelta(days=1))
    while t <= last:
        _add(conn, "event_watch", t, output=f"{{'status': 'ok', 'fetched': {fetched}, 'new_events': 3}}")
        t = trig.get_next_fire_time(t, t)


# ---------- runner：开跑即落 running 行 ----------

def test_wrap_job_records_running_row_before_job_finishes(db, monkeypatch):
    seen = {}

    def _job():
        seen["rows"] = db.execute("SELECT job_name, status, finished_at FROM job_runs").fetchall()
        return {"status": "ok"}

    monkeypatch.setattr(runner, "_resolve_entry", lambda entry: _job)
    runner._wrap_job("probe", "x:y")()

    # job 执行中库里已有 running 行（旧代码此刻零行——卡死的 job 永远不可见）
    assert seen["rows"] == [("probe", "running", None)]
    # 收尾 UPDATE 同一行，不是再插一行
    rows = db.execute("SELECT job_name, status, finished_at IS NOT NULL FROM job_runs").fetchall()
    assert rows == [("probe", "success", 1)]


def test_wrap_job_failure_updates_same_row(db, monkeypatch):
    def _boom():
        raise RuntimeError("x")

    monkeypatch.setattr(runner, "_resolve_entry", lambda entry: _boom)
    runner._wrap_job("probe", "x:y")()
    rows = db.execute("SELECT status, error FROM job_runs").fetchall()
    assert rows == [("failed", "RuntimeError: x")]


# ---------- (a) stale：21 天停摆原场景 ----------

def test_21_day_gap_detected_after_two_missed_fires(db):
    """真实时间线：最后一行 07-30 17:30，18:00 那次卡死且旧 runner 不落行。"""
    _seed_event_watch_until(db, _t("2026-07-30T17:30:00"))
    # 18:00 错过 1 次、18:30 还没到 → 不报（单次抖动不算）
    assert find_problems(db, [EW_JOB], _t("2026-07-30T18:40:00")) == []
    # 18:00 + 18:30 都错过，过 18:45 宽限 → 报
    found = find_problems(db, [EW_JOB], _t("2026-07-30T19:07:00"))
    assert [f["key"] for f in found] == ["event_watch:stale:2026-07-30T17:30:00+08:00"]
    assert found[0]["since"] == _t("2026-07-30T18:45:00")
    # 21 天后依旧在报（同一锚点）
    assert len(find_problems(db, [EW_JOB], _t("2026-08-20T15:07:00"))) == 1


def test_overnight_cron_gap_is_not_stale(db):
    """02:30 → 08:00 是 cron 本身的夜间空窗，不是停摆。"""
    _seed_event_watch_until(db, _t("2026-07-30T02:30:00"))
    assert find_problems(db, [EW_JOB], _t("2026-07-30T08:40:00")) == []


def test_job_never_run_is_skipped(db):
    assert find_problems(db, [("dca_daily", "0 15 * * 1-5", "Asia/Shanghai")],
                         _t("2026-07-30T19:07:00")) == []


# ---------- (b) hung：running 行超时 ----------

def test_hung_running_row_detected_and_stale_not_double_reported(db):
    """新 runner 下同一事故的样子：18:00 落了 running 行就再没结束。"""
    _seed_event_watch_until(db, _t("2026-07-30T17:30:00"))
    _add(db, "event_watch", _t("2026-07-30T18:00:00"), status="running")
    assert find_problems(db, [EW_JOB], _t("2026-07-30T18:50:00")) == []  # < 60min 地板
    found = find_problems(db, [EW_JOB], _t("2026-07-30T19:07:00"))
    assert len(found) == 1 and found[0]["key"].startswith("event_watch:hung:")


def test_hung_limit_scales_with_median_duration(db):
    job = ("slow", "0 3 * * *", "Asia/Shanghai")
    for d in range(1, 6):  # 历史中位耗时 40 分钟 → 阈值 120 分钟
        _add(db, "slow", _t(f"2026-07-0{d}T03:00:00"), secs=40 * 60)
    _add(db, "slow", _t("2026-07-06T03:00:00"), status="running")
    assert find_problems(db, [job], _t("2026-07-06T04:30:00")) == []
    assert len(find_problems(db, [job], _t("2026-07-06T05:05:00"))) == 1


def test_orphan_running_row_superseded_by_newer_run_is_ignored(db):
    """daemon 重启杀掉的 running 行，之后又正常跑了 → 不算卡死。"""
    _add(db, "event_watch", _t("2026-07-30T17:30:00"), status="running")
    _add(db, "event_watch", _t("2026-07-30T18:00:00"))
    assert find_problems(db, [EW_JOB], _t("2026-07-30T18:20:00")) == []


# ---------- (c) event_watch 连续 fetched=0 ----------

def _zero(conn, n, start="2026-07-30T08:00:00"):
    for i in range(n):
        _add(conn, "event_watch", _t(start) + timedelta(minutes=30 * i),
             output="{'status': 'ok', 'fetched': 0, 'new_events': 0, 'triggered': 0}")


def test_zero_fetch_six_in_a_row(db):
    _seed_event_watch_until(db, _t("2026-07-30T02:30:00"))
    _zero(db, 5)
    now = _t("2026-07-30T10:20:00")
    assert find_problems(db, [EW_JOB], now) == []
    _zero(db, 1, start="2026-07-30T10:30:00")
    found = find_problems(db, [EW_JOB], _t("2026-07-30T10:40:00"))
    assert [f["key"].split(":")[1] for f in found] == ["zero_fetch"]


def test_zero_fetch_streak_ignores_failed_but_breaks_on_nonzero(db):
    _zero(db, 3)
    _add(db, "event_watch", _t("2026-07-30T09:40:00"), status="failed", output="Traceback")
    _zero(db, 3, start="2026-07-30T10:00:00")
    now = _t("2026-07-30T11:10:00")
    assert len(find_problems(db, [EW_JOB], now)) == 1  # failed 不断连击
    _add(db, "event_watch", _t("2026-07-30T11:30:00"), output="{'status': 'ok', 'fetched': 5}")
    assert find_problems(db, [EW_JOB], _t("2026-07-30T11:40:00")) == []


def test_normalize_failed_two_in_a_row(db):
    ok = "{'status': 'ok', 'fetched': 200, 'new_events': 3, 'normalize_failed': 0, 'triggered': 0}"
    bad = "{'status': 'ok', 'fetched': 200, 'new_events': 0, 'normalize_failed': 2, 'triggered': 0}"
    quiet = "{'status': 'ok', 'fetched': 200, 'new_events': 0, 'triggered': 0}"  # 无新新闻：没走归一化
    _add(db, "event_watch", _t("2026-10-19T08:00:00"), output=ok)
    _add(db, "event_watch", _t("2026-10-19T08:30:00"), output=bad)
    keys = lambda now: [f["key"].split(":")[1] for f in find_problems(db, [EW_JOB], now)]  # noqa: E731
    assert "normalize_failed" not in keys(_t("2026-10-19T08:40:00"))   # 一次偶发不报
    _add(db, "event_watch", _t("2026-10-19T09:00:00"), output=quiet)   # 安静轮不打断连击
    _add(db, "event_watch", _t("2026-10-19T09:30:00"), output=bad)
    assert "normalize_failed" in keys(_t("2026-10-19T09:40:00"))
    _add(db, "event_watch", _t("2026-10-19T10:00:00"), output=ok)      # 恢复 → 消警
    assert "normalize_failed" not in keys(_t("2026-10-19T10:10:00"))


def test_find_failed_verdicts(tmp_path):
    from openinvest.jobs.job_watchdog import find_failed_verdicts
    now = _t("2026-10-19T10:00:00")
    d = tmp_path / "2026-10-19"
    d.mkdir()
    md = "**Symbol**: {s}\n**Verdict**: {v} (confidence {c})\n\n## Input Health (deterministic)\n\n```json\n{h}\n```\n"
    (d / "OK.md").write_text(md.format(s="OK", v="HOLD", c="0.6", h='{"worker_unavailable": []}'))
    (d / "DEAD.md").write_text(md.format(s="DEAD", v="UNCLEAR", c="0.0",
                                         h='{"worker_unavailable": ["macro", "quant"], "cio_unclear": true}'))
    (d / "HALF.md").write_text(md.format(s="HALF", v="HOLD", c="0.4", h='{"worker_unavailable": ["risk"]}'))
    (tmp_path / "2026-10-10").mkdir()   # 更早的日期不扫
    (tmp_path / "2026-10-10" / "OLD.md").write_text(md.format(s="OLD", v="UNCLEAR", c="0", h="{}"))
    found = find_failed_verdicts(tmp_path, now)
    assert sorted(f["key"] for f in found) == ["verdict_failed:2026-10-19/DEAD", "verdict_failed:2026-10-19/HALF"]
    assert any("UNCLEAR" in f["text"] for f in found) and any("risk" in f["text"] for f in found)


# ---------- run()：24h 去重 + 投递失败回滚 ----------

@pytest.fixture
def wired(db, tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(runner, "_load_job_configs", lambda: [
        {"name": "event_watch", "schedule": EW_CRON, "timezone": "Asia/Shanghai", "enabled": True},
        {"name": "dreaming", "schedule": "0 3 * * *", "timezone": "Asia/Shanghai", "enabled": False},
    ])
    monkeypatch.setattr(runner, "_resolve_schedule", lambda name, s: s)
    store = MemoryStore(root=tmp_path / "memory")
    monkeypatch.setattr(job_watchdog, "MemoryStore", lambda: store)
    monkeypatch.setattr(job_watchdog, "_send", lambda findings: sent.append(findings) or {"notification_id":"synthetic","accepted":True})
    return db, sent


def test_21_day_gap_alerts_once_per_24h_not_hourly(wired):
    db, sent = wired
    _seed_event_watch_until(db, _t("2026-07-30T17:30:00"))
    now, end = _t("2026-07-30T18:07:00"), _t("2026-08-20T15:07:00")
    alert_times = []
    while now <= end:  # 按 yml 的每小时第 7 分钟巡检，整整 21 天
        before = len(sent)
        job_watchdog.run(now=now)
        if len(sent) > before:
            alert_times.append(now)
        now += timedelta(hours=1)
    assert alert_times[0] == _t("2026-07-30T19:07:00")  # 停摆约 1 小时内首报
    assert len(alert_times) == 21  # 首报 + 每 24h 提醒一次，而不是 ~500 封
    assert all(b - a >= timedelta(hours=24) for a, b in zip(alert_times, alert_times[1:]))


def test_send_failure_unclaims_so_next_run_retries(wired, monkeypatch):
    db, sent = wired
    _seed_event_watch_until(db, _t("2026-07-30T17:30:00"))

    def _down(findings):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(job_watchdog, "_send", _down)
    with pytest.raises(RuntimeError):
        job_watchdog.run(now=_t("2026-07-30T19:07:00"))
    monkeypatch.setattr(job_watchdog, "_send", lambda f: sent.append(f) or {"notification_id":"synthetic","accepted":True})
    out = job_watchdog.run(now=_t("2026-07-30T20:07:00"))
    assert len(sent) == 1 and out["alerted"]


def test_disabled_jobs_not_checked(wired):
    db, sent = wired
    _add(db, "dreaming", _t("2026-07-01T03:00:00"))  # 早停了，但 disabled
    out = job_watchdog.run(now=_t("2026-07-30T19:07:00"))
    assert out["jobs_checked"] == 1 and out["findings"] == [] and sent == []


# ---------- 调度接入：--once job_watchdog 能跑 ----------

def test_job_watchdog_yml_registered_and_runs_once(db, tmp_path, monkeypatch):
    cfg = next(c for c in runner._load_job_configs() if c["name"] == "job_watchdog")
    assert cfg["enabled"] is True
    CronTrigger.from_crontab(cfg["schedule"], timezone=cfg["timezone"])
    assert runner._resolve_entry(cfg["entry"]) is job_watchdog.run

    monkeypatch.setattr(job_watchdog, "MemoryStore", lambda: MemoryStore(root=tmp_path / "memory"))
    monkeypatch.setattr(job_watchdog, "_send", lambda f: pytest.fail("空库不该告警"))
    assert runner.cmd_once("job_watchdog") == 0
    rows = db.execute("SELECT job_name, status FROM job_runs").fetchall()
    assert rows == [("job_watchdog", "success")]



def test_interrupted_run_with_finished_at_is_not_hung(db):
    """KeyboardInterrupt/SystemExit 绕过 except Exception：status 停在 running 但 finished_at 已落。"""
    _seed_event_watch_until(db, _t("2026-07-30T17:30:00"))
    db.execute(
        "INSERT INTO job_runs (job_name, started_at, finished_at, status) VALUES (?, ?, ?, 'running')",
        ("event_watch", _t("2026-07-30T18:00:00").isoformat(timespec="seconds"),
         _t("2026-07-30T18:00:20").isoformat(timespec="seconds")),
    )
    db.commit()
    found = find_problems(db, [EW_JOB], _t("2026-07-30T19:07:00"))
    assert not any(":hung:" in f["key"] for f in found)


@pytest.mark.parametrize(("failed_after_data", "email_state"), [(False, "failed"), (True, "unknown")])
def test_email_failure_after_dm_delivered_does_not_repeat_dm(db, tmp_path, monkeypatch, failed_after_data, email_state):
    from contextlib import contextmanager
    import smtplib
    from unittest.mock import Mock

    from openinvest.core.config import set_config_override
    from openinvest.services.notification_outbox import NotificationOutbox

    monkeypatch.setattr(runner, "_load_job_configs", lambda: [
        {"name": "event_watch", "schedule": EW_CRON, "timezone": "Asia/Shanghai", "enabled": True},
    ])
    monkeypatch.setattr("openinvest.core.memory_store.MEMORY_ROOT", tmp_path / "memory")
    monkeypatch.setattr("openinvest.paths.INVEST_ROOT", tmp_path)
    monkeypatch.setenv("EMAIL_SENDER", "sender@example.invalid")
    monkeypatch.setenv("EMAIL_PASSWORD", "synthetic")
    set_config_override({"event": {"email_enabled": True, "email_mode": "all"}})

    dms, connections = [], []
    def accept_dm(message, *, notification_id):
        dms.append(notification_id)
        return {"accepted": True, "status": "accepted", "target": "synthetic"}

    smtp_protocol = smtplib.SMTP

    @contextmanager
    def smtp(*args, **kwargs):
        connections.append(args)
        if not failed_after_data:
            raise smtplib.SMTPConnectError(421, b"synthetic unavailable")
        server = Mock(spec=smtp_protocol)
        server.sendmail.side_effect = smtplib.SMTPServerDisconnected("synthetic DATA receipt lost")
        yield server

    monkeypatch.setattr("openinvest.services.discord_notify.send_discord_alert_receipt", accept_dm)
    monkeypatch.setattr(smtplib, "SMTP", smtp)
    _seed_event_watch_until(db, _t("2026-07-30T17:30:00"))
    job_watchdog.run(now=_t("2026-07-30T19:07:00"))
    job_watchdog.run(now=_t("2026-07-30T20:07:00"))
    [ident] = dms
    box = NotificationOutbox(MemoryStore())
    receipt = box.receipt(ident)["channels"]
    assert receipt["discord"]["status"] == "accepted"
    assert receipt["email"]["status"] == email_state
    assert len(connections) == 1

    with box.connection() as conn:
        (retry_at,) = conn.execute(
            "SELECT retry_at FROM deliveries WHERE notification_id=? AND channel='email'", (ident,)
        ).fetchone()
    box.flush(only_id=ident, now=datetime.fromtimestamp(retry_at + 1).astimezone())
    assert dms == [ident]
    assert len(connections) == (1 if failed_after_data else 2)
    assert box.receipt(ident)["channels"]["email"]["status"] == email_state


def test_schedule_change_does_not_count_old_cron_misses_as_stale(db):
    """2026-10-08 实际误报：dca_daily 从 15:00 改成 30 15,18,21 并于 12:18 部署，看门狗拿新 cron
    去套旧 cron 下 10-07 15:00 的最后一次运行，报"应在 10-07 15:30/18:30 启动"。"""
    job = ("dca_daily", "30 15,18,21 * * mon-fri", "Asia/Shanghai")
    _add(db, "dca_daily", _t("2026-10-07T15:00:00"))
    since = {"dca_daily": _t("2026-10-08T12:18:00")}
    # 不传生效时刻（--once / 旧行为）→ 误报
    assert find_problems(db, [job], _t("2026-10-08T14:07:00"))
    # 传了 → 新 cron 生效后还没到该跑的时刻，不报
    assert find_problems(db, [job], _t("2026-10-08T14:07:00"), since) == []
    # 新 cron 生效后 15:30、18:30 都没跑 → 照样报停摆
    late = find_problems(db, [job], _t("2026-10-08T22:00:00"), since)
    assert len(late) == 1 and ":stale:" in late[0]["key"]


# ---------- (d) 单个新闻源断流 ----------

def _h(last_run, last_ok):
    return {"last_run": last_run, "last_ok": last_ok}


def test_silent_source_alerts_only_for_sources_that_used_to_work():
    latest = "2026-10-13T12:00:00+00:00"
    health = {
        "yfinance": _h(latest, "2026-09-30T14:30:00+00:00"),       # 断了 13 天 → 报
        "rss:ft_markets": _h(latest, "2026-10-13T06:00:00+00:00"),      # 6h 前还有 → 不报
        "akshare": _h(latest, None),                                    # 从没抓到过 → 没基线不报
        "rss:yahoo_finance_headline": _h("2026-10-08T00:00:00+00:00",   # 已从配置移除 → 不报
                                         "2026-09-24T12:30:00+00:00"),
    }
    found = job_watchdog.find_silent_sources(health)
    assert [f["key"] for f in found] == ["news_source:yfinance:2026-09-30T14:30:00+00:00"]
    assert "12.9 天" in found[0]["text"]
    assert job_watchdog.find_silent_sources({}) == []


def test_silent_source_measured_against_latest_run_not_now():
    # event_watch 自己停了（归 stale 报）时，不能把每个源都算成断流
    health = {"rss:ft_markets": _h("2026-10-01T12:00:00+00:00", "2026-10-01T11:30:00+00:00")}
    assert job_watchdog.find_silent_sources(health) == []


def test_run_alerts_silent_source_once_per_24h(wired):
    db, sent = wired
    _seed_event_watch_until(db, _t("2026-10-13T20:00:00"))
    store = job_watchdog.MemoryStore()
    store.state_set("news_source_health", {
        "yfinance": _h("2026-10-13T12:00:00+00:00", "2026-10-12T10:00:00+00:00"),
    })
    job_watchdog.run(now=_t("2026-10-13T20:07:00"))
    job_watchdog.run(now=_t("2026-10-13T21:07:00"))
    assert len(sent) == 1 and "yfinance" in sent[0][0]["text"]


# ---------- (f) failed：yml 标了 alert_on_failure 的 job，最近一次运行 failed 就报 ----------
# 此前 failed 只落 job_runs、看门狗从不据它告警（backup 的 docstring 却写着"据此告警"）。

FLAGGED = "fund_confirm"
FC_CRON = "0,30 21-23 * * mon-fri"
FC_JOB = (FLAGGED, FC_CRON, "Asia/Shanghai")


def _add_err(conn, job, started, status, error=None, secs=5):
    _add(conn, job, started, status=status, secs=secs)
    if error:
        conn.execute("UPDATE job_runs SET error = ? WHERE id = (SELECT MAX(id) FROM job_runs)", (error,))
        conn.commit()


def test_failed_last_run_of_flagged_job_is_reported(db):
    _add(db, FLAGGED, _t("2026-01-05T21:00:00"))
    _add_err(db, FLAGGED, _t("2026-01-05T21:30:00"), "failed", "RuntimeError: fund_confirm: 1 笔在途单确认失败")
    found = find_problems(db, [FC_JOB], _t("2026-01-05T22:07:00"), alert_on_failure={FLAGGED})
    assert len(found) == 1
    assert found[0]["key"] == f"{FLAGGED}:failed:2026-01-05" and "运行失败" in found[0]["text"]
    assert "1 笔在途单确认失败" in found[0]["text"] and found[0]["since"] == _t("2026-01-05T21:30:05")


def test_unflagged_job_failure_is_still_only_logged(db):
    """默认不标 = 行为不变：失败只落库，不进 findings。"""
    _add_err(db, FLAGGED, _t("2026-01-05T21:30:00"), "failed", "RuntimeError: x")
    assert find_problems(db, [FC_JOB], _t("2026-01-05T22:07:00")) == []
    assert find_problems(db, [FC_JOB], _t("2026-01-05T22:07:00"), alert_on_failure={"backup"}) == []   # 标的是别的 job


def test_recovered_job_is_not_reported_only_the_latest_run_counts(db):
    _add_err(db, FLAGGED, _t("2026-01-05T21:00:00"), "failed", "boom")
    _add(db, FLAGGED, _t("2026-01-05T21:30:00"))                                  # 下一次成功 = 恢复
    assert find_problems(db, [FC_JOB], _t("2026-01-05T22:07:00"), alert_on_failure={FLAGGED}) == []


def test_running_row_is_skipped_to_the_last_finished_run(db):
    _add_err(db, FLAGGED, _t("2026-01-05T21:00:00"), "failed", "boom")
    _add(db, FLAGGED, _t("2026-01-05T21:30:00"), status="running")                # 正在跑的一行不算"最近一次结果"
    found = find_problems(db, [FC_JOB], _t("2026-01-05T21:31:00"), alert_on_failure={FLAGGED})
    assert [f["key"] for f in found] == [f"{FLAGGED}:failed:2026-01-05"]


def test_day_in_key_is_the_jobs_own_timezone_date(db):
    """北京 2026-01-06 02:00 的失败（UTC 还是 01-05）按 Asia/Shanghai 记成 01-06。"""
    started = datetime.fromisoformat("2026-01-05T18:00:00+00:00")
    _add_err(db, "verdict_review", started, "failed", "boom")
    found = find_problems(db, [("verdict_review", "0 2 * * *", "Asia/Shanghai")], started + timedelta(hours=1),
                          alert_on_failure={"verdict_review"})
    assert found[0]["key"] == "verdict_review:failed:2026-01-06"


def test_timeout_of_flagged_job_is_reported_exactly_once(db):
    """timeout 本来就对所有 job 报（判据 e）；标了 alert_on_failure 的 job 不能因此多报一条。"""
    _add_err(db, FLAGGED, _t("2026-01-05T21:30:00"), "timeout", "TimeoutError: x", secs=600)
    found = find_problems(db, [FC_JOB], _t("2026-01-05T22:07:00"), alert_on_failure={FLAGGED})
    assert len(found) == 1 and ":timeout:" in found[0]["key"]


@pytest.fixture
def wired_flagged(db, tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(runner, "_load_job_configs", lambda: [
        {"name": FLAGGED, "schedule": FC_CRON, "timezone": "Asia/Shanghai", "enabled": True, "alert_on_failure": True},
        {"name": "pnl_snapshot", "schedule": "0 9-23/2 * * mon-fri", "timezone": "Asia/Shanghai", "enabled": True},
        {"name": "backup", "schedule": "30 3 * * *", "timezone": "Asia/Shanghai", "enabled": False, "alert_on_failure": True},
    ])
    monkeypatch.setattr(runner, "_resolve_schedule", lambda name, s: s)
    store = MemoryStore(root=tmp_path / "memory")
    monkeypatch.setattr(job_watchdog, "MemoryStore", lambda: store)
    monkeypatch.setattr(job_watchdog, "_send", lambda findings: sent.append(findings) or {"notification_id":"synthetic","accepted":True})
    return db, sent


def test_run_alerts_a_failed_flagged_job_once_per_day_not_per_run(wired_flagged):
    db, sent = wired_flagged
    # 21:00 / 21:30 / 22:00 三次连续失败，看门狗每小时第 7 分钟巡检
    for hh, mm in ((21, 0), (21, 30), (22, 0)):
        _add_err(db, FLAGGED, _t(f"2026-01-05T{hh}:{mm:02d}:00"), "failed", "RuntimeError: boom")
    out1 = job_watchdog.run(now=_t("2026-01-05T22:07:00"))
    out2 = job_watchdog.run(now=_t("2026-01-05T23:07:00"))                       # 同一天再巡检：不重复
    assert len(sent) == 1 and out1["alerted"] and out2["alerted"] == []
    assert "fund_confirm" in sent[0][0]["text"] and "boom" in sent[0][0]["text"]
    # 次日又失败 = 新的 (job, 当日) → 再报一次
    _add_err(db, FLAGGED, _t("2026-01-06T21:30:00"), "failed", "RuntimeError: boom again")
    job_watchdog.run(now=_t("2026-01-06T22:07:00"))
    assert len(sent) == 2 and "boom again" in sent[1][0]["text"]


def test_run_ignores_unflagged_and_disabled_jobs_and_recovery(wired_flagged):
    db, sent = wired_flagged
    _add_err(db, "pnl_snapshot", _t("2026-01-05T21:00:00"), "failed", "RuntimeError: x")      # enabled 但没标
    _add_err(db, "backup", _t("2026-01-05T03:30:00"), "failed", "RuntimeError: x")             # 标了但 disabled
    _add_err(db, FLAGGED, _t("2026-01-05T21:00:00"), "failed", "boom")
    _add(db, FLAGGED, _t("2026-01-05T21:30:00"))                                              # 已恢复
    out = job_watchdog.run(now=_t("2026-01-05T21:40:00"))
    assert sent == [] and out["findings"] == []


def test_run_failure_alert_send_failure_unclaims_so_next_run_retries(wired_flagged, monkeypatch):
    db, sent = wired_flagged
    _add_err(db, FLAGGED, _t("2026-01-05T21:30:00"), "failed", "boom")

    def _down(findings):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(job_watchdog, "_send", _down)
    with pytest.raises(RuntimeError):
        job_watchdog.run(now=_t("2026-01-05T22:07:00"))
    monkeypatch.setattr(job_watchdog, "_send", lambda f: sent.append(f) or {"notification_id":"synthetic","accepted":True})
    out=job_watchdog.run(now=_t("2026-01-05T23:07:00"))
    assert len(out["alerted"]) == 2  # Both findings retained in the single summary.
    assert len(sent) == 1 and len(sent[0]) == 2


def test_shipped_ymls_flag_exactly_the_jobs_that_should_alert_on_failure():
    cfgs = {c["name"]: c for c in runner._load_job_configs()}
    flagged = {n for n, c in cfgs.items() if c.get("alert_on_failure", False) is True}
    assert flagged == {"fund_confirm", "backup", "verdict_review", "price_sentinel", "learning_review", "notification_delivery"}
    assert all(isinstance(c.get("alert_on_failure", False), bool) for c in cfgs.values())


def test_summary_does_not_cap_timeouts_or_confuse_them_with_decisions(db):
    now = _t("2026-12-12T14:07:00")
    jobs = [EW_JOB, ("notification_delivery", "* * * * *", "Asia/Shanghai")]
    # Exactly on the *previous* boundary, outside this window.
    _add(db, "event_watch", now - timedelta(days=1, seconds=5), secs=5, status="timeout")
    for i in reversed(range(33)):
        start = now - timedelta(minutes=30 * i + 1)
        _add_err(db, "event_watch", start.astimezone(ZoneInfo("UTC")), "timeout", "PRIVATE_CONFIG")
    for i in range(386):
        _add(db, "notification_delivery", now - timedelta(minutes=386 - i),
             status="timeout" if i < 129 else "success")
    _add(db, "disabled", now - timedelta(minutes=1), status="timeout")
    _add(db, "notification_delivery", now, status="timeout")  # completed after the cutoff
    found = find_problems(db, jobs, now)
    assert len(found) == 162
    assert len({f["key"] for f in found}) == 162
    stats = job_watchdog._summary_text(found + [
        {"key": "news_source_error:PRIVATE_CONFIG:time"},
        {"key": "agent_news_unfinished:time", "active_news": 9, "expired_news": 31},
        {"key": "quality:reasoning_review:symbol:PRIVATE_CONFIG"},
        {"key": "quality:ledger_sources:PRIVATE_CONFIG"},
        *[{"key": f"quality:plan_parent:{i}"} for i in range(3)],
    ])
    assert "2 类任务共超时 162 次" in stats
    assert "新闻监控 33/33，最近一次超时" in stats
    assert "通知投递 129/386，最近一次成功" in stats
    assert "新闻来源异常 1 项" in stats
    assert "新闻待处理 9 条，另有 31 条已过期未处理" in stats
    assert "未通过核验的分析 1 项" in stats and "历史计划异常记录 3 项" in stats
    assert "账本来源或数量待核实 1 项" in stats
    assert "PRIVATE_CONFIG" not in stats and "disabled" not in stats


def test_timeout_summary_respects_completion_order_and_does_not_leak_job_names(db):
    now = _t("2026-12-12T14:07:00")
    _add(db, "PRIVATE_CUSTOM_JOB", now - timedelta(minutes=10), secs=600, status="timeout")
    _add(db, "PRIVATE_CUSTOM_JOB", now - timedelta(minutes=5), status="success")
    _add(db, "PRIVATE_CUSTOM_JOB", now, status="running")
    summary = job_watchdog._summary_text(find_problems(
        db, [("PRIVATE_CUSTOM_JOB", "* * * * *", "Asia/Shanghai")], now,
    ))
    assert "其他后台任务 1/2，最近一次超时" in summary
    assert "PRIVATE_CUSTOM_JOB" not in summary
