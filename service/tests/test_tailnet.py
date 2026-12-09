import json
import subprocess

from mimir_tv.tailnet import Identity

OWNER, FRIEND = "u-owner", "u-friend"
WHO = {
    "100.64.0.1": {"UserProfile": {"ID": OWNER, "LoginName": "owner@example.com"}, "Node": {}},
    "100.64.0.2": {"UserProfile": {"ID": "u-partner", "LoginName": "Partner@Example.com"}, "Node": {}},
    "100.101.0.7": {"UserProfile": {"ID": FRIEND, "LoginName": "friend@example.org"}, "Node": {}},
    "100.64.0.9": {"UserProfile": {"ID": OWNER, "LoginName": "owner@example.com"}, "Node": {"Tags": ["tag:server"]}},
}


class FakeTailscale:
    def __init__(self):
        self.calls: list[list[str]] = []
        self.down = False

    def __call__(self, cmd, **kw):
        self.calls.append(cmd[1:])
        if cmd[2:3] != ["--json"]:  # as the real one: a flag after an argument is read as an argument
            return subprocess.CompletedProcess(cmd, 1, "", "flags after arguments")
        if kw.get("env", {}).get("TAILSCALE_BE_CLI") != "1":  # the Mac app's binary without a terminal (launchd)
            return subprocess.CompletedProcess(cmd, 0, "", "The Tailscale GUI failed to start")
        if self.down:
            return subprocess.CompletedProcess(cmd, 1, "", "not running")
        if cmd[1] == "status":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"Self": {"UserID": OWNER}}), "")
        found = WHO.get(cmd[3])
        return subprocess.CompletedProcess(cmd, 0 if found else 1, json.dumps(found or {}), "")


def identity(logins=(), now=None):
    fake = FakeTailscale()
    clock = now or (lambda: 1000.0)
    return Identity(lambda: list(logins), run=fake, command=lambda: "tailscale", clock=clock), fake


def test_the_house_is_the_owners_account_and_the_listed_logins_only():
    ids, _ = identity(logins=["partner@example.com"])
    assert ids.of_house("100.64.0.1")  # the owner's: the account this Mac is signed in with
    assert ids.of_house("100.64.0.2")  # listed in Settings (any case)
    assert not ids.of_house("100.101.0.7")  # a friend the server is shared with
    assert not ids.of_house("100.64.0.9")  # a tagged device belongs to no person
    assert not ids.of_house("100.64.0.50")  # Tailscale doesn't know it


def test_when_tailscale_cant_be_asked_nobody_over_it_is_the_house():
    ids, fake = identity()
    fake.down = True
    assert not ids.of_house("100.64.0.1")


def test_answers_are_kept_a_while_and_an_unknown_one_only_briefly():
    t = [1000.0]
    ids, fake = identity(now=lambda: t[0])
    assert ids.of_house("100.64.0.1") and ids.of_house("100.64.0.1")
    assert sum(c[0] == "whois" for c in fake.calls) == 1
    ids.of_house("100.64.0.50")
    t[0] += 31  # an unknown address is asked again soon: a device that just signed in gets in
    ids.of_house("100.64.0.50")
    assert sum(c == ["whois", "--json", "100.64.0.50"] for c in fake.calls) == 2
    t[0] += 300  # a known one, after a few minutes
    ids.of_house("100.64.0.1")
    assert sum(c == ["whois", "--json", "100.64.0.1"] for c in fake.calls) == 2
