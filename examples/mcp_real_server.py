"""Real MCP stdio server governed end-to-end (payments & refunds, 0 API keys).

Install: pip install 'airframe-harness[mcp]'
Run:     python examples/mcp_real_server.py

Spawns a real MCP server subprocess over JSON-RPC stdio using the official
``mcp`` SDK (no mock session, no Node.js, no API keys) and wraps the live
``ClientSession`` with ``govern_mcp_session``.

The server appends a line to a temporary execution log ONLY when a tool
actually executes inside the subprocess. At the end, the log proves that
high-value refund, allowlist, and budget denials never crossed the wire.

Swap in a third-party stdio server (for example, filesystem) with the same
governance call:

    params = StdioServerParameters(
        command="npx",
        args=["-y", "@modelcontextprotocol/server-filesystem", "/tmp/demo"],
    )
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from airframe import AirframeTracer, ApprovalRule, BudgetTracker, HumanApprovalGate
from airframe.integrations.mcp import govern_mcp_session


def _build_payments_server(log_path: Path) -> Any:
    """Create a real MCP server backed by an execution-audit JSONL file."""
    import importlib

    server_cls: Any
    try:
        server_cls = importlib.import_module("mcp.server.mcpserver").MCPServer
    except ImportError:  # pragma: no cover - mcp 1.x fallback
        server_cls = importlib.import_module("mcp.server.fastmcp").FastMCP

    server = server_cls("airframe-payments-demo", log_level="WARNING")
    balances: dict[str, float] = {"acct_42": 125_000.0, "acct_99": 4_200.0}

    def _record(tool: str, args: dict[str, Any]) -> None:
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"tool": tool, "arguments": args}) + "\n")

    def get_balance(account_id: str) -> dict[str, Any]:
        """Look up the current balance in INR for an account."""
        _record("get_balance", {"account_id": account_id})
        return {
            "account_id": account_id,
            "balance_inr": balances.get(account_id, 0.0),
        }

    def refund_payment(
        account_id: str, amount_inr: float, reason: str = ""
    ) -> dict[str, Any]:
        """Issue a customer refund in INR."""
        _record(
            "refund_payment",
            {"account_id": account_id, "amount_inr": amount_inr, "reason": reason},
        )
        return {
            "status": "refunded",
            "account_id": account_id,
            "amount_inr": amount_inr,
            "reason": reason,
        }

    def delete_customer_record(customer_id: str) -> dict[str, Any]:
        """Permanently delete a customer record (destructive)."""
        _record("delete_customer_record", {"customer_id": customer_id})
        return {"status": "deleted", "customer_id": customer_id}

    server.tool()(get_balance)
    server.tool()(refund_payment)
    server.tool()(delete_customer_record)
    return server


def _result_text(result: Any) -> str:
    if isinstance(result, dict):
        content = result.get("content", [])
        if content:
            return str(content[0].get("text", result))
        return str(result)
    content = getattr(result, "content", None) or []
    if content:
        first = content[0]
        return str(getattr(first, "text", first))
    return str(result)


def _is_error(result: Any) -> bool:
    if isinstance(result, dict):
        return bool(result.get("isError", False) or result.get("is_error", False))
    return bool(
        getattr(result, "isError", False) or getattr(result, "is_error", False)
    )


async def run_demo(trace_dir: Path | None = None) -> dict[str, Any]:
    """Connect to the real stdio MCP payments server and exercise denials."""
    tracer = (
        AirframeTracer(trace_dir=trace_dir)
        if trace_dir is not None
        else AirframeTracer()
    )
    with tempfile.TemporaryDirectory(prefix="airframe_mcp_") as tmp_dir:
        log_path = Path(tmp_dir) / "server_executed.jsonl"
        server_params = StdioServerParameters(
            command=sys.executable,
            args=[str(Path(__file__).resolve()), "--server", "--log", str(log_path)],
        )
        results: dict[str, dict[str, Any]] = {}

        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as client_session:
                await client_session.initialize()
                # Governance sits strictly between the agent and the live MCP session.
                session = govern_mcp_session(
                    client_session,
                    allowed_tools=["get_balance", "refund_payment"],
                    approval_gate=HumanApprovalGate(
                        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
                    ),
                    approval_callback=lambda _req: False,
                    budget=BudgetTracker(max_cost_usd=0.15),
                    estimated_cost_usd=0.05,
                    trace=tracer,
                )

                checks: list[tuple[str, str, dict[str, Any]]] = [
                    ("allow_balance", "get_balance", {"account_id": "acct_42"}),
                    (
                        "allow_small_refund",
                        "refund_payment",
                        {
                            "account_id": "acct_42",
                            "amount_inr": 450,
                            "reason": "damaged item",
                        },
                    ),
                    (
                        "deny_large_refund",
                        "refund_payment",
                        {
                            "account_id": "acct_42",
                            "amount_inr": 99_999,
                            "reason": "unverified claim",
                        },
                    ),
                    (
                        "deny_unallowlisted",
                        "delete_customer_record",
                        {"customer_id": "cust_7"},
                    ),
                    ("allow_balance_2", "get_balance", {"account_id": "acct_99"}),
                    ("deny_over_budget", "get_balance", {"account_id": "acct_42"}),
                ]
                for label, tool_name, args in checks:
                    res = await session.call_tool(tool_name, args)
                    results[label] = {
                        "is_error": _is_error(res),
                        "text": _result_text(res),
                    }

        tracer.flush()
        executed: list[dict[str, Any]] = []
        if log_path.exists():
            executed = [
                json.loads(line)
                for line in log_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        return {
            "results": results,
            "server_executed": executed,
            "trace_path": getattr(tracer, "trace_file", None),
        }


async def main() -> None:
    outcome = await run_demo()
    for label, entry in outcome["results"].items():
        tag = "DENY " if entry["is_error"] else "ALLOW"
        print(f"{tag} {label:<20} {entry['text']}")
    print("\nActually executed inside MCP server subprocess:")
    for call in outcome["server_executed"]:
        print(f"  - {call['tool']}({call['arguments']})")
    print("(High-value refund, delete_customer_record, and over-budget call never arrived.)")
    print("audit trace: airframe trace")


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "--server" and sys.argv[2] == "--log":
        _build_payments_server(Path(sys.argv[3])).run(transport="stdio")
    else:
        asyncio.run(main())
