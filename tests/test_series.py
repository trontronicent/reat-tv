from app import episodes as ep
from app.series import keep_last, new_rule, plan, retry_state, superseded_failures

NOW = 1_800_000_000
H = 3600
CH = "chan1"


def prog(start_h, title="Watzmann ermittelt", sub="", season=None, episode=None, desc="", repeat=False, dur_h=1):
    s = NOW + int(start_h * H)
    return {"start": s, "stop": s + int(dur_h * H), "title": title, "sub_title": sub, "season": season,
            "episode": episode, "part": None, "desc": desc, "category": "Krimi", "repeat": repeat, "icon": "", "year": ""}


def rule(**kw):
    r = new_rule(CH, "Watzmann ermittelt", channel_name="Das Erste", now=NOW, **kw)
    r["id"] = "r1"
    return r


def run(r, progs, recs, now=NOW, learned=None):
    return plan(r, progs, recs, now, learned=learned)


def apply(recs, new, updates):
    recs = [dict(x) for x in recs] + new
    by = {x["id"]: x for x in recs}
    for rid, f in updates:
        by[rid].update(f)
    return recs


def test_schedules_each_episode_once_and_is_idempotent():
    progs = [prog(1, sub="Kristalle glänzen ewig", season=2, episode=20),
             prog(5, sub="Die letzte Tour", season=2, episode=21),
             prog(9, sub="Kristalle glänzen ewig", season=2, episode=20, repeat=True)]   # repeat of the first
    new, upd, _ = run(rule(), progs, [])
    assert [(r["ep_label"], r["start"]) for r in new] == [("S02E20", progs[0]["start"]), ("S02E21", progs[1]["start"])]
    assert new[0]["series_id"] == "r1" and new[0]["source"] == "series" and new[0]["sub_title"] == "Kristalle glänzen ewig"
    # second run: nothing new
    new2, upd2, _ = run(rule(), progs, new)
    assert new2 == [] and upd2 == []


def test_number_learned_later_does_not_duplicate():
    # first run: no number, only the episode title; later the learned table knows S02E20
    progs = [prog(1, sub="Kristalle glänzen ewig")]
    new, _, _ = run(rule(), progs, [])
    assert new[0]["ep_label"] == ""
    learned = lambda t, s: ep.Number(2, 20, None, "learned")
    new2, upd2, _ = run(rule(), progs, new, learned=learned)
    assert new2 == []
    assert upd2 and upd2[0][1]["ep_label"] == "S02E20" and upd2[0][1]["ep_source"] == "learned"


def test_failed_recording_lets_the_repeat_be_planned():
    progs = [prog(1, sub="Kristalle glänzen ewig", season=2, episode=20),
             prog(9, sub="Kristalle glänzen ewig", season=2, episode=20, repeat=True)]
    new, _, _ = run(rule(), progs, [])
    assert len(new) == 1
    new[0]["status"] = "failed"
    later = NOW + 3 * H                    # the first airing is over and failed
    new2, _, _ = run(rule(), progs, new, now=later)
    assert [r["start"] for r in new2] == [progs[1]["start"]]


def test_failed_recording_is_not_restarted_on_the_running_airing():
    progs = [prog(1, sub="Kristalle glänzen ewig", season=2, episode=20),
             prog(9, sub="Kristalle glänzen ewig", season=2, episode=20, repeat=True)]
    new, _, _ = run(rule(new_only=True), progs, [])
    new[0]["status"] = "failed"
    mid = NOW + int(1.5 * H)               # the first airing still runs: a fresh recording would be incomplete
    new2, _, _ = run(rule(new_only=True), progs, new, now=mid)
    assert [r["start"] for r in new2] == [progs[1]["start"]]   # the repeat, even with new_only
    # the rescheduled one fails too, on its own airing: nothing piles up
    new2[0]["status"] = "failed"
    new3, _, _ = run(rule(new_only=True), progs, new + new2, now=NOW + int(9.5 * H))
    assert new3 == []


def test_short_completed_recording_is_not_restarted_on_the_running_airing():
    progs = [prog(1, sub="Kristalle glänzen ewig", season=2, episode=20)]
    new, _, _ = run(rule(), progs, [])
    new[0].update(status="completed", duration=600)     # ffmpeg gave up early, 10 of 60 minutes
    assert run(rule(), progs, new, now=NOW + int(1.5 * H))[0] == []


def test_completed_counts_as_have_also_after_deletion_and_short_one_does_not():
    progs = [prog(9, sub="Kristalle glänzen ewig", season=2, episode=20)]
    done = {"id": "old", "series_id": "r1", "channel_id": CH, "status": "completed", "start": NOW - 50 * H,
            "stop": NOW - 49 * H, "ep_keys": ["num:2:20:0", "sub:kristalleglänzenewig"], "ep_label": "S02E20"}
    new, _, rc = run(rule(), progs, [done])
    assert new == [] and "num:2:20:0" in rc["have"]
    r = rule()
    r["have"] = rc["have"]
    assert run(r, progs, [])[0] == []      # the recording is gone, the episode is still "have"
    short = dict(done, duration=600)       # 10 of 60 minutes
    assert len(run(rule(), progs, [short])[0]) == 1


def test_redundant_scheduled_cancels_duplicates_from_have_or_earlier_airing():
    from app.series import redundant_scheduled

    r = rule()
    r["have"] = {"num:5:1:0": {"label": "S05E01", "rec": "done1", "at": NOW, "sub": "sub:exodus"}}
    recs = [
        {"id": "dup_have", "status": "scheduled", "start": NOW + 3600, "ep_keys": ["num:5:1:0", "sub:exodus"]},
        {"id": "first_s5e2", "status": "scheduled", "start": NOW + 7200, "ep_keys": ["num:5:2:0", "sub:todfeinde"]},
        {"id": "dup_s5e2", "status": "scheduled", "start": NOW + 14400, "ep_keys": ["num:5:2:0", "sub:todfeinde"]},
    ]
    assert redundant_scheduled(r, recs) == ["dup_have", "dup_s5e2"]


def test_shifted_start_moves_scheduled_and_extends_running():
    progs = [prog(1, sub="Kristalle glänzen ewig", season=2, episode=20)]
    new, _, _ = run(rule(), progs, [])
    moved = [prog(1.5, sub="Kristalle glänzen ewig", season=2, episode=20)]
    new2, upd, _ = run(rule(), moved, new)
    assert new2 == [] and upd[0][1]["start"] == moved[0]["start"] and upd[0][1]["start_ts"] == moved[0]["start"]
    running = apply(new, [], [])
    running[0]["status"] = "recording"
    longer = [prog(1, sub="Kristalle glänzen ewig", season=2, episode=20, dur_h=1.5)]
    _, upd2, _ = run(rule(), longer, running, now=NOW + int(1.2 * H))
    assert upd2[0][1]["stop"] == longer[0]["stop"] and "start" not in upd2[0][1]


def test_removed_airing_stays_removed():
    progs = [prog(1, sub="Kristalle glänzen ewig", season=2, episode=20)]
    r = rule()
    r["skipped"] = [f"{CH}:{progs[0]['start']}"]
    assert run(r, progs, [])[0] == []


def test_series_synopsis_is_no_identity_and_unsure_records():
    synopsis = "Hauptkommissar Beissl und sein Team ermitteln im Berchtesgadener Land in spannenden Fällen."
    progs = [prog(1, desc=synopsis), prog(5, desc=synopsis), prog(9, desc=synopsis)]
    new, _, _ = run(rule(), progs, [])
    assert len(new) == 3                   # no episode identity at all: record every airing


def test_new_only_paused_title_match_and_ended():
    progs = [prog(1, sub="A", season=1, episode=1, repeat=True), prog(2, sub="B", season=1, episode=2),
             prog(3, title="Watzmann ermittelt: Spezial", sub="C", season=0, episode=1), prog(-2, sub="D", season=1, episode=3)]
    assert [r["sub_title"] for r in run(rule(new_only=True), progs, [])[0]] == ["B"]
    assert [r["sub_title"] for r in run(rule(match="prefix"), progs, [])[0]] == ["A", "B", "C"]
    paused = rule()
    paused["paused"] = True
    assert run(paused, progs, [])[0] == []


def test_double_episode_parts_are_two_recordings():
    progs = [prog(1, sub="Doppelfolge (1)", season=2, episode=20), prog(2, sub="Doppelfolge (2)", season=2, episode=20)]
    progs[0]["part"], progs[1]["part"] = 1, 2
    assert [r["ep_label"] for r in run(rule(), progs, [])[0]] == ["S02E20 (Teil 1)", "S02E20 (Teil 2)"]
    same = [prog(1, sub="Doppelfolge", season=2, episode=20), prog(2, sub="Doppelfolge", season=2, episode=20)]
    same[0]["part"], same[1]["part"] = 1, 2         # one episode title for both parts
    assert len(run(rule(), same, [])[0]) == 2


def test_contradicting_episode_titles_beat_a_shared_number():
    # real ProSieben guide: three pairs of different episodes with one number each
    progs = [prog(1, title="Die Simpsons", sub="Zu Ehren von Murphy", season=6, episode=23),
             prog(2, title="Die Simpsons", sub="Die Springfield Connection", season=6, episode=23),
             prog(3, title="Die Simpsons", sub="Wer erschoss Mr. Burns? (1)", season=7, episode=1),
             prog(4, title="Die Simpsons", sub="Wer erschoss Mr. Burns? (2)", season=7, episode=1),
             prog(9, title="Die Simpsons", sub="Zu Ehren von Murphy", season=6, episode=23, repeat=True)]
    r = new_rule(CH, "Die Simpsons", now=NOW)
    new, _, _ = plan(r, progs, [], NOW)
    assert [(x["ep_label"], x["sub_title"]) for x in new] == [
        ("S06E23", "Zu Ehren von Murphy"), ("S06E23", "Die Springfield Connection"),
        ("S07E01 (Teil 1)", "Wer erschoss Mr. Burns? (1)"), ("S07E01 (Teil 2)", "Wer erschoss Mr. Burns? (2)")]
    # a finished "Zu Ehren von Murphy" must not block "Die Springfield Connection" next week
    done = dict(new[0], status="completed", id="done1")
    _, _, rc = plan(r, [], [done], NOW)
    r["have"] = rc["have"]
    later = [prog(1, title="Die Simpsons", sub="Die Springfield Connection", season=6, episode=23),
             prog(2, title="Die Simpsons", sub="Zu Ehren von Murphy", season=6, episode=23)]
    assert [x["sub_title"] for x in plan(r, later, [], NOW)[0]] == ["Die Springfield Connection"]


def test_keep_last():
    recs = [{"id": str(i), "status": "completed", "start": i} for i in range(5)] + [{"id": "s", "status": "scheduled", "start": 99}]
    assert keep_last({"keep": 2}, recs) == ["2", "1", "0"]
    assert keep_last({"keep": 0}, recs) == []


def test_series_reschedules_on_interruptions_and_respects_retry_max():
    r = new_rule(CH, "Show", new_only=True, now=NOW)
    p1 = prog(1, title="Show", sub="Pilot", season=1, episode=1)
    first, _, _ = plan(r, [p1], [], NOW)
    bad = dict(first[0], id="rec-bad", status="completed", interruptions=2, stalls=2, restarts=0)

    repeat_airing = prog(5, title="Show", sub="Pilot", season=1, episode=1, repeat=True)
    new, updates, _ = plan(r, [repeat_airing], [bad], NOW, retry_threshold=1, retry_max=2)
    assert len(new) == 1
    assert new[0]["replaces_id"] == "rec-bad"
    assert ("rec-bad", {"retry_count": 1}) in updates

    # When retry_max is reached, do not schedule another retry
    exhausted = dict(bad, retry_count=2)
    assert plan(r, [repeat_airing], [exhausted], NOW, retry_threshold=1, retry_max=2)[0] == []


def test_series_planner_replaces_worse_and_discards_worse_retry(tmp_path):
    from types import SimpleNamespace
    from app.epgdb import EpgDb
    from app.series import SeriesPlanner
    from app.store import Store
    from app.xmltv import Programme

    store = Store(tmp_path / "store.json")
    db = EpgDb(tmp_path / "epg.sqlite")

    class FakeDvr:
        def __init__(self):
            self.cancelled = []
        def cancel(self, rec_id):
            self.cancelled.append(rec_id)
            store.remove_recording(rec_id)
            return True

    dvr = FakeDvr()
    rule = new_rule("de1", "Tatort", now=NOW)
    store.add_series(rule)
    db.replace_source("s", {"de1": "de1"}, [
        Programme("de1", NOW + 3600, NOW + 7200, "Tatort", sub_title="Folge 1", season=1, episode=1),
    ])
    old_file = tmp_path / "old.mp4"
    old_file.write_bytes(b"old")
    store.add_recording({
        "id": "old1", "channel_id": "de1", "title": "Tatort", "series_id": rule["id"],
        "start": NOW - 7200, "stop": NOW - 3600, "start_ts": NOW - 7200, "stop_ts": NOW - 3600,
        "status": "completed", "file_path": str(old_file), "duration": 3600.0,
        "ep_keys": sorted(ep.identities("Tatort", "Folge 1", "", ep.Number(1, 1))), "ep_label": "S01E01",
        "stalls": 3, "restarts": 0, "interruptions": 3, "retry_count": 0,
    })

    planner = SeriesPlanner(store, db, dvr, clock=lambda: NOW)
    assert planner.run() == 1
    recs = store.recordings()
    retry = next(x for x in recs if x["id"] != "old1")
    assert retry["replaces_id"] == "old1"

    # Case 1: retry finishes with MORE interruptions -> discard retry, keep old1
    store.update_recording(retry["id"], status="completed", duration=3600.0, interruptions=4, stalls=4, restarts=0)
    planner.run()
    assert store.get_recording("old1") is not None
    assert store.get_recording(retry["id"]) is None

    # Case 2: new retry finishes with FEWER interruptions -> replace old1
    store.add_recording({
        "id": "new2", "channel_id": "de1", "title": "Tatort", "series_id": rule["id"],
        "start": NOW + 3600, "stop": NOW + 7200, "start_ts": NOW + 3600, "stop_ts": NOW + 7200,
        "status": "completed", "duration": 3600.0, "replaces_id": "old1",
        "ep_keys": sorted(ep.identities("Tatort", "Folge 1", "", ep.Number(1, 1))), "ep_label": "S01E01",
        "stalls": 1, "restarts": 0, "interruptions": 1,
    })
    planner.run()
    assert store.get_recording("old1") is None
    assert store.get_recording("new2") is not None
    assert store.get_recording("new2")["replaces_id"] is None


def test_movie_retry_cross_channel_same_language_only(tmp_path):
    from types import SimpleNamespace
    from app.epgdb import EpgDb
    from app.series import SeriesPlanner
    from app.store import Store
    from app.xmltv import Programme

    store = Store(tmp_path / "store.json")
    db = EpgDb(tmp_path / "epg.sqlite")

    class FakeBook:
        chans = {
            "ard": SimpleNamespace(id="ard", name="ARD", country="de", group="DE", tvg_id="ard.de"),
            "orf1": SimpleNamespace(id="orf1", name="ORF 1", country="at", group="AT", tvg_id="orf1.at"),
            "bbc1": SimpleNamespace(id="bbc1", name="BBC One", country="uk", group="UK", tvg_id="bbc1.uk"),
            "rts1": SimpleNamespace(id="rts1", name="RTS Un", country="ch", group="RTS", tvg_id="rts1.ch"),
        }
        def lookup(self, cid):
            return self.chans.get(cid)

    class FakeDvr:
        def cancel(self, rec_id):
            store.remove_recording(rec_id)
            return True

    db.replace_source("s", {"ard": "ard", "orf1": "orf1", "bbc1": "bbc1", "rts1": "rts1"}, [
        Programme("bbc1", NOW + 1800, NOW + 7200, "Inception", year="2010"),
        Programme("rts1", NOW + 2000, NOW + 7400, "Inception", year="2010"),
        Programme("orf1", NOW + 3600, NOW + 9000, "Inception", year="2010"),
    ])
    store.add_recording({
        "id": "mov1", "channel_id": "ard", "channel_name": "ARD", "title": "Inception",
        "media_type": "movie", "year": "2010",
        "start": NOW - 7200, "stop": NOW - 1800, "start_ts": NOW - 7200, "stop_ts": NOW - 1800,
        "status": "completed", "duration": 5400.0, "stalls": 2, "restarts": 0, "interruptions": 2,
    })

    planner = SeriesPlanner(store, db, FakeDvr(), book=FakeBook(), clock=lambda: NOW)
    assert planner.run() == 1
    recs = store.recordings()
    retry = next(r for r in recs if r["id"] != "mov1")
    assert retry["channel_id"] == "orf1"   # skipped bbc1 (en) and rts1 (fr), picked orf1 (de)
    assert retry["replaces_id"] == "mov1"


def test_failed_airing_on_the_old_channel_id_is_not_restarted_after_a_move():
    progs = [prog(1, sub="Kristalle glänzen ewig", season=2, episode=20)]
    new, _, _ = run(rule(), progs, [])
    new[0].update(status="failed", channel_id="old-address")    # recorded on the dead address, rule moved since
    assert run(rule(), progs, new, now=NOW + int(1.5 * H))[0] == []


def _movie_setup(tmp_path, progs):
    from types import SimpleNamespace
    from app.epgdb import EpgDb
    from app.series import SeriesPlanner
    from app.store import Store

    store = Store(tmp_path / "store.json")
    db = EpgDb(tmp_path / "epg.sqlite")
    calls = []
    window = db.programmes_in_window
    db.programmes_in_window = lambda lo, hi: calls.append((lo, hi)) or window(lo, hi)

    class FakeBook:
        def lookup(self, cid):
            return SimpleNamespace(id=cid, name=cid.upper(), country="de", group="DE", tvg_id=f"{cid}.de")

    class FakeDvr:
        def cancel(self, rec_id):
            store.remove_recording(rec_id)
            return True

    db.replace_source("s", {"ard": "ard", "zdf": "zdf"}, progs)
    store.add_recording({
        "id": "mov1", "channel_id": "ard", "channel_name": "ARD", "title": "Inception", "media_type": "movie",
        "start": NOW - 7200, "stop": NOW - 1800, "start_ts": NOW - 7200, "stop_ts": NOW - 1800,
        "status": "completed", "duration": 5400.0, "stalls": 2, "restarts": 0,
    })
    return store, SeriesPlanner(store, db, FakeDvr(), book=FakeBook(), clock=lambda: NOW), calls


def test_failed_movie_retry_is_dropped_and_the_old_recording_stays(tmp_path):
    from app.xmltv import Programme

    store, planner, _ = _movie_setup(tmp_path, [Programme("zdf", NOW + 3600, NOW + 9000, "Inception")])
    assert planner.run() == 1
    retry = next(r for r in store.recordings() if r["id"] != "mov1")
    store.update_recording(retry["id"], status="failed", error="Quelle tot")
    planner.run()
    assert store.get_recording(retry["id"]) is None              # no dead entry left in the library
    old = store.get_recording("mov1")
    assert old is not None and old["retry_count"] == 1           # the attempt still counts


def test_fruitless_movie_search_is_not_repeated_every_minute(tmp_path):
    store, planner, calls = _movie_setup(tmp_path, [])
    assert planner.run() == 0
    assert planner.run() == 0
    assert len(calls) == 1                                        # same movies, same slot: no second guide load


def test_failed_recording_is_cleaned_up_once_the_episode_was_recorded():
    progs = [prog(1, sub="Kristalle glänzen ewig", season=2, episode=20),
             prog(9, sub="Kristalle glänzen ewig", season=2, episode=20, repeat=True)]
    first, _, _ = run(rule(), progs, [])
    failed = dict(first[0], id="f", status="failed", file_path=None, stop_ts=progs[0]["stop"])
    later = NOW + 3 * H
    again, _, _ = run(rule(), progs, [failed], now=later)
    assert superseded_failures([failed, *again], later) == []          # the repeat is only scheduled
    assert retry_state(failed, [failed, *again], 1, 3)["state"] == "planned"
    done = dict(again[0], id="ok", status="completed")
    assert superseded_failures([failed, done], NOW + 11 * H) == ["f"]
    assert superseded_failures([dict(failed, file_path="x.ts"), done], NOW + 11 * H) == []   # a file: user decides


def test_retry_state_explains_what_happens_next():
    p1 = prog(1, title="Show", sub="Pilot", season=1, episode=1)
    first, _, _ = plan(new_rule(CH, "Show", now=NOW), [p1], [], NOW)
    rec = dict(first[0], id="a", status="completed", stalls=0, restarts=1)
    assert retry_state(dict(rec, restarts=0), [rec], 1, 3) is None
    assert retry_state(rec, [rec], 0, 3) is None                       # retries switched off
    assert retry_state(rec, [rec], 1, 3) == {"state": "searching", "tries": 0, "max": 3}
    assert retry_state(dict(rec, retry_count=3), [rec], 1, 3)["state"] == "exhausted"
    assert retry_state(dict(rec, retry_disabled=True), [rec], 1, 3)["state"] == "off"
    retry = dict(rec, id="b", status="scheduled", replaces_id="a", start=NOW + 9 * H, channel_name="TELE 5")
    st = retry_state(rec, [rec, retry], 1, 3)
    assert st == {"state": "planned", "id": "b", "start": NOW + 9 * H, "channel_name": "TELE 5"}
    assert retry_state(retry, [rec, retry], 1, 3) is None
