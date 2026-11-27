package ch.reat.tv;

import android.content.Context;
import android.content.SharedPreferences;

import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/** In-memory state shared by the list and the player, plus the saved server address. */
public final class Repo {
    private Repo() {}

    public static volatile String base;                       // e.g. http://192.168.137.1:8200
    public static List<Api.Channel> all = new ArrayList<>();
    public static List<Api.Channel> favorites = new ArrayList<>();
    public static Map<String, Api.NowNext> now = new HashMap<>();

    /** The list the player zaps through (the tab that was open). */
    public static List<Api.Channel> zapList = new ArrayList<>();

    public static void setChannels(List<Api.Channel> list) {
        all = list;
        List<Api.Channel> favs = new ArrayList<>();
        for (Api.Channel c : list) if (c.favorite && c.favPos >= 0) favs.add(c);
        Collections.sort(favs, (a, b) -> Integer.compare(a.favPos, b.favPos));
        favorites = favs;
    }

    public static Api.Channel byId(String id) {
        for (Api.Channel c : all) if (c.id.equals(id)) return c;
        return null;
    }

    // ---- preferences
    private static SharedPreferences prefs(Context ctx) {
        return ctx.getSharedPreferences("reattv", Context.MODE_PRIVATE);
    }

    public static String savedBase(Context ctx) {
        return prefs(ctx).getString("base", null);
    }

    public static void saveBase(Context ctx, String b) {
        prefs(ctx).edit().putString("base", b).apply();
    }

    public static String savedTab(Context ctx) {
        return prefs(ctx).getString("tab", "fav");
    }

    public static void saveTab(Context ctx, String tab) {
        prefs(ctx).edit().putString("tab", tab).apply();
    }

    public static String lastChannel(Context ctx) {
        return prefs(ctx).getString("last", null);
    }

    public static void saveLastChannel(Context ctx, String id) {
        prefs(ctx).edit().putString("last", id).apply();
    }

    /** Where a recording was left (ms), to continue there. */
    /** Size of the PC screen on the TV in percent: below 100 keeps the edges out of the TV's overscan. */
    public static int screenScale(Context ctx) {
        return prefs(ctx).getInt("screen_scale", 95);
    }

    public static void saveScreenScale(Context ctx, int percent) {
        prefs(ctx).edit().putInt("screen_scale", percent).apply();
    }

    public static long resume(Context ctx, String recId) {
        return prefs(ctx).getLong("vod_" + recId, 0);
    }

    public static void saveResume(Context ctx, String recId, long ms) {
        if (ms <= 0) prefs(ctx).edit().remove("vod_" + recId).apply();
        else prefs(ctx).edit().putLong("vod_" + recId, ms).apply();
    }
}
