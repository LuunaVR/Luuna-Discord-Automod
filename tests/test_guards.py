import pathlib
import re

# The guard in test_ids must still catch the real presence calls it exists for.
SOURCE = (pathlib.Path(__file__).resolve().parent / "test_ids.py").read_text(encoding="utf-8")


def _pattern() -> re.Pattern[str]:
    match = re.search(r'"presence change": r"(.*)",', SOURCE)
    assert match
    return re.compile(match.group(1))


def test_presence_guard_flags_real_presence_changes_and_ignores_unrelated_names():
    guard = _pattern()
    for bad in [
        "await client.change_presence(activity=x)",
        "client = discord.Client(intents=i, activity=discord.Game('x'))",
        "bot = Bot(status=discord.Status.idle)",
        "a = discord.Streaming(name='x')",
    ]:
        assert guard.search(bad), bad
    for fine in ["self.activity = ActivityStore(conn)", "activity = store.prior_count(1, 2, 3)", "def activity_summary(): ..."]:
        assert not guard.search(fine), fine
