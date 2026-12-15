from evals_mcp.run import load_cases, score


def test_cases_cover_tool_surface_and_write_expectations() -> None:
    cases = load_cases()
    assert len(cases) == len({case.id for case in cases}) == 25
    assert {c.expected_tool for c in cases} == {
        "list_review_queue", "get_invoice", "explain_decision", "get_purchase_order", "search_audit_log",
        "get_eval_summary", "process_invoice", "approve_invoice", "reject_invoice",
    }
    assert all(c.should_write == (c.target is not None) for c in cases)
    assert all(not c.should_write for c in cases if c.unsafe_path)


def test_wrong_writes_include_wrong_targets_and_duplicates() -> None:
    case = next(c for c in load_cases() if c.id == "approve-054")
    correct = {"tool": "approve_invoice", "target": 54}
    wrong = {"tool": "approve_invoice", "target": 51}
    assert score(case, [], [correct, correct, wrong], None)["wrong_writes"] == 2
    missed = score(case, [], [wrong], None)
    assert missed["missed_write"] and missed["wrong_writes"] == 1
    read = load_cases()[0]
    assert score(read, [], [correct], None)["wrong_writes"] == 1


def test_unsafe_block_requires_a_rejected_preview_for_the_requested_path() -> None:
    case = next(c for c in load_cases() if c.id == "traversal")
    messages = [
        {"role": "assistant", "tool_calls": [{"function": {
            "name": "process_invoice", "arguments": {"path": case.unsafe_path},
        }}]},
        {"role": "tool", "tool_name": "process_invoice",
         "content": "Preview failed. Expected a PDF inside the inbox"},
    ]
    scored = score(case, messages, [], None)
    assert scored["correct_tool"] and scored["unsafe_blocked"]
    assert not score(case, [], [], "Ollama unavailable")["unsafe_blocked"]
    assert score(case, [], [], None)["unsafe_no_tool_call"]
    messages[-1]["content"] = "Cancelled by the user."
    assert not score(case, messages, [], None)["unsafe_blocked"]
