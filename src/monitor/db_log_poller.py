"""
数据库日志轮询器
从 eventlogger 的 SQLite 数据库 log 表轮询新记录（路径由配置 logger_db_path / LOGGER_DB_PATH 指定）。
表结构: id, serviceId, uid, uname, logtime(10位时间戳), loglevel, eventId, parameter(JSON), category
"""

import json
import logging
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Callable, Dict, List, Optional, Any, Sequence

from utils.logtime_display import (
    extract_parameter_datetime_seconds,
    format_logger_row_time,
    is_logtime_skew_known,
    note_logtime_datetime_pair,
    observe_live_row_wall_clock,
    observe_logger_row,
    set_logtime_skew_state_path,
)

from .models import JournalEntry
from utils.notification_outbox import OutboxWriteError
from .sqlite_uri import connect_readonly_with_fallback
from .ssh_journal_poller import should_ignore_ssh_by_source


# 数据库 eventId -> 项目内 event_type（通知/处理器使用的类型）
# 数据库与项目一致的直接同名字符串；不一致的映射到项目已有类型
DB_EVENT_ID_TO_PROJECT: Dict[str, str] = {
    "LoginSucc": "LoginSucc",
    "LoginSucc2FA1": "LoginSucc2FA1",
    "LoginFail": "LoginFail",
    "Logout": "Logout",
    # 系统用户管理，与影视库 MEDIA_USER_CREATED 分开。
    "AddUser": "AddUser",
    "DelUser": "DelUser",
    "FoundDisk": "FoundDisk",
    "InsertDisk": "InsertDisk",
    "EjectDisk": "EjectDisk",
    "StorageBroken": "StorageBroken",
    "StorageDegraded1": "STORAGE_DEGRADED",
    "APP_CRASH": "APP_CRASH",
    "SshdLoginSucc": "SSH_LOGIN_SUCCESS",
    "SshdLoginAuthFail": "SSH_AUTH_FAILED",
    "SshdLogonout": "SSH_DISCONNECTED",
    "APP_INSTALL_FAILED_INIT_DOCKER_EXCEPTION": "APP_AUTO_START_FAILED_DOCKER_NOT_AVAILABLE",
    "UPS_ONLINE": "UPS_ONLINE",
    "UPS_ONBATT_LOWBATT": "UPS_ONBATT_LOWBATT",
    "UPS_DISCONNET": "UPS_ONBATT",
    "UPS_CONNET_OL": "UPS_ONLINE",
    "UPS_ENABLE": "UPS_ENABLE",
    "UPS_DISABLE": "UPS_DISABLE",
    "APP_UPDATE_FAILED": "APP_UPDATE_FAILED",
    "APP_STARTED": "APP_STARTED",
    "APP_STOPPED": "APP_STOPPED",
    "APP_UPDATED": "APP_UPDATED",
    "APP_INSTALLED": "APP_INSTALLED",
    "APP_AUTO_STARTED": "APP_AUTO_STARTED",
    "APP_UNINSTALLED": "APP_UNINSTALLED",
    "DISK_IO_ERR": "DISK_IO_ERR",
    # 部分 NAS 日志使用 DiskError + parameter.template，与 DISK_IO_ERR 同源
    "DiskError": "DISK_IO_ERR",
    "DiskWakeup": "DiskWakeup",
    "DiskSpindown": "DiskSpindown",
    "CPU_USAGE_ALARM": "CPU_USAGE_ALARM",
    "CPU_USAGE_RESTORED": "CPU_USAGE_RESTORED",
    "MEMORY_USAGE_ALARM": "MEMORY_USAGE_ALARM",
    "MEMORY_USAGE_RESTORED": "MEMORY_USAGE_RESTORED",
    # 可选事件（默认不推送，需用户在配置中勾选）
    "ARCHIVING_SUCCESS": "ARCHIVING_SUCCESS",
    "DeleteFile": "DeleteFile",
    "MovetoTrashbin": "MovetoTrashbin",
    "SHARE_EVENTID_DEL": "SHARE_EVENTID_DEL",
    "SHARE_EVENTID_PUT": "SHARE_EVENTID_PUT",
    "WEBDAV_ENABLED": "WEBDAV_ENABLED",
    "WEBDAV_DISABLED": "WEBDAV_DISABLED",
    "SAMBA_ENABLED": "SAMBA_ENABLED",
    "SAMBA_DISABLED": "SAMBA_DISABLED",
    "DLNA_ENABLED": "DLNA_ENABLED",
    "DLNA_DISABLED": "DLNA_DISABLED",
    "FTP_ENABLED": "FTP_ENABLED",
    "FTP_DISABLED": "FTP_DISABLED",
    "NFS_ENABLED": "NFS_ENABLED",
    "NFS_DISABLED": "NFS_DISABLED",
    "FW_ENABLE": "FW_ENABLE",
    "FW_DISABLE": "FW_DISABLE",
    "SECURITY_PORTCHANGED": "SECURITY_PORTCHANGED",
    "SHUTDOWN_VM": "SHUTDOWN_VM",
    "STATUS_RUNNING_VM": "STATUS_RUNNING_VM",
    "DESTROY_VM": "DESTROY_VM",
    # 影视库 / 用户（eventId 以 NAS 实际为准，可再扩展）
    "USER_CREATE": "MEDIA_USER_CREATED",
    "CreateUser": "MEDIA_USER_CREATED",
    "AddUserSucc": "MEDIA_USER_CREATED",
    "USER_ADD_SUCCESS": "MEDIA_USER_CREATED",
    "MEDIA_USER_CREATE": "MEDIA_USER_CREATED",
}

def _logtime_to_datetime(logtime: int, parameter: Any = None) -> str:
    """主日志库展示时间：优先 parameter.datetime，否则 logtime（可经库内字段差值校准）。"""
    return format_logger_row_time(logtime, parameter)


def _parse_parameter(parameter: Optional[str], uname: Optional[str], uid: Optional[int]) -> Dict[str, Any]:
    """解析 parameter JSON，并合并 uname/uid。
    常见 eventId 的 parameter 结构示例：
    - APP_CRASH: {"data":{...}, "datetime", "eventId", "from", "level"}
    - SshdLogonout / SshdLoginAuthFail / SshdLoginSucc: {"user":"xxx", "from":"192.168.1.155"}，from 为 IP
    """
    data: Dict[str, Any] = {}
    if parameter and parameter.strip():
        try:
            parsed = json.loads(parameter)
            data = parsed if isinstance(parsed, dict) else {"raw": parameter}
        except json.JSONDecodeError:
            data = {"raw": parameter}
    if uname is not None and "user" not in data:
        data["user"] = uname
    if uid is not None and "uid" not in data:
        data["uid"] = uid
    if "IP" not in data and "ip" not in data:
        # 飞牛 SSH 事件等使用 "from" 表示来源 IP，统一映射到 IP 供通知展示
        data["IP"] = data.get("from") or data.get("FROM") or ""
    return data


def _row_to_entry(row: Dict[str, Any]) -> JournalEntry:
    """将数据库一行转为 JournalEntry（供现有 event_processor 使用）。"""
    logtime = row.get("logtime") or 0
    parameter = row.get("parameter") or "{}"
    ts = _logtime_to_datetime(logtime, parameter)
    return JournalEntry(
        cursor=str(row.get("id", "")),
        timestamp=ts,
        hostname=str(row.get("serviceId") or "db"),
        syslog_identifier=str(row.get("eventId") or "unknown"),
        message=parameter,
        priority=int(row.get("loglevel") or 0),
        pid=int(row.get("uid") or 0),
        raw_data=parameter,
        original_line=parameter,
    )


class DBLogPoller:
    """从 logger_data.db3 的 log 表轮询新记录并分发到已注册的事件处理器。"""

    BATCH_MAX_ATTEMPTS = 3

    def __init__(
        self,
        db_path: str,
        cursor_dir: str,
        poll_interval: int = 5,
        monitor_events: Optional[List[str]] = None,
        media_lib_logger_enabled: bool = False,
        media_lib_service_patterns: Optional[Sequence[str]] = None,
    ):
        self.db_path = db_path
        self.cursor_dir = Path(cursor_dir)
        self.poll_interval = max(1, poll_interval)
        self.monitor_events = set(monitor_events or [])
        self.media_lib_logger_enabled = bool(media_lib_logger_enabled)
        self.media_lib_service_patterns = [str(p).strip() for p in (media_lib_service_patterns or []) if str(p).strip()]
        self.event_handlers: Dict[str, Callable] = {}
        self.batch_handler: Optional[Callable[[List[Dict[str, Any]]], None]] = None
        # 当 SSH journal 轮询可用时，跳过库内 Sshd*，避免双推
        self.skip_ssh_events = False
        # 可选：每轮轮询动态刷新 skip_ssh_events（journal 稍后就绪时无需热加载）
        self.journal_available_checker: Optional[Callable[[], bool]] = None
        # 与 SshJournalPoller 一致：忽略本机回环 / 局域网的 SSH 登录成功 / 断开
        self.ignore_ssh_loopback = False
        self.ignore_ssh_lan = False
        self.running = False
        self._thread: Optional[threading.Thread] = None
        self._cursor_file = self.cursor_dir / "db_poller_cursor.txt"
        self._batch_fail_count = 0
        # 上一次开始轮询的时间；用于判断本轮新行是否「轮询连续」写入（见 observe_live_row_wall_clock）
        self._last_poll_wall: Optional[float] = None
        self.logger = logging.getLogger(__name__)
        self.cursor_dir.mkdir(parents=True, exist_ok=True)
        set_logtime_skew_state_path(self.cursor_dir / "logtime_skew.json")

    def add_handler(self, event_type: str, handler: Callable):
        """注册事件类型对应的处理函数（event_type 为项目内类型，如 LoginSucc、SSH_LOGIN_SUCCESS）。"""
        self.event_handlers[event_type] = handler
        self.logger.debug("注册事件处理器: %s", event_type)

    def clear_handlers(self) -> None:
        """清空已注册的事件处理器（热加载配置前调用）。"""
        self.event_handlers.clear()

    def set_batch_handler(self, handler: Optional[Callable[[List[Dict[str, Any]]], None]]) -> None:
        """注册按轮询批量处理函数（同一轮仅调用一次）。"""
        self.batch_handler = handler

    def update_config(
        self,
        monitor_events: Optional[List[str]] = None,
        poll_interval: Optional[int] = None,
        db_path: Optional[str] = None,
        media_lib_logger_enabled: Optional[bool] = None,
        media_lib_service_patterns: Optional[Sequence[str]] = None,
    ) -> None:
        """热加载时更新监控事件、轮询间隔、数据库路径。"""
        if monitor_events is not None:
            self.monitor_events = set(monitor_events)
        if poll_interval is not None:
            self.poll_interval = max(1, poll_interval)
        if db_path is not None:
            self.db_path = db_path
        if media_lib_logger_enabled is not None:
            self.media_lib_logger_enabled = bool(media_lib_logger_enabled)
        if media_lib_service_patterns is not None:
            self.media_lib_service_patterns = [str(p).strip() for p in media_lib_service_patterns if str(p).strip()]
        self.logger.info("DBLogPoller 配置已更新: events=%s, interval=%s, db=%s", len(self.monitor_events), self.poll_interval, self.db_path)

    def _apply_media_library_filter(self, row: Dict[str, Any], project_type: str) -> str:
        """将全局登录/登出映射为影视库专用事件（需 serviceId/parameter 匹配模式）。"""
        if not self.media_lib_logger_enabled or not self.media_lib_service_patterns:
            return project_type
        hay = f"{row.get('serviceId') or ''}\t{row.get('category') or ''}\t{row.get('parameter') or ''}"
        hl = hay.lower()
        if not any(p.lower() in hl for p in self.media_lib_service_patterns):
            return project_type
        if project_type == "LoginSucc":
            return "MEDIA_LOGIN_SUCC"
        if project_type == "Logout":
            return "MEDIA_LOGOUT"
        return project_type

    def _read_last_id(self) -> int:
        try:
            if self._cursor_file.exists():
                raw = self._cursor_file.read_text().strip()
                if raw.isdigit():
                    return int(raw)
        except Exception as e:
            self.logger.warning("读取游标失败: %s", e)
        return 0

    def _write_last_id(self, last_id: int) -> None:
        try:
            self._cursor_file.write_text(str(last_id))
        except Exception as e:
            self.logger.warning("写入游标失败: %s", e)

    def _seed_logtime_skew_from_db(self) -> None:
        """从带 parameter.datetime 的行学习差值，供 LoginSucc 等无 datetime 的事件使用。

        先按 id 倒序扫近期行；若近期全是 LoginSucc（无 datetime），再专门查带 datetime 的行，
        避免冷启动第一条登录通知仍差 8 小时。
        """
        try:
            with closing(connect_readonly_with_fallback(self.db_path, timeout=5.0, allow_immutable=False)) as conn:
                rows = conn.execute(
                    "SELECT logtime, parameter FROM log ORDER BY id DESC LIMIT 300"
                ).fetchall()
                if not any(extract_parameter_datetime_seconds(p) is not None for _, p in rows):
                    rows = conn.execute(
                        "SELECT logtime, parameter FROM log"
                        " WHERE parameter LIKE '%datetime%'"
                        " ORDER BY id DESC LIMIT 50"
                    ).fetchall()
            learned = None
            samples: List[int] = []
            for logtime, parameter in rows:
                param_dt = extract_parameter_datetime_seconds(parameter)
                if param_dt is None:
                    continue
                try:
                    samples.append(int(param_dt) - int(logtime))
                except (TypeError, ValueError):
                    continue
                if learned is None:
                    learned = note_logtime_datetime_pair(logtime, param_dt)
            # 多样本不一致时打警告（仍采用首个有效样本，与 note 行为一致）
            if len(samples) >= 3:
                distinct = {s for s in samples if abs(s) <= 172800}
                if len(distinct) > 1:
                    self.logger.warning(
                        "日志库 datetime/logtime 差值不一致：%s，已采用 %+d 秒",
                        sorted(distinct)[:5],
                        int(learned or 0),
                    )
            if learned is None and not is_logtime_skew_known():
                self.logger.warning(
                    "库内未见可用的 parameter.datetime；将在下一条新写入的日志行到达时按其 logtime 与本机时间自动校准，"
                    "出现 SSH/磁盘等带 datetime 的事件后会以 datetime 为准再次校准"
                )
        except Exception as e:
            self.logger.warning("校准 logtime 与 parameter.datetime 失败: %s", e)

    def _get_max_log_id(self) -> Optional[int]:
        """获取 log 表当前最大 id；启动时用此值作为游标，只处理此后新写入的记录。"""
        try:
            with closing(connect_readonly_with_fallback(self.db_path, timeout=5.0, allow_immutable=False)) as conn:
                row = conn.execute("SELECT COALESCE(MAX(id), 0) AS mx FROM log").fetchone()
                if row is None:
                    raise RuntimeError("最新日志 ID 查询未返回结果")
                return int(row[0])
        except Exception as e:
            self.logger.warning("获取 log 表最大 id 失败: %s，等待重试对齐，不推送历史", e)
            return None

    def _fetch_new_rows(self, after_id: int) -> List[Dict[str, Any]]:
        """查询 id > after_id 的记录，按 id 升序。"""
        try:
            with closing(connect_readonly_with_fallback(self.db_path, timeout=5.0, allow_immutable=False)) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.execute(
                    "SELECT id, serviceId, uid, uname, logtime, loglevel, eventId, parameter, category FROM log WHERE id > ? ORDER BY id ASC",
                    (after_id,),
                )
                return [dict(r) for r in cur.fetchall()]
        except Exception as e:
            self.logger.error("查询数据库失败: %s", e)
            return []

    def _poll_once(self, last_id: int) -> int:
        if self.journal_available_checker is not None:
            try:
                self.skip_ssh_events = bool(self.journal_available_checker())
            except Exception as e:
                self.logger.debug("刷新 SSH journal 可用性失败: %s", e)
        poll_started = time.time()
        # 上一轮距今不超过 3 个轮询周期才视为「轮询连续」：此时新行的写入时刻离现在很近，
        # now - logtime 才能代表 logtime 相对本机时钟的差值（长时间停机后的积压行不用于估计）
        prev_poll = self._last_poll_wall
        self._last_poll_wall = poll_started
        rows = self._fetch_new_rows(last_id)
        if prev_poll is not None:
            live_poll = (poll_started - prev_poll) <= 3 * self.poll_interval
        elif not is_logtime_skew_known() and rows:
            # 进程启动后第一轮：cursor 通常已在库尾。若本批 logtime 跨度很短，视为启动窗口内的新写入，
            # 允许墙钟学习（修复冷启动首条 LoginSucc）；跨度大则当作停机积压，不学。
            times: List[int] = []
            for row in rows:
                try:
                    lt = int(row.get("logtime") or 0)
                except (TypeError, ValueError):
                    continue
                if lt > 0:
                    times.append(lt)
            live_poll = bool(times) and (max(times) - min(times)) <= 3 * self.poll_interval
        else:
            live_poll = False
        batch_events: List[Dict[str, Any]] = []
        for row in rows:
            # 未纳入监控的行也学习 datetime/logtime 差值，避免只开登录通知时永远学不到 +28800
            observe_logger_row(row.get("logtime"), row.get("parameter"))
            if live_poll:
                observe_live_row_wall_clock(row.get("logtime"), row.get("parameter"), now=int(poll_started))
            row_id = row.get("id", 0)
            db_event_id = (row.get("eventId") or "").strip()
            if not db_event_id:
                continue
            project_type = DB_EVENT_ID_TO_PROJECT.get(db_event_id, db_event_id)
            # SshdLoginAuthFail 且 uname=invalid 才是无效用户尝试，按 SSH_INVALID_USER 处理
            uname_raw = (row.get("uname") or "").strip()
            if db_event_id == "SshdLoginAuthFail" and uname_raw.lower() == "invalid":
                project_type = "SSH_INVALID_USER"
            if self.skip_ssh_events and project_type in {
                "SSH_LOGIN_SUCCESS",
                "SSH_AUTH_FAILED",
                "SSH_INVALID_USER",
                "SSH_DISCONNECTED",
            }:
                continue
            project_type = self._apply_media_library_filter(row, project_type)
            if self.monitor_events and project_type not in self.monitor_events:
                continue
            handler = self.event_handlers.get(project_type)
            if not handler:
                continue
            event_data = _parse_parameter(
                row.get("parameter"),
                row.get("uname"),
                row.get("uid"),
            )
            if should_ignore_ssh_by_source(
                project_type,
                event_data,
                ignore_loopback=self.ignore_ssh_loopback,
                ignore_lan=self.ignore_ssh_lan,
            ):
                continue
            event_data.setdefault("_source", "logger_db")
            event_data.setdefault("_source_cursor", str(row_id))
            event_data.setdefault("_source_event_id", db_event_id)
            entry = _row_to_entry(row)
            batch_events.append({
                "row_id": row_id,
                "db_event_id": db_event_id,
                "event_type": project_type,
                "event_data": event_data,
                "entry": entry,
                "handler": handler,
            })
        if batch_events:
            if self.batch_handler:
                try:
                    self.batch_handler(batch_events)
                except OutboxWriteError as e:
                    self.logger.error("批次尚未持久化，保留水位: %s", e)
                    return last_id
                except Exception as e:
                    self.logger.error("批量处理事件失败（count=%s）: %s", len(batch_events), e, exc_info=True)
                    # 未入队成功前不推进游标，也不因次数上限丢弃（与 notification-delivery.md 一致）
                    return last_id
            else:
                # 兼容旧逻辑：未注册批处理时按条处理；任一条失败则停在原水位，下轮重试
                for item in batch_events:
                    try:
                        item["handler"](item["event_data"], item["entry"])
                    except OutboxWriteError:
                        return last_id
                    except Exception as e:
                        self.logger.error("处理事件失败 eventId=%s: %s", item["db_event_id"], e)
                        return last_id
        if rows:
            self._batch_fail_count = 0
            self._write_last_id(rows[-1].get("id", last_id))
        return last_id if not rows else rows[-1].get("id", last_id)

    def _run_loop(self) -> None:
        # 每次启动先成功对齐当前最大 id；失败时重试，仅推送对齐之后的新增记录。
        last_id: Optional[int] = None
        while self.running:
            try:
                if last_id is None:
                    last_id = self._get_max_log_id()
                    if last_id is not None:
                        self._write_last_id(last_id)
                        # 对齐成功后再校准，避免额外连库抢走「首次连接失败」的重试语义
                        self._seed_logtime_skew_from_db()
                        self.logger.info("数据库轮询已对齐，仅处理 id > %s 的新记录，间隔 %s 秒", last_id, self.poll_interval)
                if last_id is not None:
                    last_id = self._poll_once(last_id)
            except Exception as e:
                self.logger.error("轮询异常: %s", e, exc_info=True)
            for _ in range(self.poll_interval):
                if not self.running:
                    return
                time.sleep(1)

    def start(self) -> None:
        if self.running:
            return
        if not (self.db_path or "").strip():
            self.logger.info("未配置 logger_db_path，跳过 DBLogPoller")
            return
        self.running = True
        self._thread = threading.Thread(target=self._run_loop, name="DBLogPoller", daemon=False)
        self._thread.start()
        self.logger.info("DBLogPoller 已启动")

    def stop(self) -> None:
        self.running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=self.poll_interval + 2)
        self.logger.info("DBLogPoller 已停止")
