"""
多平台通知器
支持企业微信、钉钉和飞书的WebHook通知
"""

import json
import time
import logging
import hashlib
import urllib.parse
import threading
from contextlib import closing
import re
import smtplib
import ssl
import sqlite3
import os
from typing import Dict, Any, List, Tuple, Optional
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from email.header import Header
from email.utils import formataddr

from monitor.sqlite_uri import connect_readonly_with_fallback
from utils.logtime_display import display_now_str
from utils.value_parser import as_bool
from .channel_params import (
    meow_fields,
    parse_feishu_template,
    parse_json_object,
    render_feishu_template,
    render_webhook_request,
    validate_meow,
    validate_webhook,
    validate_wecom_app,
    wecom_app_fields,
)
from .connection_pool import ConnectionPool
from monitor.media_summary import MEDIA_SUMMARY_EVENT, format_media_summary
from monitor.music_summary import MUSIC_SUMMARY_EVENT, format_music_summary

# PushPlus 固定接口地址
PUSHPLUS_URL = "https://www.pushplus.plus/send"

# 企业微信应用文本消息上限 2048 字节
WECOM_TEXT_MAX_BYTES = 2000
# access_token 无效/过期/缺失
WECOM_TOKEN_INVALID_CODES = frozenset({40001, 40014, 41001, 42001})
# 进程内共享：热加载重建通知器时不必重新换取 token
_WECOM_TOKEN_CACHE: Dict[Tuple[str, str, str], Tuple[str, float]] = {}
_WECOM_TOKEN_LOCK = threading.Lock()

# MeoW 返回体 status（HTTP 状态统一为 200）
MEOW_STATUS_HINTS = {
    "400": "标题或消息参数错误",
    "403": "内容策略禁止发送",
    "404": "昵称未注册，请确认 MeoW App 中的昵称；同一 IP 一天内输错 3 次会被封禁",
    "429": "发送频率超限，非会员 3 秒 1 条、每分钟 15 条、每小时 60 条",
    "500": "MeoW 服务器错误",
}


def _truncate_utf8(text: str, max_bytes: int) -> str:
    raw = (text or "").encode("utf-8")
    if len(raw) <= max_bytes:
        return text or ""
    return raw[: max_bytes - 3].decode("utf-8", errors="ignore") + "..."

# Docker Engine 容器事件（与 monitor.docker_events_poller 中映射一致）
DOCKER_CONTAINER_EVENT_TYPES = frozenset({
    "DOCKER_CONTAINER_CREATE",
    "DOCKER_CONTAINER_START",
    "DOCKER_CONTAINER_STOP",
    "DOCKER_CONTAINER_DIE",
    "DOCKER_CONTAINER_OOM",
    "DOCKER_CONTAINER_KILL",
    "DOCKER_CONTAINER_PAUSE",
    "DOCKER_CONTAINER_UNPAUSE",
    "DOCKER_CONTAINER_RESTART",
    "DOCKER_CONTAINER_DESTROY",
})


def normalize_disk_io_payload(ed: Dict[str, Any]) -> Tuple[str, str, str, Any]:
    """DISK_IO_ERR：兼容 parameter 内 data.DEV 与顶层 disk/model/serial（与 DiskWakeup 扁平结构一致）。"""
    nested = ed.get("data")
    data = nested if isinstance(nested, dict) else {}
    dev = (data.get("DEV") or data.get("dev") or ed.get("disk") or ed.get("dev") or "")
    dev = str(dev).strip()
    model = (data.get("MODEL") or data.get("model") or ed.get("model") or "")
    model = str(model).strip()
    sn = (data.get("SN") or data.get("sn") or ed.get("serial") or "")
    sn = str(sn).strip()
    err_cnt = data.get("ERR_CNT", data.get("err_cnt"))
    if err_cnt is None:
        err_cnt = ed.get("ERR_CNT", ed.get("err_cnt", 0))
    return dev, model, sn, err_cnt


@dataclass
class MultiPlatformMessage:
    """多平台消息"""
    
    title: str = ""
    content: str = ""

    def merged_plain_text(self, *, blank_line_between: bool = False) -> str:
        """标题与正文合并为一段纯文本。正文为空时不追加分隔符，避免极简模式末尾多余空行。"""
        title = self.title or ""
        content_raw = self.content or ""
        if not content_raw.strip():
            return title
        sep = "\n\n" if blank_line_between else "\n"
        return f"{title}{sep}{content_raw}"
    
    def to_wechat_format(self) -> Dict[str, Any]:
        """转换为企业微信格式"""
        return {
            "msgtype": "text",
            "text": {
                "content": self.merged_plain_text()
            }
        }
    
    def to_dingtalk_format(self) -> Dict[str, Any]:
        """转换为钉钉格式"""
        return {
            "msgtype": "text",
            "text": {
                "content": self.merged_plain_text()
            }
        }
    
    def to_feishu_format(self) -> Dict[str, Any]:
        """转换为飞书格式"""
        return {
            "msg_type": "text",
            "content": {
                "text": self.merged_plain_text()
            }
        }

    def webhook_values(self) -> Dict[str, str]:
        """飞书和通用 Webhook 共用同一组消息占位符。"""
        return {
            "title": self.title or "",
            "content": self.content or "",
            "text": self.merged_plain_text(),
            "time": display_now_str(),
        }


class MultiPlatformNotifier:
    """多平台通知器"""
    BATCH_PER_TYPE_LIMIT = 3
    BATCH_MAX_TYPES = 6
    BATCH_MAX_CHARS = 3200
    _EMOJI_RE = re.compile(
        "["  # 常见 emoji / pictographs 范围（覆盖面足够用于“去表情展示”）
        "\U0001F300-\U0001F5FF"  # symbols & pictographs
        "\U0001F600-\U0001F64F"  # emoticons
        "\U0001F680-\U0001F6FF"  # transport & map
        "\U0001F700-\U0001F77F"  # alchemical symbols
        "\U0001F780-\U0001F7FF"  # geometric extended
        "\U0001F800-\U0001F8FF"  # arrows-c
        "\U0001F900-\U0001F9FF"  # supplemental symbols
        "\U0001FA00-\U0001FAFF"  # symbols & pictographs extended
        "\u2600-\u27BF"          # misc symbols + dingbats
        "\u200d"                 # zero width joiner
        "\ufe0f"                 # variation selector
        "]+",
        flags=re.UNICODE,
    )
    
    # 事件标题映射
    EVENT_TITLES = {
        'LoginSucc': '🔐 飞牛NAS-登录成功通知',
        'LoginSucc2FA1': '🔐 飞牛NAS-二次验证登录',
        'LoginFail': '❌ 飞牛NAS-登录失败告警',
        'Logout': '👋 飞牛NAS-退出登录通知',
        'AddUser': '👤 飞牛NAS-创建用户',
        'DelUser': '🗑️ 飞牛NAS-删除用户',
        'FoundDisk': '💾 飞牛NAS-发现新硬盘',
        'InsertDisk': '💾 飞牛NAS-插入硬盘',
        'EjectDisk': '🧷 飞牛NAS-弹出硬盘',
        'StorageBroken': '⚠️ 飞牛NAS-存储空间损坏',
        'STORAGE_DEGRADED': '⚠️ 飞牛NAS-存储空间降级',
        'SSH_INVALID_USER': '⚠️ 飞牛NAS-SSH无效用户尝试',
        'SSH_AUTH_FAILED': '❌ 飞牛NAS-SSH认证失败',
        'SSH_LOGIN_SUCCESS': '🔐 飞牛NAS-SSH登录成功',
        'SSH_DISCONNECTED': '👋 飞牛NAS-SSH断开连接',
        'SSH_ENABLED': '🔓 飞牛NAS-SSH已启用',
        'SSH_DISABLED': '🔒 飞牛NAS-SSH已关闭',
        'SSH_OPEN_TIMEOUT': '⏰ 飞牛NAS-SSH开启超时提醒',
        'APP_CRASH': '💥 飞牛NAS-应用崩溃告警',
        'APP_UPDATE_FAILED': '💥 飞牛NAS-应用更新失败告警',
        'APP_START_FAILED_LOCAL_APP_RUN_EXCEPTION': '💥 飞牛NAS-应用启动失败告警',
        'APP_AUTO_START_FAILED_DOCKER_NOT_AVAILABLE': '💥 飞牛NAS-应用自启动失败告警',
        'CPU_USAGE_ALARM': '📊 飞牛NAS-CPU使用率告警',
        'CPU_USAGE_RESTORED': '✅ 飞牛NAS-CPU使用率恢复',
        'MEMORY_USAGE_ALARM': '📊 飞牛NAS-内存使用率告警',
        'MEMORY_USAGE_RESTORED': '✅ 飞牛NAS-内存使用率恢复',
        'CPU_TEMPERATURE_ALARM': '🌡️ 飞牛NAS-CPU温度告警',
        'UPS_ONBATT': '⚠️ 飞牛NAS-UPS切换到电池供电模式',
        'UPS_ONBATT_LOWBATT': '🚨 飞牛NAS-UPS切换到电池供电模式',
        'UPS_ONLINE': '✅ 飞牛NAS-UPS切换到市电供电模式',
        'UPS_ENABLE': '🔌 飞牛NAS-开启UPS支持',
        'UPS_DISABLE': '🔌 飞牛NAS-关闭UPS支持',
        'DiskWakeup': '☀️ 飞牛NAS-磁盘唤醒通知',
        'DiskSpindown': '🌙 飞牛NAS-磁盘休眠通知',
        'APP_START': '🔔 飞牛NAS-监控启动通知',
        'APP_STOP': '🔕 飞牛NAS-监控关闭通知',
        # 数据库 log 表 eventId 直接对应（应用生命周期）
        'APP_STARTED': '✅ 飞牛NAS-应用已启动',
        'APP_STOPPED': '🛑 飞牛NAS-应用已停止',
        'APP_UPDATED': '🔄 飞牛NAS-应用已更新',
        'APP_INSTALLED': '📦 飞牛NAS-应用已安装',
        'APP_AUTO_STARTED': '▶️ 飞牛NAS-应用已自启动',
        'APP_UNINSTALLED': '🗑️ 飞牛NAS-应用已卸载',
        'DISK_IO_ERR': '⚠️ 飞牛NAS-磁盘IO错误告警',
        'TEST_PUSH': '🧪 飞牛NAS-测试推送',
        'DND_SUMMARY': '📋 飞牛NAS-勿扰时段汇总',
        'STARTUP_QUIET_SUMMARY': '🌙 飞牛NAS-开机静默期汇总',
        'NAS_PATROL_REPORT': '飞牛NAS-巡检任务完成',
        'POLL_BATCH_SUMMARY': '飞牛NAS-多事件合并通知',
        'BACKUP_TASK_SUCCESS': '✅ 飞牛NAS-备份任务完成',
        'BACKUP_TASK_FAILED': '❌ 飞牛NAS-备份任务失败',
        'BACKUP_TASK_PARTIAL_SUCCESS': '⚠️ 飞牛NAS-备份任务部分成功',
        'SCHEDULER_TASK_SUCCESS': '✅ 飞牛NAS-任务计划执行成功',
        'SCHEDULER_TASK_FAILED': '❌ 飞牛NAS-任务计划执行失败',
        'SCHEDULER_TASK_CONDITION_FAILED': '⚠️ 飞牛NAS-任务计划条件不满足',
        # 可选事件（默认不推送）
        'ARCHIVING_SUCCESS': '📦 飞牛NAS-归档成功',
        'DeleteFile': '🗑️ 飞牛NAS-文件删除',
        'MovetoTrashbin': '🗑️ 飞牛NAS-移到回收站',
        'SHARE_EVENTID_DEL': '📤 飞牛NAS-共享删除',
        'SHARE_EVENTID_PUT': '📤 飞牛NAS-共享添加/更新',
        'WEBDAV_ENABLED': '🌐 飞牛NAS-WebDAV已启用',
        'WEBDAV_DISABLED': '🛑 飞牛NAS-WebDAV已关闭',
        'SAMBA_ENABLED': '📂 飞牛NAS-Samba已启用',
        'SAMBA_DISABLED': '🛑 飞牛NAS-Samba已关闭',
        'DLNA_ENABLED': '📺 飞牛NAS-DLNA已启用',
        'DLNA_DISABLED': '🛑 飞牛NAS-DLNA已关闭',
        'FTP_ENABLED': '📁 飞牛NAS-FTP已启用',
        'FTP_DISABLED': '🛑 飞牛NAS-FTP已关闭',
        'NFS_ENABLED': '📂 飞牛NAS-NFS已启用',
        'NFS_DISABLED': '🛑 飞牛NAS-NFS已关闭',
        'FW_ENABLE': '🔥 飞牛NAS-防火墙已开启',
        'FW_DISABLE': '🔥 飞牛NAS-防火墙已关闭',
        'SECURITY_PORTCHANGED': '🔒 飞牛NAS-安全/端口变更',
        'WAN_IP_CHANGED': '🌐 飞牛NAS-外网IP变化',
        'CREATE_VM': '🖥️ 飞牛NAS-创建虚拟机',
        'START_VM': '🖥️ 飞牛NAS-操作虚拟机开机',
        'STATUS_SHUTOFF_VM': '🖥️ 飞牛NAS-虚拟机已关机',
        'STATUS_PAUSED_VM': '🖥️ 飞牛NAS-虚拟机已暂停',
        'PAUSE_VM': '🖥️ 飞牛NAS-操作虚拟机暂停',
        'RESUME_VM': '🖥️ 飞牛NAS-操作虚拟机恢复',
        'STATUS_RESUMED_VM': '🖥️ 飞牛NAS-虚拟机已恢复',
        'REBOOT_VM': '🖥️ 飞牛NAS-操作虚拟机重启',
        'STATUS_REBOOTED_VM': '🖥️ 飞牛NAS-虚拟机已重启',
        'EDIT_VM': '🖥️ 飞牛NAS-修改虚拟机配置',
        'OVA_EXPORT_VM': '🖥️ 飞牛NAS-导出 OVA 成功',
        'DELETE_VM': '🗑️ 飞牛NAS-删除虚拟机',
        'SHUTDOWN_VM': '🖥️ 飞牛NAS-操作虚拟机关机',
        'STATUS_RUNNING_VM': '🖥️ 飞牛NAS-虚拟机已开机',
        'DESTROY_VM': '🗑️ 飞牛NAS-虚拟机已销毁',
        # 影视库
        'MEDIA_LOGIN_SUCC': '🎬 飞牛NAS-影视库登录成功',
        'MEDIA_LOGOUT': '🎬 飞牛NAS-影视库退出登录',
        'MEDIA_USER_CREATED': '👤 飞牛NAS-影视库创建用户',
        'TRIM_RESOURCE_ADDED': '📥 飞牛NAS-影视资源入库',
        'TRIM_SCRAPE_SUCCESS': '✅ 飞牛NAS-影视刮削完成',
        'MEDIA_LIBRARY_SUMMARY': '📚 飞牛NAS-影视处理汇总',
        'PHOTO_SHARE_CREATED': '📥 飞牛NAS-相册分享创建',
        'PHOTO_SHARE_EXPIRED': '⏱️ 飞牛NAS-相册分享过期',
        'PHOTO_DEVICE_REGISTERED': '📱 飞牛NAS-相册同步设备',
        'FACE_RECOGNITION_UPDATED': '✅ 飞牛NAS-相册人脸识别',
        'MUSIC_TRACK_ADDED': '🎵 飞牛NAS-音乐入库',
        'MUSIC_TRACK_REMOVED': '🎵 飞牛NAS-音乐移出库',
        'MUSIC_LIBRARY_SUMMARY': '🎵 飞牛NAS-音乐库汇总',
        'MUSIC_FAVORITED': '❤️ 飞牛NAS-音乐收藏',
        'MUSIC_PLAYLIST_TRACK_ADDED': '🎶 飞牛NAS-加入歌单',
        # Docker 容器（Engine events）
        'DOCKER_CONTAINER_CREATE': '📦 飞牛NAS-Docker容器已创建',
        'DOCKER_CONTAINER_START': '▶️ 飞牛NAS-Docker容器已启动',
        'DOCKER_CONTAINER_STOP': '⏹️ 飞牛NAS-Docker容器已停止',
        'DOCKER_CONTAINER_DIE': '🛑 飞牛NAS-Docker容器已退出',
        'DOCKER_CONTAINER_OOM': '💥 飞牛NAS-Docker容器OOM',
        'DOCKER_CONTAINER_KILL': '⚠️ 飞牛NAS-Docker容器已Kill',
        'DOCKER_CONTAINER_PAUSE': '⏸️ 飞牛NAS-Docker容器已暂停',
        'DOCKER_CONTAINER_UNPAUSE': '▶️ 飞牛NAS-Docker容器已恢复',
        'DOCKER_CONTAINER_RESTART': '🔄 飞牛NAS-Docker容器重启',
        'DOCKER_CONTAINER_DESTROY': '🗑️ 飞牛NAS-Docker容器已删除',
    }
    
    # Bark事件标题映射 - 用于Bark推送，标题统一为"飞牛NAS通知"
    BARK_EVENT_CONTENTS = {
        'LoginSucc': '用户{user}登录成功',
        'LoginSucc2FA1': '用户{user}登录触发二次校验',
        'LoginFail': '用户{user}登录失败，请检查是否有异常尝试。',
        'Logout': '用户{user}退出登录',
        'FoundDisk': '发现新硬盘{disk_info}',
        'InsertDisk': '插入硬盘{name}',
        'EjectDisk': '弹出硬盘{name}',
        'StorageBroken': '存储空间损坏 volume={volume}',
        'STORAGE_DEGRADED': '存储空间{volume}已降级',
        'SSH_INVALID_USER': '无效用户{user}尝试登录',
        'SSH_AUTH_FAILED': 'SSH认证失败{user_info}',
        'SSH_LOGIN_SUCCESS': 'SSH用户{user}登录成功',
        'SSH_DISCONNECTED': 'SSH连接已断开',
        'SSH_ENABLED': 'SSH服务已启用',
        'SSH_DISABLED': 'SSH服务已关闭',
        'SSH_OPEN_TIMEOUT': 'SSH已开启超过{remind_minutes}分钟仍未关闭',
        'APP_CRASH': '应用{name}崩溃',
        'APP_UPDATE_FAILED': '应用{name}更新失败',
        'APP_START_FAILED_LOCAL_APP_RUN_EXCEPTION': '应用{name}启动失败',
        'APP_AUTO_START_FAILED_DOCKER_NOT_AVAILABLE': '应用{name}自启动失败(Docker不可用)',
        'CPU_USAGE_ALARM': 'CPU使用率超过{threshold}%',
        'CPU_USAGE_RESTORED': 'CPU使用率已恢复至阈值{threshold}%以下',
        'MEMORY_USAGE_ALARM': '内存使用率超过{threshold}%',
        'MEMORY_USAGE_RESTORED': '内存使用率已恢复至阈值{threshold}%以下',
        'CPU_TEMPERATURE_ALARM': 'CPU温度超过{threshold}°C',
        'UPS_ONBATT': 'UPS提示：UPS切换到电池供电',
        'UPS_ONBATT_LOWBATT': 'UPS提示：UPS低电量自动关机',
        'UPS_ONLINE': 'UPS提示：UPS切换到市电供电',
        'UPS_ENABLE': '已开启UPS支持',
        'UPS_DISABLE': '已关闭UPS支持',
        'DiskWakeup': '磁盘被唤醒',
        'DiskSpindown': '磁盘进入休眠状态',
        'APP_START': '飞牛NAS通知启动',
        'APP_STOP': '飞牛NAS通知已停止',
        'APP_STARTED': '应用{name}已启动',
        'APP_STOPPED': '应用{name}已停止',
        'APP_UPDATED': '应用{name}已更新',
        'APP_INSTALLED': '应用{name}已安装',
        'APP_AUTO_STARTED': '应用{name}已自启动',
        'APP_UNINSTALLED': '应用{name}已卸载',
        'DISK_IO_ERR': '磁盘{dev}发生IO错误，错误次数{err_cnt}',
        'TEST_PUSH': '测试推送',
        'DND_SUMMARY': '勿扰时段事件汇总',
        'NAS_PATROL_REPORT': 'NAS定时巡检',
        'POLL_BATCH_SUMMARY': '多事件合并通知',
        'BACKUP_TASK_SUCCESS': '备份任务完成',
        'BACKUP_TASK_FAILED': '备份任务失败',
        'BACKUP_TASK_PARTIAL_SUCCESS': '备份任务部分成功',
        'SCHEDULER_TASK_SUCCESS': '任务计划执行成功',
        'SCHEDULER_TASK_FAILED': '任务计划执行失败',
        'SCHEDULER_TASK_CONDITION_FAILED': '任务计划条件不满足',
        'ARCHIVING_SUCCESS': '归档成功',
        'DeleteFile': '文件删除',
        'MovetoTrashbin': '移到回收站',
        'SHARE_EVENTID_DEL': '共享删除',
        'SHARE_EVENTID_PUT': '共享添加/更新',
        'WEBDAV_ENABLED': 'WebDAV已启用',
        'WEBDAV_DISABLED': 'WebDAV已关闭',
        'SAMBA_ENABLED': 'Samba已启用',
        'SAMBA_DISABLED': 'Samba已关闭',
        'DLNA_ENABLED': 'DLNA已启用',
        'DLNA_DISABLED': 'DLNA已关闭',
        'FTP_ENABLED': 'FTP已启用',
        'FTP_DISABLED': 'FTP已关闭',
        'NFS_ENABLED': 'NFS已启用',
        'NFS_DISABLED': 'NFS已关闭',
        'FW_ENABLE': '防火墙已开启',
        'FW_DISABLE': '防火墙已关闭',
        'SECURITY_PORTCHANGED': '安全/端口变更',
        'WAN_IP_CHANGED': '外网IP变化 {old_wan_ip}→{new_wan_ip}',
        'CREATE_VM': '创建虚拟机{vm_title}',
        'START_VM': '用户{user}操作虚拟机{vm_title}开机',
        'STATUS_SHUTOFF_VM': '虚拟机{vm_title}切换到关机状态',
        'STATUS_PAUSED_VM': '虚拟机{vm_title}切换到暂停状态',
        'PAUSE_VM': '用户{user}操作虚拟机{vm_title}暂停',
        'RESUME_VM': '用户{user}操作虚拟机{vm_title}恢复',
        'STATUS_RESUMED_VM': '虚拟机{vm_title}切换到恢复状态',
        'REBOOT_VM': '用户{user}操作虚拟机{vm_title}重启',
        'STATUS_REBOOTED_VM': '虚拟机{vm_title}已重启',
        'EDIT_VM': '修改了虚拟机{vm_title}的配置',
        'OVA_EXPORT_VM': '导出虚拟机{vm_title}的 OVA 文件成功',
        'DELETE_VM': '删除了虚拟机{vm_title}',
        'SHUTDOWN_VM': '用户{user}关闭虚拟机{vm_title}',
        'STATUS_RUNNING_VM': '用户{user}开启虚拟机{vm_title}',
        'DESTROY_VM': '用户{user}销毁虚拟机{vm_title}',
        'MEDIA_LOGIN_SUCC': '影视库登录 {user}',
        'MEDIA_LOGOUT': '影视库退出 {user}',
        'MEDIA_USER_CREATED': '影视库创建用户',
        'TRIM_RESOURCE_ADDED': '影视资源入库',
        'TRIM_SCRAPE_SUCCESS': '影视刮削完成',
        'PHOTO_SHARE_CREATED': '相册分享创建',
        'PHOTO_SHARE_EXPIRED': '相册分享过期',
        'PHOTO_DEVICE_REGISTERED': '相册同步设备',
        'FACE_RECOGNITION_UPDATED': '相册人脸识别',
        'MUSIC_TRACK_ADDED': '音乐入库',
        'MUSIC_TRACK_REMOVED': '音乐移出库',
        'MUSIC_LIBRARY_SUMMARY': '音乐库汇总',
        'MUSIC_FAVORITED': '音乐收藏 {title}',
        'MUSIC_PLAYLIST_TRACK_ADDED': '加入歌单 {playlist_name}',
        'DOCKER_CONTAINER_CREATE': 'Docker容器 {container_name} 已创建',
        'DOCKER_CONTAINER_START': 'Docker容器 {container_name} 已启动',
        'DOCKER_CONTAINER_STOP': 'Docker容器 {container_name} 已停止',
        'DOCKER_CONTAINER_DIE': 'Docker容器 {container_name} 已退出',
        'DOCKER_CONTAINER_OOM': 'Docker容器 {container_name} OOM',
        'DOCKER_CONTAINER_KILL': 'Docker容器 {container_name} kill',
        'DOCKER_CONTAINER_PAUSE': 'Docker容器 {container_name} 已暂停',
        'DOCKER_CONTAINER_UNPAUSE': 'Docker容器 {container_name} 已恢复运行',
        'DOCKER_CONTAINER_RESTART': 'Docker容器 {container_name} 重启',
        'DOCKER_CONTAINER_DESTROY': 'Docker容器 {container_name} 已删除',
    }
    
    # 事件备注
    EVENT_NOTES = {
        'LoginSucc': '系统检测到用户登录成功，请确认是否为本人操作。',
        'LoginSucc2FA1': '用户已完成两步验证的第一步，等待二次验证。',
        'LoginFail': '系统检测到登录失败，请检查是否有异常尝试。',
        'Logout': '用户已安全退出系统。',
        'AddUser': '系统用户已创建，请确认是否为预期操作。',
        'DelUser': '系统用户已删除，请确认是否为预期操作。',
        'FoundDisk': '检测到新存储设备接入系统。',
        'InsertDisk': '检测到存储设备插入。',
        'EjectDisk': '检测到存储设备弹出。',
        'StorageBroken': '检测到存储空间损坏，请尽快检查。',
        'STORAGE_DEGRADED': '检测到存储空间已降级，请及时检查存储与磁盘状态。',
        'SSH_INVALID_USER': '检测到无效用户登录尝试，请注意安全。',
        'SSH_AUTH_FAILED': 'SSH认证失败，请确认是否为合法用户。',
        'SSH_LOGIN_SUCCESS': 'SSH登录成功，请确认是否为本人操作。',
        'SSH_DISCONNECTED': 'SSH连接已断开。',
        'SSH_ENABLED': 'SSH 服务已启用（systemd Started ssh.service）。',
        'SSH_DISABLED': 'SSH 服务已关闭（systemd Stopped ssh.service）。',
        'SSH_OPEN_TIMEOUT': '请确认是否仍需保持 SSH 开启；未关闭将按设定间隔继续提醒。',
        'APP_CRASH': '应用程序异常退出，建议检查应用状态和日志。',
        'APP_UPDATE_FAILED': '应用程序更新失败，建议检查应用状态和日志。',
        'APP_START_FAILED_LOCAL_APP_RUN_EXCEPTION': '应用程序启动失败（本地运行异常），建议检查应用状态和日志。',
        'APP_AUTO_START_FAILED_DOCKER_NOT_AVAILABLE': '应用程序自启动失败（Docker 不可用），请检查 Docker 服务。',
        'CPU_USAGE_ALARM': 'CPU 使用率超过阈值，建议检查系统负载或关闭占用高的进程。',
        'CPU_USAGE_RESTORED': 'CPU 使用率已恢复至阈值以下，负载正常。',
        'MEMORY_USAGE_ALARM': '内存使用率超过阈值，建议检查占用内存的进程或服务。',
        'MEMORY_USAGE_RESTORED': '内存使用率已恢复至阈值以下。',
        'CPU_TEMPERATURE_ALARM': 'CPU 温度超过阈值，请检查散热与机箱通风。',
        'UPS_ONBATT': 'UPS切换到电池供电模式，请注意电池电量。',
        'UPS_ONBATT_LOWBATT': 'UPS切换到电池供电模式，低电量自动关机，请尽快恢复市电供应。',
        'UPS_ONLINE': 'UPS切换到市电供电模式，电力供应恢复正常。',
        'UPS_ENABLE': '系统已开启 UPS 支持。',
        'UPS_DISABLE': '系统已关闭 UPS 支持。',
        'DiskWakeup': '磁盘已被唤醒。',
        'DiskSpindown': '磁盘已进入休眠状态。',
        'APP_START': '飞牛NAS日志监控服务已启动，开始监控系统事件。',
        'APP_STOP': '飞牛NAS日志监控服务已停止，暂停监控系统事件。',
        'APP_STARTED': '应用已成功启动。',
        'APP_STOPPED': '应用已停止运行。',
        'APP_UPDATED': '应用已更新到新版本。',
        'APP_INSTALLED': '新应用已安装。',
        'APP_AUTO_STARTED': '▶应用已随系统自启动。',
        'APP_UNINSTALLED': '应用已卸载。',
        'DISK_IO_ERR': '磁盘发生IO错误，请检查硬盘健康与连接。',
        'TEST_PUSH': 'Web 配置页发送的测试消息。',
        'NAS_PATROL_REPORT': '',
        'POLL_BATCH_SUMMARY': '',
        'BACKUP_TASK_SUCCESS': '备份任务执行完成。',
        'BACKUP_TASK_FAILED': '备份任务执行失败，请检查任务配置与网络状态。',
        'BACKUP_TASK_PARTIAL_SUCCESS': '备份任务部分完成，部分文件未能成功传输。',
        'SCHEDULER_TASK_SUCCESS': '任务计划执行完成。',
        'SCHEDULER_TASK_FAILED': '任务计划执行失败，请检查脚本与执行日志。',
        'SCHEDULER_TASK_CONDITION_FAILED': '任务计划触发条件不满足，任务未执行。',
        'ARCHIVING_SUCCESS': '系统完成归档任务。',
        'DeleteFile': '文件已被删除。',
        'MovetoTrashbin': '文件已移至回收站。',
        'SHARE_EVENTID_DEL': '共享已删除。',
        'SHARE_EVENTID_PUT': '共享已添加或更新。',
        'WEBDAV_ENABLED': 'WebDAV 服务已启用。',
        'WEBDAV_DISABLED': 'WebDAV 服务已关闭。',
        'SAMBA_ENABLED': 'Samba 服务已启用。',
        'SAMBA_DISABLED': 'Samba 服务已关闭。',
        'DLNA_ENABLED': 'DLNA 服务已启用。',
        'DLNA_DISABLED': 'DLNA 服务已关闭。',
        'FTP_ENABLED': 'FTP 服务已启用。',
        'FTP_DISABLED': 'FTP 服务已关闭。',
        'NFS_ENABLED': 'NFS 服务已启用。',
        'NFS_DISABLED': 'NFS 服务已关闭。',
        'FW_ENABLE': '防火墙已开启。',
        'FW_DISABLE': '防火墙已关闭。',
        'SECURITY_PORTCHANGED': '安全或端口设置已变更。',
        'WAN_IP_CHANGED': '检测到外网出口 IP 发生变化，请确认是否为宽带重拨或网络切换。',
        'CREATE_VM': '用户已创建虚拟机。',
        'START_VM': '用户已操作虚拟机开机。',
        'STATUS_SHUTOFF_VM': '虚拟机当前为关机状态。',
        'STATUS_PAUSED_VM': '虚拟机当前为暂停状态。',
        'PAUSE_VM': '用户已操作虚拟机暂停。',
        'RESUME_VM': '用户已操作虚拟机恢复。',
        'STATUS_RESUMED_VM': '虚拟机当前为恢复状态。',
        'REBOOT_VM': '用户已操作虚拟机重启。',
        'STATUS_REBOOTED_VM': '虚拟机已完成重启。',
        'EDIT_VM': '用户已修改虚拟机配置。',
        'OVA_EXPORT_VM': '虚拟机 OVA 导出成功。',
        'DELETE_VM': '用户已删除虚拟机。',
        'SHUTDOWN_VM': '用户已执行虚拟机关机操作。',
        'STATUS_RUNNING_VM': '用户已执行虚拟机开机操作。',
        'DESTROY_VM': '用户已销毁虚拟机，请确认是否为预期操作。',
        'MEDIA_LOGIN_SUCC': '影视库用户登录成功。',
        'MEDIA_LOGOUT': '影视库用户退出登录。',
        'MEDIA_USER_CREATED': '影视库管理员创建用户成功。',
        'TRIM_RESOURCE_ADDED': '资源入库与刮削通知累计后，连续60秒无新增时统一推送本轮汇总。',
        'TRIM_SCRAPE_SUCCESS': '已观察到的刮削完成记录参与本轮汇总；静默不代表整个任务完成。',
        'PHOTO_SHARE_CREATED': '相册库新增了对外分享链接。',
        'PHOTO_SHARE_EXPIRED': '该相册分享已超过有效期。',
        'PHOTO_DEVICE_REGISTERED': '相册库已登记新的同步设备。',
        'FACE_RECOGNITION_UPDATED': '相册人脸识别告一段落，以下为本次汇总。',
        'MUSIC_TRACK_ADDED': '曲目入库与移出累计后，连续60秒无新增时统一推送本轮汇总。',
        'MUSIC_TRACK_REMOVED': '曲目被标记删除或文件失效后参与本轮汇总；静默不代表整个扫描完成。',
        'MUSIC_LIBRARY_SUMMARY': '音乐库本轮变更汇总。',
        'MUSIC_FAVORITED': '用户收藏了一首曲目。',
        'MUSIC_PLAYLIST_TRACK_ADDED': '用户将曲目加入了歌单。',
        'DOCKER_CONTAINER_CREATE': 'Docker 引擎上报容器已创建。',
        'DOCKER_CONTAINER_START': 'Docker 引擎上报容器已开始运行。',
        'DOCKER_CONTAINER_STOP': 'Docker 引擎上报容器停止信号。',
        'DOCKER_CONTAINER_DIE': 'Docker 引擎上报容器进程已退出。',
        'DOCKER_CONTAINER_OOM': '容器因内存不足被系统终止（OOM）。',
        'DOCKER_CONTAINER_KILL': '容器收到 kill 信号。',
        'DOCKER_CONTAINER_PAUSE': '容器已暂停（cgroup 冻结）。',
        'DOCKER_CONTAINER_UNPAUSE': '容器已从暂停状态恢复。',
        'DOCKER_CONTAINER_RESTART': '容器因策略或手动触发重启。',
        'DOCKER_CONTAINER_DESTROY': '容器实例已从 Docker 中删除。',
    }
    
    def __init__(self, 
                 wechat_webhook_url: str = "",
                 dingtalk_webhook_url: str = "",
                 feishu_webhook_url: str = "",
                 bark_url: str = "",
                 bark_icon: str = "",
                 pushplus_params: str = "",
                 magic_push_params: str = "",
                 smtp_params: str = "",
                 wecom_app_params: str = "",
                 webhook_params: str = "",
                 meow_params: str = "",
                 title_prefix: str = "",
                 minimal_push_enabled: bool = False,
                 poll_batch_summary_enabled: bool = False,
                 message_templates: Optional[Dict[str, Any]] = None,
                 user_lookup_db_path: str = "",
                 activity_user_lookup_db_path: str = "",
                 logger_user_lookup_db_path: str = "",
                 dedup_window: int = 300,
                 pool_size: int = 10,
                 retries: int = 3,
                 timeout: int = 10,
                 feishu_payload_template: str = ""):
        """
        初始化通知器
        
        Args:
            wechat_webhook_url: 企业微信Webhook URL
            dingtalk_webhook_url: 钉钉Webhook URL
            feishu_webhook_url: 飞书Webhook URL
            feishu_payload_template: 所有飞书地址共用的 JSON 请求体模板，留空发送默认文本
            bark_url: Bark推送URL
            pushplus_params: PushPlus 参数（JSON 字符串，多个用 | 分隔）
            magic_push_params: 魔法推送（JSON 含 base_url、token、可选 title / use_inbound，多个用 | 分隔）
            smtp_params: SMTP 邮件配置（JSON：server、port、username、password、to，可选 from）
            wecom_app_params: 企业微信应用（JSON：corp_id、corp_secret、agent_id，可选 to_user/to_party/to_tag/api_base）
            webhook_params: 通用 Webhook（JSON：url，可选 method/content_type/headers/body）
            meow_params: MeoW（JSON：nickname，可选 url/api_base）
            dedup_window: 去重时间窗口（秒）
            pool_size: 连接池大小
            retries: 重试次数
            timeout: 超时时间
        """
        self.wechat_webhook_url = wechat_webhook_url
        self.dingtalk_webhook_url = dingtalk_webhook_url
        self.feishu_webhook_url = feishu_webhook_url
        self.feishu_template, self.feishu_template_error = parse_feishu_template(feishu_payload_template)
        self.bark_url = bark_url
        self.bark_icon = (bark_icon or "").strip()
        self.pushplus_params = pushplus_params or ""
        self.magic_push_params = magic_push_params or ""
        self.smtp_params = smtp_params or ""
        self.wecom_app_params = wecom_app_params or ""
        self.webhook_params = webhook_params or ""
        self.meow_params = meow_params or ""
        # MeoW 对同一 IP 一天内 3 次推送未注册昵称会封禁 IP；命中 404 后本实例内停发，保存配置重建后恢复
        self._meow_unregistered: set = set()
        if not isinstance(title_prefix, str):
            self.title_prefix = ""
        else:
            self.title_prefix = (title_prefix or "").strip()
        self.minimal_push_enabled = bool(minimal_push_enabled)
        self.poll_batch_summary_enabled = bool(poll_batch_summary_enabled)
        from utils.message_template import normalize_message_templates
        self.message_templates = normalize_message_templates(message_templates)
        self.user_lookup_db_path = (user_lookup_db_path or "").strip()
        self.activity_user_lookup_db_path = (activity_user_lookup_db_path or "").strip()
        self.logger_user_lookup_db_path = (logger_user_lookup_db_path or "").strip()
        self._user_db_cache = {}
        self._user_db_cache_loaded_at = 0.0
        self._nas_uid_name_cache = {}
        self._nas_uid_name_cache_loaded_at = 0.0
        self.dedup_window = dedup_window
        self.http_timeout = timeout
        
        # 连接池
        self.connection_pool = ConnectionPool(
            pool_size=pool_size,
            max_retries=retries,
            timeout=timeout
        )
        
        # 事件去重缓存
        self.sent_events = {}
        # 正在发送中的指纹：多线程同时处理同一事件时，只有抢到占位的那一个能发出去
        self._inflight: Dict[str, float] = {}
        self._dedup_lock = threading.RLock()
        
        # 磁盘事件合并缓存 - 使用时间窗口缓存多个磁盘事件
        self.disk_wakeup_cache = {}  # {time_window: [event_data_list]}
        self.disk_spindown_cache = {}  # {time_window: [event_data_list]}
        self.merge_window = 5  # 5秒合并窗口

        # 线程控制
        self._stop_flag = False
        self._cache_lock = threading.Lock()  # 保护磁盘事件缓存的线程锁

        # 发送健康状态
        self._health_lock = threading.Lock()
        self.last_attempt_time = None
        self.last_success_time = None
        self.consecutive_failures = 0
        self.first_failure_time = None
        self.total_failures_since_success = 0

        # 合并事件定时发送线程
        self._start_merge_timer()

        # 日志
        self.logger = logging.getLogger(__name__)

        platforms = []
        if self.wechat_webhook_url:
            platforms.append('企业微信')
        if self.dingtalk_webhook_url:
            platforms.append('钉钉')
        if self.feishu_webhook_url:
            platforms.append('飞书')
        if self.bark_url:
            platforms.append('Bark')
        if self.pushplus_params:
            platforms.append('PushPlus')
        if self.magic_push_params:
            platforms.append('魔法推送')
        if self.smtp_params:
            platforms.append('SMTP邮件')
        if self.wecom_app_params:
            platforms.append('企业微信应用')
        if self.webhook_params:
            platforms.append('通用Webhook')
        if self.meow_params:
            platforms.append('MeoW')

        self.logger.info(f"多平台通知器初始化完成，支持平台: {', '.join(platforms) if platforms else '无'}, 去重窗口: {dedup_window}秒")

    def _fallback_event_title(self, event_type: str) -> str:
        """未知事件类型的标题模板（与 EVENT_TITLES 中占位格式一致）。"""
        if self.title_prefix:
            return f"📋 {self.title_prefix}-系统事件: {event_type}"
        return f"📋 系统事件: {event_type}"

    def _with_title_prefix(self, title: str) -> str:
        """把标题中的默认「飞牛NAS」替换为配置前缀；前缀留空时去掉「飞牛NAS-」仅保留事件类型部分。"""
        if not isinstance(title, str):
            return str(title)
        if not self.title_prefix:
            t = title.replace("飞牛NAS-", "", 1)
            if "飞牛NAS" in t:
                t = t.replace("飞牛NAS", "")
            return t
        return title.replace("飞牛NAS", self.title_prefix)

    def _record_send_result(self, success: bool):
        """记录发送结果用于健康监控"""
        now = time.time()
        with self._health_lock:
            self.last_attempt_time = now
            if success:
                self.last_success_time = now
                self.consecutive_failures = 0
                self.first_failure_time = None
                self.total_failures_since_success = 0
            else:
                if self.first_failure_time is None:
                    self.first_failure_time = now
                self.consecutive_failures += 1
                self.total_failures_since_success += 1

    def get_delivery_health(self) -> Dict[str, Any]:
        """获取通知发送健康状态"""
        with self._health_lock:
            return {
                'last_attempt_time': self.last_attempt_time,
                'last_success_time': self.last_success_time,
                'consecutive_failures': self.consecutive_failures,
                'first_failure_time': self.first_failure_time,
                'total_failures_since_success': self.total_failures_since_success,
                'active_platforms': {
                    'wechat': bool(self.wechat_webhook_url),
                    'dingtalk': bool(self.dingtalk_webhook_url),
                    'feishu': bool(self.feishu_webhook_url),
                    'bark': bool(self.bark_url),
                    'pushplus': bool(self.pushplus_params),
                    'magic_push': bool(self.magic_push_params),
                    'smtp': bool(self.smtp_params),
                    'wecom_app': bool(self.wecom_app_params),
                    'webhook': bool(self.webhook_params),
                    'meow': bool(self.meow_params),
                }
            }
    
    def _start_merge_timer(self):
        """启动合并事件定时处理线程"""
        self.timer_thread = threading.Thread(target=self._merge_timer_worker, daemon=True)
        self.timer_thread.start()
    
    def _merge_timer_worker(self):
        """合并事件定时处理工作线程"""
        while not self._stop_flag:
            try:
                # 检查并处理过期的合并事件
                current_time = time.time()
                current_window = int(current_time / self.merge_window)

                # 网络请求可能跨越多个窗口；取出全部到期事件，避免仅处理上一窗口而丢弃旧事件。
                self.cleanup_cache()
                for event_type, window, events in self._take_disk_events(current_window):
                    try:
                        self._send_merged_disk_event(event_type, events, window)
                    except Exception:
                        self.logger.exception("磁盘合并事件处理失败: %s，窗口 %s", event_type, window)

                # 使用短间隔睡眠以便快速响应停止信号
                for _ in range(10):
                    if self._stop_flag:
                        break
                    time.sleep(0.5)
            except Exception as e:
                self.logger.error(f"合并定时器工作线程出错: {e}", exc_info=True)
                if self._stop_flag:
                    break
    
    def _send_merged_disk_event(
        self, event_type: str, event_list: List[Dict], time_window: int = 0
    ) -> Tuple[bool, List[Dict[str, Any]]]:
        """发送合并的磁盘事件。event_list 为磁盘信息列表，每项含 disk/model/serial 等字段。
        返回 (是否至少一渠道成功, 各渠道结果列表)，与 send_notification 一致供推送记录展示。"""
        if not event_list:
            return False, []

        # 创建合并事件数据
        merged_data = {
            'merged_disks': event_list,
            'count': len(event_list),
            'timestamp': display_now_str(),
        }

        ts = display_now_str()
        if self._minimal_push_effective():
            one_line = self._build_minimal_one_line(event_type, merged_data)
            message = MultiPlatformMessage(title=one_line, content="")
        else:
            title = self._with_title_prefix(
                self.EVENT_TITLES.get(event_type, self._fallback_event_title(event_type))
            )
            content = self._build_content(event_type, merged_data, ts, "")
            message = MultiPlatformMessage(title=title, content=content)

        results: List[bool] = []
        channel_results: List[Dict[str, Any]] = []
        if self.wechat_webhook_url:
            ok, cr = self._send_to_wechat(message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("合并事件-企业微信: %s", cr)
        if self.dingtalk_webhook_url:
            ok, cr = self._send_to_dingtalk(message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("合并事件-钉钉: %s", cr)
        if self.feishu_webhook_url:
            ok, cr = self._send_to_feishu(message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("合并事件-飞书: %s", cr)
        if self.bark_url:
            bark_message = self._build_bark_message(event_type, merged_data, ts, "")
            ok, cr = self._send_to_bark(bark_message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("合并事件-Bark: %s", cr)
        if self.pushplus_params:
            pushplus_message = self._build_bark_message(event_type, merged_data, ts, "")
            ok, cr = self._send_to_pushplus(pushplus_message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("合并事件-PushPlus: %s", cr)
        if self.magic_push_params:
            magic_message = self._build_bark_message(event_type, merged_data, ts, "")
            ok, cr = self._send_to_magic_push(magic_message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("合并事件-魔法推送: %s", cr)
        if self.smtp_params:
            ok, cr = self._send_to_smtp(message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("合并事件-SMTP邮件: %s", cr)
        self._send_to_extra_channels(message, results, channel_results)
        if results and any(results):
            self._record_send_result(True)
            self.logger.info(f"合并事件发送成功: {event_type}, 数量: {len(event_list)}")
            return True, channel_results
        self._record_send_result(False)
        self.logger.warning(f"合并事件发送失败: {event_type}, 数量: {len(event_list)}")
        return False, channel_results
    
    def send_notification(self, 
                         event_type: str,
                         event_data: Dict[str, Any],
                         raw_log: str,
                         timestamp: str):
        """
        发送通知
        
        Args:
            event_type: 事件类型
            event_data: 事件数据
            raw_log: 原始日志
            timestamp: 时间戳
            
        Returns:
            (success, channel_results): 是否发送成功；channel_results 为 [{"channel": "企业微信", "success": True}, ...]
        """
        # 特殊处理磁盘事件的合并
        if event_type in ['DiskWakeup', 'DiskSpindown']:
            merged_disks = event_data.get('merged_disks') if isinstance(event_data.get('merged_disks'), list) else None
            if merged_disks:
                success, crs = self._send_merged_disk_event(event_type, merged_disks, 0)
                return success, crs
            ok = self._handle_disk_event(event_type, event_data, raw_log, timestamp)
            return ok, []
        
        # 生成事件指纹（用于去重）。NAS 定时巡检为按计划主动上报，不走日志风暴去重。
        skip_dedup = event_type == "NAS_PATROL_REPORT"
        event_fingerprint = ""
        if not skip_dedup:
            event_fingerprint = self._generate_fingerprint(event_type, event_data)
            if not self._reserve_fingerprint(event_fingerprint):
                self.logger.debug(f"跳过重复事件: {event_type}")
                return False, [
                    {
                        "channel": "推送去重",
                        "success": False,
                        "response": None,
                        "error": None,
                        "skipped": "duplicate",
                    }
                ]

        # 构建消息
        message = self._build_message(event_type, event_data, timestamp, raw_log)
        
        results: List[bool] = []
        channel_results: List[Dict[str, Any]] = []
        
        if self.wechat_webhook_url:
            ok, cr = self._send_to_wechat(message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("企业微信通知发送结果: %s", cr)
        if self.dingtalk_webhook_url:
            ok, cr = self._send_to_dingtalk(message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("钉钉通知发送结果: %s", cr)
        if self.feishu_webhook_url:
            ok, cr = self._send_to_feishu(message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("飞书通知发送结果: %s", cr)
        if self.bark_url:
            bark_message = self._build_bark_message(event_type, event_data, timestamp, raw_log)
            ok, cr = self._send_to_bark(bark_message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("Bark通知发送结果: %s", cr)
        if self.pushplus_params:
            pushplus_message = self._build_bark_message(event_type, event_data, timestamp, raw_log)
            ok, cr = self._send_to_pushplus(pushplus_message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("PushPlus通知发送结果: %s", cr)
        if self.magic_push_params:
            magic_message = self._build_bark_message(event_type, event_data, timestamp, raw_log)
            ok, cr = self._send_to_magic_push(magic_message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("魔法推送通知发送结果: %s", cr)
        if self.smtp_params:
            ok, cr = self._send_to_smtp(message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("SMTP邮件通知发送结果: %s", cr)
        self._send_to_extra_channels(message, results, channel_results)
        
        if results and any(results):  # 至少一个平台发送成功
            if not skip_dedup:
                self._mark_fingerprint_sent(event_fingerprint)
            self._record_send_result(True)
            self.logger.info(f"通知发送成功: {event_type}")
            return True, channel_results
        else:
            # 全渠道失败：放开占位，让下一轮轮询能重试同一条事件
            if not skip_dedup:
                self._release_fingerprint(event_fingerprint)
            self._record_send_result(False)
            self.logger.warning(f"所有通知发送失败: {event_type}")
            return False, channel_results

    def build_history_summary(
        self,
        event_type: str,
        event_data: Dict[str, Any],
        raw_log: str,
        timestamp: str,
    ) -> str:
        """
        用于「推送记录」列表的摘要：尽量还原实际推送文案，但去掉表情/emoji，并压成单行。
        """
        try:
            msg = self._build_message(event_type, event_data, timestamp, raw_log)
            title = self._strip_emoji(msg.title or "")
            content = self._strip_emoji(msg.content or "")
            merged = (title + "\n" + content).strip()
            merged = re.sub(r"[ \t]+", " ", merged)
            merged = re.sub(r"\n{3,}", "\n\n", merged)
            # 表格里更易读：压成单行
            merged = merged.replace("\r\n", "\n").replace("\r", "\n")
            merged = " / ".join([p.strip() for p in merged.split("\n") if p.strip()])
            return merged[:500]
        except Exception:
            # 回退：至少保证有事件类型
            return str(event_type)[:200]

    def _strip_emoji(self, text: str) -> str:
        if not text:
            return ""
        return self._EMOJI_RE.sub("", text).strip()

    def _strip_body_emojis(self, text: str) -> str:
        """正文去掉符号/表情类字符（标题单独构建，不在此处理）。"""
        if not text:
            return ""
        out_lines = []
        for line in text.split("\n"):
            cleaned = self._EMOJI_RE.sub("", line)
            if cleaned.startswith("\t"):
                out_lines.append("\t" + cleaned[1:].lstrip())
            else:
                out_lines.append(cleaned.lstrip())
        return "\n".join(out_lines)
    
    def _handle_disk_event(self, event_type: str, event_data: Dict[str, Any], raw_log: str, timestamp: str) -> bool:
        """处理磁盘事件，将其添加到合并缓存中"""
        # 获取当前时间窗口
        current_time = time.time()
        current_window = int(current_time / self.merge_window)

        # 使用锁保护缓存访问，防止竞态条件
        with self._cache_lock:
            # 将事件数据添加到对应类型的缓存中
            if event_type == 'DiskWakeup':
                if current_window not in self.disk_wakeup_cache:
                    self.disk_wakeup_cache[current_window] = []
                self.disk_wakeup_cache[current_window].append(event_data.copy())  # 复制数据以避免后续修改影响
            elif event_type == 'DiskSpindown':
                if current_window not in self.disk_spindown_cache:
                    self.disk_spindown_cache[current_window] = []
                self.disk_spindown_cache[current_window].append(event_data.copy())

        # 返回True表示事件已加入合并队列
        self.logger.debug(f"磁盘事件已加入合并队列: {event_type} -> 窗口 {current_window}")
        return True
    
    def _iter_urls(self, raw: str):
        """将配置的URL拆分为列表，支持使用 '|' 分隔配置多个地址。"""
        if not raw:
            return []
        return [u.strip() for u in str(raw).split('|') if u.strip()]

    def _channel_result(self, channel_name: str, results: List[Dict[str, Any]]) -> Dict[str, Any]:
        """保留每个目标的结果，部分成功不会隐藏其余目标的失败。"""
        if not results:
            return {"channel": channel_name, "success": False, "response": None, "error": "未请求"}
        ok = next((r for r in results if r.get("success")), None)
        last = results[-1]
        failures = [f"#{i}: {r.get('error') or '请求失败'}" for i, r in enumerate(results, 1) if not r.get("success")]
        return {
            "channel": channel_name,
            "success": ok is not None,
            "response": (ok if ok is not None else last).get("response"),
            "error": "；".join(failures)[:1000] if failures else None,
            "success_count": len(results) - len(failures),
            "fail_count": len(failures),
            "results": results,
        }

    @staticmethod
    def _check_business_result(result: Dict[str, Any], success_code: int, *fields: str) -> Dict[str, Any]:
        """已知平台需验证业务码；HTTP 成功仅表示请求到达服务器。"""
        if not result.get("success"):
            return result
        body = result.get("response")
        body = body if isinstance(body, dict) else {}
        field = next((key for key in fields if key in body), None)
        if field and str(body[field]).strip() == str(success_code):
            return result
        error = (body.get("msg") or body.get("message") or body.get("StatusMessage")
                 or body.get("errmsg") or (f"{field}={body[field]}" if field else "平台未返回有效业务状态码"))
        return {**result, "success": False, "error": str(error)}

    def _send_to_wechat(self, message: MultiPlatformMessage) -> tuple:
        """发送到企业微信。返回 (是否有任一成功, 渠道结果 dict)。

        企业微信群机器人文本消息上限约 2048 字节，超长会被整条拒绝；批量汇总可能远超此值，
        这里统一按 WECOM_TEXT_MAX_BYTES 截断，保证消息能送达（正文细节见其它渠道/推送历史）。
        """
        payload = message.to_wechat_format()
        text = payload.get("text")
        if isinstance(text, dict):
            text["content"] = _truncate_utf8(str(text.get("content") or ""), WECOM_TEXT_MAX_BYTES)
        urls = self._iter_urls(self.wechat_webhook_url)
        results = [self.connection_pool.post(url, payload) for url in urls]
        any_ok = any(r.get("success") for r in results)
        return any_ok, self._channel_result("企业微信", results)

    @staticmethod
    def _safe_json(response) -> dict:
        """把响应解析成 dict；拿不到就返回空 dict（不能让异常冒到调用方）。"""
        try:
            if not getattr(response, "content", None):
                return {}
            data = response.json()
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def has_image_channels(self) -> bool:
        """是否配置了任一支持巡检配图的渠道（企微机器人 / 企微应用 / SMTP）。"""
        return bool(self.wechat_webhook_url or self.wecom_app_params or self.smtp_params)

    def send_patrol_images(self, png: bytes, *, caption: str = "") -> Tuple[bool, List[Dict[str, Any]]]:
        """向所有已配置的配图渠道推送 PNG；任一成功即视为成功。"""
        if not png:
            return False, [self._channel_result("巡检配图", [{"success": False, "error": "空图片"}])]
        channel_results: List[Dict[str, Any]] = []
        any_ok = False
        if self.wechat_webhook_url:
            ok, cr = self._send_wechat_image(png, caption=caption)
            channel_results.append(cr)
            any_ok = any_ok or ok
        if self.wecom_app_params:
            ok, cr = self._send_wecom_app_image(png, caption=caption)
            channel_results.append(cr)
            any_ok = any_ok or ok
        if self.smtp_params:
            ok, cr = self._send_smtp_image(png, caption=caption)
            channel_results.append(cr)
            any_ok = any_ok or ok
        if not channel_results:
            return False, [self._channel_result("巡检配图", [{"success": False, "error": "未配置配图渠道"}])]
        return any_ok, channel_results

    def _send_wechat_image(self, png: bytes, *, caption: str = "") -> tuple:
        """把 PNG 作为图片消息发到企业微信群机器人。

        群机器人官方接口是 base64 + md5，不是应用 API 的 upload_media。
        返回 (是否成功, 渠道结果 dict)；任何失败都返回 False，调用方据此退回纯文字。
        """
        import base64
        import hashlib

        urls = self._iter_urls(self.wechat_webhook_url)
        if not urls:
            return False, self._channel_result("企业微信图片", [{"success": False, "error": "未配置企业微信"}])
        if not png:
            return False, self._channel_result("企业微信图片", [{"success": False, "error": "空图片"}])

        payload = {
            "msgtype": "image",
            "image": {
                "base64": base64.b64encode(png).decode("ascii"),
                "md5": hashlib.md5(png).hexdigest(),
            },
        }
        results = []
        for url in urls:
            try:
                # 与文字推送共用连接池，避免单独 requests 误走失效的系统代理
                result = self.connection_pool.post(url, payload)
                body = result.get("response") if isinstance(result, dict) else None
                if not isinstance(body, dict):
                    body = {}
                if result.get("success"):
                    results.append({"success": True, "response": {"errcode": 0}})
                else:
                    err = (
                        result.get("error")
                        or body.get("errmsg")
                        or f"errcode={body.get('errcode', '?')}"
                    )
                    results.append({"success": False, "error": str(err)[:200], "response": body or None})
            except Exception as e:
                results.append({"success": False, "error": str(e)[:200]})
        ok_count = sum(1 for r in results if r.get("success"))
        any_ok = ok_count > 0
        errors = [str(r.get("error")) for r in results if r.get("error")]
        if not any_ok and errors:
            self.logger.warning("企业微信图片发送失败: %s", "; ".join(errors)[:300])
        detail = {
            "channel": "企业微信图片",
            "success": any_ok,
            "response": None,
            "error": None if any_ok else ("; ".join(errors)[:200] or None),
            "success_count": ok_count,
            "fail_count": len(results) - ok_count,
            "results": results,
        }
        return any_ok, detail

    def _send_to_dingtalk(self, message: MultiPlatformMessage) -> tuple:
        """发送到钉钉。返回 (是否有任一成功, 渠道结果 dict)。"""
        payload = message.to_dingtalk_format()
        urls = self._iter_urls(self.dingtalk_webhook_url)
        results = [self.connection_pool.post(url, payload) for url in urls]
        any_ok = any(r.get("success") for r in results)
        return any_ok, self._channel_result("钉钉", results)

    def _send_to_feishu(self, message: MultiPlatformMessage) -> tuple:
        """发送到飞书。返回 (是否有任一成功, 渠道结果 dict)。"""
        if self.feishu_template_error:
            return False, self._channel_result("飞书", [{"success": False, "error": self.feishu_template_error}])
        payload = (message.to_feishu_format() if self.feishu_template is None
                   else render_feishu_template(self.feishu_template, message.webhook_values()))
        urls = self._iter_urls(self.feishu_webhook_url)
        results = [self._check_business_result(self.connection_pool.post(url, payload), 0, "code", "StatusCode") for url in urls]
        any_ok = any(r.get("success") for r in results)
        return any_ok, self._channel_result("飞书", results)

    def _bark_key_from_url(self, raw_url: str) -> str:
        """从 Bark URL 中提取 key（路径最后一段）。"""
        return raw_url.rstrip('/').rsplit('/', 1)[-1] if '/' in raw_url else raw_url

    def _bark_base_url(self, raw_url: str) -> str:
        """从 Bark URL 中提取 base URL（scheme + host）。"""
        parts = urllib.parse.urlsplit(raw_url)
        return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else "https://api.day.app"

    def _send_to_bark(self, message: MultiPlatformMessage) -> tuple:
        """发送到Bark（POST JSON，避免 URL 编码问题）。"""
        urls = self._iter_urls(self.bark_url)
        if not urls:
            return False, {"channel": "Bark", "success": False, "response": None, "error": "未配置"}
        results = []
        for raw_url in urls:
            push_url = f"{self._bark_base_url(raw_url)}/push"
            payload = {
                "device_key": self._bark_key_from_url(raw_url),
                "title": message.title,
                "body": message.content,
            }
            if self.bark_icon:
                payload["icon"] = self.bark_icon
            results.append(self._check_business_result(self.connection_pool.post(push_url, payload), 200, "code"))
        any_ok = any(r.get("success") for r in results)
        return any_ok, self._channel_result("Bark", results)

    def _send_to_pushplus(self, message: MultiPlatformMessage) -> tuple:
        """发送到 PushPlus。返回 (是否有任一成功, 渠道结果 dict)。"""
        param_list = self._iter_urls(self.pushplus_params)
        if not param_list:
            return False, {"channel": "PushPlus", "success": False, "response": None, "error": "未配置"}
        results = []
        for param_str in param_list:
            try:
                payload = json.loads(param_str)
                if not isinstance(payload, dict) or 'token' not in payload:
                    results.append({"success": False, "response": None, "error": "参数须包含 token"})
                    continue
                user_title = (payload.get('title') or '').strip()
                if user_title == '{title}':
                    final_title = message.title
                    final_content = message.content
                else:
                    final_title = user_title or message.title
                    final_content = message.merged_plain_text(blank_line_between=True)
                payload['title'] = final_title
                payload['content'] = final_content
                results.append(self._check_business_result(self.connection_pool.post(PUSHPLUS_URL, payload), 200, "code"))
            except json.JSONDecodeError:
                results.append({"success": False, "response": None, "error": "参数 JSON 解析失败"})
            except Exception as e:
                results.append({"success": False, "response": None, "error": str(e)[:80]})
        any_ok = any(r.get("success") for r in results)
        return any_ok, self._channel_result("PushPlus", results)

    @staticmethod
    def _magic_push_endpoint(base: str, token: str, use_inbound: bool) -> str:
        """方式一：token 放路径。未勾选入站走 /api/push，勾选后走 /api/inbound。"""
        token_q = urllib.parse.quote(token, safe="")
        path = "inbound" if use_inbound else "push"
        return f"{base}/api/{path}/{token_q}"

    def _send_to_magic_push(self, message: MultiPlatformMessage) -> tuple:
        """魔法推送：POST {base}/api/push/{token} 或 /api/inbound/{token}。

        使用官方「方式一」（token 在路径）而非 Bearer 头：飞牛反代域名下，
        容器经公网回环访问时 Authorization 常被拦成 403；路径令牌与可用 curl 更一致。
        """
        param_list = self._iter_urls(self.magic_push_params)
        if not param_list:
            return False, {"channel": "魔法推送", "success": False, "response": None, "error": "未配置"}
        results = []
        for param_str in param_list:
            try:
                cfg = json.loads(param_str)
                if not isinstance(cfg, dict):
                    results.append({"success": False, "response": None, "error": "参数须为 JSON 对象"})
                    continue
                base = (cfg.get("base_url") or "").strip().rstrip("/")
                token = (cfg.get("token") or "").strip()
                if not base or not token:
                    results.append({"success": False, "response": None, "error": "缺少 base_url 或 token"})
                    continue
                if not base.startswith("http"):
                    results.append({"success": False, "response": None, "error": "base_url 须为 http(s) 地址"})
                    continue
                custom_title = (cfg.get("title") or "").strip()
                if custom_title:
                    # 用户显式填写标题时：同样应用事件标题前缀（与事件标题一致的体验）
                    # 若用户已包含前缀则不重复追加。
                    api_title = custom_title.replace("飞牛NAS", self.title_prefix or "飞牛NAS")
                    if self.title_prefix and self.title_prefix not in api_title:
                        api_title = f"{self.title_prefix}-{api_title}"
                else:
                    api_title = message.title or ""
                api_content = (message.content or "").strip()
                if not api_content and message.title:
                    api_content = (message.title or "").strip()
                # content 为必填；type 默认 text（与官方文档一致）
                if not api_content:
                    results.append({"success": False, "response": None, "error": "消息内容为空"})
                    continue
                payload = {
                    "title": (api_title or "")[:200],
                    "content": api_content[:5000],
                    "type": "text",
                }
                use_inbound = as_bool(cfg.get("use_inbound"), False)
                # 方式一：token 在路径（避免反代剥离/拒绝 Authorization）
                url = self._magic_push_endpoint(base, token, use_inbound)
                hdrs = {
                    # 与可用 curl 对齐；覆盖 session 默认的 charset / FN-Log-Monitor UA
                    "Content-Type": "application/json",
                    "Accept": "*/*",
                    "User-Agent": "curl/8.7.1",
                }
                result = self.connection_pool.post(url, payload, headers=hdrs)
                # 文档：HTTP 200 且 success=true 为成功；部分环境可能 200 但业务失败
                if result.get("success"):
                    body = result.get("response")
                    if isinstance(body, dict) and body.get("success") is False:
                        msg = str(body.get("message") or "推送失败")[:120]
                        result = {
                            "success": False,
                            "response": body,
                            "error": msg,
                        }
                elif "403" in str(result.get("error") or ""):
                    # 公网反代域名从 NAS 容器回环常见；建议改局域网 IP:端口
                    err = str(result.get("error") or "HTTP 403")
                    result = {
                        **result,
                        "error": (
                            f"{err}（若基础 URL 为反代域名，请改为魔法推送局域网地址"
                            f"如 http://192.168.x.x:818）"
                        ),
                    }
                results.append(result)
            except json.JSONDecodeError:
                results.append({"success": False, "response": None, "error": "参数 JSON 解析失败"})
            except Exception as e:
                results.append({"success": False, "response": None, "error": str(e)[:80]})
        any_ok = any(r.get("success") for r in results)
        return any_ok, self._channel_result("魔法推送", results)

    def _smtp_deliver_one(
        self,
        cfg: Dict[str, Any],
        *,
        subject: str,
        body: str,
        png: Optional[bytes] = None,
        png_filename: str = "patrol.png",
    ) -> Dict[str, Any]:
        """按一条 SMTP JSON 配置投递邮件；可选附带 PNG。返回单条 result dict。"""
        server = (cfg.get("server") or "").strip()
        username = (cfg.get("username") or "").strip()
        password = cfg.get("password") or ""
        to_raw = (cfg.get("to") or "").strip()
        from_addr = (cfg.get("from") or username).strip()
        if not server or not username or not password or not to_raw:
            return {"success": False, "response": None, "error": "缺少 server/username/password/to"}

        recipients = [x.strip() for x in to_raw.split(",") if x.strip()]
        if not recipients:
            return {"success": False, "response": None, "error": "收件人不能为空"}

        try:
            port = int(cfg.get("port", 465))
        except (TypeError, ValueError):
            return {"success": False, "response": None, "error": "端口必须是整数"}

        em = EmailMessage()
        em["Subject"] = (subject or "").strip() or "系统通知"
        if from_addr and "@" not in from_addr:
            # 用户填写昵称时，按 RFC 组装为“昵称 <登录邮箱>”。
            em["From"] = formataddr((str(Header(from_addr, "utf-8")), username))
        else:
            em["From"] = from_addr or username
        em["To"] = ", ".join(recipients)
        text = (body or "").strip() or "系统通知"
        em.set_content(text)
        if png:
            em.add_attachment(
                png,
                maintype="image",
                subtype="png",
                filename=png_filename or "patrol.png",
            )

        # 按端口自动判定加密方式：465 用 SMTP_SSL，其它端口走 STARTTLS。
        if port == 465:
            with smtplib.SMTP_SSL(server, port, timeout=15, context=ssl.create_default_context()) as client:
                client.login(username, password)
                # 兼容多数服务商限制：信封发件人必须是登录账号。
                client.send_message(em, from_addr=username, to_addrs=recipients)
        else:
            with smtplib.SMTP(server, port, timeout=15) as client:
                client.ehlo()
                client.starttls(context=ssl.create_default_context())
                client.ehlo()
                client.login(username, password)
                # 兼容多数服务商限制：信封发件人必须是登录账号。
                client.send_message(em, from_addr=username, to_addrs=recipients)

        return {
            "success": True,
            "response": {
                "to": recipients,
                "port": port,
                "secure_mode": ("ssl" if port == 465 else "starttls"),
                "has_image": bool(png),
            },
            "error": None,
        }

    def _send_to_smtp(self, message: MultiPlatformMessage) -> tuple:
        """发送到 SMTP 邮件。返回 (是否有任一成功, 渠道结果 dict)。"""
        param_list = self._iter_urls(self.smtp_params)
        if not param_list:
            return False, {"channel": "SMTP邮件", "success": False, "response": None, "error": "未配置"}
        results = []
        subject = (message.title or "").strip() or "系统通知"
        body = (message.content or "").strip()
        if not body and message.title:
            body = (message.title or "").strip()
        for param_str in param_list:
            try:
                cfg = json.loads(param_str)
                if not isinstance(cfg, dict):
                    results.append({"success": False, "response": None, "error": "参数须为 JSON 对象"})
                    continue
                results.append(self._smtp_deliver_one(cfg, subject=subject, body=body or "系统通知"))
            except json.JSONDecodeError:
                results.append({"success": False, "response": None, "error": "参数 JSON 解析失败"})
            except Exception as e:
                results.append({"success": False, "response": None, "error": str(e)[:120]})
        any_ok = any(r.get("success") for r in results)
        return any_ok, self._channel_result("SMTP邮件", results)

    def _send_smtp_image(self, png: bytes, *, caption: str = "") -> tuple:
        """把 PNG 作为邮件附件发出。返回 (是否有任一成功, 渠道结果 dict)。"""
        param_list = self._iter_urls(self.smtp_params)
        if not param_list:
            return False, {"channel": "SMTP邮件图片", "success": False, "response": None, "error": "未配置"}
        if not png:
            return False, self._channel_result("SMTP邮件图片", [{"success": False, "error": "空图片"}])
        prefix = (self.title_prefix or "").strip() or "飞牛NAS"
        subject = (caption or "").strip() or f"{prefix} 巡检健康面板"
        body = "巡检健康面板见附件。"
        results = []
        for param_str in param_list:
            try:
                cfg = json.loads(param_str)
                if not isinstance(cfg, dict):
                    results.append({"success": False, "response": None, "error": "参数须为 JSON 对象"})
                    continue
                results.append(
                    self._smtp_deliver_one(
                        cfg,
                        subject=subject,
                        body=body,
                        png=png,
                        png_filename="patrol.png",
                    )
                )
            except json.JSONDecodeError:
                results.append({"success": False, "response": None, "error": "参数 JSON 解析失败"})
            except Exception as e:
                results.append({"success": False, "response": None, "error": str(e)[:120]})
        any_ok = any(r.get("success") for r in results)
        if not any_ok:
            errors = [str(r.get("error")) for r in results if r.get("error")]
            if errors:
                self.logger.warning("SMTP 图片邮件发送失败: %s", "; ".join(errors)[:300])
        return any_ok, self._channel_result("SMTP邮件图片", results)

    def _send_to_extra_channels(
        self,
        message: MultiPlatformMessage,
        results: List[bool],
        channel_results: List[Dict[str, Any]],
    ) -> None:
        """企业微信应用、通用 Webhook、MeoW。"""
        if self.wecom_app_params:
            ok, cr = self._send_to_wecom_app(message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("企业微信应用发送结果: %s", cr)
        if self.webhook_params:
            ok, cr = self._send_to_webhook(message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("通用Webhook发送结果: %s", cr)
        if self.meow_params:
            ok, cr = self._send_to_meow(message)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("MeoW发送结果: %s", cr)

    def _wecom_access_token(self, f: Dict[str, Any], force_refresh: bool = False) -> Tuple[str, Dict[str, Any]]:
        """获取并缓存企业微信应用 access_token；失败返回 ("", 请求结果)。"""
        key = (f["api_base"], f["corp_id"], hashlib.sha256(f["corp_secret"].encode()).hexdigest())
        now = time.time()
        with _WECOM_TOKEN_LOCK:
            cached = _WECOM_TOKEN_CACHE.get(key)
            if cached and not force_refresh and cached[1] > now:
                return cached[0], {"success": True}
        r = self.connection_pool.request(
            "GET",
            f"{f['api_base']}/cgi-bin/gettoken",
            params={"corpid": f["corp_id"], "corpsecret": f["corp_secret"]},
        )
        body = r.get("response") if isinstance(r.get("response"), dict) else {}
        token = str(body.get("access_token") or "") if r.get("success") else ""
        if not token:
            if r.get("success"):
                r = {"success": False, "response": body, "error": "未返回 access_token"}
            return "", r
        expires = int(body.get("expires_in") or 7200)
        with _WECOM_TOKEN_LOCK:
            _WECOM_TOKEN_CACHE[key] = (token, now + max(60, expires - 300))
        return token, r

    def _send_to_wecom_app(self, message: MultiPlatformMessage) -> tuple:
        """企业微信自建应用消息：gettoken → message/send（文本消息）。"""
        param_list = self._iter_urls(self.wecom_app_params)
        if not param_list:
            return False, {"channel": "企业微信应用", "success": False, "response": None, "error": "未配置"}
        content = _truncate_utf8(message.merged_plain_text(), WECOM_TEXT_MAX_BYTES)
        results = []
        for param_str in param_list:
            obj, err = parse_json_object(param_str, "企业微信应用")
            if err or obj is None:
                results.append({"success": False, "response": None, "error": err})
                continue
            err = validate_wecom_app(obj)
            if err:
                results.append({"success": False, "response": None, "error": err})
                continue
            f = wecom_app_fields(obj)
            payload = {
                "touser": f["to_user"],
                "toparty": f["to_party"],
                "totag": f["to_tag"],
                "msgtype": "text",
                "agentid": int(f["agent_id"]),
                "text": {"content": content},
            }
            result: Dict[str, Any] = {}
            for attempt in range(2):
                token, tr = self._wecom_access_token(f, force_refresh=attempt > 0)
                if not token:
                    result = tr
                    break
                result = self.connection_pool.post(
                    f"{f['api_base']}/cgi-bin/message/send?access_token={urllib.parse.quote(token, safe='')}",
                    payload,
                )
                body = result.get("response") if isinstance(result.get("response"), dict) else {}
                # token 失效时消息未投递，刷新后重发一次不会重复
                if result.get("success") or body.get("errcode") not in WECOM_TOKEN_INVALID_CODES:
                    break
            body = result.get("response") if isinstance(result.get("response"), dict) else {}
            if not result.get("success") and body.get("errcode") == 60020:
                result = {
                    **result,
                    "error": f"{result.get('error')}（需在企业微信后台为该应用配置「企业可信IP」，"
                    "或在 API 地址中填写可信代理）",
                }
            results.append(result)
        any_ok = any(r.get("success") for r in results)
        return any_ok, self._channel_result("企业微信应用", results)

    def _wecom_upload_image(self, f: Dict[str, Any], png: bytes) -> Tuple[str, Dict[str, Any]]:
        """上传临时素材，返回 (media_id, 请求结果)；失败时 media_id 为空。"""
        result: Dict[str, Any] = {}
        for attempt in range(2):
            token, tr = self._wecom_access_token(f, force_refresh=attempt > 0)
            if not token:
                return "", tr
            result = self.connection_pool.post_multipart(
                f"{f['api_base']}/cgi-bin/media/upload",
                files={"media": ("patrol.png", png, "image/png")},
                params={"access_token": token, "type": "image"},
            )
            body = result.get("response") if isinstance(result.get("response"), dict) else {}
            if result.get("success") or body.get("errcode") not in WECOM_TOKEN_INVALID_CODES:
                break
        body = result.get("response") if isinstance(result.get("response"), dict) else {}
        media_id = str(body.get("media_id") or "") if result.get("success") else ""
        if result.get("success") and not media_id:
            result = {"success": False, "response": body, "error": "上传成功但未返回 media_id"}
        return media_id, result

    def _send_wecom_app_image(self, png: bytes, *, caption: str = "") -> tuple:
        """企业微信应用：upload 临时图片 → message/send（msgtype=image）。"""
        param_list = self._iter_urls(self.wecom_app_params)
        if not param_list:
            return False, {"channel": "企业微信应用图片", "success": False, "response": None, "error": "未配置"}
        if not png:
            return False, self._channel_result("企业微信应用图片", [{"success": False, "error": "空图片"}])
        results = []
        for param_str in param_list:
            obj, err = parse_json_object(param_str, "企业微信应用")
            if err or obj is None:
                results.append({"success": False, "response": None, "error": err})
                continue
            err = validate_wecom_app(obj)
            if err:
                results.append({"success": False, "response": None, "error": err})
                continue
            f = wecom_app_fields(obj)
            media_id, upload_result = self._wecom_upload_image(f, png)
            if not media_id:
                body = upload_result.get("response") if isinstance(upload_result.get("response"), dict) else {}
                if not upload_result.get("success") and body.get("errcode") == 60020:
                    upload_result = {
                        **upload_result,
                        "error": f"{upload_result.get('error')}（需在企业微信后台为该应用配置「企业可信IP」，"
                        "或在 API 地址中填写可信代理）",
                    }
                results.append(upload_result)
                continue
            payload = {
                "touser": f["to_user"],
                "toparty": f["to_party"],
                "totag": f["to_tag"],
                "msgtype": "image",
                "agentid": int(f["agent_id"]),
                "image": {"media_id": media_id},
            }
            result: Dict[str, Any] = {}
            for attempt in range(2):
                token, tr = self._wecom_access_token(f, force_refresh=attempt > 0)
                if not token:
                    result = tr
                    break
                result = self.connection_pool.post(
                    f"{f['api_base']}/cgi-bin/message/send?access_token={urllib.parse.quote(token, safe='')}",
                    payload,
                )
                body = result.get("response") if isinstance(result.get("response"), dict) else {}
                if result.get("success") or body.get("errcode") not in WECOM_TOKEN_INVALID_CODES:
                    break
            body = result.get("response") if isinstance(result.get("response"), dict) else {}
            if not result.get("success") and body.get("errcode") == 60020:
                result = {
                    **result,
                    "error": f"{result.get('error')}（需在企业微信后台为该应用配置「企业可信IP」，"
                    "或在 API 地址中填写可信代理）",
                }
            results.append(result)
        any_ok = any(r.get("success") for r in results)
        if not any_ok:
            errors = [str(r.get("error")) for r in results if r.get("error")]
            if errors:
                self.logger.warning("企业微信应用图片发送失败: %s", "; ".join(errors)[:300])
        return any_ok, self._channel_result("企业微信应用图片", results)

    def _send_to_webhook(self, message: MultiPlatformMessage) -> tuple:
        """通用 Webhook：按用户配置的方法、请求头、请求体模板发送。"""
        param_list = self._iter_urls(self.webhook_params)
        if not param_list:
            return False, {"channel": "通用Webhook", "success": False, "response": None, "error": "未配置"}
        values = message.webhook_values()
        results = []
        for param_str in param_list:
            obj, err = parse_json_object(param_str, "通用 Webhook")
            if err or obj is None:
                results.append({"success": False, "response": None, "error": err})
                continue
            err = validate_webhook(obj)
            if err:
                results.append({"success": False, "response": None, "error": err})
                continue
            req, err = render_webhook_request(obj, values)
            if err or req is None:
                results.append({"success": False, "response": None, "error": err})
                continue
            results.append(
                self.connection_pool.request(
                    req["method"], req["url"], body=req["body"], headers=req["headers"], check_errcode=False
                )
            )
        any_ok = any(r.get("success") for r in results)
        return any_ok, self._channel_result("通用Webhook", results)

    def _send_to_meow(self, message: MultiPlatformMessage) -> tuple:
        """MeoW：POST {api_base}/{昵称}，JSON 携带 title / msg；业务结果看返回体 status。"""
        param_list = self._iter_urls(self.meow_params)
        if not param_list:
            return False, {"channel": "MeoW", "success": False, "response": None, "error": "未配置"}
        # 极简推送时 content 为空、整行在 title；MeoW 的 msg 必填，若 title/msg 都用同一行会重复显示
        title = (message.title or "").strip() or "MeoW"
        content = (message.content or "").strip()
        if content:
            msg = content
        else:
            msg = title
            title = (self.title_prefix or "").strip() or "MeoW"
        results = []
        for param_str in param_list:
            obj, err = parse_json_object(param_str, "MeoW")
            if err or obj is None:
                results.append({"success": False, "response": None, "error": err})
                continue
            err = validate_meow(obj)
            if err:
                results.append({"success": False, "response": None, "error": err})
                continue
            f = meow_fields(obj)
            key = (f["api_base"], f["nickname"])
            if key in self._meow_unregistered:
                results.append({
                    "success": False,
                    "response": None,
                    "error": f"昵称「{f['nickname']}」未注册，已暂停推送以免 IP 被封禁；请修改昵称并保存配置",
                })
                continue
            payload: Dict[str, Any] = {"title": title, "msg": msg}
            if f["url"]:
                payload["url"] = f["url"]
            result = self.connection_pool.post(
                f"{f['api_base']}/{urllib.parse.quote(f['nickname'], safe='')}", payload
            )
            body = result.get("response") if isinstance(result.get("response"), dict) else {}
            status = body.get("status")
            if result.get("success") and status is not None and str(status) != "200":
                if str(status) == "404":
                    self._meow_unregistered.add(key)
                hint = MEOW_STATUS_HINTS.get(str(status), "")
                detail = body.get("message") or body.get("msg") or f"status={status}"
                result = {**result, "success": False, "error": f"{detail}{'（' + hint + '）' if hint else ''}"}
            results.append(result)
        any_ok = any(r.get("success") for r in results)
        return any_ok, self._channel_result("MeoW", results)
    
    def _source_fingerprint_key(self, event_type: str, event_data: Dict[str, Any]) -> str:
        """源记录级指纹：同一源记录只推一次，不合并不同数据库行。"""
        for key in ("_source_key", "_source_cursor", "_source_row_id"):
            value = event_data.get(key)
            if value not in (None, ""):
                source = str(event_data.get("_source") or "db").strip() or "db"
                return f"{source}:{event_type}:{value}"
        return ""

    def _generate_fingerprint(self, event_type: str, event_data: Dict[str, Any]) -> str:
        """生成事件指纹（用于去重）"""
        source_key = self._source_fingerprint_key(event_type, event_data)
        if source_key:
            return hashlib.md5(source_key.encode()).hexdigest()

        # 根据不同事件类型生成不同的指纹
        
        if event_type == 'FoundDisk':
            # 硬盘发现：按设备名和时间（小时）去重
            name = event_data.get('name', 'unknown')
            hour_window = int(time.time() / 3600)
            key = f"disk_{name}_{hour_window}"
        
        elif event_type == 'APP_CRASH':
            # 应用崩溃：按应用名和时间（5分钟）去重
            data = event_data.get('data', {})
            app_name = data.get('DISPLAY_NAME', data.get('APP_NAME', 'unknown'))
            minute_window = int(time.time() / 300)  # 5分钟窗口
            key = f"crash_{app_name}_{minute_window}"
        
        elif event_type == 'APP_UPDATE_FAILED':
            # 应用更新失败：按应用名和时间（5分钟）去重
            data = event_data.get('data', {})
            app_name = data.get('DISPLAY_NAME', data.get('APP_NAME', 'unknown'))
            minute_window = int(time.time() / 300)  # 5分钟窗口
            key = f"update_failed_{app_name}_{minute_window}"
        elif event_type in ['APP_START_FAILED_LOCAL_APP_RUN_EXCEPTION', 'APP_AUTO_START_FAILED_DOCKER_NOT_AVAILABLE']:
            data = event_data.get('data', {})
            app_name = data.get('DISPLAY_NAME', data.get('APP_NAME', 'unknown'))
            minute_window = int(time.time() / 300)
            key = f"{event_type}_{app_name}_{minute_window}"
        elif event_type in ['APP_STARTED', 'APP_STOPPED', 'APP_UPDATED', 'APP_INSTALLED', 'APP_AUTO_STARTED', 'APP_UNINSTALLED']:
            data = event_data.get('data', {})
            app_name = data.get('DISPLAY_NAME', data.get('APP_NAME', 'unknown'))
            minute_window = int(time.time() / 300)
            key = f"{event_type}_{app_name}_{minute_window}"
        elif event_type in [
            'CPU_USAGE_ALARM', 'CPU_USAGE_RESTORED',
            'MEMORY_USAGE_ALARM', 'MEMORY_USAGE_RESTORED',
            'CPU_TEMPERATURE_ALARM',
        ]:
            minute_window = int(time.time() / 300)
            key = f"{event_type}_{minute_window}"
        
        elif event_type == 'UPS_ONBATT_LOWBATT':
            # UPS切换到电池供电：按时间（5分钟）去重
            minute_window = int(time.time() / 300)  # 5分钟窗口
            key = f"ups_battery_{minute_window}"
        
        elif event_type == 'UPS_ONLINE':
            # UPS切换到市电供电：按时间（5分钟）去重
            minute_window = int(time.time() / 300)  # 5分钟窗口
            key = f"ups_online_{minute_window}"
        elif event_type in ['UPS_ENABLE', 'UPS_DISABLE']:
            minute_window = int(time.time() / 300)
            key = f"{event_type}_{minute_window}"
        elif event_type in ['SSH_INVALID_USER', 'SSH_AUTH_FAILED', 'SSH_LOGIN_SUCCESS', 'SSH_DISCONNECTED']:
            # SSH事件：按用户/IP和时间（分钟）去重
            user = event_data.get('user', 'unknown')
            ip = event_data.get('IP', 'unknown')
            minute_window = int(time.time() / 60)
            key = f"{event_type}_{user}_{ip}_{minute_window}"
        elif event_type == 'DISK_IO_ERR':
            dev, _, _, _ = normalize_disk_io_payload(event_data)
            dev_key = dev or "unknown"
            minute_window = int(time.time() / 60)
            key = f"disk_io_err_{dev_key}_{minute_window}"
        elif event_type == 'STORAGE_DEGRADED':
            vol = event_data.get('volume', event_data.get('VOL'))
            vol_key = str(vol).strip() if vol not in (None, '') else 'unknown'
            minute_window = int(time.time() / 60)
            key = f"storage_degraded_{vol_key}_{minute_window}"
        elif event_type in DOCKER_CONTAINER_EVENT_TYPES:
            cid = str(event_data.get("container_id_full") or event_data.get("container_id") or "unknown")
            nano_raw = event_data.get("engine_time_nano") or 0
            try:
                nano = int(nano_raw)
            except (TypeError, ValueError):
                nano = 0
            if nano > 0:
                key = f"{event_type}_{cid}_{nano}"
            else:
                minute_window = int(time.time() / 60)
                key = f"{event_type}_{cid}_{minute_window}"
        elif event_type in ("TRIM_RESOURCE_ADDED", "TRIM_SCRAPE_SUCCESS", "MEDIA_USER_CREATED"):
            gid = str(event_data.get("guid") or "").strip()
            if gid:
                key = f"{event_type}_{gid}"
            else:
                path = str(event_data.get("path") or "")
                title = str(event_data.get("title") or "")
                msg = str(event_data.get("message") or "")
                digest = hashlib.md5(
                    f"{path}|{title}|{msg}".encode("utf-8", errors="ignore")
                ).hexdigest()[:20]
                key = f"{event_type}_{digest}"
        elif event_type in (
            "MUSIC_FAVORITED",
            "MUSIC_PLAYLIST_TRACK_ADDED",
        ):
            if event_type == "MUSIC_FAVORITED":
                key = (
                    f"{event_type}_"
                    f"{int(event_data.get('favorite_id') or 0) or event_data.get('track_id') or 'na'}"
                )
            else:
                key = (
                    f"{event_type}_"
                    f"{int(event_data.get('playlist_track_id') or 0) or event_data.get('track_id') or 'na'}_"
                    f"{event_data.get('playlist_id') or ''}"
                )
        elif event_type in (
            "PHOTO_SHARE_CREATED",
            "PHOTO_SHARE_EXPIRED",
            "PHOTO_DEVICE_REGISTERED",
            "FACE_RECOGNITION_UPDATED",
        ):
            if event_type == "PHOTO_SHARE_CREATED":
                sid = int(event_data.get("share_link_id") or 0)
                ext = str(event_data.get("share_id") or "").strip()
                key = f"{event_type}_{sid or ext or 'na'}"
            elif event_type == "PHOTO_SHARE_EXPIRED":
                key = (
                    f"{event_type}_"
                    f"{str(event_data.get('share_id') or '').strip()}_"
                    f"{str(event_data.get('expired_at_str') or '')}"
                )
            elif event_type == "PHOTO_DEVICE_REGISTERED":
                key = (
                    f"{event_type}_"
                    f"{str(event_data.get('device_id') or '').strip()}_"
                    f"{str(event_data.get('device_uniq_name') or '').strip()}"
                )
            else:
                key = f"{event_type}_{int(event_data.get('task_log_id') or 0)}"
        elif event_type in ("BACKUP_TASK_SUCCESS", "BACKUP_TASK_FAILED", "BACKUP_TASK_PARTIAL_SUCCESS"):
            op = event_data.get("operation_id")
            if op is not None and str(op).strip() != "":
                key = f"{event_type}_{op}"
            else:
                minute_window = int(time.time() / 60)
                tn = str(event_data.get("task_name") or "")
                key = f"{event_type}_{tn}_{minute_window}"
        elif event_type in (
            "SCHEDULER_TASK_SUCCESS",
            "SCHEDULER_TASK_FAILED",
            "SCHEDULER_TASK_CONDITION_FAILED",
        ):
            rid = event_data.get("result_id")
            if rid is not None and str(rid).strip() != "":
                key = f"{event_type}_{rid}"
            else:
                minute_window = int(time.time() / 60)
                key = f"{event_type}_{str(event_data.get('task_name') or '')}_{minute_window}"
        elif event_type in {
            'ARCHIVING_SUCCESS', 'DeleteFile', 'MovetoTrashbin', 'SHARE_EVENTID_DEL', 'SHARE_EVENTID_PUT',
            'WEBDAV_ENABLED', 'WEBDAV_DISABLED', 'SAMBA_ENABLED', 'SAMBA_DISABLED',
            'DLNA_ENABLED', 'DLNA_DISABLED', 'FTP_ENABLED', 'FTP_DISABLED', 'NFS_ENABLED', 'NFS_DISABLED',
            'FW_ENABLE', 'FW_DISABLE', 'SECURITY_PORTCHANGED',
        }:
            minute_window = int(time.time() / 60)
            key = f"{event_type}_{minute_window}"
        elif event_type in ('SSH_ENABLED', 'SSH_DISABLED'):
            # 每次启停都应可推；优先用 journal 游标，避免同分钟/300s 窗口吞掉快速开关
            unit = str(event_data.get("unit") or "")
            nonce = (
                event_data.get("_source_cursor")
                or event_data.get("_source_key")
                or event_data.get("opened_at")
                or time.time_ns()
            )
            key = f"{event_type}_{unit}_{nonce}"
        elif event_type == 'SSH_OPEN_TIMEOUT':
            # 同一开启会话会按间隔反复提醒，指纹需带序号/游标，避免被去重吞掉
            nonce = (
                event_data.get("_source_cursor")
                or event_data.get("remind_seq")
                or event_data.get("elapsed_minutes")
                or time.time_ns()
            )
            key = f"{event_type}_{event_data.get('opened_at') or ''}_{nonce}"
        elif event_type == 'WAN_IP_CHANGED':
            old_ip = str(event_data.get('old_wan_ip') or event_data.get('previous_wan_ip') or '')
            new_ip = str(event_data.get('new_wan_ip') or event_data.get('wan_ip') or '')
            key = f"{event_type}_{old_ip}_{new_ip}"
        elif event_type == 'POLL_BATCH_SUMMARY':
            minute_window = int(time.time() / 60)
            count = int(event_data.get('count') or 0)
            by_type_raw = event_data.get('by_type')
            by_type: Dict[str, Any] = by_type_raw if isinstance(by_type_raw, dict) else {}
            type_count = len(by_type)
            # 避免同一分钟内“总数和类型数相同但内容不同”的批次被误去重
            by_type_sig = "|".join(f"{k}:{by_type[k]}" for k in sorted(by_type.keys()))
            items_raw = event_data.get('items')
            items: List[Dict[str, Any]] = items_raw if isinstance(items_raw, list) else []
            preview_sig_parts = []
            for it in items[:5]:
                if not isinstance(it, dict):
                    continue
                et = str(it.get('event_type') or '')
                ts = str(it.get('timestamp') or '')
                brief = str(it.get('brief') or '')[:30]
                preview_sig_parts.append(f"{et}@{ts}#{brief}")
            preview_sig = "|".join(preview_sig_parts)
            # 只用前 5 条做预览会漏掉第 6 条之后的差异，把两个不同批次判成同一批而漏推；
            # 这里再用「全部条目的 类型+时间戳」摘要兜底。
            items_sig = hashlib.md5("|".join(
                f"{it.get('event_type') or ''}@{it.get('timestamp') or ''}"
                for it in items
                if isinstance(it, dict)
            ).encode()).hexdigest()[:16]
            key = (
                f"{event_type}_{minute_window}_{count}_{type_count}_"
                f"{by_type_sig}_{len(items)}_{items_sig}_{preview_sig}"
            )
        elif event_type == "NAS_PATROL_REPORT":
            key = f"{event_type}_{int(time.time())}"
        else:
            # 登录/退出：按用户、IP和时间（分钟）去重
            user = event_data.get('user', 'unknown')
            ip = event_data.get('IP', 'unknown')
            minute_window = int(time.time() / 60)
            key = f"{event_type}_{user}_{ip}_{minute_window}"
        
        # 使用MD5生成固定长度的指纹
        return hashlib.md5(key.encode()).hexdigest()
    
    def _is_duplicate(self, fingerprint: str) -> bool:
        """只读判重（不占位）。发送路径请用 _reserve_fingerprint。"""
        with self._dedup_lock:
            if fingerprint in self.sent_events:
                last_time = self.sent_events[fingerprint]
                if time.time() - last_time < self.dedup_window:
                    return True
                del self.sent_events[fingerprint]
        
        return False

    def _reserve_fingerprint(self, fingerprint: str, *, inflight_ttl: float = 120.0) -> bool:
        """原子占用一个指纹：返回 True 表示本次获得发送权。

        原来是「先 _is_duplicate 再发送成功才写入」，两个线程可以同时通过检查、各发一条
        （同一事件发两次）。这里把「检查 + 占位」放进同一把锁里，抢不到的直接丢弃。
        占位用带时间戳的 inflight 表，异常导致没释放时按 inflight_ttl 自愈。
        """
        if not fingerprint:
            return True
        now = time.time()
        with self._dedup_lock:
            last_time = self.sent_events.get(fingerprint)
            if last_time is not None:
                if now - last_time < self.dedup_window:
                    return False
                del self.sent_events[fingerprint]
            started_at = self._inflight.get(fingerprint)
            if started_at is not None and now - started_at < inflight_ttl:
                return False
            self._inflight[fingerprint] = now
            return True

    def _mark_fingerprint_sent(self, fingerprint: str) -> None:
        """发送成功后登记，供 dedup_window 内的后续事件判重。"""
        if not fingerprint:
            return
        with self._dedup_lock:
            self._inflight.pop(fingerprint, None)
            self.sent_events[fingerprint] = time.time()

    def _release_fingerprint(self, fingerprint: str) -> None:
        """发送失败/放弃时释放占位，让下一次轮询能重试。"""
        if not fingerprint:
            return
        with self._dedup_lock:
            self._inflight.pop(fingerprint, None)

    def _minimal_push_effective(self) -> bool:
        """极简是否实际生效：开启轮询汇总时关闭极简（汇总需完整正文）。"""
        return bool(self.minimal_push_enabled) and not bool(self.poll_batch_summary_enabled)

    def _build_message(self, event_type: str, event_data: Dict[str, Any], 
                      timestamp: str, raw_log: str) -> MultiPlatformMessage:
        """构建多平台消息"""
        # 轮询批量汇总、NAS 定时巡检：不受极简模式折叠为一行
        if self._minimal_push_effective() and event_type not in ("POLL_BATCH_SUMMARY", "NAS_PATROL_REPORT", MEDIA_SUMMARY_EVENT):
            one_line = self._build_minimal_one_line(event_type, event_data)
            return MultiPlatformMessage(title=one_line, content="")

        # 自定义模板：极简开启时跳过；黑名单/汇总类由 is_template_allowed 排除
        if not self._minimal_push_effective():
            from utils.message_template import is_template_allowed, render_message
            if is_template_allowed(event_type):
                official_title = self.EVENT_TITLES.get(
                    event_type, self._fallback_event_title(event_type)
                )
                official_note = self.EVENT_NOTES.get(event_type, "") or ""
                rendered = render_message(
                    event_type,
                    event_data if isinstance(event_data, dict) else {},
                    timestamp=timestamp or "",
                    prefix=self.title_prefix or "",
                    templates=self.message_templates,
                    official_title=official_title,
                    official_note=official_note,
                )
                if rendered:
                    _scope, custom_title, custom_body = rendered
                    return MultiPlatformMessage(title=custom_title, content=custom_body)

        title_event_type = event_type
        # 批量汇总若仅包含单一事件类型，则标题回退为该事件原始标题
        if event_type == 'POLL_BATCH_SUMMARY':
            try:
                total = int(event_data.get('count') or 0)
            except Exception:
                total = 0
            by_type_raw = event_data.get('by_type')
            by_type: Dict[str, Any] = by_type_raw if isinstance(by_type_raw, dict) else {}
            if total >= 1 and len(by_type) == 1:
                title_event_type = str(next(iter(by_type.keys())))

        if event_type == "NAS_PATROL_REPORT":
            # 与 _build_nas_patrol_content 原首行一致；正文不再重复标题（merged_plain_text 会拼接 title）
            pfx = (self.title_prefix or "").strip()
            title = f"{pfx}-巡检任务完成" if pfx else "飞牛NAS-巡检任务完成"
        else:
            title = self._with_title_prefix(
                self.EVENT_TITLES.get(title_event_type, self._fallback_event_title(title_event_type))
            )
        content = self._build_content(event_type, event_data, timestamp, raw_log)
        
        return MultiPlatformMessage(title=title, content=content)

    def _disk_minimal_label(self, disk_info: Dict[str, Any]) -> str:
        """单块磁盘在极简推送中的短标识（设备名优先）。"""
        d = (disk_info.get("disk") or "").strip()
        if d:
            return d
        model = (disk_info.get("model") or "").strip()
        if model:
            return model
        serial = (disk_info.get("serial") or "").strip()
        if serial:
            return serial[:32]
        if isinstance(disk_info.get("full_event_data"), dict):
            fb = self._format_disk_fallback(disk_info)
            if fb:
                return fb[:80]
        return ""

    def _minimal_disk_body(self, event_type: str, event_data: Dict[str, Any]) -> str:
        """磁盘唤醒/休眠极简正文（不含 title_prefix）。"""
        verb = "磁盘唤醒" if event_type == "DiskWakeup" else "磁盘休眠"
        merged_raw = event_data.get("merged_disks")
        if isinstance(merged_raw, list) and merged_raw:
            labels: List[str] = []
            for x in merged_raw:
                if isinstance(x, dict):
                    lab = self._disk_minimal_label(x)
                    if lab:
                        labels.append(lab)
            n = len(merged_raw)
            if n == 1:
                return f"{verb} {labels[0]}" if labels else verb
            if labels:
                joined = "、".join(labels[:5])
                if len(labels) > 5:
                    joined += "…"
                if len(labels) < n or len(labels) > 5:
                    return f"{verb}×{n} {joined}"
                return f"{verb} {joined}"
            return f"{verb}×{n}"
        lab = self._disk_minimal_label(event_data) if isinstance(event_data, dict) else ""
        return f"{verb} {lab}" if lab else verb

    def _build_minimal_one_line(self, event_type: str, event_data: Dict[str, Any]) -> str:
        """极简推送：仅一行核心信息。"""
        if event_type in ('AddUser', 'DelUser'):
            action = '创建用户' if event_type == 'AddUser' else '删除用户'
            details = self._build_user_management_content(event_data).replace('\n', ' · ')
            body = f"{action} · {details}" if details else action
            prefix = (self.title_prefix or '').strip()
            return f"{prefix}-{body}" if prefix else body

        if event_type in ("DiskWakeup", "DiskSpindown"):
            body = self._minimal_disk_body(event_type, event_data)
            prefix = (self.title_prefix or "").strip()
            if prefix:
                return f"{prefix}-{body}"
            return body

        if event_type == "STORAGE_DEGRADED":
            vol = event_data.get("volume") or event_data.get("VOL")
            if vol is not None and str(vol).strip() != "":
                body = f"存储空间{vol}已降级"
            else:
                body = "存储空间降级"
            prefix = (self.title_prefix or "").strip()
            if prefix:
                return f"{prefix}-{body}"
            return body

        if event_type in DOCKER_CONTAINER_EVENT_TYPES:
            nm = (event_data.get("container_name") or "").strip()
            cid = (event_data.get("container_id") or "").strip()
            label = nm or cid or "容器"
            verb = self._strip_body_emojis(
                self.EVENT_TITLES.get(event_type, "").replace("飞牛NAS-", "").replace("飞牛NAS", "").strip(" -")
            ) or event_type
            body = f"{label} {verb}".strip()
            prefix = (self.title_prefix or "").strip()
            if prefix:
                return f"{prefix}-{body}"
            return body

        if event_type == "WAN_IP_CHANGED":
            old_ip = event_data.get("old_wan_ip") or event_data.get("previous_wan_ip") or "?"
            new_ip = event_data.get("new_wan_ip") or event_data.get("wan_ip") or "?"
            body = f"外网IP变化 {old_ip}→{new_ip}"
            prefix = (self.title_prefix or "").strip()
            if prefix:
                return f"{prefix}-{body}"
            return body

        user = self._display_user(
            event_data.get("user")
            or event_data.get("user_guid")
            or event_data.get("uname")
            or ""
        )
        app_name = (event_data.get("app_name") or "").strip()
        task_name = (event_data.get("task_name") or "").strip()
        title = (event_data.get("title") or event_data.get("name") or "").strip()

        action_map = {
            "LoginSucc": "登录成功",
            "LoginSucc2FA1": "二次验证登录",
            "LoginFail": "登录失败",
            "Logout": "退出登录",
            "MEDIA_LOGIN_SUCC": "影视库登录成功",
            "MEDIA_LOGOUT": "影视库退出登录",
            "MEDIA_USER_CREATED": "影视库创建用户",
            "TRIM_RESOURCE_ADDED": "影视资源入库",
            "TRIM_SCRAPE_SUCCESS": "影视刮削完成",
            "APP_CRASH": "应用崩溃",
            "APP_UPDATE_FAILED": "应用更新失败",
            "BACKUP_TASK_SUCCESS": "备份任务完成",
            "BACKUP_TASK_FAILED": "备份任务失败",
            "BACKUP_TASK_PARTIAL_SUCCESS": "备份任务部分成功",
            "SCHEDULER_TASK_SUCCESS": "任务计划完成",
            "SCHEDULER_TASK_FAILED": "任务计划失败",
            "SCHEDULER_TASK_CONDITION_FAILED": "任务计划条件不满足",
            "DOCKER_CONTAINER_CREATE": "Docker容器创建",
            "DOCKER_CONTAINER_START": "Docker容器启动",
            "DOCKER_CONTAINER_STOP": "Docker容器停止",
            "DOCKER_CONTAINER_DIE": "Docker容器退出",
            "DOCKER_CONTAINER_OOM": "Docker容器OOM",
            "DOCKER_CONTAINER_KILL": "Docker容器Kill",
            "DOCKER_CONTAINER_PAUSE": "Docker容器暂停",
            "DOCKER_CONTAINER_UNPAUSE": "Docker容器恢复",
            "DOCKER_CONTAINER_RESTART": "Docker容器重启",
            "DOCKER_CONTAINER_DESTROY": "Docker容器删除",
        }
        action = action_map.get(event_type)
        if not action:
            fallback_title = self.EVENT_TITLES.get(event_type, event_type)
            action = self._strip_body_emojis(fallback_title)
            action = action.replace("飞牛NAS-", "").replace("飞牛NAS", "").strip(" -")

        subject = user or app_name or task_name or title
        prefix = (self.title_prefix or "").strip()
        body = f"{subject}{action}" if subject else action
        if prefix:
            return f"{prefix}-{body}"
        return body
    
    def _build_content(
        self,
        event_type: str,
        event_data: Dict[str, Any],
        timestamp: str,
        raw_log: str,
        *,
        for_batch_inner: bool = False,
    ) -> str:
        """构建消息内容。for_batch_inner=True 时用于多事件汇总内的子块：无首行时间、无 EVENT_NOTES。"""
        # 批量汇总：多条时整段在入口处理（仅一条时间行 + 子块无时间/无备注）
        if event_type == MEDIA_SUMMARY_EVENT:
            return self._strip_body_emojis(format_media_summary(event_data))
        if event_type == MUSIC_SUMMARY_EVENT:
            return self._strip_body_emojis(format_music_summary(event_data))
        if event_type == 'POLL_BATCH_SUMMARY':
            single_event = self._extract_single_event_from_batch(event_data)
            if single_event:
                original_type, original_data, _original_ts, original_raw = single_event
                return self._build_content(
                    original_type,
                    original_data,
                    timestamp,
                    original_raw,
                    for_batch_inner=False,
                )
            body = self._build_poll_batch_summary_content(event_data)
            content = f"{timestamp}\n{body}" if body else timestamp
            return self._strip_body_emojis(content)

        if event_type == "NAS_PATROL_REPORT":
            return self._strip_body_emojis(self._build_nas_patrol_content(event_data))

        fragments: List[str] = []
        if not for_batch_inner:
            fragments.append(str(timestamp))

        detail = ""
        if event_type in ['LoginSucc', 'LoginSucc2FA1', 'LoginFail', 'Logout']:
            detail = self._build_login_content(event_data)
        elif event_type in ('AddUser', 'DelUser'):
            detail = self._build_user_management_content(event_data)
        elif event_type in ['SSH_INVALID_USER', 'SSH_AUTH_FAILED', 'SSH_LOGIN_SUCCESS', 'SSH_DISCONNECTED']:
            detail = self._build_ssh_content(event_type, event_data)
        elif event_type in ('FoundDisk', 'InsertDisk', 'EjectDisk'):
            detail = self._build_disk_content(event_data)
        elif event_type == 'StorageBroken':
            detail = self._build_storage_broken_content(event_data)
        elif event_type == 'STORAGE_DEGRADED':
            detail = self._build_storage_degraded_content(event_data)
        elif event_type == 'APP_CRASH':
            detail = self._build_app_crash_content(event_data)
        elif event_type in ('APP_STARTED', 'APP_STOPPED', 'APP_UPDATED', 'APP_INSTALLED', 'APP_AUTO_STARTED', 'APP_UNINSTALLED'):
            detail = self._build_app_lifecycle_content(event_data)
        elif event_type == 'APP_UPDATE_FAILED':
            detail = self._build_app_update_failed_content(event_data)
        elif event_type == 'APP_START_FAILED_LOCAL_APP_RUN_EXCEPTION':
            detail = self._build_app_start_failed_content(event_data)
        elif event_type == 'APP_AUTO_START_FAILED_DOCKER_NOT_AVAILABLE':
            detail = self._build_app_auto_start_failed_content(event_data)
        elif event_type == 'CPU_USAGE_ALARM':
            detail = self._build_cpu_usage_alarm_content(event_data)
        elif event_type == 'CPU_USAGE_RESTORED':
            detail = self._build_cpu_usage_restored_content(event_data)
        elif event_type == 'MEMORY_USAGE_ALARM':
            detail = self._build_memory_usage_alarm_content(event_data)
        elif event_type == 'MEMORY_USAGE_RESTORED':
            detail = self._build_memory_usage_restored_content(event_data)
        elif event_type == 'CPU_TEMPERATURE_ALARM':
            detail = self._build_cpu_temperature_alarm_content(event_data)
        elif event_type == 'UPS_ONBATT':
            detail = self._build_ups_onbatt_content(event_data)
        elif event_type == 'UPS_ONBATT_LOWBATT':
            detail = self._build_ups_onbatt_lowbatt_content(event_data)
        elif event_type == 'UPS_ONLINE':
            detail = self._build_ups_online_content(event_data)
        elif event_type == 'UPS_ENABLE':
            detail = self._build_ups_enable_disable_content('UPS_ENABLE', event_data)
        elif event_type == 'UPS_DISABLE':
            detail = self._build_ups_enable_disable_content('UPS_DISABLE', event_data)
        elif event_type == 'DiskWakeup':
            if 'merged_disks' in event_data:
                detail = self._build_merged_disk_wakeup_content(event_data)
            else:
                detail = self._build_disk_wakeup_content(event_data)
        elif event_type == 'DiskSpindown':
            if 'merged_disks' in event_data:
                detail = self._build_merged_disk_spindown_content(event_data)
            else:
                detail = self._build_disk_spindown_content(event_data)
        elif event_type == 'DISK_IO_ERR':
            detail = self._build_disk_io_err_content(event_data)
        elif event_type in {'BACKUP_TASK_SUCCESS', 'BACKUP_TASK_FAILED', 'BACKUP_TASK_PARTIAL_SUCCESS'}:
            detail = self._build_backup_task_content(event_data)
        elif event_type in {'SCHEDULER_TASK_SUCCESS', 'SCHEDULER_TASK_FAILED', 'SCHEDULER_TASK_CONDITION_FAILED'}:
            detail = self._build_scheduler_task_content(event_data)
        elif event_type in DOCKER_CONTAINER_EVENT_TYPES:
            detail = self._build_docker_container_content(event_data)
        elif event_type in {'SHUTDOWN_VM', 'STATUS_RUNNING_VM', 'DESTROY_VM'} or ("VM" in str(event_type).upper()):
            detail = self._build_vm_content(event_data)
        elif event_type in {
            'ARCHIVING_SUCCESS', 'DeleteFile', 'MovetoTrashbin', 'SHARE_EVENTID_DEL', 'SHARE_EVENTID_PUT',
            'WEBDAV_ENABLED', 'WEBDAV_DISABLED', 'SAMBA_ENABLED', 'SAMBA_DISABLED',
            'DLNA_ENABLED', 'DLNA_DISABLED', 'FTP_ENABLED', 'FTP_DISABLED', 'NFS_ENABLED', 'NFS_DISABLED',
            'SSH_ENABLED', 'SSH_DISABLED',
            'FW_ENABLE', 'FW_DISABLE', 'SECURITY_PORTCHANGED',
        }:
            detail = self._build_simple_content(event_data)
        elif event_type == 'SSH_OPEN_TIMEOUT':
            detail = self._build_ssh_open_timeout_content(event_data)
        elif event_type == 'WAN_IP_CHANGED':
            detail = self._build_wan_ip_changed_content(event_data)
        elif event_type in ('MEDIA_LOGIN_SUCC', 'MEDIA_LOGOUT'):
            detail = self._build_media_login_content(event_data)
        elif event_type in ('MEDIA_USER_CREATED', 'TRIM_RESOURCE_ADDED', 'TRIM_SCRAPE_SUCCESS'):
            detail = self._build_trim_library_content(event_type, event_data)
        elif event_type in (
            'PHOTO_SHARE_CREATED',
            'PHOTO_SHARE_EXPIRED',
            'PHOTO_DEVICE_REGISTERED',
            'FACE_RECOGNITION_UPDATED',
        ):
            detail = self._build_photo_album_content(event_type, event_data)
        elif event_type in (
            'MUSIC_TRACK_ADDED',
            'MUSIC_TRACK_REMOVED',
            'MUSIC_FAVORITED',
            'MUSIC_PLAYLIST_TRACK_ADDED',
        ):
            detail = self._build_music_library_content(event_type, event_data)

        if detail:
            fragments.append(detail.rstrip('\n'))

        content = "\n".join(fragments)
        content = self._strip_body_emojis(content)

        # 备注行保留 EVENT_NOTES 中的图标（仅单事件正文；批量子块 for_batch_inner 不追加备注）
        note = self.EVENT_NOTES.get(event_type, '')
        if note and not for_batch_inner and event_type != "NAS_PATROL_REPORT":
            content = content.rstrip('\n') + f"\n{note}"
        return content

    def _extract_single_event_from_batch(
        self, event_data: Dict[str, Any]
    ) -> Optional[Tuple[str, Dict[str, Any], str, str]]:
        """从批量事件中提取唯一的一条原始事件。"""
        try:
            total = int(event_data.get('count') or 0)
        except Exception:
            total = 0
        if total != 1:
            return None

        grouped_events_raw = event_data.get('grouped_events')
        grouped_events: Dict[str, Any] = grouped_events_raw if isinstance(grouped_events_raw, dict) else {}
        if len(grouped_events) != 1:
            return None

        original_type = str(next(iter(grouped_events.keys())))
        events_raw = grouped_events.get(original_type)
        events: List[Dict[str, Any]] = events_raw if isinstance(events_raw, list) else []
        if not events:
            return None

        first = events[0] if isinstance(events[0], dict) else {}
        ed_raw = first.get('event_data')
        original_data: Dict[str, Any] = ed_raw if isinstance(ed_raw, dict) else {}
        original_ts = str(first.get('timestamp') or '')
        original_raw = str(first.get('raw_log') or '')
        return original_type, original_data, original_ts, original_raw

    def _strip_batch_inner_title_prefix(self, title: str) -> str:
        """批量汇总内部类型标题去前缀（如“飞牛NAS-”）。"""
        result = title
        result = result.replace("飞牛NAS-", "", 1)
        custom_prefix = (self.title_prefix or "").strip()
        if custom_prefix:
            result = result.replace(f"{custom_prefix}-", "", 1)
        return result

    def _build_nas_patrol_content(self, event_data: Dict[str, Any]) -> str:
        """NAS 定时巡检正文：标题由 MultiPlatformMessage.title 提供，此处仅分组版式。"""

        def _v(key: str, default: str = "--") -> str:
            s = str(event_data.get(key) or "").strip()
            return s if s else default

        def _pct(v: str) -> str:
            if v in {"--", "—"}:
                return "--"
            return f"{v}%"

        def _temp(v: str) -> str:
            if v in {"--", "—"}:
                return "--"
            return f"{v}℃"

        def _size(v: str, precision: int = 1) -> str:
            if v in {"--", "—"}:
                return "--"
            try:
                gb = float(v)
            except (TypeError, ValueError):
                return "--"
            if gb >= 1024:
                return f"{gb / 1024:.{precision}f}TB"
            return f"{gb:.{precision}f}GB"

        host = _v("hostname")
        lan_ip = _v("lan_ip")
        wan_ip = _v("wan_ip")
        sys_ver = _v("system_version")
        fnos_ver = _v("fnos_version")
        uptime = _v("uptime_text")
        startup = _v("startup_time")

        cpu = _pct(_v("cpu_percent"))
        cpu_t = _temp(_v("cpu_temp_c"))
        mem = _pct(_v("mem_percent"))

        lines: List[str] = []
        lines.append("基础信息")
        lines.append(f"主机名称: {host}")
        lines.append(f"内网IP: {lan_ip}")
        lines.append(f"外网IP: {wan_ip}")
        lines.append(f"系统版本: {sys_ver}")
        lines.append(f"飞牛版本: {fnos_ver}")
        if "has_update" in event_data:
            if isinstance(event_data.get("has_update"), bool):
                if event_data.get("has_update"):
                    latest = str(event_data.get("update_latest") or "").strip()
                    lines.append(f"系统更新: 有新版 {latest}" if latest else "系统更新: 有可用更新")
                else:
                    lines.append("系统更新: 已是最新")
            else:
                lines.append("系统更新: 检查失败")
        lines.append(f"运行时间: {uptime}")
        lines.append(f"启动时间: {startup}")
        lines.append("")

        ups_raw = event_data.get("ups")
        ups_info: Dict[str, Any] = ups_raw if isinstance(ups_raw, dict) else {}
        if ups_info and bool(ups_info.get("present")):
            lines.append("UPS")
            lines.append(f"设备名: {str(ups_info.get('device') or '--')}")
            power = str(ups_info.get("power_status") or "").strip()
            status = str(ups_info.get("status") or "").strip()
            if power and status and "ALARM" in status.upper() and "告警" not in power:
                power = f"{power}/告警"
            lines.append(f"供电状态: {power or status or '--'}")
            if ups_info.get("battery"):
                lines.append(f"电池电量: {ups_info['battery']}")
            if ups_info.get("runtime"):
                lines.append(f"预计续航: {ups_info['runtime']}")
            if ups_info.get("load"):
                lines.append(f"负载: {ups_info['load']}")
            lines.append("")

        lines.append("系统资源")
        lines.append(f"CPU使用率: {cpu}")
        lines.append(f"CPU温度: {cpu_t}")
        lines.append(f"内存使用率: {mem}")
        lines.append("")

        disks_raw = event_data.get("disks")
        disks: List[Dict[str, Any]] = disks_raw if isinstance(disks_raw, list) else []
        if disks:
            lines.append("硬盘状态")
            n = len(disks)
            for i, d in enumerate(disks):
                dev = str(d.get("device") or "").strip()
                label = str(d.get("name") or "").strip()
                if label and dev and label != dev:
                    head = f"{label} ({dev})"
                else:
                    head = label or dev or "unknown"
                free_gb = str(d.get("free_gb") or "--")
                free_text = _size(free_gb)
                size_text = _size(str(d.get("size_gb") or "--"), precision=2)
                filesystem_size_text = _size(str(d.get("filesystem_size_gb") or "--"))
                temp_c = _temp(str(d.get("temp_c") or "--"))
                status = str(d.get("status") or "--")
                if status == "健康":
                    status = "正常"
                lines.append(f"{head}:")
                lines.append(f"硬盘容量: {size_text}")
                lines.append(f"存储空间剩余: {free_text} / {filesystem_size_text}")
                lines.append(f"温度: {temp_c}")
                lines.append(f"健康状态: {status}")
                if i < n - 1:
                    lines.append("----------------")
        return "\n".join(lines)

    def _build_login_content(self, event_data: Dict[str, Any]) -> str:
        """构建登录相关事件内容"""
        content = ""

        user = self._display_user(event_data.get('user', ''))
        if user:
            content += f"👤 用户名: {user}\n"
        else:
            content += "👤 用户名: \n"
        
        ip = event_data.get('IP', '')
        if ip:
            content += f"📍 IP地址: {ip}\n"
        else:
            content += "📍 IP地址: \n"
        
        via = event_data.get('via', '')
        if via:
            content += f"🔑 认证方式: {via}\n"
        
        return content

    def _build_user_management_content(self, event_data: Dict[str, Any]) -> str:
        """系统账号管理：日志 uname/user 为操作者，target_* 为目标账号。"""
        lines: List[str] = []
        for key, label in (
            ('user', '操作用户'), ('uid', '操作用户 UID'),
            ('target_user', '目标用户'), ('target_uid', '目标用户 UID'),
        ):
            value = event_data.get(key)
            if value not in (None, ''):
                # 系统日志已包含真实账号名，不用影视库 GUID 映射覆盖它。
                display = str(value).strip()
                if display:
                    lines.append(f"{label}: {display}")
        return '\n'.join(lines)

    def _build_media_login_content(self, event_data: Dict[str, Any]) -> str:
        """影视库登录/退出内容（简洁版，减少图标）。"""
        lines: List[str] = []
        user = self._display_user(event_data.get('user', ''))
        ip = event_data.get('IP', '')
        via = event_data.get('via', '')
        lines.append(f"用户名: {user}")
        lines.append(f"IP地址: {ip}")
        if via:
            lines.append(f"认证方式: {via}")
        return "\n".join(lines)

    def _display_user(self, user_value: Any) -> str:
        """将 user_guid 等标识转换为可读用户名（命中映射时）。"""
        raw = str(user_value or "").strip()
        if not raw:
            return ""
        # 从 trimmedia.db 的 user(guid, username) 自动映射
        db_name = self._lookup_username_from_db(raw)
        if db_name:
            return db_name
        return raw

    def _lookup_username_from_db(self, guid: str) -> str:
        """从媒体相关数据库自动读取 guid 对应可读用户名（带短时缓存）。"""
        if not guid:
            return ""
        db_paths = []
        if self.user_lookup_db_path and os.path.exists(self.user_lookup_db_path):
            db_paths.append(self.user_lookup_db_path)
        if self.activity_user_lookup_db_path and os.path.exists(self.activity_user_lookup_db_path):
            db_paths.append(self.activity_user_lookup_db_path)
        if not db_paths:
            return ""
        now = time.time()
        # 60 秒缓存，避免每条推送都查库
        if now - self._user_db_cache_loaded_at > 60:
            try:
                mapping = {}
                guid_cols = ["guid", "user_guid"]
                name_cols = ["username", "nickname", "name", "account", "user_name"]

                for db_path in db_paths:
                    conn = connect_readonly_with_fallback(
                        db_path,
                        timeout=3.0,
                        prefer_immutable=True,
                    )
                    try:
                        tables = []
                        for (tname,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                            tn = str(tname or "").strip()
                            if tn and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tn):
                                tables.append(tn)

                        for table in tables:
                            cols = [
                                str(r[1] or "").strip()
                                for r in conn.execute(f"PRAGMA table_info('{table}')").fetchall()
                                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(r[1] or "").strip())
                            ]
                            guid_col = next((c for c in guid_cols if c in cols), "")
                            name_col = next((c for c in name_cols if c in cols), "")
                            if not guid_col or not name_col:
                                continue
                            cur = conn.execute(
                                f'SELECT "{guid_col}", "{name_col}" FROM "{table}" '
                                f'WHERE "{guid_col}" IS NOT NULL AND "{name_col}" IS NOT NULL'
                            )
                            for g, u in cur.fetchall():
                                sg = str(g or "").strip()
                                su = str(u or "").strip()
                                if sg and su and sg not in mapping:
                                    mapping[sg] = su
                    finally:
                        conn.close()

                self._user_db_cache = mapping
                self._user_db_cache_loaded_at = now
            except Exception:
                return ""
        return self._user_db_cache.get(guid, "")

    def _lookup_nas_uid_name_from_logger_db(self, nas_uid: Any) -> str:
        """从 logger_data.db3 的 log(uid, uname) 自动映射 NAS UID -> 昵称。"""
        try:
            uid = int(nas_uid) if nas_uid is not None and str(nas_uid).strip() != "" else None
        except (TypeError, ValueError):
            uid = None
        if uid is None or not self.logger_user_lookup_db_path:
            return ""
        if not os.path.exists(self.logger_user_lookup_db_path):
            return ""
        now = time.time()
        if now - self._nas_uid_name_cache_loaded_at > 60:
            try:
                with closing(connect_readonly_with_fallback(
                    self.logger_user_lookup_db_path,
                    timeout=3.0,
                    prefer_immutable=True,
                )) as conn:
                    cur = conn.execute(
                        "SELECT uid, uname FROM log WHERE uid IS NOT NULL AND uname IS NOT NULL "
                        "AND TRIM(uname) != '' ORDER BY id DESC LIMIT 20000"
                    )
                    mapping = {}
                    for u, n in cur.fetchall():
                        su = str(u or "").strip()
                        sn = str(n or "").strip()
                        if su and sn and su not in mapping:
                            mapping[su] = sn
                self._nas_uid_name_cache = mapping
                self._nas_uid_name_cache_loaded_at = now
            except Exception:
                return ""
        return self._nas_uid_name_cache.get(str(uid), "")

    def _album_nickname_from_map(self, nas_uid: Any, _photo_user_id: Any) -> str:
        """相册所有者/设备所属用户：自动从 logger_data.db3 反查用户名称。"""
        try:
            nuid = int(nas_uid) if nas_uid is not None and str(nas_uid).strip() != "" else None
        except (TypeError, ValueError):
            nuid = None
        # 自动从 logger_data.db3 反查 UID 的最近用户名
        auto_name = self._lookup_nas_uid_name_from_logger_db(nuid)
        if auto_name:
            return auto_name
        return ""

    def _append_album_owner_display_line(self, lines: List[str], event_data: Dict[str, Any]) -> None:
        """优先输出自动匹配到的用户名称；否则输出 UID/id 兜底信息。"""
        nick = self._album_nickname_from_map(
            event_data.get("owner_nas_uid"), event_data.get("owner_photo_user_id")
        )
        if nick:
            lines.append(f"用户: {nick}")
            return
        fb = (event_data.get("owner_label") or "").strip()
        if fb:
            lines.append(f"用户: {fb}")
    
    def _build_disk_content(self, event_data: Dict[str, Any]) -> str:
        """构建硬盘发现事件内容"""
        content = ""
        
        if name := event_data.get('name', ''):
            content += f"📛 设备名称: {name}\n"
        
        if model := event_data.get('model', ''):
            content += f"🔧 硬盘型号: {model}\n"
        
        if serial := event_data.get('serial', ''):
            content += f"🔢 序列号: {serial}\n"
        
        return content

    def _build_storage_broken_content(self, event_data: Dict[str, Any]) -> str:
        """存储空间损坏事件内容。"""
        content = ""
        vol = event_data.get('volume') or event_data.get('VOL') or event_data.get('vol')
        if vol not in (None, ""):
            content += f"📦 存储卷: {vol}\n"
        name = event_data.get('name', '')
        if name:
            content += f"📛 设备名称: {name}\n"
        model = event_data.get('model', '')
        if model:
            content += f"🔧 硬盘型号: {model}\n"
        serial = event_data.get('serial', '')
        if serial:
            content += f"🔢 序列号: {serial}\n"
        return content or "（无额外详情）"

    def _build_storage_degraded_content(self, event_data: Dict[str, Any]) -> str:
        """存储空间降级事件内容（parameter 顶层 volume）。"""
        content = ""
        vol = event_data.get('volume') or event_data.get('VOL') or event_data.get('vol')
        if vol not in (None, ""):
            content += f"📦 存储空间{vol}已降级\n"
        else:
            content += "存储空间已降级\n"
        tpl = (event_data.get('template') or '').strip()
        if tpl:
            content += f"📋 模板: {tpl}\n"
        return content.rstrip('\n') or "（无额外详情）"

    def _build_vm_content(self, event_data: Dict[str, Any]) -> str:
        """虚拟机事件内容：展示 VM_TITLE、USER_NAME 等（parameter 中 data）。"""
        content = ""
        data = event_data.get('data', {}) or {}
        vm_title = data.get('VM_TITLE', data.get('vm_title', ''))
        if vm_title:
            content += f"🖥️ 虚拟机: {vm_title}\n"
        user = event_data.get('user') or data.get('USER_NAME', data.get('user', ''))
        if user:
            content += f"👤 操作用户: {user}\n"
        from_src = event_data.get('from', '')
        if from_src:
            content += f"📦 来源: {from_src}\n"
        return content or "（无额外详情）"

    def _build_simple_content(self, event_data: Dict[str, Any]) -> str:
        """可选事件通用内容：展示操作用户、来源等（parameter 中 data.USER_NAME、from 等）。"""
        content = ""
        data = event_data.get('data', {}) or {}
        user = self._display_user(event_data.get('user') or data.get('USER_NAME', data.get('user', '')))
        if user:
            content += f"👤 操作用户: {user}\n"
        from_src = event_data.get('from', '')
        if from_src:
            content += f"📦 来源: {from_src}\n"
        for key in ('path', 'PATH', 'name', 'share_name', 'SHARE_NAME'):
            val = event_data.get(key) or data.get(key)
            if val:
                content += f"📁 {key}: {val}\n"
                break
        return content or "（无额外详情）"

    def _build_ssh_open_timeout_content(self, event_data: Dict[str, Any]) -> str:
        """SSH 开启超时提醒正文。"""
        remind = event_data.get("remind_minutes", "")
        elapsed = event_data.get("elapsed_minutes", "")
        opened = event_data.get("opened_at", "")
        lines: List[str] = []
        if remind != "" and remind is not None:
            lines.append(f"阈值: {remind} 分钟")
        if elapsed != "" and elapsed is not None:
            lines.append(f"已开启: 约 {elapsed} 分钟")
        if opened:
            lines.append(f"开启时间: {opened}")
        return ("\n".join(lines) + "\n") if lines else "SSH 开启超时\n"

    def _build_wan_ip_changed_content(self, event_data: Dict[str, Any]) -> str:
        """外网 IP 变化正文。"""
        lines: List[str] = []
        old_ip = (
            event_data.get("old_wan_ip")
            or event_data.get("previous_wan_ip")
            or ""
        )
        new_ip = event_data.get("new_wan_ip") or event_data.get("wan_ip") or ""
        if old_ip:
            lines.append(f"原外网IP: {old_ip}")
        if new_ip:
            lines.append(f"新外网IP: {new_ip}")
        return "\n".join(lines) if lines else "（无额外详情）"

    def _build_trim_library_content(self, event_type: str, event_data: Dict[str, Any]) -> str:
        """影视库事件正文：仅保留用户可读信息。"""
        lines: List[str] = []
        data_raw = event_data.get("data")
        data: Dict[str, Any] = data_raw if isinstance(data_raw, dict) else {}
        title = (event_data.get("title") or data.get("title") or "").strip()
        item_type = (event_data.get("item_type") or data.get("item_type") or "").strip()
        season_number = event_data.get("season_number") if event_data.get("season_number") is not None else data.get("season_number")
        episode_number = event_data.get("episode_number") if event_data.get("episode_number") is not None else data.get("episode_number")
        path = (event_data.get("path") or data.get("path") or "").strip()
        app_name = (event_data.get("app_name") or data.get("app_name") or "").strip()
        user = self._display_user((event_data.get("user") or data.get("USER_NAME") or data.get("user") or "").strip())
        ip = (event_data.get("IP") or data.get("ip") or "").strip()
        runtime = event_data.get("runtime")
        if runtime in (None, ""):
            runtime = data.get("runtime")
        release_date = (event_data.get("release_date") or data.get("release_date") or "").strip()
        overview = (event_data.get("overview") or data.get("overview") or "").strip()

        # # 标题行：若上游 message 含技术内容则忽略，改为更友好的动作描述
        # if event_type == "TRIM_RESOURCE_ADDED":
        #     lines.append("影视库资源入库")
        # elif event_type == "TRIM_SCRAPE_SUCCESS":
        #     lines.append("影视库刮削成功")
        # elif event_type == "MEDIA_USER_CREATED":
        #     lines.append("影视库创建用户")

        if title:
            lines.append(f"资源名称: {title}")
        if item_type:
            type_map = {
                "Episode": "单集",
                "Season": "季",
                "TV": "剧集",
                "Movie": "电影",
            }
            lines.append(f"资源类型: {type_map.get(item_type, item_type)}")
        if event_type in ("TRIM_SCRAPE_SUCCESS", "TRIM_RESOURCE_ADDED"):
            if season_number not in (None, "", 0) and episode_number not in (None, "", 0):
                lines.append(f"集: 第{season_number}季{episode_number}集")
            elif episode_number not in (None, "", 0):
                lines.append(f"集: 第{episode_number}集")
            elif season_number not in (None, "", 0):
                lines.append(f"季: 第{season_number}季")
        else:
            if season_number not in (None, "", 0):
                lines.append(f"季: {season_number}")
            if episode_number not in (None, "", 0):
                lines.append(f"集: {episode_number}")
        if event_type == "TRIM_SCRAPE_SUCCESS":
            try:
                rt = int(runtime or 0)
            except (TypeError, ValueError):
                rt = 0
            if rt > 0:
                lines.append(f"影片时长: {rt}分钟")
            if release_date:
                lines.append(f"上映时间: {release_date}")
            if overview:
                lines.append(f"影片介绍: {overview[:120]}{'...' if len(overview) > 120 else ''}")
        if path:
            filename = path.rsplit("/", 1)[-1] if "/" in path else path
            lines.append(f"文件: {filename}")
        if app_name and event_type in ("MEDIA_LOGIN_SUCC", "MEDIA_LOGOUT", "MEDIA_USER_CREATED"):
            lines.append(f"应用: {app_name}")
        if user:
            if event_type == "MEDIA_USER_CREATED":
                lines.append(f"操作人: {user}")
            else:
                lines.append(f"用户: {user}")
        if ip:
            lines.append(f"IP: {ip}")

        if event_type == "MEDIA_USER_CREATED":
            # 创建用户仅展示常见可读字段，不暴露原始技术字段
            new_user = (
                data.get("NEW_USER")
                or data.get("new_user")
                or data.get("username")
                or data.get("USER_NAME")
                or ""
            )
            role = data.get("ROLE") or data.get("role") or ""
            email = data.get("EMAIL") or data.get("email") or ""
            if str(new_user).strip():
                lines.append(f"新建用户: {self._display_user(new_user)}")
            if str(role).strip():
                lines.append(f"角色: {role}")
            if str(email).strip():
                lines.append(f"邮箱: {email}")
        return "\n".join(lines) if lines else "（无额外详情）"

    def _build_music_library_content(self, event_type: str, event_data: Dict[str, Any]) -> str:
        """音乐库 music.db 事件正文：收藏 / 加入歌单等即时推送。"""
        lines: List[str] = []
        if event_data.get("title"):
            lines.append(f"曲目: {event_data['title']}")
        elif event_data.get("track_id") is not None:
            lines.append(f"曲目ID: {event_data['track_id']}")
        if event_data.get("artist"):
            lines.append(f"艺人: {event_data['artist']}")
        if event_data.get("album"):
            lines.append(f"专辑: {event_data['album']}")
        if event_type == "MUSIC_PLAYLIST_TRACK_ADDED":
            if event_data.get("playlist_name"):
                lines.append(f"歌单: {event_data['playlist_name']}")
            elif event_data.get("playlist_id") is not None:
                lines.append(f"歌单ID: {event_data['playlist_id']}")
        if event_data.get("user_label"):
            lines.append(f"用户: {event_data['user_label']}")
        elif event_data.get("user_id") is not None:
            lines.append(f"用户ID: {event_data['user_id']}")
        return "\n".join(lines) if lines else "（无额外详情）"

    def _build_photo_album_content(self, event_type: str, event_data: Dict[str, Any]) -> str:
        """相册 photo.db 事件正文：与影视库一致，仅字段行（总述与收尾见标题 / EVENT_NOTES）。"""
        lines: List[str] = []
        if event_type == "PHOTO_SHARE_CREATED":
            if event_data.get("share_name"):
                lines.append(f"分享名: {event_data['share_name']}")
            if event_data.get("share_id"):
                lines.append(f"分享ID: {event_data['share_id']}")
            self._append_album_owner_display_line(lines, event_data)
            if event_data.get("valid_to_str"):
                lines.append(f"过期时间: {event_data['valid_to_str']}")
        elif event_type == "PHOTO_SHARE_EXPIRED":
            if event_data.get("share_name"):
                lines.append(f"分享名: {event_data['share_name']}")
            if event_data.get("share_id"):
                lines.append(f"分享ID: {event_data['share_id']}")
            if event_data.get("expired_at_str"):
                lines.append(f"过期时间: {event_data['expired_at_str']}")
            self._append_album_owner_display_line(lines, event_data)
        elif event_type == "PHOTO_DEVICE_REGISTERED":
            if event_data.get("device_display"):
                lines.append(f"设备名称: {event_data['device_display']}")
            if event_data.get("device_id"):
                lines.append(f"设备ID: {event_data['device_id']}")
            self._append_album_owner_display_line(lines, event_data)
        elif event_type == "FACE_RECOGNITION_UPDATED":
            if event_data.get("record_count") not in (None, "", 0):
                lines.append(f"本批任务记录: {event_data['record_count']}")
            if event_data.get("photos_with_face") not in (None, "", 0):
                lines.append(f"检出人脸的照片: {event_data['photos_with_face']}")
            if event_data.get("faces_detected") not in (None, "", 0):
                lines.append(f"检出人脸数: {event_data['faces_detected']}")
            names_text = (event_data.get("person_names_text") or "").strip()
            if not names_text and isinstance(event_data.get("person_names"), list):
                names_text = "、".join(str(x) for x in event_data["person_names"] if x)
            if names_text:
                lines.append(f"已命名人物: {names_text}")
            if event_data.get("debounce_sec") not in (None, "", 0):
                lines.append(f"冷却汇总: 静默 {event_data['debounce_sec']} 秒后推送")
            if event_data.get("first_task_log_id") and event_data.get("last_task_log_id"):
                lines.append(
                    f"任务区间: #{event_data['first_task_log_id']}–#{event_data['last_task_log_id']}"
                )
            elif event_data.get("photo_id") is not None:
                lines.append(f"照片: {event_data['photo_id']}")
            if not lines and event_data.get("task_log_id") is not None:
                lines.append(f"识别记录: {event_data['task_log_id']}")
        return "\n".join(lines) if lines else "（无额外详情）"

    def _build_backup_task_content(self, event_data: Dict[str, Any]) -> str:
        """构建备份任务事件内容。"""
        def _fmt_ts(v: Any) -> str:
            try:
                iv = int(v)
            except (TypeError, ValueError):
                return ""
            if iv > 10_000_000_000:
                iv = int(iv / 1000)
            try:
                from utils.logtime_display import format_unix_seconds_for_display

                return format_unix_seconds_for_display(iv)
            except (OSError, ValueError):
                return ""

        def _fmt_size(v: Any) -> str:
            try:
                n = float(v)
            except (TypeError, ValueError):
                return str(v) if v not in (None, "") else ""
            units = ["B", "KB", "MB", "GB", "TB"]
            i = 0
            while n >= 1024 and i < len(units) - 1:
                n /= 1024
                i += 1
            return f"{n:.2f} {units[i]}" if i > 0 else f"{int(n)} {units[i]}"

        task_name = str(event_data.get("task_name") or "")
        operation_id = event_data.get("operation_id")
        storage_name = str(event_data.get("storage_name") or "")
        storage_addr = str(event_data.get("storage_address") or "")
        target_path = str(event_data.get("target_path") or "")
        source_paths = str(event_data.get("source_paths") or "")
        start_time = _fmt_ts(event_data.get("start_time"))
        end_time = _fmt_ts(event_data.get("finished_time"))
        files_count = event_data.get("files_count")
        completed_count = event_data.get("completed_count")
        actual_count = event_data.get("actual_count")
        actual_size = _fmt_size(event_data.get("actual_size"))
        ignoring_files = event_data.get("ignoring_files")
        status = event_data.get("status")
        error_code = event_data.get("error_code")
        error_message = str(event_data.get("error_message") or "")

        # 无变更跳过 = 已处理文件数 - 实际传输文件数
        skipped: Optional[int] = None
        try:
            if completed_count is not None and actual_count is not None:
                v = int(completed_count) - int(actual_count)
                skipped = max(0, v)
        except (TypeError, ValueError):
            pass

        # 耗时 = finished_time - start_time（秒）
        elapsed_str = ""
        try:
            s = int(event_data.get("start_time") or 0)
            f = int(event_data.get("finished_time") or 0)
            if s > 10_000_000_000:
                s = int(s / 1000)
            if f > 10_000_000_000:
                f = int(f / 1000)
            if s > 0 and f > 0 and f >= s:
                sec = f - s
                if sec < 60:
                    elapsed_str = f"{sec} 秒"
                elif sec < 3600:
                    elapsed_str = f"{sec // 60} 分 {sec % 60} 秒"
                else:
                    elapsed_str = f"{sec // 3600} 小时 {(sec % 3600) // 60} 分"
        except (TypeError, ValueError):
            pass

        lines: List[str] = []
        if task_name:
            lines.append(f"任务名称: {task_name}")
        if operation_id not in (None, ""):
            lines.append(f"执行ID: {operation_id}")
        if storage_name or storage_addr:
            where = storage_name
            if storage_addr:
                where = f"{where} ({storage_addr})" if where else storage_addr
            lines.append(f"存储位置: {where}")
        if target_path:
            lines.append(f"备份路径: {target_path}")
        if source_paths:
            lines.append(f"源路径: {source_paths}")
        if start_time:
            lines.append(f"开始时间: {start_time}")
        if end_time:
            lines.append(f"结束时间: {end_time}")
        if actual_count not in (None, ""):
            lines.append(f"传输文件数: {actual_count}")
        if actual_size:
            lines.append(f"传输文件大小: {actual_size}")
        if ignoring_files not in (None, ""):
            lines.append(f"排除文件数: {ignoring_files}")
        if skipped is not None:
            lines.append(f"无变更跳过: {skipped}")
        if files_count not in (None, ""):
            lines.append(f"总文件数: {files_count}")
        if elapsed_str:
            lines.append(f"耗时: {elapsed_str}")
        if status not in (None, ""):
            lines.append(f"状态码: {status}")
        if error_code not in (None, "") and int(error_code or 0) != 0:
            lines.append(f"错误码: {error_code}")
        if error_message:
            lines.append(f"错误信息: {error_message[:300]}")
        return "\n".join(lines) if lines else "（无额外详情）"

    def _build_scheduler_task_content(self, event_data: Dict[str, Any]) -> str:
        """构建 fn-scheduler 任务执行结果内容。"""
        task_name = str(event_data.get("task_name") or "")
        result_id = event_data.get("result_id")
        account = str(event_data.get("account") or "")
        trigger_label = str(event_data.get("trigger_reason_label") or event_data.get("trigger_reason") or "")
        schedule_expr = str(event_data.get("schedule_expression") or "")
        started_at = str(event_data.get("started_at") or "")
        finished_at = str(event_data.get("finished_at") or "")
        duration = str(event_data.get("duration") or "")
        log_preview = str(event_data.get("log_preview") or "")
        status = str(event_data.get("status") or "")

        lines: List[str] = []
        if task_name:
            lines.append(f"任务名称: {task_name}")
        if result_id not in (None, ""):
            lines.append(f"执行ID: {result_id}")
        if account:
            lines.append(f"执行账户: {account}")
        if trigger_label:
            lines.append(f"触发方式: {trigger_label}")
        if schedule_expr:
            lines.append(f"计划表达式: {schedule_expr}")
        if started_at:
            lines.append(f"开始时间: {started_at}")
        if finished_at:
            lines.append(f"结束时间: {finished_at}")
        if duration:
            lines.append(f"耗时: {duration}")
        if log_preview:
            log_title = "执行结果" if status == "success" else "执行日志"
            lines.append(f"{log_title}:\n{log_preview}")
        return "\n".join(lines) if lines else "（无额外详情）"

    def _build_docker_container_content(self, event_data: Dict[str, Any]) -> str:
        """Docker Engine 容器事件正文。"""
        lines: List[str] = []
        name = str(event_data.get("container_name") or "").strip()
        cid = str(event_data.get("container_id") or "").strip()
        img = str(event_data.get("image") or "").strip()
        dact = str(event_data.get("docker_action") or "").strip()
        if name:
            lines.append(f"容器名称: {name}")
        if cid:
            lines.append(f"容器ID: {cid}")
        if img:
            lines.append(f"镜像: {img}")
        if dact:
            lines.append(f"引擎动作: {dact}")
        ec = event_data.get("exit_code")
        if ec is not None and str(ec).strip() != "":
            lines.append(f"退出码: {ec}")
        return "\n".join(lines) if lines else "（无额外详情）"

    def _batch_summary_item_lines(self, event_type: str, ed: Dict[str, Any]) -> List[str]:
        """多事件合并时，单条事件只展示关键字段（无图标，多行时每条一行）。"""
        data_raw = ed.get("data")
        data: Dict[str, Any] = data_raw if isinstance(data_raw, dict) else {}
        et = str(event_type)

        if et in ('AddUser', 'DelUser'):
            details = self._build_user_management_content(ed).splitlines()
            return [' · '.join(details)] if details else [self.EVENT_TITLES[et]]

        if et in ("LoginSucc", "LoginSucc2FA1", "LoginFail", "Logout"):
            login_bits: List[str] = []
            if ed.get("user") is not None:
                login_bits.append(f"用户名: {self._display_user(ed.get('user', ''))}")
            if ed.get("IP"):
                login_bits.append(f"IP地址: {ed.get('IP')}")
            if ed.get("via"):
                login_bits.append(f"认证: {ed.get('via')}")
            return [" · ".join(login_bits)] if login_bits else [et]

        if et in ("SSH_INVALID_USER", "SSH_AUTH_FAILED", "SSH_LOGIN_SUCCESS", "SSH_DISCONNECTED"):
            parts = []
            if ed.get("user") is not None:
                parts.append(f"用户名: {self._display_user(ed.get('user', ''))}")
            if ed.get("IP"):
                parts.append(f"IP地址: {ed.get('IP')}")
            if ed.get("port"):
                parts.append(f"端口: {ed.get('port')}")
            if ed.get("reason"):
                parts.append(f"原因: {ed.get('reason')}")
            return [" · ".join(parts)] if parts else [et]

        if et == "SSH_OPEN_TIMEOUT":
            remind = ed.get("remind_minutes", "")
            elapsed = ed.get("elapsed_minutes", "")
            bits = []
            if remind != "" and remind is not None:
                bits.append(f"阈值 {remind} 分钟")
            if elapsed != "" and elapsed is not None:
                bits.append(f"已开约 {elapsed} 分钟")
            return [" · ".join(bits)] if bits else ["SSH开启超时"]

        if et == "APP_CRASH":
            name = data.get("DISPLAY_NAME") or data.get("APP_NAME")
            return [f"应用名称: {name}"] if name else ["应用: （未知）"]

        if et == "APP_UPDATE_FAILED":
            name = data.get("DISPLAY_NAME") or data.get("APP_NAME")
            return [f"应用名称: {name}"] if name else ["应用更新失败"]

        if et in (
            "APP_STARTED",
            "APP_STOPPED",
            "APP_UPDATED",
            "APP_INSTALLED",
            "APP_AUTO_STARTED",
            "APP_UNINSTALLED",
        ):
            name = data.get("DISPLAY_NAME") or data.get("APP_NAME")
            return [f"应用名称: {name}"] if name else [et]

        if et in (
            "APP_START_FAILED_LOCAL_APP_RUN_EXCEPTION",
            "APP_AUTO_START_FAILED_DOCKER_NOT_AVAILABLE",
        ):
            name = data.get("DISPLAY_NAME") or data.get("APP_NAME")
            return [f"应用名称: {name}"] if name else [et]

        if et == "CPU_USAGE_ALARM":
            th = data.get("THRESHOLD", ed.get("threshold", ""))
            usage = ed.get("cpu_usage", data.get("USAGE", data.get("usage", "")))
            cpu_bits: List[str] = []
            if usage != "" and usage is not None:
                cpu_bits.append(f"当前使用率: {usage}%")
            if th != "" and th is not None:
                cpu_bits.append(f"使用率阈值: {th}%")
            tops = ed.get("top_cpu_processes") or data.get("top_cpu_processes") or []
            if tops:
                try:
                    from src.utils.cpu_top import format_top_cpu_short
                except ImportError:
                    from utils.cpu_top import format_top_cpu_short  # type: ignore
                short = format_top_cpu_short(tops if isinstance(tops, list) else [])
                if short:
                    cpu_bits.append(f"Top: {short}")
            return [" · ".join(cpu_bits)] if cpu_bits else ["CPU使用率告警"]

        if et == "CPU_USAGE_RESTORED":
            th = data.get("THRESHOLD", ed.get("threshold", ""))
            usage = ed.get("cpu_usage", "")
            cpu_bits2: List[str] = []
            if usage != "" and usage is not None:
                cpu_bits2.append(f"当前使用率: {usage}%")
            if th != "" and th is not None:
                cpu_bits2.append(f"阈值: {th}%")
            return [" · ".join(cpu_bits2)] if cpu_bits2 else ["CPU使用率已恢复"]

        if et == "MEMORY_USAGE_ALARM":
            th = data.get("THRESHOLD", ed.get("threshold", ""))
            usage = ed.get("memory_usage", data.get("USAGE", data.get("usage", "")))
            mem_bits: List[str] = []
            if usage != "" and usage is not None:
                mem_bits.append(f"当前使用率: {usage}%")
            if th != "" and th is not None:
                mem_bits.append(f"使用率阈值: {th}%")
            return [" · ".join(mem_bits)] if mem_bits else ["内存使用率告警"]

        if et == "MEMORY_USAGE_RESTORED":
            th = data.get("THRESHOLD", ed.get("threshold", ""))
            usage = ed.get("memory_usage", "")
            mem_bits2: List[str] = []
            if usage != "" and usage is not None:
                mem_bits2.append(f"当前使用率: {usage}%")
            if th != "" and th is not None:
                mem_bits2.append(f"阈值: {th}%")
            return [" · ".join(mem_bits2)] if mem_bits2 else ["内存使用率已恢复"]

        if et == "CPU_TEMPERATURE_ALARM":
            th = data.get("THRESHOLD", ed.get("threshold", 0))
            return [f"温度阈值: {th}°C"]

        if et in ("DiskWakeup", "DiskSpindown"):
            d = ed.get("disk", "")
            if not d:
                return ["磁盘事件"]
            bits = [d]
            if ed.get("model"):
                bits.append(str(ed.get("model")))
            if ed.get("serial"):
                bits.append(str(ed.get("serial")))
            return [f"磁盘: {' / '.join(bits)}"]

        if et == "FoundDisk":
            out: List[str] = []
            if ed.get("name"):
                out.append(f"设备名称: {ed.get('name')}")
            if ed.get("model"):
                out.append(f"型号: {ed.get('model')}")
            return out or ["发现新硬盘"]

        if et == "STORAGE_DEGRADED":
            vol = ed.get("volume", ed.get("VOL"))
            if vol is not None and str(vol).strip() != "":
                return [f"存储空间{vol}已降级"]
            return ["存储空间降级"]

        if et == "DISK_IO_ERR":
            dev, model, sn, cnt = normalize_disk_io_payload(ed)
            lines = []
            if dev:
                lines.append(f"设备: {dev}")
            if model:
                lines.append(f"型号: {model}")
            if sn:
                lines.append(f"序列号: {sn}")
            if cnt != "" and cnt is not None:
                lines.append(f"错误次数: {cnt}")
            tpl = (ed.get("template") or "").strip()
            if tpl:
                lines.append(f"模板: {tpl}")
            return lines or ["磁盘IO错误"]

        if et in ("BACKUP_TASK_SUCCESS", "BACKUP_TASK_FAILED", "BACKUP_TASK_PARTIAL_SUCCESS"):
            backup_lines: List[str] = []
            if ed.get("task_name"):
                backup_lines.append(f"任务: {ed.get('task_name')}")
            if ed.get("operation_id") is not None:
                backup_lines.append(f"执行ID: {ed.get('operation_id')}")
            if ed.get("actual_count") is not None or ed.get("files_count") is not None:
                backup_lines.append(f"传输: {ed.get('actual_count', 0)}/{ed.get('files_count', 0)}")
            if int(ed.get("error_code") or 0) != 0:
                backup_lines.append(f"错误码: {ed.get('error_code')}")
            return [" · ".join(backup_lines)] if backup_lines else [et]

        if et in ("SCHEDULER_TASK_SUCCESS", "SCHEDULER_TASK_FAILED", "SCHEDULER_TASK_CONDITION_FAILED"):
            sched_lines: List[str] = []
            if ed.get("task_name"):
                sched_lines.append(f"任务: {ed.get('task_name')}")
            if ed.get("trigger_reason_label"):
                sched_lines.append(str(ed.get("trigger_reason_label")))
            if ed.get("duration"):
                sched_lines.append(f"耗时: {ed.get('duration')}")
            return [" · ".join(sched_lines)] if sched_lines else [et]

        if et in DOCKER_CONTAINER_EVENT_TYPES:
            bits: List[str] = []
            if ed.get("container_name"):
                bits.append(str(ed.get("container_name")))
            elif ed.get("container_id"):
                bits.append(str(ed.get("container_id")))
            if ed.get("image"):
                bits.append(str(ed.get("image")))
            if ed.get("exit_code") is not None and str(ed.get("exit_code")).strip() != "":
                bits.append(f"exit={ed.get('exit_code')}")
            return [" · ".join(bits)] if bits else [et]

        if et in ("UPS_ONBATT", "UPS_ONBATT_LOWBATT"):
            ups_bits: List[str] = []
            if ed.get("battery") is not None:
                ups_bits.append(f"电量: {ed.get('battery')}%")
            if ed.get("load") is not None:
                ups_bits.append(f"负载: {ed.get('load')}%")
            return [" · ".join(ups_bits)] if ups_bits else [et]

        if et == "UPS_ONLINE":
            if ed.get("battery") is not None:
                return [f"电量: {ed.get('battery')}%"]
            return [et]

        if et in ("UPS_ENABLE", "UPS_DISABLE"):
            un = data.get("USERNAME", "")
            return [f"用户: {un}"] if un else [et]

        if et in {"SHUTDOWN_VM", "STATUS_RUNNING_VM", "DESTROY_VM"} or ("VM" in et.upper()):
            vm = data.get("VM_TITLE", data.get("vm_title", ""))
            user = ed.get("user") or data.get("USER_NAME", "")
            lines = []
            if vm:
                lines.append(f"虚拟机: {vm}")
            if user:
                lines.append(f"用户: {user}")
            return lines or [et]

        if et in {
            "ARCHIVING_SUCCESS",
            "DeleteFile",
            "MovetoTrashbin",
            "SHARE_EVENTID_DEL",
            "SHARE_EVENTID_PUT",
            "WEBDAV_ENABLED",
            "WEBDAV_DISABLED",
            "SAMBA_ENABLED",
            "SAMBA_DISABLED",
            "DLNA_ENABLED",
            "DLNA_DISABLED",
            "FTP_ENABLED",
            "FTP_DISABLED",
            "NFS_ENABLED",
            "NFS_DISABLED",
            "SSH_ENABLED",
            "SSH_DISABLED",
            "FW_ENABLE",
            "FW_DISABLE",
            "SECURITY_PORTCHANGED",
        }:
            user = ed.get("user") or data.get("USER_NAME", "")
            if user:
                return [f"用户: {user}"]
            if ed.get("from"):
                return [f"来源: {ed.get('from')}"]
            for key in ("path", "PATH", "share_name", "SHARE_NAME", "name", "unit"):
                v = ed.get(key) or data.get(key)
                if v:
                    return [f"{key}: {v}"]
            return [et]

        if et == "WAN_IP_CHANGED":
            old_ip = ed.get("old_wan_ip") or ed.get("previous_wan_ip") or ""
            new_ip = ed.get("new_wan_ip") or ed.get("wan_ip") or ""
            if old_ip or new_ip:
                return [f"外网IP: {old_ip or '?'} → {new_ip or '?'}"]
            return ["外网IP变化"]

        if et in ("TRIM_RESOURCE_ADDED", "TRIM_SCRAPE_SUCCESS"):
            title = (ed.get("title") or data.get("title") or "").strip()
            item_type = (ed.get("item_type") or data.get("item_type") or "").strip()
            path = (ed.get("path") or data.get("path") or "").strip()
            filename = path.rsplit("/", 1)[-1] if "/" in path else path
            season_number = (
                ed.get("season_number")
                if ed.get("season_number") is not None
                else data.get("season_number")
            )
            episode_number = (
                ed.get("episode_number")
                if ed.get("episode_number") is not None
                else data.get("episode_number")
            )
            type_map = {
                "Episode": "单集",
                "Season": "季",
                "TV": "剧集",
                "Movie": "电影",
                "Video": "视频",
            }
            trim_bits: List[str] = []
            if title:
                trim_bits.append(title)
            elif filename:
                trim_bits.append(filename)
            if item_type:
                trim_bits.append(type_map.get(item_type, item_type))
            if season_number not in (None, "", 0) and episode_number not in (None, "", 0):
                trim_bits.append(f"第{season_number}季{episode_number}集")
            elif episode_number not in (None, "", 0):
                trim_bits.append(f"第{episode_number}集")
            elif season_number not in (None, "", 0):
                trim_bits.append(f"第{season_number}季")
            if filename and title and filename != title:
                trim_bits.append(filename)
            return [" · ".join(trim_bits)[:200]] if trim_bits else [et]

        if et in ("MEDIA_LOGIN_SUCC", "MEDIA_LOGOUT", "MEDIA_USER_CREATED"):
            media_bits: List[str] = []
            user = self._display_user(
                (ed.get("user") or data.get("USER_NAME") or data.get("user") or "").strip()
            )
            ip = (ed.get("IP") or data.get("ip") or "").strip()
            app_name = (ed.get("app_name") or data.get("app_name") or "").strip()
            if user:
                media_bits.append(f"用户: {user}")
            if ip:
                media_bits.append(f"IP: {ip}")
            if app_name:
                media_bits.append(f"应用: {app_name}")
            return [" · ".join(media_bits)] if media_bits else [et]

        # 通用回退
        bits: List[str] = []
        if ed.get("user") or ed.get("IP"):
            bits.append(f"{ed.get('user', '')}@{ed.get('IP', '')}".strip("@"))
        dn = data.get("DISPLAY_NAME") or data.get("APP_NAME")
        if dn:
            bits.append(str(dn))
        if ed.get("name"):
            bits.append(str(ed.get("name")))
        if ed.get("title"):
            bits.append(str(ed.get("title")))
        path_fb = ed.get("path") or data.get("path")
        if path_fb:
            bits.append(str(path_fb).rsplit("/", 1)[-1])
        if bits:
            return [" · ".join(b for b in bits if b)[:200]]
        return [et]

    def _build_poll_batch_summary_content(self, event_data: Dict[str, Any]) -> str:
        """构建轮询批量汇总内容（按类型分组并展示每条差异数据）。"""
        total = int(event_data.get('count') or 0)
        by_type_raw = event_data.get('by_type')
        by_type: Dict[str, Any] = by_type_raw if isinstance(by_type_raw, dict) else {}
        items_raw = event_data.get('items')
        items: List[Dict[str, Any]] = items_raw if isinstance(items_raw, list) else []
        grouped_events_raw_in = event_data.get('grouped_events')
        grouped_events_raw: Dict[str, Any] = grouped_events_raw_in if isinstance(grouped_events_raw_in, dict) else {}
        grouped_events: Dict[str, List[Dict[str, Any]]] = {
            str(k): v for k, v in grouped_events_raw.items() if isinstance(v, list)
        }

        lines: List[str] = []
        current_len = 0
        truncated = False
        omitted_types = 0
        omitted_items = 0

        def _append(line: str) -> bool:
            nonlocal current_len, truncated
            addition = ("" if not lines else "\n") + line
            if current_len + len(addition) > self.BATCH_MAX_CHARS:
                truncated = True
                return False
            lines.append(line)
            current_len += len(addition)
            return True

        # 优先展示按类型分组后的完整明细；无分组数据时回退到简版预览
        if grouped_events:
            sorted_types = sorted(
                grouped_events.keys(),
                key=lambda et: (-int(by_type.get(et, len(grouped_events.get(et, [])))), str(et)),
            )
            selected_types = sorted_types[: self.BATCH_MAX_TYPES]
            omitted_types = max(0, len(sorted_types) - len(selected_types))
            for ti, event_type in enumerate(selected_types):
                evs = grouped_events.get(event_type) or []
                title = self._with_title_prefix(self.EVENT_TITLES.get(str(event_type), self._fallback_event_title(str(event_type))))
                title = self._strip_batch_inner_title_prefix(title)
                title = self._strip_body_emojis(title).strip()
                if not _append(f"【{title}】"):
                    break
                shown = evs[: self.BATCH_PER_TYPE_LIMIT]
                for item in shown:
                    ed_raw = item.get('event_data')
                    ed = ed_raw if isinstance(ed_raw, dict) else {}
                    try:
                        key_lines = self._batch_summary_item_lines(str(event_type), ed)
                    except Exception:
                        brief = str(item.get('brief') or str(event_type))
                        key_lines = [self._strip_body_emojis(f"解析失败: {brief}").strip() or str(event_type)]
                    for kl in key_lines:
                        if not _append("\t" + kl):
                            break
                if len(evs) > self.BATCH_PER_TYPE_LIMIT:
                    left = len(evs) - self.BATCH_PER_TYPE_LIMIT
                    omitted_items += left
                    if not _append(f"… 该类型其余 {left} 条（可能包含异常数据）请去日志查看"):
                        break
                if ti < len(selected_types) - 1:
                    if not _append(""):
                        break
            if omitted_types > 0:
                _append(f"… 其余 {omitted_types} 类事件已省略（可能包含异常数据）请去日志查看")
        elif items:
            _append("事件预览:")
            for idx, it in enumerate(items[:8], 1):
                brief = str(it.get('brief') or it.get('event_type') or '（无摘要）')
                ts = str(it.get('timestamp') or '')
                line = f"\t{idx}. [{ts}] {brief}" if ts else f"\t{idx}. {brief}"
                if not _append(line):
                    break
            if total > len(items):
                omitted_items += total - len(items)
                _append(f"  … 其余 {total - len(items)} 条请查看日志")
        if truncated:
            _append("… 内容已截断（可能包含异常数据）请去日志查看")

        # 暴露渲染元数据，便于推送记录详情展示
        event_data["batch_render_meta"] = {
            "truncated": truncated,
            "max_chars": self.BATCH_MAX_CHARS,
            "max_types": self.BATCH_MAX_TYPES,
            "per_type_limit": self.BATCH_PER_TYPE_LIMIT,
            "omitted_types": omitted_types,
            "omitted_items": omitted_items,
        }
        return "\n".join(lines)

    def _build_disk_io_err_content(self, event_data: Dict[str, Any]) -> str:
        """构建磁盘IO错误事件内容（data 嵌套或顶层 disk/model/serial）。"""
        dev, model, sn, err_cnt = normalize_disk_io_payload(event_data)
        content = ""
        if dev:
            content += f"📛 设备: {dev}\n"
        if model:
            content += f"🔧 型号: {model}\n"
        if sn:
            content += f"🔢 序列号: {sn}\n"
        tpl = (event_data.get("template") or "").strip()
        if tpl:
            content += f"📋 模板: {tpl}\n"
        content += f"⚠️ 错误次数: {err_cnt}\n"
        return content

    def _build_ssh_content(self, event_type: str, event_data: Dict[str, Any]) -> str:
        """构建SSH相关事件内容"""
        content = ""
        if event_type == 'SSH_INVALID_USER':
            user = event_data.get('user', '')
            ip = event_data.get('IP', '')
            port = event_data.get('port', '')
            content += f"👤 用户名: {user}\n"
            content += f"📍 IP地址: {ip}\n"
            if port:
                content += f"🔌 端口: {port}\n"
        elif event_type == 'SSH_AUTH_FAILED':
            user = event_data.get('user', '')
            ip = event_data.get('IP', '')
            port = event_data.get('port', '')
            reason = event_data.get('reason', '')
            if user:
                content += f"👤 用户名: {user}\n"
            if ip:
                content += f"📍 IP地址: {ip}\n"
            if port:
                content += f"🔌 端口: {port}\n"
            if reason:
                content += f"⚠️ 失败原因: {reason}\n"
        elif event_type == 'SSH_LOGIN_SUCCESS':
            user = event_data.get('user', '')
            ip = event_data.get('IP', '')
            port = event_data.get('port', '')
            content += f"👤 用户名: {user}\n"
            content += f"📍 IP地址: {ip}\n"
            if port:
                content += f"🔌 端口: {port}\n"
        elif event_type == 'SSH_DISCONNECTED':
            user = event_data.get('user', '')
            ip = event_data.get('IP', '')
            port = event_data.get('port', '')
            content += f"👤 用户名: {user}\n"
            content += f"📍 IP地址: {ip}\n"
            if port:
                content += f"🔌 端口: {port}\n"
        return content
    
    def _build_disk_wakeup_content(self, event_data: Dict[str, Any]) -> str:
        """构建单个磁盘唤醒事件内容"""
        content = ""
        
        if disk := event_data.get('disk', ''):
            content += f"📛 磁盘设备: {disk}\n"
        
        if model := event_data.get('model', ''):
            content += f"🔧 硬盘型号: {model}\n"
        
        if serial := event_data.get('serial', ''):
            content += f"🔢 序列号: {serial}\n"
        
        return content
    
    def _build_disk_spindown_content(self, event_data: Dict[str, Any]) -> str:
        """构建单个磁盘休眠事件内容"""
        content = ""
        
        if disk := event_data.get('disk', ''):
            content += f"📛 磁盘设备: {disk}\n"
        
        if model := event_data.get('model', ''):
            content += f"🔧 硬盘型号: {model}\n"
        
        if serial := event_data.get('serial', ''):
            content += f"🔢 序列号: {serial}\n"
        
        return content
    
    def _format_disk_fallback(self, disk_info: Dict[str, Any]) -> str:
        """当 disk/model/serial 都为空时，从 full_event_data 或 data 中拼一条可读摘要（支持飞牛顶层 template/user/model/serial）"""
        raw = disk_info.get('full_event_data') or disk_info.get('data')
        if not isinstance(raw, dict):
            return ""
        # 优先从 data 子段取，否则用顶层（飞牛格式：template, user, model, serial 在顶层）
        data = raw.get('data') if isinstance(raw.get('data'), dict) else raw
        if not isinstance(data, dict):
            return ""
        parts = []
        for key in ('disk', 'device', 'path', 'name', 'DEVICE', 'DISK', 'deviceName', 'dev'):
            if key in data and data[key]:
                v = data[key]
                if isinstance(v, dict):
                    v = v.get('path') or v.get('device') or v.get('name') or str(v)[:80]
                parts.append(f"设备: {v}")
                break
        for key in ('model', 'MODEL', 'Model', 'modelName'):
            if key in data and data[key]:
                parts.append(f"型号: {data[key]}")
                break
        for key in ('serial', 'SERIAL', 'Serial', 'sn', 'SN', 'serialNumber'):
            if key in data and data[key]:
                parts.append(f"序列号: {data[key]}")
                break
        if parts:
            return " ".join(parts)
        # 无标准字段时，列出 data 中部分键值便于排查
        skip = {'raw', 'datetime', 'eventId', 'level', 'from', 'template', 'cat'}
        extra = [f"{k}: {v}" for k, v in list(data.items())[:5] if k not in skip and v]
        if extra:
            return "原始: " + ", ".join(extra)[:120]
        return ""

    def _build_merged_disk_wakeup_content(self, event_data: Dict[str, Any]) -> str:
        """构建合并磁盘唤醒事件内容"""
        content = ""
        
        merged_disks = event_data.get('merged_disks', [])
        for i, disk_info in enumerate(merged_disks, 1):
            content += f"磁盘 #{i}:\n"
            disk = disk_info.get('disk', '') or ''
            model = disk_info.get('model', '') or ''
            serial = disk_info.get('serial', '') or ''
            if not (disk or model or serial) and isinstance(disk_info.get('full_event_data'), dict):
                raw = disk_info['full_event_data']
                model = model or raw.get('model') or raw.get('MODEL') or raw.get('Model') or ''
                serial = serial or raw.get('serial') or raw.get('SERIAL') or raw.get('Serial') or raw.get('sn') or raw.get('SN') or ''
                disk = disk or raw.get('disk') or raw.get('device') or raw.get('dev') or ''
            if disk:
                content += f"  📛 磁盘设备: {disk}\n"
            if model:
                content += f"  🔧 硬盘型号: {model}\n"
            if serial:
                content += f"  🔢 序列号: {serial}\n"
            if not (disk or model or serial):
                fallback = self._format_disk_fallback(disk_info)
                if fallback:
                    content += f"  {fallback}\n"
                else:
                    content += "  （未解析到磁盘详情，请查看系统日志）\n"
            if i < len(merged_disks):
                content += "\n"
        
        return content
    
    def _build_merged_disk_spindown_content(self, event_data: Dict[str, Any]) -> str:
        """构建合并磁盘休眠事件内容"""
        content = ""
        
        merged_disks = event_data.get('merged_disks', [])
        for i, disk_info in enumerate(merged_disks, 1):
            content += f"磁盘 #{i}:\n"
            disk = disk_info.get('disk', '') or ''
            model = disk_info.get('model', '') or ''
            serial = disk_info.get('serial', '') or ''
            if not (disk or model or serial) and isinstance(disk_info.get('full_event_data'), dict):
                raw = disk_info['full_event_data']
                model = model or raw.get('model') or raw.get('MODEL') or raw.get('Model') or ''
                serial = serial or raw.get('serial') or raw.get('SERIAL') or raw.get('Serial') or raw.get('sn') or raw.get('SN') or ''
                disk = disk or raw.get('disk') or raw.get('device') or raw.get('dev') or ''
            if disk:
                content += f"  📛 磁盘设备: {disk}\n"
            if model:
                content += f"  🔧 硬盘型号: {model}\n"
            if serial:
                content += f"  🔢 序列号: {serial}\n"
            if not (disk or model or serial):
                fallback = self._format_disk_fallback(disk_info)
                if fallback:
                    content += f"  {fallback}\n"
                else:
                    content += "  （未解析到磁盘详情，请查看系统日志）\n"
            if i < len(merged_disks):
                content += "\n"
        
        return content
    
    def _build_app_lifecycle_content(self, event_data: Dict[str, Any]) -> str:
        """构建应用生命周期事件内容（APP_STARTED/STOPPED/UPDATED 等，与 APP_CRASH 同结构）"""
        return self._build_app_crash_content(event_data)

    def _build_app_crash_content(self, event_data: Dict[str, Any]) -> str:
        """构建应用崩溃事件内容"""
        content = ""
        data = event_data.get('data', {})
        
        if app_name := data.get('DISPLAY_NAME', data.get('APP_NAME', '')):
            content += f"📱 应用名称: {app_name}\n"
        
        if app_id := data.get('APP_ID', ''):
            content += f"🆔 应用ID: {app_id}\n"
        
        if from_src := event_data.get('from', ''):
            content += f"📦 来源模块: {from_src}\n"
        
        return content
    
    def _build_app_update_failed_content(self, event_data: Dict[str, Any]) -> str:
        """构建应用更新失败事件内容"""
        content = ""
        data = event_data.get('data', {})
        
        if app_name := data.get('DISPLAY_NAME', data.get('APP_NAME', '')):
            content += f"📱 应用名称: {app_name}\n"
        
        if app_id := data.get('APP_ID', ''):
            content += f"🆔 应用ID: {app_id}\n"
        
        if from_src := event_data.get('from', ''):
            content += f"📦 来源模块: {from_src}\n"
        
        return content

    def _build_app_start_failed_content(self, event_data: Dict[str, Any]) -> str:
        """构建应用启动失败（本地运行异常）事件内容"""
        return self._build_app_crash_content(event_data)

    def _build_app_auto_start_failed_content(self, event_data: Dict[str, Any]) -> str:
        """构建应用自启动失败（Docker 不可用）事件内容"""
        content = self._build_app_crash_content(event_data)
        content += "⚠️ 原因: Docker 服务不可用\n"
        return content

    def _build_cpu_usage_alarm_content(self, event_data: Dict[str, Any]) -> str:
        """构建 CPU 使用率告警内容（parameter 格式: data.THRESHOLD；可选 top_cpu_processes）"""
        content = ""
        data = event_data.get('data', {})
        threshold = data.get('THRESHOLD', 0)
        content += f"📊 使用率阈值: {threshold}%\n"
        tops = event_data.get("top_cpu_processes") or data.get("top_cpu_processes") or []
        if tops:
            try:
                from src.utils.cpu_top import format_top_cpu_lines
            except ImportError:
                from utils.cpu_top import format_top_cpu_lines  # type: ignore
            top_text = format_top_cpu_lines(tops if isinstance(tops, list) else [])
            if top_text:
                content += top_text + "\n"
        return content

    def _build_cpu_usage_restored_content(self, event_data: Dict[str, Any]) -> str:
        """构建 CPU 使用率恢复内容（parameter 格式: data.THRESHOLD）"""
        content = ""
        data = event_data.get('data', {})
        threshold = data.get('THRESHOLD', 0)
        content += f"✅ 使用率已恢复至阈值 {threshold}% 以下\n"
        return content

    def _build_memory_usage_alarm_content(self, event_data: Dict[str, Any]) -> str:
        """构建内存使用率告警内容（parameter: data.THRESHOLD）"""
        data = event_data.get('data', {})
        threshold = data.get('THRESHOLD', 0)
        return f"📊 内存使用率阈值: {threshold}%\n"

    def _build_memory_usage_restored_content(self, event_data: Dict[str, Any]) -> str:
        """构建内存使用率恢复内容（parameter: data.THRESHOLD）"""
        data = event_data.get('data', {})
        threshold = data.get('THRESHOLD', 0)
        return f"✅ 内存使用率已恢复至阈值 {threshold}% 以下\n"

    def _build_cpu_temperature_alarm_content(self, event_data: Dict[str, Any]) -> str:
        """构建 CPU 温度告警内容"""
        content = ""
        data = event_data.get('data', {})
        threshold = data.get('THRESHOLD', 0)
        content += f"🌡️ 温度阈值: {threshold}°C\n"
        return content
    
    def _build_ups_onbatt_content(self, event_data: Dict[str, Any]) -> str:
        """构建UPS切换到电池供电事件内容"""
        content = ""
        
        content += f"🔋 UPS状态: 切换到电池供电\n"
        content += f"⚠️ 请注意电池电量\n"
        
        return content
    
    def _build_ups_onbatt_lowbatt_content(self, event_data: Dict[str, Any]) -> str:
        """构建UPS电池电量低警告事件内容"""
        content = ""
        
        content += f"🔋 UPS状态: 电池供电模式，电量低警告\n"
        content += f"🚨 电池电量不足，请尽快恢复市电供应\n"
        
        return content
    
    def _build_ups_online_content(self, event_data: Dict[str, Any]) -> str:
        """构建UPS切换到市电供电事件内容"""
        content = ""

        content += f"🔌 UPS状态: 切换到市电供电模式\n"
        content += f"✅ 电力供应恢复正常\n"

        return content

    def _build_ups_enable_disable_content(self, event_type: str, event_data: Dict[str, Any]) -> str:
        """构建开启/关闭 UPS 支持事件内容（parameter 含 data.USERNAME, from）"""
        content = ""
        data = event_data.get('data', {})
        if username := data.get('USERNAME', ''):
            content += f"👤 操作用户: {username}\n"
        if from_src := event_data.get('from', ''):
            content += f"📦 来源: {from_src}\n"
        return content
    
    def _build_system_content(self, event_type: str, event_data: Dict[str, Any], message: str) -> str:
        """构建系统事件消息内容"""
        content = f"{message}\n"
        
        # 添加简化的时间信息（正文不保留时钟类符号）
        content += f"\n{display_now_str()}"
        
        return self._strip_body_emojis(content)

    def _build_minimal_system_one_line(self, event_type: str, message: str) -> str:
        """极简模式下系统通知一行文案。"""
        prefix = (self.title_prefix or "").strip()
        action_map = {
            "APP_START": "监控启动",
            "APP_STOP": "监控停止",
            "APP_ERROR": "监控异常",
            "DND_SUMMARY": "勿扰汇总",
            "STARTUP_QUIET_SUMMARY": "开机静默期汇总",
            "TEST_PUSH": "测试推送",
        }
        action = action_map.get(event_type, event_type)
        msg = (message or "").strip().replace("\n", " ")
        body = f"{action} {msg}".strip()
        if prefix:
            return f"{prefix}-{body}"
        return body
    
    def _build_bark_message(self, event_type: str, event_data: Dict[str, Any], 
                           timestamp: str, raw_log: str) -> MultiPlatformMessage:
        """构建Bark消息。标题通过 URL 单独传，正文不再重复包含标题，避免推送时标题显示两次。"""
        message = self._build_message(event_type, event_data, timestamp, raw_log)
        return MultiPlatformMessage(title=message.title, content=message.content)
    
    def send_system_notification(self, event_type: str, message: str, additional_info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        发送系统事件通知
        
        Args:
            event_type: 事件类型 ('APP_START', 'APP_STOP', 'APP_ERROR', 'DND_SUMMARY')
            message: 详细消息
            additional_info: 额外信息字典
            
        Returns:
            dict: success、success_count、fail_count、channel_results（每渠道发送明细）；
            去重跳过时有 skipped=\"duplicate\"，channel_results 为空。
        """
        self.logger.debug(f"准备发送系统事件通知: {event_type}")
        
        # 构建事件数据
        event_data = {
            'message': message,
            'timestamp': display_now_str(),
            'hostname': additional_info.get('hostname', '') if additional_info else '',
            'version': additional_info.get('version', '1.0') if additional_info else '1.0',
        }
        
        # 生成事件指纹
        event_fingerprint = self._generate_system_fingerprint(event_type, event_data)
        
        # 检查去重
        if not self._reserve_fingerprint(event_fingerprint):
            self.logger.debug(f"跳过重复系统事件: {event_type}")
            return {
                "success": False,
                "success_count": 0,
                "fail_count": 0,
                "channel_results": [],
                "skipped": "duplicate",
            }

        # 构建消息（勿扰汇总始终完整文案）
        if self._minimal_push_effective() and event_type != "DND_SUMMARY":
            one_line = self._build_minimal_system_one_line(event_type, message)
            multi_msg = MultiPlatformMessage(title=one_line, content="")
        else:
            title = self._with_title_prefix(
                self.EVENT_TITLES.get(event_type, self._fallback_event_title(event_type))
            )
            content = self._build_system_content(event_type, event_data, message)
            multi_msg = MultiPlatformMessage(title=title, content=content)
        
        results: List[bool] = []
        channel_results: List[Dict[str, Any]] = []
        if self.wechat_webhook_url:
            ok, cr = self._send_to_wechat(multi_msg)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("企业微信系统通知: %s", cr)
        if self.dingtalk_webhook_url:
            ok, cr = self._send_to_dingtalk(multi_msg)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("钉钉系统通知: %s", cr)
        if self.feishu_webhook_url:
            ok, cr = self._send_to_feishu(multi_msg)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("飞书系统通知: %s", cr)
        if self.bark_url:
            ok, cr = self._send_to_bark(multi_msg)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("Bark系统通知: %s", cr)
        if self.pushplus_params:
            ok, cr = self._send_to_pushplus(multi_msg)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("PushPlus系统通知: %s", cr)
        if self.magic_push_params:
            ok, cr = self._send_to_magic_push(multi_msg)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("魔法推送系统通知: %s", cr)
        if self.smtp_params:
            ok, cr = self._send_to_smtp(multi_msg)
            results.append(ok)
            channel_results.append(cr)
            self.logger.debug("SMTP邮件系统通知: %s", cr)
        self._send_to_extra_channels(multi_msg, results, channel_results)
        success_count = sum(cr.get("success_count", int(bool(cr.get("success")))) for cr in channel_results)
        fail_count = sum(cr.get("fail_count", int(not cr.get("success"))) for cr in channel_results)
        any_ok = bool(results and success_count > 0)
        if any_ok:
            self._mark_fingerprint_sent(event_fingerprint)
            self._record_send_result(True)
            self.logger.info(f"系统事件通知发送成功: {event_type}")
        else:
            self._release_fingerprint(event_fingerprint)
            self._record_send_result(False)
            self.logger.warning(f"系统事件通知发送失败: {event_type}")
        return {
            "success": any_ok,
            "success_count": success_count,
            "fail_count": fail_count,
            "channel_results": channel_results,
        }
    
    def _generate_system_fingerprint(self, event_type: str, event_data: Dict[str, Any]) -> str:
        """生成系统事件指纹（用于去重）"""
        # 根据事件类型生成不同的指纹
        if event_type == 'APP_START':
            # 启动事件：按小时去重
            hour_window = int(time.time() / 3600)
            key = f"{event_type}_{hour_window}"
        elif event_type == 'APP_STOP':
            # 停止事件：按分钟去重
            minute_window = int(time.time() / 60)
            key = f"{event_type}_{minute_window}"
        elif event_type == 'APP_ERROR':
            # 错误事件：按5分钟去重
            window = int(time.time() / 300)  # 5分钟窗口
            key = f"{event_type}_{window}"
        elif event_type == 'TEST_PUSH':
            # 测试推送：每次发送独立，不去重
            key = f"TEST_PUSH_{time.time()}"
        elif event_type == 'DND_SUMMARY':
            # 汇总正文和发送状态共用事件类型，但不能互相去重。
            key = f"DND_SUMMARY_{int(time.time() / 60)}_{event_data.get('message', '')}"
        elif event_type == 'STARTUP_QUIET_SUMMARY':
            # 同一次静默期只发一条；重复调用按分钟 + 正文去重
            key = f"STARTUP_QUIET_SUMMARY_{int(time.time() / 60)}_{event_data.get('message', '')}"
        else:
            # 其他事件：按分钟去重
            minute_window = int(time.time() / 60)
            key = f"sys_{event_type}_{minute_window}"
        
        # 使用MD5生成固定长度的指纹
        return hashlib.md5(key.encode()).hexdigest()
    
    def cleanup_cache(self):
        """清理过期的缓存"""
        current_time = time.time()
        with self._dedup_lock:
            expired_keys = [key for key, ts in self.sent_events.items()
                            if current_time - ts > self.dedup_window * 2]
            for key in expired_keys:
                del self.sent_events[key]
        
        if expired_keys:
            self.logger.debug(f"清理了 {len(expired_keys)} 个过期缓存")
    
    def get_stats(self) -> Dict[str, Any]:
        """获取统计信息"""
        pool_stats = self.connection_pool.get_stats()
        
        return {
            **pool_stats,
            'cache_size': len(self.sent_events),
            'dedup_window': self.dedup_window,
            'has_wechat_webhook': bool(self.wechat_webhook_url),
            'has_dingtalk_webhook': bool(self.dingtalk_webhook_url),
            'has_feishu_webhook': bool(self.feishu_webhook_url),
            'disk_wakeup_cache_size': len(self.disk_wakeup_cache),
            'disk_spindown_cache_size': len(self.disk_spindown_cache),
            'merge_window': self.merge_window,
            'wechat_webhook_url': self.wechat_webhook_url[:50] + '...' 
                if len(self.wechat_webhook_url) > 50 else self.wechat_webhook_url,
            'dingtalk_webhook_url': self.dingtalk_webhook_url[:50] + '...' 
                if len(self.dingtalk_webhook_url) > 50 else self.dingtalk_webhook_url,
            'feishu_webhook_url': self.feishu_webhook_url[:50] + '...' 
                if len(self.feishu_webhook_url) > 50 else self.feishu_webhook_url
        }
    
    def close(self):
        """关闭通知器"""
        self.logger.debug("正在关闭多平台通知器...")

        # 设置停止标志
        self._stop_flag = True

        # 刷新所有待发送的磁盘事件
        self._flush_pending_disk_events()

        # 等待定时器线程结束
        if hasattr(self, 'timer_thread') and self.timer_thread.is_alive():
            self.timer_thread.join(timeout=10)

        # 关闭连接池
        self.connection_pool.close()

        # 清理缓存
        self.cleanup_cache()

        self.logger.debug("多平台通知器已关闭")

    def _take_disk_events(self, before_window=None):
        pending = []
        with self._cache_lock:
            for event_type, cache in (("DiskWakeup", self.disk_wakeup_cache), ("DiskSpindown", self.disk_spindown_cache)):
                for window in sorted(cache):
                    if before_window is None or window < before_window:
                        events = cache.pop(window)
                        if events:
                            pending.append((event_type, window, events))
        return pending

    def _flush_pending_disk_events(self):
        """刷新所有待发送的磁盘事件"""
        try:
            for event_type, window, events in self._take_disk_events():
                self.logger.info("刷新待发送的磁盘事件: %s %s 个", event_type, len(events))
                self._send_merged_disk_event(event_type, events, window)
        except Exception as e:
            self.logger.error(f"刷新待发送事件时出错: {e}", exc_info=True)
