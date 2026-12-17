package ch.reat.tv;

import android.net.Uri;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.Iterator;
import java.util.List;
import java.util.Map;

/** HTTP calls to the Reat TV server (the same endpoints the web UI uses). */
public final class Api {
    public static final String USER_AGENT = "ReatTV-Android/1.0";
    /** Who is asking (upscale.TARGETS): this app runs on the TV box, so it gets the box's quality and format. */
    public static final String TARGET = "box";

    private Api() {}

    public static String get(String url, int connectMs, int readMs) throws IOException {
        // Fast discovery probes (connectMs <= 1500) must fail quickly without retries.
        int maxAttempts = connectMs <= 1500 ? 1 : 3;
        IOException lastErr = null;
        for (int attempt = 1; attempt <= maxAttempts; attempt++) {
            try {
                return getOnce(url, connectMs, readMs);
            } catch (IOException e) {
                lastErr = e;
                String msg = e.getMessage();
                boolean retryableHttp = msg == null || !msg.startsWith("HTTP ")
                        || msg.startsWith("HTTP 502") || msg.startsWith("HTTP 503") || msg.startsWith("HTTP 504");
                if (attempt >= maxAttempts || !retryableHttp) throw e;
                try {
                    Thread.sleep(attempt == 1 ? 400L : 1000L);
                } catch (InterruptedException ie) {
                    Thread.currentThread().interrupt();
                    throw e;
                }
            }
        }
        throw lastErr;
    }

    private static String getOnce(String url, int connectMs, int readMs) throws IOException {
        HttpURLConnection con = (HttpURLConnection) new URL(url).openConnection();
        con.setConnectTimeout(connectMs);
        con.setReadTimeout(readMs);
        con.setRequestProperty("User-Agent", USER_AGENT);
        con.setRequestProperty("Accept", "application/json");
        try {
            int code = con.getResponseCode();
            InputStream in = code >= 400 ? con.getErrorStream() : con.getInputStream();
            String body = in == null ? "" : new String(readAll(in), StandardCharsets.UTF_8);
            if (code >= 400) {
                throw new IOException("HTTP " + code + (body.isEmpty() ? "" : ": " + shorten(body)));
            }
            return body;
        } finally {
            con.disconnect();
        }
    }

    static byte[] readAll(InputStream in) throws IOException {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buf = new byte[16384];
        int n;
        while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
        in.close();
        return out.toByteArray();
    }

    private static String shorten(String s) {
        s = s.replaceAll("\\s+", " ");
        return s.length() > 160 ? s.substring(0, 160) + "…" : s;
    }

    /** GET /discover.json and check it is Reat TV (a real HDHomeRun answers the same path). */
    public static boolean isReatTv(String base, int connectMs, int readMs) {
        try {
            JSONObject o = new JSONObject(get(base + "/discover.json", connectMs, readMs));
            return "Reat TV".equals(o.optString("FriendlyName")) && "reattv".equals(o.optString("DeviceAuth"));
        } catch (IOException | JSONException e) {
            return false;
        }
    }

    /** GET /api/channels */
    public static List<Channel> channels(String base) throws IOException, JSONException {
        JSONArray arr = new JSONArray(get(base + "/api/channels", 5000, 15000));
        List<Channel> out = new ArrayList<>();
        for (int i = 0; i < arr.length(); i++) out.add(Channel.from(arr.getJSONObject(i)));
        return out;
    }

    /** GET /api/epg/now: {channel id: {now: {title,start,stop}, next: {title,start}}} */
    public static Map<String, NowNext> epgNow(String base) throws IOException, JSONException {
        JSONObject o = new JSONObject(get(base + "/api/epg/now", 5000, 15000));
        Map<String, NowNext> out = new HashMap<>();
        for (Iterator<String> it = o.keys(); it.hasNext(); ) {
            String id = it.next();
            JSONObject e = o.optJSONObject(id);
            if (e != null) out.put(id, NowNext.from(e));
        }
        return out;
    }

    /** GET /api/epg/channel/{cid}?hours=N */
    public static List<Programme> programmes(String base, String cid, int hours) throws IOException, JSONException {
        JSONObject o = new JSONObject(get(base + "/api/epg/channel/" + Uri.encode(cid) + "?hours=" + hours, 5000, 15000));
        JSONArray arr = o.optJSONArray("programmes");
        List<Programme> out = new ArrayList<>();
        if (arr != null) for (int i = 0; i < arr.length(); i++) out.add(Programme.from(arr.getJSONObject(i)));
        return out;
    }

    /** GET /api/epg/guide?ids=..&from=..&to=.. (at most 60 ids and 24 h per call): {channel id: [{start, stop, title}]} */
    public static Map<String, List<Programme>> guide(String base, List<String> ids, long from, long to)
            throws IOException, JSONException {
        String url = base + "/api/epg/guide?ids=" + Uri.encode(android.text.TextUtils.join(",", ids))
                + "&from=" + from + "&to=" + to;
        JSONObject o = new JSONObject(get(url, 5000, 20000));
        Map<String, List<Programme>> out = new HashMap<>();
        for (Iterator<String> it = o.keys(); it.hasNext(); ) {
            String id = it.next();
            JSONArray arr = o.optJSONArray(id);
            List<Programme> list = new ArrayList<>();
            if (arr != null) for (int i = 0; i < arr.length(); i++) list.add(Programme.from(arr.getJSONObject(i)));
            out.put(id, list);
        }
        return out;
    }

    /** One programme with description and category: GET /api/epg/channel/{cid}?from=start-1&to=stop+1 */
    public static Programme programmeDetail(String base, String cid, Programme p) throws IOException, JSONException {
        JSONObject o = new JSONObject(get(base + "/api/epg/channel/" + Uri.encode(cid) + "?from=" + (p.start - 1)
                + "&to=" + (p.stop + 1), 5000, 15000));
        JSONArray arr = o.optJSONArray("programmes");
        if (arr != null) for (int i = 0; i < arr.length(); i++) {
            Programme x = Programme.from(arr.getJSONObject(i));
            if (x.start == p.start && x.stop == p.stop) return x;
        }
        return p;
    }

    /** GET /api/dvr/recordings/{id} */
    public static Recording recording(String base, String id) throws IOException, JSONException {
        return Recording.from(new JSONObject(get(base + "/api/dvr/recordings/" + Uri.encode(id), 5000, 10000)));
    }

    /** GET /api/dvr/recordings/{id}/next */
    public static Recording nextRecording(String base, String id) throws IOException, JSONException {
        JSONObject o = new JSONObject(get(base + "/api/dvr/recordings/" + Uri.encode(id) + "/next", 5000, 10000));
        JSONObject n = o.optJSONObject("next");
        return n != null ? Recording.from(n) : null;
    }

    /** GET /api/dvr/recordings */
    public static List<Recording> recordings(String base) throws IOException, JSONException {
        JSONArray arr = new JSONArray(get(base + "/api/dvr/recordings", 5000, 15000));
        List<Recording> out = new ArrayList<>();
        for (int i = 0; i < arr.length(); i++) out.add(Recording.from(arr.getJSONObject(i)));
        return out;
    }

    /** GET /api/dvr/shows */
    public static List<Show> shows(String base) throws IOException, JSONException {
        JSONArray arr = new JSONArray(get(base + "/api/dvr/shows", 5000, 15000));
        List<Show> out = new ArrayList<>();
        for (int i = 0; i < arr.length(); i++) out.add(Show.from(arr.getJSONObject(i)));
        return out;
    }

    /** PATCH /api/dvr/recordings/{id} to update media_type ("show", "movie", "unclassified"). */
    public static Recording patchRecordingMediaType(String base, String id, String mediaType) throws IOException, JSONException {
        JSONObject body = new JSONObject();
        body.put("media_type", mediaType);
        HttpURLConnection con = (HttpURLConnection) new URL(base + "/api/dvr/recordings/" + Uri.encode(id)).openConnection();
        con.setConnectTimeout(5000);
        con.setReadTimeout(15000);
        con.setRequestMethod("PATCH");
        con.setDoOutput(true);
        con.setRequestProperty("User-Agent", USER_AGENT);
        con.setRequestProperty("Content-Type", "application/json");
        try {
            try (java.io.OutputStream out = con.getOutputStream()) {
                out.write(body.toString().getBytes(StandardCharsets.UTF_8));
            }
            int code = con.getResponseCode();
            InputStream in = code < 400 ? con.getInputStream() : con.getErrorStream();
            String text = in == null ? "" : new String(readAll(in), StandardCharsets.UTF_8);
            if (code >= 400) throw new IOException("HTTP " + code + " " + shorten(text));
            return Recording.from(new JSONObject(text));
        } finally {
            con.disconnect();
        }
    }

    public static String artworkUrl(String base, String key) {
        return key == null || key.isEmpty() ? "" : base + "/api/dvr/artwork/" + Uri.encode(key);
    }

    /** POST /api/dvr/series: record every episode of this series on this channel. -> episodes scheduled now. */
    public static int scheduleSeries(String base, String cid, String title) throws IOException, JSONException {
        JSONObject body = new JSONObject();
        body.put("channel_id", cid);
        body.put("title", title);
        return new JSONObject(post(base + "/api/dvr/series", body)).optInt("scheduled", 0);
    }

    private static String post(String url, JSONObject body) throws IOException {
        HttpURLConnection con = (HttpURLConnection) new URL(url).openConnection();
        con.setConnectTimeout(5000);
        con.setReadTimeout(30000);
        con.setRequestMethod("POST");
        con.setDoOutput(true);
        con.setRequestProperty("User-Agent", USER_AGENT);
        con.setRequestProperty("Content-Type", "application/json");
        try {
            try (java.io.OutputStream out = con.getOutputStream()) {
                out.write(body.toString().getBytes(java.nio.charset.StandardCharsets.UTF_8));
            }
            int code = con.getResponseCode();
            java.io.InputStream in = code < 400 ? con.getInputStream() : con.getErrorStream();
            String text = in == null ? "" : new String(readAll(in), java.nio.charset.StandardCharsets.UTF_8);
            if (code >= 400) throw new IOException("HTTP " + code + " " + text);
            return text;
        } finally {
            con.disconnect();
        }
    }

    /** POST /api/dvr/recordings: schedule a programme (the server adds its padding). */
    public static void scheduleRecording(String base, String cid, Programme p) throws IOException, JSONException {
        JSONObject body = new JSONObject();
        body.put("channel_id", cid);
        body.put("title", p.title);
        body.put("start", p.start);
        body.put("stop", p.stop);
        body.put("source", "epg");
        HttpURLConnection con = (HttpURLConnection) new URL(base + "/api/dvr/recordings").openConnection();
        con.setConnectTimeout(5000);
        con.setReadTimeout(15000);
        con.setRequestMethod("POST");
        con.setDoOutput(true);
        con.setRequestProperty("User-Agent", USER_AGENT);
        con.setRequestProperty("Content-Type", "application/json");
        try {
            con.getOutputStream().write(body.toString().getBytes(StandardCharsets.UTF_8));
            int code = con.getResponseCode();
            if (code >= 400) {
                InputStream in = con.getErrorStream();
                String msg = in == null ? "" : new String(readAll(in), StandardCharsets.UTF_8);
                throw new IOException("HTTP " + code + (msg.isEmpty() ? "" : ": " + shorten(msg)));
            }
        } finally {
            con.disconnect();
        }
    }

    /** A finished recording as MP4 (seekable, range requests): GET /recordings/{id}.mp4 */
    public static String recordingUrl(String base, String id) {
        return base + "/recordings/" + Uri.encode(id) + ".mp4";
    }

    /** HLS event playlist of a recording that is still running (from its start up to now). */
    public static String recordingLiveUrl(String base, String id) {
        return base + "/recordings/" + Uri.encode(id) + "/live.m3u8";
    }

    /** The stream: GET /stream/{cid}.m3u8?t=box */
    public static String streamUrl(String base, String cid) {
        return base + "/stream/" + Uri.encode(cid) + ".m3u8?t=" + TARGET;
    }

    // ---- models

    public static final class NowNext {
        public Programme now, next;

        static NowNext from(JSONObject o) {
            NowNext n = new NowNext();
            JSONObject a = o.optJSONObject("now"), b = o.optJSONObject("next");
            if (a != null) n.now = Programme.from(a);
            if (b != null) n.next = Programme.from(b);
            return n;
        }
    }

    public static final class Programme {
        public String title = "", desc = "", category = "", subTitle = "";
        public int season = -1, episode = -1;
        public long start, stop;   // unix seconds; stop 0 = unknown

        /** "S07E05" (or "E12", "S03"), "" when the guide gives no number. */
        public String epLabel() {
            String s = (season >= 0 ? String.format(java.util.Locale.ROOT, "S%02d", season) : "")
                    + (episode >= 0 ? String.format(java.util.Locale.ROOT, "E%02d", episode) : "");
            return s;
        }

        static Programme from(JSONObject o) {
            Programme p = new Programme();
            p.subTitle = o.isNull("sub_title") ? "" : o.optString("sub_title", "");
            p.season = o.isNull("season") ? -1 : o.optInt("season", -1);
            p.episode = o.isNull("episode") ? -1 : o.optInt("episode", -1);
            p.title = o.optString("title", "");
            p.desc = o.optString("desc", "").replace("\\n", "\n");
            p.category = o.optString("category", "");
            p.start = o.optLong("start", 0);
            p.stop = o.optLong("stop", 0);
            return p;
        }

        /** 0..1000 of the elapsed part, -1 if not running. */
        public int progress(long nowSec) {
            if (stop <= start || nowSec < start || nowSec > stop) return -1;
            return (int) ((nowSec - start) * 1000 / (stop - start));
        }
    }

    public static final class Channel {
        public String id, name, logo, group, country, offlineMsg;
        public boolean favorite, offline, kept;
        public int favPos = -1;
        public String res;

        static Channel from(JSONObject o) {
            Channel c = new Channel();
            c.id = o.optString("id");
            c.name = o.optString("name");
            c.logo = o.isNull("logo") ? "" : o.optString("logo", "");
            c.group = o.optString("group", "");
            c.country = o.optString("country", "");
            c.favorite = o.optBoolean("favorite");
            c.favPos = o.isNull("fav_pos") ? -1 : o.optInt("fav_pos", -1);
            c.offline = o.optBoolean("offline");
            c.offlineMsg = o.optString("offline_msg", "");
            c.kept = o.optBoolean("kept");
            JSONObject info = o.optJSONObject("info");
            if (info != null) c.res = info.optString("res", null);
            return c;
        }
    }

    public static final class AdBreak {
        public long startMs, endMs;
    }

    public static final class Show {
        public String key = "", title = "", overview = "", year = "", posterKey = "";
        public int total, completed, scheduled, recording;

        static Show from(JSONObject o) {
            Show s = new Show();
            s.key = o.optString("key", "");
            s.title = o.optString("title", "");
            s.overview = o.isNull("overview") ? "" : o.optString("overview", "");
            s.year = o.isNull("year") ? "" : o.optString("year", "");
            s.posterKey = o.isNull("poster_key") ? "" : o.optString("poster_key", "");
            s.total = o.optInt("total", 0);
            s.completed = o.optInt("completed", 0);
            s.scheduled = o.optInt("scheduled", 0);
            s.recording = o.optInt("recording", 0);
            return s;
        }
    }

    public static final class Recording {
        public String id, channelId, channelName, title, status, error;
        public long start, stop;
        // series recordings (app/series.py on the server); seriesId empty for single recordings
        public String seriesId = "", seriesTitle = "", subTitle = "", epLabel = "", desc = "", icon = "";
        public String mediaType = "unclassified", posterKey = "", year = "";
        public int season = -1, episode = -1;      // -1 = unknown
        public List<AdBreak> ads = new ArrayList<>();

        public boolean playable() {
            return "completed".equals(status) || live();
        }

        /** Still recording: watchable from the start through its HLS event playlist. */
        public boolean live() {
            return "recording".equals(status) || "remuxing".equals(status);
        }

        static Recording from(JSONObject o) {
            Recording r = new Recording();
            r.id = o.optString("id");
            r.channelId = o.optString("channel_id");
            r.channelName = o.optString("channel_name", "");
            r.title = o.optString("title", "");
            r.status = o.optString("status", "");
            r.error = o.isNull("error") ? "" : o.optString("error", "");
            r.start = o.optLong("start", 0);
            r.stop = o.optLong("stop", 0);
            r.seriesId = o.isNull("series_id") ? "" : o.optString("series_id", "");
            r.seriesTitle = o.optString("series_title", r.title);
            r.subTitle = o.isNull("sub_title") ? "" : o.optString("sub_title", "");
            r.epLabel = o.isNull("ep_label") ? "" : o.optString("ep_label", "");
            r.desc = o.isNull("desc") ? "" : o.optString("desc", "");
            r.icon = o.isNull("icon") ? "" : o.optString("icon", "");
            r.season = o.isNull("season") ? -1 : o.optInt("season", -1);
            r.episode = o.isNull("episode") ? -1 : o.optInt("episode", -1);
            r.mediaType = o.isNull("media_type") ? "" : o.optString("media_type", "");
            if (r.mediaType.isEmpty()) r.mediaType = (!r.seriesId.isEmpty() || r.season >= 0 || r.episode >= 0) ? "show" : "unclassified";
            r.posterKey = o.isNull("poster_key") ? "" : o.optString("poster_key", "");
            r.year = o.isNull("year") ? "" : o.optString("year", "");
            JSONArray adsArr = o.optJSONArray("ads");
            if (adsArr != null) {
                for (int i = 0; i < adsArr.length(); i++) {
                    JSONObject a = adsArr.optJSONObject(i);
                    if (a == null) continue;
                    AdBreak b = new AdBreak();
                    b.startMs = Math.round(a.optDouble("start", 0) * 1000.0);
                    b.endMs = Math.round(a.optDouble("end", 0) * 1000.0);
                    if (b.endMs > b.startMs) r.ads.add(b);
                }
            }
            return r;
        }
    }
}
