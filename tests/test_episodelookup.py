import sqlite3
import threading

import httpx

from app.episodelookup import EpisodeLookup, match_episode, split_part

EPS = [{"season": 6, "number": 5, "name": "Allein"}, {"season": 6, "number": 6, "name": "Allein"},
       {"season": 23, "number": 22, "name": "Ach wie schön ist Kalifornien"},
       {"season": 1, "number": 1, "name": "Pilot"}, {"season": 1, "number": 2, "name": "Pilotin"}]


def test_split_part():
    assert split_part("Allein (2)") == ("Allein", 2)
    assert split_part("Doppelt - Teil 1") == ("Doppelt", 1)
    assert split_part("Ohne") == ("Ohne", None)


def test_match_episode():
    n = match_episode(EPS, "Ach wie schön ist Kalifornien!")
    assert (n.season, n.episode, n.source) == (23, 22, "tvmaze")
    assert match_episode(EPS, "Allein (2)") is None          # two episodes with that name: unclear
    assert match_episode(EPS, "Unbekannt") is None
    assert match_episode(EPS, "Pilot").episode == 1
    named = [{"season": 6, "number": 5, "name": "Allein (1)"}, {"season": 6, "number": 6, "name": "Allein (2)"}]
    n = match_episode(named, "Allein (2)")
    assert (n.season, n.episode, n.part) == (6, 6, None)


def make(handler, clock=lambda: 1000):
    con = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
    calls = []

    def h(req):
        calls.append(req.url.path)
        return handler(req)
    lk = EpisodeLookup(con, threading.RLock(), client=httpx.Client(transport=httpx.MockTransport(h)), clock=clock)
    return lk, calls


def test_lookup_caches_hits_misses_and_survives_errors(monkeypatch):
    monkeypatch.setattr("app.episodelookup.MIN_GAP_S", 0)

    def handler(req):
        if req.url.path == "/singlesearch/shows":
            q = req.url.params["q"]
            if q == "Die Rosenheim-Cops":
                return httpx.Response(200, json={"id": 7, "name": "Die Rosenheim-Cops"})
            if q == "Kiwi":
                return httpx.Response(200, json={"id": 9, "name": "Kiwi Living"})      # loose search hit
            if q == "Kaputt":
                return httpx.Response(503)
            return httpx.Response(404)
        return httpx.Response(200, json=[{"season": 23, "number": 22, "name": "Ach wie schön ist Kalifornien"}])
    lk, calls = make(handler)
    assert lk.lookup("Die Rosenheim-Cops", "Ach wie schön ist Kalifornien").episode == 22
    assert lk.lookup("Die Rosenheim-Cops", "Ach wie schön ist Kalifornien").season == 23
    assert calls == ["/singlesearch/shows", "/shows/7/episodes"]              # second time from the cache
    assert lk.lookup("Kiwi", "Die unglaubliche Entdeckung") is None             # other show: not taken
    assert lk.lookup("Kaputt", "x y z") is None and lk.lookup("Nix", "x y z") is None
    n = len(calls)
    lk.lookup("Nix", "x y z")
    assert len(calls) == n                                                      # "not found" is cached too


def test_lookup_without_network_returns_none(monkeypatch):
    monkeypatch.setattr("app.episodelookup.MIN_GAP_S", 0)

    def handler(req):
        raise httpx.ConnectError("offline")
    lk, _ = make(handler)
    assert lk.lookup("Der Bergdoktor", "Allein") is None
