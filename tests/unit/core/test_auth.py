from http import HTTPStatus
from pathlib import Path

import pytest

from hare_code.core.auth import (
    TokenFileError,
    TokenSet,
    WsGate,
    hash_token,
    new_token,
    principal_of,
)

TOKEN = new_token()
OTHER = new_token()


def test_a_token_is_long_and_fresh_each_time() -> None:
    assert len(TOKEN) >= 43  # 32 random bytes, base64url
    assert TOKEN != OTHER


def test_the_hash_is_sha256_hex_and_the_principal_its_start() -> None:
    digest = hash_token("abc")

    assert digest == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    assert principal_of(digest) == "ba7816bf"


def test_a_known_token_gets_its_principal() -> None:
    tokens = TokenSet([hash_token(OTHER), hash_token(TOKEN)])

    assert tokens.principal(TOKEN) == hash_token(TOKEN)[:8]
    assert tokens.principal(OTHER) == hash_token(OTHER)[:8]


def test_an_unknown_token_gets_none() -> None:
    tokens = TokenSet([hash_token(TOKEN)])

    assert tokens.principal(OTHER) is None
    assert tokens.principal("") is None
    # The hash itself is not a token.
    assert tokens.principal(hash_token(TOKEN)) is None


def test_an_empty_set_lets_no_token_in() -> None:
    assert TokenSet([]).principal(TOKEN) is None
    assert len(TokenSet([])) == 0


def test_load_skips_blank_lines_comments_and_repeats(tmp_path: Path) -> None:
    path = tmp_path / "tokens"
    path.write_text(
        f"# laptop\n{hash_token(TOKEN)}\n\n  {hash_token(OTHER)}  \n{hash_token(TOKEN)}\n"
    )

    tokens = TokenSet.load(path)

    assert len(tokens) == 2
    assert tokens.principal(OTHER) is not None


def test_load_of_a_missing_file_says_so(tmp_path: Path) -> None:
    with pytest.raises(TokenFileError, match="cannot read"):
        TokenSet.load(tmp_path / "nope")


@pytest.mark.parametrize(
    "line",
    [
        pytest.param(TOKEN, id="the-token-itself"),
        pytest.param(hash_token(TOKEN).upper(), id="uppercase"),
        pytest.param(hash_token(TOKEN)[:-1], id="too-short"),
        pytest.param(f"sha256:{hash_token(TOKEN)}", id="prefixed"),
    ],
)
def test_load_refuses_a_line_that_is_not_a_hash_without_repeating_it(
    tmp_path: Path, line: str
) -> None:
    path = tmp_path / "tokens"
    path.write_text(f"{hash_token(OTHER)}\n{line}\n")

    with pytest.raises(TokenFileError, match="line 2") as caught:
        TokenSet.load(path)

    assert line not in str(caught.value)


# ---- the handshake ----


def gate(*origins: str) -> WsGate:
    return WsGate(TokenSet([hash_token(TOKEN)]), origins)


def test_the_right_bearer_token_is_let_in_as_its_principal() -> None:
    verdict = gate().check(None, f"Bearer {TOKEN}")

    assert verdict.admitted
    assert verdict.principal == hash_token(TOKEN)[:8]


def test_the_scheme_is_case_insensitive() -> None:
    assert gate().check(None, f"bearer {TOKEN}").admitted


@pytest.mark.parametrize(
    ("authorization", "reason"),
    [
        pytest.param(None, "no Authorization", id="missing"),
        pytest.param(f"Bearer {OTHER}", "unknown token", id="wrong-token"),
        pytest.param("Bearer ", "not a Bearer", id="empty-token"),
        pytest.param(f"Basic {TOKEN}", "not a Bearer", id="basic"),
        pytest.param(TOKEN, "not a Bearer", id="no-scheme"),
    ],
)
def test_anything_else_is_401_and_the_reason_never_holds_the_token(
    authorization: str | None, reason: str
) -> None:
    verdict = gate().check(None, authorization)

    assert verdict.status == HTTPStatus.UNAUTHORIZED
    assert reason in verdict.reason
    assert TOKEN not in verdict.reason
    assert OTHER not in verdict.reason


def test_an_empty_token_set_refuses_everyone() -> None:
    verdict = WsGate(TokenSet([])).check(None, f"Bearer {TOKEN}")

    assert verdict.status == HTTPStatus.UNAUTHORIZED


def test_an_origin_not_allowed_is_403_even_with_the_right_token() -> None:
    verdict = gate().check("https://evil.example", f"Bearer {TOKEN}")

    assert verdict.status == HTTPStatus.FORBIDDEN
    assert TOKEN not in verdict.reason


def test_an_allowed_origin_still_needs_the_token() -> None:
    allowed = gate("https://hare.example")

    assert allowed.check("https://HARE.example", f"Bearer {TOKEN}").admitted
    assert allowed.check("https://hare.example", None).status == HTTPStatus.UNAUTHORIZED


def test_without_tokens_only_the_origin_is_checked() -> None:
    open_gate = WsGate()

    assert not open_gate.needs_token
    assert open_gate.check(None, None) == open_gate.check(None, "Bearer whatever")
    assert open_gate.check(None, None).principal is None
    assert open_gate.check("http://localhost:3000", None).status == HTTPStatus.FORBIDDEN
