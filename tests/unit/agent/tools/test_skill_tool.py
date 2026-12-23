"""skill through the registry (docs/design/skills.md 5, 7)."""

from pathlib import Path

import pytest

from hare_code.agent.approval import Approval, ApprovalRequest
from hare_code.agent.messages import ToolResultBlock, ToolUseBlock
from hare_code.agent.policy import Policy, parse_rules
from hare_code.agent.skills import SkillSet
from hare_code.agent.tools import SKILL, ToolContext, ToolRegistry, skill_tools
from hare_code.agent.tools.skills import SkillInput, subject


class Approver:
    def __init__(self) -> None:
        self.asked: list[ApprovalRequest] = []

    async def __call__(self, request: ApprovalRequest) -> Approval:
        self.asked.append(request)
        return Approval("allow", by="terminal")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.fixture
def skills_dir(tmp_path: Path) -> Path:
    path = tmp_path / "home" / "skills"
    (path / "pdf-report").mkdir(parents=True)
    (path / "pdf-report" / "SKILL.md").write_text(
        "---\nname: pdf-report\ndescription: for PDFs\n---\n\n1. Do it.\n"
    )
    return path


def registry(
    workspace: Path, skills_dir: Path | None, *deny: str, approver: Approver | None = None
) -> ToolRegistry:
    rules = parse_rules(deny=deny)
    skills = SkillSet.load(skills_dir=skills_dir, workspace=workspace, rules=rules)
    context = ToolContext(workspace, approver=approver, skills=skills, policy=Policy(rules=rules))
    return ToolRegistry(skill_tools(), context)


async def call(reg: ToolRegistry, **fields: str) -> ToolResultBlock:
    return await reg.run(ToolUseBlock(id="t1", name="skill", input=dict(fields)))


async def test_it_gives_the_skill_the_way_read_does(workspace: Path, skills_dir: Path) -> None:
    reg = registry(workspace, skills_dir)
    result = await call(reg, name="pdf-report")
    assert not result.is_error
    assert result.content.startswith("Skill pdf-report (global). Follow it for this task.")
    assert result.content.endswith("1. Do it.")


async def test_it_asks_no_one(workspace: Path, skills_dir: Path) -> None:
    approver = Approver()
    reg = registry(workspace, skills_dir, approver=approver)
    assert not (await call(reg, name="pdf-report")).is_error
    assert approver.asked == []


async def test_the_name_may_have_spaces_around_it(workspace: Path, skills_dir: Path) -> None:
    reg = registry(workspace, skills_dir)
    assert not (await call(reg, name="  pdf-report ")).is_error


async def test_a_name_that_is_not_a_skill_lists_the_skills(
    workspace: Path, skills_dir: Path
) -> None:
    result = await call(registry(workspace, skills_dir), name="nope")
    assert result.is_error
    assert result.content == "no skill named 'nope'. Skills: pdf-report"


async def test_a_skill_that_cannot_be_read_now_says_why(workspace: Path, skills_dir: Path) -> None:
    reg = registry(workspace, skills_dir)
    (skills_dir / "pdf-report" / "SKILL.md").unlink()
    result = await call(reg, name="pdf-report")
    assert result.is_error
    assert "skill 'pdf-report' cannot be read now" in result.content


async def test_a_deny_rule_refuses_the_skill_before_it_is_read(
    workspace: Path, skills_dir: Path
) -> None:
    reg = registry(workspace, skills_dir, "skill(pdf-report)")
    result = await call(reg, name="pdf-report")
    assert result.is_error
    assert "skill(pdf-report)" in result.content


async def test_a_deny_rule_for_one_skill_leaves_the_others(
    workspace: Path, skills_dir: Path
) -> None:
    other = skills_dir / "other"
    other.mkdir()
    (other / "SKILL.md").write_text("---\nname: other\ndescription: d\n---\nbody\n")
    reg = registry(workspace, skills_dir, "skill(pdf-report)")
    assert not (await call(reg, name="other")).is_error


async def test_a_session_without_skills_says_so(workspace: Path) -> None:
    reg = ToolRegistry(skill_tools(), ToolContext(workspace))
    result = await call(reg, name="pdf-report")
    assert result.is_error
    assert result.content == "this session has no skills"


async def test_the_input_takes_a_name_and_nothing_else(workspace: Path, skills_dir: Path) -> None:
    reg = registry(workspace, skills_dir)
    assert (await call(reg)).is_error
    assert (await call(reg, name="pdf-report", file="x")).is_error


async def test_the_subject_is_the_skills_name(workspace: Path) -> None:
    ctx = ToolContext(workspace)
    found = await subject(SkillInput(name=" pdf-report "), ctx)
    assert (found.text, found.kind) == ("pdf-report", "skill")


def test_skill_is_read_only_and_idempotent() -> None:
    assert SKILL.read_only and SKILL.idempotent and not SKILL.needs_approval
