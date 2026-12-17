package ch.reat.tv;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Context;
import android.content.Intent;
import android.content.res.Configuration;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;
import android.view.KeyEvent;
import android.view.LayoutInflater;
import android.view.View;
import android.widget.EditText;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;

import androidx.recyclerview.widget.LinearLayoutManager;
import androidx.recyclerview.widget.RecyclerView;

import java.util.List;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Channel list (favorites / all channels) with now & next, and the guide of the focused channel on the side. */
public class MainActivity extends Activity implements ChannelAdapter.Listener {
    private static final String TAG = "ReatTV";
    private static final long EPG_REFRESH_MS = 60_000;

    private final ExecutorService io = Executors.newSingleThreadExecutor();
    private final ExecutorService epgIo = Executors.newSingleThreadExecutor();
    private final Handler main = new Handler(Looper.getMainLooper());

    private TextView status, message, clock, tabFav, tabAll, tabGuide, tabRec, btnSettings;
    private TextView detailName, detailNow, detailDesc;
    private ImageView detailLogo;
    private LinearLayout detail, epgRows, content, header;
    private View tabScroll;
    private RecyclerView list;
    private ChannelAdapter adapter;
    private String tab = "fav";
    private String focusedId;
    private int epgToken;
    private Runnable pendingGuide;
    private boolean loaded;
    /** Server not answering (restart, Wi-Fi): search / load again for Reconnect.WINDOW_MS before giving up. */
    private final Reconnect reconnect = new Reconnect();
    private final Runnable retryDiscover = this::discover;
    private final Runnable retryLoad = this::load;
    private NetGuard netGuard;

    private final Runnable tick = new Runnable() {
        @Override
        public void run() {
            clock.setText(Fmt.clock());
            main.postDelayed(this, 15_000);
        }
    };
    private final Runnable epgRefresh = new Runnable() {
        @Override
        public void run() {
            if (Repo.base != null) refreshNow();
            main.postDelayed(this, EPG_REFRESH_MS);
        }
    };

    @Override
    protected void attachBaseContext(Context newBase) {
        super.attachBaseContext(Repo.wrapLocale(newBase));
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_main);
        LogoLoader.init(this);
        status = findViewById(R.id.status);
        message = findViewById(R.id.message);
        clock = findViewById(R.id.clock);
        tabFav = findViewById(R.id.tab_fav);
        tabAll = findViewById(R.id.tab_all);
        tabGuide = findViewById(R.id.tab_guide);
        tabRec = findViewById(R.id.tab_rec);
        findViewById(R.id.tab_screen).setOnClickListener(v -> {
            if (Repo.base != null) startActivity(new Intent(this, ScreenActivity.class));
        });
        btnSettings = findViewById(R.id.btn_settings);
        content = findViewById(R.id.content);
        header = findViewById(R.id.header);
        tabScroll = findViewById(R.id.tab_scroll);
        detail = findViewById(R.id.detail);
        detailName = findViewById(R.id.detail_name);
        detailNow = findViewById(R.id.detail_now);
        detailDesc = findViewById(R.id.detail_desc);
        detailLogo = findViewById(R.id.detail_logo);
        epgRows = findViewById(R.id.epg_rows);
        list = findViewById(R.id.list);

        list.setLayoutManager(new LinearLayoutManager(this));
        list.setItemAnimator(null);
        adapter = new ChannelAdapter(this);
        list.setAdapter(adapter);

        tab = Repo.savedTab(this);
        tabFav.setOnClickListener(v -> selectTab("fav", true));
        tabAll.setOnClickListener(v -> selectTab("all", true));
        tabGuide.setOnClickListener(v -> openGuide());
        tabRec.setOnClickListener(v -> {
            if (loaded) startActivity(new Intent(this, RecordingsActivity.class));
        });
        btnSettings.setOnClickListener(v -> showSettingsDialog());
        applyOrientation();
        updateTabs();
        content.setVisibility(View.INVISIBLE);
        discover();
    }

    @Override
    public void onConfigurationChanged(Configuration newConfig) {
        super.onConfigurationChanged(newConfig);
        applyOrientation();
    }

    /** Landscape (TV): list left, guide right. Portrait (phone): guide below the list. */
    private void applyOrientation() {
        boolean land = getResources().getConfiguration().orientation != Configuration.ORIENTATION_PORTRAIT;
        content.setOrientation(land ? LinearLayout.HORIZONTAL : LinearLayout.VERTICAL);
        clock.setVisibility(land ? View.VISIBLE : View.GONE);   // narrow header: the tabs need the room
        // portrait: the tabs get their own row below the logo, otherwise only the first one fits
        LinearLayout root = (LinearLayout) header.getParent();
        ((android.view.ViewGroup) tabScroll.getParent()).removeView(tabScroll);
        if (land) {
            header.addView(tabScroll, header.indexOfChild(clock),
                    new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1));
        } else {
            LinearLayout.LayoutParams tp = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
            tp.topMargin = dp16(8);
            root.addView(tabScroll, root.indexOfChild(header) + 1, tp);
        }
        LinearLayout.LayoutParams lp = (LinearLayout.LayoutParams) list.getLayoutParams();
        LinearLayout.LayoutParams dp = (LinearLayout.LayoutParams) detail.getLayoutParams();
        if (land) {
            lp.width = 0; lp.height = LinearLayout.LayoutParams.MATCH_PARENT; lp.weight = 3;
            dp.width = 0; dp.height = LinearLayout.LayoutParams.MATCH_PARENT; dp.weight = 2;
            dp.setMarginStart(dp16(16)); dp.topMargin = 0;
        } else {
            lp.width = LinearLayout.LayoutParams.MATCH_PARENT; lp.height = 0; lp.weight = 3;
            dp.width = LinearLayout.LayoutParams.MATCH_PARENT; dp.height = 0; dp.weight = 2;
            dp.setMarginStart(0); dp.topMargin = dp16(10);
        }
        list.setLayoutParams(lp);
        detail.setLayoutParams(dp);
    }

    private int dp16(int dp) {
        return Math.round(dp * getResources().getDisplayMetrics().density);
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (netGuard == null) {
            netGuard = new NetGuard(this, false, () -> {
                if (!loaded) {
                    Log.i(TAG, "Main network recovered, retrying immediately");
                    reconnect.reset();
                    main.removeCallbacks(retryDiscover);
                    main.removeCallbacks(retryLoad);
                    if (Repo.base != null) load();
                    else discover();
                }
            });
        }
        netGuard.start();
        main.post(tick);
        main.postDelayed(epgRefresh, loaded ? 0 : EPG_REFRESH_MS);
        String last = Repo.lastChannel(this);
        if (loaded && last != null) {
            adapter.setPlaying(last);
            focusChannel(last);
        }
    }

    @Override
    protected void onPause() {
        super.onPause();
        if (netGuard != null) netGuard.stop();
        main.removeCallbacks(tick);
        main.removeCallbacks(epgRefresh);
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        if (netGuard != null) netGuard.stop();
        main.removeCallbacks(retryDiscover);
        main.removeCallbacks(retryLoad);
        io.shutdownNow();
        epgIo.shutdownNow();
    }

    // ---- discovery & loading

    private void discover() {
        main.removeCallbacks(retryDiscover);
        showMessage(getString(R.string.searching));
        io.execute(() -> {
            // debug builds only: `adb shell am start -n ch.reat.tv/.MainActivity --ez scan_only true` tests the subnet scan
            boolean scanOnly = (getApplicationInfo().flags & android.content.pm.ApplicationInfo.FLAG_DEBUGGABLE) != 0
                    && getIntent().getBooleanExtra("scan_only", false);
            String found = Discovery.find(this, scanOnly, text -> main.post(() -> status.setText(text)));
            main.post(() -> {
                long delay;
                String saved = Repo.savedBase(this);
                if (found != null) {
                    connect(found);
                } else if (saved != null && (delay = reconnect.next()) >= 0) {
                    // it worked before, so it is most likely restarting: keep looking instead of asking at once
                    showMessage(getString(R.string.load_retrying, saved.replace("http://", ""), delay / 1000));
                    main.postDelayed(retryDiscover, delay);
                } else {
                    reconnect.reset();
                    status.setText(R.string.not_found);
                    showServerDialog(getString(R.string.not_found));
                }
            });
        });
    }

    private void connect(String base) {
        main.removeCallbacks(retryDiscover);
        main.removeCallbacks(retryLoad);
        reconnect.reset();
        Repo.base = base;
        Repo.saveBase(this, base);
        status.setText(getString(R.string.connected, base.replace("http://", "")));
        Log.i(TAG, "connected to " + base);
        load();
    }

    private void load() {
        showMessage(getString(R.string.loading));
        String base = Repo.base;
        io.execute(() -> {
            try {
                List<Api.Channel> chans = Api.channels(base);
                Map<String, Api.NowNext> now;
                try {
                    now = Api.epgNow(base);
                } catch (Exception e) {
                    Log.w(TAG, "epg/now failed: " + e);
                    now = Repo.now;
                }
                Map<String, Api.NowNext> fnow = now;
                main.post(() -> {
                    reconnect.reset();
                    Repo.setChannels(chans);
                    Repo.now = fnow;
                    loaded = true;
                    Log.i(TAG, "channels: " + chans.size() + " total, " + Repo.favorites.size() + " favorites, epg for " + fnow.size());
                    if (Repo.favorites.isEmpty() && "fav".equals(tab)) tab = "all";
                    selectTab(tab, false);
                    String last = Repo.lastChannel(this);
                    if (last != null) adapter.setPlaying(last);
                    focusChannel(last);
                });
            } catch (Exception e) {
                Log.w(TAG, "load failed: " + e);
                main.post(() -> {
                    long delay = reconnect.next();
                    if (delay >= 0) {
                        showMessage(getString(R.string.load_retrying, String.valueOf(e.getMessage()), delay / 1000));
                        main.postDelayed(retryLoad, delay);
                    } else {
                        reconnect.reset();
                        showMessage(getString(R.string.load_failed, String.valueOf(e.getMessage())));
                    }
                    btnSettings.requestFocus();
                });
            }
        });
    }

    private void refreshNow() {
        String base = Repo.base;
        io.execute(() -> {
            try {
                Map<String, Api.NowNext> now = Api.epgNow(base);
                main.post(() -> {
                    Repo.now = now;
                    adapter.notifyItemRangeChanged(0, adapter.getItemCount());
                    if (focusedId != null) showDetail(Repo.byId(focusedId), false);
                });
            } catch (Exception e) {
                Log.w(TAG, "epg refresh failed: " + e);
            }
        });
    }

    // ---- tabs

    private void selectTab(String which, boolean focusList) {
        tab = which;
        Repo.saveTab(this, which);
        updateTabs();
        List<Api.Channel> items = "fav".equals(which) ? Repo.favorites : Repo.all;
        adapter.setItems(items);
        if (items.isEmpty()) {
            showMessage(getString("fav".equals(which) ? R.string.no_favs : R.string.no_channels));
            return;
        }
        message.setVisibility(View.GONE);
        content.setVisibility(View.VISIBLE);
        if (focusList) focusPosition(0);
    }

    private void updateTabs() {
        tabFav.setSelected("fav".equals(tab));
        tabAll.setSelected("all".equals(tab));
    }

    private void showMessage(String text) {
        message.setText(text);
        message.setVisibility(View.VISIBLE);
        content.setVisibility(View.INVISIBLE);
    }

    private void focusChannel(String id) {
        List<Api.Channel> items = adapter.items();
        int pos = 0;
        if (id != null) for (int i = 0; i < items.size(); i++) if (items.get(i).id.equals(id)) { pos = i; break; }
        focusPosition(pos);
    }

    private void focusPosition(int pos) {
        if (adapter.getItemCount() == 0) return;
        int p = Math.max(0, Math.min(pos, adapter.getItemCount() - 1));
        list.scrollToPosition(p);
        list.post(() -> {
            RecyclerView.ViewHolder h = list.findViewHolderForAdapterPosition(p);
            if (h != null) h.itemView.requestFocus();
            onFocus(p);
        });
    }

    /** The full guide for the list that is open, starting at the focused channel. */
    private void openGuide() {
        if (!loaded) return;
        Intent i = new Intent(this, GuideActivity.class);
        i.putExtra(GuideActivity.EXTRA_TAB, tab);
        i.putExtra(GuideActivity.EXTRA_FOCUS, focusedId);
        startActivity(i);
    }

    // ---- list callbacks

    @Override
    public void onPlay(int position) {
        List<Api.Channel> items = adapter.items();
        if (position < 0 || position >= items.size()) return;
        Repo.zapList = items;
        Intent i = new Intent(this, PlayerActivity.class);
        i.putExtra(PlayerActivity.EXTRA_INDEX, position);
        startActivity(i);
    }

    @Override
    public void onFocus(int position) {
        List<Api.Channel> items = adapter.items();
        if (position < 0 || position >= items.size()) return;
        Api.Channel c = items.get(position);
        if (c.id.equals(focusedId)) return;
        focusedId = c.id;
        showDetail(c, true);
    }

    // ---- guide panel

    private void showDetail(Api.Channel c, boolean reloadGuide) {
        if (c == null) return;
        detailName.setText(c.name);
        LogoLoader.load(detailLogo, c.logo);
        Api.NowNext nn = Repo.now.get(c.id);
        if (nn != null && nn.now != null) {
            detailNow.setText(getString(R.string.now_title, Fmt.range(nn.now) + "  " + nn.now.title));
        } else {
            detailNow.setText(R.string.no_epg);
        }
        if (!reloadGuide) return;
        detailDesc.setText("");
        epgRows.removeAllViews();
        epgRows.addView(row(getString(R.string.epg_loading), "", false));
        final int token = ++epgToken;
        final String base = Repo.base, id = c.id;
        if (pendingGuide != null) main.removeCallbacks(pendingGuide);
        pendingGuide = () -> epgIo.execute(() -> {             // debounce while scrolling through the list
            List<Api.Programme> progs;
            try {
                progs = Api.programmes(base, id, 12);
            } catch (Exception e) {
                Log.w(TAG, "guide for " + id + " failed: " + e);
                progs = null;
            }
            List<Api.Programme> fp = progs;
            main.post(() -> {
                if (token != epgToken) return;
                fillGuide(fp);
            });
        });
        main.postDelayed(pendingGuide, 250);
    }

    private void fillGuide(List<Api.Programme> progs) {
        epgRows.removeAllViews();
        if (progs == null || progs.isEmpty()) {
            epgRows.addView(row(getString(R.string.epg_none), "", false));
            return;
        }
        long now = Fmt.nowSec();
        boolean descSet = false;
        for (Api.Programme p : progs) {
            boolean running = p.progress(now) >= 0;
            if (running && !descSet) {
                detailDesc.setText(p.desc);
                descSet = true;
            }
            epgRows.addView(row(Fmt.range(p), p.title, running));
        }
        if (!descSet && !progs.isEmpty()) detailDesc.setText(progs.get(0).desc);
    }

    private View row(String time, String title, boolean running) {
        LinearLayout r = new LinearLayout(this);
        r.setOrientation(LinearLayout.HORIZONTAL);
        r.setPadding(0, dp16(4), 0, dp16(4));
        TextView t = new TextView(this);
        t.setText(time);
        t.setTextSize(14);
        t.setTextColor(getColor(running ? R.color.live : R.color.muted));
        t.setMinWidth(dp16(104));
        TextView n = new TextView(this);
        n.setText(title);
        n.setTextSize(14);
        n.setTextColor(getColor(R.color.text));
        if (running) n.setTypeface(n.getTypeface(), android.graphics.Typeface.BOLD);
        n.setMaxLines(2);
        r.addView(t);
        r.addView(n, new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1));
        return r;
    }

    // ---- server dialog (manual fallback)

    private void showServerDialog(String info) {
        View v = LayoutInflater.from(this).inflate(R.layout.dialog_server, null);
        TextView inf = v.findViewById(R.id.dlg_info);
        EditText host = v.findViewById(R.id.dlg_host);
        EditText port = v.findViewById(R.id.dlg_port);
        String cur = Repo.base != null ? Repo.base : Repo.savedBase(this);
        String h = Discovery.HOTSPOT_PC;
        int p = Discovery.PORT;
        if (cur != null) {
            try {
                android.net.Uri u = android.net.Uri.parse(cur);
                if (u.getHost() != null) h = u.getHost();
                if (u.getPort() > 0) p = u.getPort();
            } catch (Exception ignored) { }
        }
        host.setText(h);
        port.setText(String.valueOf(p));
        inf.setText(info != null ? info : (Repo.base != null ? getString(R.string.connected, Repo.base.replace("http://", "")) : ""));
        AlertDialog dlg = new AlertDialog.Builder(this)
                .setTitle(R.string.dlg_server_title)
                .setView(v)
                .setPositiveButton(R.string.dlg_connect, null)
                .setNeutralButton(R.string.dlg_search, (d, w) -> discover())
                .setNegativeButton(R.string.dlg_cancel, null)
                .create();
        dlg.setOnShowListener(d -> dlg.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(b -> {
            String hs = host.getText().toString().trim();
            int parsed;
            try {
                parsed = Integer.parseInt(port.getText().toString().trim());
            } catch (NumberFormatException e) {
                parsed = Discovery.PORT;
            }
            final int ps = parsed;
            String base = Discovery.base(hs, ps);
            inf.setText(getString(R.string.probing, hs + ":" + ps));
            io.execute(() -> {
                boolean ok = Api.isReatTv(base, 3000, 4000);
                main.post(() -> {
                    if (ok) {
                        dlg.dismiss();
                        connect(base);
                    } else {
                        inf.setText(getString(R.string.dlg_bad, hs + ":" + ps));
                    }
                });
            });
        }));
        dlg.show();
    }

    private String langDisplayName(String code) {
        if ("de".equals(code)) return getString(R.string.lang_de);
        if ("en".equals(code)) return getString(R.string.lang_en);
        String sys = "de".equals(Repo.systemLang()) ? getString(R.string.lang_de) : getString(R.string.lang_en);
        return getString(R.string.lang_auto, sys);
    }

    private void showSettingsDialog() {
        String srv = Repo.base != null ? Repo.base.replace("http://", "") : getString(R.string.settings_server_none);
        String[] items = {
            getString(R.string.settings_lang, langDisplayName(Repo.lang(this))),
            getString(R.string.settings_server, srv)
        };
        new AlertDialog.Builder(this)
                .setTitle(R.string.dlg_settings_title)
                .setItems(items, (d, which) -> {
                    if (which == 0) showLanguageDialog();
                    else showServerDialog(null);
                })
                .setNegativeButton(R.string.dlg_close, null)
                .show();
    }

    private void showLanguageDialog() {
        String cur = Repo.lang(this);
        String[] codes = {"", "de", "en"};
        String[] labels = {langDisplayName(""), getString(R.string.lang_de), getString(R.string.lang_en)};
        int checked = "de".equals(cur) ? 1 : ("en".equals(cur) ? 2 : 0);
        new AlertDialog.Builder(this)
                .setTitle(R.string.settings_lang_title)
                .setSingleChoiceItems(labels, checked, (d, which) -> {
                    d.dismiss();
                    String chosen = codes[which];
                    if (!chosen.equals(cur)) {
                        Repo.saveLang(this, chosen);
                        recreate();
                    }
                })
                .setNegativeButton(R.string.dlg_cancel, null)
                .show();
    }

    private boolean isInListFocus() {
        View f = getCurrentFocus();
        if (f == null) return false;
        for (android.view.ViewParent p = f.getParent(); p != null; p = p.getParent()) {
            if (p == list) return true;
        }
        return false;
    }

    private void focusTopMenu() {
        View target = "all".equals(tab) ? tabAll : tabFav;
        if (target != null) target.requestFocus();
    }

    private void pageList(int delta) {
        int count = adapter.getItemCount();
        if (count == 0) return;
        LinearLayoutManager lm = (LinearLayoutManager) list.getLayoutManager();
        if (lm == null) return;
        View cur = list.getFocusedChild();
        int pos = cur != null ? list.getChildAdapterPosition(cur) : lm.findFirstVisibleItemPosition();
        if (pos == RecyclerView.NO_POSITION) pos = 0;
        int target = Math.max(0, Math.min(count - 1, pos + delta));
        list.scrollToPosition(target);
        list.post(() -> {
            RecyclerView.ViewHolder h = list.findViewHolderForAdapterPosition(target);
            if (h != null) h.itemView.requestFocus();
        });
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent event) {
        if (event.getAction() == KeyEvent.ACTION_DOWN) {
            switch (event.getKeyCode()) {
                case KeyEvent.KEYCODE_BACK:
                case KeyEvent.KEYCODE_DPAD_LEFT:
                    if (isInListFocus()) {
                        focusTopMenu();
                        return true;
                    }
                    break;
                case KeyEvent.KEYCODE_CHANNEL_UP:
                case KeyEvent.KEYCODE_PAGE_UP:
                    pageList(-8);
                    return true;
                case KeyEvent.KEYCODE_CHANNEL_DOWN:
                case KeyEvent.KEYCODE_PAGE_DOWN:
                    pageList(8);
                    return true;
                case KeyEvent.KEYCODE_0:
                    pageList(-adapter.getItemCount());
                    return true;
            }
        }
        return super.dispatchKeyEvent(event);
    }

    @Override
    public boolean onKeyDown(int keyCode, KeyEvent event) {
        if (keyCode == KeyEvent.KEYCODE_GUIDE) {
            openGuide();
            return true;
        }
        if (keyCode == KeyEvent.KEYCODE_MENU) {
            showSettingsDialog();
            return true;
        }
        return super.onKeyDown(keyCode, event);
    }
}
