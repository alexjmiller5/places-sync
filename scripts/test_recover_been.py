#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""CLI regressions use a fake soma executable, never a personal database."""

import importlib.util
import datetime
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "recover_been", Path(__file__).with_name("recover_been.py")
)
RECOVERY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RECOVERY)


FAKE_SOMA = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["CALL_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
scenario = os.environ["SCENARIO"]
if args[0] == "sql":
    if scenario == "empty_provenance" and "FROM provenance" in args[1]:
        sys.exit(0)
    if scenario == "summary_source_failure" and "SELECT * FROM provenance" in args[1]:
        print(json.dumps([dict(id="photo:photo-1:place-1", from_kind="photo", from_ref="photo-1",
                              to_ref="place-1", rel="evidence_of", field="date_went")]))
    elif scenario == "deferred_ref" and "SELECT * FROM provenance" in args[1]:
        print(json.dumps([dict(id="imessage:message-2:place-1", from_kind="imessage", from_ref="message-2",
                              to_ref="place-1", rel="evidence_of", field="date_went")]))
    elif scenario in {"existing_mention", "revoked_during_review"} and "SELECT * FROM provenance" in args[1]:
        print(json.dumps([dict(id="timeline_visit:1704110400:place-1", from_kind="timeline_visit",
                              from_ref="1704110400", to_ref="place-1", rel="mentions", field=None)]))
    elif args[1].startswith("UPDATE provenance"):
        print('[]' if scenario == 'revoked_during_review' else '[{"id":"timeline_visit:1704110400:place-1"}]')
    elif args[1].startswith("UPDATE places"):
        print('[ {"id": "place-1"} ]')
    elif args[1].startswith("SELECT id,name"):
        print(json.dumps([dict(id="place-1", name="Test Venue", lat=1, lon=1,
                              address="1 Example Street", status="Been" if scenario == "summary_source_failure" else "Want")]))
    else:
        print("[]")
elif args[0] == "archive":
    if scenario == "summary_source_failure":
        print("source unavailable", file=sys.stderr)
        sys.exit(1)
    if scenario == "source_failure" and "location_visits" in args[-1]:
        print('[{"place_id":"place-1","start_tst":1704110400}]')
        print("source unavailable", file=sys.stderr)
        sys.exit(1)
    if scenario == "bad_json":
        print('{"error": "unavailable", "rows": []}')
    elif scenario == "truncated_json":
        print('[{"place_id":"place-1","start_tst":1704110400}')
    elif "location_visits" in args[-1] and scenario not in {"empty", "reviewed_ride"}:
        print('[{"place_id":"place-1","start_tst":1704110400}]')
    elif "location_photos" in args[-1] and scenario == "nearby_photo":
        print(json.dumps([dict(uuid="photo-1", lat=1, lon=1, tst=1577880000)]))
    elif "location_uber" in args[-1] and scenario == "reviewed_ride":
        print(json.dumps([dict(uuid="ride-1", begin=1704110400, waypoints=["1 Example Street", "1 Example St"])]))
    else:
        print("[]")
elif args[0] == "insert":
    rows = json.load(sys.stdin)
    with open(os.environ["CALL_LOG"], "a") as log:
        log.write(json.dumps(["rows", rows]) + "\n")
    if len({x["id"] for x in rows}) != len(rows):
        print("duplicate pending IDs", file=sys.stderr)
        sys.exit(1)
    if scenario == "existing_mention" and any(x['id']=="timeline_visit:1704110400:place-1" for x in rows):
        print("UNIQUE constraint failed: provenance.id", file=sys.stderr)
        sys.exit(1)
    if scenario == "insert_failure":
        print("evidence rejected", file=sys.stderr)
        sys.exit(1)
    print('{"inserted":1}')
"""


class RecoveryCLI(unittest.TestCase):
    def test_existing_summary_uses_resolved_sources_without_discovering_visits(self):
        result, calls = self.run_cli(
            "summary_source_failure", summaries_only=True,
            resolved=[{"from_kind": "photo", "from_ref": "photo-1", "date": "2024-01-01"}],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call[0] in {"archive", "insert"} for call in calls))
        updates = [call[1] for call in calls if call[0] == "sql" and call[1].startswith("UPDATE")]
        self.assertEqual(len(updates), 1)
        self.assertIn("UPDATE places SET date_went='2024-01-01'", updates[0])
        self.assertNotIn("SET status", updates[0])

    def test_summary_only_rejects_new_visit_confirmation(self):
        result, calls = self.run_cli("normal", summaries_only=True, confirm=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot confirm", result.stderr)
        self.assertEqual(calls, [])

    def test_missing_timezone_blocks_confirmed_visit_before_writes(self):
        result, calls = self.run_cli("normal", confirm=True, source_timezones=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("reviewed date", result.stderr)
        self.assertFalse(any(call[0] == "insert" or (call[0] == "sql" and call[1].startswith("UPDATE")) for call in calls))

    def run_cli(
        self,
        scenario,
        apply=True,
        confirm=False,
        resolved=None,
        approve_evidence=True,
        discovered=None,
        defer=None,
        source_timezones=True,
        summaries_only=False,
    ):
        with tempfile.TemporaryDirectory() as directory:
            soma = Path(directory, "soma")
            soma.write_text(FAKE_SOMA)
            soma.chmod(0o755)
            log = Path(directory, "calls.jsonl")
            env = dict(
                os.environ,
                SCENARIO=scenario,
                CALL_LOG=str(log),
                PATH=directory + os.pathsep + os.environ["PATH"],
            )
            dates = Path(directory, "dates.json")
            dates.write_text(json.dumps(resolved or []))
            found = Path(directory, "discovered.json")
            found.write_text(json.dumps(discovered or {}))
            deferred = Path(directory, "deferred.json")
            deferred.write_text(json.dumps(defer or []))
            zones = Path(directory, "zones.json")
            zones.write_text(json.dumps([
                {"from_kind": "timeline_visit", "from_ref": "1704110400", "timezone": "UTC"},
                {"from_kind": "photo", "from_ref": "photo-1", "timezone": "UTC"},
            ]))
            result = subprocess.run(
                [sys.executable, str(Path(__file__).with_name("recover_been.py"))]
                + (["--apply"] if apply else [])
                + (["--summaries-only"] if summaries_only else [])
                + (["--source-timezones", str(zones)] if source_timezones else [])
                + (["--confirm-place", "place-1"] if confirm else [])
                + (
                    [
                        "--confirm-evidence",
                        "uber_ride:ride-1:place-1"
                        if scenario == "reviewed_ride"
                        else "timeline_visit:1704110400:place-1",
                    ]
                    if confirm and approve_evidence
                    else []
                )
                + (["--resolved-dates", str(dates)] if resolved is not None else [])
                + (["--discovered", str(found)] if discovered is not None else [])
                + (["--defer", str(deferred)] if defer is not None else []),
                # All fixtures are invented and the fake CLI is the only data source.
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            calls = (
                [json.loads(line) for line in log.read_text().splitlines()]
                if log.exists()
                else []
            )
            return result, calls

    def assert_no_writes(self, calls):
        self.assertFalse(
            any(
                c[0] == "insert" or (c[0] == "sql" and c[1].startswith("UPDATE"))
                for c in calls
            ),
            calls,
        )

    def test_source_failure_stops_before_any_write(self):
        result, calls = self.run_cli("source_failure")
        self.assertNotEqual(result.returncode, 0)
        self.assert_no_writes(calls)

    def test_wrong_shape_is_not_an_empty_source(self):
        result, calls = self.run_cli("bad_json")
        self.assertNotEqual(result.returncode, 0)
        self.assert_no_writes(calls)

    def test_truncated_output_is_not_partial_evidence(self):
        result, calls = self.run_cli("truncated_json")
        self.assertNotEqual(result.returncode, 0)
        self.assert_no_writes(calls)

    def test_evidence_failure_prevents_place_mutation(self):
        result, calls = self.run_cli("insert_failure")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(
            any(c[0] == "sql" and c[1].startswith("UPDATE") for c in calls)
        )

    def test_dry_run_never_writes(self):
        result, calls = self.run_cli("success", apply=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_no_writes(calls)

    def test_success_writes_evidence_before_place(self):
        result, calls = self.run_cli("success", confirm=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        insert = next(i for i, c in enumerate(calls) if c[0] == "insert")
        updates = [
            i
            for i, c in enumerate(calls)
            if c[0] == "sql" and c[1].startswith("UPDATE")
        ]
        self.assertTrue(updates)
        self.assertTrue(all(i > insert for i in updates))

    def test_apply_does_not_approve_a_visit(self):
        result, calls = self.run_cli("success")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(c[0] == "sql" and "SET status=" in c[1] for c in calls))

    def test_empty_success_is_a_valid_source(self):
        result, _ = self.run_cli("empty", apply=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_confirming_an_existing_mention_updates_instead_of_inserting(self):
        result, calls = self.run_cli("existing_mention", confirm=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(
            any(c[0] == "sql" and c[1].startswith("UPDATE provenance") for c in calls)
        )
        self.assertTrue(any(c[0] == "sql" and "SET status=" in c[1] for c in calls))

    def test_revocation_during_review_prevents_place_mutation(self):
        result, calls = self.run_cli("revoked_during_review", confirm=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(
            any(c[0] == "sql" and c[1].startswith("UPDATE places") for c in calls)
        )

    def test_reviewed_ride_can_confirm_a_visit(self):
        result, calls = self.run_cli(
            "reviewed_ride",
            confirm=True,
            resolved=[
                {"from_kind": "uber_ride", "from_ref": "ride-1", "date": "2024-01-01"}
            ],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c[0] == "sql" and "SET status=" in c[1] for c in calls))

    def test_discovered_message_confirms_a_visit_with_unknown_date(self):
        result, calls = self.run_cli(
            "empty",
            discovered={
                "edges": [
                    {
                        "from_kind": "imessage",
                        "from_ref": "message-1",
                        "place_id": "place-1",
                        "detail": '{"cue": "went here"}',
                    }
                ],
                "resolved_dates": [
                    {"from_kind": "imessage", "from_ref": "message-1", "date": None}
                ],
                "confirm_place": ["place-1"],
                "confirm_evidence": ["imessage:message-1:place-1"],
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = next(c[1] for c in calls if c[0] == "rows")
        self.assertEqual(
            [(r["id"], r["rel"], r["field"]) for r in rows],
            [("imessage:message-1:place-1", "evidence_of", None)],
        )
        self.assertTrue(any(c[0] == "sql" and "SET status=" in c[1] for c in calls))
        self.assertFalse(any(c[0] == "sql" and "date_went=" in c[1] for c in calls))
        self.assertTrue(
            any(c[0] == "sql" and "SET visit_count=1 " in c[1] for c in calls)
        )

    def test_place_confirmation_does_not_approve_sources(self):
        result, calls = self.run_cli("success", confirm=True, approve_evidence=False)
        self.assertNotEqual(result.returncode, 0)
        self.assert_no_writes(calls)

    def test_confirmed_timeline_does_not_approve_nearby_older_photo(self):
        result, calls = self.run_cli("nearby_photo", confirm=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        dates = [c[1] for c in calls if c[0] == "sql" and "SET date_went=" in c[1]]
        self.assertEqual(len(dates), 1)
        self.assertIn("2024-01-01", dates[0])
        self.assertNotIn("2020-01-01", dates[0])

    def test_unresolved_reference_blocks_apply(self):
        result, calls = self.run_cli("deferred_ref")
        self.assertNotEqual(result.returncode, 0)
        self.assert_no_writes(calls)

    def test_deferred_reference_leaves_only_its_place_unchanged(self):
        result, calls = self.run_cli(
            "deferred_ref", defer=[{"from_kind": "imessage", "from_ref": "message-2"}]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(c[0] == "insert" for c in calls))
        self.assertFalse(any(c[0] == "sql" and "SET date_went=" in c[1] for c in calls))

    def test_deferring_another_reference_still_blocks(self):
        result, calls = self.run_cli(
            "deferred_ref", defer=[{"from_kind": "imessage", "from_ref": "message-9"}]
        )
        self.assertNotEqual(result.returncode, 0)
        self.assert_no_writes(calls)

    def test_confirmed_visit_writes_last_visit_and_count_after_the_flip(self):
        result, calls = self.run_cli("success", confirm=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = [c[1] for c in calls if c[0] == "sql" and "SET date_went=" in c[1]]
        self.assertEqual(len(summary), 1)
        self.assertIn("last_went='2024-01-01'", summary[0])
        self.assertIn("visit_count=1 ", summary[0])
        # Guarded on the post-flip status and every prior summary value.
        self.assertIn("status='Been'", summary[0])
        self.assertIn("last_went IS NULL", summary[0])
        self.assertIn("visit_count IS NULL", summary[0])

    def test_empty_provenance_output_prevents_all_writes(self):
        result, calls = self.run_cli("empty_provenance")
        self.assertNotEqual(result.returncode, 0)
        self.assert_no_writes(calls)


def summary(first, source, last, count):
    return {
        "date_went": first,
        "date_went_source": source,
        "last_went": last,
        "visit_count": count,
    }


class DateRefresh(unittest.TestCase):
    def test_visit_day_rolls_at_four_am_in_observed_timezone(self):
        def stamp(value):
            return datetime.datetime.fromisoformat(value).timestamp()
        self.assertEqual(RECOVERY.d8(stamp("2024-07-02T03:30:00+00:00"), "America/New_York"), "2024-07-01")
        self.assertEqual(RECOVERY.d8(stamp("2024-07-02T07:59:00+00:00"), "America/New_York"), "2024-07-01")
        self.assertEqual(RECOVERY.d8(stamp("2024-07-02T08:00:00+00:00"), "America/New_York"), "2024-07-02")
        self.assertEqual(RECOVERY.d8(stamp("2024-01-02T08:30:00+00:00"), "America/New_York"), "2024-01-01")
        self.assertEqual(RECOVERY.d8(stamp("2024-01-02T09:00:00+00:00"), "America/New_York"), "2024-01-02")
        self.assertEqual(RECOVERY.d8(stamp("2024-07-01T23:30:00+00:00"), "Europe/Madrid"), "2024-07-01")

    def place(
        self, date="2020-01-01", source="photo", status="Been", last=None, count=None
    ):
        return {
            "id": "place-1",
            "status": status,
            "date_went": date,
            "date_went_source": source,
            "last_went": last,
            "visit_count": count,
        }

    def edge(self, kind="photo", ref="photo-1", **changes):
        return dict(
            id=f"{kind}:{ref}:place-1",
            from_kind=kind,
            from_ref=ref,
            to_ref="place-1",
            rel="evidence_of",
            field="date_went",
            **changes,
        )

    def test_corrected_date_can_move_later(self):
        updates, missing = RECOVERY.refresh_dates(
            [self.place()], [self.edge()], {("photo", "photo-1"): "2021-02-03"}
        )
        self.assertEqual(
            updates, {"place-1": summary("2021-02-03", "photo", "2021-02-03", 1)}
        )
        self.assertFalse(missing)

    def test_revoked_evidence_is_excluded(self):
        updates, missing = RECOVERY.refresh_dates(
            [self.place()], [self.edge(deleted_at="2026-01-01")], {}
        )
        self.assertEqual(updates, {"place-1": summary(None, None, None, 1)})
        self.assertFalse(missing)

    def test_unreadable_source_is_not_revocation(self):
        updates, missing = RECOVERY.refresh_dates([self.place()], [self.edge()], {})
        self.assertEqual(updates, {})
        self.assertEqual(missing, ["photo:photo-1:place-1"])

    def test_local_message_date_participates(self):
        edges = [self.edge(), self.edge("imessage", "message-1")]
        resolved = {
            ("photo", "photo-1"): "2024-01-02",
            ("imessage", "message-1"): "2024-01-01",
        }
        updates, missing = RECOVERY.refresh_dates([self.place()], edges, resolved)
        self.assertEqual(
            updates, {"place-1": summary("2024-01-01", "imessage", "2024-01-02", 2)}
        )
        self.assertFalse(missing)

    def test_reviewed_card_charge_date_participates(self):
        updates, missing = RECOVERY.refresh_dates(
            [self.place()],
            [self.edge("txn", "test-bank:charge-1")],
            {("txn", "test-bank:charge-1"): "2024-01-01"},
        )
        self.assertEqual(
            updates, {"place-1": summary("2024-01-01", "txn", "2024-01-01", 1)}
        )
        self.assertFalse(missing)

    def test_reviewed_attendance_email_adds_a_visit_day(self):
        updates, missing = RECOVERY.refresh_dates(
            [self.place()],
            [self.edge(), self.edge("email", "receipt-1")],
            {("photo", "photo-1"): "2024-01-02", ("email", "receipt-1"): "2024-01-01"},
        )
        self.assertEqual(
            updates, {"place-1": summary("2024-01-01", "email", "2024-01-02", 2)}
        )
        self.assertFalse(missing)

    def test_manual_summary_is_preserved(self):
        updates, missing = RECOVERY.refresh_dates(
            [self.place(source="manual")],
            [self.edge()],
            {("photo", "photo-1"): "2019-01-01"},
        )
        self.assertEqual(
            updates, {"place-1": summary("2020-01-01", "manual", "2020-01-01", 2)}
        )
        self.assertFalse(missing)

    def test_manual_summary_counts_as_a_visit_day(self):
        updates, missing = RECOVERY.refresh_dates(
            [self.place(source="manual")],
            [self.edge()],
            {("photo", "photo-1"): "2021-05-06"},
        )
        self.assertEqual(
            updates, {"place-1": summary("2020-01-01", "manual", "2021-05-06", 2)}
        )
        self.assertFalse(missing)

    def test_manual_place_still_reports_unresolved_references(self):
        updates, missing = RECOVERY.refresh_dates(
            [self.place(source="manual")], [self.edge()], {}
        )
        self.assertEqual(updates, {})
        self.assertEqual(missing, ["photo:photo-1:place-1"])

    def test_manual_unknown_date_overrides_photo(self):
        updates, missing = RECOVERY.refresh_dates(
            [self.place()],
            [self.edge(), self.edge("manual", "review-1")],
            {("photo", "photo-1"): "2019-01-01", ("manual", "review-1"): None},
        )
        # The first visit is unknown; the dated photo is still a known visit.
        self.assertEqual(updates, {"place-1": summary(None, None, "2019-01-01", 1)})
        self.assertFalse(missing)

    def test_mentions_never_supply_a_visit_date(self):
        edge = self.edge()
        edge["rel"] = "mentions"
        updates, missing = RECOVERY.refresh_dates(
            [self.place(date=None, source=None, status="Want")],
            [edge],
            {("photo", "photo-1"): "2020-01-01"},
        )
        self.assertEqual(updates, {})
        self.assertFalse(missing)

    def test_summary_guard_detects_revoked_or_retargeted_evidence(self):
        db = sqlite3.connect(":memory:")
        db.execute(
            "CREATE TABLE provenance(id,from_kind,from_ref,to_kind,to_ref,rel,field,deleted_at)"
        )
        db.execute(
            "INSERT INTO provenance VALUES('photo:photo-1:place-1','photo','photo-1','places','place-1','evidence_of','date_went',NULL)"
        )
        guard = RECOVERY.evidence_guard("place-1", [self.edge()])
        self.assertEqual(db.execute("SELECT " + guard).fetchone()[0], 1)
        db.execute("UPDATE provenance SET deleted_at='2026-01-01'")
        self.assertEqual(db.execute("SELECT " + guard).fetchone()[0], 0)
        db.execute("UPDATE provenance SET deleted_at=NULL,from_ref='other'")
        self.assertEqual(db.execute("SELECT " + guard).fetchone()[0], 0)
        db.close()

    def test_delivery_source_is_not_a_supported_visit_date(self):
        with self.assertRaisesRegex(ValueError, "Unsupported visit-date source"):
            RECOVERY.refresh_dates(
                [self.place()],
                [self.edge("ubereats_store", "store-1")],
                {("ubereats_store", "store-1"): "2024-01-01"},
            )

    def test_unknown_date_remains_unknown(self):
        updates, missing = RECOVERY.refresh_dates(
            [self.place(date=None, source=None)],
            [self.edge()],
            {("photo", "photo-1"): None},
        )
        # Unknown-date evidence of a Been place is one visit.
        self.assertEqual(updates, {"place-1": summary(None, None, None, 1)})
        self.assertFalse(missing)

    def test_multiple_visits_count_distinct_days(self):
        edges = [
            self.edge("photo", "photo-1"),
            self.edge("photo", "photo-2"),
            self.edge("timeline_visit", "100"),
        ]
        resolved = {
            ("photo", "photo-1"): "2024-01-01",
            ("photo", "photo-2"): "2024-03-05",
            ("timeline_visit", "100"): "2024-02-01",
        }
        updates, _ = RECOVERY.refresh_dates([self.place()], edges, resolved)
        self.assertEqual(
            updates, {"place-1": summary("2024-01-01", "photo", "2024-03-05", 3)}
        )

    def test_same_day_observations_are_one_visit(self):
        edges = [
            self.edge("photo", "photo-1"),
            self.edge("photo", "photo-2"),
            self.edge("timeline_visit", "100"),
            self.edge("imessage", "message-1"),
        ]
        resolved = {
            ("photo", "photo-1"): "2024-01-01",
            ("photo", "photo-2"): "2024-01-01",
            ("timeline_visit", "100"): "2024-01-01",
            ("imessage", "message-1"): "2024-01-02",
        }
        updates, _ = RECOVERY.refresh_dates([self.place()], edges, resolved)
        self.assertEqual(
            updates,
            {"place-1": summary("2024-01-01", "timeline_visit", "2024-01-02", 2)},
        )

    def test_revoked_last_evidence_moves_last_visit_back(self):
        edges = [
            self.edge("photo", "photo-1"),
            self.edge("photo", "photo-2", deleted_at="2026-01-01"),
        ]
        resolved = {("photo", "photo-1"): "2024-01-01"}
        updates, missing = RECOVERY.refresh_dates(
            [self.place("2024-01-01", "photo", last="2024-05-01", count=2)],
            edges,
            resolved,
        )
        self.assertEqual(
            updates, {"place-1": summary("2024-01-01", "photo", "2024-01-01", 1)}
        )
        self.assertFalse(missing)

    def test_unknown_dates_add_no_visit_beside_dated_evidence(self):
        edges = [self.edge("photo", "photo-1"), self.edge("imessage", "message-1")]
        resolved = {
            ("photo", "photo-1"): "2024-01-01",
            ("imessage", "message-1"): None,
        }
        updates, _ = RECOVERY.refresh_dates([self.place(None, None)], edges, resolved)
        self.assertEqual(
            updates, {"place-1": summary("2024-01-01", "photo", "2024-01-01", 1)}
        )

    def test_visit_count_is_null_unless_been(self):
        resolved = {("photo", "photo-1"): "2024-01-01"}
        updates, _ = RECOVERY.refresh_dates(
            [
                self.place(
                    "2024-01-01", "photo", status="Want", last="2024-01-01", count=3
                )
            ],
            [self.edge()],
            resolved,
        )
        self.assertEqual(
            updates, {"place-1": summary("2024-01-01", "photo", "2024-01-01", None)}
        )

    def test_current_summary_is_not_rewritten(self):
        updates, missing = RECOVERY.refresh_dates(
            [self.place("2024-01-01", "photo", last="2024-01-01", count=1)],
            [self.edge()],
            {("photo", "photo-1"): "2024-01-01"},
        )
        self.assertEqual(updates, {})
        self.assertFalse(missing)

    def test_integer_literals_stay_numeric(self):
        self.assertEqual(RECOVERY.sql_literal(3), "3")
        self.assertEqual(RECOVERY.sql_literal("O'Neil"), "'O''Neil'")
        self.assertEqual(RECOVERY.sql_literal(None), "NULL")


if __name__ == "__main__":
    unittest.main()
