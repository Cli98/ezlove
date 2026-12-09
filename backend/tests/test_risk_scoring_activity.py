"""风险评分只把真实活动事件计入最后活跃时间。"""

from datetime import datetime, timedelta

import pytest

from app.models.community_event import CommunityEvent
from app.models.alert import Alert
from app.services.risk_scoring import calculate_risk_score
from tests.helpers import create_community, create_community_elder, create_user


pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest.mark.parametrize(
    ("event_type", "source"),
    [
        ("motion_end", "device"),
        ("absent", "device"),
        ("visit", "alert"),
    ],
)
async def test_non_activity_event_does_not_reset_risk_inactive_hours(
    db, event_type, source
):
    community = await create_community(db)
    elder = await create_user(db, f"risk-{event_type}-{source}", role="elder")
    elder_record = await create_community_elder(db, community.id, elder.id)
    last_activity_at = datetime.now() - timedelta(hours=48)
    db.add_all([
        CommunityEvent(
            community_id=community.id,
            elder_id=elder.id,
            event_type="motion_start",
            source="device",
            created_at=last_activity_at,
        ),
        CommunityEvent(
            community_id=community.id,
            elder_id=elder.id,
            event_type=event_type,
            source=source,
            created_at=datetime.now() - timedelta(minutes=2),
        ),
    ])
    await db.commit()

    details = (await calculate_risk_score(db, elder_record))["risk_details"]

    assert details["last_active"]["score"] == 100
    assert 47 <= details["last_active"]["hours_inactive"] <= 49


async def test_motion_start_resets_risk_inactive_hours(db):
    community = await create_community(db)
    elder = await create_user(db, "risk-motion-start", role="elder")
    elder_record = await create_community_elder(db, community.id, elder.id)
    db.add(CommunityEvent(
        community_id=community.id,
        elder_id=elder.id,
        event_type="motion_start",
        source="device",
        created_at=datetime.now() - timedelta(minutes=2),
    ))
    await db.commit()

    details = (await calculate_risk_score(db, elder_record))["risk_details"]

    assert details["last_active"]["score"] == 0
    assert 0 <= details["last_active"]["hours_inactive"] <= 1


async def test_legacy_pir_alerts_do_not_inflate_risk_density(db):
    community = await create_community(db)
    elder = await create_user(db, "risk-legacy-pir", role="elder")
    elder_record = await create_community_elder(db, community.id, elder.id)
    messages = [
        ("no_activity", "no_activity_trace", "王奶奶 已超过748小时没有活动迹象，建议电话或上门问候"),
        ("stillness", "stillness", "王奶奶 已超过3小时没有活动迹象，可能存在跌倒风险"),
        ("no_activity", "no_activity_trace", "王奶奶家的红外设备报告探测区域暂无活动"),
        ("no_outing", "no_outing", "王奶奶 已超过24小时没有活动迹象"),
        ("no_activity", None, "王奶奶 已超过24小时没有活动迹象"),
    ]
    db.add_all([
        Alert(
            elder_id=elder.id, community_id=community.id,
            alert_type=alert_type, alert_level="info", message=message,
            trigger_rule=rule, created_at=datetime.now() - timedelta(days=1),
        )
        for alert_type, rule, message in messages
    ])
    await db.commit()

    details = (await calculate_risk_score(db, elder_record))["risk_details"]
    assert details["alert_density"]["count_30d"] == 3
