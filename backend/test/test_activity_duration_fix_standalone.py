"""Standalone test for activity duration filtering logic without dependencies."""

import unittest


def _duration_days(value):
    """Extract duration in days (simplified for testing)."""
    if not isinstance(value, dict):
        return None
    metric = str(value.get("metric", "")).casefold()
    try:
        amount = float(value.get("value", 0))
    except (TypeError, ValueError):
        return None
    
    if metric == "day":
        return amount
    elif metric == "hour":
        return amount / 24.0
    elif metric == "minute":
        return amount / 1440.0
    return None


def _normalize_activity_logic(activity):
    """Simplified activity normalization logic for testing."""
    identifier = activity.get("activityCode")
    name = activity.get("content", {}).get("name")
    
    if not identifier or not name:
        return None
    
    modalities = activity.get("modalities")
    if not isinstance(modalities, list):
        # No modalities, accept
        return {"id": identifier, "name": name, "accepted": True}
    
    parsed = [
        (row, _duration_days(row.get("duration")))
        for row in modalities if isinstance(row, dict)
    ]
    
    known_durations = [duration for _row, duration in parsed if duration is not None]
    
    if known_durations:
        # Keep modalities with duration ≤ 1 day or unknown duration
        one_day_modalities = [
            row for row, duration in parsed if duration is None or duration <= 1
        ]
        
        # Reject only if ALL modalities have known duration > 1 day
        has_valid_modality = any(
            duration is None or duration <= 1
            for _row, duration in parsed
        )
        
        if not has_valid_modality:
            # All modalities are confirmed multi-day, reject
            return None
        
        return {
            "id": identifier,
            "name": name,
            "accepted": True,
            "modalities_kept": len(one_day_modalities),
            "modalities_total": len(modalities)
        }
    
    # No known durations, accept
    return {"id": identifier, "name": name, "accepted": True}


class TestActivityDurationFilteringLogic(unittest.TestCase):
    """Test the activity duration filtering fix."""

    def test_unknown_duration_accepted(self):
        """Test that activities with unknown duration are accepted."""
        activity = {
            "activityCode": "ACT001",
            "content": {"name": "Tower Bridge"},
            "modalities": [{"code": "STD", "duration": None}]
        }
        
        result = _normalize_activity_logic(activity)
        
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "ACT001")

    def test_single_day_accepted(self):
        """Test that single-day activities are accepted."""
        activity = {
            "activityCode": "ACT002",
            "content": {"name": "Walking Tour"},
            "modalities": [{"code": "STD", "duration": {"value": "4", "metric": "HOUR"}}]
        }
        
        result = _normalize_activity_logic(activity)
        
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "ACT002")

    def test_multi_day_only_rejected(self):
        """Test that activities with ALL multi-day modalities are rejected."""
        activity = {
            "activityCode": "ACT003",
            "content": {"name": "3-Day Tour"},
            "modalities": [
                {"code": "M1", "duration": {"value": "3", "metric": "DAY"}},
                {"code": "M2", "duration": {"value": "2", "metric": "DAY"}}
            ]
        }
        
        result = _normalize_activity_logic(activity)
        
        self.assertIsNone(result, "All multi-day should be rejected")

    def test_mixed_durations_accepted(self):
        """Test that activities with at least one valid modality are accepted."""
        activity = {
            "activityCode": "ACT004",
            "content": {"name": "Flexible Tour"},
            "modalities": [
                {"code": "SHORT", "duration": {"value": "4", "metric": "HOUR"}},
                {"code": "LONG", "duration": {"value": "2", "metric": "DAY"}}
            ]
        }
        
        result = _normalize_activity_logic(activity)
        
        self.assertIsNotNone(result)
        self.assertEqual(result["id"], "ACT004")
        # Should keep only single-day modalities
        self.assertEqual(result["modalities_kept"], 1)

    def test_unknown_and_multiday_accepted(self):
        """Test that unknown + multi-day is accepted (unknown is valid)."""
        activity = {
            "activityCode": "ACT005",
            "content": {"name": "Museum Visit"},
            "modalities": [
                {"code": "STD", "duration": None},
                {"code": "EXT", "duration": {"value": "2", "metric": "DAY"}}
            ]
        }
        
        result = _normalize_activity_logic(activity)
        
        self.assertIsNotNone(result, "Unknown duration should allow acceptance")

    def test_no_modalities_accepted(self):
        """Test that activities without modalities are accepted."""
        activity = {
            "activityCode": "ACT006",
            "content": {"name": "Simple Tour"}
        }
        
        result = _normalize_activity_logic(activity)
        
        self.assertIsNotNone(result)

    def test_twelve_activities_filtering(self):
        """Test realistic Trip ID 16 scenario: 12 activities with various durations."""
        activities = []
        
        # 5 with unknown duration (should accept)
        for i in range(5):
            activities.append({
                "activityCode": f"UNKNOWN_{i}",
                "content": {"name": f"Unknown {i}"},
                "modalities": [{"code": "STD", "duration": None}]
            })
        
        # 3 with single-day (should accept)
        for i in range(3):
            activities.append({
                "activityCode": f"SINGLE_{i}",
                "content": {"name": f"Single {i}"},
                "modalities": [{"code": "STD", "duration": {"value": "5", "metric": "HOUR"}}]
            })
        
        # 2 with multi-day only (should reject)
        for i in range(2):
            activities.append({
                "activityCode": f"MULTI_{i}",
                "content": {"name": f"Multi {i}"},
                "modalities": [{"code": "STD", "duration": {"value": "3", "metric": "DAY"}}]
            })
        
        # 2 with mixed (should accept)
        for i in range(2):
            activities.append({
                "activityCode": f"MIXED_{i}",
                "content": {"name": f"Mixed {i}"},
                "modalities": [
                    {"code": "SHORT", "duration": {"value": "4", "metric": "HOUR"}},
                    {"code": "LONG", "duration": {"value": "2", "metric": "DAY"}}
                ]
            })
        
        results = [_normalize_activity_logic(a) for a in activities]
        accepted = [r for r in results if r is not None]
        rejected = [r for r in results if r is None]
        
        # Should accept 10 (5 unknown + 3 single + 2 mixed)
        # Should reject 2 (multi-day only)
        self.assertEqual(len(accepted), 10, f"Expected 10 accepted, got {len(accepted)}")
        self.assertEqual(len(rejected), 2, f"Expected 2 rejected, got {len(rejected)}")

    def test_old_behavior_would_reject_unknown(self):
        """Verify that old code would have rejected unknown duration."""
        # Old code: `if not any(duration is not None and duration <= 1 for _row, duration in parsed): return None`
        # This rejects when NO modality has explicit duration ≤ 1
        
        activity = {
            "activityCode": "UNKNOWN",
            "content": {"name": "Unknown Duration"},
            "modalities": [
                {"code": "M1", "duration": None},
                {"code": "M2", "duration": None}
            ]
        }
        
        # Simulate old logic
        parsed = [(row, _duration_days(row.get("duration"))) for row in activity["modalities"]]
        old_logic_would_accept = any(duration is not None and duration <= 1 for _row, duration in parsed)
        
        self.assertFalse(old_logic_would_accept, "Old logic would reject unknown durations")
        
        # New logic accepts
        result = _normalize_activity_logic(activity)
        self.assertIsNotNone(result, "New logic accepts unknown durations")


if __name__ == "__main__":
    unittest.main()
