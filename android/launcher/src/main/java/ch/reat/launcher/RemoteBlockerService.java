package ch.reat.launcher;

import android.accessibilityservice.AccessibilityService;
import android.os.SystemClock;
import android.util.Log;
import android.view.KeyEvent;
import android.view.accessibility.AccessibilityEvent;

import java.util.Arrays;
import java.util.HashSet;
import java.util.Set;

/**
 * Blocks accidental presses of the dedicated streaming shortcut buttons on the Xiaomi BLE remote
 * (Netflix, YouTube, Prime Video, Mi/PatchWall) in two layers:
 * 1. KeyEvent filtering (catches keys that reach AccessibilityService).
 * 2. Window-switch guard (catches system-level PhoneWindowManager launches triggered by hardware
 *    shortcut buttons and immediately bounces back, while still allowing intentional launches
 *    from HomeActivity).
 */
public final class RemoteBlockerService extends AccessibilityService {
    private static final String TAG = "ReatLauncher";
    private static final Set<String> GUARDED_PKGS = new HashSet<>(Arrays.asList(
            "com.netflix.ninja",
            "com.amazon.amazonvideo.livingroom",
            "com.google.android.youtube.tv"
    ));

    public static volatile boolean active;
    private static volatile String allowedPkg;
    private static volatile long allowedUntilMs;
    private volatile String lastNormalPkg;
    private long lastBounceMs;

    /** Called by HomeActivity when the user intentionally launches an app from the grid. */
    public static void allowLaunch(String pkg) {
        allowedPkg = pkg;
        allowedUntilMs = SystemClock.elapsedRealtime() + 10_000L;
    }

    @Override
    protected void onServiceConnected() {
        super.onServiceConnected();
        active = true;
        Log.i(TAG, "RemoteBlockerService connected (blocking Netflix/YouTube/Prime/Mi shortcut keys)");
    }

    @Override
    public void onAccessibilityEvent(AccessibilityEvent event) {
        if (event == null || event.getEventType() != AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED) return;
        CharSequence pkgSeq = event.getPackageName();
        if (pkgSeq == null) return;
        String pkg = pkgSeq.toString();

        if (!GUARDED_PKGS.contains(pkg)) {
            if (!"com.android.systemui".equals(pkg)) {
                lastNormalPkg = pkg;
                if (SystemClock.elapsedRealtime() > allowedUntilMs) {
                    allowedPkg = null;
                }
            }
            return;
        }

        // Intentional launch from HomeActivity: keep allowed for the whole session
        if (pkg.equals(allowedPkg)) {
            allowedUntilMs = SystemClock.elapsedRealtime() + 60_000L;
            return;
        }

        // Uninvited launch (hardware remote button): bounce straight back to previous app or Home!
        long now = SystemClock.elapsedRealtime();
        if (now - lastBounceMs > 400L) {
            lastBounceMs = now;
            Log.i(TAG, "Blocked uninvited shortcut launch of " + pkg + ", returning to " + lastNormalPkg);
            if (lastNormalPkg != null && !lastNormalPkg.equals(getPackageName())) {
                try {
                    android.content.Intent back = getPackageManager().getLeanbackLaunchIntentForPackage(lastNormalPkg);
                    if (back == null) back = getPackageManager().getLaunchIntentForPackage(lastNormalPkg);
                    if (back != null) {
                        back.addFlags(android.content.Intent.FLAG_ACTIVITY_NEW_TASK | android.content.Intent.FLAG_ACTIVITY_REORDER_TO_FRONT);
                        startActivity(back);
                        return;
                    }
                } catch (Exception ignored) {
                }
            }
            performGlobalAction(GLOBAL_ACTION_HOME);
        }
    }

    @Override
    public void onInterrupt() {
        // Nothing to interrupt.
    }

    @Override
    public void onDestroy() {
        active = false;
        super.onDestroy();
    }

    @Override
    protected boolean onKeyEvent(KeyEvent event) {
        if (event == null) return false;
        int code = event.getKeyCode();
        switch (code) {
            case KeyEvent.KEYCODE_BUTTON_3:  // Xiaomi remote: YouTube
            case KeyEvent.KEYCODE_BUTTON_4:  // Xiaomi remote: Mi / Netflix alt
            case KeyEvent.KEYCODE_BUTTON_5:  // Xiaomi remote: Mi / PatchWall
            case KeyEvent.KEYCODE_BUTTON_6:  // Xiaomi remote: Netflix
            case KeyEvent.KEYCODE_BUTTON_7:  // Xiaomi remote: Prime Video
                if (event.getAction() == KeyEvent.ACTION_DOWN) {
                    Log.i(TAG, "Blocked remote shortcut keyCode=" + code + " (" + KeyEvent.keyCodeToString(code) + ")");
                }
                return true;
            default:
                return super.onKeyEvent(event);
        }
    }
}
