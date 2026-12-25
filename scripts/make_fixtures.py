"""Anonymise raw Yard Mastery probe responses into test fixtures.

Usage: python -I scripts/make_fixtures.py <research_dir> <out_dir>

Reads <research_dir>/probe/out/*.json (each {status, body}), replaces personal
values with fixed fakes and every long number with a short fake id. It refuses to
write if a value it recognised, or an unexplained long number, survives.
Not caught, so check by eye: personal values seen only under keys missing from FAKE
(matched exactly, so "City" or "emailAddress" too), lowercase one-word values used as a
key, values under 3 characters, ids under 5 digits, ids without digits, numbers split
into parts, reformatted copies (a phone number with other punctuation, part of a street,
rounded coordinates), and ids seen only in the public catalog fields (PUBLIC_KEYS, PUBLIC_VALUE).
Free-text fields (body/notes/description) are not scrubbed: eyeball them when regenerating.
"""

import json
import pathlib
import re
import sys

# raw probe file -> fixture name
FILES = {
    "user_status": "user_status",
    "yard": "yard",
    "lawn_segments": "lawn_segments",
    "home_soil_temp": "soil_temp",
    "home_bundle": "home_bundle",
    "bundle_cur": "bundle_current",
    "bundle_next": "bundle_next",
    "cal2026": "calendar_2026",
    "cal2025": "calendar_empty",
    "calendar_filter_options": "filter_options",
    "journal_day": "journal_2026_10_17",
    "soil_test_dashboard": "soil_dashboard",
    "soil_report": "soil_report",
    "stilp_products": "stilp_products",
    "lawn_program_status": "lawn_program_status",
    "version_validate": "version_validate",
    "lawn_types": "lawn_types",
    "lawn_program_values": "program_values",
}

FAKE = {
    "email": "lawn@example.com",
    "firstName": "Test",
    "lastName": "User",
    "grower_name": "Test User",
    "submitter_name": "Test User",
    "phone": "0000000000",
    "street1": "1 Test St",
    "street2": "",
    "city": "Testville",
    "postalCode": "00000",
    "guid": "user-guid-1",
    "userGuid": "user-guid-1",
    "barcode": "YM00001",
    "trackingNumber": "TRACK0001",
    "trackingUrl": "https://example.invalid/track",
    "hostedUrl": "https://example.invalid/photo.jpg",
    "reference": "photo.jpg",
    "lat": 0.0,
    "lng": 0.0,
    "stateAbbreviation": "XX",
    # soil lab identifiers (a string value gets the fake as a string)
    "lab_number": "LAB0001",
    "grower_id": 0,
    "submitter_id": 0,
    "farm_id": 0,
    "field_id": 0,
    "sample_set_id": 0,
    "sample_set_system_id": 0,
    "buyAllPurchaseDate": "2026-10-06T12:00:00",
    "field_date": "2026-10-06T12:00:00",
    "lab_date": "2026-10-06T12:00:00",
}
# The account's own records (lawn, address, soil test, bundle, item, journal entry) have long ids, and the
# vendor can put them anywhere: under any key, in a key, in a link. So every run of 5+ digits counts as an id
# and gets the same short fake everywhere, except in these public catalog values.
LONG = re.compile(r"\d{5,}")
ID_KEY = re.compile(r"(id|ids|number)$", re.IGNORECASE)
PUBLIC_KEYS = {"shopifyId", "shopifySoilTestProductId", "youtubeId"}
PUBLIC_VALUE = re.compile(r"https://cdn\.shopify\.com/.*|#[0-9A-Fa-f]{6}")
FIRST_FAKE_ID = 1001
MIN_LEN = 3  # real values shorter than this are not worth a substring check
FIELD_NAME = re.compile(r"[a-z][A-Za-z0-9_]*")


def as_text(value) -> str:
    return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)


def is_public(key: str, text: str) -> bool:
    return key in PUBLIC_KEYS or bool(PUBLIC_VALUE.fullmatch(text))


def long_digits(obj, key=""):
    """Yield the key of everything in `obj` that still holds a long number, public values and fakes aside."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if LONG.search(k):
                yield f"a key under {key!r}"
            yield from long_digits(v, k)
    elif isinstance(obj, list):
        for v in obj:
            yield from long_digits(v, key)
    elif LONG.search(as_text(obj)) and not is_public(key, as_text(obj)):
        if as_text(obj) not in map(str, FAKE.values()):
            yield key


def plain_text(obj) -> str:
    """Every key and value in `obj`, one per line, without the escapes JSON adds to quotes and accents."""
    if isinstance(obj, dict):
        return "\n".join(f"{k}\n{plain_text(v)}" for k, v in obj.items())
    if isinstance(obj, list):
        return "\n".join(map(plain_text, obj))
    return str(obj)


class Scrubber:
    def __init__(self):
        self.real: set[str] = set()
        self.ids: dict[str, str] = {}

    def note(self, value) -> None:
        """Remember every value in `value`, to look for it in the output."""
        if isinstance(value, dict):
            # A key that does not look like a field name is data, such as an email used as a key.
            value = [*(k for k in value if not FIELD_NAME.fullmatch(k)), *value.values()]
        if isinstance(value, list):
            for v in value:
                self.note(v)
            return
        if value is None or isinstance(value, bool):
            return
        text = str(value).strip()
        if len(text) >= MIN_LEN:
            self.real.add(text)

    def add_id(self, text: str) -> None:
        self.ids.setdefault(text, str(FIRST_FAKE_ID + len(self.ids)))

    def collect(self, obj, key="") -> None:
        """Find every id. Run this over all responses before scrubbing any."""
        if isinstance(obj, dict):
            for k, v in obj.items():
                for run in LONG.findall(k):
                    self.add_id(run)
                self.collect(v, k)
        elif isinstance(obj, list):
            for v in obj:
                self.collect(v, key)
        elif key in FAKE or key == "latLngPoints" or is_public(key, as_text(obj)):
            pass  # replaced by key, or public
        elif isinstance(obj, str) and ID_KEY.search(key) and len(obj) > 4 and re.search(r"\d", obj):
            self.add_id(obj)  # the whole value: an id can have letters too
        elif not isinstance(obj, float) or obj.is_integer():
            for run in LONG.findall(as_text(obj)):
                self.add_id(run)

    def has_id(self, text: str) -> bool:
        return self.fake_ids(text) != text

    def fake_ids(self, text: str) -> str:
        for real in sorted(self.ids, key=len, reverse=True):
            text = re.sub(rf"(?<!\d){re.escape(real)}(?!\d)", self.ids[real], text, flags=re.I)
        return text

    def scrub(self, obj):
        if isinstance(obj, dict):
            out = {}
            for real_key, value in obj.items():
                key = self.fake_ids(real_key)
                if value is None:
                    out[key] = None
                elif key == "latLngPoints":
                    self.note(json.loads(value or "[]") if isinstance(value, str) else value)
                    out[key] = "[]"
                elif key in FAKE:
                    self.note(value)
                    fake = FAKE[key]
                    out[key] = str(fake) if isinstance(value, str) else fake
                else:
                    out[key] = self.scrub(value)
            return out
        if isinstance(obj, list):
            return [self.scrub(v) for v in obj]
        if isinstance(obj, str):
            return self.fake_ids(obj)
        if (
            isinstance(obj, (int, float))
            and not isinstance(obj, bool)
            and self.has_id(as_text(obj))
        ):
            return type(obj)(self.fake_ids(as_text(obj)))
        return obj


def main(research: pathlib.Path, out_dir: pathlib.Path) -> int:
    src = research / "probe" / "out"
    scrubber = Scrubber()
    outputs: dict[str, object] = {
        "login": {
            "accessToken": "tok-fixture",
            "user": {"email": FAKE["email"], "guid": FAKE["guid"]},
        }
    }
    # The login user block holds the account's real identity: collect it for the check.
    login = json.loads((src / "login_user.json").read_text(encoding="utf-8"))["body"]
    raw = {
        fixture_name: json.loads((src / f"{raw_name}.json").read_text(encoding="utf-8"))["body"]
        for raw_name, fixture_name in FILES.items()
    }
    scrubber.collect([login, *raw.values()])
    scrubber.scrub(login)
    outputs.update({name: scrubber.scrub(body) for name, body in raw.items()})

    # Real address pieces (street name part, zip) are collected via the keys above.
    rendered = {name: json.dumps(body, indent=2, sort_keys=True) for name, body in outputs.items()}
    plain = {name: plain_text(body) for name, body in outputs.items()}
    leaks = []
    for real in scrubber.real:
        for name, text in plain.items():
            if real.lower() in text.lower():
                leaks.append((name, "<redacted real value>"))
    for name, text in plain.items():
        if scrubber.has_id(text):
            leaks.append((name, "<an id>"))
        leaks += [(name, key) for key in long_digits(outputs[name])]
    if leaks:
        print(
            f"PII check FAILED: {len(leaks)} leak(s) in {sorted({n for n, _ in leaks})}",
            file=sys.stderr,
        )
        return 1

    out_dir.mkdir(parents=True, exist_ok=True)
    for name, text in rendered.items():
        (out_dir / f"{name}.json").write_text(text + "\n", encoding="utf-8")
    print(f"{len(rendered)} files written")
    print("PII check passed")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: make_fixtures.py <research_dir> <out_dir>")
    sys.exit(main(pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])))
