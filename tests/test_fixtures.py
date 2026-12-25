"""Guard against personal data leaking into the fixtures (structural checks against the fakes)."""

import json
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
MAKE = runpy.run_path(str(FIXTURES.parents[1] / "scripts" / "make_fixtures.py"))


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
    body = json.loads(path.read_text(encoding="utf-8"))
    assert list(MAKE["long_digits"](body)) == []  # names the keys only
    for key, value in _walk(body):
        assert key not in ("lat", "lng"), f"{key} in {path.name}"
        if key in EXPECTED:
            assert value == EXPECTED[key], f"{key} in {path.name}"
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


def _make(tmp_path, changes):
    """Run the script on raw responses made from the fixtures, with `changes` applied: (exit code, output)."""
    raw_dir = tmp_path / "probe" / "out"
    raw_dir.mkdir(parents=True)
    bodies = {
        raw: _with_real_values(
            json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8")), MAKE["FAKE"]
        )
        for raw, name in MAKE["FILES"].items()
    }
    bodies["login_user"] = {}
    changes(bodies)
    for name, body in bodies.items():
        (raw_dir / f"{name}.json").write_text(json.dumps({"body": body}), encoding="utf-8")

    code = MAKE["main"](tmp_path, tmp_path / "out")
    return code, {
        p.stem: json.loads(p.read_text(encoding="utf-8")) for p in (tmp_path / "out").glob("*")
    }


def test_make_fixtures_replaces_ids_the_same_way_everywhere(tmp_path):
    def changes(bodies):
        bodies["yard"]["lawnId"] = bodies["lawn_segments"][0]["yardId"] = 98765432
        bodies["home_bundle"]["bundleId"] = bodies["bundle_cur"]["id"] = 87654321
        bodies["cal2025"] = {"bundleItemIds": [76543210, 87654321]}

    code, out = _make(tmp_path, changes)
    assert code == 0
    for real in ("98765432", "87654321", "76543210"):
        assert real not in json.dumps(out)
    assert out["yard"]["lawnId"] == out["lawn_segments"][0]["yardId"]
    assert out["home_bundle"]["bundleId"] == out["bundle_current"]["id"]
    item, bundle = out["calendar_empty"]["bundleItemIds"]
    assert bundle == out["bundle_current"]["id"]
    assert len({item, bundle, out["yard"]["lawnId"]}) == 3


@pytest.mark.parametrize(
    "extra",
    [
        {"lawnId": "98765432"},
        {"lawnId": 98765432.0},
        {"lawnId": {"value": 98765432, "email": "someone@example.org"}},
        {"lawnIds": [{"value": 98765432, "email": "someone@example.org"}]},
        {"shopifyCustomerId": 98765432},
        {"lawnNumber": 98765432},
        {"yardID": 98765432},
        {"lawns": {"98765432": {"name": "Front"}}},
        {"link": "https://api.example.org/lawn/98765432/map?x=1"},
        {"note": "Lawn 98765432 (front)"},
        {"userId": "a98765432-bcde"},
        # Known from another field, so also replaced inside an address that is public otherwise.
        {"lawnId": 98765432, "imageUrl": "https://cdn.shopify.com/98765432.png"},
    ],
    ids=lambda extra: "-".join(extra),
)
def test_make_fixtures_finds_every_form_of_an_id(tmp_path, extra):
    code, out = _make(tmp_path, lambda bodies: bodies["cal2025"].update(extra))
    assert code == 0
    text = json.dumps(out)
    assert "98765432" not in text
    assert "bcde" not in text
    assert "someone@example.org" not in text


@pytest.mark.parametrize(
    "extra",
    [
        {"center": 12.3456789},
        {"about": "Real postalCode, Real city"},
        {"lastName": "Muñoz", "about": "Muñoz front yard"},
        {"street1": '12 "B" Oak St', "about": 'Sent to 12 "B" Oak St'},
        {"email": {"real@person.example": True}, "about": "Ask real@person.example"},
    ],
    ids=["unlisted-coordinate", "personal-value-in-text", "accent", "quotes", "nested-key"],
)
def test_make_fixtures_writes_nothing_when_unsure(tmp_path, extra):
    code, out = _make(tmp_path, lambda bodies: bodies["cal2025"].update(extra))
    assert (code, out) == (1, {})


@pytest.mark.parametrize(
    ("extra", "fake"),
    [
        ({"city": ["Realtown"]}, "Testville"),
        ({"email": ["real@person.example"]}, "lawn@example.com"),
        ({"email": {"value": "real@person.example"}}, "lawn@example.com"),
        ({"lat": [12.34]}, 0.0),
        ({"latLngPoints": [[12.34, 56.78]]}, "[]"),
        ({"city": None}, None),
        ({"field_date": "2026-01-02T03:04:05.67"}, "2026-10-06T12:00:00"),
        ({"lab_date": "2026-01-02T03:04:05.678"}, "2026-10-06T12:00:00"),
    ],
    ids=["list", "email-list", "object", "number-list", "points", "null", "field-date", "lab-date"],
)
def test_make_fixtures_fakes_personal_values_of_any_type(tmp_path, extra, fake):
    code, out = _make(tmp_path / "a", lambda bodies: bodies["cal2025"].update(extra))
    assert code == 0
    (key,) = extra
    assert out["calendar_empty"][key] == fake


def test_make_fixtures_looks_for_nested_personal_values_elsewhere(tmp_path):
    extra = {"email": {"value": ["real@person.example"]}, "about": "Ask real@person.example"}
    code, out = _make(tmp_path, lambda bodies: bodies["cal2025"].update(extra))
    assert (code, out) == (1, {})
