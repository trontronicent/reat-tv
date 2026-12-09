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
from app.dvr import (
    DEFAULT_PAD_MIN,
    DEFAULT_RETRY_MAX,
    DEFAULT_RETRY_THRESHOLD,
    new_recording,
    recording_interruptions,
)
from app.playlist import country_from_tvg_id

log = logging.getLogger("dvr")

HORIZON = 48 * 3600          # plan this far ahead (the guide holds ~48 h)
SAME_AIRING_S = 10 * 60      # a recording within this of an airing's start is that airing
SHIFT_S = 3 * 3600           # ... or within this, when it also shares a strong identity (the guide moved it)
MOVIE_SCAN_S = 15 * 60       # a fruitless guide search for movie retries is repeated at most this often
MIN_COMPLETE = 0.8           # a recording counts as "have" from this share of the programme's length
ACTIVE = ("scheduled", "warming", "recording", "remuxing")
_LANG_GROUP = {
    "de": "de", "at": "de",
    "uk": "en", "gb": "en", "us": "en", "ca": "en", "au": "en", "ie": "en", "nz": "en",
    "fr": "fr", "be": "fr", "lu": "fr",
    "it": "it",
    "es": "es", "mx": "es", "ar": "es",
}
_COPY_META_FIELDS = ("media_type", "poster_key", "tmdb_id", "thetvdb_id", "overview", "genres", "year")


def channel_language(ch) -> str:
    """Coarse language code ('de', 'en', 'fr', ...) for a Channel, or '' if unknown."""
    if ch is None:
        return ""
    cc = (getattr(ch, "country", "") or "").strip().lower()
    if not cc and getattr(ch, "tvg_id", ""):
        cc = country_from_tvg_id(ch.tvg_id).lower()
    if not cc:
        return ""
    if cc == "ch":
        hint = f"{getattr(ch, 'group', '')} {getattr(ch, 'name', '')}".lower()
        if any(w in hint for w in ("rts ", "rts1", "rts2", "léman", "leman", "romand", "franc", "suisse fr")):
            return "fr"
        if any(w in hint for w in ("rsi ", "rsi1", "rsi2", "ticino", "ital")):
            return "it"
        return "de"
    return _LANG_GROUP.get(cc, cc)


def same_language(book, cid_a: str, cid_b: str) -> bool:
    """True if both channels share a known language (or are the exact same channel)."""
    if cid_a == cid_b:
        return True
    if book is None:
        return False
    la = channel_language(book.lookup(cid_a))
    lb = channel_language(book.lookup(cid_b))
    return bool(la and lb and la == lb)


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
         pad: tuple[int, int] = (0, 0), retry_threshold: int = 0, retry_max: int = 0) -> tuple[list[dict], list[tuple[str, dict]], dict]:
    """Pure: -> (new recordings, [(recording id, changed fields)], rule fields to update).
    `programmes`: the rule channel's guide rows; `recordings`: all recordings of this rule."""
    have: dict = dict(rule.get("have") or {})
    rule_changes: dict = {}
    # 1. finished recordings that count become "have" (once); imperfect ones stay eligible for a quality retry
    retrying_recs: list[tuple[set[str], dict]] = []
    active_keys: list[set[str]] = [set(r.get("ep_keys") or []) for r in recordings if r.get("status") in ACTIVE]
    for rec in recordings:
        if recording_counts(rec):
            keys = set(rec.get("ep_keys") or [])
            for k in keys:
                if ep.strong({k}) and k not in have:
                    have[k] = {"label": rec.get("ep_label", ""), "rec": rec["id"], "at": now,
                               "sub": _sub(keys)}
            if (retry_threshold > 0 and retry_max > 0 and not rec.get("retry_disabled")
                    and not rec.get("replaces_id")
                    and recording_interruptions(rec) >= retry_threshold
                    and int(rec.get("retry_count") or 0) < retry_max
                    and not any(same_episode(keys, ak) for ak in active_keys)):
                retrying_recs.append((keys, rec))
    if have != (rule.get("have") or {}):
        rule_changes["have"] = have
    if rule.get("paused"):
        return [], [], rule_changes

    # 2. candidate airings
    cands = []
    for p in programmes:
        if not title_matches(rule, p["title"]) or p["stop"] <= now + 60 or p["start"] > now + HORIZON:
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

    # 3b. airings a recording already tried and lost (failed, or ended too short): never start that airing again,
    # a fresh recording would only catch the rest of it. The episode stays missing, so a later airing gets planned
    # (a repeat too, with new_only), but each airing at most once.
    dead = [r for r in recordings if r.get("status") not in ACTIVE and not recording_counts(r)]
    lost_keys = [set(r.get("ep_keys") or []) for r in dead if r.get("ep_keys")]
    for c in cands:
        if "rec" in c:
            continue
        p = c["p"]
        for r in dead:      # the same episode at the same time on another id: the channel moved to a new address
            d = abs(r["start"] - p["start"])
            same = same_episode(c["keys"], set(r.get("ep_keys") or []))
            if (r["channel_id"] == rule["channel_id"] and (d <= SAME_AIRING_S or d <= SHIFT_S and same)
                    or d <= SAME_AIRING_S and same):
                c["lost"] = True
                break

    # 4. schedule what's missing
    skipped = set(rule.get("skipped") or [])
    new: list[dict] = []
    by_rec: dict[str, set[str]] = defaultdict(set)
    for k, v in have.items():
        if any(same_episode({k, *([v["sub"]] if v.get("sub") else [])}, rk) for rk, _ in retrying_recs):
            continue
        by_rec[v.get("rec") or k].update({k, *([v["sub"]] if v.get("sub") else [])})
    owners += list(by_rec.values())
    for c in sorted(cands, key=lambda c: c["p"]["start"]):
        if "rec" in c or c.get("lost"):
            continue
        p = c["p"]
        if _airing(rule["channel_id"], p["start"]) in skipped:
            continue
        if any(same_episode(c["keys"], o) for o in owners):
            continue        # recorded already, or an earlier airing of the same episode is scheduled
        retry_old = next((r for rk, r in retrying_recs if same_episode(c["keys"], rk)), None)
        if (rule.get("new_only") and p.get("repeat") and retry_old is None
                and not any(same_episode(c["keys"], lk) for lk in lost_keys)):
            continue
        rec = new_recording(rule["channel_id"], p["title"], p["start"], p["stop"], channel_name=rule.get("channel_name", ""),
                            source="series", pad_start_min=pad[0], pad_end_min=pad[1], now=now)
        rec.update(series_id=rule["id"], **_meta(p, c))
        if retry_old is not None:
            rec["replaces_id"] = retry_old["id"]
            updates.append((retry_old["id"], {"retry_count": int(retry_old.get("retry_count") or 0) + 1}))
            retrying_recs = [(rk, r) for rk, r in retrying_recs if r["id"] != retry_old["id"]]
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

    def __init__(self, store, epgdb, dvr, *, probe_duration=None, lookup=None, book=None, clock=time.time):
        self.store, self.epgdb, self.dvr = store, epgdb, dvr
        self.lookup = lookup                  # app.episodelookup.EpisodeLookup or None
        self.book = book                      # app.channels.ChannelBook or None (for cross-channel language match)
        self._probe = probe_duration          # path -> seconds or None
        self._clock = clock
        self._movie_miss = None               # (movies wanting a retry, time slot) of the last fruitless guide search

    def run(self) -> int:
        """-> number of recordings scheduled."""
        now = int(self._clock())
        pad = (self.store.get_setting("dvr_pad_start_min", DEFAULT_PAD_MIN), self.store.get_setting("dvr_pad_end_min", DEFAULT_PAD_MIN))
        retry_threshold = int(self.store.get_setting("dvr_retry_threshold", DEFAULT_RETRY_THRESHOLD))
        retry_max = int(self.store.get_setting("dvr_retry_max", DEFAULT_RETRY_MAX))
        all_recs = self.store.recordings()       # one read per run, not two per rule
        self._probe_missing(all_recs)
        by_rule: dict[str, list[dict]] = defaultdict(list)
        for r in all_recs:
            by_rule[r.get("series_id") or ""].append(r)
        added = 0
        for rule in self.store.series_rules():
            try:
                added += self._run_rule(rule, now, pad, retry_threshold, retry_max, recs=by_rule.get(rule["id"], []))
            except Exception:
                log.exception("series %s (%s): planning failed", rule.get("title"), rule.get("id"))
        try:
            added += self._run_movies(now, pad, retry_threshold, retry_max, recs=by_rule.get("", []))
        except Exception:
            log.exception("movie retry planning failed")
        return added

    def _probe_missing(self, recs: list[dict]) -> None:
        for r in recs:      # how long the file really is (a restarted ffmpeg can leave gaps): decides "have"
            if r.get("status") == "completed" and "duration" not in r and r.get("file_path") and self._probe:
                r["duration"] = self._probe(r["file_path"])
                self.store.update_recording(r["id"], duration=r["duration"])

    def _resolve_replacements(self, recs: list[dict], rule: dict | None = None) -> tuple[dict | None, set[str]]:
        """Compare finished retry recordings (`replaces_id`) with the old recording; keep whichever has fewer
        interruptions. A failed movie retry is dropped; its airing is remembered on the old recording so it is not
        tried again. (A failed series retry stays: the planner reads lost airings from it.)
        -> (rule with updated "have", ids of removed recordings)."""
        rule_have = dict(rule.get("have") or {}) if rule else None
        have_changed = False
        removed: set[str] = set()
        for rec in list(recs):
            old_id = rec.get("replaces_id")
            if not old_id or rec.get("status") not in ("completed", "failed"):
                continue
            if rec["status"] == "failed" and rule is not None:
                continue
            old = self.store.get_recording(old_id)
            if old is None:
                self.store.update_recording(rec["id"], replaces_id=None)
                rec["replaces_id"] = None
                continue
            if rec["status"] == "failed":
                log.info("DVR retry %s failed, keeping %s: %s", rec["id"], old_id, rec.get("error") or "")
                tried = [*(old.get("retry_tried") or []), _airing(rec["channel_id"], rec["start"])]
                self.store.update_recording(old_id, retry_tried=tried[-20:])
                for r in recs:
                    if r["id"] == old_id:
                        r["retry_tried"] = tried[-20:]
                self.dvr.cancel(rec["id"])
                removed.add(rec["id"])
                continue
            better = recording_counts(rec) and recording_interruptions(rec) < recording_interruptions(old)
            if better:
                fields = {"replaces_id": None, "retry_count": int(old.get("retry_count") or 0)}
                for k in _COPY_META_FIELDS:
                    if not rec.get(k) and old.get(k):
                        fields[k] = old[k]
                self.store.update_recording(rec["id"], **fields)
                rec.update(fields)
                if rule_have is not None:
                    for hk, hv in rule_have.items():
                        if hv.get("rec") == old_id:
                            hv["rec"] = rec["id"]
                            have_changed = True
                log.info("DVR retry %s replaced %s (%d -> %d interruptions)",
                         rec["id"], old_id, recording_interruptions(old), recording_interruptions(rec))
                self.dvr.cancel(old_id)
                removed.add(old_id)
            else:
                log.info("DVR retry %s discarded (not better than %s: %d vs %d interruptions)",
                         rec["id"], old_id, recording_interruptions(rec), recording_interruptions(old))
                self.dvr.cancel(rec["id"])
                removed.add(rec["id"])
        if have_changed and rule is not None:
            self.store.update_series(rule["id"], have=rule_have)
            return {**rule, "have": rule_have}, removed
        return rule, removed

    def _run_rule(self, rule: dict, now: int, pad: tuple[int, int],
                  retry_threshold: int = 0, retry_max: int = 0, recs: list[dict] | None = None) -> int:
        if recs is None:
            recs = [r for r in self.store.recordings() if r.get("series_id") == rule["id"]]
            self._probe_missing(recs)
        resolved, removed = self._resolve_replacements(recs, rule)
        rule = resolved or rule
        recs = [r for r in recs if r["id"] not in removed]
        progs = self.epgdb.channel_programmes(rule["channel_id"], now - 3 * 3600, now + HORIZON)
        new, updates, rule_changes = plan(rule, progs, recs, now, learned=self.epgdb.learned,
                                          external=self.lookup.lookup if self.lookup else None, pad=pad,
                                          retry_threshold=retry_threshold, retry_max=retry_max)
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
        for rec_id in superseded_failures(recs, now):
            log.info("series %s: removing failed %s, the episode was recorded since", rule["title"], rec_id)
            self.dvr.cancel(rec_id)
        for rec_id in keep_last(rule, recs):
            log.info("series %s: deleting %s (keeps the newest %d)", rule["title"], rec_id, rule["keep"])
            self.dvr.cancel(rec_id)
        return len(new)

    def _run_movies(self, now: int, pad: tuple[int, int], retry_threshold: int, retry_max: int,
                    recs: list[dict] | None = None) -> int:
        if retry_threshold <= 0 or retry_max <= 0:
            return 0
        if recs is None:
            recs = [r for r in self.store.recordings() if not r.get("series_id")]
            self._probe_missing(recs)
        _, removed = self._resolve_replacements(recs)
        recs = [r for r in recs if r["id"] not in removed]
        pending_for = {r["replaces_id"] for r in recs if r.get("replaces_id") and r.get("status") in ACTIVE}
        need_retry = [
            r for r in recs
            if r.get("status") == "completed"
            and not r.get("retry_disabled")
            and not r.get("replaces_id")
            and r["id"] not in pending_for
            and recording_interruptions(r) >= retry_threshold
            and int(r.get("retry_count") or 0) < retry_max
        ]
        if not need_retry:
            return 0
        key = (frozenset(r["id"] for r in need_retry), now // MOVIE_SCAN_S)
        if key == self._movie_miss:
            return 0        # searched the guide for exactly these a moment ago and found nothing
        by_title: dict[str, list[dict]] = defaultdict(list)       # in start order, as the query returns them
        for p in self.epgdb.programmes_in_window(now + 60, now + HORIZON):
            by_title[ep.norm(p["title"])].append(p)
        existing_airings = {_airing(r["channel_id"], r["start"]) for r in recs}
        existing_airings |= {a for r in recs for a in r.get("retry_tried") or []}     # failed retries, dropped
        lang: dict[str, str] = {}

        def language(cid: str) -> str:
            if cid not in lang:
                lang[cid] = channel_language(self.book.lookup(cid)) if self.book else ""
            return lang[cid]

        added = 0
        for old in need_retry:
            want_dur = max(0, old["stop"] - old["start"])
            old_year = str(old.get("year") or "").strip()
            match = None
            for p in by_title.get(ep.norm(old["title"]), ()):
                if _airing(p["channel_id"], p["start"]) in existing_airings:
                    continue
                if p["channel_id"] != old["channel_id"] and not (language(old["channel_id"])
                                                                  and language(old["channel_id"]) == language(p["channel_id"])):
                    continue
                p_year = str(p.get("year") or "").strip()
                if old_year and p_year and old_year != p_year:
                    continue
                p_dur = max(0, p["stop"] - p["start"])
                if want_dur > 0 and not (0.65 * want_dur <= p_dur <= 1.5 * want_dur):
                    continue
                match = p
                break
            if match is None:
                continue
            ch = self.book.lookup(match["channel_id"]) if self.book else None
            rec = new_recording(match["channel_id"], match["title"], match["start"], match["stop"],
                                channel_name=ch.name if ch else match["channel_id"], source="retry",
                                pad_start_min=pad[0], pad_end_min=pad[1], now=now)
            rec["replaces_id"] = old["id"]
            if old.get("media_type"):
                rec["media_type"] = old["media_type"]
            for k in ("year", "desc", "icon"):
                if match.get(k) or old.get(k):
                    rec[k] = match.get(k) or old.get(k)
            self.store.add_recording(rec)
            self.store.update_recording(old["id"], retry_count=int(old.get("retry_count") or 0) + 1)
            existing_airings.add(_airing(match["channel_id"], match["start"]))
            added += 1
            log.info("movie retry: scheduled %s on %s at %s (replaces %s)",
                     rec["title"], rec["channel_name"], rec["start"], old["id"])
        self._movie_miss = key if not added else None
        return added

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


def superseded_failures(recordings: list[dict], now: int) -> list[str]:
    """Ids of failed recordings without a file whose episode was recorded completely by another recording since.
    They only told the planner that their airing was lost; that airing is over, so they are just clutter now."""
    done = [set(r.get("ep_keys") or []) for r in recordings if recording_counts(r) and r.get("ep_keys")]
    out = []
    for r in recordings:
        if r.get("status") != "failed" or r.get("file_path") or int(r.get("stop_ts") or 0) > now:
            continue
        keys = set(r.get("ep_keys") or [])
        if keys and any(same_episode(keys, d) for d in done):
            out.append(r["id"])
    return out


def retry_state(rec: dict, recordings: list[dict], threshold: int, max_tries: int) -> dict | None:
    """What happens next to this recording, for the UI:
    planned   another airing will be recorded (`start`, `channel_name`); the one with fewer interruptions stays,
    searching the recording had interruptions and waits for a repeat airing in the guide,
    exhausted all automatic attempts are used up, this recording stays,
    off       the user chose to keep it as it is.
    None when nothing happens (no interruptions, retries turned off, or not finished)."""
    def pending(match) -> dict | None:
        r = min((r for r in recordings if r.get("status") in ACTIVE and r["id"] != rec["id"] and match(r)),
                key=lambda r: r["start"], default=None)
        return {"state": "planned", "id": r["id"], "start": r["start"],
                "channel_name": r.get("channel_name") or ""} if r else None

    if rec.get("status") == "failed":       # a series episode that failed: is a later airing scheduled?
        keys = set(rec.get("ep_keys") or [])
        if not rec.get("series_id") or not keys:
            return None
        return pending(lambda r: r.get("series_id") == rec["series_id"] and same_episode(keys, set(r.get("ep_keys") or [])))
    if rec.get("status") != "completed" or rec.get("replaces_id"):
        return None
    planned = pending(lambda r: r.get("replaces_id") == rec["id"])
    if planned:
        return planned
    tries = int(rec.get("retry_count") or 0)
    if threshold <= 0 or max_tries <= 0 or recording_interruptions(rec) < threshold:
        return None
    if rec.get("series_id") and not recording_counts(rec):
        return None         # too short to count: the planner records the episode again anyway
    if rec.get("retry_disabled"):
        return {"state": "off", "tries": tries, "max": max_tries}
    if tries >= max_tries:
        return {"state": "exhausted", "tries": tries, "max": max_tries}
    return {"state": "searching", "tries": tries, "max": max_tries}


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
        if r.get("status") == "scheduled" and not r.get("replaces_id") and any(same_episode(keys, o) for o in owners):
            cancel.append(r["id"])
        else:
            owners.append(keys)
    return cancel


def keep_last(rule: dict, recordings: list[dict]) -> list[str]:
    """Ids of completed recordings beyond the rule's "keep the newest N" (0 = keep all)."""
    n = rule.get("keep") or 0
    done = sorted((r for r in recordings if r.get("status") == "completed"), key=lambda r: r["start"], reverse=True)
    return [r["id"] for r in done[n:]] if n else []
