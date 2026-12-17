"""ToolContext keeps paths inside the workspace; Tool checks its own definition."""

from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from hare_code.agent.tools import Effect, Tool, ToolContext, ToolError


class NoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(description="What to write down")


async def note(args: NoteInput, _: ToolContext) -> str:
    return args.text


# ---- ToolContext


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    (tmp_path / "src").mkdir()
    return ToolContext(tmp_path)


def test_workspace_is_resolved(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    assert ToolContext(tmp_path / "link").workspace == (tmp_path / "real").resolve()


def test_workspace_must_be_a_directory(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not a directory"):
        ToolContext(tmp_path / "missing")


def test_relative_path_joins_the_workspace(ctx: ToolContext) -> None:
    assert ctx.resolve("src/app.py") == ctx.workspace / "src" / "app.py"


def test_absolute_path_inside_is_allowed(ctx: ToolContext) -> None:
    inside = ctx.workspace / "src" / "app.py"
    assert ctx.resolve(str(inside)) == inside


def test_dot_dot_stays_allowed_while_inside(ctx: ToolContext) -> None:
    assert ctx.resolve("src/../README.md") == ctx.workspace / "README.md"


@pytest.mark.parametrize("path", ["../secret.txt", "src/../../secret.txt", "/etc/passwd"])
def test_paths_outside_are_refused(ctx: ToolContext, path: str) -> None:
    with pytest.raises(ToolError, match="outside the workspace"):
        ctx.resolve(path)


def test_symlink_pointing_outside_is_refused(
    ctx: ToolContext, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside") / "secret.txt"
    outside.write_text("secret")
    (ctx.workspace / "innocent.txt").symlink_to(outside)
    with pytest.raises(ToolError, match="outside the workspace"):
        ctx.resolve("innocent.txt")


def test_symlink_pointing_inside_is_allowed(ctx: ToolContext) -> None:
    (ctx.workspace / "src" / "app.py").write_text("x")
    (ctx.workspace / "alias.py").symlink_to(ctx.workspace / "src" / "app.py")
    assert ctx.resolve("alias.py") == ctx.workspace / "src" / "app.py"


# ---- Tool


def test_spec_comes_from_the_params_model() -> None:
    spec = Tool("note", "Write a note", NoteInput, note).spec()
    assert spec.name == "note"
    assert spec.description == "Write a note"
    assert spec.input_schema["additionalProperties"] is False
    assert spec.input_schema["required"] == ["text"]
    properties = spec.input_schema["properties"]
    assert isinstance(properties, dict)
    assert properties["text"] == {
        "description": "What to write down",
        "title": "Text",
        "type": "string",
    }


def test_an_input_schema_given_is_sent_as_it_is() -> None:
    """An MCP server's schema (docs/design/mcp.md 5.2): not rebuilt from params_model."""
    schema: dict[str, JsonValue] = {
        "type": "object",
        "properties": {"q": {"$ref": "#/$defs/Query"}},
        "$defs": {},
    }
    tool = Tool("search", "Search", NoteInput, note, input_schema=schema)
    assert tool.spec().input_schema == schema


@pytest.mark.parametrize("name", ["", "read file", "read.file", "x" * 65])
def test_tool_name_must_fit_the_api(name: str) -> None:
    with pytest.raises(ValueError, match="tool name"):
        Tool(name, "d", NoteInput, note)


def test_timeout_must_be_positive() -> None:
    with pytest.raises(ValueError, match="timeout_s"):
        Tool("note", "d", NoteInput, note, timeout_s=0)


# ---- what a tool declares (docs/design/tool-safety.md)


def test_an_undeclared_tool_is_taken_as_the_most_dangerous_kind() -> None:
    tool = Tool("note", "d", NoteInput, note)
    assert tool.effect is Effect.SYSTEM
    assert tool.effect is max(Effect)
    assert tool.idempotent is False
    assert tool.read_only is False


def test_effects_go_from_least_to_most_dangerous() -> None:
    assert list(Effect) == [Effect.READ, Effect.SESSION, Effect.WORKSPACE, Effect.SYSTEM]
    assert Effect.READ < Effect.SESSION < Effect.WORKSPACE < Effect.SYSTEM


@pytest.mark.parametrize("effect", list(Effect))
def test_read_only_follows_the_effect(effect: Effect) -> None:
    tool = Tool("note", "d", NoteInput, note, effect=effect)
    assert tool.read_only is (effect is Effect.READ)


def test_params_model_validates_what_the_model_sends() -> None:
    tool = Tool("note", "d", NoteInput, note)
    assert tool.params_model.model_validate({"text": "hi"}) == NoteInput(text="hi")
