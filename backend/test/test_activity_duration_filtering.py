"""Test Hotelbeds activity duration filtering and normalization."""

import unittest
import sys
from pathlib import Path

# Add backend to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from tools.daily_activity_search import _normalize_activity


class TestActivityDurationFiltering(unittest.TestCase):
    """Test that activities with unknown or single-day durations are accepted."""

    def test_activity_with_unknown_duration_accepted(self):
        """Test that activities with no duration specified are accepted."""
        activity = {
            "activityCode": "ACT001",
            "content": {"name": "Tower Bridge Tour"},
            "modalities": [
                {"code": "MOD1", "duration": None, "amountUnitType": "PER_PERSON"}
            ]
        }
        
        result = _normalize_activity(activity, {"LON"})
        
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "ACT001")
        self.assertEqual(result["name"], "Tower Bridge Tour")

    def test_activity_with_single_day_duration_accepted(self):
        """Test that activities with ≤1 day duration are accepted."""
        activity = {
            "activityCode": "ACT002",
            "content": {"name": "Westminster Walking Tour"},
            "modalities": [
                {"code": "MOD1", "duration": {"value": "4", "metric": "HOUR"}}
            ]
        }
        
        result = _normalize_activity(activity, {"LON"})
        
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "ACT002")

    def test_activity_with_multi_day_only_rejected(self):
        """Test that activities with ALL modalities > 1 day are rejected."""
        activity = {
            "activityCode": "ACT003",
            "content": {"name": "3-Day Scotland Tour"},
            "modalities": [
                {"code": "MOD1", "duration": {"value": "3", "metric": "DAY"}},
                {"code": "MOD2", "duration": {"value": "2", "metric": "DAY"}}
            ]
        }
        
        result = _normalize_activity(activity, {"LON"})
        
        # All modalities are multi-day, should be rejected
        self.assertIsNone(result)

    def test_activity_mixed_durations_accepted(self):
        """Test that activities with at least one single-day modality are accepted."""
        activity = {
            "activityCode": "ACT004",
            "content": {"name": "London Eye Experience"},
            "modalities": [
                {"code": "SHORT", "duration": {"value": "2", "metric": "HOUR"}},
                {"code": "LONG", "duration": {"value": "2", "metric": "DAY"}}
            ]
        }
        
        result = _normalize_activity(activity, {"LON"})
        
        # Has at least one single-day option, should be accepted
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "ACT004")
        # Should filter to only single-day modalities
        self.assertEqual(len(result["provider_data"]["modalities"]), 1)
        self.assertEqual(result["provider_data"]["modalities"][0]["code"], "SHORT")

    def test_activity_unknown_and_multiday_accepted(self):
        """Test that activities with unknown + multi-day durations are accepted."""
        activity = {
            "activityCode": "ACT005",
            "content": {"name": "British Museum Visit"},
            "modalities": [
                {"code": "STANDARD", "duration": None},
                {"code": "EXTENDED", "duration": {"value": "2", "metric": "DAY"}}
            ]
        }
        
        result = _normalize_activity(activity, {"LON"})
        
        # Has unknown duration modality, should be accepted
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "ACT005")

    def test_activity_no_modalities_accepted(self):
        """Test that activities with no modalities field are accepted."""
        activity = {
            "activityCode": "ACT006",
            "content": {"name": "Simple Tour"}
        }
        
        result = _normalize_activity(activity, {"LON"})
        
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "ACT006")

    def test_activity_empty_modalities_accepted(self):
        """Test that activities with empty modalities list are accepted."""
        activity = {
            "activityCode": "ACT007",
            "content": {"name": "Basic Activity"},
            "modalities": []
        }
        
        result = _normalize_activity(activity, {"LON"})
        
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "ACT007")

    def test_twelve_activities_different_durations(self):
        """Test realistic scenario: 12 Hotelbeds activities with various durations."""
        activities = [
            # 1-5: Unknown durations (should accept)
            *[{
                "activityCode": f"ACT{i:03d}",
                "content": {"name": f"Activity {i}"},
                "modalities": [{"code": "STD", "duration": None}]
            } for i in range(1, 6)],
            
            # 6-8: Single-day explicit (should accept)
            *[{
                "activityCode": f"ACT{i:03d}",
                "content": {"name": f"Day Tour {i}"},
                "modalities": [{"code": "DAY", "duration": {"value": "6", "metric": "HOUR"}}]
            } for i in range(6, 9)],
            
            # 9-10: Multi-day only (should reject)
            *[{
                "activityCode": f"ACT{i:03d}",
                "content": {"name": f"Multi-Day {i}"},
                "modalities": [{"code": "LONG", "duration": {"value": "3", "metric": "DAY"}}]
            } for i in range(9, 11)],
            
            # 11-12: Mixed (should accept, filter to single-day)
            *[{
                "activityCode": f"ACT{i:03d}",
                "content": {"name": f"Flexible {i}"},
                "modalities": [
                    {"code": "SHORT", "duration": {"value": "4", "metric": "HOUR"}},
                    {"code": "LONG", "duration": {"value": "2", "metric": "DAY"}}
                ]
            } for i in range(11, 13)]
        ]
        
        results = [_normalize_activity(act, {"LON"}) for act in activities]
        accepted = [r for r in results if r is not None]
        rejected = [r for r in results if r is None]
        
        # Should accept 10 activities (5 unknown + 3 single-day + 2 mixed)
        # Should reject 2 activities (multi-day only)
        self.assertEqual(len(accepted), 10, f"Expected 10 accepted, got {len(accepted)}")
        self.assertEqual(len(rejected), 2, f"Expected 2 rejected, got {len(rejected)}")

    def test_destination_code_filtering_still_works(self):
        """Test that destination code validation is not affected."""
        activity = {
            "activityCode": "ACT999",
            "content": {"name": "Paris Tour"},
            "modalities": [{"code": "STD", "duration": None}]
        }
        
        # Request London (LON), activity is for different destination
        # This would need proper destination code in activity data to test fully
        result = _normalize_activity(activity, {"LON"})
        
        # Should accept since no destination code in activity (subset check passes)
        self.assertIsNotNone(result)


if __name__ == "__main__":
    unittest.main()
