"""Tests for the bundled Zabbix health template."""

from pathlib import Path
import re
import uuid

from ruamel.yaml import YAML

TEMPLATE_PATH = Path("contrib/zabbix/webhook_bot_health.yaml")


def load_template():
    return YAML(typ="safe").load(TEMPLATE_PATH.read_text())["zabbix_export"]


def test_zabbix_template_structure_macros_and_items():
    export = load_template()
    assert export["version"] == "6.0"
    assert export["groups"][0]["name"] == "Templates/Applications"
    template = export["templates"][0]
    assert template["template"] == "Webhook Bot Health"
    assert template["groups"] == [{"name": "Templates/Applications"}]

    macros = {m["macro"]: m["value"] for m in template["macros"]}
    assert macros == {
        "{$WEBHOOK.HEALTH.URL}": "https://matrix.fediu.casa/webhook/roomhook/health",
        "{$WEBHOOK.HEALTH.INTERVAL}": "1m",
        "{$WEBHOOK.HEALTH.TIMEOUT}": "5s",
        "{$WEBHOOK.HEALTH.NODATA.PERIOD}": "3m",
        "{$WEBHOOK.HEALTH.STATUS.CODES}": "200,503",
        "{$WEBHOOK.HEALTH.OK_VALUE}": "ok",
    }
    assert all(m.get("description") for m in template["macros"])

    items = {item["key"]: item for item in template["items"]}
    assert set(items) == {
        "webhook.health.raw",
        "webhook.health.status",
        "webhook.health.plugin",
        "webhook.health.database",
        "webhook.health.matrix",
    }
    raw = items["webhook.health.raw"]
    assert raw["type"] == "HTTP_AGENT"
    assert raw["url"] == "{$WEBHOOK.HEALTH.URL}"
    assert raw["delay"] == "{$WEBHOOK.HEALTH.INTERVAL}"
    assert raw["timeout"] == "{$WEBHOOK.HEALTH.TIMEOUT}"
    assert raw["status_codes"] == "{$WEBHOOK.HEALTH.STATUS.CODES}"
    assert raw["request_method"] == "GET"
    assert raw["value_type"] == "TEXT"

    for key, path in (
        ("webhook.health.status", "$.status"),
        ("webhook.health.plugin", "$.checks.plugin"),
        ("webhook.health.database", "$.checks.database"),
        ("webhook.health.matrix", "$.checks.matrix"),
    ):
        item = items[key]
        assert item["type"] == "DEPENDENT"
        assert item["master_item"] == {"key": "webhook.health.raw"}
        assert item["preprocessing"] == [{"type": "JSONPATH", "parameters": [path]}]


def test_zabbix_template_triggers_and_uuids():
    template = load_template()["templates"][0]
    triggers = [
        trigger
        for item in template["items"]
        for trigger in item.get("triggers", [])
    ]
    expressions = [t["expression"] for t in triggers]
    assert any("nodata(/Webhook Bot Health/webhook.health.raw" in e for e in expressions)
    assert any("webhook.health.status" in e and "find(" in e for e in expressions)
    assert any("webhook.health.plugin" in e for e in expressions)
    assert any("webhook.health.database" in e for e in expressions)
    assert any("webhook.health.matrix" in e for e in expressions)
    assert all("{$WEBHOOK.HEALTH.OK_VALUE}" in e for e in expressions if "find(" in e)
    assert all(t["priority"] in ("HIGH", "WARNING", "AVERAGE", "DISASTER") for t in triggers)

    uuids = [template["uuid"]]
    uuids.extend(item["uuid"] for item in template["items"])
    uuids.extend(t["uuid"] for t in triggers)
    assert all(re.fullmatch(r"[0-9a-f]{32}", u) for u in uuids)
    assert all(uuid.UUID(u).version == 4 for u in uuids)
    assert len(set(uuids)) == len(uuids)
    assert "token" not in TEMPLATE_PATH.read_text().lower()
