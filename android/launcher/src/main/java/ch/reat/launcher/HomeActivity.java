package ch.reat.launcher;

import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.graphics.drawable.Drawable;
import android.net.ConnectivityManager;
import android.net.LinkAddress;
import android.net.LinkProperties;
import android.net.Network;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import android.util.Log;
import android.view.KeyEvent;
import android.view.LayoutInflater;
import android.view.View;
import android.view.ViewGroup;
import android.widget.ImageView;
import android.widget.TextView;
import android.widget.Toast;

import androidx.annotation.NonNull;
import androidx.recyclerview.widget.GridLayoutManager;
import androidx.recyclerview.widget.RecyclerView;

import java.net.Inet4Address;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Date;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * Clean, zero-ad Cyberpunk TV Home Launcher with animated Synthwave backdrop,
 * "Powered by Reat TV" badge, D-pad app grid, and Remote Shield status.
 */
public final class HomeActivity extends Activity {
    private static final String TAG = "ReatLauncher";
    private static final String PKG_REAT = "ch.reat.tv";
    private static final String PKG_PLEX = "com.plexapp.android";
    private static final String PKG_GOOGLE_LAUNCHER = "com.google.android.apps.tv.launcherx";

    private final Handler main = new Handler(Looper.getMainLooper());
    private CyberpunkBackgroundView cyberBg;
    private TextView txtClock, txtDate, txtNet, txtBlocker;
    private RecyclerView grid;
    private final AppAdapter adapter = new AppAdapter();

    private final SimpleDateFormat clockFmt = new SimpleDateFormat("HH:mm", Locale.GERMAN);
    private final SimpleDateFormat dateFmt = new SimpleDateFormat("EEEE, dd. MMM", Locale.GERMAN);

    private final Runnable clockTick = new Runnable() {
        @Override
        public void run() {
            updateHud();
            main.postDelayed(this, 10_000);
        }
    };

    private static final class AppEntry {
        final String pkg;
        final String label;
        final Drawable icon;
        final Intent launchIntent;

        AppEntry(String pkg, String label, Drawable icon, Intent launchIntent) {
            this.pkg = pkg;
            this.label = label;
            this.icon = icon;
            this.launchIntent = launchIntent;
        }
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_home);
        cyberBg = findViewById(R.id.cyber_bg);
        txtClock = findViewById(R.id.txt_clock);
        txtDate = findViewById(R.id.txt_date);
        txtNet = findViewById(R.id.txt_net);
        txtBlocker = findViewById(R.id.txt_blocker);
        grid = findViewById(R.id.app_grid);

        findViewById(R.id.btn_settings).setOnClickListener(v -> openSettings());

        grid.setLayoutManager(new GridLayoutManager(this, 5));
        grid.setItemAnimator(null);
        grid.setAdapter(adapter);
        loadApps();
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (cyberBg != null) cyberBg.setRunning(true);
        loadApps();
        updateHud();
        main.removeCallbacks(clockTick);
        main.postDelayed(clockTick, 10_000);
        grid.post(() -> {
            if (grid.getChildCount() > 0 && getCurrentFocus() == null) {
                grid.getChildAt(0).requestFocus();
            }
        });
    }

    @Override
    protected void onPause() {
        super.onPause();
        if (cyberBg != null) cyberBg.setRunning(false);
        main.removeCallbacks(clockTick);
    }

    @Override
    public void onBackPressed() {
        // Home screen does not exit on Back.
    }

    @Override
    public boolean onKeyDown(int keyCode, KeyEvent event) {
        if (keyCode == KeyEvent.KEYCODE_MENU || keyCode == KeyEvent.KEYCODE_SETTINGS) {
            openSettings();
            return true;
        }
        return super.onKeyDown(keyCode, event);
    }

    private void openSettings() {
        try {
            startActivity(new Intent(Settings.ACTION_SETTINGS));
        } catch (Exception e) {
            Log.w(TAG, "Failed to open Settings: " + e);
        }
    }

    private void updateHud() {
        Date now = new Date();
        txtClock.setText(clockFmt.format(now));
        txtDate.setText(dateFmt.format(now).toUpperCase(Locale.GERMAN));
        txtNet.setText(currentIp());
        boolean shield = RemoteBlockerService.active;
        txtBlocker.setText(shield
                ? "REMOTE SHIELD: ACTIVE (NETFLIX / YT / PRIME BLOCKED)"
                : "REMOTE SHIELD: STANDBY");
    }

    private String currentIp() {
        try {
            ConnectivityManager cm = getSystemService(ConnectivityManager.class);
            if (cm == null) return "OFFLINE";
            Network net = cm.getActiveNetwork();
            LinkProperties lp = net == null ? null : cm.getLinkProperties(net);
            if (lp != null) {
                for (LinkAddress la : lp.getLinkAddresses()) {
                    if (la.getAddress() instanceof Inet4Address && !la.getAddress().isLoopbackAddress()) {
                        return la.getAddress().getHostAddress();
                    }
                }
            }
        } catch (Exception ignored) {
        }
        return "NO NETWORK";
    }

    private void loadApps() {
        PackageManager pm = getPackageManager();
        Map<String, AppEntry> found = new LinkedHashMap<>();

        // 1. Leanback TV apps first (preferred banners & TV launch intents)
        Intent leanback = new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LEANBACK_LAUNCHER);
        for (ResolveInfo ri : pm.queryIntentActivities(leanback, 0)) {
            addApp(pm, ri, found, true);
        }

        // 2. Fallback standard launcher apps if not already present (e.g. sideloaded apps)
        Intent standard = new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER);
        for (ResolveInfo ri : pm.queryIntentActivities(standard, 0)) {
            addApp(pm, ri, found, false);
        }

        List<AppEntry> list = new ArrayList<>(found.values());
        Collections.sort(list, (a, b) -> {
            int ra = priority(a.pkg), rb = priority(b.pkg);
            if (ra != rb) return Integer.compare(ra, rb);
            return a.label.compareToIgnoreCase(b.label);
        });
        adapter.setItems(list);
    }

    private void addApp(PackageManager pm, ResolveInfo ri, Map<String, AppEntry> out, boolean isLeanback) {
        if (ri.activityInfo == null) return;
        String pkg = ri.activityInfo.packageName;
        if (pkg == null || pkg.equals(getPackageName()) || pkg.equals(PKG_GOOGLE_LAUNCHER) || out.containsKey(pkg)) {
            return;
        }
        Intent launch = isLeanback ? pm.getLeanbackLaunchIntentForPackage(pkg) : pm.getLaunchIntentForPackage(pkg);
        if (launch == null) launch = pm.getLaunchIntentForPackage(pkg);
        if (launch == null) return;
        CharSequence lbl = ri.loadLabel(pm);
        String label = lbl == null ? pkg : lbl.toString().trim();
        Drawable icon = null;
        try {
            icon = ri.activityInfo.loadBanner(pm);
            if (icon == null) icon = ri.activityInfo.applicationInfo.loadBanner(pm);
            if (icon == null) icon = ri.loadIcon(pm);
        } catch (Exception ignored) {
        }
        out.put(pkg, new AppEntry(pkg, label, icon, launch));
    }

    private static int priority(String pkg) {
        if (PKG_REAT.equals(pkg)) return 0;
        if (PKG_PLEX.equals(pkg)) return 1;
        if (pkg.contains("youtube")) return 2;
        return 10;
    }

    private final class AppAdapter extends RecyclerView.Adapter<AppAdapter.VH> {
        private List<AppEntry> items = Collections.emptyList();

        void setItems(List<AppEntry> list) {
            this.items = list;
            notifyDataSetChanged();
        }

        @NonNull
        @Override
        public VH onCreateViewHolder(@NonNull ViewGroup parent, int viewType) {
            View v = LayoutInflater.from(parent.getContext()).inflate(R.layout.item_app, parent, false);
            return new VH(v);
        }

        @Override
        public void onBindViewHolder(@NonNull VH h, int pos) {
            AppEntry app = items.get(pos);
            h.label.setText(app.label);
            h.icon.setImageDrawable(app.icon);
            h.itemView.setOnClickListener(v -> {
                try {
                    RemoteBlockerService.allowLaunch(app.pkg);
                    app.launchIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                    startActivity(app.launchIntent);
                } catch (Exception e) {
                    Log.w(TAG, "Launch failed for " + app.pkg + ": " + e);
                    Toast.makeText(HomeActivity.this, "Start fehlgeschlagen: " + app.label, Toast.LENGTH_SHORT).show();
                }
            });
            h.itemView.setOnFocusChangeListener((v, hasFocus) -> {
                float scale = hasFocus ? 1.07f : 1.0f;
                v.animate().scaleX(scale).scaleY(scale).setDuration(130).start();
                v.setElevation(hasFocus ? 16f : 2f);
            });
        }

        @Override
        public int getItemCount() {
            return items.size();
        }

        final class VH extends RecyclerView.ViewHolder {
            final ImageView icon;
            final TextView label;

            VH(View v) {
                super(v);
                icon = v.findViewById(R.id.app_icon);
                label = v.findViewById(R.id.app_label);
            }
        }
    }
}
