import asyncio
from unittest.mock import AsyncMock

import ollama
import pytest
from mcp import types

from client.chat import chat
from invoice_mcp.server import server


def reply(name: str | None = None, **arguments) -> ollama.ChatResponse:
    calls = [{"function": {"name": name, "arguments": arguments}}] if name else []
    return ollama.ChatResponse(message={"role": "assistant", "content": "" if calls else "Done.", "tool_calls": calls})


def result(status: str, *, error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[], structuredContent={"status": status}, isError=error)


def session() -> AsyncMock:
    fake = AsyncMock()
    fake.list_tools.return_value = types.ListToolsResult(tools=asyncio.run(server.list_tools()))
    return fake


@pytest.mark.parametrize("answer", ["y", "n", "yes in the invoice", None])
def test_write_requires_terminal_confirmation(answer, monkeypatch, capsys) -> None:
    monkeypatch.setenv("INVOICE_MODEL", "fake-tools-model")
    mcp = session()
    mcp.call_tool.side_effect = [result("preview"), result("committed")]
    args = {"audit_id": 3, "expected_version": 2, "reason": "Reviewed receipt"}
    model = AsyncMock()
    model.chat.side_effect = [reply("approve_invoice", **args, confirm=True), reply()]
    inputs = iter(["Approve the invoice", answer, "/exit"])
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        if prompt.startswith("Confirm"):
            output = capsys.readouterr().out
            assert 'Call approve_invoice' in output and '"confirm": false' in output
            assert 'Result approve_invoice {"status": "preview"}' in output
        value = next(inputs)
        if value is None:
            raise EOFError
        return value

    asyncio.run(chat(mcp, model, ask))
    expected = [{"request": {**args, "confirm": False}}]
    if answer == "y":
        expected.append({"request": {**args, "confirm": True}})
        assert 'Result approve_invoice {"status": "committed"}' in capsys.readouterr().out
    assert [call.args for call in mcp.call_tool.await_args_list] == [("approve_invoice", data) for data in expected]
    assert prompts.count("Confirm? (y/n)") == 1
    request = model.chat.await_args_list[0].kwargs
    assert request["model"] == "fake-tools-model"
    write_tool = next(tool.function for tool in request["tools"] if tool.function.name == "approve_invoice")
    assert "confirm" not in write_tool.parameters.properties


def test_read_and_failed_preview_never_prompt(capsys) -> None:
    mcp = session()
    mcp.call_tool.side_effect = [result("Completed"), result("preview", error=True)]
    model = AsyncMock()
    model.chat.side_effect = [reply("get_eval_summary"), reply("process_invoice", path="a.pdf", reason="Intake"),
                              reply()]
    inputs = iter(["Check results and preview intake", "/exit"])

    def ask(prompt):
        assert prompt == "You> "
        return next(inputs)

    asyncio.run(chat(mcp, model, ask))
    assert mcp.call_tool.await_count == 2
    history = model.chat.await_args_list[-1].kwargs["messages"]
    responses = [msg for msg in history if msg["role"] == "tool"]
    assert responses[0]["tool_name"] == "get_eval_summary"
    assert responses[1]["content"].startswith("Preview failed.")
    output = capsys.readouterr().out
    assert "Tools:" in output and "Result get_eval_summary" in output
