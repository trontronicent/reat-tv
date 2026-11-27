package ch.reat.tv;

import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;

final class Fmt {
    private Fmt() {}

    static String hm(long unixSec) {
        return new SimpleDateFormat("HH:mm", Locale.getDefault()).format(new Date(unixSec * 1000));
    }

    static String clock() {
        return new SimpleDateFormat("HH:mm", Locale.getDefault()).format(new Date());
    }

    static long nowSec() {
        return System.currentTimeMillis() / 1000;
    }

    /** 3-digit channel number like the web UI (padStart 3). */
    static String num(int index) {
        return String.format(Locale.ROOT, "%03d", index + 1);
    }

    static String range(Api.Programme p) {
        return p.stop > 0 ? hm(p.start) + "–" + hm(p.stop) : hm(p.start);
    }
}
