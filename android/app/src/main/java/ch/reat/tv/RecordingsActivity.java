package ch.reat.tv;

import android.app.Activity;
import android.app.AlertDialog;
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
import java.util.Locale;
import java.util.Map;
import java.util.TreeSet;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * The server's recordings (/api/dvr/recordings and /api/dvr/shows). In overview mode, tabs filter by category
 * (Shows, Movies, Unclassified, Scheduled). Opening a show lists its episodes with a tab per season.
 * Finished ones play as MP4 in VodActivity; running and scheduled ones are listed with their state.
 * Long-pressing a recording lets you change its category.
 */
public class RecordingsActivity extends Activity {
    public static final String EXTRA_SERIES = "series", EXTRA_SERIES_TITLE = "series_title", EXTRA_SHOW_KEY = "show_key";
    private static final String TAG = "ReatTV";
    private static final int CAT_SHOWS = 0, CAT_MOVIES = 1, CAT_UNCLASSIFIED = 2, CAT_SCHEDULED = 3;

    private final ExecutorService io = Executors.newSingleThreadExecutor();
    private final Handler main = new Handler(Looper.getMainLooper());
    private final Reconnect reconnect = new Reconnect();
    private final Runnable retryLoad = this::load;
    private NetGuard netGuard;
    private boolean loadFailed;
    private RecyclerView list;
    private TextView message;
    private LinearLayout seasonTabs;
    private View seasonScroll;
    private final Adapter adapter = new Adapter();
    private String focusId;
    private String seriesId;          // null: the overview
    private String showKey;           // normalized show title key when opened from Shows tab
    private int category = -1;
    private int season = Integer.MIN_VALUE;
    private List<Api.Recording> allRecs = new ArrayList<>();
    private List<Api.Show> allShows = new ArrayList<>();
    private List<Api.Recording> episodes = new ArrayList<>();

    /** A list row: a single recording, or (overview Shows tab) a whole series/show. */
    private static final class Row {
        Api.Recording rec;            // the recording, or a representative recording for the show
        Api.Show show;
        String seriesId;
        String showKey;
        int done, planned;
        boolean live;
    }

    @Override
    protected void attachBaseContext(android.content.Context newBase) {
        super.attachBaseContext(Repo.wrapLocale(newBase));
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
        showKey = getIntent().getStringExtra(EXTRA_SHOW_KEY);
        if (isShowDetail()) ((TextView) findViewById(R.id.header_title)).setText(getIntent().getStringExtra(EXTRA_SERIES_TITLE));
        if (Repo.base == null) finish();
    }

    private boolean isShowDetail() {
        return (seriesId != null && !seriesId.isEmpty()) || (showKey != null && !showKey.isEmpty());
    }

    private static String normKey(String s) {
        return s == null ? "" : s.trim().toLowerCase(Locale.ROOT);
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (netGuard == null) {
            netGuard = new NetGuard(this, false, () -> {
                if (loadFailed) {
                    Log.i(TAG, "Recordings network recovered, retrying immediately");
                    reconnect.reset();
                    main.removeCallbacks(retryLoad);
                    load();
                }
            });
        }
        netGuard.start();
        load();                                   // states change (scheduled -> recording -> ready)
    }

    @Override
    protected void onPause() {
        super.onPause();
        if (netGuard != null) netGuard.stop();
        main.removeCallbacks(retryLoad);
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        if (netGuard != null) netGuard.stop();
        main.removeCallbacks(retryLoad);
        io.shutdownNow();
    }

    private void load() {
        main.removeCallbacks(retryLoad);
        if (adapter.items.isEmpty()) show(getString(R.string.rec_loading));
        String base = Repo.base;
        io.execute(() -> {
            try {
                List<Api.Recording> recs = Api.recordings(base);
                List<Api.Show> shows = new ArrayList<>();
                try {
                    shows = Api.shows(base);
                } catch (Exception ignored) {
                    // Older server without /api/dvr/shows: overview falls back to grouping recordings.
                }
                List<Api.Show> finalShows = shows;
                main.post(() -> {
                    loadFailed = false;
                    reconnect.reset();
                    allRecs = recs;
                    allShows = finalShows;
                    fill(recs);
                });
            } catch (Exception e) {
                Log.w(TAG, "recordings failed: " + e);
                main.post(() -> {
                    loadFailed = true;
                    long delay = reconnect.next();
                    if (delay >= 0) {
                        if (adapter.items.isEmpty()) {
                            show(getString(R.string.rec_load_failed, String.valueOf(e.getMessage()))
                                    + " (" + (delay / 1000) + " s)");
                        }
                        main.postDelayed(retryLoad, delay);
                    } else if (adapter.items.isEmpty()) {
                        show(getString(R.string.rec_load_failed, String.valueOf(e.getMessage())));
                    }
                });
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
        List<Row> rows = !isShowDetail() ? overview(recs) : seriesRows(recs);
        Log.i(TAG, "recordings: " + recs.size() + (isShowDetail() ? " (show " + (seriesId != null ? seriesId : showKey) + ": " + rows.size() + ")" : ""));
        adapter.items = rows;
        adapter.notifyDataSetChanged();
        if (rows.isEmpty()) {
            show(getString(!isShowDetail() && !recs.isEmpty() ? R.string.cat_empty : R.string.rec_empty));
            return;
        }
        message.setVisibility(View.GONE);
        list.setVisibility(View.VISIBLE);
        int pos = 0;
        for (int i = 0; i < rows.size(); i++) {
            Row r = rows.get(i);
            String id = rowId(r);
            if (id.equals(focusId)) { pos = i; break; }
        }
        int p = pos;
        list.scrollToPosition(p);
        list.post(() -> {
            RecyclerView.ViewHolder h = list.findViewHolderForAdapterPosition(p);
            if (h != null) h.itemView.requestFocus();
        });
    }

    private String rowId(Row r) {
        if (!isShowDetail() && category == CAT_SHOWS) {
            if (r.showKey != null && !r.showKey.isEmpty()) return "show:" + r.showKey;
            if (r.seriesId != null && !r.seriesId.isEmpty()) return "series:" + r.seriesId;
        }
        return r.rec != null ? r.rec.id : "";
    }

    /** Category tabs + rows for Shows, Movies, Unclassified, or Scheduled. */
    private List<Row> overview(List<Api.Recording> recs) {
        List<Api.Recording> sorted = new ArrayList<>(recs);
        sortByState(sorted);

        List<Row> showRows = buildShowRows(sorted);
        List<Row> movieRows = new ArrayList<>();
        List<Row> unclassRows = new ArrayList<>();
        List<Row> schedRows = new ArrayList<>();
        for (Api.Recording r : sorted) {
            Row row = new Row();
            row.rec = r;
            if ("movie".equals(r.mediaType)) movieRows.add(row);
            else if (!"show".equals(r.mediaType)) unclassRows.add(row);
            if ("scheduled".equals(r.status) || "warming".equals(r.status) || r.live()) schedRows.add(row);
        }

        if (category < 0) {
            if (!showRows.isEmpty()) category = CAT_SHOWS;
            else if (!movieRows.isEmpty()) category = CAT_MOVIES;
            else if (!unclassRows.isEmpty()) category = CAT_UNCLASSIFIED;
            else if (!schedRows.isEmpty()) category = CAT_SCHEDULED;
            else category = CAT_SHOWS;
        }

        buildCategoryTabs(showRows.size(), movieRows.size(), unclassRows.size(), schedRows.size());
        switch (category) {
            case CAT_SHOWS: return showRows;
            case CAT_MOVIES: return movieRows;
            case CAT_UNCLASSIFIED: return unclassRows;
            case CAT_SCHEDULED: return schedRows;
            default: return showRows;
        }
    }

    private List<Row> buildShowRows(List<Api.Recording> sorted) {
        Map<String, Row> byKey = new LinkedHashMap<>();
        for (Api.Show s : allShows) {
            Row row = new Row();
            row.show = s;
            row.showKey = s.key;
            row.done = s.completed;
            row.planned = s.scheduled;
            row.live = s.recording > 0;
            byKey.put(s.key, row);
        }
        for (Api.Recording r : sorted) {
            if (!"show".equals(r.mediaType)) continue;
            String k = normKey(r.seriesTitle.isEmpty() ? r.title : r.seriesTitle);
            if (k.isEmpty()) continue;
            Row row = byKey.get(k);
            if (row == null) {
                row = new Row();
                row.showKey = k;
                byKey.put(k, row);
            }
            if (row.rec == null) row.rec = r;
            if ((row.seriesId == null || row.seriesId.isEmpty()) && !r.seriesId.isEmpty()) row.seriesId = r.seriesId;
            if (row.show == null) {
                if (r.playable()) row.done++;
                else if ("scheduled".equals(r.status)) row.planned++;
                if (rank(r) == 0) row.live = true;
            }
        }
        return new ArrayList<>(byKey.values());
    }

    private void buildCategoryTabs(int showsN, int moviesN, int unclassN, int schedN) {
        seasonScroll.setVisibility(View.VISIBLE);
        seasonTabs.removeAllViews();
        int[] cats = {CAT_SHOWS, CAT_MOVIES, CAT_UNCLASSIFIED, CAT_SCHEDULED};
        String[] labels = {
            tabLabel(R.string.cat_shows, showsN),
            tabLabel(R.string.cat_movies, moviesN),
            tabLabel(R.string.cat_unclassified, unclassN),
            tabLabel(R.string.cat_scheduled, schedN)
        };
        for (int i = 0; i < cats.length; i++) {
            int c = cats[i];
            TextView tab = (TextView) LayoutInflater.from(this).inflate(R.layout.item_season_tab, seasonTabs, false);
            tab.setText(labels[i]);
            tab.setSelected(c == category);
            tab.setOnClickListener(v -> {
                category = c;
                focusId = null;
                fill(allRecs);
                seasonTabs.post(() -> {
                    for (int j = 0; j < seasonTabs.getChildCount(); j++) {
                        View t = seasonTabs.getChildAt(j);
                        if (t.isSelected()) t.requestFocus();
                    }
                });
            });
            seasonTabs.addView(tab);
        }
    }

    private String tabLabel(int resId, int count) {
        String name = getString(resId);
        return count > 0 ? name + " (" + count + ")" : name;
    }

    /** The episodes of one show, a tab per season (newest season first chosen), by episode number. */
    private List<Row> seriesRows(List<Api.Recording> recs) {
        episodes = new ArrayList<>();
        TreeSet<Integer> seasons = new TreeSet<>();
        for (Api.Recording r : recs) {
            boolean matchSeries = seriesId != null && !seriesId.isEmpty() && seriesId.equals(r.seriesId);
            String rKey = normKey(r.seriesTitle.isEmpty() ? r.title : r.seriesTitle);
            boolean matchKey = showKey != null && !showKey.isEmpty() && "show".equals(r.mediaType) && showKey.equals(rKey);
            if (matchSeries || matchKey) {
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
        if (!isShowDetail() && category == CAT_SHOWS) {      // a show in the overview: open its seasons/episodes
            focusId = rowId(row);
            String title = row.show != null && !row.show.title.isEmpty()
                    ? row.show.title
                    : (row.rec != null ? (row.rec.seriesTitle.isEmpty() ? row.rec.title : row.rec.seriesTitle) : "");
            Intent i = new Intent(this, RecordingsActivity.class);
            if (row.seriesId != null && !row.seriesId.isEmpty()) i.putExtra(EXTRA_SERIES, row.seriesId);
            if (row.showKey != null && !row.showKey.isEmpty()) i.putExtra(EXTRA_SHOW_KEY, row.showKey);
            i.putExtra(EXTRA_SERIES_TITLE, title);
            startActivity(i);
            return;
        }
        Api.Recording r = row.rec;
        if (r == null) return;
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

    private void chooseCategory(Api.Recording r) {
        if (r == null) return;
        String[] labels = {getString(R.string.cat_shows), getString(R.string.cat_movies), getString(R.string.cat_unclassified)};
        String[] types = {"show", "movie", "unclassified"};
        new AlertDialog.Builder(this)
                .setTitle(getString(R.string.cat_choose, r.title))
                .setItems(labels, (d, which) -> {
                    String nextType = types[which];
                    String base = Repo.base;
                    io.execute(() -> {
                        try {
                            Api.patchRecordingMediaType(base, r.id, nextType);
                            main.post(() -> {
                                Toast.makeText(this, R.string.cat_updated, Toast.LENGTH_SHORT).show();
                                load();
                            });
                        } catch (Exception e) {
                            main.post(() -> Toast.makeText(this, String.valueOf(e.getMessage()), Toast.LENGTH_LONG).show());
                        }
                    });
                })
                .show();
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
            Api.Channel ch = r != null ? Repo.byId(r.channelId) : null;
            String name = r != null ? (r.channelName.isEmpty() && ch != null ? ch.name : r.channelName) : "";
            String artKey = "";
            if (!isShowDetail() && category == CAT_SHOWS) {            // show in the overview
                String title = row.show != null && !row.show.title.isEmpty()
                        ? row.show.title
                        : (r != null ? (r.seriesTitle.isEmpty() ? r.title : r.seriesTitle) : "");
                if (row.show != null && !row.show.year.isEmpty()) title += " (" + row.show.year + ")";
                h.title.setText(title);
                String counts = getString(R.string.series_count, row.done, row.planned);
                h.sub.setText(name.isEmpty() ? counts : name + "  ·  " + counts);
                h.state.setText(row.live ? getString(R.string.st_recording) : "›");
                h.state.setTextColor(row.live ? getColor(R.color.live) : getColor(R.color.cyan));
                h.itemView.setAlpha(1f);
                if (row.show != null && !row.show.posterKey.isEmpty()) artKey = row.show.posterKey;
                else if (r != null) artKey = r.posterKey;
            } else if (r != null) {
                h.title.setText(r.seriesId.isEmpty() ? r.title : episodeTitle(r));
                h.sub.setText(name + "  ·  " + Fmt.day(r.start) + "  " + Fmt.hm(r.start) + "–" + Fmt.hm(r.stop));
                h.state.setText(stateText(r));
                h.state.setTextColor(stateColor(r));
                h.itemView.setAlpha(r.playable() ? 1f : 0.7f);
                artKey = r.posterKey;
            }
            String imgUrl = !artKey.isEmpty()
                    ? Api.artworkUrl(Repo.base, artKey)
                    : (r != null && !r.icon.isEmpty() ? r.icon : ch != null ? ch.logo : "");
            LogoLoader.load(h.logo, imgUrl);
            h.itemView.setOnClickListener(v -> open(row));
            h.itemView.setOnLongClickListener(r != null && (isShowDetail() || category != CAT_SHOWS) ? v -> {
                chooseCategory(r);
                return true;
            } : null);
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
