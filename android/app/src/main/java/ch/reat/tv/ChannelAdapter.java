package ch.reat.tv;

import android.view.LayoutInflater;
import android.view.View;
import android.view.ViewGroup;
import android.widget.ImageView;
import android.widget.ProgressBar;
import android.widget.TextView;

import androidx.annotation.NonNull;
import androidx.recyclerview.widget.RecyclerView;

import java.util.ArrayList;
import java.util.List;

final class ChannelAdapter extends RecyclerView.Adapter<ChannelAdapter.VH> {
    interface Listener {
        void onPlay(int position);
        void onFocus(int position);
    }

    private final Listener listener;
    private List<Api.Channel> items = new ArrayList<>();
    private String playingId;

    ChannelAdapter(Listener listener) {
        this.listener = listener;
        setHasStableIds(true);
    }

    void setItems(List<Api.Channel> list) {
        items = list;
        notifyDataSetChanged();
    }

    void setPlaying(String id) {
        playingId = id;
        notifyDataSetChanged();
    }

    List<Api.Channel> items() {
        return items;
    }

    @Override
    public long getItemId(int position) {
        return items.get(position).id.hashCode();
    }

    @Override
    public int getItemCount() {
        return items.size();
    }

    @NonNull
    @Override
    public VH onCreateViewHolder(@NonNull ViewGroup parent, int viewType) {
        View v = LayoutInflater.from(parent.getContext()).inflate(R.layout.item_channel, parent, false);
        VH h = new VH(v);
        v.setOnClickListener(x -> {
            int p = h.getBindingAdapterPosition();
            if (p != RecyclerView.NO_POSITION) listener.onPlay(p);
        });
        v.setOnLongClickListener(x -> {          // touch: show the guide of this channel in the side panel
            int p = h.getBindingAdapterPosition();
            if (p != RecyclerView.NO_POSITION) listener.onFocus(p);
            return true;
        });
        v.setOnFocusChangeListener((x, has) -> {
            int p = h.getBindingAdapterPosition();
            if (has && p != RecyclerView.NO_POSITION) listener.onFocus(p);
        });
        return h;
    }

    @Override
    public void onBindViewHolder(@NonNull VH h, int position) {
        Api.Channel c = items.get(position);
        h.num.setText(Fmt.num(position));
        h.name.setText(c.name);
        LogoLoader.load(h.logo, c.logo);
        String badge = c.offline ? h.itemView.getContext().getString(R.string.offline) : (c.res != null ? c.res : "");
        h.badge.setText(badge);
        h.itemView.setActivated(c.id.equals(playingId));
        h.itemView.setAlpha(c.offline ? 0.55f : 1f);

        Api.NowNext nn = Repo.now.get(c.id);
        long now = Fmt.nowSec();
        if (nn != null && nn.now != null) {
            h.now.setText(Fmt.range(nn.now) + "  " + nn.now.title);
            int pr = nn.now.progress(now);
            h.progress.setVisibility(pr >= 0 ? View.VISIBLE : View.INVISIBLE);
            h.progress.setProgress(Math.max(pr, 0));
        } else {
            h.now.setText(R.string.no_epg);
            h.progress.setVisibility(View.INVISIBLE);
        }
        if (nn != null && nn.next != null) {
            h.next.setVisibility(View.VISIBLE);
            h.next.setText(Fmt.hm(nn.next.start) + "  " + nn.next.title);
        } else {
            h.next.setVisibility(View.GONE);
        }
    }

    static final class VH extends RecyclerView.ViewHolder {
        final TextView num, name, badge, now, next;
        final ImageView logo;
        final ProgressBar progress;

        VH(View v) {
            super(v);
            num = v.findViewById(R.id.num);
            name = v.findViewById(R.id.name);
            badge = v.findViewById(R.id.badge);
            now = v.findViewById(R.id.now);
            next = v.findViewById(R.id.next);
            logo = v.findViewById(R.id.logo);
            progress = v.findViewById(R.id.progress);
        }
    }
}
