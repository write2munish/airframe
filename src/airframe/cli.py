"""Airframe CLI: demo, info, trace, report. Governance core only."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape as markup_escape
from rich.tree import Tree as RichTree

import airframe

app = typer.Typer(
    name="airframe",
    help="Airframe: the governance harness for AI agents.",
    add_completion=False,
)
console = Console()


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"Airframe version {airframe.__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Optional[bool] = typer.Option(
        None, "--version", "-v", help="Show Airframe version and exit.",
        callback=_version_callback, is_eager=True,
    ),
) -> None:
    """Airframe: the governance harness for AI agents."""


@app.command()
def demo() -> None:
    """Run the flagship governance demo: 1 allow, 3 denials, 0 API keys."""
    from airframe.demo import main as demo_main

    demo_main()


@app.command()
def info() -> None:
    """Display version and governance surface."""
    console.print("[bold cyan]✈️  Airframe — governance harness for AI agents[/bold cyan]")
    console.print(f"Version: [green]{airframe.__version__}[/green]")
    console.print("\n[bold]Governance core:[/bold]")
    console.print("  • allowlists, human-approval gates, atomic budget gating")
    # Escape the extra names: rich reads [pii] as markup and
    # drops it from the output (#84 item 4).
    console.print(
        "  • executable guards + sensors "
        "(incl. Presidio PII, \\[pii] extra)"
    )
    console.print(
        "  • audit traces; adapters: LangGraph (\\[langgraph]), "
        "MCP (\\[mcp]), OpenAI Agents (\\[openai-agents]), "
        "CrewAI (\\[crewai])"
    )
    console.print("\nTry: [cyan]airframe demo[/cyan]")


@app.command()
def trace(
    path: Optional[str] = typer.Argument(None, help="Trace file or trace_id prefix."),
    json_output: bool = typer.Option(False, "--json", help="Export JSON tree."),
) -> None:
    """Inspect the latest audit trace tree."""
    from airframe.telemetry import build_trace_tree, load_trace

    trace_dir = Path(".airframe/traces")
    if path and Path(path).is_file():
        trace_file = Path(path)
    else:
        files = sorted(trace_dir.glob("*.jsonl")) if trace_dir.is_dir() else []
        if path:
            files = [f for f in files if f.stem.startswith(path)]
        if not files:
            console.print("[red]No traces found.[/red]")
            raise typer.Exit(code=1)
        # Newest by modification time, not lexicographically last
        # (trace ids are random hex).
        trace_file = max(
            files, key=lambda f: (f.stat().st_mtime_ns, f.name)
        )
    tree = build_trace_tree(load_trace(trace_file))
    if json_output:
        console.print_json(json.dumps(tree))
        return

    def render(node: dict[str, object], parent: RichTree) -> None:
        attrs = node.get("attributes") or {}
        assert isinstance(attrs, dict)
        label = str(node.get("name", "span"))
        decision = attrs.get("decision")
        if decision:
            label += f" [{decision}]"
        if node.get("status") and node["status"] != "OK":
            label += f" status={node['status']}"
        if node.get("duration_ms") is not None:
            label += f" {node['duration_ms']:.1f}ms"
        reason = attrs.get("reason") or node.get("error")
        if reason:
            label += f" — {reason}"
        branch = parent.add(markup_escape(label))
        children = node.get("children") or []
        assert isinstance(children, list)
        for child in children:
            render(child, branch)

    root = RichTree(markup_escape(f"Trace {trace_file.stem}"))
    for node in tree.get("roots", []):
        render(node, root)
    console.print(root)


@app.command()
def report(
    path: Optional[str] = typer.Argument(
        None, help="Trace file or directory (default: .airframe/traces)."
    ),
    json_output: bool = typer.Option(False, "--json", help="Export JSON."),
    top: int = typer.Option(10, "--top", help="Top denial reasons to show."),
) -> None:
    """Aggregate denials by kind/tool/reason from audit traces.

    Tune allowlists and approval rules from evidence: which tools
    get denied, under which reason_code, and why.
    """
    from airframe.report import build_denial_report

    target = Path(path) if path else Path(".airframe/traces")
    if not target.exists():
        console.print("[red]No traces found.[/red]")
        raise typer.Exit(code=1)
    data = build_denial_report([target], top_reasons=top)
    if not data["files"]:
        # An existing but empty directory is still "no traces",
        # not a successful empty report.
        console.print("[red]No traces found.[/red]")
        raise typer.Exit(code=1)
    if json_output:
        console.print_json(json.dumps(data))
        return
    decisions = data["decisions"]
    console.print(
        f"[bold]Denial report[/bold] — {len(data['files'])} trace file(s), "
        f"{data['spans']} spans"
    )
    console.print(
        "Decisions: "
        + (
            ", ".join(
                f"{markup_escape(str(k))} {v}" for k, v in decisions.items()
            )
            or "none"
        )
    )
    for missing in data.get("missing_paths", []):
        console.print(
            f"[yellow]Missing path skipped: {markup_escape(str(missing))}[/yellow]"
        )
    if data["malformed_lines"]:
        console.print(f"[yellow]Malformed lines skipped: "
                      f"{data['malformed_lines']}[/yellow]")
    for title, key in (("Denials by kind", "denials_by_kind"),
                       ("Denials by tool", "denials_by_tool")):
        counts = data[key]
        if counts:
            console.print(f"\n[bold]{title}:[/bold]")
            for name, count in counts.items():
                console.print(f"  {count:>5}  {markup_escape(str(name))}")
    if data["top_denial_reasons"]:
        console.print("\n[bold]Top denial reasons:[/bold]")
        for item in data["top_denial_reasons"]:
            console.print(
                f"  {item['count']:>5}  {markup_escape(str(item['reason']))}"
            )


@app.command()
def check(
    path: str = typer.Argument(..., help="Policy file (.yaml, .yml, or .json) to validate."),
    allow_warnings: bool = typer.Option(
        False,
        "--allow-warnings",
        help="Exit 0 even if policy warnings (e.g. rule tool not in allowed_tools) are emitted.",
    ),
) -> None:
    """Validate a policy.yaml / policy.json file without executing any tools."""
    import warnings

    from airframe.policy import build_harness_from_policy, load_policy

    try:
        config = load_policy(path)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            build_harness_from_policy(config, trace=False)
    except Exception as err:
        console.print(f"[red]Invalid policy:[/red] {markup_escape(str(err))}")
        raise typer.Exit(code=1) from err
    policy_warnings = [
        str(w.message) for w in caught if issubclass(w.category, UserWarning)
    ]
    if policy_warnings:
        for msg in policy_warnings:
            console.print(f"[yellow]Policy warning:[/yellow] {markup_escape(msg)}")
        if not allow_warnings:
            console.print(
                "[red]Invalid policy:[/red] warning(s) found "
                "(fix them or pass --allow-warnings)."
            )
            raise typer.Exit(code=1)
    allowed = (
        "ALLOW_ALL_TOOLS"
        if config.allowed_tools == "ALLOW_ALL_TOOLS"
        else f"{len(config.allowed_tools)} tool(s)"
    )
    console.print(f"[green]Valid policy:[/green] {markup_escape(path)}")
    if config.version:
        console.print(f"  version: {markup_escape(config.version)}")
    console.print(f"  allowed_tools: {allowed}")
    console.print(f"  approval rules: {len(config.approval.rules)}")
    console.print(f"  audit_policy: {config.audit_policy}")
    if config.budget is not None:
        console.print(
            f"  budget: max_tokens={config.budget.max_tokens}, "
            f"max_cost_usd={config.budget.max_cost_usd}"
        )


if __name__ == "__main__":
    app()
