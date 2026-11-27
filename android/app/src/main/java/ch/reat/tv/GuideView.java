package ch.reat.tv;

import android.content.Context;
import android.content.res.Configuration;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.Rect;
import android.graphics.RectF;
import android.graphics.Typeface;
import android.text.TextPaint;
import android.text.TextUtils;
import android.util.AttributeSet;
import android.view.GestureDetector;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.View;

import androidx.annotation.NonNull;

import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Date;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * The TV guide as one drawn grid (channels down, time across), like the web UI's "Programm" tab. It handles the
 * D-pad itself instead of relying on Android's focus search, which jumps unpredictably between rows of blocks with
 * different lengths: the focus is (row, time). Left/Right go to the previous/next programme of the row, Up/Down to
 * the programme of the next row that runs at the same time, Rewind/Fast-forward move 3 hours, CH+/CH- a page.
 * On a phone it scrolls by dragging and a tap selects.
 */
public class GuideView extends View {
    public interface Listener {
        /** A programme (or, without guide data, null) was chosen with OK or a tap. */
        void onSelect(int row, Api.Channel channel, Api.Programme programme);

        /** Rows [fromRow, toRow) need data for [from, to). Called again only for spans not requested before. */
        void onNeedData(int fromRow, int toRow, long from, long to);
    }

    public static final int ROW_CHUNK = 60;               // /api/epg/guide takes at most 60 channels per call
    public static final long TIME_CHUNK = 12 * 3600;       // ... and at most 24 h; load in aligned 12 h blocks
    private static final long SLOT = 1800;                 // 30 min grid
    private static final long PAGE_TIME = 3 * 3600;

    private final float dp;
    private final Paint fill = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint stroke = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final TextPaint title = new TextPaint(Paint.ANTI_ALIAS_FLAG);
    private final TextPaint small = new TextPaint(Paint.ANTI_ALIAS_FLAG);
    private final TextPaint chanName = new TextPaint(Paint.ANTI_ALIAS_FLAG);
    private final TextPaint num = new TextPaint(Paint.ANTI_ALIAS_FLAG);
    private final RectF rf = new RectF();
    private final Rect src = new Rect();
    private final GestureDetector gestures;
    private final SimpleDateFormat dayFmt = new SimpleDateFormat("EEE d. MMM", Locale.getDefault());
    private final int cBg, cPanel, cPanel2, cLine, cLine2, cText, cMuted, cCyan, cCyanDim, cOnCyan, cLive, cNowBg, cSel;

    private List<Api.Channel> channels = new ArrayList<>();
    private final Map<String, List<Api.Programme>> data = new HashMap<>();
    private final Map<String, Boolean> requested = new HashMap<>();
    private java.util.Set<String> recorded = new java.util.HashSet<>();   // "channel id:start" of planned recordings
    private Listener listener;

    // geometry (px), set in onSizeChanged
    private float chanW, rowH, headH, pxPerSec;
    // viewport: left edge in unix seconds, top in px
    private double viewStart;
    private float scrollY;
    // focus
    private int focusRow;
    private long focusTime;
    private String playingId;

    public GuideView(Context ctx) {
        this(ctx, null);
    }

    public GuideView(Context ctx, AttributeSet attrs) {
        super(ctx, attrs);
        dp = getResources().getDisplayMetrics().density;
        setFocusable(true);
        setFocusableInTouchMode(true);
        cBg = ctx.getColor(R.color.bg);
        cPanel = ctx.getColor(R.color.panel);
        cPanel2 = ctx.getColor(R.color.panel2);
        cLine = ctx.getColor(R.color.line);
        cLine2 = ctx.getColor(R.color.line2);
        cText = ctx.getColor(R.color.text);
        cMuted = ctx.getColor(R.color.muted);
        cCyan = ctx.getColor(R.color.cyan);
        cCyanDim = ctx.getColor(R.color.cyan_dim);
        cOnCyan = ctx.getColor(R.color.on_cyan);
        cLive = ctx.getColor(R.color.live);
        cNowBg = 0xFF0D2A2C;                             // the web UI's .gp.now
        cSel = ctx.getColor(R.color.selected_bg);
        float sp = getResources().getDisplayMetrics().scaledDensity;
        title.setTextSize(15 * sp);
        title.setTypeface(Typeface.create(Typeface.DEFAULT, Typeface.BOLD));
        small.setTextSize(12 * sp);
        small.setTypeface(Typeface.MONOSPACE);
        chanName.setTextSize(15 * sp);
        num.setTextSize(12 * sp);
        num.setTypeface(Typeface.MONOSPACE);
        stroke.setStyle(Paint.Style.STROKE);
        long now = Fmt.nowSec();
        focusTime = now;
        viewStart = guideStart(now);
        gestures = new GestureDetector(ctx, new GestureDetector.SimpleOnGestureListener() {
            @Override
            public boolean onDown(@NonNull MotionEvent e) {
                return true;
            }

            @Override
            public boolean onScroll(MotionEvent e1, @NonNull MotionEvent e2, float dx, float dy) {
                viewStart = clampTime(viewStart + dx / pxPerSec);
                scrollY = clampScroll(scrollY + dy);
                requestVisible();
                invalidate();
                return true;
            }

            @Override
            public boolean onSingleTapUp(@NonNull MotionEvent e) {
                tap(e.getX(), e.getY());
                return true;
            }
        });
    }

    /** The web UI's guideStart: the half hour before the current one. */
    static long guideStart(long now) {
        return now - (now % SLOT) - SLOT;
    }

    public void setListener(Listener l) {
        listener = l;
    }

    public void setChannels(List<Api.Channel> list, String focusId, String playing) {
        channels = list;
        playingId = playing;
        focusRow = 0;
        if (focusId != null) for (int i = 0; i < list.size(); i++) if (list.get(i).id.equals(focusId)) { focusRow = i; break; }
        if (rowH > 0) ensureVisible();
        requestVisible();
        invalidate();
    }

    /** Merge loaded programmes; a programme that spans two 12 h blocks arrives twice. */
    public void addData(Map<String, List<Api.Programme>> got, List<String> ids) {
        for (String id : ids) {
            List<Api.Programme> have = data.get(id);
            List<Api.Programme> add = got.get(id);
            List<Api.Programme> merged = have == null ? new ArrayList<>() : new ArrayList<>(have);
            if (add != null) for (Api.Programme p : add) {
                boolean dup = false;
                for (Api.Programme q : merged) if (q.start == p.start) { dup = true; break; }
                if (!dup) merged.add(p);
            }
            Collections.sort(merged, (a, b) -> Long.compare(a.start, b.start));
            data.put(id, merged);
        }
        invalidate();
    }

    /** Programmes with a recording (scheduled, running or done) get a red dot, like REC. */
    public void setRecorded(java.util.Set<String> keys) {
        recorded = keys;
        invalidate();
    }

    public static String recKey(String cid, long start) {
        return cid + ":" + start;
    }

    /** A span failed to load: allow asking for it again. */
    public void forget(int rowChunk, long timeChunk) {
        requested.remove(rowChunk + ":" + timeChunk);
    }

    public int focusRow() {
        return focusRow;
    }

    // ---- geometry

    @Override
    protected void onSizeChanged(int w, int h, int ow, int oh) {
        super.onSizeChanged(w, h, ow, oh);
        boolean portrait = getResources().getConfiguration().orientation == Configuration.ORIENTATION_PORTRAIT;
        chanW = (portrait ? 112 : 230) * dp;
        rowH = (portrait ? 58 : 62) * dp;
        headH = 34 * dp;
        float hours = portrait ? 2f : 3f;
        pxPerSec = Math.max(1, w - chanW) / (hours * 3600f);
        ensureVisible();
        requestVisible();
    }

    private float x(double t) {
        return chanW + (float) ((t - viewStart) * pxPerSec);
    }

    private double viewEnd() {
        return viewStart + (getWidth() - chanW) / pxPerSec;
    }

    private double clampTime(double t) {
        long now = Fmt.nowSec();
        double lo = guideStart(now) - 6 * 3600, hi = now + 8 * 86400;
        return Math.max(lo, Math.min(hi, t));
    }

    private float clampScroll(float y) {
        float max = Math.max(0, channels.size() * rowH - (getHeight() - headH));
        return Math.max(0, Math.min(max, y));
    }

    private int visibleRows() {
        return Math.max(1, (int) ((getHeight() - headH) / rowH));
    }

    // ---- cells

    /** The cell of a row at time t: {start, stop, programme or null}. Gaps and rows without data get 30 min slots. */
    private Object[] cellAt(int row, long t) {
        List<Api.Programme> list = row >= 0 && row < channels.size() ? data.get(channels.get(row).id) : null;
        long slot = t - Math.floorMod(t, SLOT);
        long lo = slot, hi = slot + SLOT;
        if (list != null) {
            for (Api.Programme p : list) {
                long stop = p.stop > p.start ? p.stop : p.start + SLOT;
                if (p.start <= t && t < stop) return new Object[]{p.start, stop, p};
                if (stop <= t && stop > lo) lo = stop;
                if (p.start > t && p.start < hi) hi = p.start;
            }
        }
        return new Object[]{lo, hi, null};
    }

    private Object[] focusCell() {
        return cellAt(focusRow, focusTime);
    }

    // ---- keys

    @Override
    public boolean onKeyDown(int keyCode, KeyEvent event) {
        if (channels.isEmpty()) return super.onKeyDown(keyCode, event);
        Object[] cell = focusCell();
        long cs = (long) cell[0], ce = (long) cell[1];
        switch (keyCode) {
            case KeyEvent.KEYCODE_DPAD_RIGHT:
                focusTime = (long) clampTime(ce);
                break;
            case KeyEvent.KEYCODE_DPAD_LEFT: {
                Object[] prev = cellAt(focusRow, cs - 1);
                focusTime = (long) clampTime((long) prev[0]);
                break;
            }
            case KeyEvent.KEYCODE_DPAD_UP:
                if (focusRow == 0) return super.onKeyDown(keyCode, event);   // let focus leave to the header
                focusTime = anchor(cs, ce);
                focusRow--;
                break;
            case KeyEvent.KEYCODE_DPAD_DOWN:
                if (focusRow >= channels.size() - 1) return true;
                focusTime = anchor(cs, ce);
                focusRow++;
                break;
            case KeyEvent.KEYCODE_CHANNEL_UP:
            case KeyEvent.KEYCODE_PAGE_UP:
                focusRow = Math.max(0, focusRow - visibleRows());
                break;
            case KeyEvent.KEYCODE_CHANNEL_DOWN:
            case KeyEvent.KEYCODE_PAGE_DOWN:
                focusRow = Math.min(channels.size() - 1, focusRow + visibleRows());
                break;
            case KeyEvent.KEYCODE_MEDIA_FAST_FORWARD:
            case KeyEvent.KEYCODE_MEDIA_NEXT:
                focusTime = (long) clampTime(focusTime + PAGE_TIME);
                viewStart = clampTime(viewStart + PAGE_TIME);
                break;
            case KeyEvent.KEYCODE_MEDIA_REWIND:
            case KeyEvent.KEYCODE_MEDIA_PREVIOUS:
                focusTime = (long) clampTime(focusTime - PAGE_TIME);
                viewStart = clampTime(viewStart - PAGE_TIME);
                break;
            case KeyEvent.KEYCODE_DPAD_CENTER:
            case KeyEvent.KEYCODE_ENTER:
            case KeyEvent.KEYCODE_NUMPAD_ENTER:
                select();
                return true;
            default:
                return super.onKeyDown(keyCode, event);
        }
        ensureVisible();
        requestVisible();
        invalidate();
        return true;
    }

    /**
     * The time Up/Down carry to the next row: the focus time as long as it lies in the current cell (so passing a
     * long film does not drag the focus back to its start), never before the left edge of the screen.
     */
    private long anchor(long cs, long ce) {
        long t = focusTime >= cs && focusTime < ce ? focusTime : cs;
        return Math.max(t, (long) Math.ceil(viewStart));
    }

    private void select() {
        if (listener == null || channels.isEmpty()) return;
        listener.onSelect(focusRow, channels.get(focusRow), (Api.Programme) focusCell()[2]);
    }

    /** Jump back to the current time on the focused channel. */
    public void goNow() {
        long now = Fmt.nowSec();
        focusTime = now;
        viewStart = guideStart(now);
        ensureVisible();
        requestVisible();
        invalidate();
    }

    /** Scroll so the focused row and the start of the focused cell are on screen. */
    private void ensureVisible() {
        if (rowH <= 0 || pxPerSec <= 0) return;
        float top = focusRow * rowH, avail = getHeight() - headH;
        if (top < scrollY) scrollY = top;
        else if (top + rowH > scrollY + avail) scrollY = top + rowH - avail;
        scrollY = clampScroll(scrollY);
        Object[] cell = focusCell();
        long cs = (long) cell[0], ce = (long) cell[1];
        double end = viewEnd();
        if (ce <= viewStart || cs < viewStart && focusTime < viewStart) {
            viewStart = cs - Math.floorMod(cs, SLOT);                        // went left past the edge
        } else if (cs >= end - SLOT / 2.0) {
            viewStart = cs - Math.floorMod(cs, SLOT) - SLOT;                 // went right past the edge
        }
        viewStart = clampTime(viewStart);
    }

    /** Ask for the data of the visible rows and time (in 60-row, 12 h blocks). */
    private void requestVisible() {
        if (listener == null || channels.isEmpty() || rowH <= 0) return;
        int first = Math.max(0, (int) (scrollY / rowH));
        int last = Math.min(channels.size() - 1, first + visibleRows() + 1);
        long t0 = (long) Math.floor(viewStart / TIME_CHUNK) * TIME_CHUNK;
        long t1 = (long) Math.floor(viewEnd() / TIME_CHUNK) * TIME_CHUNK;
        for (int rc = first / ROW_CHUNK; rc <= last / ROW_CHUNK; rc++) {
            for (long tc = t0; tc <= t1; tc += TIME_CHUNK) {
                String key = rc + ":" + tc;
                if (requested.containsKey(key)) continue;
                requested.put(key, true);
                listener.onNeedData(rc * ROW_CHUNK, Math.min(channels.size(), (rc + 1) * ROW_CHUNK), tc, tc + TIME_CHUNK);
            }
        }
    }

    // ---- touch

    @Override
    public boolean onTouchEvent(MotionEvent e) {
        return gestures.onTouchEvent(e) || super.onTouchEvent(e);
    }

    private void tap(float px, float py) {
        if (py < headH || channels.isEmpty()) return;
        int row = (int) ((py - headH + scrollY) / rowH);
        if (row < 0 || row >= channels.size()) return;
        focusRow = row;
        focusTime = px < chanW ? Fmt.nowSec() : (long) (viewStart + (px - chanW) / pxPerSec);
        invalidate();
        select();
    }

    // ---- drawing

    @Override
    protected void onDraw(@NonNull Canvas c) {
        int w = getWidth(), h = getHeight();
        c.drawColor(cBg);
        if (channels.isEmpty() || rowH <= 0) return;
        long now = Fmt.nowSec();
        double end = viewEnd();

        // rows
        int first = Math.max(0, (int) (scrollY / rowH));
        int last = Math.min(channels.size() - 1, (int) ((scrollY + h - headH) / rowH));
        c.save();
        c.clipRect(0, headH, w, h);
        for (int r = first; r <= last; r++) {
            float top = headH + r * rowH - scrollY;
            drawRow(c, r, top, now, end);
        }
        c.restore();

        // header: day and time ticks
        fill.setColor(cPanel);
        c.drawRect(0, 0, w, headH, fill);
        fill.setColor(cLine2);
        c.drawRect(0, headH - dp, w, headH, fill);
        small.setColor(cCyan);
        String day = dayFmt.format(new Date((long) Math.max(viewStart, 0) * 1000));
        c.drawText(day, 10 * dp, headH / 2 + small.getTextSize() / 3, small);
        c.save();
        c.clipRect(chanW, 0, w, headH);
        long t = (long) viewStart - Math.floorMod((long) viewStart, SLOT);
        for (; t < end + SLOT; t += SLOT) {
            float xx = x(t);
            fill.setColor(cLine2);
            c.drawRect(xx, headH * 0.6f, xx + dp, headH, fill);
            small.setColor(t % 3600 == 0 ? cText : cMuted);
            c.drawText(Fmt.hm(t), xx + 5 * dp, headH / 2 + small.getTextSize() / 3, small);
        }
        c.restore();

        // now line over header and grid
        if (now >= viewStart && now < end) {
            float xx = x(now);
            fill.setColor(cLive);
            c.drawRect(xx - dp, 0, xx + dp, h, fill);
            c.drawCircle(xx, headH - 3 * dp, 4 * dp, fill);
        }
    }

    private void drawRow(Canvas c, int r, float top, long now, double end) {
        Api.Channel ch = channels.get(r);
        int w = getWidth();
        boolean focusedRow = r == focusRow && isFocused();
        // grid lines and the background of the playing channel (web UI: .grow.on-here .gline)
        if (ch.id.equals(playingId)) {
            fill.setColor(0xFF0B1A1D);
            c.drawRect(chanW, top, w, top + rowH, fill);
        }
        fill.setColor(cLine);
        c.drawRect(chanW, top + rowH - dp, w, top + rowH, fill);
        long t = (long) viewStart - Math.floorMod((long) viewStart, SLOT);
        for (; t < end + SLOT; t += SLOT) {
            if (t % 3600 != 0) continue;
            float xx = x(t);
            c.drawRect(xx, top, xx + dp, top + rowH, fill);
        }

        // programmes
        c.save();
        c.clipRect(chanW, top, w, top + rowH);
        List<Api.Programme> list = data.get(ch.id);
        Object[] fc = focusedRow ? focusCell() : null;
        boolean drewFocus = false;
        if (list != null) {
            for (Api.Programme p : list) {
                long stop = p.stop > p.start ? p.stop : p.start + SLOT;
                if (stop <= viewStart || p.start >= end) continue;
                boolean foc = fc != null && fc[2] == p;
                drewFocus |= foc;
                drawBlock(c, p.start, stop, p.title, Fmt.range(p), top, foc, p.start <= now && now < stop);
                if (recorded.contains(recKey(ch.id, p.start))) {
                    float rx = Math.min(x(stop), getWidth()) - 10 * dp;
                    if (rx > chanW + 10 * dp) {
                        fill.setColor(cLive);
                        c.drawCircle(rx, top + 13 * dp, 4.5f * dp, fill);
                    }
                }
            }
            if (list.isEmpty() && fc == null) {
                small.setColor(cMuted);
                c.drawText(getContext().getString(R.string.guide_nodata), chanW + 12 * dp, top + rowH / 2 + small.getTextSize() / 3, small);
            }
        }
        if (fc != null && !drewFocus) {                // a gap or a row without data: show the focus as a slot
            String label = list == null ? "…" : getContext().getString(R.string.guide_nodata);
            drawBlock(c, (long) fc[0], (long) fc[1], label, "", top, true, false);
        }
        c.restore();

        // channel cell
        fill.setColor(cPanel);
        c.drawRect(0, top, chanW, top + rowH, fill);
        fill.setColor(cLine2);
        c.drawRect(chanW - dp, top, chanW, top + rowH, fill);
        fill.setColor(cLine);
        c.drawRect(0, top + rowH - dp, chanW, top + rowH, fill);
        if (r == focusRow) {
            fill.setColor(cCyan);
            c.drawRect(0, top, 3 * dp, top + rowH, fill);
        } else if (ch.id.equals(playingId)) {
            fill.setColor(cCyanDim);
            c.drawRect(0, top, 3 * dp, top + rowH, fill);
        }
        boolean portrait = chanW < 150 * dp;
        float xx = 10 * dp;
        if (!portrait) {
            num.setColor(cMuted);
            c.drawText(Fmt.num(r), xx, top + rowH / 2 + num.getTextSize() / 3, num);
            xx += num.measureText("000") + 8 * dp;
        }
        float lw = (portrait ? 40 : 56) * dp, lh = 32 * dp, ly = top + (rowH - lh) / 2;
        Bitmap logo = LogoLoader.peek(ch.logo, this::invalidate);
        if (logo != null) {
            float s = Math.min(lw / logo.getWidth(), lh / logo.getHeight());
            float bw = logo.getWidth() * s, bh = logo.getHeight() * s;
            src.set(0, 0, logo.getWidth(), logo.getHeight());
            rf.set(xx + (lw - bw) / 2, ly + (lh - bh) / 2, xx + (lw + bw) / 2, ly + (lh + bh) / 2);
            fill.setAlpha(ch.offline ? 110 : 255);
            c.drawBitmap(logo, src, rf, fill);
            fill.setAlpha(255);
        }
        xx += lw + 8 * dp;
        chanName.setColor(ch.offline ? cMuted : cText);
        float avail = chanW - xx - 8 * dp;
        if (avail > 20 * dp) {
            CharSequence name = TextUtils.ellipsize(ch.name, chanName, avail, TextUtils.TruncateAt.END);
            c.drawText(name, 0, name.length(), xx, top + rowH / 2 + chanName.getTextSize() / 3, chanName);
        }
    }

    private void drawBlock(Canvas c, long start, long stop, String text, String time, float top, boolean focus, boolean running) {
        float l = x(start) + dp, r = x(stop) - dp;
        rf.set(l, top + 4 * dp, r, top + rowH - 4 * dp);
        fill.setColor(focus ? cCyan : running ? cNowBg : cPanel2);
        c.drawRoundRect(rf, 2 * dp, 2 * dp, fill);
        stroke.setStrokeWidth(dp);
        stroke.setColor(focus ? cCyan : running ? cCyan : cLine2);
        c.drawRoundRect(rf, 2 * dp, 2 * dp, stroke);
        float tl = Math.max(l, chanW) + 8 * dp;            // keep the text readable when the start is scrolled off
        float avail = r - tl - 6 * dp;
        if (avail < 12 * dp) return;
        title.setColor(focus ? cOnCyan : cText);
        CharSequence tt = TextUtils.ellipsize(text, title, avail, TextUtils.TruncateAt.END);
        boolean twoLines = !time.isEmpty();
        float ty = twoLines ? top + rowH / 2 - 2 * dp : top + rowH / 2 + title.getTextSize() / 3;
        c.drawText(tt, 0, tt.length(), tl, ty, title);
        if (twoLines) {
            small.setColor(focus ? cOnCyan : running ? cLive : cMuted);
            CharSequence st = TextUtils.ellipsize(time, small, avail, TextUtils.TruncateAt.END);
            c.drawText(st, 0, st.length(), tl, ty + small.getTextSize() + 3 * dp, small);
        }
    }

    @Override
    protected void onFocusChanged(boolean gain, int direction, Rect previous) {
        super.onFocusChanged(gain, direction, previous);
        invalidate();
    }
}
