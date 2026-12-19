#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Discovery regressions use fake soma/imsg/uvx executables and invented data only."""

import contextlib
import datetime
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).with_name("discover.py")

FAKE = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
name, args = Path(sys.argv[0]).name, sys.argv[1:]
with open(os.environ["CALL_LOG"], "a") as log:
    log.write(json.dumps([name] + args) + "\n")
if name in os.environ.get("FAIL", "").split(","):
    print("source unavailable", file=sys.stderr)
    sys.exit(1)
if name in os.environ.get("GARBAGE", "").split(","):
    print('{"error": "truncated"')
    sys.exit(0)
data = json.loads(Path(os.environ["FIXTURE"]).read_text())
if name == "soma":
    if args[0] == "sql":
        print(json.dumps(data["places"]))
    else:
        query = args[-1]
        for stream in ("location_visits", "location_uber", "location"):
            if f"stream('{stream}')" in query:
                print(json.dumps(data.get(stream, [])))
                break
elif name == "imsg":
    if args[0] == "chats":
        print("\n".join(json.dumps(chat) for chat in data["chats"]))
    else:
        chat = int(args[args.index("--chat-id") + 1])
        start, end = args[args.index("--start") + 1], args[args.index("--end") + 1]
        for message in data["messages"]:
            if message["chat_id"] == chat and start <= message["created_at"] < end:
                print(json.dumps(message))
elif name == "uvx":
    print(json.dumps(data["photos"] + data.get("unsaved_photos", [])))
"""


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


NOW = datetime.datetime.now(datetime.UTC)
SINCE = iso(NOW - datetime.timedelta(days=3))
DAY_AGO = NOW - datetime.timedelta(days=1)
STAY = int(DAY_AGO.timestamp())

PLACES = [
    {
        "id": "want-1",
        "name": "Blue Heron Cafe",
        "status": "Want",
        "address": "1 Example St, Town",
        "lat": 40.0,
        "lon": -74.0,
        "place_type_ids": '["cafe"]',
        "gmaps_url": "https://maps.google.com/?cid=111",
    },
    {
        "id": "want-2",
        "name": "Copper Kettle Diner",
        "status": "Want",
        "address": "9 Sample Ave, Town",
        "lat": 41.0,
        "lon": -75.0,
        "place_type_ids": "[]",
        "gmaps_url": "https://maps.google.com/?cid=222",
    },
    {
        "id": "been-1",
        "name": "Old Lantern Bar",
        "status": "Been",
        "address": "5 Test Rd, Town",
        "lat": 42.0,
        "lon": -76.0,
        "place_type_ids": "[]",
        "gmaps_url": "https://maps.google.com/?cid=333",
    },
    {
        "id": "stay-1",
        "name": "Harbor Reading Room",
        "status": "Priority",
        "address": "7 Pier St, Town",
        "lat": 43.0,
        "lon": -77.0,
        "place_type_ids": "[]",
        "gmaps_url": None,
    },
]


def fixture():
    msg = {"chat_id": 1, "is_from_me": True, "created_at": iso(DAY_AGO)}
    return {
        "places": PLACES,
        "chats": [
            {"id": 1, "last_message_at": iso(DAY_AGO)},
            {"id": 2, "last_message_at": "2020-01-01T00:00:00.000Z"},
        ],
        "messages": [
            dict(
                msg,
                guid="MSG-LINK",
                text="went here https://maps.google.com/?cid=111 loved it",
            ),
            dict(
                msg,
                guid="MSG-NAME",
                is_from_me=False,
                text="copper kettle diner tonight?",
            ),
            dict(msg, guid="MSG-BEEN", text="https://maps.google.com/?cid=333 again"),
            dict(
                msg,
                guid="MSG-NEW",
                text="try https://www.google.com/maps?q=Nowhere+Noodles,+2+Fake+St&ftid=0x1:0x1c8",
            ),
            dict(
                msg,
                guid="MSG-OLD",
                created_at="2020-01-01T00:00:00.000Z",
                text="https://maps.google.com/?cid=222",
            ),
        ],
        "photos": [
            {
                "uuid": "PHOTO-1",
                "date": (DAY_AGO.replace(hour=15)).strftime("%Y-%m-%dT15:00:00-04:00"),
                "date_added": iso(DAY_AGO),
                "latitude": 40.0002,
                "longitude": -74.0,
                "shared": False,
                "syndicated": False,
                "exif_info": {"camera_model": "Cam A"},
            },
            {
                "uuid": "PHOTO-SHARED",
                "date": DAY_AGO.strftime("%Y-%m-%dT15:00:00-04:00"),
                "date_added": iso(DAY_AGO),
                "latitude": 40.0,
                "longitude": -74.0,
                "shared": False,
                "syndicated": True,
                "exif_info": {"camera_model": "Cam A"},
            },
        ],
        "unsaved_photos": [
            {
                "uuid": f"PHOTO-AWAY-{n}",
                "date": DAY_AGO.strftime(f"%Y-%m-%dT1{n}:00:00-04:00"),
                "date_added": iso(DAY_AGO),
                "latitude": 45.0 + n * 0.0004,
                "longitude": -70.0,
                "shared": False,
                "syndicated": False,
                "exif_info": {"camera_model": "Cam A"},
            }
            for n in range(1, 4)
        ],
        "location": [
            {"lat": 43.0001, "lon": -77.0, "tst": STAY, "acc": 10},
            {"lat": 43.5, "lon": -77.5, "tst": STAY + 3600, "acc": 10},
        ],
        "location_visits": [
            {"place_id": "want-2", "start_tst": STAY, "end_tst": STAY + 600}
        ],
        "location_uber": [
            {
                "uuid": "RIDE-1",
                "begin": iso(DAY_AGO),
                "end": iso(DAY_AGO),
                "waypoints": ["100 Home Ln, Town", "7 Pier Street, Town"],
            }
        ],
    }


class Discovery(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = Path(self.dir.name)
        self.state = root / "state"
        self.log = root / "calls.jsonl"
        self.fixture = root / "fixture.json"
        self.fixture.write_text(json.dumps(fixture()))
        for name in ("soma", "imsg", "uvx"):
            exe = root / name
            exe.write_text(FAKE)
            exe.chmod(0o755)
        self.state.mkdir()
        (self.state / "config.json").write_text(
            json.dumps({"timezone": "America/New_York"})
        )
        self.env = dict(
            os.environ,
            CALL_LOG=str(self.log),
            FIXTURE=str(self.fixture),
            PLACES_SYNC_STATE=str(self.state),
            PATH=str(root) + os.pathsep + os.environ["PATH"],
        )
        self.env.pop("GOOGLE_PLACES_API_KEY", None)

    def tearDown(self):
        self.dir.cleanup()

    def run_cli(self, *args, **env):
        self.log.write_text("")
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env=dict(self.env, **env),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        return result, calls

    def db(self, sql):
        path = self.state / "discovery.db"
        if not path.exists():
            return []
        with contextlib.closing(sqlite3.connect(path)) as db:
            return db.execute(sql).fetchall()

    def scan(self, *extra, **env):
        result, calls = self.run_cli("scan", *extra, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return calls

    def test_first_run_requires_an_explicit_watermark(self):
        result, _ = self.run_cli("scan")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--since", result.stderr)
        self.assertEqual(self.db("SELECT * FROM cursors"), [])

    def test_first_run_starts_every_source_at_the_watermark(self):
        calls = self.scan("--since", SINCE)
        history = [c for c in calls if c[:2] == ["imsg", "history"]]
        self.assertEqual([c[c.index("--start") + 1] for c in history], [SINCE])
        photos = next(c for c in calls if c[0] == "uvx")
        self.assertTrue(
            photos[photos.index("--added-after") + 1].startswith(SINCE[:19])
        )
        cursors = dict(self.db("SELECT source, floor FROM cursors"))
        self.assertEqual(
            set(cursors),
            {"imessage", "photos", "owntracks", "location_visits", "location_uber"},
        )
        self.assertEqual(set(cursors.values()), {SINCE})

    def test_each_source_yields_review_candidates(self):
        self.scan("--since", SINCE)
        rows = dict(self.db("SELECT id, proposed_date FROM candidates"))
        local_day = (
            DAY_AGO.astimezone(datetime.timezone(datetime.timedelta(hours=-4)))
            .date()
            .isoformat()
        )
        self.assertIn("imessage:MSG-LINK:want-1", rows)
        self.assertIn("imessage:MSG-NAME:want-2", rows)
        self.assertIn("photos:PHOTO-1:want-1", rows)
        self.assertIn(f"owntracks:{STAY}:stay-1", rows)
        self.assertIn(f"location_visits:{STAY}:want-2", rows)
        self.assertIn("location_uber:RIDE-1:stay-1", rows)
        # A message timestamp is never a visit date; a photo's own local date is.
        self.assertIsNone(rows["imessage:MSG-LINK:want-1"])
        self.assertEqual(rows["photos:PHOTO-1:want-1"], DAY_AGO.strftime("%Y-%m-%d"))
        self.assertTrue(
            rows[f"owntracks:{STAY}:stay-1"]
            in {local_day, DAY_AGO.strftime("%Y-%m-%d")}
        )
        self.assertFalse(any("been-1" in key for key in rows))
        self.assertFalse(any("PHOTO-SHARED" in key for key in rows))
        self.assertFalse(any("MSG-OLD" in key for key in rows))

    def test_unsaved_place_from_a_maps_link_is_a_candidate(self):
        self.scan("--since", SINCE)
        target = json.loads(
            self.db(
                "SELECT target FROM candidates WHERE id='imessage:MSG-NEW:cid:456'"
            )[0][0]
        )
        self.assertTrue(target["new"])
        self.assertEqual(target["name"], "Nowhere Noodles")

    def test_unsaved_venue_photos_cluster_by_distance(self):
        self.scan("--since", SINCE)
        ids = [
            r[0]
            for r in self.db(
                "SELECT id FROM candidates WHERE place_id IS NULL AND source='photos'"
            )
        ]
        # Photos 44 m apart form one candidate; the third, 89 m from the first, too.
        self.assertEqual(ids, ["photos:PHOTO-AWAY-1:near:45.00040,-70.00000"])

    def test_source_failure_leaves_cursors_and_candidates_unchanged(self):
        self.scan("--since", SINCE)
        before = (
            self.db("SELECT * FROM cursors"),
            self.db("SELECT id, last_run FROM candidates"),
        )
        for tool in ("imsg", "soma", "uvx"):
            result, _ = self.run_cli("scan", FAIL=tool)
            self.assertNotEqual(result.returncode, 0, tool)
            after = (
                self.db("SELECT * FROM cursors"),
                self.db("SELECT id, last_run FROM candidates"),
            )
            self.assertEqual(before, after, tool)

    def test_malformed_source_output_is_not_an_empty_source(self):
        for tool in ("imsg", "soma", "uvx"):
            result, _ = self.run_cli("scan", "--since", SINCE, GARBAGE=tool)
            self.assertNotEqual(result.returncode, 0, tool)
            self.assertEqual(self.db("SELECT * FROM cursors"), [], tool)
            self.assertEqual(self.db("SELECT * FROM candidates"), [], tool)

    def test_rescan_overlaps_and_dedupes(self):
        self.scan("--since", SINCE)
        first = self.db("SELECT id FROM candidates ORDER BY id")
        cursor = self.db("SELECT scanned_through FROM cursors WHERE source='imessage'")[
            0
        ][0]
        calls = self.scan()
        self.assertEqual(self.db("SELECT id FROM candidates ORDER BY id"), first)
        start = next(c for c in calls if c[:2] == ["imsg", "history"])
        expected = datetime.datetime.fromisoformat(cursor) - datetime.timedelta(
            hours=48
        )
        self.assertEqual(start[start.index("--start") + 1], max(SINCE, iso(expected)))

    def test_answered_candidate_is_never_asked_again(self):
        self.scan("--since", SINCE)
        result, _ = self.run_cli("answer", "imessage:MSG-LINK:want-1", "--visit", "no")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.scan()
        result, _ = self.run_cli("pending", "--json")
        pending = {
            c["id"] for group in json.loads(result.stdout) for c in group["candidates"]
        }
        self.assertNotIn("imessage:MSG-LINK:want-1", pending)
        self.assertIn("imessage:MSG-NAME:want-2", pending)
        self.assertEqual(self.db("SELECT visit FROM dispositions"), [("no",)])

    def test_visit_confirmation_requires_every_explicit_step(self):
        self.scan("--since", SINCE)
        cid = "imessage:MSG-LINK:want-1"
        for args in (
            ["--visit", "yes", "--venue", "yes", "--branch", "yes"],  # no date decision
            ["--visit", "yes", "--date", "unknown"],  # venue/branch unconfirmed
            ["--visit", "yes", "--venue", "no", "--branch", "yes", "--date", "unknown"],
            ["--visit", "yes", "--venue", "yes", "--branch", "yes", "--date", "Oct 8"],
        ):
            result, _ = self.run_cli("answer", cid, *args)
            self.assertNotEqual(result.returncode, 0, args)
        self.assertEqual(self.db("SELECT * FROM dispositions"), [])
        result, _ = self.run_cli(
            "answer",
            cid,
            "--visit",
            "yes",
            "--venue",
            "yes",
            "--branch",
            "yes",
            "--date",
            "unknown",
            "--note",
            "Great patio",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        result, _ = self.run_cli("confirmed")
        out = json.loads(result.stdout)
        self.assertEqual(out["confirm_place"], ["want-1"])
        self.assertEqual(out["confirm_evidence"], ["imessage:MSG-LINK:want-1"])
        self.assertEqual(
            out["resolved_dates"],
            [{"from_kind": "imessage", "from_ref": "MSG-LINK", "date": None}],
        )
        self.assertEqual(out["notes"], [{"place_id": "want-1", "note": "Great patio"}])

    def test_window_backfill_leaves_cursors_untouched(self):
        self.scan("--since", SINCE)
        cursors = self.db("SELECT * FROM cursors")
        start = iso(DAY_AGO - datetime.timedelta(hours=1))
        end = iso(DAY_AGO + datetime.timedelta(hours=1))
        calls = self.scan("--window", start, end)
        self.assertEqual(self.db("SELECT * FROM cursors"), cursors)
        history = [c for c in calls if c[:2] == ["imsg", "history"]]
        self.assertEqual(
            {(c[c.index("--start") + 1], c[c.index("--end") + 1]) for c in history},
            {(start, end)},
        )
        photos = next(c for c in calls if c[0] == "uvx")
        self.assertTrue(photos[photos.index("--added-before") + 1].startswith(end[:19]))
        self.assertEqual(self.db("SELECT count(*) FROM runs"), [(2,)])

    def test_window_backfill_on_fresh_state_creates_no_cursors(self):
        self.scan("--window", SINCE, iso(NOW))
        self.assertEqual(self.db("SELECT * FROM cursors"), [])
        ids = {r[0] for r in self.db("SELECT id FROM candidates")}
        self.assertIn("photos:PHOTO-1:want-1", ids)
        self.assertIn(f"owntracks:{STAY}:stay-1", ids)

    def test_window_and_since_are_exclusive(self):
        result, _ = self.run_cli("scan", "--since", SINCE, "--window", SINCE, iso(NOW))
        self.assertNotEqual(result.returncode, 0)

    def test_dry_run_writes_no_state(self):
        result, _ = self.run_cli("scan", "--since", SINCE, "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("want-1", result.stdout)
        self.assertEqual(self.db("SELECT * FROM cursors"), [])
        self.assertEqual(self.db("SELECT * FROM candidates"), [])


class Links(unittest.TestCase):
    """In-process checks of message link handling; no network."""

    def setUp(self):
        sys.path.insert(0, str(SCRIPT.parent))
        import discover

        self.d = discover

    def test_trailing_punctuation_is_not_part_of_a_link(self):
        text = (
            "here (https://maps.app.goo.gl/AbC123). and https://maps.google.com/?cid=9,"
        )
        self.assertEqual(
            self.d.urls(text),
            ["https://maps.app.goo.gl/AbC123", "https://maps.google.com/?cid=9"],
        )

    def test_dead_link_is_skipped_but_rate_limit_and_outage_fail(self):
        def failing(code):
            err = urllib.error.HTTPError("u", code, "x", {}, None)
            return mock.patch.object(self.d.urllib.request, "urlopen", side_effect=err)

        with failing(404):
            self.assertIsNone(
                self.d.map_target("https://maps.app.goo.gl/x", [], {}, None)
            )
        for code in (429, 503):
            with failing(code), self.assertRaises(urllib.error.HTTPError):
                self.d.map_target("https://maps.app.goo.gl/x", [], {}, None)

    def test_a_resolved_rescan_does_not_duplicate_an_unresolved_venue(self):
        def cand(source, ref, **target):
            t = dict(
                {"id": None, "cid": None, "lat": 1.0, "lon": 2.0, "new": True}, **target
            )
            return self.d.candidate(source, ref, t, None, None, "low", "")

        known = {
            cand("photos", "P1")["id"],  # stored unresolved: photos:P1:near:...
            cand("imessage", "M1", cid="77")[
                "id"
            ],  # stored unresolved: imessage:M1:cid:77
        }
        self.assertTrue(self.d.seen_unresolved(cand("photos", "P1", id="ChIJx"), known))
        self.assertTrue(
            self.d.seen_unresolved(cand("imessage", "M1", id="ChIJy", cid="77"), known)
        )
        self.assertFalse(
            self.d.seen_unresolved(cand("imessage", "M1", id="ChIJz", cid="88"), known)
        )
        self.assertFalse(
            self.d.seen_unresolved(cand("photos", "P2", id="ChIJx"), known)
        )
        # The unresolved candidate itself is not a duplicate (its last_run still advances).
        self.assertFalse(self.d.seen_unresolved(cand("photos", "P1"), known))


if __name__ == "__main__":
    unittest.main()
