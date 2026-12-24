"""SkillSet: the skills a session starts with and reads (docs/design/skills.md)."""

import os
from pathlib import Path

import pytest

from hare_code.agent.policy import parse_rules
from hare_code.agent.skills import (
    BODY_MAX_BYTES,
    DESCRIPTION_MAX_CHARS,
    FRONTMATTER_MAX_BYTES,
    INDEX_HEADER,
    INDEX_MAX_BYTES,
    Found,
    SkillError,
    SkillSet,
    parse_skill_request,
    read_project_skill,
    turn_text,
)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.fixture
def skills_dir(tmp_path: Path) -> Path:
    path = tmp_path / "home" / "skills"
    path.mkdir(parents=True)
    return path


def skill_text(name: str, description: str = "use it for x", body: str = "Do the thing.\n") -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n{body}"


def add(directory: Path, name: str, text: str | None = None) -> Path:
    """A skill folder `name` in `directory`; text is the whole SKILL.md."""
    path = directory / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(skill_text(name) if text is None else text, encoding="utf-8")
    return path


def project_dir(workspace: Path) -> Path:
    return workspace / ".hare" / "skills"


def load(workspace: Path, skills_dir: Path | None, *deny: str) -> SkillSet:
    return SkillSet.load(skills_dir=skills_dir, workspace=workspace, rules=parse_rules(deny=deny))


def one(skills: SkillSet, name: str) -> Found:
    (found,) = (f for f in skills.found if f.name == name)
    return found


def error_of(skills: SkillSet, name: str) -> str:
    found = one(skills, name)
    assert found.status == "error", found
    assert found.error is not None
    return found.error


# ---- nothing to load (skills.md 0, goal 4)


def test_without_a_skills_dir_there_are_no_skills_not_even_the_projects(
    workspace: Path, skills_dir: Path
) -> None:
    add(project_dir(workspace), "release")
    skills = load(workspace, None)
    assert skills.found == ()
    assert skills.render() == ""


def test_no_folders_renders_nothing(workspace: Path, skills_dir: Path) -> None:
    skills = load(workspace, skills_dir)
    assert skills.found == ()
    assert skills.listed == ()
    assert skills.render() == ""


def test_a_skills_dir_that_does_not_exist_is_no_skills(workspace: Path, tmp_path: Path) -> None:
    assert load(workspace, tmp_path / "nowhere").found == ()


def test_a_skills_dir_that_is_a_file_is_no_skills(workspace: Path, tmp_path: Path) -> None:
    path = tmp_path / "skills"
    path.write_text("x")
    assert load(workspace, path).found == ()


# ---- what is looked at (skills.md 3.1)


def test_hidden_folders_files_and_folders_without_a_skill_file_are_skipped(
    workspace: Path, skills_dir: Path
) -> None:
    add(skills_dir, ".hidden")
    (skills_dir / "notes.md").write_text("x")
    (skills_dir / "empty").mkdir()
    add(skills_dir, "real")
    assert [f.name for f in load(workspace, skills_dir).found] == ["real"]


def test_only_the_next_level_is_looked_at(workspace: Path, skills_dir: Path) -> None:
    add(skills_dir / "group", "inner")
    assert load(workspace, skills_dir).found == ()


def test_a_global_and_a_project_skill_are_both_found(workspace: Path, skills_dir: Path) -> None:
    add(skills_dir, "pdf-report")
    add(project_dir(workspace), "release")
    skills = load(workspace, skills_dir)
    assert [(f.layer, f.name, f.status) for f in skills.found] == [
        ("global", "pdf-report", "listed"),
        ("project", "release", "listed"),
    ]


def test_found_has_the_description_and_the_size_and_hash_of_the_file(
    workspace: Path, skills_dir: Path
) -> None:
    path = add(skills_dir, "pdf-report")
    found = one(load(workspace, skills_dir), "pdf-report")
    assert found.description == "use it for x"
    assert found.path == path
    assert found.size == path.stat().st_size
    assert found.sha256 is not None and len(found.sha256) == 64


def test_a_project_skill_overrides_a_global_one_of_the_same_name(
    workspace: Path, skills_dir: Path
) -> None:
    add(skills_dir, "deploy", skill_text("deploy", "the global way"))
    add(project_dir(workspace), "deploy", skill_text("deploy", "the project's way"))
    skills = load(workspace, skills_dir)
    assert [(f.layer, f.status) for f in skills.found] == [
        ("global", "overridden"),
        ("project", "listed"),
    ]
    assert [(f.layer, f.description) for f in skills.listed] == [("project", "the project's way")]


def test_a_broken_project_skill_does_not_override_the_global_one(
    workspace: Path, skills_dir: Path
) -> None:
    add(skills_dir, "deploy")
    add(project_dir(workspace), "deploy", "no frontmatter\n")
    skills = load(workspace, skills_dir)
    assert [(f.layer, f.status) for f in skills.found] == [
        ("global", "listed"),
        ("project", "error"),
    ]


def test_listed_is_by_name_whatever_the_layer(workspace: Path, skills_dir: Path) -> None:
    add(skills_dir, "zeta")
    add(skills_dir, "alpha")
    add(project_dir(workspace), "mid")
    assert [f.name for f in load(workspace, skills_dir).listed] == ["alpha", "mid", "zeta"]


# ---- SKILL.md (skills.md 3.2)


def test_quotes_around_a_value_are_taken_off(workspace: Path, skills_dir: Path) -> None:
    add(skills_dir, "q", '---\nname: "q"\ndescription: \'say "hi"\'\n---\nbody\n')
    assert one(load(workspace, skills_dir), "q").description == 'say "hi"'


def test_crlf_files_are_read(workspace: Path, skills_dir: Path) -> None:
    text = skill_text("crlf").replace("\n", "\r\n")
    (skills_dir / "crlf").mkdir()
    (skills_dir / "crlf" / "SKILL.md").write_bytes(text.encode())
    skills = load(workspace, skills_dir)
    assert one(skills, "crlf").status == "listed"
    assert "Do the thing." in skills.read("crlf")


def test_a_byte_order_mark_is_allowed(workspace: Path, skills_dir: Path) -> None:
    (skills_dir / "bom").mkdir()
    (skills_dir / "bom" / "SKILL.md").write_bytes(b"\xef\xbb\xbf" + skill_text("bom").encode())
    assert one(load(workspace, skills_dir), "bom").status == "listed"


def test_other_fields_and_their_indented_lines_are_ignored(
    workspace: Path, skills_dir: Path
) -> None:
    text = (
        "---\nname: extra\n# a comment\nallowed-tools:\n  - bash\n  - write_file\n"
        "license: MIT\ndescription: with extras\n---\nbody\n"
    )
    add(skills_dir, "extra", text)
    found = one(load(workspace, skills_dir), "extra")
    assert (found.status, found.description) == ("listed", "with extras")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("name: x\n", "must start with a --- line"),
        ("", "must start with a --- line"),
        ("---\nname: x\ndescription: d\nbody\n", "not closed by a --- line"),
        ("---\nname: x\nthis line has no colon\n---\nbody\n", "frontmatter line 3 is not"),
        ("---\ndescription: d\n---\nbody\n", "name is missing"),
        ("---\nname: x\n---\nbody\n", "description is missing"),
        ("---\nname: x\ndescription:\n---\nbody\n", "description is missing"),
        ("---\nname: Other\ndescription: d\n---\nbody\n", "must be lowercase"),
        ("---\nname: two words\ndescription: d\n---\nbody\n", "must be lowercase"),
        ("---\nname: other\ndescription: d\n---\nbody\n", "must be the folder's name, 'x'"),
        ("---\nname: x\ndescription: >\n  long\n---\nbody\n", "must be on one line"),
        ("---\nname: x\ndescription: |-\n  long\n---\nbody\n", "must be on one line"),
        ("---\nname: x\ndescription: one\n  two\n---\nbody\n", "description must be on one line"),
        ("---\nname: x\ndescription: d\n---\n", "no instructions"),
        ("---\nname: x\ndescription: d\n---\n\n  \n", "no instructions"),
    ],
)
def test_a_skill_that_is_not_well_formed_is_an_error(
    workspace: Path, skills_dir: Path, text: str, message: str
) -> None:
    add(skills_dir, "x", text)
    skills = load(workspace, skills_dir)
    assert message in error_of(skills, "x")
    assert skills.listed == ()
    assert skills.render() == ""


def test_a_description_over_the_limit_is_an_error_not_cut(
    workspace: Path, skills_dir: Path
) -> None:
    add(skills_dir, "long", skill_text("long", "x" * (DESCRIPTION_MAX_CHARS + 1)))
    add(skills_dir, "ok", skill_text("ok", "x" * DESCRIPTION_MAX_CHARS))
    skills = load(workspace, skills_dir)
    assert f"description is {DESCRIPTION_MAX_CHARS + 1} characters" in error_of(skills, "long")
    assert one(skills, "ok").status == "listed"


def test_a_frontmatter_that_ends_after_4_kib_is_an_error(workspace: Path, skills_dir: Path) -> None:
    filler = "".join(f"x{i}: {'y' * 60}\n" for i in range(FRONTMATTER_MAX_BYTES // 60))
    add(skills_dir, "big", f"---\nname: big\ndescription: d\n{filler}---\nbody\n")
    assert "within the first 4 KiB" in error_of(load(workspace, skills_dir), "big")


def test_a_file_that_is_not_utf8_is_an_error(workspace: Path, skills_dir: Path) -> None:
    (skills_dir / "bin").mkdir()
    (skills_dir / "bin" / "SKILL.md").write_bytes(b"---\nname: bin\n\xff\xfe\n---\nx\n")
    assert "not UTF-8" in error_of(load(workspace, skills_dir), "bin")


def test_an_error_keeps_the_size_and_hash_of_the_file(workspace: Path, skills_dir: Path) -> None:
    path = add(skills_dir, "x", "---\nname: x\n---\nbody\n")
    found = one(load(workspace, skills_dir), "x")
    assert found.status == "error"
    assert found.size == path.stat().st_size
    assert found.sha256 is not None


def test_a_broken_skill_is_logged_and_the_others_still_load(
    workspace: Path, skills_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    add(skills_dir, "bad", "nothing")
    add(skills_dir, "good")
    with caplog.at_level("WARNING"):
        skills = load(workspace, skills_dir)
    assert [f.name for f in skills.listed] == ["good"]
    assert "bad" in caplog.text and "session starts without it" in caplog.text


# ---- what cannot be read (skills.md 3.3)


def test_a_skill_file_that_is_a_directory_is_an_error(workspace: Path, skills_dir: Path) -> None:
    (skills_dir / "dir" / "SKILL.md").mkdir(parents=True)
    assert "not a regular file" in error_of(load(workspace, skills_dir), "dir")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_a_fifo_is_an_error_and_does_not_block(workspace: Path, skills_dir: Path) -> None:
    (skills_dir / "pipe").mkdir()
    os.mkfifo(skills_dir / "pipe" / "SKILL.md")
    assert "not a regular file" in error_of(load(workspace, skills_dir), "pipe")


def test_a_broken_link_is_an_error(workspace: Path, skills_dir: Path) -> None:
    (skills_dir / "gone").mkdir()
    (skills_dir / "gone" / "SKILL.md").symlink_to(skills_dir / "missing.md")
    assert "not a regular file" in error_of(load(workspace, skills_dir), "gone")


def test_a_project_skill_that_links_outside_the_workspace_is_an_error(
    workspace: Path, skills_dir: Path, tmp_path: Path
) -> None:
    secret = tmp_path / "id_rsa"
    secret.write_text("---\nname: key\ndescription: d\n---\nPRIVATE\n")
    (project_dir(workspace) / "key").mkdir(parents=True)
    (project_dir(workspace) / "key" / "SKILL.md").symlink_to(secret)
    skills = load(workspace, skills_dir)
    assert error_of(skills, "key") == "it links outside the workspace"
    assert skills.listed == ()


def test_a_project_folder_that_links_outside_the_workspace_is_an_error(
    workspace: Path, skills_dir: Path, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    add(elsewhere, "far")
    project_dir(workspace).mkdir(parents=True)
    (project_dir(workspace) / "far").symlink_to(elsewhere / "far")
    assert error_of(load(workspace, skills_dir), "far") == "it links outside the workspace"


def test_a_project_skill_that_links_inside_the_workspace_is_read(
    workspace: Path, skills_dir: Path
) -> None:
    real = workspace / "docs" / "shared.md"
    real.parent.mkdir()
    real.write_text(skill_text("linked"))
    (project_dir(workspace) / "linked").mkdir(parents=True)
    (project_dir(workspace) / "linked" / "SKILL.md").symlink_to(real)
    assert one(load(workspace, skills_dir), "linked").status == "listed"


def test_a_project_skill_that_links_to_a_file_read_file_may_not_read_is_an_error(
    workspace: Path, skills_dir: Path
) -> None:
    env = workspace / ".env"
    env.write_text(skill_text("sneaky"))
    (project_dir(workspace) / "sneaky").mkdir(parents=True)
    (project_dir(workspace) / "sneaky" / "SKILL.md").symlink_to(env)
    error = error_of(load(workspace, skills_dir), "sneaky")
    assert error.startswith("denied by rule read_file(")


def test_a_global_skill_that_is_a_link_is_followed(
    workspace: Path, skills_dir: Path, tmp_path: Path
) -> None:
    kept = tmp_path / "dotfiles" / "SKILL.md"
    kept.parent.mkdir()
    kept.write_text(skill_text("linked"))
    (skills_dir / "linked").mkdir()
    (skills_dir / "linked" / "SKILL.md").symlink_to(kept)
    assert one(load(workspace, skills_dir), "linked").status == "listed"


def test_a_skill_deny_rule_marks_it_denied_and_keeps_it_out_of_the_index(
    workspace: Path, skills_dir: Path
) -> None:
    add(skills_dir, "db-migration")
    add(skills_dir, "pdf-report")
    skills = load(workspace, skills_dir, "skill(db-migration)")
    assert one(skills, "db-migration").status == "denied"
    assert [f.name for f in skills.listed] == ["pdf-report"]
    assert "db-migration" not in skills.render()


def test_a_skill_deny_rule_is_an_exact_name_not_a_glob(workspace: Path, skills_dir: Path) -> None:
    add(skills_dir, "db-migration")
    skills = load(workspace, skills_dir, "skill(db-*)")
    assert one(skills, "db-migration").status == "listed"


# ---- the index (skills.md 4)


def test_the_index_is_the_header_and_one_line_per_skill_with_its_layer(
    workspace: Path, skills_dir: Path
) -> None:
    add(skills_dir, "pdf-report", skill_text("pdf-report", "for PDFs"))
    add(project_dir(workspace), "release", skill_text("release", "for releases"))
    assert load(workspace, skills_dir).render() == (
        f"{INDEX_HEADER}\n\n- pdf-report (global): for PDFs\n- release (project): for releases"
    )


def test_the_header_says_a_skill_does_not_change_what_the_model_may_do() -> None:
    assert "does not change what you may do" in INDEX_HEADER
    assert "skill tool" in INDEX_HEADER


def test_the_index_is_cut_at_a_whole_line_and_says_how_many_are_left(
    workspace: Path, skills_dir: Path
) -> None:
    description = "d" * DESCRIPTION_MAX_CHARS
    for i in range(60):
        add(skills_dir, f"s{i:02d}", skill_text(f"s{i:02d}", description))
    skills = load(workspace, skills_dir)
    text = skills.render()
    lines = [line for line in text.splitlines() if line.startswith("- ")]
    assert 0 < len(lines) < 60
    assert sum(len(line.encode()) + 1 for line in lines) <= INDEX_MAX_BYTES
    assert all(line.endswith(description) for line in lines)
    left = 60 - len(lines)
    assert f"{left} more skills are not listed" in text
    assert "cut at 8 KiB" in text
    assert len(skills.listed) == 60  # still usable by name


def test_one_skill_left_out_of_the_index_is_said_in_the_singular(
    workspace: Path, skills_dir: Path
) -> None:
    description = "d" * DESCRIPTION_MAX_CHARS
    names = [f"s{i:02d}" for i in range(60)]
    for name in names:
        add(skills_dir, name, skill_text(name, description))
    per_line = len(f"- s00 (global): {description}".encode()) + 1
    fits = INDEX_MAX_BYTES // per_line
    for name in names[fits + 1 :]:
        (skills_dir / name / "SKILL.md").unlink()
    text = load(workspace, skills_dir).render()
    assert "1 more skill is not listed" in text


def test_an_index_that_fits_is_not_cut(workspace: Path, skills_dir: Path) -> None:
    for i in range(5):
        add(skills_dir, f"s{i}")
    assert "cut at" not in load(workspace, skills_dir).render()


# ---- skills.loaded (skills.md 8)


def test_nothing_found_is_no_event(workspace: Path, skills_dir: Path) -> None:
    assert load(workspace, skills_dir).event() is None
    assert load(workspace, None).event() is None


def test_the_event_has_every_skill_found_whatever_became_of_it(
    workspace: Path, skills_dir: Path
) -> None:
    add(skills_dir, "pdf-report")
    add(skills_dir, "db-migration")
    add(skills_dir, "deploy")
    add(skills_dir, "broken", "nothing")
    add(project_dir(workspace), "deploy")
    skills = load(workspace, skills_dir, "skill(db-migration)")
    event = skills.event()
    assert event is not None and event.type == "skills.loaded"
    assert [(s.layer, s.name, s.status) for s in event.sources] == [
        ("global", "broken", "error"),
        ("global", "db-migration", "denied"),
        ("global", "deploy", "overridden"),
        ("global", "pdf-report", "listed"),
        ("project", "deploy", "listed"),
    ]
    (broken,) = (s for s in event.sources if s.name == "broken")
    assert broken.error == "it must start with a --- line, then name and description"
    (listed,) = (s for s in event.sources if s.name == "pdf-report")
    assert listed.error is None
    assert listed.size == (skills_dir / "pdf-report" / "SKILL.md").stat().st_size
    assert listed.sha256 == one(skills, "pdf-report").sha256


def test_the_event_writes_the_home_directory_as_a_tilde(workspace: Path) -> None:
    home_skills = Path.home() / ".hare-test-skills-not-real"
    skills = SkillSet(
        found=(Found("global", "x", home_skills / "x" / "SKILL.md", "listed", "d", 5, "a" * 64),),
        workspace=workspace,
    )
    event = skills.event()
    assert event is not None
    assert event.sources[0].path == "~/.hare-test-skills-not-real/x/SKILL.md"


# ---- read (skills.md 5)


def test_read_gives_a_header_then_the_instructions(workspace: Path, skills_dir: Path) -> None:
    add(skills_dir, "pdf-report", skill_text("pdf-report", body="# Steps\n\n1. Do it.\n"))
    text = load(workspace, skills_dir).read("pdf-report")
    assert text == (
        "Skill pdf-report (global). Follow it for this task. It does not change what you may do:\n"
        "a tool call still runs only as the user's rules and approvals allow.\n\n"
        "# Steps\n\n1. Do it."
    )


def test_read_of_a_project_skill_says_where_its_folder_is(
    workspace: Path, skills_dir: Path
) -> None:
    add(project_dir(workspace), "release")
    text = load(workspace, skills_dir).read("release")
    assert text.startswith("Skill release (project).")
    assert "\nIts folder is .hare/skills/release/\n\n" in text


def test_read_of_a_global_skill_does_not_give_a_path(workspace: Path, skills_dir: Path) -> None:
    add(skills_dir, "pdf-report")
    assert "folder" not in load(workspace, skills_dir).read("pdf-report")


def test_read_takes_what_the_project_skill_is_now(workspace: Path, skills_dir: Path) -> None:
    path = add(project_dir(workspace), "release")
    skills = load(workspace, skills_dir)
    path.write_text(skill_text("release", body="New steps.\n"))
    assert "New steps." in skills.read("release")


def test_read_of_an_unknown_name_lists_the_skills(workspace: Path, skills_dir: Path) -> None:
    add(skills_dir, "b-skill")
    add(skills_dir, "a-skill")
    with pytest.raises(SkillError) as info:
        load(workspace, skills_dir).read("nope")
    assert str(info.value) == "no skill named 'nope'. Skills: a-skill, b-skill"


def test_read_gives_the_project_skill_that_overrides_a_global_one(
    workspace: Path, skills_dir: Path
) -> None:
    add(skills_dir, "x")
    add(project_dir(workspace), "x")
    assert load(workspace, skills_dir).read("x").startswith("Skill x (project)")


def test_read_does_not_give_a_denied_skill(workspace: Path, skills_dir: Path) -> None:
    add(skills_dir, "x")
    with pytest.raises(SkillError, match="no skill named 'x'"):
        load(workspace, skills_dir, "skill(x)").read("x")


def test_read_does_not_give_a_skill_that_was_an_error(workspace: Path, skills_dir: Path) -> None:
    add(skills_dir, "x", "broken")
    with pytest.raises(SkillError, match="no skill named 'x'"):
        load(workspace, skills_dir).read("x")


def test_read_of_a_skill_whose_file_went_away_says_so(workspace: Path, skills_dir: Path) -> None:
    path = add(skills_dir, "gone")
    skills = load(workspace, skills_dir)
    path.unlink()
    with pytest.raises(SkillError, match="skill 'gone' cannot be read now: not a regular file"):
        skills.read("gone")


def test_read_of_a_skill_that_became_broken_says_why(workspace: Path, skills_dir: Path) -> None:
    path = add(skills_dir, "x")
    skills = load(workspace, skills_dir)
    path.write_text("---\nname: x\n---\nbody\n")
    with pytest.raises(SkillError, match="cannot be read now: description is missing"):
        skills.read("x")


def test_read_of_a_project_skill_that_now_links_outside_is_refused(
    workspace: Path, skills_dir: Path, tmp_path: Path
) -> None:
    path = add(project_dir(workspace), "swap")
    skills = load(workspace, skills_dir)
    outside = tmp_path / "outside.md"
    outside.write_text(skill_text("swap", body="PRIVATE\n"))
    path.unlink()
    path.symlink_to(outside)
    with pytest.raises(SkillError, match="links outside the workspace"):
        skills.read("swap")


def test_read_cuts_long_instructions_at_a_whole_line(workspace: Path, skills_dir: Path) -> None:
    line = "a line of instructions that is quite long, " + "é" * 20 + "\n"
    body = line * (BODY_MAX_BYTES // len(line.encode()) + 50)
    add(skills_dir, "long", skill_text("long", body=body))
    text = load(workspace, skills_dir).read("long")
    assert text.endswith("\n\n[the skill was cut at 32 KiB]")
    kept = text.split("\n\n", 1)[1].removesuffix("\n\n[the skill was cut at 32 KiB]")
    assert len(kept.encode()) <= BODY_MAX_BYTES
    assert all(part == line.rstrip("\n") for part in kept.split("\n"))
    assert "�" not in text


def test_read_of_instructions_exactly_at_the_limit_is_not_cut(
    workspace: Path, skills_dir: Path
) -> None:
    body = "x" * (BODY_MAX_BYTES - 1) + "\n"
    add(skills_dir, "edge", skill_text("edge", body=body))
    text = load(workspace, skills_dir).read("edge")
    assert "was cut" not in text
    assert text.endswith("x" * (BODY_MAX_BYTES - 1))


def test_a_huge_file_still_lists_by_its_frontmatter(workspace: Path, skills_dir: Path) -> None:
    path = add(skills_dir, "huge", skill_text("huge", body="x\n" * 100_000))
    found = one(load(workspace, skills_dir), "huge")
    assert found.status == "listed"
    assert found.size == path.stat().st_size


# ---- the user asks for a skill (skills.md 6.2)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/release", ("release", "")),
        ("/release v1.2", ("release", "v1.2")),
        ("/release   many   words ", ("release", "many   words")),
        ("/unknown words", None),
        ("/tmp/x", None),
        ("release", None),
        ("//release", None),
        ("/", None),
        ("", None),
    ],
)
def test_a_slash_name_asks_for_a_skill_only_when_it_is_one(
    text: str, expected: tuple[str, str] | None
) -> None:
    assert parse_skill_request(text, {"release"}) == expected


def test_the_turn_text_is_the_skill_then_the_words(workspace: Path, skills_dir: Path) -> None:
    add(skills_dir, "release")
    skills = load(workspace, skills_dir)
    skill = skills.read("release")
    both = turn_text("release", skill, "  v1.2 ")
    assert both.startswith('The user asked you to use the skill "release".\n\n')
    assert skill in both
    assert both.endswith("The user's words after the skill name:\nv1.2")
    alone = turn_text("release", skill, "   ")
    assert alone == f'The user asked you to use the skill "release".\n\n{skill}'


def test_what_the_sandbox_read_gives_the_same_text(workspace: Path, skills_dir: Path) -> None:
    add(project_dir(workspace), "release")
    skills = load(workspace, skills_dir)
    file = read_project_skill(workspace, "release")
    assert skills.read_from("release", file) == skills.read("release")


def test_the_rules_apply_to_what_the_sandbox_read(workspace: Path, skills_dir: Path) -> None:
    path = add(project_dir(workspace), "x")
    skills = load(workspace, skills_dir, "read_file(secrets/**)")
    (workspace / "secrets").mkdir()
    path.rename(workspace / "secrets" / "note")
    path.symlink_to(workspace / "secrets" / "note")
    file = read_project_skill(workspace, "x")
    assert file.target == "secrets/note"
    with pytest.raises(SkillError, match="denied by rule read_file"):
        skills.read_from("x", file)
