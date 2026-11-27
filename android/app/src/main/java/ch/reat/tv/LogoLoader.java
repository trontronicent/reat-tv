package ch.reat.tv;

import android.content.Context;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.net.Uri;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.util.Log;
import android.util.LruCache;
import android.widget.ImageView;

import java.io.File;
import java.io.FileOutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Channel logos straight from their URLs (like the web UI's <img>), with a memory cache and a disk cache, so every
 * logo is downloaded once and not on every start (Wikimedia rate-limits repeated downloads with HTTP 429).
 * Wikimedia SVGs are read as the PNG thumbnail Wikimedia renders (same rule as the server's logos.source_url).
 */
public final class LogoLoader {
    private static final String TAG = "ReatTV";
    private static final int WIKI_THUMB_WIDTH = 250;          // Wikimedia serves thumbnails only at fixed widths
    private static final long RETRY_MS = 10 * 60_000;         // a failed logo is tried again after this long
    private static final LruCache<String, Bitmap> CACHE = new LruCache<String, Bitmap>(24 * 1024 * 1024) {
        @Override
        protected int sizeOf(String key, Bitmap value) {
            return value.getByteCount();
        }
    };
    private static final Map<String, Long> FAILED = new HashMap<>();
    private static final java.util.Set<String> LOADING = new java.util.HashSet<>();   // guarded by FAILED
    private static final ExecutorService POOL = Executors.newFixedThreadPool(3);
    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static File dir;

    private LogoLoader() {}

    public static void init(Context ctx) {
        if (dir == null) {
            dir = new File(ctx.getCacheDir(), "logos");
            //noinspection ResultOfMethodCallIgnored
            dir.mkdirs();
        }
    }

    /** Wikimedia SVG -> its PNG thumbnail (…/thumb/a/ab/Name.svg/250px-Name.svg.png). */
    static String sourceUrl(String url) {
        Uri u = Uri.parse(url);
        String host = u.getHost() == null ? "" : u.getHost();
        String path = u.getPath() == null ? "" : u.getPath();
        if (host.endsWith("wikimedia.org") && path.toLowerCase().endsWith(".svg") && !path.contains("/thumb/")) {
            List<String> parts = u.getPathSegments();         // wikipedia, commons, a, ab, Name.svg
            int n = parts.size();
            if (n >= 4) {
                StringBuilder b = new StringBuilder();
                for (int i = 0; i < n - 3; i++) b.append('/').append(parts.get(i));
                b.append("/thumb");
                for (int i = n - 3; i < n; i++) b.append('/').append(parts.get(i));
                b.append('/').append(WIKI_THUMB_WIDTH).append("px-").append(parts.get(n - 1)).append(".png");
                return u.getScheme() + "://" + host + b;
            }
        }
        return url;
    }

    public static void load(ImageView view, String url) {
        view.setTag(R.id.logo, url);
        if (url == null || url.isEmpty()) {
            view.setImageDrawable(null);
            return;
        }
        Bitmap hit = CACHE.get(url);
        if (hit != null) {
            view.setImageBitmap(hit);
            return;
        }
        view.setImageDrawable(null);
        synchronized (FAILED) {
            Long t = FAILED.get(url);
            if (t != null && SystemClock.elapsedRealtime() - t < RETRY_MS) return;
        }
        POOL.execute(() -> {
            Bitmap bmp = fromDisk(url);
            if (bmp == null) bmp = fetch(url);
            if (bmp == null) {
                synchronized (FAILED) { FAILED.put(url, SystemClock.elapsedRealtime()); }
                return;
            }
            CACHE.put(url, bmp);
            Bitmap fb = bmp;
            MAIN.post(() -> {
                if (url.equals(view.getTag(R.id.logo))) view.setImageBitmap(fb);
            });
        });
    }

    /**
     * For views that draw logos themselves (the guide grid): the bitmap if it is cached, else null, and starts
     * loading it; `whenLoaded` runs on the main thread once it arrives.
     */
    public static Bitmap peek(String url, Runnable whenLoaded) {
        if (url == null || url.isEmpty()) return null;
        Bitmap hit = CACHE.get(url);
        if (hit != null) return hit;
        synchronized (FAILED) {
            Long t = FAILED.get(url);
            if (t != null && SystemClock.elapsedRealtime() - t < RETRY_MS) return null;
            if (LOADING.contains(url)) return null;
            LOADING.add(url);
        }
        POOL.execute(() -> {
            Bitmap bmp = fromDisk(url);
            if (bmp == null) bmp = fetch(url);
            synchronized (FAILED) {
                LOADING.remove(url);
                if (bmp == null) FAILED.put(url, SystemClock.elapsedRealtime());
            }
            if (bmp == null) return;
            CACHE.put(url, bmp);
            MAIN.post(whenLoaded);
        });
        return null;
    }

    private static File file(String url) {
        if (dir == null) return null;
        try {
            byte[] h = MessageDigest.getInstance("SHA-1").digest(url.getBytes(StandardCharsets.UTF_8));
            StringBuilder s = new StringBuilder();
            for (int i = 0; i < 10; i++) s.append(String.format("%02x", h[i]));
            return new File(dir, s + ".img");
        } catch (Exception e) {
            return null;
        }
    }

    private static Bitmap fromDisk(String url) {
        File f = file(url);
        if (f == null || !f.isFile()) return null;
        return decode(readFile(f));
    }

    private static byte[] readFile(File f) {
        try {
            return Api.readAll(new java.io.FileInputStream(f));
        } catch (Exception e) {
            return null;
        }
    }

    private static Bitmap fetch(String url) {
        String src = sourceUrl(url);
        try {
            HttpURLConnection con = (HttpURLConnection) new URL(src).openConnection();
            con.setConnectTimeout(5000);
            con.setReadTimeout(10000);
            con.setInstanceFollowRedirects(true);
            con.setRequestProperty("User-Agent", Api.USER_AGENT + " (Android TV)");
            try {
                int code = con.getResponseCode();
                if (code >= 400) {
                    Log.w(TAG, "logo HTTP " + code + " " + src);
                    return null;
                }
                byte[] data = Api.readAll(con.getInputStream());
                Bitmap bmp = decode(data);
                if (bmp == null) {
                    Log.w(TAG, "logo not decodable " + src);
                    return null;
                }
                File f = file(url);
                if (f != null) {
                    try (FileOutputStream out = new FileOutputStream(f)) {
                        out.write(data);
                    } catch (Exception ignored) { }
                }
                return bmp;
            } finally {
                con.disconnect();
            }
        } catch (Exception e) {
            Log.w(TAG, "logo failed " + src + ": " + e);
            return null;
        }
    }

    private static Bitmap decode(byte[] data) {
        if (data == null || data.length == 0) return null;
        BitmapFactory.Options o = new BitmapFactory.Options();
        o.inJustDecodeBounds = true;
        BitmapFactory.decodeByteArray(data, 0, data.length, o);
        if (o.outWidth <= 0) return null;
        int sample = 1;
        while (o.outWidth / (sample * 2) >= 256 && o.outHeight / (sample * 2) >= 96) sample *= 2;
        BitmapFactory.Options d = new BitmapFactory.Options();
        d.inSampleSize = sample;
        return BitmapFactory.decodeByteArray(data, 0, data.length, d);
    }
}
