import subprocess
from pathlib import Path

import pytest

from mimir_tv import playcheck as P


class Apple:
    """swiftc and avcheck at the process edge: what avcheck says for each link, and what was asked."""

    def __init__(self, answers: dict[str, str]):
        self.answers, self.asked, self.builds = answers, [], 0

    def __call__(self, cmd, **kw):
        if cmd[0] == "/usr/bin/xcrun":
            self.builds += 1
            Path(cmd[-1]).write_text("built")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        self.asked.append(cmd[1])
        said = next((v for k, v in self.answers.items() if k in cmd[1]), "result ok 14")
        return subprocess.CompletedProcess(cmd, 0 if said.startswith("result ok") else 1, f"loading\n{said}\n", "")


class Jf:
    def next_up(self, limit):
        return [{"Id": "a" * 32, "Type": "Episode"}, {"Id": "c" * 32, "Type": "Episode"}]

    def resume(self, limit):
        return [
            {"Id": "a" * 32, "Type": "Episode"},
            {"Id": "d" * 32, "Type": "TvChannel"},
            {"Id": "b" * 32, "Type": "Movie"},
        ]


def test_the_titles_checked_are_next_up_then_continue_watching_videos_only():
    assert P.picks(Jf()) == ["a" * 32, "c" * 32, "b" * 32]


def test_each_is_played_by_the_iphones_link_at_the_phones_address_and_avcheck_is_built_once(tmp_path):
    apple = Apple({})
    player = P.Player(tmp_path, run=apple)
    assert P.check(["a" * 32, "b" * 32], "https://lan.example/", player) == "2 of 2 played on Apple's player"
    assert apple.asked == [
        f"https://lan.example/api/jf/play/{'a' * 32}?subs=1",
        f"https://lan.example/api/jf/play/{'b' * 32}?subs=1",
    ]
    assert apple.builds == 1


def test_a_title_that_doesnt_play_fails_the_run_with_apples_reason_and_a_short_id(tmp_path):
    player = P.Player(tmp_path, run=Apple({"b" * 32: "result failed only 0 s played in 15 s"}))
    with pytest.raises(P.PlayCheckFailed) as e:
        P.check(["a" * 32, "b" * 32], "https://lan.example", player)
    assert str(e.value) == "1 of 2 didn't play on Apple's player: bbbbbbbb: only 0 s played in 15 s"
    assert P.check([], "https://lan.example", player).startswith("nothing to check")


def test_the_house_sets_how_many_titles_and_how_long_each_plays(tmp_path):
    assert P.picks(Jf(), 2) == ["a" * 32, "c" * 32]
    seconds: list[str] = []
    apple = Apple({})
    player = P.Player(
        tmp_path,
        run=lambda cmd, **kw: (seconds.append(cmd[-1]) if cmd[0] != "/usr/bin/xcrun" else None) or apple(cmd, **kw),
    )
    P.check(["a" * 32], "https://lan.example/", player, 30)
    assert seconds == ["30"]
