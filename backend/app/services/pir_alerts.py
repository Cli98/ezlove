"""识别旧版按本地活动时间推算小时数的红外提醒。"""

from sqlalchemy import and_, func, or_

from app.models.alert import Alert


def legacy_pir_alert_predicate():
    """只匹配旧规则产生的时长文案，保留新规则及其他设备提醒。"""
    rule = func.coalesce(Alert.trigger_rule, "")
    return and_(
        or_(
            and_(rule == "no_activity_trace", Alert.alert_type == "no_activity"),
            and_(rule == "stillness", Alert.alert_type == "stillness"),
        ),
        Alert.message.regexp_match(r"已超过[0-9]+小时没有活动迹象"),
    )


def non_legacy_pir_alert_clause():
    """设备当前视图和风险评分忽略旧版失效提醒。"""
    return ~legacy_pir_alert_predicate()
