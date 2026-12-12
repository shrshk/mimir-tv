"""The catalogue's old language collections are removed (grouping.py), against Jellyfin at its HTTP edge."""

import httpx

from mimir_tv import grouping
from mimir_tv.jellyfin import Jellyfin


class FakeJellyfin:
    def __init__(self):
        self.boxsets = {
            "b1": "Telugu",
            "b2": "Telugu TV serials",
            "b3": "Telugu movies",
            "b4": "English shows",
            "b5": "Mine",  # someone's own collection
            "b6": "Tamil movies",  # a language the house doesn't have
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        q, path, m = request.url.params, request.url.path, request.method
        if path == "/Users":
            return httpx.Response(200, json=[{"Id": "u1", "Policy": {"IsAdministrator": True}}])
        if m == "GET" and path == "/Items" and q.get("IncludeItemTypes") == "BoxSet":
            return httpx.Response(200, json={"Items": [{"Id": k, "Name": n} for k, n in self.boxsets.items()]})
        if m == "DELETE" and path.startswith("/Items/") and path[7:] in self.boxsets:
            del self.boxsets[path[7:]]
            return httpx.Response(204)
        return httpx.Response(404)


def test_the_language_collections_go_and_anyone_elses_stay():
    fake = FakeJellyfin()
    jf = Jellyfin("http://jf", "key", transport=httpx.MockTransport(fake.handler))
    assert grouping.ungroup(jf, ["Telugu", "English"]) == 4
    assert sorted(fake.boxsets.values()) == ["Mine", "Tamil movies"]
    assert grouping.ungroup(jf, ["Telugu", "English"]) == 0  # nothing left to do on the next run
