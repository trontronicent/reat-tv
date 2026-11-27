package ch.reat.tv;

import android.app.Activity;
import android.os.Bundle;
import android.util.Log;
import android.view.KeyEvent;
import android.view.View;
import android.view.WindowManager;
import android.widget.TextView;

import androidx.annotation.NonNull;
import androidx.media3.common.MediaItem;
import androidx.media3.common.PlaybackException;
import androidx.media3.common.Player;
import androidx.media3.datasource.DefaultHttpDataSource;
import androidx.media3.exoplayer.ExoPlayer;
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory;
import androidx.media3.ui.PlayerView;

/**
 * Plays a finished recording (/recordings/{id}.mp4, seekable via range requests). D-pad: Left/Right seek 10 s
 * (held: faster), Rewind/Fast-forward 1 min, OK or Play/Pause pauses, Back returns. Resumes where it was left.
 */
public class VodActivity extends Activity {
    public static final String EXTRA_ID = "id", EXTRA_TITLE = "title", EXTRA_SUB = "sub";
    private static final String TAG = "ReatTV";
    private static final long STEP_MS = 10_000, BIG_STEP_MS = 60_000;

    private ExoPlayer player;
    private PlayerView view;
    private TextView message;
    private String id;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        setContentView(R.layout.activity_vod);
        view = findViewById(R.id.player_view);
        message = findViewById(R.id.message);
        id = getIntent().getStringExtra(EXTRA_ID);
        ((TextView) findViewById(R.id.vod_title)).setText(getIntent().getStringExtra(EXTRA_TITLE));
        ((TextView) findViewById(R.id.vod_sub)).setText(getIntent().getStringExtra(EXTRA_SUB));
        View top = findViewById(R.id.vod_top);
        view.setControllerVisibilityListener((PlayerView.ControllerVisibilityListener) v -> top.setVisibility(v));
        if (Repo.base == null || id == null) finish();
    }

    @Override
    protected void onStart() {
        super.onStart();
        if (Repo.base == null || id == null) return;
        DefaultHttpDataSource.Factory http = new DefaultHttpDataSource.Factory()
                .setUserAgent(Api.USER_AGENT)
                .setConnectTimeoutMs(15_000)
                .setReadTimeoutMs(30_000);
        player = new ExoPlayer.Builder(this)
                .setMediaSourceFactory(new DefaultMediaSourceFactory(http))
                .setSeekBackIncrementMs(STEP_MS)
                .setSeekForwardIncrementMs(STEP_MS)
                .build();
        player.addListener(new Player.Listener() {
            @Override
            public void onPlayerError(@NonNull PlaybackException error) {
                Log.w(TAG, "VOD error " + error.getErrorCodeName() + ": " + error.getMessage());
                message.setText(getString(R.string.play_error, error.getErrorCodeName()));
                message.setVisibility(View.VISIBLE);
            }

            @Override
            public void onPlaybackStateChanged(int state) {
                if (state == Player.STATE_READY) message.setVisibility(View.GONE);
                if (state == Player.STATE_ENDED) Repo.saveResume(VodActivity.this, id, 0);
            }
        });
        view.setPlayer(player);
        String url = Api.recordingUrl(Repo.base, id);
        Log.i(TAG, "VOD " + url);
        player.setMediaItem(MediaItem.fromUri(url), Repo.resume(this, id));
        player.prepare();
        player.setPlayWhenReady(true);
    }

    @Override
    protected void onStop() {
        super.onStop();
        if (player != null) {
            long pos = player.getCurrentPosition(), dur = player.getDuration();
            boolean nearEnd = dur > 0 && dur - pos < 60_000;
            Repo.saveResume(this, id, nearEnd ? 0 : pos);
            player.release();
            player = null;
        }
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
            case KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE:
            case KeyEvent.KEYCODE_SPACE:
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
    }
}
