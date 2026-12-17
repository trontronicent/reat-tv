package ch.reat.tv;

import android.content.Context;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.NetworkRequest;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;

import androidx.annotation.NonNull;

/**
 * Keeps Wi-Fi awake during playback (like Plex) so Android TV boxes do not enter Wi-Fi power-save sleep
 * and drop the hotspot connection, and notifies the caller immediately on the main thread when the network
 * comes back after a drop.
 */
final class NetGuard {
    private static final String TAG = "ReatTV";

    private final Context appCtx;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final boolean holdWifiLock;
    private final Runnable onRecovered;

    private WifiManager.WifiLock wifiLock;
    private ConnectivityManager cm;
    private ConnectivityManager.NetworkCallback callback;
    private boolean hadLoss;
    private boolean started;

    NetGuard(Context ctx, boolean holdWifiLock, Runnable onRecovered) {
        this.appCtx = ctx.getApplicationContext();
        this.holdWifiLock = holdWifiLock;
        this.onRecovered = onRecovered;
    }

    void start() {
        if (started) return;
        started = true;
        hadLoss = false;
        if (holdWifiLock) acquireWifiLock();
        registerNetworkCallback();
    }

    void stop() {
        if (!started) return;
        started = false;
        unregisterNetworkCallback();
        releaseWifiLock();
    }

    private void acquireWifiLock() {
        try {
            WifiManager wm = (WifiManager) appCtx.getSystemService(Context.WIFI_SERVICE);
            if (wm == null) return;
            int mode = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
                    ? WifiManager.WIFI_MODE_FULL_LOW_LATENCY
                    : WifiManager.WIFI_MODE_FULL_HIGH_PERF;
            wifiLock = wm.createWifiLock(mode, "ReatTV:Playback");
            wifiLock.setReferenceCounted(false);
            wifiLock.acquire();
            Log.i(TAG, "NetGuard: WifiLock acquired (mode=" + mode + ")");
        } catch (Exception e) {
            Log.w(TAG, "NetGuard: WifiLock acquire failed: " + e);
        }
    }

    private void releaseWifiLock() {
        if (wifiLock != null) {
            try {
                if (wifiLock.isHeld()) wifiLock.release();
                Log.i(TAG, "NetGuard: WifiLock released");
            } catch (Exception ignored) {
            }
            wifiLock = null;
        }
    }

    private void registerNetworkCallback() {
        if (onRecovered == null) return;
        try {
            cm = appCtx.getSystemService(ConnectivityManager.class);
            if (cm == null) return;
            NetworkRequest req = new NetworkRequest.Builder()
                    .addCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN)
                    .build();
            callback = new ConnectivityManager.NetworkCallback() {
                @Override
                public void onAvailable(@NonNull Network network) {
                    if (hadLoss) {
                        hadLoss = false;
                        Log.i(TAG, "NetGuard: network recovered");
                        main.post(onRecovered);
                    }
                }

                @Override
                public void onLost(@NonNull Network network) {
                    hadLoss = true;
                    Log.w(TAG, "NetGuard: network lost");
                }
            };
            cm.registerNetworkCallback(req, callback);
        } catch (Exception e) {
            Log.w(TAG, "NetGuard: registerNetworkCallback failed: " + e);
        }
    }

    private void unregisterNetworkCallback() {
        if (cm != null && callback != null) {
            try {
                cm.unregisterNetworkCallback(callback);
            } catch (Exception ignored) {
            }
            callback = null;
        }
    }
}
