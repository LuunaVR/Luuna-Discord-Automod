import pathlib
import re

from hypothesis import given, settings, strategies as st

from automod import ids

GUILD = 100000000000000001
SRC = pathlib.Path(__file__).resolve().parents[1] / "src"


def test_case_id_roundtrip():
    for action in ids.CASE_ACTIONS:
        value = ids.case_custom_id(action, GUILD, 42)
        assert value.startswith(ids.PREFIX)
        assert len(value) <= ids.MAX_CUSTOM_ID_LENGTH
        assert ids.parse_case(value) == ids.CaseRef(action, GUILD, 42)


def test_admin_id_roundtrip():
    session = "0123456789abcdef"
    value = ids.admin_custom_id("recheck", session)
    assert ids.parse_admin(value) == ids.AdminRef("recheck", session)


def test_foreign_ids_are_not_ours_and_never_parse():
    for foreign in ["", "review", "other-bot:v1:review:1:1", "request_to_join_button:5", "luuna-automod", None, 7]:
        assert not ids.is_ours(foreign)
        assert ids.parse_case(foreign) is None
        assert ids.parse_admin(foreign) is None


def test_tampered_ids_are_rejected():
    good = ids.case_custom_id("review", GUILD, 42)
    tampered = [
        good + ":extra",
        good.replace("review", "ban"),
        good.replace(":42", ":-42"),
        good.replace(":42", ":0"),
        good.replace(":42", ":4 2"),
        good.replace("v1", "v9"),
        ids.PREFIX + "review:1:1",  # guild id too short to be a snowflake
        ids.PREFIX + "review:" + "9" * 30 + ":1",
        good + "\n",
    ]
    for value in tampered:
        assert ids.parse_case(value) is None, value


def test_builders_reject_unknown_actions_and_bad_values():
    for bad in [lambda: ids.case_custom_id("ban", GUILD, 1), lambda: ids.case_custom_id("review", 0, 1),
                lambda: ids.case_custom_id("review", GUILD, 0), lambda: ids.admin_custom_id("recheck", "nothex"),
                lambda: ids.admin_custom_id("delete_everything", "0123456789abcdef")]:
        try:
            bad()
        except ValueError:
            continue
        raise AssertionError("expected ValueError")


@settings(max_examples=500, deadline=None)
@given(st.one_of(st.text(), st.binary(), st.integers(), st.none()))
def test_parsers_never_raise_on_arbitrary_input(value):
    ids.parse_case(value)
    ids.parse_admin(value)


@settings(max_examples=300, deadline=None)
@given(st.sampled_from(sorted(ids.CASE_ACTIONS)), st.integers(10**4, 10**19), st.integers(1, 10**12))
def test_parse_inverts_build(action, guild, case):
    assert ids.parse_case(ids.case_custom_id(action, guild, case)) == ids.CaseRef(action, guild, case)


# The token is shared with other bots. These guards keep us from disturbing them.
FORBIDDEN = {
    "application command sync": r"\.sync\s*\(",
    "command tree": r"\bCommandTree\b",
    "presence change": r"\bchange_presence\b|\bdiscord\.(?:Game|Streaming|Activity|CustomActivity)\b|[(,]\s*activity\s*=|[(,]\s*status\s*=\s*discord\.Status",
    "bulk command overwrite": r"bulk_overwrite|set_commands",
}


def test_source_never_touches_shared_application_state():
    offenders = []
    for path in SRC.rglob("*.py"):
        body = path.read_text(encoding="utf-8")
        for label, pattern in FORBIDDEN.items():
            if re.search(pattern, body):
                offenders.append(f"{path.name}: {label}")
    assert not offenders, offenders
