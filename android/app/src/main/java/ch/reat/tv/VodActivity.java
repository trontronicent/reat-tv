package ch.reat.tv;

import android.app.Activity;
import android.os.Bundle;
import android.util.Log;
import android.view.KeyEvent;
import android.view.View;
import android.view.WindowManager;
import android.widget.TextView;

import androidx.annotation.NonNull;
import androidx.media3.common.C;
import androidx.media3.common.MediaItem;
import androidx.media3.common.PlaybackException;
import androidx.media3.common.Player;
import androidx.media3.datasource.DefaultHttpDataSource;
import androidx.media3.datasource.HttpDataSource;
import androidx.media3.exoplayer.DefaultLoadControl;
import androidx.media3.exoplayer.ExoPlayer;
import androidx.media3.exoplayer.analytics.AnalyticsListener;
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory;
import androidx.media3.exoplayer.source.LoadEventInfo;
import androidx.media3.exoplayer.source.MediaLoadData;
import androidx.media3.exoplayer.upstream.DefaultLoadErrorHandlingPolicy;
import androidx.media3.exoplayer.upstream.LoadErrorHandlingPolicy;
import androidx.media3.ui.PlayerView;

import java.io.IOException;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Plays a finished recording (/recordings/{id}.mp4, seekable via range requests). D-pad: Left/Right seek 10 s
 * (held: faster), Rewind/Fast-forward 1 min, OK or Play/Pause pauses, Back returns. Resumes where it was left.
 */
public class VodActivity extends Activity {
    public static final String EXTRA_ID = "id", EXTRA_TITLE = "title", EXTRA_SUB = "sub", EXTRA_LIVE = "live";
    private static final String TAG = "ReatTV";
    private static final long STEP_MS = 10_000, BIG_STEP_MS = 60_000;

    private ExoPlayer player;
    private PlayerView view;
    private TextView message, skipAd;
    private AdTimeOverlay adOverlay;
    private String id;
    private boolean live;
    private boolean loadingNext;
    private final android.os.Handler main = new android.os.Handler(android.os.Looper.getMainLooper());
    private final ExecutorService io = Executors.newSingleThreadExecutor();
    private final Reconnect reconnect = new Reconnect();
    private NetGuard netGuard;
    private boolean gaveUp;
    private boolean reconnecting;
    private long lastGoodPosMs;
    private long lastSaveWallMs;
    private List<Api.AdBreak> ads = Collections.emptyList();
    private Api.AdBreak activeAd;
    private final Runnable adTicker = new Runnable() {
        @Override
        public void run() {
            updateSkipAd();
            trackProgress();
            main.postDelayed(this, 500);
        }
    };
    private final Runnable retry = () -> {
        if (player != null) {
            Log.i(TAG, "VOD reconnect attempt=" + reconnect.attempt() + " pos=" + lastGoodPosMs);
            if (!live && lastGoodPosMs > 0 && player.getCurrentPosition() <= 0) {
                player.seekTo(lastGoodPosMs);
            }
            player.prepare();
            player.setPlayWhenReady(true);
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
        setContentView(R.layout.activity_vod);
        view = findViewById(R.id.player_view);
        message = findViewById(R.id.message);
        skipAd = findViewById(R.id.skip_ad);
        adOverlay = view.findViewById(R.id.ad_time_overlay);
        skipAd.setOnClickListener(v -> skipCurrentAd());
        id = getIntent().getStringExtra(EXTRA_ID);
        live = getIntent().getBooleanExtra(EXTRA_LIVE, false);
        ((TextView) findViewById(R.id.vod_title)).setText(getIntent().getStringExtra(EXTRA_TITLE));
        ((TextView) findViewById(R.id.vod_sub)).setText(getIntent().getStringExtra(EXTRA_SUB));
        View top = findViewById(R.id.vod_top);
        view.setControllerVisibilityListener((PlayerView.ControllerVisibilityListener) v -> {
            top.setVisibility(v);
            if (adOverlay != null) adOverlay.setVisibility(v);
        });
        if (Repo.base == null || id == null) finish();
    }

    @Override
    protected void onStart() {
        super.onStart();
        if (Repo.base == null || id == null) return;
        if (netGuard == null) {
            netGuard = new NetGuard(this, true, () -> {
                if (player != null && (reconnecting || gaveUp)) {
                    Log.i(TAG, "VOD network recovered, retrying immediately");
                    gaveUp = false;
                    reconnect.reset();
                    main.removeCallbacks(retry);
                    retry.run();
                }
            });
        }
        netGuard.start();
        DefaultHttpDataSource.Factory http = new DefaultHttpDataSource.Factory()
                .setUserAgent(Api.USER_AGENT)
                .setConnectTimeoutMs(5_000)
                .setReadTimeoutMs(8_000)
                .setAllowCrossProtocolRedirects(true);
        // Large ahead buffer (up to 3 min) + 30 s back buffer: absorbs short Wi-Fi drops and server restarts
        // silently without interrupting playback.
        DefaultLoadControl loadControl = new DefaultLoadControl.Builder()
                .setBufferDurationsMs(
                        live ? 15_000 : 60_000,
                        live ? 60_000 : 180_000,
                        2_000,
                        4_000)
                .setBackBuffer(30_000, true)
                .build();
        LoadErrorHandlingPolicy errorPolicy = new DefaultLoadErrorHandlingPolicy(12) {
            @Override
            public long getRetryDelayMsFor(@NonNull LoadErrorInfo info) {
                if (info.exception instanceof HttpDataSource.InvalidResponseCodeException) {
                    int code = ((HttpDataSource.InvalidResponseCodeException) info.exception).responseCode;
                    if (code == 404 || code == 410 || code == 403) return C.TIME_UNSET;
                }
                return Math.min((long) info.errorCount * 1000L, 5000L);
            }
        };
        player = new ExoPlayer.Builder(this)
                .setMediaSourceFactory(new DefaultMediaSourceFactory(http).setLoadErrorHandlingPolicy(errorPolicy))
                .setLoadControl(loadControl)
                .setSeekBackIncrementMs(STEP_MS)
                .setSeekForwardIncrementMs(STEP_MS)
                .build();
        player.addAnalyticsListener(new AnalyticsListener() {
            @Override
            public void onLoadError(@NonNull EventTime eventTime, @NonNull LoadEventInfo loadEventInfo,
                                    @NonNull MediaLoadData mediaLoadData, @NonNull IOException error, boolean wasCanceled) {
                if (!wasCanceled) {
                    Log.w(TAG, "VOD loadError uri=" + loadEventInfo.uri + " err=" + error);
                }
            }
        });
        player.addListener(new Player.Listener() {
            @Override
            public void onPlayerError(@NonNull PlaybackException error) {
                Log.w(TAG, "VOD error " + error.getErrorCodeName() + ": " + error.getMessage()
                        + (error.getCause() != null ? " cause=" + error.getCause() : ""));
                persistResumeNow();
                reconnecting = true;
                // server restart or Wi-Fi drop: prepare() again keeps the position, so it continues where it broke
                long delay = reconnect.next();
                main.removeCallbacks(retry);
                if (delay >= 0) {
                    message.setText(getString(R.string.reconnecting, PlaybackErrors.describe(VodActivity.this, error), reconnect.attempt(),
                            delay / 1000, reconnect.secondsLeft() / 60 + 1));
                    main.postDelayed(retry, delay);
                } else {
                    gaveUp = true;
                    message.setText(getString(R.string.play_error, PlaybackErrors.describe(VodActivity.this, error)) + "\n"
                            + getString(R.string.press_ok_retry));
                }
                message.setVisibility(View.VISIBLE);
            }

            @Override
            public void onPlaybackStateChanged(int state) {
                if (state == Player.STATE_READY) {
                    message.setVisibility(View.GONE);
                    reconnect.reset();
                    reconnecting = false;
                    gaveUp = false;
                    if (adOverlay != null) adOverlay.setAds(ads, player.getDuration());
                }
                if (state == Player.STATE_ENDED) {
                    lastGoodPosMs = 0;
                    Repo.saveResume(VodActivity.this, id, 0);
                    playNextEpisode();
                }
            }
        });
        view.setPlayer(player);
        // still recording: its HLS event playlist, from the start (0) and seekable up to now; done: the MP4
        loadingNext = false;
        lastGoodPosMs = live ? 0 : Repo.resume(this, id);
        lastSaveWallMs = 0;
        String url = live ? Api.recordingLiveUrl(Repo.base, id) : Api.recordingUrl(Repo.base, id);
        Log.i(TAG, "VOD " + url + " resume=" + lastGoodPosMs);
        player.setMediaItem(MediaItem.fromUri(url), lastGoodPosMs);
        player.prepare();
        player.setPlayWhenReady(true);
        if (!live) {
            loadAds();
        }
        main.post(adTicker);
    }

    @Override
    protected void onStop() {
        super.onStop();
        if (netGuard != null) netGuard.stop();
        main.removeCallbacks(adTicker);
        main.removeCallbacks(retry);
        reconnect.reset();
        reconnecting = false;
        gaveUp = false;
        if (player != null) {
            persistResumeNow();
            player.release();
            player = null;
        }
    }

    private void trackProgress() {
        if (player == null || live) return;
        long pos = player.getCurrentPosition();
        if (pos > 0 && player.getPlaybackState() == Player.STATE_READY) {
            lastGoodPosMs = pos;
            long now = android.os.SystemClock.elapsedRealtime();
            if (now - lastSaveWallMs >= 10_000) {
                lastSaveWallMs = now;
                persistResumeNow();
            }
        }
    }

    private void persistResumeNow() {
        if (live || id == null) return;
        long pos = player != null && player.getCurrentPosition() > 0 ? player.getCurrentPosition() : lastGoodPosMs;
        long dur = player != null ? player.getDuration() : 0;
        if (pos <= 0) return;
        boolean nearEnd = dur > 0 && dur - pos < 60_000;
        Repo.saveResume(this, id, nearEnd ? 0 : pos);
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        io.shutdownNow();
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent e) {
        if (player == null || e.getAction() != KeyEvent.ACTION_DOWN) return super.dispatchKeyEvent(e);
        long step = e.getRepeatCount() > 5 ? 30_000 : STEP_MS;
        switch (e.getKeyCode()) {
            case KeyEvent.KEYCODE_DPAD_LEFT:
                seekBy(-step);
                return true;
            case KeyEvent.KEYCODE_DPAD_RIGHT:
                seekBy(step);
                return true;
            case KeyEvent.KEYCODE_MEDIA_REWIND:
                seekBy(-BIG_STEP_MS);
                return true;
            case KeyEvent.KEYCODE_MEDIA_FAST_FORWARD:
                seekBy(BIG_STEP_MS);
                return true;
            case KeyEvent.KEYCODE_DPAD_CENTER:
            case KeyEvent.KEYCODE_ENTER:
                if (activeAd != null && !gaveUp) {
                    skipCurrentAd();
                    return true;
                }
                // fall through
            case KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE:
            case KeyEvent.KEYCODE_SPACE:
                if (gaveUp) {                       // the retry window is over: OK tries again
                    gaveUp = false;
                    reconnect.reset();
                    message.setVisibility(View.GONE);
                    retry.run();
                    return true;
                }
                player.setPlayWhenReady(!player.getPlayWhenReady());
                view.showController();
                return true;
            case KeyEvent.KEYCODE_MEDIA_PLAY:
                player.setPlayWhenReady(true);
                view.showController();
                return true;
            case KeyEvent.KEYCODE_MEDIA_PAUSE:
                player.setPlayWhenReady(false);
                view.showController();
                return true;
            case KeyEvent.KEYCODE_DPAD_UP:
            case KeyEvent.KEYCODE_DPAD_DOWN:
            case KeyEvent.KEYCODE_INFO:
                view.showController();
                return true;
            default:
                return super.dispatchKeyEvent(e);
        }
    }

    private void seekBy(long ms) {
        long dur = player.getDuration();
        long to = Math.max(0, player.getCurrentPosition() + ms);
        if (dur > 0) to = Math.min(to, dur - 1000);
        player.seekTo(to);
        view.showController();
        updateSkipAd();
    }

    private void loadAds() {
        String base = Repo.base, recId = id;
        if (base == null || recId == null) return;
        io.execute(() -> {
            try {
                Api.Recording r = Api.recording(base, recId);
                main.post(() -> {
                    ads = r.ads;
                    if (adOverlay != null && player != null) adOverlay.setAds(ads, player.getDuration());
                    updateSkipAd();
                });
            } catch (Exception e) {
                Log.w(TAG, "ads fetch failed: " + e);
            }
        });
    }

    private void updateSkipAd() {
        if (player == null || ads.isEmpty()) {
            activeAd = null;
            skipAd.setVisibility(View.GONE);
            return;
        }
        long pos = player.getCurrentPosition();
        Api.AdBreak found = null;
        for (Api.AdBreak a : ads) {
            if (pos >= a.startMs && pos < a.endMs - 1000) {
                found = a;
                break;
            }
        }
        activeAd = found;
        skipAd.setVisibility(found != null ? View.VISIBLE : View.GONE);
    }

    private void skipCurrentAd() {
        if (player == null || activeAd == null) return;
        player.seekTo(activeAd.endMs);
        activeAd = null;
        skipAd.setVisibility(View.GONE);
    }

    private void playNextEpisode() {
        String base = Repo.base, curId = id;
        if (base == null || curId == null || loadingNext) return;
        loadingNext = true;
        io.execute(() -> {
            try {
                Api.Recording next = Api.nextRecording(base, curId);
                main.post(() -> {
                    loadingNext = false;
                    if (player == null || !curId.equals(id) || next == null || !next.playable()) return;
                    startRecording(next);
                });
            } catch (Exception e) {
                Log.w(TAG, "next recording fetch failed: " + e);
                main.post(() -> loadingNext = false);
            }
        });
    }

    private void startRecording(Api.Recording r) {
        id = r.id;
        live = r.live();
        boolean isShow = !r.seriesId.isEmpty() || "show".equals(r.mediaType);
        String name = r.subTitle.isEmpty() ? r.title : r.subTitle;
        String epTitle = r.epLabel.isEmpty() ? name : r.epLabel + "  " + name;
        ((TextView) findViewById(R.id.vod_title)).setText(isShow ? epTitle : r.title);
        ((TextView) findViewById(R.id.vod_sub)).setText((isShow && !r.seriesTitle.isEmpty() ? r.seriesTitle + "  ·  " : "")
                + r.channelName + "  ·  " + Fmt.day(r.start) + "  " + Fmt.hm(r.start));
        ads = Collections.emptyList();
        activeAd = null;
        skipAd.setVisibility(View.GONE);
        if (adOverlay != null) adOverlay.setAds(ads, 0);
        reconnect.reset();
        reconnecting = false;
        gaveUp = false;
        lastGoodPosMs = live ? 0 : Repo.resume(this, id);
        lastSaveWallMs = 0;
        message.setVisibility(View.GONE);
        String url = live ? Api.recordingLiveUrl(Repo.base, id) : Api.recordingUrl(Repo.base, id);
        Log.i(TAG, "VOD next " + url);
        player.setMediaItem(MediaItem.fromUri(url), lastGoodPosMs);
        player.prepare();
        player.setPlayWhenReady(true);
        view.showController();
        main.removeCallbacks(adTicker);
        if (!live) {
            loadAds();
        }
        main.post(adTicker);
    }
}
