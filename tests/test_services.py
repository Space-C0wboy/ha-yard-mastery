"""Tests for the Yard Mastery actions: write gate, journal writes, item status, photos, reminders."""

import asyncio
import copy
import re
from datetime import date
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.yard_mastery.const import DOMAIN, WRITES_OFF_MESSAGE
from custom_components.yard_mastery.writes import reminder_create, reminder_dismiss, reminder_update

from .common import fixture, requested, url

CURRENT = 1002
NEXT = 1007
SAVED = {"id": 1035, "entryDate": "2026-10-19"}


def sent(mock, method: str, path: str) -> list:
    """JSON bodies sent with METHOD path, in order."""
    return [
        call.kwargs.get("json")
        for (m, request_url), calls in mock.requests.items()
        if m == method and request_url.path == path
        for call in calls
    ]


def _entry_10_19() -> dict:
    for year in fixture("calendar_2026")["years"]:
        for day in year["days"]:
            if day["date"] == "2026-10-19":
                return copy.deepcopy(day["journalEntry"])
    raise AssertionError


def _all_created() -> dict:
    """Calendar and details overrides with the current window's items not done."""
    calendar = fixture("calendar_2026")
    for year in calendar["years"]:
        for day in year["days"]:
            if (day.get("bundle") or {}).get("id") == CURRENT:
                for item in day["bundle"]["bundleItems"]:
                    item.update(status="CREATED", journalEntryDate=None)
    details = fixture("bundle_current")
    for item in details["bundleItems"]:
        item.update(status="CREATED", completed=False, journalEntryDate=None)
    return {
        "calendars": {2026: calendar},
        "overrides": {f"/v1/dlux/bundle/{CURRENT}/details": details},
    }


async def _call(hass, action: str, data: dict | None = None):
    return await hass.services.async_call(
        DOMAIN, action, data or {}, blocking=True, return_response=True
    )


async def test_writes_gate_off_then_on(hass, mock_ym, load_entry):
    entry = await load_entry()
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED, repeat=True)
    with pytest.raises(ServiceValidationError, match=WRITES_OFF_MESSAGE):
        await _call(hass, "log_application", {"products": [{"product": "Flagship"}]})
    for action, data in (
        ("set_item_status", {"status": "done", "products": ["Flagship"]}),
        ("set_item_status", {"status": "skipped", "items": [1011]}),
        ("set_item_status", {"status": "not_done", "products": ["Flagship"]}),
        ("log_activity", {"activities": ["mow"]}),
        ("delete_journal_entry", {"entry_id": 1}),
        ("create_reminder", {"date": "2026-10-25", "title": "Mow"}),
        ("update_reminder", {"reminder_id": 1, "title": "Mow"}),
        ("dismiss_reminder", {"reminder_id": 1}),
        ("add_photo", {"entity_id": "camera.yard"}),
    ):
        with pytest.raises(ServiceValidationError, match=WRITES_OFF_MESSAGE):
            await _call(hass, action, data)
    assert not [c for c in requested(mock_ym) if not c.startswith("GET")]

    hass.config_entries.async_update_entry(entry, options={**entry.options, "allow_writes": True})
    await hass.async_block_till_done()
    response = await _call(hass, "log_application", {"products": [{"product": "Flagship"}]})
    assert response == SAVED
    assert len(sent(mock_ym, "POST", "/v2/journal/entry")) == 1


async def test_log_application_defaults_to_current_window(hass, mock_ym, load_entry):
    await load_entry(allow_writes=True, **_all_created())
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "log_application")
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    apps = {a["bundleItemIds"][0]: a for a in body["productApplications"]}
    assert apps.keys() == {1008, 1009, 1010}
    # appliedRate is the total over the entry's 893 sq ft: rate x 893 / 1000, to 0.01
    assert apps[1008]["appliedRate"] == 2.68
    assert apps[1009]["appliedRate"] == 2.68
    assert apps[1010]["appliedRate"] == 8.04
    assert apps[1008]["product"]["id"] == 147
    assert all(a["product"]["measure"] is None for a in apps.values())
    assert body["tempValue"] == 62
    assert body["entryDate"] == "2026-10-19"
    assert body["bundleDetails"] is None
    assert body["lawnSqFt"] == 893


async def test_log_application_flagship_total_regression(hass, mock_ym, load_entry):
    # The app's 10-08 entry: Flagship 3.0 lb / 1000 sq ft on 893 sq ft was stored as appliedRate 2.68.
    await load_entry(
        allow_writes=True, overrides={"/v3/journal/entry": {"id": None, "lawnSqFt": 893}}
    )
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "log_application", {"products": [{"product": "Flagship"}]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert body["productApplications"][0]["appliedRate"] == 2.68


async def test_log_application_uses_existing_lawn_size(hass, mock_ym, load_entry):
    # A new entry gets the yard's measured size; an existing entry's own lawnSqFt wins.
    await load_entry(
        allow_writes=True, overrides={"/v3/journal/entry": {"id": 5, "lawnSqFt": 2000}}
    )
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "log_application", {"products": [{"product": "Flagship"}]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert body["lawnSqFt"] == 2000
    assert body["productApplications"][0]["appliedRate"] == 6.0


async def test_log_application_merges_existing_entry(hass, mock_ym, load_entry):
    existing = _entry_10_19()
    existing["attachments"] = [
        {"id": 1, "hostedUrl": "https://example.invalid/a.jpg", "reference": "a.jpg"}
    ]
    await load_entry(allow_writes=True, overrides={"/v3/journal/entry": existing})
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "log_application", {"products": [{"product": "Flagship", "amount": 3.0}]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert body["id"] == 1035
    assert body["attachments"] == existing["attachments"]
    rates = {a["product"]["name"]: a["appliedRate"] for a in body["productApplications"]}
    assert rates == {"Compaction Cure": 9.0, "Prodiamine": 2.9, "Flagship": 3.0}
    flagship = next(a for a in body["productApplications"] if a["product"]["name"] == "Flagship")
    assert flagship["bundleItemIds"] == [1008]
    assert any(
        c.startswith("GET /v3/journal/entry?") and "date=2026-10-19" in c
        for c in requested(mock_ym)
    )


@pytest.mark.parametrize("data", [{"products": [{"product": "Flagship"}]}, {}])
async def test_log_application_without_amount_keeps_the_recorded_one(
    hass, mock_ym, load_entry, data
):
    # The recommended totals are 2.68, 2.68 and 8.04; what the person recorded wins, named or by window.
    existing = _entry_10_19()
    recorded = {a["product"]["name"]: a["appliedRate"] for a in existing["productApplications"]}
    assert recorded["Flagship"] == 2.8
    created = _all_created()
    created["overrides"]["/v3/journal/entry"] = existing
    await load_entry(allow_writes=True, **created)
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "log_application", data)
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert {a["product"]["name"]: a["appliedRate"] for a in body["productApplications"]} == recorded


async def test_log_application_fills_in_a_missing_recorded_amount(hass, mock_ym, load_entry):
    existing = _entry_10_19()
    for app in existing["productApplications"]:
        app["appliedRate"] = None
    await load_entry(allow_writes=True, overrides={"/v3/journal/entry": existing})
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "log_application", {"products": [{"product": "Flagship"}]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    rates = {a["product"]["name"]: a["appliedRate"] for a in body["productApplications"]}
    assert rates["Flagship"] == 2.68


def _item_state(bundle_id: int, fixture_name: str, **changes) -> dict:
    """load_entry kwargs with every item of one window (calendar and details) changed."""
    calendar = fixture("calendar_2026")
    for year in calendar["years"]:
        for day in year["days"]:
            if (day.get("bundle") or {}).get("id") == bundle_id:
                for item in day["bundle"]["bundleItems"]:
                    item.update({k: v for k, v in changes.items() if k != "completed"})
    details = fixture(fixture_name)
    for item in details["bundleItems"]:
        item.update(changes)
    return {
        "calendars": {2026: calendar},
        "overrides": {f"/v1/dlux/bundle/{bundle_id}/details": details},
    }


def _dimension(status: str) -> dict:
    """load_entry kwargs with the next window's Dimension item (1011) in `status`."""
    return _item_state(
        NEXT, "bundle_next", status=status, completed=status == "COMPLETED", journalEntryDate=None
    )


def _writes(mock) -> list[str]:
    return [c for c in requested(mock) if not c.startswith("GET")]


async def test_set_item_status_skips_open_item(hass, mock_ym, load_entry):
    await load_entry(allow_writes=True)
    mock_ym.put(url("/v1/dlux/user-bundle-item/change-status"), status=200)
    response = await _call(
        hass, "set_item_status", {"status": "skipped", "products": ["Dimension"], "window": "next"}
    )
    assert sent(mock_ym, "PUT", "/v1/dlux/user-bundle-item/change-status") == [
        {"bundleItemIds": [1011], "status": "SKIPPED"}
    ]
    assert response == {"items": [{"item": 1011, "product": "Dimension", "action": "skipped"}]}


async def test_set_item_status_skip_done_item_is_refused(hass, mock_ym, load_entry):
    await load_entry(allow_writes=True)
    with pytest.raises(
        ServiceValidationError,
        match="Flagship is logged as done on 2026-10-19; set it to not_done first",
    ):
        await _call(hass, "set_item_status", {"status": "skipped", "products": ["Flagship"]})
    assert not _writes(mock_ym)


async def test_set_item_status_not_done_unskips(hass, mock_ym, load_entry):
    await load_entry(allow_writes=True, **_dimension("SKIPPED"))
    mock_ym.put(url("/v1/dlux/user-bundle-item/change-status"), status=200)
    response = await _call(hass, "set_item_status", {"status": "not_done", "items": [1011]})
    assert sent(mock_ym, "PUT", "/v1/dlux/user-bundle-item/change-status") == [
        {"bundleItemIds": [1011], "status": "CREATED"}
    ]
    assert response == {"items": [{"item": 1011, "product": "Dimension", "action": "unskipped"}]}


async def test_set_item_status_not_done_removes_the_application(hass, mock_ym, load_entry):
    existing = _entry_10_19()
    existing["lawnSqFt"] = 893
    existing["activities"] = [{"id": 1, "name": "Mow"}]
    existing["attachments"] = [
        {"id": 7, "hostedUrl": "https://example.invalid/a.jpg", "reference": "a.jpg"}
    ]
    await load_entry(allow_writes=True, overrides={"/v3/journal/entry": existing})
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    response = await _call(
        hass, "set_item_status", {"status": "not_done", "products": ["Flagship"]}
    )
    assert any(
        c.startswith("GET /v3/journal/entry?") and "date=2026-10-19" in c
        for c in requested(mock_ym)
    )
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert body["id"] == 1035
    assert body["entryDate"] == "2026-10-19"
    assert body["lawnSqFt"] == 893
    assert body["activities"] == existing["activities"]
    assert body["attachments"] == existing["attachments"]
    assert {a["product"]["name"]: a["bundleItemIds"] for a in body["productApplications"]} == {
        "Compaction Cure": [1010],
        "Prodiamine": [1009],
    }
    assert all(a["product"]["measure"] is None for a in body["productApplications"])
    assert body["bundleDetails"] is None
    assert not sent(mock_ym, "PUT", "/v1/dlux/user-bundle-item/change-status")
    assert response == {
        "items": [
            {
                "item": 1008,
                "product": "Flagship",
                "action": "removed",
                "date": "2026-10-19",
                "journal_entry": "saved",
            }
        ]
    }


async def test_set_item_status_not_done_unlinks_one_of_two_items(hass, mock_ym, load_entry):
    existing = _entry_10_19()
    flagship = next(
        a for a in existing["productApplications"] if a["product"]["name"] == "Flagship"
    )
    flagship["bundleItemIds"] = [1030, 1008]
    await load_entry(allow_writes=True, overrides={"/v3/journal/entry": existing})
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "set_item_status", {"status": "not_done", "items": [1008]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    apps = {a["product"]["name"]: a for a in body["productApplications"]}
    assert apps.keys() == {"Compaction Cure", "Prodiamine", "Flagship"}
    assert apps["Flagship"]["bundleItemIds"] == [1030]
    assert apps["Flagship"]["appliedRate"] == flagship["appliedRate"]


def _only_flagship(**extra) -> dict:
    entry = _entry_10_19()
    entry["productApplications"] = [
        a for a in entry["productApplications"] if a["product"]["name"] == "Flagship"
    ]
    entry.update(
        {
            "activities": [],
            "attachments": [],
            "body": None,
            "name": None,
            "lawnSegments": None,
            **extra,
        }
    )
    return entry


@pytest.mark.parametrize("body", [None, "", "<p></p>", "<p><br></p>"])
async def test_set_item_status_not_done_deletes_an_emptied_entry(hass, mock_ym, load_entry, body):
    entry = await load_entry(
        allow_writes=True, overrides={"/v3/journal/entry": _only_flagship(body=body)}
    )
    mock_ym.delete(url("/v1/journal/entry/1035"), status=200)
    response = await _call(hass, "set_item_status", {"status": "not_done", "items": [1008]})
    assert [c.split("?")[0] for c in _writes(mock_ym)] == ["DELETE /v1/journal/entry/1035"]
    assert response["items"][0]["journal_entry"] == "deleted"
    assert "journal:2026-10-19" not in entry.runtime_data.store.latest


@pytest.mark.parametrize(
    "extra",
    [
        {"body": "<p>Watered in afterwards.</p>"},
        {"activities": [{"id": 1, "name": "Mow"}]},
        {
            "attachments": [
                {"id": 7, "hostedUrl": "https://example.invalid/a.jpg", "reference": "a.jpg"}
            ]
        },
        {"lawnSegments": [{"id": 3, "name": "Front Yard"}]},
        {"name": "Fall feeding"},
    ],
)
async def test_set_item_status_not_done_keeps_an_entry_with_other_content(
    hass, mock_ym, load_entry, extra
):
    await load_entry(allow_writes=True, overrides={"/v3/journal/entry": _only_flagship(**extra)})
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    response = await _call(hass, "set_item_status", {"status": "not_done", "items": [1008]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert body["productApplications"] == []
    assert not [c for c in requested(mock_ym) if c.startswith("DELETE")]
    assert response["items"][0]["journal_entry"] == "saved"


async def test_set_item_status_not_done_without_a_linked_application_is_refused(
    hass, mock_ym, load_entry
):
    existing = _entry_10_19()
    existing["productApplications"] = [
        a for a in existing["productApplications"] if a["product"]["name"] != "Flagship"
    ]
    await load_entry(allow_writes=True, overrides={"/v3/journal/entry": existing})
    with pytest.raises(ServiceValidationError, match="Flagship"):
        await _call(hass, "set_item_status", {"status": "not_done", "items": [1008]})
    assert not _writes(mock_ym)


async def test_set_item_status_not_done_on_open_item_changes_nothing(hass, mock_ym, load_entry):
    await load_entry(allow_writes=True)
    events = async_capture_events(hass, "logbook_entry")
    response = await _call(
        hass, "set_item_status", {"status": "not_done", "products": ["Dimension"], "window": "next"}
    )
    assert not _writes(mock_ym)
    assert not events
    assert response == {
        "items": [
            {
                "item": 1011,
                "product": "Dimension",
                "action": "unchanged",
                "reason": "already not done",
            }
        ]
    }


async def test_set_item_status_done_logs_a_linked_application(hass, mock_ym, load_entry):
    await load_entry(allow_writes=True, overrides={"/v3/journal/entry": {"id": None}})
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    response = await _call(
        hass,
        "set_item_status",
        {"status": "done", "products": ["Dimension"], "window": "next", "date": "2026-11-20"},
    )
    assert any(
        c.startswith("GET /v3/journal/entry?") and "date=2026-11-20" in c
        for c in requested(mock_ym)
    )
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert body["entryDate"] == "2026-11-20"
    assert body["lawnSqFt"] == 893
    assert body["bundleDetails"] is None
    (app,) = body["productApplications"]
    assert app["bundleItemIds"] == [1011]
    assert app["appliedRate"] == 2.68  # 3.0 per 1000 sq ft on 893 sq ft
    assert app["product"]["id"] == 17
    assert app["product"]["measure"] is None
    assert body.get("tempValue") is None  # not today: no ZIP soil temperature
    assert not sent(mock_ym, "PUT", "/v1/dlux/user-bundle-item/change-status")
    assert response == {
        "items": [
            {
                "item": 1011,
                "product": "Dimension",
                "action": "logged",
                "date": "2026-11-20",
                "amount": 2.68,
            }
        ]
    }


async def test_set_item_status_done_with_amount(hass, mock_ym, load_entry):
    await load_entry(allow_writes=True, overrides={"/v3/journal/entry": {"id": None}})
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "set_item_status", {"status": "done", "items": [1011], "amount": 2.5})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert body["entryDate"] == "2026-10-19"
    assert body["productApplications"][0]["appliedRate"] == 2.5
    assert body["productApplications"][0]["bundleItemIds"] == [1011]


async def test_set_item_status_done_links_an_existing_application(hass, mock_ym, load_entry):
    # Flagship already logged that day without a link: link it and keep the amount the person recorded.
    existing = _entry_10_19()
    for app in existing["productApplications"]:
        app["bundleItemIds"] = []
    created = _all_created()
    created["overrides"]["/v3/journal/entry"] = existing
    await load_entry(allow_writes=True, **created)
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "set_item_status", {"status": "done", "products": ["Flagship"]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    flagship = next(a for a in body["productApplications"] if a["product"]["name"] == "Flagship")
    assert flagship["bundleItemIds"] == [1008]
    assert flagship["appliedRate"] == 2.8
    assert len(body["productApplications"]) == 3


async def test_set_item_status_amount_needs_one_item(hass, mock_ym, load_entry):
    await load_entry(allow_writes=True, **_all_created())
    with pytest.raises(ServiceValidationError, match="amount"):
        await _call(
            hass,
            "set_item_status",
            {"status": "done", "products": ["Flagship", "Prodiamine"], "amount": 2.0},
        )
    for status in ("skipped", "not_done"):
        with pytest.raises(ServiceValidationError, match="done"):
            await _call(hass, "set_item_status", {"status": status, "items": [1011], "amount": 2.0})
        with pytest.raises(ServiceValidationError, match="done"):
            await _call(
                hass,
                "set_item_status",
                {"status": status, "items": [1011], "date": "2026-10-20"},
            )
    assert not _writes(mock_ym)


async def test_set_item_status_done_on_done_item_changes_nothing(hass, mock_ym, load_entry):
    await load_entry(allow_writes=True)
    response = await _call(hass, "set_item_status", {"status": "done", "products": ["Flagship"]})
    assert not _writes(mock_ym)
    assert response == {
        "items": [
            {
                "item": 1008,
                "product": "Flagship",
                "action": "unchanged",
                "reason": "already done on 2026-10-19",
            }
        ]
    }


async def test_set_item_status_done_without_rate_needs_an_amount(hass, mock_ym, load_entry):
    kwargs = _dimension("CREATED")
    kwargs["overrides"][f"/v1/dlux/bundle/{NEXT}/details"]["bundleItems"][0]["product"][
        "applicationRate"
    ] = None
    kwargs["overrides"]["/v3/journal/entry"] = {"id": None}
    await load_entry(allow_writes=True, **kwargs)
    with pytest.raises(ServiceValidationError, match="amount"):
        await _call(hass, "set_item_status", {"status": "done", "items": [1011]})
    assert not _writes(mock_ym)


async def test_set_item_status_logbook(hass, mock_ym, load_entry):
    entry = await load_entry(allow_writes=True)
    events = async_capture_events(hass, "logbook_entry")
    mock_ym.put(url("/v1/dlux/user-bundle-item/change-status"), status=200)
    await _call(hass, "set_item_status", {"status": "skipped", "items": [1011]})
    await hass.async_block_till_done()
    assert [e.data["message"] for e in events] == ["Home Assistant set Dimension to skipped"]
    last = entry.runtime_data.store.history[-1]
    assert last["kind"] == "write_set_item_status"
    assert last["detail"]["items"] == [1011]


def _entry_on(day: str) -> dict:
    for year in fixture("calendar_2026")["years"]:
        for d in year["days"]:
            if d["date"] == day:
                return copy.deepcopy(d["journalEntry"])
    raise AssertionError


def _mixed_not_done() -> dict:
    """Dimension (next window) skipped, Flagship (current window) done on 2026-10-19."""
    kwargs = _dimension("SKIPPED")
    kwargs["overrides"]["/v3/journal/entry"] = _entry_10_19()
    return kwargs


async def test_set_item_status_not_done_unskips_and_unlinks(hass, mock_ym, load_entry):
    entry = await load_entry(allow_writes=True, **_mixed_not_done())
    events = async_capture_events(hass, "logbook_entry")
    mock_ym.put(url("/v1/dlux/user-bundle-item/change-status"), status=200)
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    response = await _call(hass, "set_item_status", {"status": "not_done", "items": [1011, 1008]})
    await hass.async_block_till_done()
    assert sent(mock_ym, "PUT", "/v1/dlux/user-bundle-item/change-status") == [
        {"bundleItemIds": [1011], "status": "CREATED"}
    ]
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert "Flagship" not in {a["product"]["name"] for a in body["productApplications"]}
    assert [i["action"] for i in response["items"]] == ["unskipped", "removed"]
    assert len(events) == 2
    assert [h["detail"]["items"] for h in entry.runtime_data.store.history[-2:]] == [
        [1011],
        [1008],
    ]


async def test_set_item_status_partial_failure_records_what_went_through(hass, mock_ym, load_entry):
    entry = await load_entry(allow_writes=True, **_mixed_not_done())
    events = async_capture_events(hass, "logbook_entry")
    mock_ym.put(url("/v1/dlux/user-bundle-item/change-status"), status=200)
    mock_ym.post(url("/v2/journal/entry"), status=500)
    polls = sum("/v4/home/bundle" in c for c in requested(mock_ym))
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "set_item_status", {"status": "not_done", "items": [1011, 1008]})
    await hass.async_block_till_done()
    message = str(err.value)
    assert "Changed before the failure: unskipped Dimension" in message
    assert "may or may not have been made" in message and "rejected" not in message
    assert "Unknown: removed Flagship from the 2026-10-19 journal entry" in message
    assert message.endswith("Not changed: nothing")
    assert [e.data["message"] for e in events] == ["Home Assistant set Dimension to not done"]
    last = entry.runtime_data.store.history[-1]
    assert last["kind"] == "write_set_item_status"
    assert last["detail"]["items"] == [1011]
    assert sum("/v4/home/bundle" in c for c in requested(mock_ym)) == polls + 1


async def test_write_without_an_answer_is_unknown_and_refreshes(hass, mock_ym, load_entry):
    entry = await load_entry(allow_writes=True)
    mock_ym.put(url("/v1/dlux/user-bundle-item/change-status"), exception=TimeoutError())
    polls = sum("/v4/home/bundle" in c for c in requested(mock_ym))
    with pytest.raises(HomeAssistantError, match="may or may not have been made"):
        await _call(hass, "set_item_status", {"status": "skipped", "items": [1011]})
    await hass.async_block_till_done()
    assert sum("/v4/home/bundle" in c for c in requested(mock_ym)) == polls + 1
    assert not [h for h in entry.runtime_data.store.history if h["kind"].startswith("write_")]


async def test_set_item_status_not_done_on_two_journal_dates(hass, mock_ym, load_entry):
    # Flagship (current window) on 10-19 is the only thing in its entry; the previous window's Flagship on 10-08
    # shares its entry with Spoon Juice.
    mock_ym.get(
        re.compile(r".*/v3/journal/entry\?.*date=2026-10-08.*"),
        payload=_entry_on("2026-10-08"),
        repeat=True,
    )
    mock_ym.get(
        re.compile(r".*/v3/journal/entry\?.*date=2026-10-19.*"),
        payload=_only_flagship(),
        repeat=True,
    )
    await load_entry(allow_writes=True)
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    mock_ym.delete(url("/v1/journal/entry/1035"), status=200)
    response = await _call(hass, "set_item_status", {"status": "not_done", "items": [1030, 1008]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert body["id"] == 1034
    assert [a["product"]["name"] for a in body["productApplications"]] == ["Spoon Juice"]
    assert [c.split("?")[0] for c in _writes(mock_ym)] == [
        "POST /v2/journal/entry",
        "DELETE /v1/journal/entry/1035",
    ]
    assert [(i["date"], i["journal_entry"]) for i in response["items"]] == [
        ("2026-10-08", "saved"),
        ("2026-10-19", "deleted"),
    ]


async def test_set_item_status_not_done_without_journal_date_is_refused(hass, mock_ym, load_entry):
    kwargs = _item_state(CURRENT, "bundle_current", journalEntryDate=None)
    await load_entry(allow_writes=True, **kwargs)
    with pytest.raises(ServiceValidationError, match="no journal date for Flagship"):
        await _call(hass, "set_item_status", {"status": "not_done", "items": [1008]})
    assert not _writes(mock_ym)


_APP_NOTES = (
    "<p>Completed&nbsp;STILP&nbsp;Application&nbsp;-&nbsp;Flagship&nbsp;Pack</p>"
    "<p>Completing&nbsp;STILP&nbsp;Application&nbsp;-&nbsp;Flagship&nbsp;Pack&nbsp;-&nbsp;24-0-6&nbsp;Flagship</p>"
)


async def test_set_item_status_not_done_strips_the_apps_notes(hass, mock_ym, load_entry):
    await load_entry(
        allow_writes=True, overrides={"/v3/journal/entry": _only_flagship(body=_APP_NOTES)}
    )
    mock_ym.delete(url("/v1/journal/entry/1035"), status=200)
    response = await _call(hass, "set_item_status", {"status": "not_done", "items": [1008]})
    assert response["items"][0]["journal_entry"] == "deleted"


async def test_set_item_status_not_done_keeps_other_notes(hass, mock_ym, load_entry):
    body = _APP_NOTES + "<br><p>Watered in.</p>"
    await load_entry(allow_writes=True, overrides={"/v3/journal/entry": _only_flagship(body=body)})
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "set_item_status", {"status": "not_done", "items": [1008]})
    (saved,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert saved["body"] == "<br><p>Watered in.</p>"  # what the app's own stripping leaves


async def test_set_item_status_done_on_skipped_item(hass, mock_ym, load_entry):
    kwargs = _dimension("SKIPPED")
    kwargs["overrides"]["/v3/journal/entry"] = {"id": None}
    await load_entry(allow_writes=True, **kwargs)
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "set_item_status", {"status": "done", "items": [1011]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    (app,) = body["productApplications"]
    assert app["bundleItemIds"] == [1011]
    assert app["appliedRate"] == 2.68
    assert not sent(mock_ym, "PUT", "/v1/dlux/user-bundle-item/change-status")


async def test_set_item_status_done_merges_into_existing_entry(hass, mock_ym, load_entry):
    existing = _entry_10_19()
    existing.update(
        lawnSqFt=900,
        tempValue=60,
        tempUnit="F",
        body="<p>Watered in.</p>",
        activities=[{"id": 1, "name": "Mow"}],
        attachments=[{"id": 7, "hostedUrl": "https://example.invalid/a.jpg", "reference": "a.jpg"}],
    )
    await load_entry(allow_writes=True, overrides={"/v3/journal/entry": existing})
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "set_item_status", {"status": "done", "items": [1011]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert body["id"] == 1035
    assert body["lawnSqFt"] == 900
    assert body["tempValue"] == 60
    assert body["body"] == "<p>Watered in.</p>"
    assert body["activities"] == existing["activities"]
    assert body["attachments"] == existing["attachments"]
    apps = {a["product"]["name"]: a for a in body["productApplications"]}
    assert apps.keys() == {"Compaction Cure", "Prodiamine", "Flagship", "Dimension"}
    assert apps["Dimension"]["appliedRate"] == 2.7  # 3.0 per 1000 on the entry's 900 sq ft
    assert apps["Flagship"]["bundleItemIds"] == [1008]


async def test_set_item_status_done_amount_refuses_to_overwrite(hass, mock_ym, load_entry):
    existing = _entry_10_19()
    for app in existing["productApplications"]:
        app["bundleItemIds"] = []
    created = _all_created()
    created["overrides"]["/v3/journal/entry"] = existing
    await load_entry(allow_writes=True, **created)
    with pytest.raises(
        ServiceValidationError, match="Flagship is already logged on 2026-10-19 with 2.8"
    ):
        await _call(
            hass, "set_item_status", {"status": "done", "products": ["Flagship"], "amount": 3.0}
        )
    assert not _writes(mock_ym)


async def test_set_item_status_writes_off_makes_no_request(hass, mock_ym, load_entry):
    await load_entry()
    before = len(requested(mock_ym))
    for status in ("done", "skipped", "not_done"):
        with pytest.raises(ServiceValidationError, match=WRITES_OFF_MESSAGE):
            await _call(
                hass,
                "set_item_status",
                {"status": status, "products": ["Dimension"], "window": "next"},
            )
    assert len(requested(mock_ym)) == before


async def test_unknown_product_is_validation_error(hass, mock_ym, load_entry):
    await load_entry(allow_writes=True)
    mock_ym.get(url("/v2/product"), payload=[], repeat=True)
    with pytest.raises(ServiceValidationError, match="Nope"):
        await _call(hass, "set_item_status", {"status": "skipped", "products": ["Nope"]})
    with pytest.raises(ServiceValidationError, match="Nope"):
        await _call(hass, "log_application", {"products": [{"product": "Nope"}]})
    assert not [c for c in requested(mock_ym) if c.startswith(("POST", "PUT"))]


async def test_log_application_searches_unknown_products(hass, mock_ym, load_entry):
    await load_entry(allow_writes=True)
    mock_ym.get(
        url("/v2/product"),
        payload=[{"id": 900, "name": "Hydretain", "applicationRate": 4.0, "coverageSqFt": 1000}],
    )
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "log_application", {"products": [{"product": "hydretain"}]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    added = body["productApplications"][-1]
    assert added == {
        "appliedRate": 3.57,  # 4.0 per 1000 on 893 sq ft
        "bundleItemIds": None,
        "product": {
            "id": 900,
            "name": "Hydretain",
            "applicationRate": 4.0,
            "coverageSqFt": 1000,
            "measure": None,
        },
    }


async def test_write_logs_logbook_and_history(hass, mock_ym, load_entry):
    entry = await load_entry(allow_writes=True)
    events = async_capture_events(hass, "logbook_entry")
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    polls = sum("/v4/home/bundle" in c for c in requested(mock_ym))
    await _call(hass, "log_application", {"products": [{"product": "Flagship"}]})
    await hass.async_block_till_done()
    assert len(events) == 1
    assert events[0].data["name"] == "Yard Mastery"
    assert events[0].data["domain"] == DOMAIN
    assert "Flagship" in events[0].data["message"]
    last = entry.runtime_data.store.history[-1]
    assert last["source"] == "home_assistant"
    assert last["kind"] == "write_log_application"
    assert last["detail"]["products"] == ["Flagship"]
    assert sum("/v4/home/bundle" in c for c in requested(mock_ym)) == polls + 1


async def test_log_activity_uses_activity_objects(hass, mock_ym, load_entry):
    await load_entry(allow_writes=True)
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(
        hass,
        "log_activity",
        {"activities": ["mow", "edge"], "areas": ["front yard"], "notes": "Short"},
    )
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    # Mow from /v1/journal/entry/activity, Edge from the calendar filter options.
    assert body["activities"] == [{"id": 1, "name": "Mow"}, {"id": 3, "name": "Edge"}]
    assert [s["id"] for s in body["lawnSegments"]] == [1006]
    assert body["body"] == "Short"
    assert body["productApplications"] == []


async def test_add_photo_rejects_outside_paths(hass, mock_ym, load_entry, tmp_path):
    await load_entry(allow_writes=True)
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"\xff\xd8")
    hass.config.allowlist_external_dirs.add(
        str(tmp_path)
    )  # allow-listed, but not under /config or /media
    for path in (str(outside), "/etc/passwd", hass.config.path("www", "..", "..", "etc", "passwd")):
        with pytest.raises(ServiceValidationError):
            await _call(hass, "add_photo", {"file": path})
    assert not [c for c in requested(mock_ym) if c.startswith("POST")]


async def test_add_photo_from_file(hass, mock_ym, load_entry):
    await load_entry(allow_writes=True)
    www = hass.config.path("www")
    hass.config.allowlist_external_dirs.add(www)
    path = await hass.async_add_executor_job(_write_photo, www)
    mock_ym.post(url("/v1/journal/entry/image"), payload=[{"id": 5}])
    response = await _call(hass, "add_photo", {"file": path, "date": "2026-10-18"})
    assert response == {"result": [{"id": 5}]}
    assert any(
        c.startswith("POST /v1/journal/entry/image?") and "date=2026-10-18" in c
        for c in requested(mock_ym)
    )


def _write_photo(directory: str) -> str:
    import pathlib

    folder = pathlib.Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "lawn.jpg").write_bytes(b"\xff\xd8\xff")
    return str(folder / "lawn.jpg")


async def test_delete_journal_entry_by_date(hass, mock_ym, load_entry):
    entry = await load_entry(allow_writes=True, overrides={"/v3/journal/entry": _entry_10_19()})
    assert "journal:2026-10-19" in entry.runtime_data.store.latest
    mock_ym.delete(url("/v1/journal/entry/1035"), status=200)
    mock_ym.delete(url("/v1/journal/entry/42"), status=200)
    events = async_capture_events(hass, "logbook_entry")
    with pytest.raises(vol.Invalid):
        await _call(hass, "delete_journal_entry")  # no silent default to today
    await _call(hass, "delete_journal_entry", {"date": "2026-10-19"})
    assert any(c.startswith("DELETE /v1/journal/entry/1035") for c in requested(mock_ym))
    assert (
        "journal:2026-10-19" not in entry.runtime_data.store.latest
    )  # the stored payload is not re-added
    await _call(hass, "delete_journal_entry", {"entry_id": 42})
    assert [e.data["message"] for e in events] == [
        "Home Assistant deleted the journal entry for 2026-10-19",
        "Home Assistant deleted journal entry 42",
    ]


async def test_set_item_status_items_not_combined(hass, load_entry):
    await load_entry(allow_writes=True)
    for extra in ({"products": ["Dimension"]}, {"window": "next"}):
        with pytest.raises(vol.Invalid):
            await _call(hass, "set_item_status", {"status": "done", "items": [1011], **extra})


async def test_reminder_payloads(hass, mock_ym, load_entry):
    reminder = {
        "id": 77,
        "createDate": "2026-10-01T12:00:00.000Z",
        "detail": "<p>Old</p>",
        "dismissDate": None,
        "dueDate": "2026-10-25",
    }
    calendar = fixture("calendar_2026")
    calendar["years"][0]["days"].append({"date": "2026-10-25", "reminders": [reminder]})
    entry = await load_entry(allow_writes=True, calendars={2026: calendar})
    coordinator = entry.runtime_data
    mock_ym.post(url("/v1/reminder"), payload={**reminder, "id": 78})
    mock_ym.put(url("/v1/reminder"), payload=reminder)
    mock_ym.put(url("/v1/reminder/77/dismiss"), status=200)

    assert (await reminder_create(coordinator, date(2026, 10, 30), "Buy <seed>"))["id"] == 78
    await reminder_update(coordinator, 77, day=date(2026, 10, 26), title=None)
    assert await reminder_dismiss(coordinator, 77) is None
    assert sent(mock_ym, "POST", "/v1/reminder") == [
        {
            "createDate": "2026-10-19T17:00:00.000Z",
            "detail": "<p>Buy &lt;seed&gt;</p>",
            "dueDate": "2026-10-30",
        }
    ]
    assert sent(mock_ym, "PUT", "/v1/reminder") == [{**reminder, "dueDate": "2026-10-26"}]
    assert any(c.startswith("PUT /v1/reminder/77/dismiss") for c in requested(mock_ym))
    with pytest.raises(ServiceValidationError, match="12345"):
        await _call(hass, "update_reminder", {"reminder_id": 12345, "title": "x"})


async def test_refresh_and_import_history_work_with_writes_off(hass, mock_ym, load_entry):
    await load_entry()
    before = sum("/v4/home/bundle" in c for c in requested(mock_ym))
    await _call(hass, "refresh")
    await hass.async_block_till_done()
    assert sum("/v4/home/bundle" in c for c in requested(mock_ym)) == before + 1
    assert await _call(hass, "import_history") == {"years": 1}


async def test_log_application_without_rate_needs_an_amount(hass, mock_ym, load_entry):
    await load_entry(allow_writes=True)
    mock_ym.get(url("/v2/product"), payload=[{"id": 900, "name": "Hydretain"}], repeat=True)
    with pytest.raises(ServiceValidationError, match="amount"):
        await _call(hass, "log_application", {"products": [{"product": "Hydretain"}]})
    assert not sent(mock_ym, "POST", "/v2/journal/entry")
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "log_application", {"products": [{"product": "Hydretain", "amount": 4.5}]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert body["productApplications"][-1]["appliedRate"] == 4.5


@pytest.mark.parametrize("existing", [{"id": None}, {"id": None, "lawnSqFt": "893 sq ft"}])
async def test_log_application_new_entry_falls_back_to_yard_size(
    hass, mock_ym, load_entry, existing
):
    # No usable lawnSqFt on the day's entry: the yard's measured 893 sq ft is used and stored.
    await load_entry(allow_writes=True, overrides={"/v3/journal/entry": existing})
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "log_application", {"products": [{"product": "Flagship"}]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert body["lawnSqFt"] == 893
    assert body["productApplications"][0]["appliedRate"] == 2.68


async def test_log_application_keeps_existing_soil_temp(hass, mock_ym, load_entry):
    existing = _entry_10_19()
    await load_entry(
        allow_writes=True,
        overrides={
            "/v3/journal/entry": existing,
            "/v4/home/soil-temp": {"soilTemp": 55, "soilTempUnit": "F"},
        },
    )
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "log_application", {"products": [{"product": "Flagship"}]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert (body["tempValue"], body["tempUnit"]) == (existing["tempValue"], existing["tempUnit"])


async def test_log_application_soil_temp_unit_from_payload(hass, mock_ym, load_entry):
    await load_entry(
        allow_writes=True,
        overrides={
            "/v3/journal/entry": {"id": None},
            "/v4/home/soil-temp": {"soilTemp": 17, "soilTempUnit": "C"},
        },
    )
    mock_ym.post(url("/v2/journal/entry"), payload=SAVED)
    await _call(hass, "log_application", {"products": [{"product": "Flagship"}]})
    (body,) = sent(mock_ym, "POST", "/v2/journal/entry")
    assert (body["tempValue"], body["tempUnit"]) == (17, "C")


async def test_write_auth_failure_is_an_error_and_starts_reauth(hass, mock_ym, load_entry):
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.yard_mastery.api import YardMasteryClient, YmAuthError

    await load_entry(allow_writes=True)
    with (
        patch.object(YardMasteryClient, "save_journal_entry", side_effect=YmAuthError("nope")),
        pytest.raises(HomeAssistantError) as err,
    ):
        await _call(hass, "log_application", {"products": [{"product": "Flagship"}]})
    assert type(err.value) is HomeAssistantError
    await hass.async_block_till_done()
    assert any(
        f["context"]["source"] == "reauth" for f in hass.config_entries.flow.async_progress()
    )


async def test_responses_leave_out_photo_links(hass, mock_ym, load_entry):
    # A photo's link and storage name contain the account's user id; neither is needed by a caller.
    await load_entry(allow_writes=True)
    photo = {
        "id": 7,
        "hostedUrl": "https://example.invalid/user-guid-1/a.jpg",
        "reference": "user-guid-1/a.jpg",
    }
    saved = {**SAVED, "attachments": [photo]}
    www = hass.config.path("www")
    hass.config.allowlist_external_dirs.add(www)
    path = await hass.async_add_executor_job(_write_photo, www)
    mock_ym.post(url("/v1/journal/entry/image"), payload=saved)
    mock_ym.post(url("/v2/journal/entry"), payload=saved)
    expected = {**SAVED, "attachments": [{"id": 7}]}
    assert await _call(hass, "add_photo", {"file": path}) == expected
    assert await _call(hass, "log_activity", {"activities": ["mow"]}) == expected


async def test_simultaneous_journal_writes_keep_every_change(hass, mock_ym, load_entry):
    # Each save posts the whole entry back, so overlapping actions must not start from the same copy.
    entry = await load_entry(allow_writes=True)
    www = hass.config.path("www")
    hass.config.allowlist_external_dirs.add(www)
    path = await hass.async_add_executor_job(_write_photo, www)
    saved = {**_entry_10_19(), "attachments": [], "activities": []}

    async def other_actions_run():
        for _ in range(50):  # the clock is frozen, so a timed sleep would never end
            await asyncio.sleep(0)

    async def get(day):
        found = copy.deepcopy(saved)
        await other_actions_run()
        return found

    async def post(body):
        await other_actions_run()
        saved.update(copy.deepcopy(body))
        return SAVED

    async def add_photo(day, image, filename):
        await other_actions_run()
        saved["attachments"].append({"id": 7})
        return SAVED

    client = entry.runtime_data.client
    with (
        patch.object(client, "journal_entry", get),
        patch.object(client, "save_journal_entry", post),
        patch.object(client, "add_journal_photo", add_photo),
    ):
        await asyncio.gather(
            _call(hass, "log_activity", {"activities": ["mow"]}),
            _call(hass, "set_item_status", {"status": "not_done", "items": [1008]}),
            _call(hass, "log_application", {"products": [{"product": "Dimension", "amount": 1}]}),
            _call(hass, "add_photo", {"file": path}),
        )
    assert [a["name"] for a in saved["activities"]] == ["Mow"]
    assert {a["product"]["name"] for a in saved["productApplications"]} == {
        "Compaction Cure",
        "Prodiamine",
        "Dimension",
    }
    assert saved["attachments"] == [{"id": 7}]
