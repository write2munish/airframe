"""Slim CLI: version, info, demo."""

from typer.testing import CliRunner

from airframe.cli import app

runner = CliRunner()


def test_cli_version():
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "Airframe version" in result.stdout


def test_cli_info():
    result = runner.invoke(app, ["info"])
    assert result.exit_code == 0
    assert "governance harness for AI agents" in result.stdout
    # #84 item 4: rich markup must not swallow the extra names,
    # and all four adapters are listed.
    for extra in ("[pii]", "[langgraph]", "[mcp]",
                  "[openai-agents]", "[crewai]"):
        assert extra in result.stdout, extra
    for adapter in ("LangGraph", "MCP", "OpenAI Agents", "CrewAI"):
        assert adapter in result.stdout, adapter


def test_cli_demo_one_allow_three_denials():
    result = runner.invoke(app, ["demo"])
    assert result.exit_code == 0
    assert result.stdout.count("ALLOW") >= 1
    assert result.stdout.count("DENY") >= 3
