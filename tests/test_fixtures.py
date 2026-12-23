"""Guard against personal data leaking into the fixtures (structural checks against the fakes)."""

import json
import re
import runpy

import pytest

from .common import FIXTURES

EXPECTED = {
    "postalCode": "00000",
    "city": "Testville",
    "street1": "1 Test St",
    "email": "lawn@example.com",
    "guid": "user-guid-1",
    "userGuid": "user-guid-1",
    "barcode": "YM00001",
    "latLngPoints": "[]",
    "stateAbbreviation": "XX",
    "lab_number": "LAB0001",
    "grower_id": 0,
    "submitter_id": 0,
    "farm_id": 0,
    "field_id": 0,
    "buyAllPurchaseDate": "2026-10-06T12:00:00",
}
ID_KEY = re.compile(r"^id$|(Id|Ids|_id)$")


def _walk(obj):
    """Yield every (key, value) pair in a nested structure."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k, v
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.name)
def test_fixtures_have_no_obvious_pii(path):
    for key, value in _walk(json.loads(path.read_text(encoding="utf-8"))):
        assert key not in ("lat", "lng"), f"{key} in {path.name}"
        if key in EXPECTED:
            assert value == EXPECTED[key], f"{key} in {path.name}"
        # Shopify ids are the public store's.
        if ID_KEY.search(key) and not key.startswith("shopify"):
            for number in value if isinstance(value, list) else [value]:
                # Fakes and catalog ids have four digits at most. The message leaves the value out.
                long_id = str(number).isdigit() and len(str(number)) > 4
                assert not long_id, f"real {key} in {path.name}"
        if key == "hostedUrl":
            assert value.startswith("https://example.invalid/"), f"hostedUrl in {path.name}"


def _with_real_values(obj, fakes):
    """A raw response: the fixture with every fake personal value replaced by another one."""
    if isinstance(obj, dict):
        return {
            k: f"Real {k}" if k in fakes and v is not None else _with_real_values(v, fakes)
            for k, v in obj.items()
        }
    return [_with_real_values(v, fakes) for v in obj] if isinstance(obj, list) else obj


def test_make_fixtures_replaces_ids_the_same_way_everywhere(tmp_path):
    script = runpy.run_path(str(FIXTURES.parents[1] / "scripts" / "make_fixtures.py"))
    raw_dir = tmp_path / "probe" / "out"
    raw_dir.mkdir(parents=True)
    bodies = {
        raw: _with_real_values(
            json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8")), script["FAKE"]
        )
        for raw, name in script["FILES"].items()
    }
    bodies["login_user"] = {}
    bodies["yard"]["lawnId"] = bodies["lawn_segments"][0]["yardId"] = 98765432
    bodies["home_bundle"]["bundleId"] = bodies["bundle_cur"]["id"] = 87654321
    bodies["cal2025"] = {"bundleItemIds": [76543210, 87654321]}
    for name, body in bodies.items():
        (raw_dir / f"{name}.json").write_text(json.dumps({"body": body}), encoding="utf-8")

    assert script["main"](tmp_path, tmp_path / "out") == 0
    out = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in (tmp_path / "out").iterdir()}
    for real in ("98765432", "87654321", "76543210"):
        assert real not in json.dumps(out)
    assert out["yard"]["lawnId"] == out["lawn_segments"][0]["yardId"]
    assert out["home_bundle"]["bundleId"] == out["bundle_current"]["id"]
    item, bundle = out["calendar_empty"]["bundleItemIds"]
    assert bundle == out["bundle_current"]["id"]
    assert len({item, bundle, out["yard"]["lawnId"]}) == 3
