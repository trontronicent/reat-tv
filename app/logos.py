"""Sender-Logos für den Plex-Tuner: das Logo des Senders mit dem REAT-TV-Logo als Badge unten rechts.

Das Badge ist das Logo der Webseite: Zeichen (Fernseher mit rotem Aufnahmepunkt) und Schriftzug "REAT TV" mit
"IPTV · CAST" darunter, siehe Seitenkopf in index.html und style.css. Pillow wird erst beim Rendern geladen: fehlt
es, liefert der Tuner die Logos unverändert.
"""
from __future__ import annotations

import hashlib
import io
import re
from urllib.parse import urlsplit

BADGE_VERSION = 2      # bei geänderter Optik hochzählen: alle Logos werden neu erzeugt
USER_AGENT = "ReatTV/1.0 (private home-use IPTV tool; non-commercial)"


def user_agent(contact: str = "") -> str:
    """Ehrliche Kennung für Logo-Downloads: Wikimedia & Co. verbieten Browser-Tarnnamen und verlangen von Programmen
    eine Kontaktangabe (IPTV_LOGO_CONTACT, z. B. eine E-Mail-Adresse). Ohne sie sperrt Wikimedia die Abrufe."""
    contact = contact.strip()
    return USER_AGENT if not contact else USER_AGENT.replace("non-commercial)", f"non-commercial; {contact})")
WIKI_THUMB_WIDTH = 500  # Wikimedia liefert Vorschaubilder nur in festen Breiten (u. a. 250, 500, 960), 512 gibt Fehler 400
MAX_SIDE = 512         # größere Logos werden verkleinert
MIN_SIDE = 256         # kleinere vergrößert, damit das Badge sauber gezeichnet wird
MAX_SOURCE_BYTES = 3 * 1024 * 1024
TILE = 384             # Ersatzkachel, wenn es kein lesbares Logo gibt

CYAN = (25, 227, 194, 255)
LIVE = (255, 45, 85, 255)
PLATE = (7, 9, 12, 238)
EDGE = (42, 56, 74, 255)
TILE_BG = (13, 17, 22, 255)
TEXT = (232, 238, 244, 255)
SUPER = 4              # Überabtastung beim Zeichnen des Badges (glatte Kanten)
TITLE, SUBTITLE = "REAT TV", "IPTV · CAST"
# Schriften wie auf der Webseite (Bahnschrift fett, Mono); fehlen sie, springt Pillow auf die Standardschrift ein
HEAD_FONTS = (r"C:\Windows\Fonts\bahnschrift.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
MONO_FONTS = (r"C:\Windows\Fonts\CascadiaMono.ttf", r"C:\Windows\Fonts\consola.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf")


def available() -> bool:
    try:
        import PIL  # noqa: F401
        return True
    except ImportError:
        return False


def logo_key(logo_url: str, name: str) -> str:
    """Kennung des fertigen Logos: ändert sich, wenn Logo-Adresse, Name oder Badge-Optik wechseln."""
    return hashlib.sha1(f"{BADGE_VERSION}|{logo_url}|{name}".encode()).hexdigest()[:12]


def source_url(url: str) -> str:
    """Wikimedia liefert SVG-Logos auch als fertiges PNG (…/thumb/…/NN px-Name.svg.png): das lesen wir, SVG nicht."""
    u = urlsplit(url)
    if u.netloc.endswith("wikimedia.org") and u.path.lower().endswith(".svg") and "/thumb/" not in u.path:
        parts = u.path.split("/")  # /wikipedia/commons/a/ab/Name.svg
        if len(parts) >= 5:
            name = parts[-1]
            thumb = "/".join([*parts[:-3], "thumb", *parts[-3:], f"{WIKI_THUMB_WIDTH}px-{name}.png"])
            return f"{u.scheme}://{u.netloc}{thumb}"
    return url


def _label(name: str) -> str:
    """Name für die Ersatzkachel: ohne [Zusätze] und (Klammern), in Großbuchstaben."""
    name = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", name)
    return " ".join(name.split()).upper() or "TV"


def _wrap(draw, text: str, font, max_w: float) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if cur and draw.textlength(trial, font=font) > max_w:
            lines.append(cur)
            cur = word
        else:
            cur = trial
    return [*lines, cur]


def _font(files, size: int, variation: str | None = None):
    """-> (Schrift, ob eine echte Schriftdatei gefunden wurde)"""
    from PIL import ImageFont

    for path in files:
        try:
            font = ImageFont.truetype(path, size)
        except OSError:
            continue
        if variation:
            try:
                font.set_variation_by_name(variation)
            except Exception:  # keine variable Schrift: normaler Schnitt
                pass
        return font, True
    return ImageFont.load_default(size=size), False


def _tracked(font, text: str, tracking: float) -> float:
    return sum(font.getlength(c) for c in text) + tracking * (len(text) - 1)


def _draw_tracked(draw, x: float, baseline: float, text: str, font, fill, tracking: float, stroke: int = 0) -> None:
    for c in text:
        draw.text((x, baseline), c, font=font, fill=fill, anchor="ls", stroke_width=stroke, stroke_fill=fill)
        x += font.getlength(c) + tracking


def draw_badge(height: int):
    """Das REAT-TV-Logo der Webseite auf einer dunklen, abgerundeten Platte: Zeichen links, rechts "REAT TV" und
    darunter "IPTV · CAST" (gleich breit, wie im Seitenkopf). Höhe `height`, die Breite ergibt sich (rund 3:1)."""
    from PIL import Image, ImageDraw

    H = height * SUPER
    pad = round(H * 0.15)
    B = H - 2 * pad                                   # Höhe von Zeichen und Textblock
    ft, real_head = _font(HEAD_FONTS, round(B * 0.60), "Bold")
    fs, _real_mono = _font(MONO_FONTS, round(B * 0.27))
    stroke = 0 if real_head else max(1, round(B * 0.025))   # Standardschrift ist dünn: fetter zeichnen
    t_track = ft.size * 0.14
    title_w = _tracked(ft, TITLE, t_track)
    base_w = sum(fs.getlength(c) for c in SUBTITLE)
    s_track = min(max(0.0, (title_w - base_w) / (len(SUBTITLE) - 1)), fs.size * 0.6)   # beide Zeilen gleich breit
    text_w = max(title_w, _tracked(fs, SUBTITLE, s_track))
    cap_t, cap_s = -ft.getbbox("H", anchor="ls")[1], -fs.getbbox("H", anchor="ls")[1]
    gap = B * 0.13
    top = pad + (B - (cap_t + gap + cap_s)) / 2
    gap_x = B * 0.30
    W = round(pad + B + gap_x + text_w + pad)

    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, W - 1, H - 1), radius=int(H * 0.22), fill=PLATE, outline=EDGE,
                        width=max(SUPER, int(H * 0.03)))
    # Zeichen (viewBox 32 der Webseite): sichtbar von x 3..29 und y 6..28 -> füllt die Breite B
    k = B / 26
    ox, oy = pad - 3 * k, pad + B / 2 - 17 * k

    def pt(x, y):
        return ox + x * k, oy + y * k

    w = max(1, round(2.4 * k))
    (x0, y0), (x1, y1) = pt(3, 6), pt(29, 24)
    d.rounded_rectangle((x0, y0, x1, y1), radius=round(2 * k), outline=CYAN, width=w)       # Bildschirm
    (a1, b1), (c1, e1) = pt(11, 28), pt(21, 28)
    d.line((a1, b1, c1, e1), fill=CYAN, width=w)                                              # Fuß
    for cx in (a1, c1):
        d.ellipse((cx - w / 2, b1 - w / 2, cx + w / 2, b1 + w / 2), fill=CYAN)
    cx, cy = pt(16, 15)
    r = 3.4 * k
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=LIVE)                                    # roter Punkt
    # Schriftzug
    tx = pad + B + gap_x
    _draw_tracked(d, tx, top + cap_t, TITLE, ft, TEXT, t_track, stroke)
    _draw_tracked(d, tx, top + cap_t + gap + cap_s, SUBTITLE, fs, CYAN, s_track)
    return img.resize((max(1, round(W / SUPER)), height), Image.LANCZOS)


def _load(data: bytes | None):
    if not data:
        return None
    from PIL import Image

    try:
        img = Image.open(io.BytesIO(data))
        img.seek(0)
        img.load()
        return img.convert("RGBA")
    except Exception:  # SVG, kaputte oder unbekannte Formate: Ersatzkachel
        return None


def _tile(name: str):
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGBA", (TILE, TILE), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, TILE - 1, TILE - 1), radius=TILE // 10, fill=TILE_BG, outline=EDGE, width=3)
    label, max_w, max_h = _label(name), TILE * 0.84, TILE * 0.56   # Textblock bleibt oberhalb des Badges (unten rechts)
    for size in (96, 84, 70, 58, 48, 40, 32, 24):                    # größte Schrift, bei der der Name hineinpasst
        font = ImageFont.load_default(size=size)
        lines = _wrap(d, label, font, max_w)
        step = round(size * 1.15)
        if len(lines) * step <= max_h and all(d.textlength(ln, font=font) <= max_w for ln in lines):
            break
    top = TILE * 0.36 - step * len(lines) / 2
    for i, ln in enumerate(lines):
        box = d.textbbox((0, 0), ln, font=font)
        d.text(((TILE - (box[2] - box[0])) / 2 - box[0], top + i * step - box[1] + (step - (box[3] - box[1])) / 2),
               ln, font=font, fill=(232, 238, 244, 255))
    return img


def _fit(img):
    from PIL import Image

    w, h = img.size
    longest = max(w, h)
    target = MAX_SIDE if longest > MAX_SIDE else MIN_SIDE if longest < MIN_SIDE else longest
    if target != longest:
        f = target / longest
        img = img.resize((max(1, round(w * f)), max(1, round(h * f))), Image.LANCZOS)
    return img


def render_logo(source: bytes | None, name: str) -> bytes:
    """PNG: das Logo (oder eine Kachel mit dem Namen) mit dem REAT-TV-Badge unten rechts."""
    img = _fit(_load(source) or _tile(name))
    w, h = img.size
    bh = max(36, min(round(min(w, h) * 0.26), h // 2))
    badge = draw_badge(bh)
    if badge.width > w * 0.62:  # das Badge ist breit: schmale Logos bekommen ein kleineres
        badge = draw_badge(max(28, int(bh * w * 0.62 / badge.width)))
    margin = max(4, round(badge.height * 0.14))
    img.alpha_composite(badge, (max(0, w - badge.width - margin), max(0, h - badge.height - margin)))
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()
