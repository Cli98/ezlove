"""社区端设备监控与安全曲线用例。

覆盖：平台客户端凭证加载（env 优先/文件兜底/缺失降级）、状态解析、mocked 全流程、
设备列表社区过滤、未绑定设备 fallback 可见性、详情跨社区 404、ICCID 脱敏、
风险快照历史端点（含天数过滤与跨社区 404）。
"""
import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.config import settings
from app.models.alert import Alert
from app.models.community_event import CommunityEvent
from app.models.risk_snapshot import RiskScoreSnapshot
from app.services import nbiot, phchn_open_api

from tests.helpers import (
    create_alert,
    create_community,
    create_community_elder,
    create_user,
    create_worker,
    worker_headers,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

BUTTON_SN = "869978086196018"
PIR_SN = "869978086196026"


@pytest.fixture(autouse=True)
def _reset_platform_caches(monkeypatch):
    """隔离平台客户端缓存与真实凭证文件（env 空 + 默认文件路径由各用例自控）。"""
    monkeypatch.setattr(settings, "PHCHN_APP_ID", "")
    monkeypatch.setattr(settings, "PHCHN_APP_SECRET", "")
    monkeypatch.setattr(settings, "PHCHN_PLATFORM_FILE", "")
    phchn_open_api.reset_caches()
    yield
    phchn_open_api.reset_caches()


def _stub_status(sn: str, **overrides) -> dict:
    base = {
        "available": True,
        "reason": None,
        "sn": sn,
        "platform_status": 1,
        "status_label": "在线",
        "last_online_time": None,
        "platform_device_id": None,
        "device_name": None,
        "model": None,
        "attributes": {"signal": 5, "battery": 1, "voltage": 3000, "iccid": None},
        "attributes_updated_at": None,
    }
    base.update(overrides)
    return base


def _fake_fetch_many(monkeypatch, single=None):
    async def _many(sns, use_cache=True):
        return {sn: (single(sn) if single else _stub_status(sn)) for sn in sns}

    monkeypatch.setattr(phchn_open_api, "fetch_devices_status", _many)


# ── 平台客户端 ──────────────────────────────────────────────


async def test_credentials_env_priority(monkeypatch):
    monkeypatch.setattr(settings, "PHCHN_APP_ID", "env-app")
    monkeypatch.setattr(settings, "PHCHN_APP_SECRET", "env-secret")
    creds = phchn_open_api.load_platform_credentials()
    assert creds == {
        "app_id": "env-app",
        "app_secret": "env-secret",
        "base_url": phchn_open_api.DEFAULT_BASE_URL,
    }


async def test_credentials_file_fallback(monkeypatch, tmp_path):
    path = tmp_path / "phchn.json"
    path.write_text(
        json.dumps({"app_id": "file-app", "app_secret": "file-secret", "base_url": "https://x/api"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "PHCHN_PLATFORM_FILE", str(path))
    creds = phchn_open_api.load_platform_credentials()
    assert creds["app_id"] == "file-app"
    assert creds["base_url"] == "https://x/api"


async def test_platform_config_file_present():
    """随包配置必须可用（防止误删导致线上设备页静默降级）。"""
    creds = phchn_open_api.load_platform_credentials()
    assert creds is not None
    assert creds["app_id"]


async def test_fetch_device_status_without_credentials(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "PHCHN_PLATFORM_FILE", str(tmp_path / "none.json"))
    status = await phchn_open_api.fetch_device_status("SN1")
    assert status["available"] is False
    assert status["reason"] == "credentials_missing"
    assert status["status_label"] == "未知"


def test_build_status_parses_properties():
    data = {
        "id": 23712,
        "productId": 22,
        "status": 1,
        "name": "张大爷-一键报警",
        "model": "PH-4GJA-01",
        "lastOnlineTime": 1792643516868,
    }
    props = {
        "signal": {"value": "5", "valueUpdateTime": 1792643517000},
        "battery": {"value": "1", "valueUpdateTime": 1792643517000},
        "voltage": {"value": "3054", "valueUpdateTime": 1792643517000},
        "heartbeat": {"value": "24", "valueUpdateTime": 1792643517000},
        "ambient_temperature": {"value": "25.7", "valueUpdateTime": 1792607230000},
        "manned_unmanned": {"value": None, "valueUpdateTime": None},
    }
    status = phchn_open_api._build_status("SN", data, props)
    assert status["available"] is True
    assert status["status_label"] == "在线"
    assert status["model"] == "PH-4GJA-01"
    assert status["last_online_time"] is not None
    assert status["attributes"]["signal"] == 5
    assert status["attributes"]["voltage"] == 3054
    assert status["attributes"]["heartbeat_hours"] == 24
    assert status["attributes"]["ambient_temperature"] == 25.7
    assert status["attributes"]["manned_unmanned"] is None
    assert status["attributes"]["manned_unmanned_updated_at"] is None
    assert status["attributes_updated_at"] is not None


def test_build_status_keeps_presence_own_report_time():
    data = {"status": 1}
    props = {
        "signal": {"value": "5", "valueUpdateTime": 1796090400000},
        "manned_unmanned": {"value": "0", "valueUpdateTime": 1796004000000},
    }

    status = phchn_open_api._build_status("SN", data, props)

    assert status["attributes"]["manned_unmanned"] == 0
    assert status["attributes"]["manned_unmanned_updated_at"] == "2026-11-30T02:00:00+00:00"
    assert status["attributes_updated_at"] != status["attributes"]["manned_unmanned_updated_at"]


async def test_fetch_device_status_mocked_flow(monkeypatch):
    async def fake_token(client, creds):
        return "tok"

    async def fake_api_get(client, creds, token, path, params):
        if path.endswith("get-by-sn"):
            return {
                "code": 0,
                "data": {"id": 9, "productId": 8, "status": 2, "name": "设备A", "model": "M", "lastOnlineTime": 1792643516868},
            }
        return {
            "code": 0,
            "data": [
                {"identifier": "status", "properties": [{"identifier": "battery", "value": "0", "valueUpdateTime": 1792643517000}]}
            ],
        }

    monkeypatch.setattr(
        phchn_open_api, "load_platform_credentials",
        lambda: {"app_id": "a", "app_secret": "s", "base_url": "http://x"},
    )
    monkeypatch.setattr(phchn_open_api, "_get_token", fake_token)
    monkeypatch.setattr(phchn_open_api, "_api_get", fake_api_get)

    status = await phchn_open_api.fetch_device_status("SN9", use_cache=False)
    assert status["available"] is True
    assert status["platform_status"] == 2
    assert status["status_label"] == "离线"
    assert status["attributes"]["battery"] == 0


# ── 设备列表与详情端点 ──────────────────────────────────────


@pytest.fixture
def registry(monkeypatch):
    # 绑定锚点为 elder_record_id（社区档案 ID）；具体值由 _two_communities_with_elders 创建档案后写入
    mapping = {
        "SN-A": {"sn": "SN-A", "device_type": 6, "label": "按钮A", "elder_record_id": ""},
        "SN-B": {"sn": "SN-B", "device_type": 12, "label": "红外B", "elder_record_id": ""},
    }
    monkeypatch.setattr(nbiot, "load_registry", lambda path=None: (mapping, ""))
    return mapping


async def _two_communities_with_elders(db, registry):
    community_a = await create_community(db, "社区A")
    community_b = await create_community(db, "社区B")
    worker_a = await create_worker(db, community_a.id, "社工A")
    worker_b = await create_worker(db, community_b.id, "社工B")
    wang = await create_user(db, "openid-wang", nickname="王奶奶")
    li = await create_user(db, "openid-li", nickname="李爷爷")
    wang_record = await create_community_elder(db, community_a.id, wang.id)
    li_record = await create_community_elder(db, community_b.id, li.id)
    registry["SN-A"]["elder_record_id"] = str(wang_record.id)
    registry["SN-B"]["elder_record_id"] = str(li_record.id)
    return community_a, community_b, worker_a, worker_b, wang, li


async def test_list_devices_filters_by_community(db, client, registry, monkeypatch):
    community_a, _, worker_a, _, wang, _ = await _two_communities_with_elders(db, registry)
    _fake_fetch_many(monkeypatch)

    resp = await client.get("/api/v1/community/devices", headers=worker_headers(worker_a))
    assert resp.status_code == 200
    body = resp.json()
    assert [d["sn"] for d in body["devices"]] == ["SN-A"]
    assert body["devices"][0]["elder"] == {
        "linked": True,
        "id": body["devices"][0]["elder"]["id"],
        "name": "王奶奶",
        "hint": None,
    }
    assert body["devices"][0]["type_label"] == "紧急报警器"
    assert body["summary"]["total"] == 1
    assert body["summary"]["online"] == 1
    assert body["summary"]["unlinked"] == 0
    assert body["summary"]["platform_available"] is True


async def test_list_devices_summary_low_battery(db, client, registry, monkeypatch):
    _, _, worker_a, _, _, _ = await _two_communities_with_elders(db, registry)

    def _single(sn):
        return _stub_status(sn, attributes={"signal": 2, "battery": 0, "voltage": 2800, "iccid": None})

    _fake_fetch_many(monkeypatch, single=_single)
    resp = await client.get("/api/v1/community/devices", headers=worker_headers(worker_a))
    body = resp.json()
    assert body["summary"]["low_battery"] == 1


async def test_unlinked_device_visible_via_unique_community(db, client, monkeypatch):
    """未绑定老人但全库唯一社区 → 该社区可见，标注未绑定。"""
    community = await create_community(db, "唯一社区")
    worker = await create_worker(db, community.id)
    mapping = {"SN-X": {"sn": "SN-X", "device_type": 6, "label": "按钮X", "elder_note": "平台设备名备注"}}
    monkeypatch.setattr(nbiot, "load_registry", lambda path=None: (mapping, ""))
    _fake_fetch_many(monkeypatch)

    resp = await client.get("/api/v1/community/devices", headers=worker_headers(worker))
    body = resp.json()
    assert len(body["devices"]) == 1
    assert body["devices"][0]["elder"]["linked"] is False
    assert body["devices"][0]["elder"]["hint"] == "设备未绑定到已建档老人"
    assert body["devices"][0]["elder"]["name"] == "平台设备名备注"
    assert body["summary"]["unlinked"] == 1


async def test_device_detail_cross_community_404(db, client, registry, monkeypatch):
    _, _, worker_a, _, _, _ = await _two_communities_with_elders(db, registry)
    _fake_fetch_many(monkeypatch)

    resp = await client.get("/api/v1/community/devices/SN-B", headers=worker_headers(worker_a))
    assert resp.status_code == 404


async def test_device_detail_masks_iccid_and_lists_alerts(db, client, registry, monkeypatch):
    community_a, _, worker_a, _, wang, _ = await _two_communities_with_elders(db, registry)
    await create_alert(
        db, elder_id=wang.id, community_id=community_a.id,
        alert_type="sos", alert_level="urgent", message="王奶奶触发紧急报警",
    )

    async def fake_status(sn, use_cache=True):
        return _stub_status(
            sn,
            attributes={"signal": 5, "battery": 1, "voltage": 3054,
                        "iccid": "898604A52121C2901375", "heartbeat_hours": 24},
        )

    monkeypatch.setattr(phchn_open_api, "fetch_device_status", fake_status)
    resp = await client.get("/api/v1/community/devices/SN-A", headers=worker_headers(worker_a))
    assert resp.status_code == 200
    body = resp.json()
    assert body["platform"]["attributes"]["iccid"] == "898604A5****1375"
    assert body["elder"]["name"] == "王奶奶"
    assert len(body["alerts"]) == 1
    assert body["alerts"][0]["alert_type"] == "sos"


async def test_device_detail_unknown_sn_404(db, client, registry, monkeypatch):
    _, _, worker_a, _, _, _ = await _two_communities_with_elders(db, registry)
    resp = await client.get("/api/v1/community/devices/SN-NOPE", headers=worker_headers(worker_a))
    assert resp.status_code == 404


async def test_list_devices_scopes_alerts_by_device_type(db, client, registry, monkeypatch):
    """同一老人的告警按设备维度展示：无活动只挂红外，语音报警器不显示（森滔 2026-11-11）。"""
    community_a, _, worker_a, _, wang, _ = await _two_communities_with_elders(db, registry)
    # 王奶奶名下再加一台红外（SN-A 是语音报警器，SN-C 是红外）
    registry["SN-C"] = {
        "sn": "SN-C", "device_type": 12, "label": "红外C",
        "elder_record_id": registry["SN-A"]["elder_record_id"],
    }
    now = datetime.now()
    await create_alert(
        db, elder_id=wang.id, community_id=community_a.id,
        alert_type="no_activity", alert_level="info",
        message="王奶奶家的红外设备报告探测区域暂无活动，建议电话或上门问候",
        trigger_rule="no_activity_trace", created_at=now - timedelta(hours=1),
    )
    await create_alert(
        db, elder_id=wang.id, community_id=community_a.id,
        alert_type="sos", alert_level="urgent",
        message="王奶奶的语音报警器触发紧急报警",
        trigger_rule="device_button_press", created_at=now - timedelta(minutes=10),
    )
    # 与具体硬件无关的牵挂未读提醒不该出现在任何设备行
    await create_alert(
        db, elder_id=wang.id, community_id=community_a.id,
        alert_type="unread_timeout", alert_level="warning",
        message="牵挂超过6小时未被查看", trigger_rule="unread_timeout", created_at=now,
    )
    _fake_fetch_many(monkeypatch)

    resp = await client.get("/api/v1/community/devices", headers=worker_headers(worker_a))
    rows = {row["sn"]: row for row in resp.json()["devices"]}
    assert rows["SN-A"]["last_record"]["alert_type"] == "sos"
    assert rows["SN-C"]["last_record"]["alert_type"] == "no_activity"


async def test_device_detail_scopes_alerts_by_device_type(db, client, registry, monkeypatch):
    """详情页同样按设备维度：语音报警器不展示红外的无活动提醒。"""
    community_a, _, worker_a, _, wang, _ = await _two_communities_with_elders(db, registry)
    registry["SN-C"] = {
        "sn": "SN-C", "device_type": 12, "label": "红外C",
        "elder_record_id": registry["SN-A"]["elder_record_id"],
    }
    await create_alert(
        db, elder_id=wang.id, community_id=community_a.id,
        alert_type="no_activity", alert_level="info",
        message="王奶奶家的红外设备报告探测区域暂无活动", trigger_rule="no_activity_trace",
    )
    await create_alert(
        db, elder_id=wang.id, community_id=community_a.id,
        alert_type="sos", alert_level="urgent",
        message="王奶奶的语音报警器触发紧急报警", trigger_rule="device_button_press",
    )

    async def fake_status(sn, use_cache=True):
        return _stub_status(sn)

    monkeypatch.setattr(phchn_open_api, "fetch_device_status", fake_status)

    resp = await client.get("/api/v1/community/devices/SN-A", headers=worker_headers(worker_a))
    assert [alert["alert_type"] for alert in resp.json()["alerts"]] == ["sos"]

    resp = await client.get("/api/v1/community/devices/SN-C", headers=worker_headers(worker_a))
    assert [alert["alert_type"] for alert in resp.json()["alerts"]] == ["no_activity"]


async def test_morning_silence_remains_in_alerts_but_not_pir_device(db, client, registry, monkeypatch):
    """晨检依据老人活动信号生成，不应占用红外设备的最近记录。"""
    _, community, _, worker, _, elder = await _two_communities_with_elders(db, registry)
    now = datetime.now()
    pir_alert = await create_alert(
        db, elder_id=elder.id, community_id=community.id,
        alert_type="no_activity", alert_level="info",
        message="红外设备报告探测区域暂无活动", trigger_rule="no_activity_trace",
        is_resolved=True, created_at=now - timedelta(days=1),
    )
    morning_alert = await create_alert(
        db, elder_id=elder.id, community_id=community.id,
        alert_type="morning_silence", alert_level="warning",
        message="超过24小时无活动信号（晨间检查）", trigger_rule="morning_silence",
        created_at=now - timedelta(hours=1),
    )
    await create_alert(
        db, elder_id=elder.id, community_id=community.id,
        alert_type="morning_silence", alert_level="warning",
        message="已处理的晨间检查", trigger_rule="morning_silence",
        is_resolved=True, created_at=now - timedelta(hours=2),
    )
    _fake_fetch_many(monkeypatch)

    async def fake_status(sn, use_cache=True):
        return _stub_status(sn)

    monkeypatch.setattr(phchn_open_api, "fetch_device_status", fake_status)

    listed = await client.get("/api/v1/community/devices", headers=worker_headers(worker))
    assert listed.status_code == 200
    device = next(row for row in listed.json()["devices"] if row["sn"] == "SN-B")
    assert device["last_alert"]["message"] == pir_alert.message
    assert device["last_record"]["alert_type"] == "no_activity"

    detail = await client.get("/api/v1/community/devices/SN-B", headers=worker_headers(worker))
    assert detail.status_code == 200
    assert [alert["alert_type"] for alert in detail.json()["alerts"]] == ["no_activity"]
    assert [record["alert_type"] for record in detail.json()["records"]] == ["no_activity"]

    pending = await client.get("/api/v1/community/alerts/pending", headers=worker_headers(worker))
    assert pending.status_code == 200
    assert [alert["id"] for alert in pending.json()] == [str(morning_alert.id)]


async def test_legacy_pir_alerts_do_not_fill_device_history(db, client, registry, monkeypatch):
    """旧版时长误报保留在数据库，但不占据设备最近记录的查询窗口。"""
    community, _, worker, _, elder, _ = await _two_communities_with_elders(db, registry)
    registry["SN-C"] = {
        "sn": "SN-C", "device_type": 12, "label": "红外C",
        "elder_record_id": registry["SN-A"]["elder_record_id"],
    }
    now = datetime.now()
    current = Alert(
        elder_id=elder.id, community_id=community.id,
        alert_type="no_activity", alert_level="info",
        message="王奶奶家的红外设备报告探测区域暂无活动，建议电话或上门问候",
        trigger_rule="no_activity_trace", created_at=now - timedelta(days=2),
    )
    legacy = [
        Alert(
            elder_id=elder.id, community_id=community.id,
            alert_type="no_activity", alert_level="info",
            message=f"王奶奶 已超过{700 + i}小时没有活动迹象，建议电话或上门问候",
            trigger_rule="no_activity_trace", created_at=now - timedelta(minutes=i + 1),
            is_resolved=i % 2 == 0,
        )
        for i in range(55)
    ]
    db.add_all([current, *legacy])
    await db.commit()
    _fake_fetch_many(monkeypatch)

    async def fake_status(sn, use_cache=True):
        return _stub_status(sn)

    monkeypatch.setattr(phchn_open_api, "fetch_device_status", fake_status)

    listed = await client.get("/api/v1/community/devices", headers=worker_headers(worker))
    rows = {row["sn"]: row for row in listed.json()["devices"]}
    assert rows["SN-C"]["last_alert"]["message"] == current.message

    detail = await client.get("/api/v1/community/devices/SN-C", headers=worker_headers(worker))
    assert detail.status_code == 200
    assert [alert["message"] for alert in detail.json()["alerts"]] == [current.message]
    assert [record["message"] for record in detail.json()["records"]] == [current.message]
    count = (await db.execute(
        select(func.count(Alert.id)).where(Alert.elder_id == elder.id)
    )).scalar_one()
    assert count == 56  # 原始告警保留供审计


async def test_list_devices_last_record_merges_alert_and_device_event(db, client, registry, monkeypatch):
    """最近记录：告警与设备事件合并，取时间较新的一条。"""
    community_a, _, worker_a, _, wang, _ = await _two_communities_with_elders(db, registry)
    _fake_fetch_many(monkeypatch)
    now = datetime.now()

    await create_alert(
        db, elder_id=wang.id, community_id=community_a.id,
        alert_type="sos", alert_level="urgent", message="王奶奶触发紧急报警",
        created_at=now - timedelta(hours=2),
    )
    resp = await client.get("/api/v1/community/devices", headers=worker_headers(worker_a))
    record = resp.json()["devices"][0]["last_record"]
    assert record["kind"] == "alert"
    assert record["alert_type"] == "sos"
    assert record["created_at"].endswith("+00:00")

    # 设备事件更新 → 最近记录切换为设备事件
    db.add(CommunityEvent(
        community_id=community_a.id, elder_id=wang.id, event_type="door_open",
        source="device", description="门磁打开（按钮A）", severity="info",
        created_at=now - timedelta(minutes=5),
    ))
    await db.commit()
    resp = await client.get("/api/v1/community/devices", headers=worker_headers(worker_a))
    record = resp.json()["devices"][0]["last_record"]
    assert record["kind"] == "device"
    assert record["event_type"] == "door_open"


async def test_device_detail_records_include_device_events(db, client, registry, monkeypatch):
    """详情「最近记录」同时包含告警与设备事件。"""
    community_a, _, worker_a, _, wang, _ = await _two_communities_with_elders(db, registry)
    await create_alert(
        db, elder_id=wang.id, community_id=community_a.id,
        alert_type="device_battery", alert_level="warning", message="按钮A 电量低",
    )
    db.add(CommunityEvent(
        community_id=community_a.id, elder_id=wang.id, event_type="door_close",
        source="device", description="门磁关闭（按钮A）", severity="info",
    ))
    await db.commit()

    async def fake_status(sn, use_cache=True):
        return _stub_status(sn)

    monkeypatch.setattr(phchn_open_api, "fetch_device_status", fake_status)
    resp = await client.get("/api/v1/community/devices/SN-A", headers=worker_headers(worker_a))
    assert resp.status_code == 200
    records = resp.json()["records"]
    assert {record["kind"] for record in records} == {"alert", "device"}
    device_record = next(record for record in records if record["kind"] == "device")
    assert device_record["message"] == "门磁关闭（按钮A）"
    assert device_record["level"] == "info"


# ── 风险快照历史（安全曲线） ────────────────────────────────


async def test_risk_history_endpoint(db, client):
    community = await create_community(db, "曲线社区")
    worker = await create_worker(db, community.id)
    elder_user = await create_user(db, "openid-curve", nickname="张大爷")
    enrollment = await create_community_elder(db, community.id, elder_user.id)

    today = datetime.now().date()
    for offset, score, level in [(2, 20, "normal"), (1, 55, "attention"), (0, 70, "warning")]:
        db.add(RiskScoreSnapshot(
            elder_id=enrollment.id, community_id=community.id,
            score=score, level=level, snapshot_date=today - timedelta(days=offset),
        ))
    await db.commit()

    resp = await client.get(
        f"/api/v1/community/elders/{enrollment.id}/risk/history?days=30",
        headers=worker_headers(worker),
    )
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert [(i["score"], i["level"]) for i in items] == [(20, "normal"), (55, "attention"), (70, "warning")]
    assert items[0]["date"] < items[-1]["date"]

    # days=2 → 只含今天与昨天
    resp2 = await client.get(
        f"/api/v1/community/elders/{enrollment.id}/risk/history?days=2",
        headers=worker_headers(worker),
    )
    assert [i["score"] for i in resp2.json()["items"]] == [55, 70]


async def test_risk_history_cross_community_404(db, client):
    community_a = await create_community(db, "社区A")
    community_b = await create_community(db, "社区B")
    worker_b = await create_worker(db, community_b.id)
    elder_user = await create_user(db, "openid-a", nickname="甲")
    enrollment = await create_community_elder(db, community_a.id, elder_user.id)

    resp = await client.get(
        f"/api/v1/community/elders/{enrollment.id}/risk/history",
        headers=worker_headers(worker_b),
    )
    assert resp.status_code == 404
