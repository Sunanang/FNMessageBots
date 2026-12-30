"""
Web API 辅助函数：请求参数解析、测试通知器构建。
"""

from __future__ import annotations

from notifier.multi_platform_notifier import MultiPlatformNotifier

from web.config_store import title_prefix_from_dict


def build_notifier_from_raw(raw: dict) -> MultiPlatformNotifier:
    """按当前原始配置构建通知器（用于测试推送）。"""
    return MultiPlatformNotifier(
        wechat_webhook_url=raw.get("wechat_webhook_url", ""),
        dingtalk_webhook_url=raw.get("dingtalk_webhook_url", ""),
        feishu_webhook_url=raw.get("feishu_webhook_url", ""),
        feishu_payload_template=raw.get("feishu_payload_template", ""),
        bark_url=raw.get("bark_url", ""),
        bark_icon=raw.get("bark_icon", "") or "",
        pushplus_params=raw.get("pushplus_params", ""),
        magic_push_params=raw.get("magic_push_params", "") or "",
        smtp_params=raw.get("smtp_params", "") or "",
        wecom_app_params=raw.get("wecom_app_params", "") or "",
        webhook_params=raw.get("webhook_params", "") or "",
        meow_params=raw.get("meow_params", "") or "",
        title_prefix=title_prefix_from_dict(raw),
        minimal_push_enabled=bool(raw.get("minimal_push_enabled", False)),
        poll_batch_summary_enabled=bool(raw.get("poll_batch_summary_enabled", False)),
        message_templates=raw.get("message_templates"),
        user_lookup_db_path=str(raw.get("trim_media_db_path", "") or ""),
        activity_user_lookup_db_path=str(raw.get("trim_activity_db_path", "") or ""),
        logger_user_lookup_db_path=str(raw.get("logger_db_path", "") or ""),
        dedup_window=int(raw.get("dedup_window", 300)),
        pool_size=int(raw.get("http_pool_size", 10)),
        retries=int(raw.get("http_retry_count", 3)),
        timeout=int(raw.get("http_timeout", 10)),
    )


def parse_success_filter(success_param: str):
    """解析查询参数 success：true/1, false/0, 其他为 None。"""
    if success_param in ("1", "true"):
        return True
    if success_param in ("0", "false"):
        return False
    return None

