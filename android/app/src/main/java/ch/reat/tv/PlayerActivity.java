package ch.reat.tv;

import android.app.Activity;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.util.Log;
import android.view.GestureDetector;
import android.view.KeyEvent;
import android.view.MotionEvent;
import android.view.View;
import android.view.WindowManager;
import android.widget.ImageView;
import android.widget.ProgressBar;
import android.widget.TextView;

import androidx.annotation.NonNull;
import androidx.media3.common.C;
import androidx.media3.common.Format;
import androidx.media3.common.MediaItem;
import androidx.media3.common.MimeTypes;
import androidx.media3.common.PlaybackException;
import androidx.media3.common.Player;
import androidx.media3.common.Timeline;
import androidx.media3.datasource.DataSource;
import androidx.media3.datasource.DataSpec;
import androidx.media3.datasource.DefaultHttpDataSource;
import androidx.media3.datasource.HttpDataSource;
import androidx.media3.datasource.TransferListener;
import androidx.media3.exoplayer.DecoderCounters;
import androidx.media3.exoplayer.DecoderReuseEvaluation;
import androidx.media3.exoplayer.DefaultLoadControl;
import androidx.media3.exoplayer.ExoPlayer;
import androidx.media3.exoplayer.analytics.AnalyticsListener;
import androidx.media3.exoplayer.hls.HlsMediaSource;
import androidx.media3.exoplayer.source.LoadEventInfo;
import androidx.media3.exoplayer.source.MediaLoadData;
import androidx.media3.exoplayer.upstream.DefaultLoadErrorHandlingPolicy;
import androidx.media3.exoplayer.upstream.LoadErrorHandlingPolicy;
import androidx.media3.ui.PlayerView;

import java.io.IOException;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Full-screen live player (Media3/ExoPlayer) for /stream/{id}.m3u8?t=box. Up/Down (and CH+/CH-) switch channels
 * within the list that was open, OK shows the info bar, Back returns to the list.
 *
 * Diagnostics go to logcat under tag "ReatTV": STALL / SEEK / DISCONTINUITY / JUMP events and a TICK line per
 * second with the playback position, how far it advanced against the wall clock, buffer, live offset and frames.
 */
public class PlayerActivity extends Activity {
    public static final String EXTRA_INDEX = "index";
    private static final String TAG = "ReatTV";
    private static final long ZAP_DELAY_MS = 700;
    private static final long INFO_MS = 5000;
    private static final long EPG_REFRESH_MS = 60_000;
    /**
     * Buffer before playback starts. The server answers the first playlist only once 3 segments (6 s) exist and
     * starts the player 6 s behind live (#EXT-X-START), so up to 6 s are downloadable at once: waiting for 4.5 s
     * costs only the download (LAN), not wall time, and a cold encoder that is briefly slower than real time no
     * longer drains a 2.5 s start buffer (ExoPlayer's default). Above ~6 s the player would wait for new segments.
     */
    private static final int START_BUFFER_MS = 4500;

    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService epgIo = Executors.newSingleThreadExecutor();
    private ExoPlayer player;
    private PlayerView playerView;
    private ProgressBar spinner, infoProgress;
    private TextView message, infoNum, infoName, infoNow, infoNext, infoClock;
    private ImageView infoLogo;
    private View infoBar;
    private GestureDetector gestures;

    private int index;          // playing
    private int pendingIndex;   // shown in the info bar while zapping
    /** Server gone (restart, Wi-Fi): retry for Reconnect.WINDOW_MS, then wait for OK. */
    private final Reconnect reconnect = new Reconnect();
    private NetGuard netGuard;
    private boolean reconnecting;
    private boolean gaveUp;
    private long lastLiveEdgeJumpMs;
    private long lastEpgRefreshMs;
    private boolean epgRefreshing;

    // ---- stats of the current channel
    private String statCh = "";
    private long startWall, firstFrameWall;
    private int stalls, seeks, discontinuities, jumps;
    private long dropped;
    private boolean wasReady, stalling;
    private long stallStart, stallTotalMs;
    private long lastPp = C.TIME_UNSET, lastWall;
    private boolean lastSteady;
    private long lastRendered;

    private final Runnable retry = this::restart;
    private final Runnable hideInfo = () -> infoBar.setVisibility(View.GONE);
    private final Runnable doZap = () -> {
        if (pendingIndex != index) play(pendingIndex);
    };
    private final Runnable ticker = new Runnable() {
        @Override
        public void run() {
            tick();
            main.postDelayed(this, 1000);
        }
    };

    @Override
    protected void attachBaseContext(android.content.Context newBase) {
        super.attachBaseContext(Repo.wrapLocale(newBase));
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        setContentView(R.layout.activity_player);
        playerView = findViewById(R.id.player_view);
        spinner = findViewById(R.id.spinner);
        message = findViewById(R.id.message);
        infoBar = findViewById(R.id.info_bar);
        infoNum = findViewById(R.id.info_num);
        infoName = findViewById(R.id.info_name);
        infoNow = findViewById(R.id.info_now);
        infoNext = findViewById(R.id.info_next);
        infoClock = findViewById(R.id.info_clock);
        infoLogo = findViewById(R.id.info_logo);
        infoProgress = findViewById(R.id.info_progress);

        index = savedInstanceState != null ? savedInstanceState.getInt(EXTRA_INDEX)
                : getIntent().getIntExtra(EXTRA_INDEX, 0);
        pendingIndex = index;

        gestures = new GestureDetector(this, new GestureDetector.SimpleOnGestureListener() {
            @Override
            public boolean onSingleTapConfirmed(@NonNull MotionEvent e) {
                toggleInfo();
                return true;
            }

            @Override
            public boolean onFling(MotionEvent e1, @NonNull MotionEvent e2, float vx, float vy) {
                if (Math.abs(vy) > Math.abs(vx) && Math.abs(vy) > 800) {
                    zap(vy < 0 ? 1 : -1);    // swipe up: next channel
                    return true;
                }
                return false;
            }
        });
        findViewById(R.id.root).setOnTouchListener((v, ev) -> gestures.onTouchEvent(ev) || true);
    }

    @Override
    protected void onSaveInstanceState(@NonNull Bundle out) {
        super.onSaveInstanceState(out);
        out.putInt(EXTRA_INDEX, index);
    }

    @Override
    protected void onStart() {
        super.onStart();
        if (Repo.base == null || Repo.zapList.isEmpty()) {
            finish();
            return;
        }
        if (netGuard == null) {
            netGuard = new NetGuard(this, true, () -> {
                if (player != null && (reconnecting || gaveUp)) {
                    Log.i(TAG, "LIVE network recovered, reconnecting immediately");
                    gaveUp = false;
                    reconnect.reset();
                    main.removeCallbacks(retry);
                    restart();
                }
            });
        }
        netGuard.start();
        createPlayer();
        play(index);
        main.post(ticker);
        refreshEpgIfStale(null, Fmt.nowSec());
    }

    @Override
    protected void onStop() {
        super.onStop();
        if (netGuard != null) netGuard.stop();
        main.removeCallbacksAndMessages(null);
        reconnecting = false;
        summary("stop");
        if (player != null) {
            player.release();
            player = null;
        }
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        epgIo.shutdownNow();
    }

    // ---- player

    private void createPlayer() {
        // /stream/{id}.m3u8?t=box holds the request until 3 segments exist (up to 40 s on cold start), while
        // /tx/ segments and media playlists must fail fast (10 s) so a dead Wi-Fi socket doesn't outlast the HLS window.
        DefaultHttpDataSource.Factory startHttp = new DefaultHttpDataSource.Factory()
                .setUserAgent(Api.USER_AGENT)
                .setConnectTimeoutMs(8_000)
                .setReadTimeoutMs(45_000)
                .setAllowCrossProtocolRedirects(true);
        DefaultHttpDataSource.Factory segHttp = new DefaultHttpDataSource.Factory()
                .setUserAgent(Api.USER_AGENT)
                .setConnectTimeoutMs(5_000)
                .setReadTimeoutMs(10_000)
                .setAllowCrossProtocolRedirects(true);
        DataSource.Factory routingHttp = () -> new RoutingHttpDataSource(startHttp.createDataSource(), segHttp.createDataSource());
        LoadErrorHandlingPolicy errorPolicy = new DefaultLoadErrorHandlingPolicy(6) {
            @Override
            public long getRetryDelayMsFor(@NonNull LoadErrorInfo info) {
                if (info.exception instanceof HttpDataSource.InvalidResponseCodeException) {
                    int code = ((HttpDataSource.InvalidResponseCodeException) info.exception).responseCode;
                    if (code == 404 || code == 410 || code == 403) return C.TIME_UNSET;
                }
                return Math.min((long) info.errorCount * 1000L, 4000L);
            }
        };
        DefaultLoadControl load = new DefaultLoadControl.Builder()
                .setBufferDurationsMs(
                        Math.max(START_BUFFER_MS, DefaultLoadControl.DEFAULT_MIN_BUFFER_MS),
                        60_000,
                        START_BUFFER_MS,
                        DefaultLoadControl.DEFAULT_BUFFER_FOR_PLAYBACK_AFTER_REBUFFER_MS)
                .build();
        player = new ExoPlayer.Builder(this)
                .setMediaSourceFactory(new HlsMediaSource.Factory(routingHttp).setLoadErrorHandlingPolicy(errorPolicy))
                .setLoadControl(load)
                .build();
        player.addAnalyticsListener(new Stats());
        player.addListener(new Player.Listener() {
            @Override
            public void onPlayerError(@NonNull PlaybackException error) {
                handleError(error);
            }
        });
        playerView.setPlayer(player);
    }

    /** Routes cold-start /stream/ requests to a long-timeout source and /tx/ segments to a fast-timeout source. */
    private static final class RoutingHttpDataSource implements DataSource {
        private final DataSource startSrc, segSrc;
        private DataSource active;

        RoutingHttpDataSource(DataSource startSrc, DataSource segSrc) {
            this.startSrc = startSrc;
            this.segSrc = segSrc;
        }

        @Override
        public void addTransferListener(@NonNull TransferListener listener) {
            startSrc.addTransferListener(listener);
            segSrc.addTransferListener(listener);
        }

        @Override
        public long open(@NonNull DataSpec spec) throws IOException {
            String path = spec.uri.getPath();
            active = (path != null && path.startsWith("/stream/")) ? startSrc : segSrc;
            return active.open(spec);
        }

        @Override
        public int read(@NonNull byte[] buffer, int offset, int length) throws IOException {
            return active.read(buffer, offset, length);
        }

        @Override
        public Uri getUri() {
            return active != null ? active.getUri() : null;
        }

        @Override
        public Map<String, List<String>> getResponseHeaders() {
            return active != null ? active.getResponseHeaders() : java.util.Collections.emptyMap();
        }

        @Override
        public void close() throws IOException {
            if (active != null) active.close();
        }
    }

    private List<Api.Channel> chans() {
        return Repo.zapList;
    }

    private void play(int i) {
        List<Api.Channel> list = chans();
        if (list.isEmpty() || player == null) return;
        i = ((i % list.size()) + list.size()) % list.size();
        summary("zap");
        index = pendingIndex = i;
        reconnect.reset();
        reconnecting = false;
        gaveUp = false;
        main.removeCallbacks(retry);
        Api.Channel c = list.get(i);
        resetStats(c);
        Repo.saveLastChannel(this, c.id);
        String url = Api.streamUrl(Repo.base, c.id);
        Log.i(TAG, "PLAY ch=" + c.id + " name=\"" + c.name + "\" url=" + url);
        message.setVisibility(View.GONE);
        spinner.setVisibility(View.VISIBLE);
        showInfo(i);
        player.setMediaItem(item(url));
        player.prepare();
        player.play();
    }

    private void handleError(PlaybackException error) {
        Api.Channel c = current();
        Log.w(TAG, "ERROR ch=" + (c != null ? c.id : "?") + " code=" + error.getErrorCodeName() + " msg=" + error.getMessage()
                + (error.getCause() != null ? " cause=" + error.getCause() : ""));
        if (player == null) return;
        if (error.errorCode == PlaybackException.ERROR_CODE_BEHIND_LIVE_WINDOW) {
            player.seekToDefaultPosition();
            player.prepare();
            return;
        }
        // A 404 on a single rolled-off /tx/ segment (not a gone session) recovers fastest by jumping to live edge.
        if (error.getCause() instanceof HttpDataSource.InvalidResponseCodeException) {
            HttpDataSource.InvalidResponseCodeException httpErr =
                    (HttpDataSource.InvalidResponseCodeException) error.getCause();
            String path = httpErr.dataSpec.uri.getPath();
            long now = SystemClock.elapsedRealtime();
            if (httpErr.responseCode == 404 && path != null && path.contains("/seg")
                    && now - lastLiveEdgeJumpMs > 10_000) {
                lastLiveEdgeJumpMs = now;
                Log.i(TAG, "LIVE segment 404 (" + path + "), jumping to live edge");
                player.seekToDefaultPosition();
                player.prepare();
                player.play();
                return;
            }
        }
        reconnecting = true;
        long delay = reconnect.next();
        main.removeCallbacks(retry);
        if (delay >= 0) {
            spinner.setVisibility(View.VISIBLE);
            message.setText(getString(R.string.reconnecting, PlaybackErrors.describe(this, error), reconnect.attempt(), delay / 1000,
                    reconnect.secondsLeft() / 60 + 1));
            message.setVisibility(View.VISIBLE);
            main.postDelayed(retry, delay);
        } else {
            gaveUp = true;
            Log.w(TAG, "RECONNECT gave up ch=" + (c != null ? c.id : "?") + " after " + reconnect.attempt() + " attempts");
            spinner.setVisibility(View.GONE);
            message.setText(getString(R.string.play_error, PlaybackErrors.describe(this, error)) + "\n" + getString(R.string.press_ok_retry));
            message.setVisibility(View.VISIBLE);
        }
    }

    /**
     * Starts the channel again from its master playlist. Re-preparing the old item is not enough after a server
     * restart: the media playlists of the old session (/tx/{id}/media*.m3u8) are gone (404) until a new
     * /stream/{id}.m3u8 request starts the channel again.
     */
    private void restart() {
        Api.Channel c = current();
        if (player == null || c == null || Repo.base == null) return;
        Log.i(TAG, "RECONNECT ch=" + c.id + " attempt=" + reconnect.attempt());
        spinner.setVisibility(View.VISIBLE);
        player.setMediaItem(item(Api.streamUrl(Repo.base, c.id)));
        player.prepare();
        player.play();
    }

    private static MediaItem item(String url) {
        return new MediaItem.Builder().setUri(Uri.parse(url)).setMimeType(MimeTypes.APPLICATION_M3U8).build();
    }

    private Api.Channel current() {
        List<Api.Channel> list = chans();
        return index >= 0 && index < list.size() ? list.get(index) : null;
    }

    // ---- zapping & info bar

    private void zap(int delta) {
        List<Api.Channel> list = chans();
        if (list.size() < 2) return;
        pendingIndex = ((pendingIndex + delta) % list.size() + list.size()) % list.size();
        showInfo(pendingIndex);
        main.removeCallbacks(doZap);
        main.postDelayed(doZap, ZAP_DELAY_MS);
    }

    private void showInfo(int i) {
        List<Api.Channel> list = chans();
        if (i < 0 || i >= list.size()) return;
        Api.Channel c = list.get(i);
        renderInfo(i);
        infoBar.setVisibility(View.VISIBLE);
        main.removeCallbacks(hideInfo);
        main.postDelayed(hideInfo, INFO_MS);
        refreshEpgIfStale(Repo.now.get(c.id), Fmt.nowSec());
    }

    private void renderInfo(int i) {
        List<Api.Channel> list = chans();
        if (i < 0 || i >= list.size()) return;
        Api.Channel c = list.get(i);
        infoNum.setText(Fmt.num(i));
        infoName.setText(c.name);
        infoClock.setText(Fmt.clock());
        LogoLoader.load(infoLogo, c.logo);
        Api.NowNext nn = Repo.now.get(c.id);
        long now = Fmt.nowSec();
        Api.Programme cur = nn != null ? nn.now : null;
        Api.Programme nxt = nn != null ? nn.next : null;
        if (cur != null && cur.stop > 0 && cur.stop <= now) {
            if (nxt != null && nxt.start <= now && (nxt.stop == 0 || nxt.stop > now)) {
                cur = nxt;
                nxt = null;
            } else {
                cur = null;
            }
        }
        if (cur != null) {
            infoNow.setText(Fmt.range(cur) + "  " + cur.title);
            int pr = cur.progress(now);
            infoProgress.setVisibility(pr >= 0 ? View.VISIBLE : View.INVISIBLE);
            infoProgress.setProgress(Math.max(pr, 0));
        } else {
            infoNow.setText(R.string.no_epg);
            infoProgress.setVisibility(View.INVISIBLE);
        }
        if (nxt != null) {
            infoNext.setVisibility(View.VISIBLE);
            infoNext.setText(getString(R.string.next_title, Fmt.hm(nxt.start) + "  " + nxt.title));
        } else {
            infoNext.setVisibility(View.GONE);
        }
    }

    private void refreshEpgIfStale(Api.NowNext current, long nowSec) {
        String base = Repo.base;
        if (base == null || epgRefreshing) return;
        boolean expired = current == null || current.now == null
                || (current.now.stop > 0 && current.now.stop <= nowSec);
        if (!expired && SystemClock.elapsedRealtime() - lastEpgRefreshMs < EPG_REFRESH_MS) return;
        epgRefreshing = true;
        epgIo.execute(() -> {
            try {
                Map<String, Api.NowNext> fresh = Api.epgNow(base);
                main.post(() -> {
                    epgRefreshing = false;
                    lastEpgRefreshMs = SystemClock.elapsedRealtime();
                    Repo.now = fresh;
                    if (infoBar.getVisibility() == View.VISIBLE) renderInfo(pendingIndex);
                });
            } catch (Exception e) {
                Log.w(TAG, "epg refresh failed: " + e);
                main.post(() -> epgRefreshing = false);
            }
        });
    }

    private void toggleInfo() {
        if (infoBar.getVisibility() == View.VISIBLE) {
            main.removeCallbacks(hideInfo);
            infoBar.setVisibility(View.GONE);
        } else {
            showInfo(index);
        }
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent event) {
        int code = event.getKeyCode();
        if (event.getAction() != KeyEvent.ACTION_DOWN) {
            return isOurKey(code) || super.dispatchKeyEvent(event);
        }
        switch (code) {
            case KeyEvent.KEYCODE_DPAD_UP:          // up in the list = the channel above
            case KeyEvent.KEYCODE_CHANNEL_DOWN:
                zap(-1);
                return true;
            case KeyEvent.KEYCODE_DPAD_DOWN:
            case KeyEvent.KEYCODE_CHANNEL_UP:       // CH+ = next number
                zap(1);
                return true;
            case KeyEvent.KEYCODE_DPAD_CENTER:
            case KeyEvent.KEYCODE_ENTER:
            case KeyEvent.KEYCODE_NUMPAD_ENTER:
                if (gaveUp) {                       // the retry window is over: OK tries again
                    gaveUp = false;
                    reconnect.reset();
                    message.setVisibility(View.GONE);
                    restart();
                    return true;
                }
                toggleInfo();
                return true;
            case KeyEvent.KEYCODE_INFO:
            case KeyEvent.KEYCODE_DPAD_LEFT:
            case KeyEvent.KEYCODE_DPAD_RIGHT:
                toggleInfo();
                return true;
            default:
                return super.dispatchKeyEvent(event);
        }
    }

    private static boolean isOurKey(int code) {
        switch (code) {
            case KeyEvent.KEYCODE_DPAD_UP:
            case KeyEvent.KEYCODE_DPAD_DOWN:
            case KeyEvent.KEYCODE_CHANNEL_UP:
            case KeyEvent.KEYCODE_CHANNEL_DOWN:
            case KeyEvent.KEYCODE_DPAD_CENTER:
            case KeyEvent.KEYCODE_ENTER:
            case KeyEvent.KEYCODE_NUMPAD_ENTER:
            case KeyEvent.KEYCODE_INFO:
            case KeyEvent.KEYCODE_DPAD_LEFT:
            case KeyEvent.KEYCODE_DPAD_RIGHT:
                return true;
            default:
                return false;
        }
    }

    // ---- diagnostics

    private void resetStats(Api.Channel c) {
        statCh = c.id;
        startWall = SystemClock.elapsedRealtime();
        firstFrameWall = 0;
        stalls = seeks = discontinuities = jumps = 0;
        dropped = 0;
        wasReady = stalling = false;
        stallTotalMs = 0;
        lastPp = C.TIME_UNSET;
        lastSteady = false;
        lastRendered = 0;
    }

    private void summary(String why) {
        if (statCh.isEmpty()) return;
        long dur = SystemClock.elapsedRealtime() - startWall;
        Log.i(TAG, String.format(Locale.ROOT,
                "SUMMARY ch=%s why=%s dur=%.1fs firstFrame=%s stalls=%d stallMs=%d seeks=%d discontinuities=%d jumps=%d dropped=%d",
                statCh, why, dur / 1000.0, firstFrameWall > 0 ? (firstFrameWall - startWall) + "ms" : "none",
                stalls, stallTotalMs, seeks, discontinuities, jumps, dropped));
        statCh = "";
    }

    /** Position within the period: unlike getCurrentPosition() it doesn't move when the live window slides. */
    private long periodPositionMs() {
        Timeline tl = player.getCurrentTimeline();
        if (tl.isEmpty()) return C.TIME_UNSET;
        Timeline.Window w = tl.getWindow(player.getCurrentMediaItemIndex(), new Timeline.Window());
        return player.getCurrentPosition() + w.getPositionInFirstPeriodMs();
    }

    private void tick() {
        if (player == null || statCh.isEmpty()) return;
        long wall = SystemClock.elapsedRealtime();
        long pp = periodPositionMs();
        int state = player.getPlaybackState();
        boolean playing = player.isPlaying();
        DecoderCounters vc = player.getVideoDecoderCounters();
        long rendered = 0;
        if (vc != null) {
            vc.ensureUpdated();
            rendered = vc.renderedOutputBufferCount;
        }
        long frames = rendered - lastRendered;
        lastRendered = rendered;
        float speed = player.getPlaybackParameters().speed;
        long dpp = lastPp == C.TIME_UNSET || pp == C.TIME_UNSET ? 0 : pp - lastPp;
        long dwall = wall - lastWall;
        boolean steady = playing && state == Player.STATE_READY;
        if (lastSteady && steady && lastPp != C.TIME_UNSET && pp != C.TIME_UNSET) {   // a whole second of playback
            long expected = Math.round(dwall * speed);
            if (Math.abs(dpp - expected) > 300) {
                jumps++;
                Log.w(TAG, "JUMP ch=" + statCh + " dpp=" + dpp + " expected=" + expected);
            }
        }
        lastSteady = steady;
        lastPp = pp;
        lastWall = wall;
        long live = player.getCurrentLiveOffset();
        Log.i(TAG, String.format(Locale.ROOT,
                "TICK ch=%s st=%s playing=%b pp=%d dpp=%d dwall=%d buf=%d live=%s spd=%.3f frames=%d stalls=%d seeks=%d jumps=%d dropped=%d",
                statCh, stateName(state), playing, pp, dpp, dwall, player.getTotalBufferedDuration(),
                live == C.TIME_UNSET ? "-" : String.valueOf(live), speed, frames, stalls, seeks, jumps, dropped));
    }

    private static String stateName(int s) {
        switch (s) {
            case Player.STATE_IDLE: return "IDLE";
            case Player.STATE_BUFFERING: return "BUFFERING";
            case Player.STATE_READY: return "READY";
            case Player.STATE_ENDED: return "ENDED";
            default: return String.valueOf(s);
        }
    }

    private static String reasonName(int r) {
        switch (r) {
            case Player.DISCONTINUITY_REASON_AUTO_TRANSITION: return "AUTO_TRANSITION";
            case Player.DISCONTINUITY_REASON_SEEK: return "SEEK";
            case Player.DISCONTINUITY_REASON_SEEK_ADJUSTMENT: return "SEEK_ADJUSTMENT";
            case Player.DISCONTINUITY_REASON_SKIP: return "SKIP";
            case Player.DISCONTINUITY_REASON_REMOVE: return "REMOVE";
            case Player.DISCONTINUITY_REASON_INTERNAL: return "INTERNAL";
            default: return String.valueOf(r);
        }
    }

    private final class Stats implements AnalyticsListener {
        @Override
        public void onPlaybackStateChanged(@NonNull EventTime t, int state) {
            long now = SystemClock.elapsedRealtime();
            if (state == Player.STATE_BUFFERING && wasReady && !stalling) {
                stalls++;
                stalling = true;
                stallStart = now;
                Log.w(TAG, "STALL #" + stalls + " ch=" + statCh + " buf=" + (player != null ? player.getTotalBufferedDuration() : -1));
            } else if (state == Player.STATE_READY) {
                if (stalling) {
                    long d = now - stallStart;
                    stallTotalMs += d;
                    Log.w(TAG, "STALL_END ch=" + statCh + " ms=" + d);
                    stalling = false;
                }
                if (!wasReady) Log.i(TAG, "READY ch=" + statCh + " after " + (now - startWall) + "ms");
                wasReady = true;
                reconnect.reset();
                reconnecting = false;
                gaveUp = false;
                spinner.setVisibility(View.GONE);
                message.setVisibility(View.GONE);
            }
            if (state == Player.STATE_BUFFERING) spinner.setVisibility(View.VISIBLE);
            Log.i(TAG, "STATE ch=" + statCh + " " + stateName(state));
        }

        @Override
        public void onPositionDiscontinuity(@NonNull EventTime t, @NonNull Player.PositionInfo oldPos,
                                            @NonNull Player.PositionInfo newPos, int reason) {
            if (reason == Player.DISCONTINUITY_REASON_SEEK || reason == Player.DISCONTINUITY_REASON_SEEK_ADJUSTMENT) {
                seeks++;
            } else {
                discontinuities++;
            }
            lastPp = C.TIME_UNSET;          // don't count the seek itself as a jump
            Log.w(TAG, "DISCONTINUITY ch=" + statCh + " reason=" + reasonName(reason)
                    + " from=" + oldPos.positionMs + " to=" + newPos.positionMs);
        }

        @Override
        public void onDroppedVideoFrames(@NonNull EventTime t, int count, long elapsedMs) {
            dropped += count;
            Log.w(TAG, "DROPPED ch=" + statCh + " frames=" + count + " in " + elapsedMs + "ms");
        }

        @Override
        public void onRenderedFirstFrame(@NonNull EventTime t, @NonNull Object output, long renderTimeMs) {
            if (firstFrameWall == 0) {
                firstFrameWall = SystemClock.elapsedRealtime();
                Log.i(TAG, "FIRST_FRAME ch=" + statCh + " after " + (firstFrameWall - startWall) + "ms");
            }
        }

        @Override
        public void onVideoInputFormatChanged(@NonNull EventTime t, @NonNull Format f, DecoderReuseEvaluation e) {
            Log.i(TAG, "VIDEO ch=" + statCh + " " + f.sampleMimeType + " " + f.codecs + " " + f.width + "x" + f.height
                    + " fps=" + f.frameRate + " bitrate=" + f.bitrate + " container=" + f.containerMimeType);
        }

        @Override
        public void onAudioInputFormatChanged(@NonNull EventTime t, @NonNull Format f, DecoderReuseEvaluation e) {
            Log.i(TAG, "AUDIO ch=" + statCh + " " + f.sampleMimeType + " " + f.codecs + " " + f.sampleRate + "Hz ch="
                    + f.channelCount + " container=" + f.containerMimeType);
        }

        @Override
        public void onAudioUnderrun(@NonNull EventTime t, int bufferSize, long bufferSizeMs, long elapsedSinceLastFeedMs) {
            Log.w(TAG, "AUDIO_UNDERRUN ch=" + statCh + " bufferMs=" + bufferSizeMs + " sinceFeed=" + elapsedSinceLastFeedMs);
        }

        @Override
        public void onLoadError(@NonNull EventTime t, @NonNull LoadEventInfo info, @NonNull MediaLoadData data,
                                @NonNull IOException error, boolean wasCanceled) {
            Log.w(TAG, "LOAD_ERROR ch=" + statCh + " uri=" + info.uri + " err=" + error);
        }
    }
}
