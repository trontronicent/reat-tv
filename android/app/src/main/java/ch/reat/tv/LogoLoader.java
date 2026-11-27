package ch.reat.tv;

import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.os.Handler;
import android.os.Looper;
import android.util.LruCache;
import android.widget.ImageView;

import java.net.HttpURLConnection;
import java.net.URL;
import java.util.HashSet;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Small logo cache: channel logos come straight from their URLs (like the web UI's <img>). */
public final class LogoLoader {
    private static final LruCache<String, Bitmap> CACHE = new LruCache<String, Bitmap>(24 * 1024 * 1024) {
        @Override
        protected int sizeOf(String key, Bitmap value) {
            return value.getByteCount();
        }
    };
    private static final Set<String> FAILED = new HashSet<>();
    private static final ExecutorService POOL = Executors.newFixedThreadPool(4);
    private static final Handler MAIN = new Handler(Looper.getMainLooper());

    private LogoLoader() {}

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
            if (FAILED.contains(url)) return;
        }
        POOL.execute(() -> {
            Bitmap bmp = fetch(url);
            if (bmp == null) {
                synchronized (FAILED) { FAILED.add(url); }
                return;
            }
            CACHE.put(url, bmp);
            MAIN.post(() -> {
                if (url.equals(view.getTag(R.id.logo))) view.setImageBitmap(bmp);
            });
        });
    }

    private static Bitmap fetch(String url) {
        try {
            HttpURLConnection con = (HttpURLConnection) new URL(url).openConnection();
            con.setConnectTimeout(5000);
            con.setReadTimeout(10000);
            con.setInstanceFollowRedirects(true);
            con.setRequestProperty("User-Agent", Api.USER_AGENT + " (Android TV)");
            try {
                if (con.getResponseCode() >= 400) return null;
                byte[] data = Api.readAll(con.getInputStream());
                BitmapFactory.Options o = new BitmapFactory.Options();
                o.inJustDecodeBounds = true;
                BitmapFactory.decodeByteArray(data, 0, data.length, o);
                int sample = 1;
                while (o.outWidth / (sample * 2) >= 256 && o.outHeight / (sample * 2) >= 96) sample *= 2;
                BitmapFactory.Options d = new BitmapFactory.Options();
                d.inSampleSize = sample;
                return BitmapFactory.decodeByteArray(data, 0, data.length, d);
            } finally {
                con.disconnect();
            }
        } catch (Exception e) {
            return null;
        }
    }
}
