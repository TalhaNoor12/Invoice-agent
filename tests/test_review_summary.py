from evals.review_summary import outcome_text, regression_outcomes, review_reason_counts


def test_counts_reviewed_invoices_once_per_reason_type_and_fault_group():
    records = [
        {"route": "needs_review", "fault_type": "wrong_total",
         "reasons": ["ungrounded_amount", "ungrounded_amount", "missing_required_field:tax",
                     "missing_required_field:total"]},
        {"route": "needs_review", "fault_type": None, "reasons": ["ungrounded_amount", "vendor_mismatch"]},
        {"route": "auto_approved", "fault_type": None, "reasons": ["vendor_mismatch"]},
    ]
    counts = review_reason_counts(records)
    assert counts["faulty"]["missing_required_field"] == 1
    assert counts["faulty"]["ungrounded_amount"] == counts["correct"]["ungrounded_amount"] == 1
    assert counts["correct"]["vendor_mismatch"] == 1
    assert counts["correct"]["low_ocr_confidence"] == 0
    assert review_reason_counts([{"route": "needs_review", "fault_type": None}]) is None


def test_regression_outcomes_come_from_saved_standard_scan_rows():
    records = [{"fixture": "invoice-051-en-layout-3", "route": "auto_approved", "reasons": []}]
    results = regression_outcomes("scans-medium", records)
    assert outcome_text(results["invoice-051-en-layout-3"]) == "auto_approved"
    assert regression_outcomes("heldout-medium", records) == {}
