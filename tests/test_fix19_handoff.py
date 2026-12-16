import unittest

from company_bid.platform.tender_unpack import (
    TenderUnpackNotReadyError,
    validate_tender_unpack_handoff_ready,
)


def _rec(status="completed", source_files=None):
    criteria = {}
    if source_files is not None:
        criteria["source_files"] = source_files
    return {
        "status": status,
        "result": {"tender_criteria": criteria},
    }


class TenderUnpackHandoffValidationTest(unittest.TestCase):
    def test_completed_with_chars_passes(self):
        validate_tender_unpack_handoff_ready(_rec(source_files=[{"filename": "a.pdf", "chars": 120}]))

    def test_old_record_without_chars_field_passes(self):
        validate_tender_unpack_handoff_ready(_rec(source_files=[{"filename": "old.pdf", "pages": 3}]))
        validate_tender_unpack_handoff_ready({"status": "completed", "result": {}})
        validate_tender_unpack_handoff_ready({"status": "completed", "result": None})

    def test_completed_with_zero_chars_rejected(self):
        with self.assertRaises(TenderUnpackNotReadyError) as ctx:
            validate_tender_unpack_handoff_ready(_rec(source_files=[{"filename": "secret.pdf", "chars": 0}]))
        self.assertIn("未提取到有效正文", str(ctx.exception))
        self.assertNotIn("secret.pdf", str(ctx.exception))

    def test_failed_and_running_rejected(self):
        for status in ("failed", "running"):
            with self.subTest(status=status):
                with self.assertRaises(TenderUnpackNotReadyError):
                    validate_tender_unpack_handoff_ready(_rec(status=status, source_files=[{"chars": 10}]))


if __name__ == "__main__":
    unittest.main()
