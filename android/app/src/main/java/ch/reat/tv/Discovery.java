package ch.reat.tv;

import android.content.Context;
import android.net.ConnectivityManager;
import android.net.LinkAddress;
import android.net.LinkProperties;
import android.net.Network;
import android.net.RouteInfo;
import android.util.Log;

import java.net.Inet4Address;
import java.net.InetAddress;
import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;

/**
 * Finds Reat TV on the local network. The server has no mDNS/SSDP, but it answers the HDHomeRun path
 * /discover.json (for Plex) with FriendlyName "Reat TV" and DeviceAuth "reattv". Order:
 * 1. the last server that worked, 2. the default gateway (on the PC's hotspot that is the PC itself),
 * 3. 192.168.137.1 (Windows hotspot address), 4. a parallel sweep of the own /24 subnet. Port 8200.
 */
public final class Discovery {
    public static final int PORT = 8200;
    public static final String HOTSPOT_PC = "192.168.137.1";
    private static final String TAG = "ReatTV";

    public interface Listener {
        void onStatus(String text);
    }

    private Discovery() {}

    public static String base(String host, int port) {
        return "http://" + host + ":" + port;
    }

    /** Blocking; returns the base URL or null. Call off the main thread. */
    public static String find(Context ctx, boolean scanOnly, Listener listener) {
        Set<String> first = new LinkedHashSet<>();
        String saved = Repo.savedBase(ctx);
        if (saved != null) first.add(saved);
        Net net = network(ctx);
        for (String gw : net.gateways) first.add(base(gw, PORT));
        first.add(base(HOTSPOT_PC, PORT));
        if (scanOnly) {
            Log.i(TAG, "discovery: scan_only, skipping direct probes");
            first.clear();
        }

        for (String b : first) {
            listener.onStatus(ctx.getString(R.string.probing, b.replace("http://", "")));
            if (Api.isReatTv(b, 1200, 2000)) {
                Log.i(TAG, "discovery: found " + b + " (direct probe)");
                return b;
            }
        }
        for (Inet4Address own : net.own) {
            byte[] a = own.getAddress();
            String prefix = (a[0] & 255) + "." + (a[1] & 255) + "." + (a[2] & 255) + ".";
            listener.onStatus(ctx.getString(R.string.scanning, prefix + "0/24"));
            long t0 = System.currentTimeMillis();
            String found = sweep(prefix, a[3] & 255);
            Log.i(TAG, "discovery: sweep of " + prefix + "0/24 took " + (System.currentTimeMillis() - t0) + "ms");
            if (found != null) {
                Log.i(TAG, "discovery: found " + found + " (subnet sweep)");
                return found;
            }
        }
        Log.i(TAG, "discovery: nothing found");
        return null;
    }

    private static String sweep(String prefix, int self) {
        ExecutorService pool = Executors.newFixedThreadPool(48);
        AtomicReference<String> hit = new AtomicReference<>();
        for (int i = 1; i < 255; i++) {
            if (i == self) continue;
            final String b = base(prefix + i, PORT);
            pool.execute(() -> {
                if (hit.get() == null && Api.isReatTv(b, 400, 1200)) hit.compareAndSet(null, b);
            });
        }
        pool.shutdown();
        try {
            long end = System.currentTimeMillis() + 15000;
            while (!pool.awaitTermination(200, TimeUnit.MILLISECONDS)) {
                if (hit.get() != null || System.currentTimeMillis() > end) break;
            }
        } catch (InterruptedException ignored) {
            Thread.currentThread().interrupt();
        }
        pool.shutdownNow();
        return hit.get();
    }

    static final class Net {
        final List<String> gateways = new ArrayList<>();
        final List<Inet4Address> own = new ArrayList<>();
    }

    static Net network(Context ctx) {
        Net out = new Net();
        ConnectivityManager cm = ctx.getSystemService(ConnectivityManager.class);
        if (cm == null) return out;
        Network n = cm.getActiveNetwork();
        LinkProperties lp = n == null ? null : cm.getLinkProperties(n);
        if (lp == null) return out;
        for (RouteInfo r : lp.getRoutes()) {
            InetAddress gw = r.getGateway();
            if (r.isDefaultRoute() && gw instanceof Inet4Address && !gw.isAnyLocalAddress()) {
                out.gateways.add(gw.getHostAddress());
            }
        }
        for (LinkAddress la : lp.getLinkAddresses()) {
            if (la.getAddress() instanceof Inet4Address && !la.getAddress().isLoopbackAddress()) {
                out.own.add((Inet4Address) la.getAddress());
            }
        }
        Log.i(TAG, "discovery: gateways=" + out.gateways + " own=" + out.own);
        return out;
    }
}
