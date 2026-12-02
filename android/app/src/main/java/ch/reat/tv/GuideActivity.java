package ch.reat.tv;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;
import android.view.KeyEvent;
import android.widget.TextView;
import android.widget.Toast;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Full-screen TV guide (GuideView) for the list that was open: favorites or all channels. */
public class GuideActivity extends Activity implements GuideView.Listener {
    public static final String EXTRA_TAB = "tab";
    public static final String EXTRA_FOCUS = "focus";
    private static final String TAG = "ReatTV";

    private final ExecutorService io = Executors.newFixedThreadPool(2);
    private final Handler main = new Handler(Looper.getMainLooper());
    private GuideView grid;
    private TextView status, clock;
    private List<Api.Channel> list = new ArrayList<>();
    private int pending;

    private final Runnable tick = new Runnable() {
        @Override
        public void run() {
            clock.setText(Fmt.clock());
            grid.invalidate();                      // the now line and the running programme move on
            main.postDelayed(this, 30_000);
        }
    };

    @Override
    protected void attachBaseContext(android.content.Context newBase) {
        super.attachBaseContext(Repo.wrapLocale(newBase));
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_guide);
        LogoLoader.init(this);
        grid = findViewById(R.id.grid);
        status = findViewById(R.id.guide_status);
        clock = findViewById(R.id.clock);
        applyOrientation();
        if (Repo.base == null) {
            finish();
            return;
        }
        list = "all".equals(getIntent().getStringExtra(EXTRA_TAB)) || Repo.favorites.isEmpty() ? Repo.all : Repo.favorites;
        grid.setListener(this);
        grid.setChannels(list, getIntent().getStringExtra(EXTRA_FOCUS), Repo.lastChannel(this));
        grid.requestFocus();
        loadRecorded();
    }

    /** Mark programmes that already have a recording (the guide's red dot). */
    private void loadRecorded() {
        String base = Repo.base;
        io.execute(() -> {
            try {
                java.util.Set<String> keys = new java.util.HashSet<>();
                for (Api.Recording r : Api.recordings(base)) {
                    if (!"failed".equals(r.status)) keys.add(GuideView.recKey(r.channelId, r.start));
                }
                main.post(() -> grid.setRecorded(keys));
            } catch (Exception e) {
                Log.w(TAG, "recordings for the guide failed: " + e);
            }
        });
    }

    @Override
    public void onConfigurationChanged(@androidx.annotation.NonNull android.content.res.Configuration c) {
        super.onConfigurationChanged(c);
        applyOrientation();
    }

    /** Portrait (phone): no room for the clock and the D-pad hint next to the title. */
    private void applyOrientation() {
        boolean land = getResources().getConfiguration().orientation
                != android.content.res.Configuration.ORIENTATION_PORTRAIT;
        clock.setVisibility(land ? android.view.View.VISIBLE : android.view.View.GONE);
    }

    @Override
    protected void onResume() {
        super.onResume();
        main.post(tick);
    }

    @Override
    protected void onPause() {
        super.onPause();
        main.removeCallbacks(tick);
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        io.shutdownNow();
    }

    @Override
    public void onNeedData(int fromRow, int toRow, long from, long to) {
        List<String> ids = new ArrayList<>();
        for (int i = fromRow; i < toRow; i++) ids.add(list.get(i).id);
        String base = Repo.base;
        setPending(+1);
        io.execute(() -> {
            try {
                Map<String, List<Api.Programme>> got = Api.guide(base, ids, from, to);
                main.post(() -> {
                    setPending(-1);
                    grid.addData(got, ids);
                });
            } catch (Exception e) {
                Log.w(TAG, "guide " + fromRow + "-" + toRow + " failed: " + e);
                main.post(() -> {
                    setPending(-1);
                    grid.forget(fromRow / GuideView.ROW_CHUNK, from);
                    status.setText(getString(R.string.guide_failed, String.valueOf(e.getMessage())));
                });
            }
        });
    }

    private void setPending(int d) {
        pending = Math.max(0, pending + d);
        boolean land = getResources().getConfiguration().orientation
                != android.content.res.Configuration.ORIENTATION_PORTRAIT;   // the D-pad hint only on a TV
        status.setText(pending > 0 ? getString(R.string.guide_loading) : land ? getString(R.string.guide_hint) : "");
    }

    @Override
    public void onSelect(int row, Api.Channel ch, Api.Programme p) {
        if (p == null) {                      // no guide data there: just offer to watch the channel
            new AlertDialog.Builder(this)
                    .setTitle(ch.name)
                    .setMessage(R.string.guide_nodata)
                    .setPositiveButton(R.string.dlg_watch, (d, w) -> watch(row))
                    .setNegativeButton(R.string.dlg_close, null)
                    .show();
            return;
        }
        long now = Fmt.nowSec();
        boolean running = p.start <= now && now < p.stop;
        AlertDialog.Builder b = new AlertDialog.Builder(this)
                .setTitle(p.title)
                .setMessage(message(ch, p));
        if (p.stop <= now) b.setNegativeButton(R.string.dlg_close, null);
        // watching a later programme still makes sense (the channel); recording one that ended does not
        b.setPositiveButton(R.string.dlg_watch, (d, w) -> watch(row));
        if (p.stop > now) {
            b.setNeutralButton(R.string.dlg_record, (d, w) -> record(ch, p));
            b.setNegativeButton(R.string.dlg_series, (d, w) -> recordSeries(ch, p));    // Back closes the dialog
        }
        AlertDialog dlg = b.show();
        if (running) dlg.getButton(AlertDialog.BUTTON_POSITIVE).requestFocus();
        String base = Repo.base;
        io.execute(() -> {                    // the description is not part of the grid data
            try {
                Api.Programme full = Api.programmeDetail(base, ch.id, p);
                main.post(() -> {
                    if (dlg.isShowing()) dlg.setMessage(message(ch, full));
                });
            } catch (Exception e) {
                Log.w(TAG, "programme detail failed: " + e);
            }
        });
    }

    private String message(Api.Channel ch, Api.Programme p) {
        StringBuilder s = new StringBuilder();
        s.append(ch.name).append("  ·  ").append(Fmt.day(p.start)).append("  ").append(Fmt.range(p));
        String ep = p.epLabel();
        if (!ep.isEmpty() || !p.subTitle.isEmpty()) s.append("\n").append(ep).append(ep.isEmpty() || p.subTitle.isEmpty() ? "" : "  ").append(p.subTitle);
        if (!p.category.isEmpty()) s.append("\n").append(p.category);
        if (!p.desc.isEmpty()) s.append("\n\n").append(p.desc);
        return s.toString();
    }

    private void watch(int row) {
        Repo.zapList = list;
        Intent i = new Intent(this, PlayerActivity.class);
        i.putExtra(PlayerActivity.EXTRA_INDEX, row);
        startActivity(i);
    }

    private void recordSeries(Api.Channel ch, Api.Programme p) {
        String base = Repo.base;
        io.execute(() -> {
            try {
                int n = Api.scheduleSeries(base, ch.id, p.title);
                Log.i(TAG, "series rule: " + ch.id + " " + p.title + " (" + n + " scheduled)");
                main.post(() -> {
                    Toast.makeText(this, getString(R.string.series_scheduled, p.title, n), Toast.LENGTH_LONG).show();
                    loadRecorded();
                });
            } catch (Exception e) {
                Log.w(TAG, "series failed: " + e);
                main.post(() -> Toast.makeText(this, getString(R.string.rec_failed, String.valueOf(e.getMessage())), Toast.LENGTH_LONG).show());
            }
        });
    }

    private void record(Api.Channel ch, Api.Programme p) {
        String base = Repo.base;
        io.execute(() -> {
            try {
                Api.scheduleRecording(base, ch.id, p);
                Log.i(TAG, "recording scheduled: " + ch.id + " " + p.title + " " + p.start);
                main.post(() -> {
                    Toast.makeText(this, getString(R.string.rec_scheduled, p.title), Toast.LENGTH_LONG).show();
                    loadRecorded();
                });
            } catch (Exception e) {
                Log.w(TAG, "schedule failed: " + e);
                main.post(() -> Toast.makeText(this, getString(R.string.rec_failed, String.valueOf(e.getMessage())), Toast.LENGTH_LONG).show());
            }
        });
    }

    @Override
    public boolean onKeyDown(int keyCode, KeyEvent event) {
        if (keyCode == KeyEvent.KEYCODE_MENU || keyCode == KeyEvent.KEYCODE_0) {
            grid.goNow();
            return true;
        }
        return super.onKeyDown(keyCode, event);
    }
}
