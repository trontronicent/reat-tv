package ch.reat.tv;

import android.app.Activity;
import android.content.Intent;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;
import android.view.LayoutInflater;
import android.view.View;
import android.view.ViewGroup;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import androidx.annotation.NonNull;
import androidx.recyclerview.widget.LinearLayoutManager;
import androidx.recyclerview.widget.RecyclerView;

import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.TreeSet;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * The server's recordings (/api/dvr/recordings). Series recordings are one row per series; opening it shows the
 * episodes with a tab per season (EXTRA_SERIES). Finished ones play as MP4 in VodActivity; running and scheduled
 * ones are listed with their state. Deleting stays in the web app.
 */
public class RecordingsActivity extends Activity {
    public static final String EXTRA_SERIES = "series", EXTRA_SERIES_TITLE = "series_title";
    private static final String TAG = "ReatTV";

    private final ExecutorService io = Executors.newSingleThreadExecutor();
    private final Handler main = new Handler(Looper.getMainLooper());
    private RecyclerView list;
    private TextView message;
    private LinearLayout seasonTabs;
    private View seasonScroll;
    private final Adapter adapter = new Adapter();
    private String focusId;
    private String seriesId;          // null: the overview
    private int season = Integer.MIN_VALUE;
    private List<Api.Recording> episodes = new ArrayList<>();

    /** A list row: a single recording, or (overview) a whole series. */
    private static final class Row {
        Api.Recording rec;            // the recording, or the series' newest one
        String seriesId;
        int done, planned;
        boolean live;
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_recordings);
        LogoLoader.init(this);
        list = findViewById(R.id.list);
        message = findViewById(R.id.message);
        seasonTabs = findViewById(R.id.season_tabs);
        seasonScroll = findViewById(R.id.season_scroll);
        list.setLayoutManager(new LinearLayoutManager(this));
        list.setItemAnimator(null);
        list.setAdapter(adapter);
        seriesId = getIntent().getStringExtra(EXTRA_SERIES);
        if (seriesId != null) ((TextView) findViewById(R.id.header_title)).setText(getIntent().getStringExtra(EXTRA_SERIES_TITLE));
        if (Repo.base == null) finish();
    }

    @Override
    protected void onResume() {
        super.onResume();
        load();                                   // states change (scheduled -> recording -> ready)
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        io.shutdownNow();
    }

    private void load() {
        if (adapter.items.isEmpty()) show(getString(R.string.rec_loading));
        String base = Repo.base;
        io.execute(() -> {
            try {
                List<Api.Recording> recs = Api.recordings(base);
                main.post(() -> fill(recs));
            } catch (Exception e) {
                Log.w(TAG, "recordings failed: " + e);
                main.post(() -> show(getString(R.string.rec_load_failed, String.valueOf(e.getMessage()))));
            }
        });
    }

    /** Running first, then finished (newest first), then upcoming (soonest first), failed last. */
    private static int rank(Api.Recording r) {
        switch (r.status) {
            case "warming": case "recording": case "remuxing": return 0;
            case "completed": return 1;
            case "scheduled": return 2;
            default: return 3;
        }
    }

    private static void sortByState(List<Api.Recording> l) {
        Collections.sort(l, (a, b) -> {
            int ra = rank(a), rb = rank(b);
            if (ra != rb) return Integer.compare(ra, rb);
            return ra == 2 ? Long.compare(a.start, b.start) : Long.compare(b.start, a.start);
        });
    }

    private void fill(List<Api.Recording> recs) {
        List<Row> rows = seriesId == null ? overview(recs) : seriesRows(recs);
        Log.i(TAG, "recordings: " + recs.size() + (seriesId != null ? " (series " + seriesId + ": " + rows.size() + ")" : ""));
        adapter.items = rows;
        adapter.notifyDataSetChanged();
        if (rows.isEmpty()) {
            show(getString(R.string.rec_empty));
            return;
        }
        message.setVisibility(View.GONE);
        list.setVisibility(View.VISIBLE);
        int pos = 0;
        for (int i = 0; i < rows.size(); i++) {
            Row r = rows.get(i);
            String id = r.seriesId != null && seriesId == null ? r.seriesId : r.rec.id;
            if (id.equals(focusId)) { pos = i; break; }
        }
        int p = pos;
        list.scrollToPosition(p);
        list.post(() -> {
            RecyclerView.ViewHolder h = list.findViewHolderForAdapterPosition(p);
            if (h != null) h.itemView.requestFocus();
        });
    }

    /** Single recordings and one row per series, ordered like the recordings (running, finished, upcoming). */
    private List<Row> overview(List<Api.Recording> recs) {
        List<Api.Recording> sorted = new ArrayList<>(recs);
        sortByState(sorted);
        Map<String, Row> series = new LinkedHashMap<>();
        List<Row> out = new ArrayList<>();
        for (Api.Recording r : sorted) {
            if (r.seriesId.isEmpty()) {
                Row row = new Row();
                row.rec = r;
                out.add(row);
                continue;
            }
            Row s = series.get(r.seriesId);
            if (s == null) {
                s = new Row();
                s.rec = r;
                s.seriesId = r.seriesId;
                series.put(r.seriesId, s);
                out.add(s);
            }
            if (r.playable()) s.done++;
            else if ("scheduled".equals(r.status)) s.planned++;
            if (rank(r) == 0) s.live = true;
        }
        return out;
    }

    /** The episodes of one series, a tab per season (newest season first chosen), by episode number. */
    private List<Row> seriesRows(List<Api.Recording> recs) {
        episodes = new ArrayList<>();
        TreeSet<Integer> seasons = new TreeSet<>();
        for (Api.Recording r : recs) {
            if (seriesId.equals(r.seriesId)) {
                episodes.add(r);
                seasons.add(r.season);
            }
        }
        if (!seasons.contains(season)) season = seasons.isEmpty() ? -1 : seasons.last();
        buildTabs(seasons);
        List<Api.Recording> in = new ArrayList<>();
        for (Api.Recording r : episodes) if (r.season == season) in.add(r);
        Collections.sort(in, (a, b) -> a.episode != b.episode ? Integer.compare(a.episode, b.episode) : Long.compare(a.start, b.start));
        List<Row> out = new ArrayList<>();
        for (Api.Recording r : in) {
            Row row = new Row();
            row.rec = r;
            out.add(row);
        }
        return out;
    }

    private void buildTabs(TreeSet<Integer> seasons) {
        boolean show = seasons.size() > 1 || (seasons.size() == 1 && seasons.first() >= 0);
        seasonScroll.setVisibility(show ? View.VISIBLE : View.GONE);
        seasonTabs.removeAllViews();
        if (!show) return;
        for (Integer s : seasons) {
            TextView tab = (TextView) LayoutInflater.from(this).inflate(R.layout.item_season_tab, seasonTabs, false);
            tab.setText(s < 0 ? getString(R.string.season_none) : getString(R.string.season_n, s));
            tab.setSelected(s == season);
            tab.setOnClickListener(v -> {
                season = s;
                focusId = null;
                fill(new ArrayList<>(episodes));
                seasonTabs.post(() -> {
                    for (int i = 0; i < seasonTabs.getChildCount(); i++) {
                        View t = seasonTabs.getChildAt(i);
                        if (t.isSelected()) t.requestFocus();
                    }
                });
            });
            seasonTabs.addView(tab);
        }
    }

    private void show(String text) {
        message.setText(text);
        message.setVisibility(View.VISIBLE);
        list.setVisibility(View.INVISIBLE);
    }

    private void open(Row row) {
        Api.Recording r = row.rec;
        if (row.seriesId != null && seriesId == null) {      // a series in the overview: open its seasons
            focusId = row.seriesId;
            Intent i = new Intent(this, RecordingsActivity.class);
            i.putExtra(EXTRA_SERIES, row.seriesId);
            i.putExtra(EXTRA_SERIES_TITLE, r.seriesTitle);
            startActivity(i);
            return;
        }
        focusId = r.id;
        if (!r.playable()) {
            Toast.makeText(this, r.error.isEmpty() ? getString(R.string.rec_not_ready) : r.error, Toast.LENGTH_LONG).show();
            return;
        }
        Intent i = new Intent(this, VodActivity.class);
        i.putExtra(VodActivity.EXTRA_ID, r.id);
        i.putExtra(VodActivity.EXTRA_LIVE, r.live());
        i.putExtra(VodActivity.EXTRA_TITLE, r.seriesId.isEmpty() ? r.title : episodeTitle(r));
        i.putExtra(VodActivity.EXTRA_SUB, (r.seriesId.isEmpty() ? "" : r.seriesTitle + "  ·  ") + r.channelName + "  ·  "
                + Fmt.day(r.start) + "  " + Fmt.hm(r.start));
        startActivity(i);
    }

    private static String episodeTitle(Api.Recording r) {
        String name = r.subTitle.isEmpty() ? r.title : r.subTitle;
        return r.epLabel.isEmpty() ? name : r.epLabel + "  " + name;
    }

    private String stateText(Api.Recording r) {
        switch (r.status) {
            case "scheduled": return getString(R.string.st_scheduled);
            case "warming": return getString(R.string.st_warming);
            case "recording": return getString(R.string.st_recording);
            case "remuxing": return getString(R.string.st_remuxing);
            case "completed": return Fmt.duration((r.stop - r.start) * 1000);
            case "failed": return getString(R.string.st_failed);
            default: return r.status;
        }
    }

    private int stateColor(Api.Recording r) {
        switch (r.status) {
            case "warming": case "recording": return getColor(R.color.live);
            case "completed": return getColor(R.color.cyan);
            case "failed": return getColor(R.color.amber);
            default: return getColor(R.color.muted);
        }
    }

    private final class Adapter extends RecyclerView.Adapter<Holder> {
        List<Row> items = new ArrayList<>();

        @NonNull
        @Override
        public Holder onCreateViewHolder(@NonNull ViewGroup parent, int viewType) {
            return new Holder(LayoutInflater.from(parent.getContext()).inflate(R.layout.item_recording, parent, false));
        }

        @Override
        public void onBindViewHolder(@NonNull Holder h, int position) {
            Row row = items.get(position);
            Api.Recording r = row.rec;
            Api.Channel ch = Repo.byId(r.channelId);
            String name = r.channelName.isEmpty() && ch != null ? ch.name : r.channelName;
            if (row.seriesId != null && seriesId == null) {            // series in the overview
                h.title.setText(r.seriesTitle);
                h.sub.setText(name + "  ·  " + getString(R.string.series_count, row.done, row.planned));
                h.state.setText(row.live ? getString(R.string.st_recording) : "›");
                h.state.setTextColor(row.live ? getColor(R.color.live) : getColor(R.color.cyan));
                h.itemView.setAlpha(1f);
            } else {
                h.title.setText(r.seriesId.isEmpty() ? r.title : episodeTitle(r));
                h.sub.setText(name + "  ·  " + Fmt.day(r.start) + "  " + Fmt.hm(r.start) + "–" + Fmt.hm(r.stop));
                h.state.setText(stateText(r));
                h.state.setTextColor(stateColor(r));
                h.itemView.setAlpha(r.playable() ? 1f : 0.7f);
            }
            LogoLoader.load(h.logo, !r.icon.isEmpty() ? r.icon : ch != null ? ch.logo : "");
            h.itemView.setOnClickListener(v -> open(row));
        }

        @Override
        public int getItemCount() {
            return items.size();
        }
    }

    private static final class Holder extends RecyclerView.ViewHolder {
        final TextView title, sub, state;
        final ImageView logo;

        Holder(View v) {
            super(v);
            title = v.findViewById(R.id.title);
            sub = v.findViewById(R.id.sub);
            state = v.findViewById(R.id.state);
            logo = v.findViewById(R.id.logo);
        }
    }
}
