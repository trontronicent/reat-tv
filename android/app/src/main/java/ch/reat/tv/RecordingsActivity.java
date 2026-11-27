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
import android.widget.TextView;
import android.widget.Toast;

import androidx.annotation.NonNull;
import androidx.recyclerview.widget.LinearLayoutManager;
import androidx.recyclerview.widget.RecyclerView;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * The server's recordings (/api/dvr/recordings). Finished ones play as MP4 in VodActivity; running and scheduled
 * ones are listed with their state. Deleting stays in the web app.
 */
public class RecordingsActivity extends Activity {
    private static final String TAG = "ReatTV";

    private final ExecutorService io = Executors.newSingleThreadExecutor();
    private final Handler main = new Handler(Looper.getMainLooper());
    private RecyclerView list;
    private TextView message;
    private final Adapter adapter = new Adapter();
    private String focusId;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_recordings);
        LogoLoader.init(this);
        list = findViewById(R.id.list);
        message = findViewById(R.id.message);
        list.setLayoutManager(new LinearLayoutManager(this));
        list.setItemAnimator(null);
        list.setAdapter(adapter);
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

    private void fill(List<Api.Recording> recs) {
        List<Api.Recording> sorted = new ArrayList<>(recs);
        Collections.sort(sorted, (a, b) -> {
            int ra = rank(a), rb = rank(b);
            if (ra != rb) return Integer.compare(ra, rb);
            return ra == 2 ? Long.compare(a.start, b.start) : Long.compare(b.start, a.start);
        });
        Log.i(TAG, "recordings: " + sorted.size());
        adapter.items = sorted;
        adapter.notifyDataSetChanged();
        if (sorted.isEmpty()) {
            show(getString(R.string.rec_empty));
            return;
        }
        message.setVisibility(View.GONE);
        list.setVisibility(View.VISIBLE);
        int pos = 0;
        for (int i = 0; i < sorted.size(); i++) if (sorted.get(i).id.equals(focusId)) { pos = i; break; }
        int p = pos;
        list.scrollToPosition(p);
        list.post(() -> {
            RecyclerView.ViewHolder h = list.findViewHolderForAdapterPosition(p);
            if (h != null) h.itemView.requestFocus();
        });
    }

    private void show(String text) {
        message.setText(text);
        message.setVisibility(View.VISIBLE);
        list.setVisibility(View.INVISIBLE);
    }

    private void open(Api.Recording r) {
        focusId = r.id;
        if (!r.playable()) {
            Toast.makeText(this, r.error.isEmpty() ? getString(R.string.rec_not_ready) : r.error, Toast.LENGTH_LONG).show();
            return;
        }
        Intent i = new Intent(this, VodActivity.class);
        i.putExtra(VodActivity.EXTRA_ID, r.id);
        i.putExtra(VodActivity.EXTRA_TITLE, r.title);
        i.putExtra(VodActivity.EXTRA_SUB, r.channelName + "  ·  " + Fmt.day(r.start) + "  " + Fmt.hm(r.start));
        startActivity(i);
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
        List<Api.Recording> items = new ArrayList<>();

        @NonNull
        @Override
        public Holder onCreateViewHolder(@NonNull ViewGroup parent, int viewType) {
            return new Holder(LayoutInflater.from(parent.getContext()).inflate(R.layout.item_recording, parent, false));
        }

        @Override
        public void onBindViewHolder(@NonNull Holder h, int position) {
            Api.Recording r = items.get(position);
            Api.Channel ch = Repo.byId(r.channelId);
            h.title.setText(r.title);
            String name = r.channelName.isEmpty() && ch != null ? ch.name : r.channelName;
            h.sub.setText(name + "  ·  " + Fmt.day(r.start) + "  " + Fmt.hm(r.start) + "–" + Fmt.hm(r.stop));
            h.state.setText(stateText(r));
            h.state.setTextColor(stateColor(r));
            h.itemView.setAlpha(r.playable() ? 1f : 0.7f);
            LogoLoader.load(h.logo, ch != null ? ch.logo : "");
            h.itemView.setOnClickListener(v -> open(r));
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
