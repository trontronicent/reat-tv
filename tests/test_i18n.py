"""Deutsch/Englisch: Wörterbücher vollständig, Spracherkennung, Übersetzung von Servermeldungen."""
import json
import re
import shutil
import subprocess
from pathlib import Path
from tests.conftest import ui_js

import pytest

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
NODE = shutil.which("node")


def keys_of(name):
    text = (STATIC / name).read_text(encoding="utf-8")
    return dict(re.findall(r"^  '([\w.]+)': (.*),$", text, re.M))


def test_both_languages_have_the_same_keys():
    de, en = keys_of("i18n.de.js"), keys_of("i18n.en.js")
    assert de.keys() == en.keys()
    assert len(de) > 150


def test_placeholders_match_between_languages():
    de, en = keys_of("i18n.de.js"), keys_of("i18n.en.js")
    for key in de:
        assert sorted(re.findall(r"\{\w+\}", de[key])) == sorted(re.findall(r"\{\w+\}", en[key])), key


def test_every_key_used_in_page_and_script_exists():
    de = keys_of("i18n.de.js")
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = "".join((STATIC / n).read_text(encoding="utf-8") for n in ("app.js", "settings.js", "boot.js"))
    used = set(re.findall(r'data-i18n(?:-html)?="([\w.]+)"', html))
    for spec in re.findall(r'data-i18n-attr="([^"]+)"', html):
        used |= {pair.split(":")[1] for pair in spec.split(";")}
    used |= set(re.findall(r"\bt\('([\w.]+)'", js))
    # zusammengesetzte Schlüssel (t('q.h.' + wert)): der Anfang muss stimmen, die Werte kommen vom Server
    prefixes = set(re.findall(r"t\('([\w.]+\.)' \+", js))
    used = {k for k in used if k not in prefixes}
    for pre in prefixes:
        assert any(k.startswith(pre) for k in de), pre
    for kind in ("loopback", "lan", "hotspot", "virtual", "hostname"):
        used.add(f"addr.{kind}")
    for tier in ("off", "good", "best", "bestNo"):
        used.add(f"q.tier.{tier}")
    for h in ("0", "720", "1080", "1440", "2160", "auto"):
        used.add(f"q.h.{h}")
    for tg in ("browser", "box", "plex"):
        used.add(f"q.{tg}")
    missing = sorted(k for k in used if k not in de)
    assert not missing, missing
    server = re.findall(r"'(srv\.\w+)'\]", (STATIC / "i18n.js").read_text(encoding="utf-8"))
    assert server and all(k in de for k in server)


def test_server_messages_that_the_backend_sends_are_all_mapped():
    # jede feste deutsche Meldung des Servers (HTTPException, CastError, Testergebnis) muss übersetzbar sein
    app_dir = Path(__file__).resolve().parent.parent / "app"
    code = "\n".join(p.read_text(encoding="utf-8") for p in app_dir.rglob("*.py"))
    found = re.findall(r'(?:HTTPException\(\d+, |CastError\(|ProbeError\()f?"([^"]*)"', code)
    found += re.findall(r'msg = f?"([^"]*)"', code)
    found += re.findall(r'self\.error = f?"([^"]*)"', code) + re.findall(r'"detail": "([^"]*)"', code)
    texts = {re.sub(r"\{[^}]*\}", "1", m) for m in found if m}
    patterns = [re.compile(p) for p in re.findall(r"^  \[/(.*)/, '", (STATIC / "i18n.js").read_text(encoding="utf-8"), re.M)]
    assert len(patterns) > 30 and len(texts) > 25
    # erreichen die Oberfläche nicht: Logo-Abruf, Dateiabruf im Hintergrund
    ignore = {"Kein Logo", "Datei nicht gefunden"}
    unmapped = sorted(m for m in texts - ignore if not any(p.match(m) for p in patterns))
    assert not unmapped, unmapped


def test_no_long_dashes_in_user_texts():
    for name in ("index.html", "app.js", "i18n.de.js", "i18n.en.js", "style.css"):
        text = (STATIC / name).read_text(encoding="utf-8")
        assert "—" not in text and "–" not in text, name
    assert "—" not in (STATIC.parent.parent / "README.md").read_text(encoding="utf-8")


def test_language_selector_is_shipped(env):
    html = env.client.get("/").text
    assert 'id="lang"' in html and '<option value="de">Deutsch</option>' in html and '<option value="en">English</option>' in html
    for name in ("i18n.js", "i18n.de.js", "i18n.en.js"):
        assert env.client.get(f"/static/{name}").status_code == 200
    assert html.index("i18n.js") < html.index("i18n.de.js") < html.index("app.js")
    js = ui_js(env)
    assert "function setLang(" in js and "remember('lang'" in js


def run_node(script):
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.skipif(NODE is None, reason="node nicht installiert")
@pytest.mark.parametrize("langs, saved, expected", [
    (["de-CH", "en"], None, "de"),
    (["de"], None, "de"),
    (["en-US", "de"], None, "de"),   # Deutsch irgendwo in der Liste genügt
    (["en-US", "fr"], None, "en"),
    (["fr"], None, "en"),
    ([], None, "en"),
    (["de"], "en", "en"),            # gemerkte Wahl gewinnt
    (["en-US"], "de", "de"),
])
def test_language_detection(langs, saved, expected):
    script = f"""
    const fs = require('fs'), vm = require('vm');
    const ctx = {{ navigator: {{ languages: {json.dumps(langs)}, language: {json.dumps(langs[0] if langs else '')} }},
      localStorage: {{ getItem: () => {json.dumps(saved)} }}, document: {{}}, console }};
    vm.createContext(ctx);
    for (const f of ['i18n.js', 'i18n.de.js', 'i18n.en.js']) vm.runInContext(fs.readFileSync({json.dumps(str(STATIC))} + '/' + f, 'utf8'), ctx);
    console.log(JSON.stringify(vm.runInContext('LANG', ctx)));
    """
    assert run_node(script) == expected


@pytest.mark.skipif(NODE is None, reason="node nicht installiert")
def test_server_messages_are_translated_only_in_english():
    script = f"""
    const fs = require('fs'), vm = require('vm');
    const out = {{}};
    for (const lang of ['de', 'en']) {{
      const ctx = {{ navigator: {{ languages: [lang] }}, localStorage: {{ getItem: () => null }}, document: {{}} }};
      vm.createContext(ctx);
      for (const f of ['i18n.js', 'i18n.de.js', 'i18n.en.js']) vm.runInContext(fs.readFileSync({json.dumps(str(STATIC))} + '/' + f, 'utf8'), ctx);
      out[lang] = ['Sender nicht gefunden', 'Quelle antwortet mit Status 403', "Encoder 'nvenc' ist auf diesem PC nicht verfügbar",
                   'Quelle antwortet nicht (ConnectError)', 'Etwas Unbekanntes']
        .map((m) => vm.runInContext('serverMsg', ctx)(m));
    }}
    console.log(JSON.stringify(out));
    """
    got = run_node(script)
    assert got["de"][0] == "Sender nicht gefunden" and got["de"][4] == "Etwas Unbekanntes"
    assert got["en"] == ["Channel not found", "The source answers with status 403",
                         "Encoder “nvenc” is not available on this PC", "The source does not respond (ConnectError)",
                         "Etwas Unbekanntes"]


def test_help_placeholders_are_neutral_for_both_languages():
    code = (STATIC.parent / "routes" / "status.py").read_text(encoding="utf-8")
    assert "<Nr>" not in code and "<Sender-ID>" not in code


def test_english_dictionary_uses_the_english_name_of_each_tier():
    en = (STATIC / "i18n.en.js").read_text(encoding="utf-8")
    assert "Hochwertig" not in en and "favourite" not in en


def test_country_names_in_the_settings_follow_the_language():
    js = "".join((STATIC / n).read_text(encoding="utf-8") for n in ("app.js", "settings.js", "boot.js"))
    assert "countryName(a.code)" in js
