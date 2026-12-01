"""Series recordings: a rule (channel + series title) that schedules every episode once.

The planner is idempotent: it can run every minute, after a restart or twice in a row and never schedules an airing
or an episode twice. It works on three things it can always rebuild from the store and the guide:
- the rule's `have`: identities of episodes recorded completely (kept when the file is deleted: deleted = seen),
- the rule's `skipped`: airings the user removed from the schedule (tombstones),
- the rule's recordings in the store (scheduled ... completed/failed).

Duplicates: an airing is skipped as "already have" only on strong evidence (a guide/text/learned number or an exact
episode title, see app/episodes.py). When unsure it records: a duplicate is cheaper than a missed episode.
Resilience: a failed or short recording doesn't count, so the next airing of that episode is planned on the next run;
a shifted start time moves the scheduled recording; a running one is extended when the guide says it runs longer.
"""
from __future__ import annotations

import logging
import subprocess
import time
import uuid
from collections import defaultdict

from app import episodes as ep
from app.dvr import DEFAULT_PAD_MIN, new_recording

log = logging.getLogger("dvr")

HORIZON = 48 * 3600          # plan this far ahead (the guide holds ~48 h)
SAME_AIRING_S = 10 * 60      # a recording within this of an airing's start is that airing
SHIFT_S = 3 * 3600           # ... or within this, when it also shares a strong identity (the guide moved it)
MIN_COMPLETE = 0.8           # a recording counts as "have" from this share of the programme's length
ACTIVE = ("scheduled", "warming", "recording", "remuxing")


def new_rule(channel_id: str, title: str, *, channel_name: str = "", match: str = "exact", new_only: bool = False,
             keep: int = 0, now: int | None = None) -> dict:
    return {"id": uuid.uuid4().hex, "channel_id": channel_id, "channel_name": channel_name, "title": title,
            "match": match if match in ("exact", "prefix") else "exact", "new_only": bool(new_only),
            "keep": max(0, int(keep)), "paused": False, "created_at": now if now is not None else int(time.time()),
            "have": {}, "skipped": []}


def title_matches(rule: dict, title: str) -> bool:
    want, got = ep.norm(rule["title"]), ep.norm(title)
    return got == want if rule.get("match") != "prefix" else bool(want) and got.startswith(want)


def classify(p: dict, learned=None, external=None) -> tuple[ep.Number | None, ep.Number | None]:
    """-> (number for the label, number reliable enough for duplicate decisions). Guide > text > learned; an
    external lookup (TVmaze) only fills the label, it never makes an airing a duplicate."""
    guide = ep.Number(p.get("season"), p.get("episode"), p.get("part"), "epg") if p.get("episode") is not None or p.get("season") is not None else None
    text = ep.from_text(p.get("sub_title", ""), p.get("title", ""), p.get("desc", ""))
    num = ep.best(guide, text)
    if num is not None and num.part is None and (part := ep.split_part(p.get("sub_title", ""))[1]):
        num = ep.Number(num.season, num.episode, part, num.source)      # "Wer erschoss Mr. Burns? (2)"
    if (num is None or not num.complete) and learned is not None and p.get("sub_title"):
        num = ep.best(num, learned(p["title"], p["sub_title"]))
    reliable = num if num is not None and num.complete else None
    if reliable is None and external is not None and p.get("sub_title"):
        num = ep.best(num, external(p["title"], p["sub_title"]))
    return num, reliable


def _desc_ok(cands: list[dict]) -> dict[str, bool]:
    """A description hash is only an identity when it doesn't stand for several episodes (a series synopsis)."""
    seen: dict[str, set] = defaultdict(set)
    for c in cands:
        if dk := ep.desc_key(c["p"].get("desc", "")):
            other = {k for k in c["keys0"] if not k.startswith("desc:")}
            seen[dk].add(frozenset(other) if other else c["p"]["start"])
    return {dk: len(v) <= 1 for dk, v in seen.items()}


def _airing(channel_id: str, start: int) -> str:
    return f"{channel_id}:{start}"


def recording_counts(rec: dict) -> bool:
    """Completed and long enough to count as having the episode."""
    if rec.get("status") != "completed":
        return False
    want = max(1, rec.get("stop", 0) - rec.get("start", 0))
    dur = rec.get("duration")
    return dur is None or dur >= MIN_COMPLETE * want      # duration unknown (not probed yet): trust completed


def plan(rule: dict, programmes: list[dict], recordings: list[dict], now: int, *, learned=None, external=None,
         pad: tuple[int, int] = (0, 0)) -> tuple[list[dict], list[tuple[str, dict]], dict]:
    """Pure: -> (new recordings, [(recording id, changed fields)], rule fields to update).
    `programmes`: the rule channel's guide rows; `recordings`: all recordings of this rule."""
    have: dict = dict(rule.get("have") or {})
    rule_changes: dict = {}
    # 1. finished recordings that count become "have" (once)
    for rec in recordings:
        if recording_counts(rec):
            for k in rec.get("ep_keys") or []:
                if ep.strong({k}) and k not in have:
                    have[k] = {"label": rec.get("ep_label", ""), "rec": rec["id"], "at": now,
                               "sub": _sub(rec.get("ep_keys") or [])}
    if have != (rule.get("have") or {}):
        rule_changes["have"] = have
    if rule.get("paused"):
        return [], [], rule_changes

    # 2. candidate airings
    cands = []
    for p in programmes:
        if not title_matches(rule, p["title"]) or p["stop"] <= now + 60 or p["start"] > now + HORIZON:
            continue
        if rule.get("new_only") and p.get("repeat"):
            continue
        label_num, reliable = classify(p, learned, external)
        cands.append({"p": p, "num": label_num, "reliable": reliable,
                      "keys0": ep.identities(p["title"], p.get("sub_title", ""), p.get("desc", ""), reliable)})
    ok = _desc_ok(cands)
    for c in cands:
        dk = ep.desc_key(c["p"].get("desc", ""))
        c["keys"] = ep.identities(c["p"]["title"], c["p"].get("sub_title", ""), c["p"].get("desc", ""), c["reliable"],
                                  desc_ok=ok.get(dk, True))

    # 3. match existing recordings to airings (each recording to one airing)
    updates: list[tuple[str, dict]] = []
    owners: list[set[str]] = []     # identities of each episode we have or have scheduled
    taken: set[str] = set()
    live = [r for r in recordings if r.get("status") in ACTIVE]
    for c in sorted(cands, key=lambda c: c["p"]["start"]):
        p = c["p"]
        match = None
        for r in live:
            if r["id"] in taken or r["channel_id"] != rule["channel_id"]:
                continue
            d = abs(r["start"] - p["start"])
            if d <= SAME_AIRING_S or (d <= SHIFT_S and same_episode(c["keys"], set(r.get("ep_keys") or []))):
                match = r
                break
        if match is None:
            continue
        taken.add(match["id"])
        c["rec"] = match
        fields = _meta(p, c) if set(c["keys"]) != set(match.get("ep_keys") or []) or c["num"] and c["num"].label != match.get("ep_label") else {}
        if match["status"] == "scheduled" and (match["start"] != p["start"] or match["stop"] != p["stop"]):
            fields.update(start=p["start"], stop=p["stop"], start_ts=p["start"] - match.get("pad_start_min", 0) * 60,
                          stop_ts=p["stop"] + match.get("pad_end_min", 0) * 60)
        elif match["status"] in ("warming", "recording") and p["stop"] > match["stop"]:
            fields.update(stop=p["stop"], stop_ts=p["stop"] + match.get("pad_end_min", 0) * 60)   # runs longer
        if fields:
            updates.append((match["id"], fields))
        owners.append(set(c["keys"]) | set(match.get("ep_keys") or []))

    # 4. schedule what's missing
    skipped = set(rule.get("skipped") or [])
    new: list[dict] = []
    by_rec: dict[str, set[str]] = defaultdict(set)
    for k, v in have.items():
        by_rec[v.get("rec") or k].update({k, *([v["sub"]] if v.get("sub") else [])})
    owners += list(by_rec.values())
    for c in sorted(cands, key=lambda c: c["p"]["start"]):
        if "rec" in c:
            continue
        p = c["p"]
        if _airing(rule["channel_id"], p["start"]) in skipped:
            continue
        if any(same_episode(c["keys"], o) for o in owners):
            continue        # recorded already, or an earlier airing of the same episode is scheduled
        rec = new_recording(rule["channel_id"], p["title"], p["start"], p["stop"], channel_name=rule.get("channel_name", ""),
                            source="series", pad_start_min=pad[0], pad_end_min=pad[1], now=now)
        rec.update(series_id=rule["id"], **_meta(p, c))
        new.append(rec)
        owners.append(set(c["keys"]))
    return new, updates, rule_changes


def _sub(keys) -> str:
    return next((k for k in keys if k.startswith("sub:")), "")


def same_episode(a: set[str], b: set[str]) -> bool:
    """Same episode: they share a strong identity and their episode titles don't contradict each other. Guides do
    give two different episodes one number ("Zu Ehren von Murphy" and "Die Springfield Connection", both S06E23 on
    ProSieben): the differing titles win over the shared number."""
    if not ep.strong(a & b):
        return False
    sa, sb = _sub(a), _sub(b)
    return not (sa and sb and sa != sb)


def _meta(p: dict, c: dict) -> dict:
    num: ep.Number | None = c["num"]
    return {"series_title": p["title"], "sub_title": p.get("sub_title", ""), "desc": p.get("desc", ""),
            "category": p.get("category", ""), "icon": p.get("icon", ""), "year": p.get("year", ""),
            "season": num.season if num else None, "episode": num.episode if num else None,
            "part": num.part if num else None, "ep_label": num.label if num else "",
            "ep_source": num.source if num else "", "ep_keys": sorted(c["keys"]), "repeat": bool(p.get("repeat"))}


def media_duration(ffmpeg: str):
    """-> function(path) -> seconds or None (ffprobe missing or the file unreadable)."""
    from app.streaminfo import find_ffprobe
    ffprobe = find_ffprobe(ffmpeg)
    if not ffprobe:
        return None

    def probe(path: str) -> float | None:
        try:
            out = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                                 capture_output=True, timeout=30,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.decode().strip()
            return round(float(out), 1)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
    return probe


class SeriesPlanner:
    """Runs `plan` for every rule against the store, the guide and the DVR (call from a worker thread)."""

    def __init__(self, store, epgdb, dvr, *, probe_duration=None, lookup=None, clock=time.time):
        self.store, self.epgdb, self.dvr = store, epgdb, dvr
        self.lookup = lookup                  # app.episodelookup.EpisodeLookup or None
        self._probe = probe_duration          # path -> seconds or None
        self._clock = clock

    def run(self) -> int:
        """-> number of recordings scheduled."""
        now = int(self._clock())
        pad = (self.store.get_setting("dvr_pad_start_min", DEFAULT_PAD_MIN), self.store.get_setting("dvr_pad_end_min", DEFAULT_PAD_MIN))
        added = 0
        for rule in self.store.series_rules():
            try:
                added += self._run_rule(rule, now, pad)
            except Exception:
                log.exception("series %s (%s): planning failed", rule.get("title"), rule.get("id"))
        return added

    def _run_rule(self, rule: dict, now: int, pad: tuple[int, int]) -> int:
        recs = [r for r in self.store.recordings() if r.get("series_id") == rule["id"]]
        for r in recs:      # how long the file really is (a restarted ffmpeg can leave gaps): decides "have"
            if r.get("status") == "completed" and "duration" not in r and r.get("file_path") and self._probe:
                r["duration"] = self._probe(r["file_path"])
                self.store.update_recording(r["id"], duration=r["duration"])
        progs = self.epgdb.channel_programmes(rule["channel_id"], now - 3 * 3600, now + HORIZON)
        new, updates, rule_changes = plan(rule, progs, recs, now, learned=self.epgdb.learned,
                                          external=self.lookup.lookup if self.lookup else None, pad=pad)
        if rule_changes:
            self.store.update_series(rule["id"], **rule_changes)
        for rec_id, fields in updates:
            self.store.update_recording(rec_id, **fields)
        for rec in new:
            log.info("series %s: scheduled %s %s at %s", rule["title"], rec.get("ep_label") or "?",
                     rec.get("sub_title") or "", rec["start"])
            self.store.add_recording(rec)
            recs.append(rec)
        cur_rule = {**rule, **rule_changes} if rule_changes else rule
        for rec_id in redundant_scheduled(cur_rule, recs):
            log.info("series %s: cancelling duplicate scheduled %s", rule["title"], rec_id)
            self.dvr.cancel(rec_id)
        for rec_id in keep_last(rule, recs):
            log.info("series %s: deleting %s (keeps the newest %d)", rule["title"], rec_id, rule["keep"])
            self.dvr.cancel(rec_id)
        return len(new)

    def skip(self, rec: dict) -> None:
        """The user removed a scheduled episode: remember the airing so the planner doesn't bring it back."""
        rule = self.store.get_series(rec.get("series_id") or "")
        if rule is None:
            return
        if rec.get("status") in ("scheduled", "warming"):
            skipped = list(rule.get("skipped") or [])
            skipped.append(_airing(rec["channel_id"], rec["start"]))
            self.store.update_series(rule["id"], skipped=skipped[-500:])
        elif recording_counts(rec):     # a finished one: deleted = seen
            have = dict(rule.get("have") or {})
            for k in rec.get("ep_keys") or []:
                if ep.strong({k}):
                    have.setdefault(k, {"label": rec.get("ep_label", ""), "rec": rec["id"], "at": int(self._clock())})
            self.store.update_series(rule["id"], have=have)


def redundant_scheduled(rule: dict, recordings: list[dict]) -> list[str]:
    """Ids of `scheduled` recordings whose episode is already in `have` or covered by an earlier active recording."""
    by_rec: dict[str, set[str]] = defaultdict(set)
    for k, v in (rule.get("have") or {}).items():
        by_rec[v.get("rec") or k].update({k, *([v["sub"]] if v.get("sub") else [])})
    owners: list[set[str]] = list(by_rec.values())
    live = sorted((r for r in recordings if r.get("status") in ACTIVE),
                  key=lambda r: (r["start"], 0 if r.get("status") != "scheduled" else 1))
    cancel: list[str] = []
    for r in live:
        keys = set(r.get("ep_keys") or [])
        if r.get("status") == "scheduled" and any(same_episode(keys, o) for o in owners):
            cancel.append(r["id"])
        else:
            owners.append(keys)
    return cancel


def keep_last(rule: dict, recordings: list[dict]) -> list[str]:
    """Ids of completed recordings beyond the rule's "keep the newest N" (0 = keep all)."""
    n = rule.get("keep") or 0
    done = sorted((r for r in recordings if r.get("status") == "completed"), key=lambda r: r["start"], reverse=True)
    return [r["id"] for r in done[n:]] if n else []
