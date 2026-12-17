package ch.reat.launcher;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.LinearGradient;
import android.graphics.Paint;
import android.graphics.RadialGradient;
import android.graphics.Shader;
import android.os.SystemClock;
import android.util.AttributeSet;
import android.view.View;

import java.util.Random;

/**
 * 60 fps animated Cyberpunk / Synthwave TV backdrop:
 * - Deep night sky gradient with atmospheric horizon glow
 * - Striped glowing synthwave sun
 * - Silhouette city skyline with softly flickering neon windows
 * - Scrolling 3D perspective neon grid (cyan + magenta)
 * - Drifting neon data particles and subtle CRT scanlines
 */
public final class CyberpunkBackgroundView extends View {
    private static final int PARTICLE_COUNT = 38;
    private static final int BUILDING_COUNT = 26;

    private final Paint skyPaint = new Paint();
    private final Paint glowPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint sunPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint sunCutPaint = new Paint();
    private final Paint gridPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint horizonPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint cityPaint = new Paint();
    private final Paint winPaint = new Paint();
    private final Paint particlePaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint scanPaint = new Paint();

    private final float[] px = new float[PARTICLE_COUNT];
    private final float[] py = new float[PARTICLE_COUNT];
    private final float[] pSpeed = new float[PARTICLE_COUNT];
    private final float[] pRadius = new float[PARTICLE_COUNT];
    private final int[] pColor = new int[PARTICLE_COUNT];

    private final float[] bX = new float[BUILDING_COUNT];
    private final float[] bW = new float[BUILDING_COUNT];
    private final float[] bH = new float[BUILDING_COUNT];
    private final int[] bColor = new int[BUILDING_COUNT];

    private boolean running = true;
    private long startMs = SystemClock.uptimeMillis();
    private int lastW, lastH;

    public CyberpunkBackgroundView(Context context) {
        this(context, null);
    }

    public CyberpunkBackgroundView(Context context, AttributeSet attrs) {
        super(context, attrs);
        init();
    }

    private void init() {
        Random rng = new Random(2077L);
        int[] palette = {
                Color.rgb(0, 240, 255),
                Color.rgb(255, 42, 133),
                Color.rgb(180, 41, 249),
                Color.rgb(255, 184, 0)
        };
        for (int i = 0; i < PARTICLE_COUNT; i++) {
            px[i] = rng.nextFloat();
            py[i] = rng.nextFloat() * 0.62f;
            pSpeed[i] = 0.008f + rng.nextFloat() * 0.018f;
            pRadius[i] = 1.6f + rng.nextFloat() * 2.8f;
            pColor[i] = palette[i % palette.length];
        }
        float curX = -0.02f;
        for (int i = 0; i < BUILDING_COUNT; i++) {
            bX[i] = curX;
            bW[i] = 0.028f + rng.nextFloat() * 0.036f;
            // Keep center slightly lower so the synthwave sun shines above the skyline
            float centerDist = Math.abs((curX + bW[i] * 0.5f) - 0.5f);
            float baseH = centerDist < 0.14f ? 0.035f : 0.065f;
            bH[i] = baseH + rng.nextFloat() * (centerDist < 0.14f ? 0.045f : 0.125f);
            bColor[i] = palette[rng.nextInt(palette.length)];
            curX += bW[i] * (0.82f + rng.nextFloat() * 0.35f);
        }

        sunCutPaint.setColor(Color.rgb(17, 6, 36));
        cityPaint.setColor(Color.rgb(7, 4, 18));
        horizonPaint.setStrokeWidth(3f);
        scanPaint.setColor(Color.argb(20, 0, 0, 0));
        scanPaint.setStrokeWidth(1.5f);
    }

    public void setRunning(boolean active) {
        if (running == active) return;
        running = active;
        if (running) postInvalidateOnAnimation();
    }

    @Override
    protected void onSizeChanged(int w, int h, int oldw, int oldh) {
        super.onSizeChanged(w, h, oldw, oldh);
        if (w <= 0 || h <= 0) return;
        lastW = w;
        lastH = h;
        float horizonY = h * 0.50f;
        skyPaint.setShader(new LinearGradient(
                0, 0, 0, h,
                new int[]{
                        Color.rgb(4, 2, 14),
                        Color.rgb(16, 6, 38),
                        Color.rgb(46, 12, 74),
                        Color.rgb(10, 6, 28),
                        Color.rgb(4, 2, 12)
                },
                new float[]{0f, 0.32f, 0.50f, 0.68f, 1f},
                Shader.TileMode.CLAMP));

        float sunR = h * 0.21f;
        float sunCx = w * 0.50f;
        float sunCy = horizonY - sunR * 0.12f;
        glowPaint.setShader(new RadialGradient(
                sunCx, sunCy, sunR * 2.4f,
                new int[]{
                        Color.argb(135, 255, 42, 133),
                        Color.argb(65, 180, 41, 249),
                        Color.argb(0, 0, 240, 255)
                },
                new float[]{0f, 0.45f, 1f},
                Shader.TileMode.CLAMP));

        sunPaint.setShader(new LinearGradient(
                sunCx, sunCy - sunR, sunCx, sunCy + sunR,
                new int[]{
                        Color.rgb(255, 214, 70),
                        Color.rgb(255, 110, 64),
                        Color.rgb(255, 34, 130)
                },
                new float[]{0f, 0.52f, 1f},
                Shader.TileMode.CLAMP));
    }

    @Override
    protected void onDraw(Canvas c) {
        int w = getWidth(), h = getHeight();
        if (w <= 0 || h <= 0) return;
        if (w != lastW || h != lastH) onSizeChanged(w, h, lastW, lastH);

        float t = (SystemClock.uptimeMillis() - startMs) / 1000f;
        float horizonY = h * 0.50f;
        float sunR = h * 0.21f;
        float sunCx = w * 0.50f;
        float sunCy = horizonY - sunR * 0.12f;

        // 1. Sky + Horizon Glow
        c.drawRect(0, 0, w, h, skyPaint);
        c.drawCircle(sunCx, sunCy, sunR * 2.4f, glowPaint);

        // 2. Drifting Neon Particles
        for (int i = 0; i < PARTICLE_COUNT; i++) {
            float yNorm = (py[i] - t * pSpeed[i]) % 0.62f;
            if (yNorm < 0) yNorm += 0.62f;
            float x = (px[i] + (float) Math.sin(t * 0.4f + i) * 0.008f) * w;
            float y = yNorm * h;
            float pulse = 0.55f + 0.45f * (float) Math.sin(t * 2.2f + i * 1.7f);
            particlePaint.setColor(pColor[i]);
            particlePaint.setAlpha((int) (170 * pulse));
            c.drawCircle(x, y, pRadius[i], particlePaint);
        }

        // 3. Striped Synthwave Sun
        c.save();
        c.clipRect(0, 0, w, horizonY);
        c.drawCircle(sunCx, sunCy, sunR, sunPaint);
        // Retro horizontal sun cutouts
        for (int s = 0; s < 6; s++) {
            float bandTop = sunCy + sunR * (0.08f + s * 0.145f);
            float bandH = 2.5f + s * 2.4f;
            c.drawRect(sunCx - sunR, bandTop, sunCx + sunR, bandTop + bandH, sunCutPaint);
        }
        c.restore();

        // 4. Cyberpunk City Skyline Silhouette + Flickering Neon Windows
        for (int i = 0; i < BUILDING_COUNT; i++) {
            float left = bX[i] * w;
            float right = (bX[i] + bW[i]) * w;
            float top = horizonY - bH[i] * h;
            c.drawRect(left, top, right, horizonY + 2f, cityPaint);

            // Subtle neon roof accent
            winPaint.setColor(bColor[i]);
            winPaint.setAlpha(150);
            c.drawRect(left + 2f, top, right - 2f, top + 2.5f, winPaint);

            // Window dots
            int cols = Math.max(2, (int) ((right - left) / 14f));
            int rows = Math.max(2, (int) ((horizonY - top) / 16f));
            for (int r = 1; r < rows; r++) {
                for (int col = 0; col < cols; col++) {
                    int hash = (i * 31 + r * 17 + col * 13) & 15;
                    if (hash < 9) continue;
                    float flicker = 0.5f + 0.5f * (float) Math.sin(t * (0.8f + (hash % 4) * 0.4f) + hash);
                    winPaint.setAlpha((int) (130 * flicker));
                    float wx = left + 5f + col * ((right - left - 10f) / Math.max(1, cols));
                    float wy = top + 8f + r * 13f;
                    if (wy < horizonY - 4f) {
                        c.drawRect(wx, wy, wx + 4f, wy + 5f, winPaint);
                    }
                }
            }
        }

        // 5. Glowing Horizon Line
        horizonPaint.setColor(Color.argb(230, 0, 240, 255));
        c.drawLine(0, horizonY, w, horizonY, horizonPaint);
        horizonPaint.setColor(Color.argb(90, 255, 42, 133));
        c.drawLine(0, horizonY + 3f, w, horizonY + 3f, horizonPaint);

        // 6. Scrolling 3D Perspective Neon Grid
        float gridH = h - horizonY;
        float scroll = (t * 0.42f) % 1f;

        // Horizontal depth lines (exponential perspective)
        gridPaint.setStrokeWidth(2f);
        int hLines = 14;
        for (int i = 0; i < hLines; i++) {
            float norm = (i + scroll) / hLines;
            float depth = norm * norm * norm;
            float y = horizonY + depth * gridH;
            int alpha = (int) Math.min(220, 30 + norm * 190);
            gridPaint.setColor(Color.argb(alpha, 0, 240, 255));
            c.drawLine(0, y, w, y, gridPaint);
        }

        // Vertical vanishing lines
        int vHalf = 10;
        for (int i = -vHalf; i <= vHalf; i++) {
            float topX = sunCx + i * (w * 0.048f);
            float botX = sunCx + i * (w * 0.24f);
            int alpha = i == 0 ? 185 : Math.max(55, 165 - Math.abs(i) * 10);
            gridPaint.setColor(Math.abs(i) % 2 == 0
                    ? Color.argb(alpha, 0, 240, 255)
                    : Color.argb(alpha, 210, 48, 255));
            c.drawLine(topX, horizonY, botX, h, gridPaint);
        }

        // 7. Subtle CRT Scanlines
        for (int y = 0; y < h; y += 6) {
            c.drawLine(0, y, w, y, scanPaint);
        }

        if (running) {
            postInvalidateOnAnimation();
        }
    }
}
