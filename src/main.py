
import sys
import signal
import socket
import os
import traceback
from datetime import datetime
import time
from pathlib import Path
import threading
import sqlite3
from typing import Any, Callable, Dict, List, Optional

# 添加src目录到Python路径，解决模块导入问题
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import Config
from utils.logger import setup_logging
from utils.logtime_display import (
    apply_process_timezone,
    describe_logtime_skew,
    display_now_str,
    set_logtime_skew_state_path,
)
from utils.push_stats import init as init_push_stats
from utils.notification_outbox import NotificationOutbox, OutboxWriteError
from monitor.db_log_poller import DBLogPoller
from monitor.backup_db_poller import (
    BackupDBPoller,
    BACKUP_FAILED_EVENT,
    BACKUP_PARTIAL_EVENT,
    BACKUP_POLL_EVENTS,
    BACKUP_SUCCESS_EVENT,
)
from monitor.media_db_poller import MediaDBPoller
from monitor.media_summary import MEDIA_SUMMARY_EVENT
from monitor.trim_activity_poller import TrimActivityPoller
from monitor.photo_db_poller import PHOTO_POLL_EVENTS, PhotoDBPoller
from monitor.music_db_poller import MUSIC_POLL_EVENTS, MusicDBPoller
from monitor.music_summary import MUSIC_SUMMARY_EVENT
from monitor.scheduler_db_poller import (
    SchedulerDBPoller,
    SCHEDULER_POLL_EVENTS,
    SCHEDULER_TASK_SUCCESS_EVENT,
    SCHEDULER_TASK_FAILED_EVENT,
    SCHEDULER_TASK_CONDITION_FAILED_EVENT,
)
from monitor.docker_events_poller import DOCKER_POLL_EVENTS, DockerEventsPoller
from monitor.docker_socket_access import check_docker_socket_access
from monitor.event_processor import EventProcessor
from monitor.nas_patrol import start_nas_patrol_thread
from monitor.wan_ip_monitor import start_wan_ip_monitor_thread
from monitor.ssh_journal_poller import (
    SSH_DISABLED,
    SSH_ENABLED,
    SSH_JOURNAL_EVENTS,
    SSH_SERVICE_SWITCH_EVENTS,
    SshJournalPoller,
)
from monitor.ssh_open_watch import SSH_OPEN_TIMEOUT, SshOpenWatch
from monitor.sqlite_uri import probe_readonly_sqlite
from notifier.unified_notifier import UnifiedNotifier
from web.ui_app import start_ui_server_in_background
from web.access_diagnostics import database_access_issue
from utils.access_guidance import journal_permission_action
from utils.app_info import get_app_version

# 仅当 monitor_events 包含对应事件时才轮询各库（避免空跑）
TRIMMEDIA_POLL_EVENTS = frozenset({"TRIM_RESOURCE_ADDED", "TRIM_SCRAPE_SUCCESS"})
TRIMACTIVITY_POLL_EVENTS = frozenset({"MEDIA_LOGIN_SUCC", "MEDIA_LOGOUT"})


class Application:
    """主应用程序"""
    
    def __init__(self):
        """初始化应用"""
        self._reload_lock = threading.RLock()
        self.config = None
        self.notifier = None
        self.event_processor = None
        self.log_poller = None
        self.backup_poller = None
        self.media_db_poller = None
        self.trim_activity_poller = None
        self.photo_db_poller = None
        self.music_db_poller = None
        self.scheduler_db_poller = None
        self.docker_events_poller = None
        self.ssh_journal_poller = None
        self.ssh_open_watch = None
        self.logger = None
        self.running = False
        self.notification_health_thread = None
        self._nas_patrol_thread = None
        self._wan_ip_monitor_thread = None
        self._ui_server = None
        self._exit_code = 0
        self._unified_batch_buf: List[Dict[str, Any]] = []
        self._unified_batch_lock = threading.Lock()
        self._unified_delivery_lock = threading.Lock()
        self._batch_outbox: Optional[NotificationOutbox] = None
        self._unified_flush_stop = threading.Event()
        self._unified_flush_thread: Optional[threading.Thread] = None

    def _print_banner(self):
        """打印启动横幅"""
        tz_label = apply_process_timezone()
        # 先加载上次落盘的校准，横幅才不会在重启后误显示 +0
        cursor_dir = str(getattr(self.config, "cursor_dir", "") or "").strip()
        if cursor_dir:
            set_logtime_skew_state_path(Path(cursor_dir) / "logtime_skew.json")
        banner = f"""
        启动时间: {display_now_str()}
        运行时区: {tz_label}，TZ={os.environ.get('TZ') or '系统默认'}
        日志库时间校准: {describe_logtime_skew()}
        监控模式: 数据库轮询 (logger_data.db3 log 表)
        通知方式: 企业微信/企业微信应用/钉钉/飞书机器人/Bark/PushPlus/魔法推送/SMTP邮件/通用Webhook/MeoW

        """
        print(banner)

    def _take_unified_batch_buf(self) -> List[Dict[str, Any]]:
        """取出并清空外部库汇总队列（拷贝列表，避免与 extend 并发共享同一 list 引用）。"""
        with self._unified_batch_lock:
            if not self._unified_batch_buf:
                return []
            taken = list(self._unified_batch_buf)
            self._unified_batch_buf = []
            return taken

    def _poll_outbox(self) -> Optional[NotificationOutbox]:
        cursor_dir = str(getattr(self.config, "cursor_dir", "") or "").strip()
        if not cursor_dir:
            return None
        if self._batch_outbox is None:
            self._batch_outbox = NotificationOutbox(cursor_dir)
        return self._batch_outbox

    def _enqueue_unified_batch_items(self, items: List[Dict[str, Any]]) -> None:
        """影视/相册/Docker/备份/任务计划 等先入队，在主日志下一轮汇总时或定时刷盘时合并推送。"""
        if not items:
            return
        from monitor.batch_dedupe import dedupe_poll_batch_items

        merged = dedupe_poll_batch_items(list(items))
        if not merged:
            return
        with self._unified_batch_lock:
            try:
                outbox = self._poll_outbox()
            except Exception as exc:
                raise OutboxWriteError("轮询待发数据库不可用") from exc
            if outbox is not None:
                # 必须先提交入队事务，调用方才可推进各数据源游标。
                try:
                    outbox.enqueue_poll(merged)
                except Exception as exc:
                    raise OutboxWriteError("轮询事件未能持久化入队") from exc
                return
            self._unified_batch_buf.extend(merged)
            self._unified_batch_buf = dedupe_poll_batch_items(self._unified_batch_buf)

    def _dispatch_batch_events(self, batch_events: List[Dict[str, Any]]) -> None:
        """主日志轮询汇总：与队列中已等待的外部库事件（含备份/任务计划）合并为一次 POLL_BATCH_SUMMARY。"""
        if not self.event_processor:
            return
        for it in batch_events:
            if isinstance(it, dict) and "source" not in it:
                it["source"] = "db"
        self._enqueue_unified_batch_items(batch_events)
        self._flush_unified_batch_pending_only()

    def _flush_unified_batch_pending_only(self) -> None:
        """仅刷出队列中外部库事件（无主日志本轮时由定时线程调用）。"""
        if not self.event_processor:
            return
        if not self._unified_delivery_lock.acquire(blocking=False):
            return
        try:
            outbox = self._poll_outbox()
            if outbox is not None:
                selected = set(getattr(self.config, "monitor_events", []) or [])
                # 热加载瞬间 monitor_events 为空：不要 claim（否则会写入 last_attempt，卡住队列约 60s），也不要 ack
                if not selected:
                    return
                job = outbox.claim_poll(time.time())
                if job is None:
                    return
                buf = [item for item in job["items"] if item.get("event_type") in selected]
                if not buf:
                    # 批次里全是已取消勾选的类型：按文档不再投递，确认删除
                    outbox.ack_poll(job["ids"])
                    return
                result = self.event_processor.process_batch_events(buf)
                if result is not False and getattr(result, "success", None) is not False:
                    outbox.ack_poll(job["ids"])
                return
            buf = self._take_unified_batch_buf()
            if not buf:
                return
            try:
                result = self.event_processor.process_batch_events(buf)
                if result is False or getattr(result, "success", None) is False:
                    self._enqueue_unified_batch_items(buf)
            except Exception:
                self._enqueue_unified_batch_items(buf)
                raise
        except Exception as e:
            if self.logger:
                self.logger.error("轮询汇总（外部库队列）推送失败: %s", e, exc_info=True)
        finally:
            self._unified_delivery_lock.release()

    def _unified_batch_flush_loop(self) -> None:
        while True:
            if self._unified_flush_stop.is_set() or not self.running:
                break
            interval = max(1, int(getattr(self.config, "logger_poll_interval", 5) or 5))
            if self._unified_flush_stop.wait(timeout=float(interval)):
                break
            self._flush_unified_batch_pending_only()

    def _start_unified_batch_flush_thread(self) -> None:
        if self._unified_flush_thread and self._unified_flush_thread.is_alive():
            return
        if not self.event_processor:
            return
        outbox = self._poll_outbox()
        if not getattr(self.config, "poll_batch_summary_enabled", False) and not (
            outbox is not None and outbox.poll_items()
        ):
            return
        self._unified_flush_stop.clear()
        t = threading.Thread(target=self._unified_batch_flush_loop, name="UnifiedPollBatchFlush", daemon=True)
        self._unified_flush_thread = t
        t.start()

    def _stop_unified_batch_flush_thread(self) -> None:
        self._unified_flush_stop.set()
        if self._unified_flush_thread and self._unified_flush_thread.is_alive():
            join_secs = max(8, int(getattr(self.config, "logger_poll_interval", 5) or 5) + 3)
            self._unified_flush_thread.join(timeout=float(join_secs))
        self._unified_flush_thread = None

    def _refresh_poll_batch_summary_thread(self) -> None:
        """按配置启动或停止外部库汇总队列的定时刷盘线程。"""
        if not self.config or not self.event_processor:
            self._stop_unified_batch_flush_thread()
            self._flush_unified_batch_pending_only()
            return
        if getattr(self.config, "poll_batch_summary_enabled", False):
            self._start_unified_batch_flush_thread()
        else:
            self._stop_unified_batch_flush_thread()
            self._flush_unified_batch_pending_only()
            self._start_unified_batch_flush_thread()


    def _probe_db_readable(
        self,
        label: str,
        path: str,
        *,
        table_probe_sql: Optional[str] = None,
    ) -> bool:
        """检查 SQLite 路径是否可读（与轮询器相同的只读/immutable 策略）。"""
        db_path = (path or "").strip()
        if not db_path:
            return False
        try:
            probe_readonly_sqlite(db_path, timeout=3.0, table_probe_sql=table_probe_sql)
            return True
        except Exception as e:
            if self.logger:
                self.logger.warning("%s 不可访问: %s (%s)", label, db_path, e)
            else:
                print(f"⚠ {label} 不可访问: {db_path}（{e}）")
            self._print_db_permission_hint(label, db_path, e)
            return False

    def _print_db_permission_hint(self, label: str, db_path: str, error: Exception) -> None:
        """使用与保存页面一致的诊断，避免缺失或坏库被误判为权限问题。"""
        diagnostic = database_access_issue(label, db_path, sqlite_error=error)
        if diagnostic:
            print(f"  → {label}：{diagnostic['message']} {diagnostic['action']}")
            if diagnostic["commands"]:
                print(diagnostic["commands"])

    def _report_external_db_access(self) -> None:
        """对当前启用的外部数据库做读权限探测，便于快速发现权限问题。"""
        if not self.config:
            return
        me = set(self.config.monitor_events or [])
        if me & BACKUP_POLL_EVENTS:
            self._probe_db_readable("备份库 basic_backup.db3", getattr(self.config, "backup_db_path", "") or "")
        if me & TRIMMEDIA_POLL_EVENTS:
            self._probe_db_readable(
                "影视库 trimmedia.db",
                getattr(self.config, "trim_media_db_path", "") or "",
                table_probe_sql="SELECT 1 FROM item LIMIT 1",
            )
        if me & TRIMACTIVITY_POLL_EVENTS:
            self._probe_db_readable(
                "影视库 trimactivity.db",
                getattr(self.config, "trim_activity_db_path", "") or "",
                table_probe_sql="SELECT 1 FROM user_token LIMIT 1",
            )
        if me & PHOTO_POLL_EVENTS:
            self._probe_db_readable("相册库 photo.db", getattr(self.config, "photo_db_path", "") or "")
        if me & MUSIC_POLL_EVENTS:
            from config_db_paths import diagnostic_db_path
            self._probe_db_readable(
                "音乐库 music.db",
                diagnostic_db_path("music_db_path", getattr(self.config, "music_db_path", "") or ""),
                table_probe_sql="SELECT 1 FROM track LIMIT 1",
            )
        if me & SCHEDULER_POLL_EVENTS:
            self._probe_db_readable("任务计划库 scheduler.db", getattr(self.config, "scheduler_db_path", "") or "")

    def _build_log_poller(self):
        """按配置创建主日志轮询器；logger_db_path 缺失或不可读时返回 None。"""
        if not self.config:
            return None
        logger_db_path = (getattr(self.config, "logger_db_path", "") or "").strip()
        if not logger_db_path:
            if self.logger:
                self.logger.warning("未配置 logger_db_path，主日志库轮询未启用")
            return None
        if not self._probe_db_readable("主日志库 logger_data.db3", logger_db_path):
            return None

        poller = DBLogPoller(
            db_path=logger_db_path,
            cursor_dir=self.config.cursor_dir,
            poll_interval=self.config.logger_poll_interval,
            monitor_events=self.config.monitor_events,
            media_lib_logger_enabled=getattr(self.config, "media_lib_logger_enabled", False),
            media_lib_service_patterns=getattr(self.config, "media_lib_service_patterns", []),
        )
        if getattr(self.config, "poll_batch_summary_enabled", False):
            poller.set_batch_handler(self._dispatch_batch_events)
        else:
            poller.set_batch_handler(None)
        return poller
    
    def initialize(self) -> bool:
        """初始化应用组件"""
        try:
            print("开始初始化应用组件...")
            
            # 加载配置（可不配置 Webhook，部署后通过 UI 配置）
            self.config = Config()
            init_push_stats(self.config.cursor_dir)
            has_webhook = any([
                self.config.wechat_webhook_url,
                self.config.dingtalk_webhook_url,
                self.config.feishu_webhook_url,
                self.config.bark_url,
                self.config.pushplus_params,
                getattr(self.config, "magic_push_params", "") or "",
                getattr(self.config, "smtp_params", "") or "",
                getattr(self.config, "wecom_app_params", "") or "",
                getattr(self.config, "webhook_params", "") or "",
                getattr(self.config, "meow_params", "") or "",
            ])
            if has_webhook:
                print("配置加载完成（已配置推送渠道）")
            else:
                print("配置加载完成（未配置推送渠道，可在 Web 配置页面添加）")
            
            # 设置日志
            self.logger = setup_logging(self.config)

            self._print_banner()
            print(f"监控事件（{len(self.config.monitor_events)} 项）: {', '.join(self.config.monitor_events)}")

            if not has_webhook:
                print("未配置推送渠道：不轮询数据库、不推送消息，仅提供 Web 配置页面。")
                return True

            self.notifier = UnifiedNotifier(self.config)
            self.event_processor = EventProcessor(self.notifier, self.config)
            self.log_poller = self._build_log_poller()
            self._sync_optional_pollers()

            enabled_sources = []
            if self.log_poller:
                enabled_sources.append("主日志库")
            if self.backup_poller:
                enabled_sources.append("备份库")
            if self.media_db_poller:
                enabled_sources.append("trimmedia")
            if self.trim_activity_poller:
                enabled_sources.append("trimactivity")
            if self.photo_db_poller:
                enabled_sources.append("相册")
            if self.music_db_poller:
                enabled_sources.append("音乐库")
            if self.scheduler_db_poller:
                enabled_sources.append("任务计划")
            if self.docker_events_poller:
                enabled_sources.append("Docker 事件")
            if self.ssh_journal_poller and self.ssh_journal_poller.is_available():
                enabled_sources.append("SSH journal")
            print(
                f"已启用轮询源（间隔 {self.config.logger_poll_interval} 秒）: "
                f"{'、'.join(enabled_sources) or '无'}"
            )
            if not self.docker_events_poller and set(self.config.monitor_events or []) & set(DOCKER_POLL_EVENTS):
                ds = (getattr(self.config, "docker_socket_path", "") or "").strip() or "/var/run/docker.sock"
                sock_issue = check_docker_socket_access(ds)
                if sock_issue:
                    print(f"已勾选 Docker 容器事件，但未启动监听：{sock_issue}")
                else:
                    print("Docker 容器事件：依赖未就绪或 docker SDK 不可用，未启动监听")
            journal_ok = bool(
                self.ssh_journal_poller is not None and self.ssh_journal_poller.is_available()
            )
            ssh_events_wanted = bool(set(self.config.monitor_events or []) & set(SSH_JOURNAL_EVENTS))
            ssh_remind_on = bool(self.config.ssh_open_timeout_enabled())
            if not journal_ok and ssh_events_wanted:
                print(
                    "已勾选 SSH 事件，但 journal 不可用：将回退 logger_data 中的 Sshd*；"
                    + journal_permission_action()
                )
            if not journal_ok and ssh_remind_on:
                print(
                    "已开启 SSH 超时提醒，但 journal 不可用：无法检测 SSH 启停，超时提醒不会生效；"
                    + journal_permission_action()
                )

            self._register_db_event_handlers()
            print("初始化完成，开始监控")
            return True
        except Exception as e:
            print(f"初始化失败: {e}")
            traceback.print_exc()
            return False

    def _sync_optional_pollers(self) -> None:
        """按 monitor_events 创建或停止备份库 / trimmedia / trimactivity / photo / music 轮询器。"""
        if not self.config:
            return
        me = set(self.config.monitor_events or [])
        interval = self.config.logger_poll_interval
        cdir = self.config.cursor_dir

        backup_path = (getattr(self.config, "backup_db_path", "") or "").strip()
        backup_ok = self._probe_db_readable("备份库 basic_backup.db3", backup_path) if (me & BACKUP_POLL_EVENTS) else False
        if (me & BACKUP_POLL_EVENTS) and backup_ok:
            if self.backup_poller is None:
                self.backup_poller = BackupDBPoller(
                    db_path=backup_path,
                    cursor_dir=cdir,
                    poll_interval=interval,
                    monitor_events=self.config.monitor_events,
                )
            else:
                self.backup_poller.update_config(
                    monitor_events=self.config.monitor_events,
                    poll_interval=interval,
                    db_path=backup_path,
                )
        else:
            if self.backup_poller is not None:
                self.backup_poller.stop()
                self.backup_poller = None

        trim_media_path = getattr(self.config, "trim_media_db_path", "") or ""
        trim_media_ok = (
            self._probe_db_readable(
                "影视库 trimmedia.db",
                trim_media_path,
                table_probe_sql="SELECT 1 FROM item LIMIT 1",
            )
            if (me & TRIMMEDIA_POLL_EVENTS)
            else False
        )
        if (me & TRIMMEDIA_POLL_EVENTS) and trim_media_ok:
            if self.media_db_poller is None:
                self.media_db_poller = MediaDBPoller(
                    db_path=trim_media_path,
                    cursor_dir=cdir,
                    poll_interval=interval,
                    monitor_events=self.config.monitor_events,
                )
            else:
                self.media_db_poller.update_config(
                    monitor_events=self.config.monitor_events,
                    poll_interval=interval,
                    db_path=trim_media_path,
                )
        else:
            if self.media_db_poller is not None:
                if not (me & TRIMMEDIA_POLL_EVENTS):
                    self.media_db_poller.update_config(monitor_events=[])
                self.media_db_poller.stop()
                self.media_db_poller = None

        trim_activity_path = getattr(self.config, "trim_activity_db_path", "") or ""
        trim_activity_ok = (
            self._probe_db_readable(
                "影视库 trimactivity.db",
                trim_activity_path,
                table_probe_sql="SELECT 1 FROM user_token LIMIT 1",
            )
            if (me & TRIMACTIVITY_POLL_EVENTS)
            else False
        )
        if (me & TRIMACTIVITY_POLL_EVENTS) and trim_activity_ok:
            if self.trim_activity_poller is None:
                self.trim_activity_poller = TrimActivityPoller(
                    db_path=trim_activity_path,
                    cursor_dir=cdir,
                    app_name_patterns=getattr(self.config, "media_lib_app_name_patterns", []),
                    poll_interval=interval,
                    monitor_events=self.config.monitor_events,
                )
            else:
                self.trim_activity_poller.update_config(
                    monitor_events=self.config.monitor_events,
                    poll_interval=interval,
                    db_path=trim_activity_path,
                    app_name_patterns=getattr(self.config, "media_lib_app_name_patterns", []),
                )
        else:
            if self.trim_activity_poller is not None:
                self.trim_activity_poller.stop()
                self.trim_activity_poller = None

        photo_path = getattr(self.config, "photo_db_path", "") or ""
        photo_ok = self._probe_db_readable("相册库 photo.db", photo_path) if (me & PHOTO_POLL_EVENTS) else False
        if (me & PHOTO_POLL_EVENTS) and photo_ok:
            if self.photo_db_poller is None:
                self.photo_db_poller = PhotoDBPoller(
                    db_path=photo_path,
                    cursor_dir=cdir,
                    poll_interval=interval,
                    monitor_events=self.config.monitor_events,
                )
            else:
                self.photo_db_poller.update_config(
                    monitor_events=self.config.monitor_events,
                    poll_interval=interval,
                    db_path=photo_path,
                )
        else:
            if self.photo_db_poller is not None:
                self.photo_db_poller.stop()
                self.photo_db_poller = None

        from config_db_paths import diagnostic_db_path
        music_path = diagnostic_db_path(
            "music_db_path", getattr(self.config, "music_db_path", "") or ""
        )
        music_ok = (
            self._probe_db_readable(
                "音乐库 music.db",
                music_path,
                table_probe_sql="SELECT 1 FROM track LIMIT 1",
            )
            if (me & MUSIC_POLL_EVENTS)
            else False
        )
        if (me & MUSIC_POLL_EVENTS) and music_ok:
            if self.music_db_poller is None:
                self.music_db_poller = MusicDBPoller(
                    db_path=music_path,
                    cursor_dir=cdir,
                    poll_interval=interval,
                    monitor_events=self.config.monitor_events,
                )
            else:
                self.music_db_poller.update_config(
                    monitor_events=self.config.monitor_events,
                    poll_interval=interval,
                    db_path=music_path,
                )
        else:
            if self.music_db_poller is not None:
                if not (me & MUSIC_POLL_EVENTS):
                    self.music_db_poller.update_config(monitor_events=[])
                self.music_db_poller.stop()
                self.music_db_poller = None

        scheduler_path = getattr(self.config, "scheduler_db_path", "") or ""
        scheduler_ok = self._probe_db_readable("任务计划库 scheduler.db", scheduler_path) if (me & SCHEDULER_POLL_EVENTS) else False
        if (me & SCHEDULER_POLL_EVENTS) and scheduler_ok:
            if self.scheduler_db_poller is None:
                self.scheduler_db_poller = SchedulerDBPoller(
                    db_path=scheduler_path,
                    cursor_dir=cdir,
                    poll_interval=interval,
                    monitor_events=self.config.monitor_events,
                )
            else:
                self.scheduler_db_poller.update_config(
                    monitor_events=self.config.monitor_events,
                    poll_interval=interval,
                    db_path=scheduler_path,
                )
        else:
            if self.scheduler_db_poller is not None:
                self.scheduler_db_poller.stop()
                self.scheduler_db_poller = None

        docker_sock = (getattr(self.config, "docker_socket_path", "") or "").strip() or "/var/run/docker.sock"
        docker_wanted = bool(me & DOCKER_POLL_EVENTS)
        docker_ok = (
            docker_wanted
            and check_docker_socket_access(docker_sock) is None
        )
        if docker_wanted and docker_ok:
            if self.docker_events_poller is None:
                self.docker_events_poller = DockerEventsPoller(
                    socket_path=docker_sock,
                    cursor_dir=cdir,
                    monitor_events=self.config.monitor_events,
                )
            else:
                self.docker_events_poller.update_config(
                    monitor_events=self.config.monitor_events,
                    socket_path=docker_sock,
                )
        else:
            if self.docker_events_poller is not None:
                self.docker_events_poller.stop()
                self.docker_events_poller = None

        ssh_remind_on = bool(self.config.ssh_open_timeout_enabled())
        ssh_wanted = bool(me & SSH_JOURNAL_EVENTS) or ssh_remind_on
        ssh_ignore_loopback = bool(getattr(self.config, "ssh_ignore_loopback", False))
        ssh_ignore_lan = bool(getattr(self.config, "ssh_ignore_lan", False))
        if ssh_wanted:
            if self.ssh_journal_poller is None:
                self.ssh_journal_poller = SshJournalPoller(
                    cursor_dir=cdir,
                    poll_interval=interval,
                    monitor_events=self.config.monitor_events,
                    ignore_loopback=ssh_ignore_loopback,
                    ignore_lan=ssh_ignore_lan,
                )
            else:
                self.ssh_journal_poller.update_config(
                    monitor_events=self.config.monitor_events,
                    poll_interval=interval,
                    ignore_loopback=ssh_ignore_loopback,
                    ignore_lan=ssh_ignore_lan,
                )
        else:
            if self.ssh_journal_poller is not None:
                self.ssh_journal_poller.stop()
                self.ssh_journal_poller = None

        self._sync_ssh_open_watch(cursor_dir=cdir, remind_on=ssh_remind_on)
        if self.ssh_journal_poller is not None:
            self.ssh_journal_poller.clear_service_hooks()
            if self.ssh_open_watch is not None:
                self.ssh_journal_poller.add_service_hook(self.ssh_open_watch.on_service_event)

        # journal 可用时跳过 logger_data 中的 Sshd*，避免双推；不可用则回退库表。
        # 挂上动态检查，journal 稍后就绪时不必等下次热加载。
        if self.log_poller is not None:
            def _journal_ok() -> bool:
                return bool(
                    self.ssh_journal_poller is not None
                    and self.ssh_journal_poller.is_available()
                )

            self.log_poller.journal_available_checker = _journal_ok
            self.log_poller.skip_ssh_events = _journal_ok()
            self.log_poller.ignore_ssh_loopback = ssh_ignore_loopback
            self.log_poller.ignore_ssh_lan = ssh_ignore_lan

        pbs = bool(getattr(self.config, "poll_batch_summary_enabled", False)) and self.event_processor is not None
        batch_enq = self._enqueue_unified_batch_items if pbs else None
        if self.media_db_poller:
            self.media_db_poller.set_poll_batch_summary(pbs, batch_enq)
        if self.trim_activity_poller:
            self.trim_activity_poller.set_poll_batch_summary(pbs, batch_enq)
        if self.photo_db_poller:
            self.photo_db_poller.set_poll_batch_summary(pbs, batch_enq)
        if self.music_db_poller:
            self.music_db_poller.set_poll_batch_summary(pbs, batch_enq)
        if self.docker_events_poller:
            self.docker_events_poller.set_poll_batch_summary(pbs, batch_enq)
        if self.backup_poller:
            self.backup_poller.set_poll_batch_summary(pbs, batch_enq)
        if self.scheduler_db_poller:
            self.scheduler_db_poller.set_poll_batch_summary(pbs, batch_enq)
        if self.ssh_journal_poller:
            self.ssh_journal_poller.set_poll_batch_summary(pbs, batch_enq)

    def _on_ssh_open_timeout(self, event_data: Dict[str, Any], entry) -> None:
        """SSH 开启超时：需勾选 SSH_OPEN_TIMEOUT，分钟数由配置自定义。"""
        if not self.event_processor or not self.config:
            return
        if self.ssh_open_watch is None:
            return
        if not self.config.ssh_open_timeout_enabled():
            return
        handler = self.event_processor.get_handler(SSH_OPEN_TIMEOUT)
        if handler:
            handler(event_data, entry)

    def _sync_ssh_open_watch(self, *, cursor_dir: str, remind_on: bool) -> None:
        """按配置启停 SSH 开启超时提醒。"""
        if remind_on:
            if self.ssh_open_watch is None:
                self.ssh_open_watch = SshOpenWatch(
                    cursor_dir,
                    get_remind_minutes=lambda: (
                        int(getattr(self.config, "ssh_open_remind_minutes", 30) or 30)
                        if self.config.ssh_open_timeout_enabled()
                        else 0
                    ),
                    on_timeout=self._on_ssh_open_timeout,
                )
                self.ssh_open_watch.start()
            else:
                self.ssh_open_watch.update_config()
        else:
            if self.ssh_open_watch is not None:
                self.ssh_open_watch.stop()
                self.ssh_open_watch.on_disabled()
                self.ssh_open_watch = None

    def _register_db_event_handlers(self) -> None:
        """为 logger / 备份 / 影视库 / 相册 SQLite 轮询器注册 monitor_events 中的处理器。"""
        if not self.event_processor or not self.config:
            return
        if self.log_poller:
            self.log_poller.clear_handlers()
        if self.backup_poller:
            self.backup_poller.clear_handlers()
        if self.media_db_poller:
            self.media_db_poller.clear_handlers()
        if self.trim_activity_poller:
            self.trim_activity_poller.clear_handlers()
        if self.photo_db_poller:
            self.photo_db_poller.clear_handlers()
        if self.music_db_poller:
            self.music_db_poller.clear_handlers()
        if self.scheduler_db_poller:
            self.scheduler_db_poller.clear_handlers()
        if self.docker_events_poller:
            self.docker_events_poller.clear_handlers()
        if self.ssh_journal_poller:
            self.ssh_journal_poller.clear_handlers()
        trim_ev = {"TRIM_RESOURCE_ADDED", "TRIM_SCRAPE_SUCCESS"}
        act_ev = {"MEDIA_LOGIN_SUCC", "MEDIA_LOGOUT"}
        photo_ev = set(PHOTO_POLL_EVENTS)
        music_ev = set(MUSIC_POLL_EVENTS)
        music_lib_ev = {"MUSIC_TRACK_ADDED", "MUSIC_TRACK_REMOVED"}
        scheduler_ev = set(SCHEDULER_POLL_EVENTS)
        docker_ev = set(DOCKER_POLL_EVENTS)
        ssh_ev = set(SSH_JOURNAL_EVENTS)
        registered = 0
        for event_type in self.config.monitor_events:
            handler = self.event_processor.get_handler(event_type)
            if not handler:
                print(f"✗ 未知事件类型: {event_type}")
                continue
            # 登录/退出保留 logger 兜底，避免 trimactivity 的 app_name 过滤导致漏报。
            if self.log_poller:
                self.log_poller.add_handler(event_type, handler)
            if self.backup_poller and event_type in (BACKUP_SUCCESS_EVENT, BACKUP_FAILED_EVENT, BACKUP_PARTIAL_EVENT):
                self.backup_poller.add_handler(event_type, handler)
            if self.media_db_poller and event_type in trim_ev:
                self.media_db_poller.add_handler(event_type, handler)
            if self.trim_activity_poller and event_type in act_ev:
                self.trim_activity_poller.add_handler(event_type, handler)
            if self.photo_db_poller and event_type in photo_ev:
                self.photo_db_poller.add_handler(event_type, handler)
            if self.music_db_poller and event_type in music_ev:
                self.music_db_poller.add_handler(event_type, handler)
            if self.scheduler_db_poller and event_type in scheduler_ev:
                self.scheduler_db_poller.add_handler(event_type, handler)
            if self.docker_events_poller and event_type in docker_ev:
                self.docker_events_poller.add_handler(event_type, handler)
            if self.ssh_journal_poller and event_type in ssh_ev:
                self.ssh_journal_poller.add_handler(event_type, handler)
            registered += 1
        # SSH 启/停成对：勾选任一则两侧 handler 都挂上，避免只勾关闭/开启时漏推
        if self.ssh_journal_poller and (SSH_SERVICE_SWITCH_EVENTS & set(self.config.monitor_events or [])):
            for et in (SSH_ENABLED, SSH_DISABLED):
                handler = self.event_processor.get_handler(et)
                if handler:
                    self.ssh_journal_poller.add_handler(et, handler)
        if self.media_db_poller and trim_ev & set(self.config.monitor_events):
            handler = self.event_processor.get_handler(MEDIA_SUMMARY_EVENT)
            if handler:
                self.media_db_poller.add_handler(MEDIA_SUMMARY_EVENT, handler)
        if self.music_db_poller and music_lib_ev & set(self.config.monitor_events):
            handler = self.event_processor.get_handler(MUSIC_SUMMARY_EVENT)
            if handler:
                self.music_db_poller.add_handler(MUSIC_SUMMARY_EVENT, handler)
        print(f"已注册 {registered} 个事件处理器")

    def reload_config(self) -> None:
        with self._reload_lock:
            self._reload_config_locked()

    def _reload_config_locked(self) -> None:
        """保存配置后热加载：从配置文件重新加载并更新通知器与轮询器，无需重启容器。"""
        from web.ui_app import CONFIG_FILE
        if not self.config:
            return
        ok = self.config.reload_from_file(CONFIG_FILE)
        if not ok:
            raise ValueError("配置未通过运行时校验，监控仍使用之前的配置")
        has_webhook = any([
            self.config.wechat_webhook_url,
            self.config.dingtalk_webhook_url,
            self.config.feishu_webhook_url,
            self.config.bark_url,
            self.config.pushplus_params,
            getattr(self.config, "magic_push_params", "") or "",
            getattr(self.config, "smtp_params", "") or "",
            getattr(self.config, "wecom_app_params", "") or "",
            getattr(self.config, "webhook_params", "") or "",
            getattr(self.config, "meow_params", "") or "",
        ])
        if self.notifier is None and has_webhook:
            print("配置已保存并热加载：检测到新配置的推送渠道，正在启动监控...")
            self.notifier = UnifiedNotifier(self.config)
            self.event_processor = EventProcessor(self.notifier, self.config)
            self.log_poller = self._build_log_poller()
            self._sync_optional_pollers()
            self._register_db_event_handlers()
            if self.log_poller:
                self.log_poller.start()
            if self.backup_poller:
                self.backup_poller.start()
            if self.media_db_poller:
                self.media_db_poller.start()
            if self.trim_activity_poller:
                self.trim_activity_poller.start()
            if self.photo_db_poller:
                self.photo_db_poller.start()
            if self.music_db_poller:
                self.music_db_poller.start()
            if self.scheduler_db_poller:
                self.scheduler_db_poller.start()
            if self.docker_events_poller:
                self.docker_events_poller.start()
            if self.ssh_journal_poller:
                self.ssh_journal_poller.start()
            if self.logger:
                self.logger.info("热加载完成：监控已启动")
            self._refresh_poll_batch_summary_thread()
        elif self.notifier is not None:
            self.notifier.reload_config()
            logger_db_path = (getattr(self.config, "logger_db_path", "") or "").strip()
            log_readable = bool(logger_db_path) and self._probe_db_readable("主日志库 logger_data.db3", logger_db_path)
            if not logger_db_path:
                # 用户清空路径：停止轮询。冷启动对齐 MAX(id) 仅发生在真正新建 poller 时。
                if self.log_poller is not None:
                    self.log_poller.stop()
                    self.log_poller = None
                    print("主日志库路径已清空，已停止主日志库轮询器。")
            elif log_readable:
                if self.log_poller is not None:
                    self.log_poller.update_config(
                        monitor_events=self.config.monitor_events,
                        poll_interval=self.config.logger_poll_interval,
                        db_path=self.config.logger_db_path,
                        media_lib_logger_enabled=getattr(self.config, "media_lib_logger_enabled", False),
                        media_lib_service_patterns=getattr(self.config, "media_lib_service_patterns", []),
                    )
                    if getattr(self.config, "poll_batch_summary_enabled", False):
                        self.log_poller.set_batch_handler(self._dispatch_batch_events)
                    else:
                        self.log_poller.set_batch_handler(None)
                else:
                    # 允许配置热加载后补齐 logger_db_path 并启用主日志轮询器
                    self.log_poller = self._build_log_poller()
            else:
                # 路径仍在但短暂不可读：保留已有 poller，避免销毁后重建对齐 MAX(id) 丢窗口事件
                if self.log_poller is not None:
                    print("主日志库暂时不可读，保留现有轮询器水位，不重新对齐。")
                else:
                    print("主日志库配置不可用，暂不创建主日志库轮询器。")
            self._sync_optional_pollers()
            self._register_db_event_handlers()
            if self.log_poller:
                self.log_poller.start()
            if self.backup_poller:
                self.backup_poller.start()
            if self.media_db_poller:
                self.media_db_poller.start()
            if self.trim_activity_poller:
                self.trim_activity_poller.start()
            if self.photo_db_poller:
                self.photo_db_poller.start()
            if self.music_db_poller:
                self.music_db_poller.start()
            if self.scheduler_db_poller:
                self.scheduler_db_poller.start()
            if self.docker_events_poller:
                self.docker_events_poller.start()
            if self.ssh_journal_poller:
                self.ssh_journal_poller.start()
            if self.logger:
                self.logger.info("热加载完成：监控配置已更新")
            self._refresh_poll_batch_summary_thread()

        # 热加载后同步「原始推送日志保留天数」到存储模块（无需重启进程）
        if self.event_processor and getattr(self.event_processor, "log_storage", None):
            try:
                d = int(getattr(self.config, "log_retention_days", 30))
                self.event_processor.log_storage.days_to_keep = max(1, d)
            except (TypeError, ValueError):
                pass

    def _signal_handler(self, signum, frame):
        """信号处理器"""
        print(f"\n接收到信号 {signum}，准备关闭应用...")
        self.running = False
        # 不立即关闭，让应用正常关闭流程
    
    def run(self):
        """运行应用"""
        try:
            if not self.initialize():
                # 发送启动失败通知
                if self.notifier:
                    self.notifier.send_system_notification(
                        'APP_ERROR',
                        '应用初始化失败: 未知错误',
                        {'hostname': socket.gethostname(), 'version': get_app_version()}
                    )
                sys.exit(1)
            
            self.running = True

            try:
                self._ui_server = start_ui_server_in_background(on_config_saved=self.reload_config)
            except Exception as e:
                if self.logger:
                    self.logger.exception("配置 UI 监督线程启动失败: %s", e)
                else:
                    print(f"配置 UI 监督线程启动失败: {e}")
            try:
                from web.ui_app import set_runtime_monitor_app

                set_runtime_monitor_app(self)
                self._nas_patrol_thread = start_nas_patrol_thread(self)
            except Exception as e:
                print(f"NAS 定时巡检线程启动失败: {e}")
            try:
                self._wan_ip_monitor_thread = start_wan_ip_monitor_thread(self)
            except Exception as e:
                print(f"外网 IP 监控线程启动失败: {e}")
            if not self.notifier:
                # 未配置推送渠道：不轮询数据库、不推送消息，仅提示用户去 Web 配置
                print("")
                print("  >>> 请访问 Web 配置页面完成推送渠道配置 （保存后自动生效，无需重启）  <<<")
                print("")
                pass
            else:
                # 已配置推送渠道：正常启动监控与推送
                self._start_notification_health_monitor()
                if self._mark_app_start_notice():
                    self.notifier.send_system_notification(
                        'APP_START',
                        '飞牛NAS日志监控系统已启动，开始监控系统事件',
                        {'hostname': socket.gethostname(), 'version': get_app_version()}
                    )
                else:
                    print("距上次启动通知不足 10 分钟，跳过本次启动通知（避免频繁重启刷屏）")
                for poller in (
                    self.log_poller,
                    self.backup_poller,
                    self.media_db_poller,
                    self.trim_activity_poller,
                    self.photo_db_poller,
                    self.music_db_poller,
                    self.scheduler_db_poller,
                    self.docker_events_poller,
                    self.ssh_journal_poller,
                ):
                    if poller:
                        poller.start()
                self._refresh_poll_batch_summary_thread()

            # 设置信号处理
            signal.signal(signal.SIGINT, self._signal_handler)
            signal.signal(signal.SIGTERM, self._signal_handler)

            # 保持主线程运行，直到收到 SIGINT/SIGTERM 将 self.running 置为 False
            loop_count = 0
            while self.running:
                loop_count += 1
                if loop_count % 10 == 0 and self.notifier:
                    # 静默期窗口结束后尽快补发汇总，不必等满 60 秒
                    try:
                        self.notifier.flush_startup_quiet_if_needed()
                    except Exception as e:
                        if self.logger:
                            self.logger.warning("启动静默期汇总检查异常: %s", e)
                if loop_count % 60 == 0 and self.notifier:
                    try:
                        self.notifier.flush_dnd_buffer_if_needed()
                    except Exception as e:
                        if self.logger:
                            self.logger.warning("勿扰汇总检查异常: %s", e)
                time.sleep(1)

        except KeyboardInterrupt:
            print("\n接收到中断信号...")
        except Exception as e:
            print(f"运行时错误: {e}")
            traceback.print_exc()
        finally:
            self.shutdown()

    def _start_notification_health_monitor(self):
        """启动通知发送健康监控"""
        if not self.notifier or not self.config:
            return
        if not self.config.notification_restart_enabled:
            return

        self.notification_health_thread = threading.Thread(
            target=self._notification_health_loop,
            name="NotificationHealthMonitor",
            daemon=True
        )
        self.notification_health_thread.start()

    def _notification_health_loop(self):
        """定期检查通知发送健康状态"""
        check_interval = 60
        while self.running:
            try:
                if not self.notifier or not self.config:
                    time.sleep(check_interval)
                    continue
                health = self.notifier.get_delivery_health()
                active_platforms = health.get('active_platforms', {})
                if not any(active_platforms.values()):
                    time.sleep(check_interval)
                    continue

                last_attempt = health.get('last_attempt_time')
                if last_attempt is None:
                    time.sleep(check_interval)
                    continue

                consecutive_failures = health.get('consecutive_failures', 0)
                first_failure_time = health.get('first_failure_time')

                if consecutive_failures >= self.config.notification_restart_consecutive_failures and first_failure_time:
                    failure_duration = time.time() - first_failure_time
                    if failure_duration >= self.config.notification_restart_window:
                        if self._should_throttle_notification_restart():
                            time.sleep(check_interval)
                            continue

                        reason = (
                            f"通知连续失败 {consecutive_failures} 次，持续 {failure_duration:.0f} 秒"
                        )
                        self._trigger_app_restart(reason)
                        return
            except Exception as e:
                if self.logger:
                    self.logger.error(f"通知健康监控出错: {e}", exc_info=True)
            time.sleep(check_interval)

    def _mark_app_start_notice(self, window_sec: int = 600) -> bool:
        """返回 True 表示应发送启动通知；窗口内重复启动只发一次。"""
        cursor_dir = getattr(self.config, "cursor_dir", "./data/cursor") or "./data/cursor"
        marker = Path(cursor_dir) / "app_start_notice.ts"
        now = time.time()
        try:
            if marker.exists():
                last_ts = float(marker.read_text().strip() or "0")
                if 0 <= now - last_ts < window_sec:
                    return False
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(str(now))
        except Exception:
            pass
        return True

    def _should_throttle_notification_restart(self) -> bool:
        """防止通知故障导致频繁重启"""
        if not self.config:
            return False
        cooldown = self.config.notification_restart_cooldown
        if cooldown <= 0:
            return False

        marker = Path("/tmp/notification_restart.lock")
        now = time.time()
        try:
            if marker.exists():
                last_ts = float(marker.read_text().strip() or "0")
                if now - last_ts < cooldown:
                    if self.logger:
                        self.logger.warning(
                            f"通知重启冷却中，距离上次 {now - last_ts:.0f} 秒"
                        )
                    return True
            marker.write_text(str(now))
        except Exception as e:
            if self.logger:
                self.logger.error(f"写入通知重启标记失败: {e}")
        return False

    def _trigger_app_restart(self, reason: str):
        """触发应用重启（依赖容器/守护进程策略）"""
        if self.logger:
            self.logger.critical(f"触发应用重启，原因: {reason}")
        else:
            print(f"触发应用重启，原因: {reason}")

        try:
            restart_log = Path("/tmp/restart_reason.log")
            with open(restart_log, "a") as f:
                timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                f.write(f"{timestamp} - {reason}\n")
        except Exception:
            pass

        try:
            if self.notifier:
                self.notifier.send_system_notification(
                    'APP_ERROR',
                    f'触发自动重启: {reason}',
                    {'hostname': socket.gethostname(), 'version': get_app_version()}
                )
        except Exception:
            pass

        time.sleep(2)
        self._auto_restarting = True
        self._exit_code = 1
        self.running = False
    
    def shutdown(self):
        """关闭应用"""
        print("\n正在关闭应用...")
        if self._ui_server is not None:
            self._ui_server.stop()
            self._ui_server = None
        self._stop_unified_batch_flush_thread()
        self._flush_unified_batch_pending_only()

        # 发送停止通知（自动重启时已发过 APP_ERROR，不再追加）
        if self.notifier and not getattr(self, "_auto_restarting", False):
            self.notifier.send_system_notification(
                'APP_STOP',
                '飞牛NAS日志监控系统已停止，监控服务暂停',
                {'hostname': socket.gethostname(), 'version': get_app_version()}
            )

        # 停止数据库轮询器
        if self.log_poller:
            self.log_poller.stop()
        if self.backup_poller:
            self.backup_poller.stop()
        if self.media_db_poller:
            self.media_db_poller.stop()
        if self.trim_activity_poller:
            self.trim_activity_poller.stop()
        if self.photo_db_poller:
            self.photo_db_poller.stop()
        if self.music_db_poller:
            self.music_db_poller.stop()
        if self.scheduler_db_poller:
            self.scheduler_db_poller.stop()
        if self.docker_events_poller:
            self.docker_events_poller.stop()
        if self.ssh_journal_poller:
            self.ssh_journal_poller.stop()
        if self.ssh_open_watch:
            self.ssh_open_watch.stop()
            self.ssh_open_watch = None

        # 停止运行日志清理线程
        cleanup_flag = getattr(self.logger, 'cleanup_stop_flag', None) if self.logger else None
        if cleanup_flag is not None:
            cleanup_flag.set()

        # 停止原始推送日志清理线程
        if self.event_processor and hasattr(self.event_processor, 'log_storage'):
            self.event_processor.log_storage.stop_cleanup_thread()

        # 关闭通知器
        if self.notifier:
            stats = self.notifier.get_stats()
            print("\n运行统计:")
            print(f"  发送请求: {stats.get('request_count', 0)}")
            print(f"  成功通知: {stats.get('success_count', 0)}")
            print(f"  失败通知: {stats.get('error_count', 0)}")

            # success_rate 在连接池中已经是格式化的字符串（例如 "0.0%"）
            success_rate = stats.get('success_rate', '0.0%')
            print(f"  成功率: {success_rate}")

            self.notifier.close()

        print(f"应用已关闭 - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")


def main():
    """主函数"""
    # Docker 等容器里必须先按 TZ 调用 tzset，否则部分 naive 时间仍按 UTC
    apply_process_timezone()
    # 向导明文密码可能被飞牛注入进程环境；FNMB_WEB_PASSWORD 留给 create_app 预置后再 scrub
    for _k in ("wizard_web_password", "wizard_web_password_confirm", "FNMB_PW", "FNMB_PW2"):
        os.environ.pop(_k, None)
    app = Application()
    app.run()
    raise SystemExit(getattr(app, "_exit_code", 0))

if __name__ == "__main__":
    main()
