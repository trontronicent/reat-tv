package ch.reat.tv;

import android.app.Activity;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;
import android.view.KeyEvent;
import android.view.View;
import android.view.WindowManager;
import android.widget.ProgressBar;
import android.widget.TextView;

import androidx.annotation.NonNull;
import androidx.media3.common.MediaItem;
import androidx.media3.common.MimeTypes;
import androidx.media3.common.PlaybackException;
import androidx.media3.common.PlaybackParameters;
import androidx.media3.common.Player;
import androidx.media3.datasource.DefaultHttpDataSource;
import androidx.media3.datasource.HttpDataSource;
import androidx.media3.exoplayer.DefaultLoadControl;
import androidx.media3.exoplayer.ExoPlayer;
import androidx.media3.exoplayer.source.ProgressiveMediaSource;
import androidx.media3.ui.PlayerView;

import java.util.Locale;

/**
 * The PC's screen and sound for viewers (/screen.ts: an endless MPEG-TS stream, about 1 s behind the PC).
 * A small buffer absorbs Wi-Fi hiccups; when it grows (after a hiccup the stream catches up in a burst), playback
 * runs slightly faster until the delay is back to normal, so it doesn't add up over an evening. Up/Down make the
 * picture smaller or larger (TVs crop the edges: overscan), remembered per device. Back leaves.
 */
public class ScreenActivity extends Activity {
    private static final String TAG = "ReatTV";
    private static final int MIN_BUFFER_MS = 1000, MAX_BUFFER_MS = 3000, START_MS = 500, AFTER_STALL_MS = 1000;
    /** Above this much buffered, catch up at CATCH_UP speed; back to 1.0 below SETTLED_MS. */
    private static final long BEHIND_MS = 1600, SETTLED_MS = 900;
    private static final float CATCH_UP = 1.06f;
    private static final int SCALE_MIN = 80, SCALE_MAX = 100;

    private final Handler main = new Handler(Looper.getMainLooper());
    private final Reconnect reconnect = new Reconnect();
    private NetGuard netGuard;
    private boolean reconnecting;
    private ExoPlayer player;
    private PlayerView view;
    private ProgressBar spinner;
    private TextView message;
    private boolean catchingUp;
    private int tickCount;
    private int scale;
    private final Runnable hideMessage = () -> message.setVisibility(View.GONE);

    private final Runnable retry = this::start;
    private final Runnable ticker = new Runnable() {
        @Override
        public void run() {
            tick();
            main.postDelayed(this, 500);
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
        view = findViewById(R.id.player_view);
        spinner = findViewById(R.id.spinner);
        message = findViewById(R.id.message);
        findViewById(R.id.info_bar).setVisibility(View.GONE);
        scale = Repo.screenScale(this);
        applyScale();
    }

    @Override
    protected void onStart() {
        super.onStart();
        if (Repo.base == null) {
            finish();
            return;
        }
        if (netGuard == null) {
            netGuard = new NetGuard(this, true, () -> {
                if (player != null && reconnecting) {
                    Log.i(TAG, "SCREEN network recovered, reconnecting immediately");
                    reconnect.reset();
                    main.removeCallbacks(retry);
                    start();
                }
            });
        }
        netGuard.start();
        DefaultHttpDataSource.Factory http = new DefaultHttpDataSource.Factory()
                .setUserAgent(Api.USER_AGENT)
                .setConnectTimeoutMs(8_000)
                .setReadTimeoutMs(10_000);
        DefaultLoadControl load = new DefaultLoadControl.Builder()
                .setBufferDurationsMs(MIN_BUFFER_MS, MAX_BUFFER_MS, START_MS, AFTER_STALL_MS)
                .build();
        player = new ExoPlayer.Builder(this)
                .setMediaSourceFactory(new ProgressiveMediaSource.Factory(http))
                .setLoadControl(load)
                .build();
        player.addListener(new Player.Listener() {
            @Override
            public void onPlayerError(@NonNull PlaybackException error) {
                failed(error);
            }

            @Override
            public void onPlaybackStateChanged(int state) {
                if (state == Player.STATE_READY) {
                    reconnect.reset();
                    reconnecting = false;
                    spinner.setVisibility(View.GONE);
                    message.setVisibility(View.GONE);
                } else if (state == Player.STATE_BUFFERING) {
                    spinner.setVisibility(View.VISIBLE);
                } else if (state == Player.STATE_ENDED) {          // the helper or ffmpeg stopped: connect again
                    failed(null);
                }
            }
        });
        view.setPlayer(player);
        start();
        main.post(ticker);
    }

    @Override
    protected void onStop() {
        super.onStop();
        if (netGuard != null) netGuard.stop();
        reconnecting = false;
        main.removeCallbacksAndMessages(null);
        if (player != null) {
            player.release();       // closes the connection: the PC stops capturing
            player = null;
        }
    }

    private void start() {
        if (player == null) return;
        String url = Repo.base + "/screen.ts";
        Log.i(TAG, "SCREEN " + url + " attempt=" + reconnect.attempt());
        spinner.setVisibility(View.VISIBLE);
        catchingUp = false;
        player.setPlaybackParameters(PlaybackParameters.DEFAULT);
        player.setMediaItem(new MediaItem.Builder().setUri(Uri.parse(url)).setMimeType(MimeTypes.VIDEO_MP2T).build());
        player.prepare();
        player.play();
    }

    private void failed(PlaybackException error) {
        reconnecting = true;
        int code = httpStatus(error);
        Log.w(TAG, "SCREEN error http=" + code + " " + (error != null ? error.getErrorCodeName() + " " + error.getMessage() : "ended"));
        main.removeCallbacks(retry);
        if (code == 503 || code == 404) {           // the helper doesn't run on the PC (or an older server)
            show(getString(R.string.screen_off));
            main.postDelayed(retry, 10_000);        // keep looking: it may be started on the PC now
            return;
        }
        if (code == 409) {
            show(getString(R.string.screen_busy));
            main.postDelayed(retry, 10_000);
            return;
        }
        long delay = reconnect.next();
        if (delay < 0) {
            reconnect.reset();
            delay = 10_000;
        }
        String text = getString(R.string.screen_reconnecting, delay / 1000);
        if (error != null) {
            text = text + "\n" + PlaybackErrors.describe(this, error);
        }
        show(text);
        main.postDelayed(retry, delay);
    }

    private void applyScale() {
        view.setScaleX(scale / 100f);
        view.setScaleY(scale / 100f);
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent e) {
        int code = e.getKeyCode();
        boolean up = code == KeyEvent.KEYCODE_DPAD_UP || code == KeyEvent.KEYCODE_CHANNEL_UP;
        boolean down = code == KeyEvent.KEYCODE_DPAD_DOWN || code == KeyEvent.KEYCODE_CHANNEL_DOWN;
        if (!up && !down) return super.dispatchKeyEvent(e);
        if (e.getAction() == KeyEvent.ACTION_DOWN) {
            scale = Math.max(SCALE_MIN, Math.min(SCALE_MAX, scale + (up ? 1 : -1)));
            Repo.saveScreenScale(this, scale);
            applyScale();
            spinner.setVisibility(View.GONE);
            message.setText(getString(R.string.screen_scale, scale));
            message.setVisibility(View.VISIBLE);
            main.removeCallbacks(hideMessage);
            main.postDelayed(hideMessage, 2000);
        }
        return true;
    }

    private void show(String text) {
        main.removeCallbacks(hideMessage);
        spinner.setVisibility(View.GONE);
        message.setText(text);
        message.setVisibility(View.VISIBLE);
    }

    private static int httpStatus(PlaybackException e) {
        for (Throwable t = e; t != null; t = t.getCause()) {
            if (t instanceof HttpDataSource.InvalidResponseCodeException) {
                return ((HttpDataSource.InvalidResponseCodeException) t).responseCode;
            }
        }
        return 0;
    }

    /** Keeps the delay short: after a hiccup the stream arrives in a burst and would stay that far behind. */
    private void tick() {
        if (player == null || player.getPlaybackState() != Player.STATE_READY) return;
        long buf = player.getTotalBufferedDuration();
        if (!catchingUp && buf > BEHIND_MS) {
            catchingUp = true;
            player.setPlaybackParameters(new PlaybackParameters(CATCH_UP));
        } else if (catchingUp && buf < SETTLED_MS) {
            catchingUp = false;
            player.setPlaybackParameters(PlaybackParameters.DEFAULT);
        }
        if (++tickCount % 10 == 0) {
            Log.i(TAG, String.format(Locale.ROOT, "SCREEN_TICK buf=%d speed=%.2f dropped=%d", buf,
                    player.getPlaybackParameters().speed,
                    player.getVideoDecoderCounters() != null ? player.getVideoDecoderCounters().droppedBufferCount : -1));
        }
    }
}
