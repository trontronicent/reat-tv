package ch.reat.tv;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.util.AttributeSet;
import android.view.View;

import java.util.Collections;
import java.util.List;

/** Draws yellow ad-break intervals directly over ExoPlayer's DefaultTimeBar. */
public class AdTimeOverlay extends View {
    private final Paint paint = new Paint();
    private List<Api.AdBreak> ads = Collections.emptyList();
    private long durationMs;

    public AdTimeOverlay(Context context, AttributeSet attrs) {
        super(context, attrs);
        paint.setColor(0xFFFACC15);
        paint.setStyle(Paint.Style.FILL);
    }

    public void setAds(List<Api.AdBreak> ads, long durationMs) {
        this.ads = ads != null ? ads : Collections.emptyList();
        this.durationMs = durationMs;
        invalidate();
    }

    @Override
    protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        if (ads.isEmpty() || durationMs <= 0) return;
        int w = getWidth();
        int h = getHeight();
        if (w <= 0 || h <= 0) return;
        float barH = Math.max(4f, getResources().getDisplayMetrics().density * 3f);
        float top = (h - barH) / 2f;
        float bottom = top + barH;
        for (Api.AdBreak a : ads) {
            float l = Math.max(0f, Math.min(w, (float) a.startMs / durationMs * w));
            float r = Math.max(l + 3f, Math.min(w, (float) a.endMs / durationMs * w));
            canvas.drawRect(l, top, r, bottom, paint);
        }
    }
}
