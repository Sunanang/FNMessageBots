"""
事件处理器模块
"""

import logging
import json
import hashlib
from typing import Dict, Any, Callable, Optional, List
from datetime import datetime
from threading import Timer

from .models import JournalEntry
from src.notifier.multi_platform_notifier import normalize_disk_io_payload
from src.notifier.unified_notifier import UnifiedNotifier
from src.utils.log_storage import LogStorage

class EventProcessor:
    """事件处理器"""
    
    def __init__(self, notifier: UnifiedNotifier, config):
        """
        初始化事件处理器
        
        Args:
            notifier: 通知器实例
            config: 配置对象
        """
        self.notifier = notifier
        self.config = config
        self.logger = logging.getLogger(__name__)

        # 初始化日志存储器
        log_retention_days = getattr(config, 'log_retention_days', 30)
        self.log_storage = LogStorage(
            storage_dir=getattr(config, 'log_dir', './data/logs'),
            days_to_keep=log_retention_days,
            enable_auto_cleanup=True
        )
        
        # 事件处理器映射
        self.handlers = {
            'LoginSucc': self._handle_login_success,
            'LoginSucc2FA1': self._handle_login_2fa,
            'LoginFail': self._handle_login_fail,
            'Logout': self._handle_logout,
            'FoundDisk': self._handle_found_disk,
            'InsertDisk': lambda ed, e: self._handle_simple_notification('InsertDisk', ed, e),
            'EjectDisk': lambda ed, e: self._handle_simple_notification('EjectDisk', ed, e),
            'StorageBroken': lambda ed, e: self._handle_simple_notification('StorageBroken', ed, e),
            'STORAGE_DEGRADED': lambda ed, e: self._handle_simple_notification('STORAGE_DEGRADED', ed, e),
            'SSH_INVALID_USER': self._handle_ssh_invalid_user,
            'SSH_AUTH_FAILED': self._handle_ssh_auth_failed,
            'SSH_LOGIN_SUCCESS': self._handle_ssh_login_success,
            'SSH_DISCONNECTED': self._handle_ssh_disconnected,
            'SSH_ENABLED': lambda ed, e: self._handle_simple_notification('SSH_ENABLED', ed, e),
            'SSH_DISABLED': lambda ed, e: self._handle_simple_notification('SSH_DISABLED', ed, e),
            'SSH_OPEN_TIMEOUT': lambda ed, e: self._handle_simple_notification('SSH_OPEN_TIMEOUT', ed, e),
            'APP_CRASH': self._handle_app_crash,
            'APP_UPDATE_FAILED': self._handle_app_update_failed,
            'APP_START_FAILED_LOCAL_APP_RUN_EXCEPTION': self._handle_app_start_failed_local,
            'APP_AUTO_START_FAILED_DOCKER_NOT_AVAILABLE': self._handle_app_auto_start_failed_docker,
            'CPU_USAGE_ALARM': self._handle_cpu_usage_alarm,
            'CPU_USAGE_RESTORED': self._handle_cpu_usage_restored,
            'MEMORY_USAGE_ALARM': self._handle_memory_usage_alarm,
            'MEMORY_USAGE_RESTORED': self._handle_memory_usage_restored,
            'CPU_TEMPERATURE_ALARM': self._handle_cpu_temperature_alarm,
            'UPS_ONBATT': self._handle_ups_onbatt,
            'UPS_ONBATT_LOWBATT': self._handle_ups_onbatt_lowbatt,
            'UPS_ONLINE': self._handle_ups_online,
            'UPS_ENABLE': self._handle_ups_enable,
            'UPS_DISABLE': self._handle_ups_disable,
            'DiskWakeup': self._handle_disk_wakeup,
            'DiskSpindown': self._handle_disk_spindown,
            # 数据库 log 表应用生命周期事件
            'APP_STARTED': lambda ed, e: self._handle_app_lifecycle('APP_STARTED', ed, e),
            'APP_STOPPED': lambda ed, e: self._handle_app_lifecycle('APP_STOPPED', ed, e),
            'APP_UPDATED': lambda ed, e: self._handle_app_lifecycle('APP_UPDATED', ed, e),
            'APP_INSTALLED': lambda ed, e: self._handle_app_lifecycle('APP_INSTALLED', ed, e),
            'APP_AUTO_STARTED': lambda ed, e: self._handle_app_lifecycle('APP_AUTO_STARTED', ed, e),
            'APP_UNINSTALLED': lambda ed, e: self._handle_app_lifecycle('APP_UNINSTALLED', ed, e),
            'DISK_IO_ERR': self._handle_disk_io_err,
            'BACKUP_TASK_SUCCESS': self._handle_backup_task_success,
            'BACKUP_TASK_FAILED': self._handle_backup_task_failed,
            'BACKUP_TASK_PARTIAL_SUCCESS': self._handle_backup_task_partial_success,
            'SCHEDULER_TASK_SUCCESS': self._handle_scheduler_task_success,
            'SCHEDULER_TASK_FAILED': self._handle_scheduler_task_failed,
            'SCHEDULER_TASK_CONDITION_FAILED': self._handle_scheduler_task_condition_failed,
            # Docker 容器（Engine events，按 action 分事件 ID）
            'DOCKER_CONTAINER_CREATE': lambda ed, e: self._handle_docker_notification('DOCKER_CONTAINER_CREATE', ed, e),
            'DOCKER_CONTAINER_START': lambda ed, e: self._handle_docker_notification('DOCKER_CONTAINER_START', ed, e),
            'DOCKER_CONTAINER_STOP': lambda ed, e: self._handle_docker_notification('DOCKER_CONTAINER_STOP', ed, e),
            'DOCKER_CONTAINER_DIE': lambda ed, e: self._handle_docker_notification('DOCKER_CONTAINER_DIE', ed, e),
            'DOCKER_CONTAINER_OOM': lambda ed, e: self._handle_docker_notification('DOCKER_CONTAINER_OOM', ed, e),
            'DOCKER_CONTAINER_KILL': lambda ed, e: self._handle_docker_notification('DOCKER_CONTAINER_KILL', ed, e),
            'DOCKER_CONTAINER_PAUSE': lambda ed, e: self._handle_docker_notification('DOCKER_CONTAINER_PAUSE', ed, e),
            'DOCKER_CONTAINER_UNPAUSE': lambda ed, e: self._handle_docker_notification('DOCKER_CONTAINER_UNPAUSE', ed, e),
            'DOCKER_CONTAINER_RESTART': lambda ed, e: self._handle_docker_notification('DOCKER_CONTAINER_RESTART', ed, e),
            'DOCKER_CONTAINER_DESTROY': lambda ed, e: self._handle_docker_notification('DOCKER_CONTAINER_DESTROY', ed, e),
            # 可选事件（默认不推送，需用户勾选）
            'AddUser': lambda ed, e: self._handle_simple_notification('AddUser', ed, e),
            'DelUser': lambda ed, e: self._handle_simple_notification('DelUser', ed, e),
            'ARCHIVING_SUCCESS': lambda ed, e: self._handle_simple_notification('ARCHIVING_SUCCESS', ed, e),
            'DeleteFile': lambda ed, e: self._handle_simple_notification('DeleteFile', ed, e),
            'MovetoTrashbin': lambda ed, e: self._handle_simple_notification('MovetoTrashbin', ed, e),
            'SHARE_EVENTID_DEL': lambda ed, e: self._handle_simple_notification('SHARE_EVENTID_DEL', ed, e),
            'SHARE_EVENTID_PUT': lambda ed, e: self._handle_simple_notification('SHARE_EVENTID_PUT', ed, e),
            'WEBDAV_ENABLED': lambda ed, e: self._handle_simple_notification('WEBDAV_ENABLED', ed, e),
            'WEBDAV_DISABLED': lambda ed, e: self._handle_simple_notification('WEBDAV_DISABLED', ed, e),
            'SAMBA_ENABLED': lambda ed, e: self._handle_simple_notification('SAMBA_ENABLED', ed, e),
            'SAMBA_DISABLED': lambda ed, e: self._handle_simple_notification('SAMBA_DISABLED', ed, e),
            'DLNA_ENABLED': lambda ed, e: self._handle_simple_notification('DLNA_ENABLED', ed, e),
            'DLNA_DISABLED': lambda ed, e: self._handle_simple_notification('DLNA_DISABLED', ed, e),
            'FTP_ENABLED': lambda ed, e: self._handle_simple_notification('FTP_ENABLED', ed, e),
            'FTP_DISABLED': lambda ed, e: self._handle_simple_notification('FTP_DISABLED', ed, e),
            'NFS_ENABLED': lambda ed, e: self._handle_simple_notification('NFS_ENABLED', ed, e),
            'NFS_DISABLED': lambda ed, e: self._handle_simple_notification('NFS_DISABLED', ed, e),
            'FW_ENABLE': lambda ed, e: self._handle_simple_notification('FW_ENABLE', ed, e),
            'FW_DISABLE': lambda ed, e: self._handle_simple_notification('FW_DISABLE', ed, e),
            'SECURITY_PORTCHANGED': lambda ed, e: self._handle_simple_notification('SECURITY_PORTCHANGED', ed, e),
            'WAN_IP_CHANGED': lambda ed, e: self._handle_simple_notification('WAN_IP_CHANGED', ed, e),
            # 虚拟机事件（默认不勾选；勾选后直接推送）
            'SHUTDOWN_VM': lambda ed, e: self._handle_simple_notification('SHUTDOWN_VM', ed, e),
            'STATUS_RUNNING_VM': lambda ed, e: self._handle_simple_notification('STATUS_RUNNING_VM', ed, e),
            'DESTROY_VM': lambda ed, e: self._handle_simple_notification('DESTROY_VM', ed, e),
            # 影视库（logger 过滤 / trimmedia / trimactivity）
            'MEDIA_LOGIN_SUCC': self._handle_media_login_success,
            'MEDIA_LOGOUT': self._handle_media_logout,
            'MEDIA_USER_CREATED': lambda ed, e: self._handle_simple_notification('MEDIA_USER_CREATED', ed, e),
            'TRIM_RESOURCE_ADDED': lambda ed, e: self._handle_trim_library_db('TRIM_RESOURCE_ADDED', ed, e),
            'TRIM_SCRAPE_SUCCESS': lambda ed, e: self._handle_trim_library_db('TRIM_SCRAPE_SUCCESS', ed, e),
            'MEDIA_LIBRARY_SUMMARY': lambda ed, e: self._handle_trim_library_db('MEDIA_LIBRARY_SUMMARY', ed, e),
            'PHOTO_SHARE_CREATED': lambda ed, e: self._handle_simple_notification('PHOTO_SHARE_CREATED', ed, e),
            'PHOTO_SHARE_EXPIRED': lambda ed, e: self._handle_simple_notification('PHOTO_SHARE_EXPIRED', ed, e),
            'PHOTO_DEVICE_REGISTERED': lambda ed, e: self._handle_simple_notification('PHOTO_DEVICE_REGISTERED', ed, e),
            'FACE_RECOGNITION_UPDATED': lambda ed, e: self._handle_simple_notification('FACE_RECOGNITION_UPDATED', ed, e),
            'MUSIC_TRACK_ADDED': lambda ed, e: self._handle_simple_notification('MUSIC_TRACK_ADDED', ed, e),
            'MUSIC_TRACK_REMOVED': lambda ed, e: self._handle_simple_notification('MUSIC_TRACK_REMOVED', ed, e),
            'MUSIC_LIBRARY_SUMMARY': lambda ed, e: self._handle_simple_notification('MUSIC_LIBRARY_SUMMARY', ed, e),
            'MUSIC_FAVORITED': lambda ed, e: self._handle_simple_notification('MUSIC_FAVORITED', ed, e),
            'MUSIC_PLAYLIST_TRACK_ADDED': lambda ed, e: self._handle_simple_notification('MUSIC_PLAYLIST_TRACK_ADDED', ed, e),
        }
        
        # 磁盘事件合并缓存
        self.disk_wakeup_cache = []
        self.disk_spindown_cache = []
        self.merge_window = 30  # 30秒合并窗口
        self.wakeup_timer = None
        self.spindown_timer = None

        # SSH认证失败去重（避免pam_unix与Failed password重复推送）
        self.ssh_auth_fail_cache = {}
        self.ssh_auth_fail_window = 5  # 秒
        self.ssh_auth_fail_cache_max = 10000
        # 无效用户尝试去重缓存：同一次尝试会产生 "Invalid user" 与 "Failed ... for invalid user"
        # 两条日志，按 IP+user 短窗口合并，避免重复推送。
        self.ssh_invalid_user_cache = {}
        self.ssh_invalid_user_window = 5  # 秒
        self.ssh_invalid_user_cache_max = 10000
        
        # SSH事件合并（短窗口内合并相近事件）
        self.ssh_merge_window = 5  # 秒
        self.ssh_pending = {}
        
        self.logger.debug("事件处理器初始化完成")

    def _build_batch_event_brief(self, event_type: str, event_data: Dict[str, Any]) -> str:
        """为批量汇总生成单条简述。"""
        data = event_data.get('data') if isinstance(event_data.get('data'), dict) else {}
        parts = []
        if event_type in ('AddUser', 'DelUser'):
            if event_data.get('target_user'):
                parts.append(f"目标用户: {event_data['target_user']}")
            if event_data.get('target_uid') not in (None, ''):
                parts.append(f"目标用户 UID: {event_data['target_uid']}")
        if event_data.get('user') or event_data.get('IP'):
            parts.append(f"{event_data.get('user', '')}@{event_data.get('IP', '')}".strip("@"))
        if data.get('DISPLAY_NAME') or data.get('APP_NAME'):
            parts.append(data.get('DISPLAY_NAME') or data.get('APP_NAME'))
        if event_data.get('name'):
            parts.append(str(event_data.get('name')))
        if event_data.get('message'):
            parts.append(str(event_data.get('message'))[:80])
        if event_data.get('title') and event_type.startswith('TRIM_'):
            parts.append(str(event_data.get('title'))[:60])
        if event_data.get('share_name') and (
            event_type.startswith('PHOTO_') or event_type == 'FACE_RECOGNITION_UPDATED'
        ):
            parts.append(str(event_data.get('share_name'))[:60])
        if event_data.get('device_display') and event_type == 'PHOTO_DEVICE_REGISTERED':
            parts.append(str(event_data.get('device_display'))[:60])
        if event_type == 'FACE_RECOGNITION_UPDATED' and event_data.get('task_log_id') is not None:
            parts.append(f"人脸任务#{event_data.get('task_log_id')}")
        if event_data.get('title') and (
            event_type.startswith('MUSIC_') or event_type == 'MUSIC_LIBRARY_SUMMARY'
        ):
            parts.append(str(event_data.get('title'))[:60])
        if event_type == 'MUSIC_PLAYLIST_TRACK_ADDED' and event_data.get('playlist_name'):
            parts.append(str(event_data.get('playlist_name'))[:40])
        if event_type == 'WAN_IP_CHANGED':
            old_ip = event_data.get('old_wan_ip') or event_data.get('previous_wan_ip')
            new_ip = event_data.get('new_wan_ip') or event_data.get('wan_ip')
            if old_ip or new_ip:
                parts.append(f"{old_ip or '?'}→{new_ip or '?'}")
        if not parts:
            parts.append(event_type)
        return " | ".join([str(p).strip() for p in parts if p])[:120]

    def process_batch_events(self, batch_events: List[Dict[str, Any]]) -> bool:
        """同一轮轮询的事件合并为一条消息推送，避免高频触发渠道限流。"""
        if not batch_events:
            return False

        from monitor.batch_dedupe import dedupe_poll_batch_items

        batch_events = dedupe_poll_batch_items(batch_events)
        if not batch_events:
            return False

        latest_entry = batch_events[-1].get("entry")
        timestamp = getattr(latest_entry, "timestamp", datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        by_type: Dict[str, int] = {}
        preview_items: List[Dict[str, str]] = []
        grouped_events: Dict[str, List[Dict[str, Any]]] = {}
        raw_for_storage: List[Dict[str, Any]] = []
        source_keys: List[str] = []

        # 同一批次内 CPU 告警共用一次 Top3 采样，避免 N 次阻塞
        cpu_top_cache: Dict[str, Any] = {}
        for item in batch_events:
            event_type = str(item.get("event_type") or "unknown")
            event_data = item.get("event_data") or {}
            if event_type == "CPU_USAGE_ALARM":
                event_data = self._enrich_cpu_usage_alarm_event_data(
                    event_data, shared_cache=cpu_top_cache
                )
            entry = item.get("entry")
            source = str(item.get("source") or event_data.get("_source") or "db")
            source_cursor = str(
                item.get("row_id")
                or event_data.get("_source_cursor")
                or getattr(entry, "cursor", "")
                or ""
            )
            if source_cursor:
                source_keys.append(f"{source}:{event_type}:{source_cursor}")
            by_type[event_type] = by_type.get(event_type, 0) + 1
            grouped_events.setdefault(event_type, []).append({
                "timestamp": getattr(entry, "timestamp", timestamp),
                "event_data": event_data,
                "raw_log": getattr(entry, "raw_data", "{}"),
            })

            if len(preview_items) < 10:
                preview_items.append({
                    "event_type": event_type,
                    "timestamp": getattr(entry, "timestamp", timestamp),
                    "brief": self._build_batch_event_brief(event_type, event_data),
                })

            raw_for_storage.append({
                "event_type": event_type,
                "event_data": event_data,
                "timestamp": getattr(entry, "timestamp", timestamp),
                "raw_log": getattr(entry, "raw_data", "{}"),
            })

            # 原始日志仍逐条落库，便于后续排查
            self._store_notification_log(
                event_type=event_type,
                event_data=event_data,
                raw_log=getattr(entry, "raw_data", "{}"),
                entry=entry,
                source=str(item.get("source") or "db"),
            )

        summary_event_data = {
            "count": len(batch_events),
            "by_type": by_type,
            "items": preview_items,
            "grouped_events": grouped_events,
        }
        if source_keys:
            source_sig = "|".join(source_keys)
            summary_event_data["_source"] = "poll_batch_summary"
            summary_event_data["_source_key"] = hashlib.md5(source_sig.encode()).hexdigest()
        raw_log = json.dumps(raw_for_storage, ensure_ascii=False)[:6000]
        self.logger.info("轮询批量汇总推送：count=%s, types=%s", len(batch_events), len(by_type))
        result = self.notifier.send_notification(
            event_type='POLL_BATCH_SUMMARY',
            event_data=summary_event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        return result is not False and getattr(result, "success", None) is not False

    def _send_ssh_notification(self, event_type: str, event_data: Dict[str, Any], entry: JournalEntry):
        """发送SSH相关通知并存储日志"""
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.notifier.send_notification(
            event_type=event_type,
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log(event_type, event_data, raw_log, entry)

    def _schedule_ssh_event(self, key: str, event_type: str, event_data: Dict[str, Any],
                            entry: JournalEntry, log_message: str):
        """短窗口延迟发送SSH事件，等待合并"""
        existing = self.ssh_pending.pop(key, None)
        if existing:
            existing.get('timer').cancel()

        def _flush():
            pending = self.ssh_pending.pop(key, None)
            if not pending:
                return
            self.logger.info(pending['log_message'])
            self._send_ssh_notification(pending['event_type'], pending['event_data'], pending['entry'])

        timer = Timer(self.ssh_merge_window, _flush)
        timer.daemon = True
        self.ssh_pending[key] = {
            'event_type': event_type,
            'event_data': event_data,
            'entry': entry,
            'log_message': log_message,
            'timer': timer
        }
        timer.start()
    
    def _store_notification_log(self, event_type: str, event_data: Dict[str, Any], 
                               raw_log: str, entry: JournalEntry, source: str = "db"):
        """
        存储通知日志
        
        Args:
            event_type: 事件类型
            event_data: 事件数据
            raw_log: 原始日志
            entry: 日志条目对象
            source: 日志来源
        """
        try:
            # 优先使用真正的原始日志行，如果没有则使用传入的raw_log
            actual_raw_log = entry.original_line if entry.original_line else raw_log
            
            # 存储日志到数据库
            success = self.log_storage.store_log(
                event_type=event_type,
                raw_log=actual_raw_log,  # 使用真正的原始日志
                processed_data=event_data,
                source=source
            )
            
            if success:
                self.logger.debug(f"日志存储成功: {event_type}")
            else:
                self.logger.warning(f"日志存储失败: {event_type}")
                
        except Exception as e:
            self.logger.error(f"存储日志时发生错误: {e}")
    
    def get_handler(self, event_type: str) -> Optional[Callable]:
        """
        获取事件处理器
        
        Args:
            event_type: 事件类型
            
        Returns:
            处理函数或None
        """
        handler = self.handlers.get(event_type)
        if handler:
            return handler
        # 数据库中若出现新的 VM 事件（如 CREATE_VM / START_VM 等），
        # 且用户已在 monitor_events 中勾选该 eventId，则走通用推送。
        if "VM" in str(event_type).upper():
            return lambda ed, e, _et=event_type: self._handle_simple_notification(_et, ed, e)
        return None
    
    def _handle_media_login_success(self, event_data: Dict[str, Any], entry: JournalEntry):
        """影视库登录成功（logger 过滤或 trimactivity）。"""
        user = event_data.get('user', '')
        ip = event_data.get('IP', '')
        self.logger.info(f"影视库登录成功: {user}@{ip}")
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.notifier.send_notification(
            event_type='MEDIA_LOGIN_SUCC',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log(
            'MEDIA_LOGIN_SUCC', event_data, raw_log, entry, source='db'
        )

    def _handle_media_logout(self, event_data: Dict[str, Any], entry: JournalEntry):
        """影视库退出登录。"""
        user = event_data.get('user', '')
        ip = event_data.get('IP', '')
        self.logger.info(f"影视库退出登录: {user}@{ip}")
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.notifier.send_notification(
            event_type='MEDIA_LOGOUT',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log(
            'MEDIA_LOGOUT', event_data, raw_log, entry, source='db'
        )

    def _handle_login_success(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理登录成功事件"""
        user = event_data.get('user', '')
        ip = event_data.get('IP', '')
        via = event_data.get('via', '')
        
        self.logger.info(f"登录成功: {user}@{ip}")
        
        # 如果entry为None，使用默认值
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        
        self.notifier.send_notification(
            event_type='LoginSucc',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        
        # 存储原始日志
        self._store_notification_log(
            event_type='LoginSucc',
            event_data=event_data,
            raw_log=raw_log,
            entry=entry,
            source='db'
        )
    
    def _handle_login_2fa(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理二次验证登录事件"""
        user = event_data.get('user', '')
        ip = event_data.get('IP', '')
        via = event_data.get('via', '')
        
        self.logger.info(f"二次验证登录: {user}@{ip}")
        
        # 如果entry为None，使用默认值
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        
        self.notifier.send_notification(
            event_type='LoginSucc2FA1',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )

    def _handle_login_fail(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理登录失败事件"""
        user = event_data.get('user', '')
        ip = event_data.get('IP', '')
        via = event_data.get('via', '')
        
        self.logger.warning(f"登录失败: {user}@{ip}")
        
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        
        self.notifier.send_notification(
            event_type='LoginFail',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
    
    def _handle_logout(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理退出登录事件"""
        user = event_data.get('user', '')
        ip = event_data.get('IP', '')
        via = event_data.get('via', '')
        
        self.logger.info(f"退出登录: {user}@{ip}")
        
        # 如果entry为None，使用默认值
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        
        self.notifier.send_notification(
            event_type='Logout',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
    
    def _handle_found_disk(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理发现硬盘事件"""
        name = event_data.get('name', '')
        model = event_data.get('model', '')
        serial = event_data.get('serial', '')
        
        self.logger.info(f"发现硬盘: {name} ({model})")
        
        # 如果entry为None，使用默认值
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        
        self.notifier.send_notification(
            event_type='FoundDisk',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )

    def _handle_ssh_invalid_user(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理SSH无效用户尝试事件"""
        user = event_data.get('user', 'unknown')
        ip = event_data.get('IP', 'unknown')
        # 同一次尝试会同时产生 "Invalid user X" 与 "Failed ... for invalid user X" 两条日志，
        # 按 IP+user 短窗口去重，避免重复推送（与 _handle_ssh_auth_failed 一致）。
        key = f"{ip or 'unknown'}|{user or 'unknown'}"
        now = datetime.now().timestamp()
        last_ts = self.ssh_invalid_user_cache.get(key)
        if last_ts and (now - last_ts) < self.ssh_invalid_user_window:
            self.logger.debug(f"SSH无效用户去重: {user}@{ip}")
            return
        self.ssh_invalid_user_cache[key] = now
        # 清理过期缓存，控制规模
        if len(self.ssh_invalid_user_cache) > self.ssh_invalid_user_cache_max:
            cutoff = now - (self.ssh_invalid_user_window * 2)
            self.ssh_invalid_user_cache = {
                k: ts for k, ts in self.ssh_invalid_user_cache.items()
                if ts >= cutoff
            }
        self.logger.warning(f"SSH无效用户尝试: {user}@{ip}")
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.notifier.send_notification(
            event_type='SSH_INVALID_USER',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log('SSH_INVALID_USER', event_data, raw_log, entry)

    def _handle_ssh_auth_failed(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理SSH认证失败事件"""
        user = event_data.get('user', 'unknown')
        ip = event_data.get('IP', 'unknown')
        # 基于IP+user做短窗口去重，避免同一次尝试多条日志重复推送
        key = f"{ip or 'unknown'}|{user or 'unknown'}"
        now = datetime.now().timestamp()
        last_ts = self.ssh_auth_fail_cache.get(key)
        if last_ts and (now - last_ts) < self.ssh_auth_fail_window:
            self.logger.debug(f"SSH认证失败去重: {user}@{ip}")
            return
        self.ssh_auth_fail_cache[key] = now
        # 清理过期缓存，控制规模
        if len(self.ssh_auth_fail_cache) > self.ssh_auth_fail_cache_max:
            cutoff = now - (self.ssh_auth_fail_window * 2)
            self.ssh_auth_fail_cache = {
                k: ts for k, ts in self.ssh_auth_fail_cache.items()
                if ts >= cutoff
            }

        self.logger.warning(f"SSH认证失败: {user}@{ip}")
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.notifier.send_notification(
            event_type='SSH_AUTH_FAILED',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log('SSH_AUTH_FAILED', event_data, raw_log, entry)

    def _handle_ssh_login_success(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理SSH登录成功事件"""
        user = event_data.get('user', 'unknown')
        ip = event_data.get('IP', 'unknown')
        key_suffix = user
        self._schedule_ssh_event(
            key=f"ssh_login_success:{key_suffix}",
            event_type='SSH_LOGIN_SUCCESS',
            event_data=event_data,
            entry=entry,
            log_message=f"SSH登录成功: {user}@{ip}"
        )

    def _handle_ssh_disconnected(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理SSH断开连接事件"""
        user = event_data.get('user', 'unknown')
        ip = event_data.get('IP', 'unknown')
        key_suffix = user
        self._schedule_ssh_event(
            key=f"ssh_disconnected:{key_suffix}",
            event_type='SSH_DISCONNECTED',
            event_data=event_data,
            entry=entry,
            log_message=f"SSH断开连接: {user}@{ip}"
        )

    def _handle_app_crash(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理应用崩溃事件"""
        data = event_data.get('data', {})
        display_name = data.get('DISPLAY_NAME', data.get('APP_NAME', '未知应用'))
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        
        self.logger.warning(f"应用崩溃: {display_name}")
        
        # 如果entry为None，使用默认值
        raw_log = getattr(entry, 'raw_data', '{}')
        
        self.notifier.send_notification(
            event_type='APP_CRASH',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
    
    def _handle_app_update_failed(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理应用更新失败事件"""
        data = event_data.get('data', {})
        display_name = data.get('DISPLAY_NAME', data.get('APP_NAME', '未知应用'))
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        
        self.logger.warning(f"应用更新失败: {display_name}")
        
        # 如果entry为None，使用默认值
        raw_log = getattr(entry, 'raw_data', '{}')
        
        self.notifier.send_notification(
            event_type='APP_UPDATE_FAILED',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )

    def _handle_app_start_failed_local(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理应用启动失败事件（本地运行异常）"""
        data = event_data.get('data', {})
        display_name = data.get('DISPLAY_NAME', data.get('APP_NAME', '未知应用'))
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.logger.warning(f"应用启动失败: {display_name}")
        raw_log = getattr(entry, 'raw_data', '{}')
        self.notifier.send_notification(
            event_type='APP_START_FAILED_LOCAL_APP_RUN_EXCEPTION',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )

    def _handle_app_auto_start_failed_docker(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理应用自启动失败事件（Docker 不可用）"""
        data = event_data.get('data', {})
        display_name = data.get('DISPLAY_NAME', data.get('APP_NAME', '未知应用'))
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.logger.warning(f"应用自启动失败(Docker不可用): {display_name}")
        raw_log = getattr(entry, 'raw_data', '{}')
        self.notifier.send_notification(
            event_type='APP_AUTO_START_FAILED_DOCKER_NOT_AVAILABLE',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )

    def _handle_app_lifecycle(self, event_type: str, event_data: Dict[str, Any], entry: JournalEntry):
        """处理应用生命周期事件（APP_STARTED/STOPPED/UPDATED/INSTALLED/AUTO_STARTED/UNINSTALLED，来自数据库）"""
        data = event_data.get('data', {})
        display_name = data.get('DISPLAY_NAME', data.get('APP_NAME', '未知应用'))
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.logger.info(f"应用生命周期: {event_type} - {display_name}")
        raw_log = getattr(entry, 'raw_data', '{}')
        self.notifier.send_notification(
            event_type=event_type,
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log(event_type, event_data, raw_log, entry, source='db')

    def _handle_disk_io_err(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理磁盘IO错误事件（data 嵌套或顶层 disk/model/serial）。"""
        dev, _model, _sn, err_cnt = normalize_disk_io_payload(event_data)
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.logger.warning(f"磁盘IO错误: {dev}, 错误次数 {err_cnt}")
        raw_log = getattr(entry, 'raw_data', '{}')
        self.notifier.send_notification(
            event_type='DISK_IO_ERR',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log('DISK_IO_ERR', event_data, raw_log, entry, source='db')

    def _handle_trim_library_db(self, event_type: str, event_data: Dict[str, Any], entry: JournalEntry):
        """trimmedia.db / trimactivity.db 轮询产生的影视库事件。"""
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        result = self.notifier.send_notification(
            event_type=event_type,
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log(event_type, event_data, raw_log, entry, source='trim_media_db')
        return result

    def _handle_simple_notification(self, event_type: str, event_data: Dict[str, Any], entry: JournalEntry):
        """可选事件的通用处理：解析 parameter 后直接推送，无额外逻辑。"""
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        raw_log = getattr(entry, 'raw_data', '{}')
        result = self.notifier.send_notification(
            event_type=event_type,
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log(event_type, event_data, raw_log, entry, source='db')
        return result

    def _handle_docker_notification(self, event_type: str, event_data: Dict[str, Any], entry: JournalEntry):
        """Docker Engine 容器事件：推送并写入推送日志（来源 docker）。"""
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        raw_log = getattr(entry, 'raw_data', '{}')
        label = event_data.get("container_name") or event_data.get("container_id") or ""
        self.logger.info("Docker 容器事件 %s: %s", event_type, label)
        self.notifier.send_notification(
            event_type=event_type,
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp,
        )
        self._store_notification_log(event_type, event_data, raw_log, entry, source="docker")

    def _handle_backup_task_success(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理备份任务成功事件。"""
        task_name = event_data.get('task_name', '未知任务')
        op_id = event_data.get('operation_id', '')
        self.logger.info(f"备份任务成功: {task_name} (operation_id={op_id})")
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.notifier.send_notification(
            event_type='BACKUP_TASK_SUCCESS',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log('BACKUP_TASK_SUCCESS', event_data, raw_log, entry, source='backup_db')

    def _handle_backup_task_failed(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理备份任务失败事件。"""
        task_name = event_data.get('task_name', '未知任务')
        op_id = event_data.get('operation_id', '')
        err_code = event_data.get('error_code', '')
        self.logger.warning(f"备份任务失败: {task_name} (operation_id={op_id}, error_code={err_code})")
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.notifier.send_notification(
            event_type='BACKUP_TASK_FAILED',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log('BACKUP_TASK_FAILED', event_data, raw_log, entry, source='backup_db')

    def _handle_backup_task_partial_success(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理备份任务部分成功事件。"""
        task_name = event_data.get('task_name', '未知任务')
        op_id = event_data.get('operation_id', '')
        actual_count = event_data.get('actual_count', 0)
        self.logger.warning(f"备份任务部分成功: {task_name} (operation_id={op_id}, 实际传输={actual_count})")
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.notifier.send_notification(
            event_type='BACKUP_TASK_PARTIAL_SUCCESS',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log('BACKUP_TASK_PARTIAL_SUCCESS', event_data, raw_log, entry, source='backup_db')

    def _handle_scheduler_task_success(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理 fn-scheduler 任务执行成功事件。"""
        task_name = event_data.get('task_name', '未知任务')
        self.logger.info(f"任务计划执行成功: {task_name} (result_id={event_data.get('result_id')})")
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.notifier.send_notification(
            event_type='SCHEDULER_TASK_SUCCESS',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log('SCHEDULER_TASK_SUCCESS', event_data, raw_log, entry, source='scheduler_db')

    def _handle_scheduler_task_failed(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理 fn-scheduler 任务执行失败事件。"""
        task_name = event_data.get('task_name', '未知任务')
        self.logger.warning(f"任务计划执行失败: {task_name} (result_id={event_data.get('result_id')})")
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.notifier.send_notification(
            event_type='SCHEDULER_TASK_FAILED',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log('SCHEDULER_TASK_FAILED', event_data, raw_log, entry, source='scheduler_db')

    def _handle_scheduler_task_condition_failed(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理 fn-scheduler 任务条件不满足事件。"""
        task_name = event_data.get('task_name', '未知任务')
        self.logger.info(f"任务计划条件不满足: {task_name} (result_id={event_data.get('result_id')})")
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.notifier.send_notification(
            event_type='SCHEDULER_TASK_CONDITION_FAILED',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log('SCHEDULER_TASK_CONDITION_FAILED', event_data, raw_log, entry, source='scheduler_db')

    def _enrich_cpu_usage_alarm_event_data(
        self,
        event_data: Dict[str, Any],
        shared_cache: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """为 CPU 告警补采 Top3；失败静默。shared_cache 用于批量场景复用同一次采样。"""
        try:
            tops: Optional[List[Dict[str, Any]]] = None
            if shared_cache is not None and "tops" in shared_cache:
                tops = shared_cache.get("tops")  # type: ignore[assignment]
            else:
                try:
                    from src.utils.cpu_top import sample_top_cpu_processes
                except ImportError:
                    from utils.cpu_top import sample_top_cpu_processes  # type: ignore
                tops = sample_top_cpu_processes()
                if shared_cache is not None:
                    shared_cache["tops"] = tops
            if tops:
                event_data = dict(event_data or {})
                event_data["top_cpu_processes"] = tops
                self.logger.info(
                    "CPU告警 Top3: %s",
                    ", ".join(
                        f"{p.get('name')}={p.get('cpu_percent')}%" for p in tops
                    ),
                )
        except Exception as exc:
            self.logger.debug("CPU Top3 采样跳过: %s", exc)
            if shared_cache is not None and "tops" not in shared_cache:
                shared_cache["tops"] = []
        return event_data

    def _handle_cpu_usage_alarm(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理 CPU 使用率告警（parameter 含 data.THRESHOLD，如 {"from":"trim.resource-manager","eventId":"CPU_USAGE_ALARM","data":{"THRESHOLD":90},"datetime":...}）"""
        data = event_data.get('data', {})
        threshold = data.get('THRESHOLD', 0)
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.logger.warning(f"CPU使用率告警: 超过 {threshold}%")
        raw_log = getattr(entry, 'raw_data', '{}')
        event_data = self._enrich_cpu_usage_alarm_event_data(event_data)
        self.notifier.send_notification(
            event_type='CPU_USAGE_ALARM',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log('CPU_USAGE_ALARM', event_data, raw_log, entry, source='db')

    def _handle_cpu_usage_restored(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理 CPU 使用率恢复（parameter 含 data.THRESHOLD，如 {"from":"trim.resource-manager","eventId":"CPU_USAGE_RESTORED","data":{"THRESHOLD":90},"datetime":...}）"""
        data = event_data.get('data', {})
        threshold = data.get('THRESHOLD', 0)
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.logger.info(f"CPU使用率恢复: 已低于阈值 {threshold}%")
        raw_log = getattr(entry, 'raw_data', '{}')
        self.notifier.send_notification(
            event_type='CPU_USAGE_RESTORED',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log('CPU_USAGE_RESTORED', event_data, raw_log, entry, source='db')

    def _handle_memory_usage_alarm(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理内存使用率告警（trim.resource-manager，parameter 含 data.THRESHOLD）"""
        data = event_data.get('data', {})
        threshold = data.get('THRESHOLD', 0)
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.logger.warning(f"内存使用率告警: 超过 {threshold}%")
        raw_log = getattr(entry, 'raw_data', '{}')
        self.notifier.send_notification(
            event_type='MEMORY_USAGE_ALARM',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log('MEMORY_USAGE_ALARM', event_data, raw_log, entry, source='db')

    def _handle_memory_usage_restored(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理内存使用率恢复（parameter 含 data.THRESHOLD）"""
        data = event_data.get('data', {})
        threshold = data.get('THRESHOLD', 0)
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.logger.info(f"内存使用率恢复: 已低于阈值 {threshold}%")
        raw_log = getattr(entry, 'raw_data', '{}')
        self.notifier.send_notification(
            event_type='MEMORY_USAGE_RESTORED',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
        self._store_notification_log('MEMORY_USAGE_RESTORED', event_data, raw_log, entry, source='db')

    def _handle_cpu_temperature_alarm(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理 CPU 温度告警"""
        data = event_data.get('data', {})
        threshold = data.get('THRESHOLD', 0)
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.logger.warning(f"CPU温度告警: 超过 {threshold}°C")
        raw_log = getattr(entry, 'raw_data', '{}')
        self.notifier.send_notification(
            event_type='CPU_TEMPERATURE_ALARM',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
    
    def _handle_ups_onbatt(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理UPS切换到电池供电事件"""
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        
        self.logger.warning("UPS启动，切换到电池供电")
        
        # 如果entry为None，使用默认值
        raw_log = getattr(entry, 'raw_data', '{}')
        
        self.notifier.send_notification(
            event_type='UPS_ONBATT',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
    
    def _handle_ups_onbatt_lowbatt(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理UPS切换到电池供电且电池电量低事件"""
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        
        self.logger.warning("UPS启动，切换到电池供电，电池电量低警告")
        
        # 如果entry为None，使用默认值
        raw_log = getattr(entry, 'raw_data', '{}')
        
        self.notifier.send_notification(
            event_type='UPS_ONBATT_LOWBATT',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
    
    def _handle_ups_online(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理UPS切换到市电供电事件"""
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        
        self.logger.info("UPS启动，切换到市电供电模式")
        
        # 如果entry为None，使用默认值
        raw_log = getattr(entry, 'raw_data', '{}')
        
        self.notifier.send_notification(
            event_type='UPS_ONLINE',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )

    def _handle_ups_enable(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理开启 UPS 支持事件"""
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.logger.info("UPS 支持已开启")
        raw_log = getattr(entry, 'raw_data', '{}')
        self.notifier.send_notification(
            event_type='UPS_ENABLE',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )

    def _handle_ups_disable(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理关闭 UPS 支持事件"""
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        self.logger.info("UPS 支持已关闭")
        raw_log = getattr(entry, 'raw_data', '{}')
        self.notifier.send_notification(
            event_type='UPS_DISABLE',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
    
    def _add_to_cache_and_schedule_send(self, cache_list, timer_attr, event_data, event_type, entry):
        """将事件添加到缓存并安排发送"""
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        disk_details = self._extract_disk_details(event_data)
        if not disk_details:
            disk_details = [{
                'disk': '',
                'model': '',
                'serial': ''
            }]

        for detail in disk_details:
            event_entry = {
                'disk': detail.get('disk', ''),
                'model': detail.get('model', ''),
                'serial': detail.get('serial', ''),
                'timestamp': timestamp,
                'raw_log': getattr(entry, 'raw_data', '{}'),
                'full_event_data': event_data
            }
            cache_list.append(event_entry)

            event_desc = "磁盘唤醒" if event_type == 'DiskWakeup' else "磁盘休眠"
            disk_label = event_entry['disk'] or event_entry['serial'] or event_entry['model'] or "(未提供磁盘信息)"
            self.logger.debug("[%s] 磁盘: %s, 型号: %s, 序列号: %s, 时间: %s",
                              event_desc, disk_label, event_entry['model'], event_entry['serial'], timestamp)
        
        # 取消之前的定时器
        old_timer = getattr(self, timer_attr, None)
        if old_timer and old_timer.is_alive():
            old_timer.cancel()
        
        # 设置新的定时器，延迟发送合并事件
        new_timer = Timer(self.merge_window, lambda: self._send_merged_events(cache_list, event_type))
        new_timer.start()
        setattr(self, timer_attr, new_timer)
    
    def _handle_disk_wakeup(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理磁盘唤醒事件"""
        self._add_to_cache_and_schedule_send(
            self.disk_wakeup_cache, 
            'wakeup_timer', 
            event_data, 
            'DiskWakeup', 
            entry
        )
        
        # 存储原始日志用于后续分析
        raw_log = getattr(entry, 'raw_data', '{}')
        self._store_notification_log('DiskWakeup', event_data, raw_log, entry)

    def _handle_disk_spindown(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理磁盘休眠事件"""
        self._add_to_cache_and_schedule_send(
            self.disk_spindown_cache, 
            'spindown_timer', 
            event_data, 
            'DiskSpindown', 
            entry
        )
        
        # 存储原始日志用于后续分析
        raw_log = getattr(entry, 'raw_data', '{}')
        self._store_notification_log('DiskSpindown', event_data, raw_log, entry)

    def _send_merged_events(self, cache_list, event_type):
        """发送合并的磁盘事件"""
        if not cache_list:
            return
        
        # 创建合并的事件数据
        merged_data = {
            'merged_disks': cache_list,
            'count': len(cache_list),
            'event_type': event_type
        }
        
        # 获取最新的时间戳作为事件时间
        latest_timestamp = cache_list[-1]['timestamp']
        
        # 输出合并的日志
        event_desc = "磁盘唤醒" if event_type == 'DiskWakeup' else "磁盘休眠"
        self.logger.info("[%s合并] 共 %s 个磁盘事件", event_desc, len(cache_list))
        
        # 发送通知
        self.notifier.send_notification(
            event_type=event_type,
            event_data=merged_data,
            raw_log=str(cache_list),
            timestamp=latest_timestamp
        )
        
        # 清空缓存
        cache_list.clear()

    def _extract_disk_details(self, event_data: Dict[str, Any]) -> List[Dict[str, str]]:
        """从事件数据中提取磁盘信息。支持飞牛 NAS 的顶层格式：{"template":"DiskSpindown","user":"Lando","model":"...","serial":"..."} 或 {"disk":"sdb","model":"...","serial":"..."}"""
        details = []

        def add_candidate(source):
            if isinstance(source, dict):
                details.append(source)

        # 飞牛 NAS：parameter 顶层即为 disk/model/serial（或 template/user/model/serial），无 data 嵌套
        disk = self._pick_disk_field(event_data)
        model = self._pick_field(event_data, [
            'model', 'MODEL', 'Model', 'disk_model', 'diskModel', 'modelName', 'model_name'
        ])
        serial = self._pick_field(event_data, [
            'serial', 'SERIAL', 'Serial', 'sn', 'SN', 'serial_number', 'serialNumber', 'SerialNumber'
        ])
        if disk or model or serial:
            return [{'disk': disk, 'model': model, 'serial': serial}]

        data_section = event_data.get('data')
        add_candidate(event_data)
        if isinstance(data_section, dict):
            add_candidate(data_section)

        list_keys = [
            'disks', 'disk_list', 'diskList', 'devices', 'device_list',
            'DISKS', 'DISK_LIST', 'DEVICES'
        ]
        for container in filter(lambda x: isinstance(x, dict), [event_data, data_section]):
            for key in list_keys:
                items = container.get(key)
                if isinstance(items, list):
                    for item in items:
                        add_candidate(item)

        # 有些结构会把实际磁盘对象放在 'disk' 键下
        for container in list(details):
            disk_field = container.get('disk')
            if isinstance(disk_field, dict):
                add_candidate(disk_field)

        normalized = []
        for candidate in details:
            normalized_entry = {
                'disk': self._pick_disk_field(candidate),
                'model': self._pick_field(candidate, [
                    'model', 'MODEL', 'disk_model', 'diskModel', 'modelName', 'model_name', 'Model'
                ]),
                'serial': self._pick_field(candidate, [
                    'serial', 'SERIAL', 'sn', 'SN', 'serial_number', 'serialNumber', 'SerialNumber'
                ])
            }
            if any(normalized_entry.values()):
                normalized.append(normalized_entry)

        # 若未从列表/嵌套结构解析出任何磁盘，尝试把 event_data 或 data 当作单条磁盘信息再解析一次
        if not normalized:
            for single in [event_data, event_data.get('data') or {}]:
                if not isinstance(single, dict) or single in details:
                    continue
                disk = self._pick_disk_field(single)
                model = self._pick_field(single, [
                    'model', 'MODEL', 'disk_model', 'diskModel', 'modelName', 'model_name', 'Model'
                ])
                serial = self._pick_field(single, [
                    'serial', 'SERIAL', 'sn', 'SN', 'serial_number', 'serialNumber', 'SerialNumber'
                ])
                if disk or model or serial:
                    normalized.append({'disk': disk, 'model': model, 'serial': serial})
                    break

        return normalized

    def _pick_disk_field(self, candidate: Dict[str, Any]) -> str:
        disk = self._pick_field(candidate, [
            'disk', 'device', 'path', 'name', 'disk_name', 'diskName', 'DEVICE', 'DISK',
            'deviceName', 'device_name', 'devicePath', 'device_path', 'dev', 'DEV'
        ])
        if disk:
            return disk

        # 尝试槽位/序号
        slot = self._pick_field(candidate, ['slot', 'slot_id', 'bay', 'index', 'slotId'])
        if slot:
            return f"槽位 {slot}"

        # 某些日志只提供路径列表
        paths = candidate.get('paths') or candidate.get('PATHS')
        if isinstance(paths, list) and paths:
            return str(paths[0])

        return ''

    def _pick_field(self, candidate: Dict[str, Any], keys: List[str]) -> str:
        for key in keys:
            if key in candidate and candidate[key]:
                return self._coerce_str(candidate[key])
            upper = key.upper()
            if upper in candidate and candidate[upper]:
                return self._coerce_str(candidate[upper])
            camel = key[:1].lower() + key[1:]
            if camel in candidate and candidate[camel]:
                return self._coerce_str(candidate[camel])
        return ''

    def _coerce_str(self, value: Any) -> str:
        if isinstance(value, dict):
            # 常见结构: {'path': '/dev/sda', 'sn': '123'}
            for nested_key in ['path', 'device', 'name', 'disk', 'value']:
                if nested_key in value and value[nested_key]:
                    return str(value[nested_key])
            return ''
        if isinstance(value, list):
            return str(value[0]) if value else ''
        if value is None:
            return ''
        return str(value)
    
    def _handle_generic_login(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理通用登录事件"""
        user = event_data.get('user', '')
        ip = event_data.get('IP', '')
        via = event_data.get('via', '')
        
        self.logger.info(f"通用登录成功: {user}@{ip}")
        
        # 如果entry为None，使用默认值
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        
        self.notifier.send_notification(
            event_type='LoginSucc',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
    
    def _handle_generic_logout(self, event_data: Dict[str, Any], entry: JournalEntry):
        """处理通用登出事件"""
        user = event_data.get('user', '')
        ip = event_data.get('IP', '')
        via = event_data.get('via', '')
        
        self.logger.info(f"通用登出: {user}@{ip}")
        
        # 如果entry为None，使用默认值
        raw_log = getattr(entry, 'raw_data', '{}')
        timestamp = getattr(entry, 'timestamp', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        
        self.notifier.send_notification(
            event_type='Logout',
            event_data=event_data,
            raw_log=raw_log,
            timestamp=timestamp
        )
    
    def process_event(self, event_type: str, event_data: Dict[str, Any], entry: JournalEntry):
        """
        处理事件（通用接口）
        
        Args:
            event_type: 事件类型
            event_data: 事件数据
            entry: 日志条目
        """
        handler = self.get_handler(event_type)
        if handler:
            try:
                handler(event_data, entry)
                return True
            except Exception as e:
                self.logger.error(f"处理事件失败: {e}")
                return False
        else:
            self.logger.warning(f"未知事件类型: {event_type}")
            return False
