from app import episodes as ep
from app.series import keep_last, new_rule, plan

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
