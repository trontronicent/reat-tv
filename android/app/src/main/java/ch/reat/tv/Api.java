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
        public String title = "", desc = "";
        public long start, stop;   // unix seconds; stop 0 = unknown

        static Programme from(JSONObject o) {
            Programme p = new Programme();
            p.title = o.optString("title", "");
            p.desc = o.optString("desc", "").replace("\\n", "\n");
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
}
