import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import known_slot as k


class LBTPinTest(unittest.TestCase):
    def test_existing_candidates_cannot_be_substituted(self):
        for candidate in ("", "not-a-hash", k.CANDIDATE_SHA, k.TXDIAG_SHA, k.DUTY10_SHA, k.LBT_V1_SHA256):
            with self.subTest(candidate=candidate), patch.object(k, "LBT_SHA256", candidate), \
                    patch.object(k, "LBT_SIZE", 300000), self.assertRaises(ValueError):
                k.candidate_pin("lbt10v2")

    def test_size_and_fresh_profile_approval_required(self):
        with patch.object(k, "LBT_SHA256", "a" * 64), patch.object(k, "LBT_SIZE", 0):
            with self.assertRaises(ValueError):
                k.candidate_pin("lbt10v2")
        for other_approval in (b'{"duty10_approval": {"authorized": true}}', b'{}'):
            with self.assertRaisesRegex(ValueError, "lbt10v2_approval"):
                k.load_profile_metadata(other_approval, "lbt10v2")

    def test_historical_kit_is_still_decodable(self):
        self.assertEqual(k.candidate_pin("lbt10"), (k.LBT_V1_SHA256, 302224))
