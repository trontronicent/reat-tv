package ch.reat.tv;

import android.os.SystemClock;

/**
 * Retry schedule for when the Reat TV server goes away (restart, update, Wi-Fi drop): keep trying for
 * {@link #WINDOW_MS} from the first failure, with short delays at first (a server restart takes ~10 s) and
 * longer ones later. {@link #reset()} on success starts a fresh window for the next outage.
 */
final class Reconnect {
    static final long WINDOW_MS = 5 * 60_000;
    private static final long[] DELAYS_MS = {2_000, 3_000, 5_000, 5_000, 10_000};

    private long since;     // elapsedRealtime of the first failure, 0 = connected
    private int attempt;

    void reset() {
        since = 0;
        attempt = 0;
    }

    /** Records a failure; returns the delay before the next try, or -1 once the window is over. */
    long next() {
        long now = SystemClock.elapsedRealtime();
        if (since == 0) since = now;
        if (now - since >= WINDOW_MS) return -1;
        return DELAYS_MS[Math.min(attempt++, DELAYS_MS.length - 1)];
    }

    int attempt() {
        return attempt;
    }

    /** Seconds left in the window (for the on-screen message). */
    long secondsLeft() {
        return since == 0 ? WINDOW_MS / 1000 : Math.max(0, (WINDOW_MS - (SystemClock.elapsedRealtime() - since)) / 1000);
    }
}
