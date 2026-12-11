# 動画工場：台本の表（CSV）1枚 → 声・字幕・画面（HyperFrames）→ 検査 → MP4。
# 使い方:
#   python scripts/video_factory/factory.py 台本.csv                # 横 1920x1080・日本語
#   python scripts/video_factory/factory.py 台本.csv --vertical     # 縦 1080x1920
#   python scripts/video_factory/factory.py 台本.csv --theme dark    # 見た目（light / dark / warm）
#   python scripts/video_factory/factory.py 台本.csv --bgm <path>   # BGM指定
#   python scripts/video_factory/factory.py 台本.csv --premiere      # Premiere XML出力
#   python scripts/video_factory/factory.py 台本.csv --lang en
#   python scripts/video_factory/factory.py 台本.csv --no-render    # 検査と確認用の一覧まで
import argparse, asyncio, csv, glob, html, json, os, re, shutil, subprocess, sys, time
from pathlib import Path

REPO = Path.cwd()  # videos and relative sources come from the folder you run it in
FACTORY_DIR = Path(__file__).resolve().parent
# 他のPCでも動くよう環境変数で差し替えられる（無料版の一式＝2026-12-11）。無ければ今までどおり
ASSET_ROOT = Path(os.environ.get("VIDEO_FACTORY_ASSETS", str(Path(__file__).resolve().parent / "assets")))
HF_SFX_DIR = Path(os.environ.get("VIDEO_FACTORY_SFX", str(Path(__file__).resolve().parent / "assets" / "sfx")))
HF = "hyperframes@0.8.188"  # 版を固定（同じ台本なら同じ動画になる）
NPX = "npx.cmd" if os.name == "nt" else "npx"
VOICES = {"ja": ("ja-JP-NanamiNeural", "+4%"), "en": ("en-US-AndrewNeural", "+0%")}
CHAR_VOICES = {  # なおの似顔絵4種は男性、azu はAI・自動化解説用の若い女性キャラ（pitch高めで若々しく調整）
    "suit":   {"ja": ("ja-JP-KeitaNeural", "+4%", "+0Hz"), "en": ("en-US-AndrewNeural", "+0%", "+0Hz")},
    "chef":   {"ja": ("ja-JP-KeitaNeural", "+4%", "+0Hz"), "en": ("en-US-AndrewNeural", "+0%", "+0Hz")},
    "casual": {"ja": ("ja-JP-KeitaNeural", "+4%", "+0Hz"), "en": ("en-US-AndrewNeural", "+0%", "+0Hz")},
    "study":  {"ja": ("ja-JP-KeitaNeural", "+4%", "+0Hz"), "en": ("en-US-AndrewNeural", "+0%", "+0Hz")},
    "azu":    {"ja": ("ja-JP-NanamiNeural", "+8%", "+22Hz"), "en": ("en-US-JennyNeural", "+4%", "+12Hz")},
}
TYPES = {"title", "numbers", "steps", "table", "wave", "code", "screen", "shot", "slot", "facts", "statement", "footage", "aivideo", "aiimage", "quiz", "ng_to_ok", "link", "sheet", "bars", "cta"}
# 動画の上にずっと出す題（--top-title・2026-12-01 なお「何の動画か分からない・題もない」）。空なら出さない
TOP_TITLE = ""
HIDE_AVATAR = False
SHORT_LINKS_FILE = REPO / "ai-marketing-app" / "lib" / "short-links.json"
def load_short_links():
    if not SHORT_LINKS_FILE.exists():
        return {}
    try:
        return json.loads(SHORT_LINKS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}

CHARACTERS = {"suit", "chef", "casual", "study", "azu"}
BANNED = ["完全", "100%", "根絶", "Verified", "業界最安", "絶対", "必ず儲", "guaranteed", "100 percent"]
LEAD, TAIL, END_HOLD = 0.35, 0.6, 1.2
BGM_UNDER_VOICE = 0.04
BGM_BETWEEN = 0.10
BGM_RAMP = 0.25


def build_bgm_ducking_filter(voice_intervals, under_vol=BGM_UNDER_VOICE, between_vol=BGM_BETWEEN, ramp_sec=BGM_RAMP):
    """
    voice_intervals: list of (start_sec, end_sec)
    Returns: ffmpeg volume filter string with eval=frame
    """
    if not voice_intervals:
        return f"volume={between_vol}"

    diff = round(between_vol - under_vol, 4)
    duck_terms = []
    for s, e in voice_intervals:
        s_r = max(0.0, round(s - ramp_sec, 4))
        actual_ramp_down = round(s - s_r, 4)
        e_r = round(e + ramp_sec, 4)
        if actual_ramp_down > 0:
            ramp_down_term = f"{diff}*(t-{s_r:.3f})/{actual_ramp_down:.3f}*between(t,{s_r:.3f},{s:.3f}) + "
        else:
            ramp_down_term = ""
        ramp_up_term = f"{diff}*({e_r:.3f}-t)/{ramp_sec:.3f}*between(t,{e:.3f},{e_r:.3f})"
        term = f"{diff}*between(t,{s:.3f},{e:.3f}) + {ramp_down_term}{ramp_up_term}"
        duck_terms.append(term)

    joined_terms = " + ".join(duck_terms)
    expr = f"if(isnan(t),{between_vol},{between_vol:.2f}-({joined_terms}))"
    return f"volume=eval=frame:volume='{expr}'"

HISTORY = REPO / "output" / "videos" / "_render_times.json"

if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

try:
    from backend.modules.premiere_xml_generator import export_silence_cut_xml
except ImportError:
    export_silence_cut_xml = None


class ScriptError(Exception):
    pass


# エラー文の言語（2026-12-11 なお「英語版エラー文も作って」）。既定は日本語・無料版は書き出し時に英語へ
UI_LANG = os.environ.get("VIDEO_FACTORY_UI", "en")


def T(ja, en):
    return en if UI_LANG == "en" else ja




# ---------------- 道具の場所 ----------------
def tool_env():
    env = os.environ.copy()
    extra = []
    if not shutil.which("ffprobe"):
        hit = glob.glob(os.path.expanduser(r"~\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg*\*\bin\ffprobe.exe"))
        if not hit:
            raise SystemExit(T("ffprobe が見つかりません。`winget install --id Gyan.FFmpeg -e --scope user` で入れてください。", "ffprobe was not found. Install FFmpeg (it includes ffprobe) and make sure it is on your PATH."))
        extra.append(str(Path(hit[0]).parent))
    env["PATH"] = os.pathsep.join(extra + [env["PATH"]])
    return env


ENV = None


def exe(name):
    global ENV
    if ENV is None:
        ENV = tool_env()
    return shutil.which(name, path=ENV["PATH"]) or name


def run(cmd, cwd=None, check=True, extra_env=None):
    global ENV
    if ENV is None:
        ENV = tool_env()
    cmd = [exe(cmd[0])] + list(cmd[1:])
    r = subprocess.run(cmd, cwd=cwd, env={**ENV, **(extra_env or {})}, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise SystemExit(T(f"失敗: {' '.join(map(str, cmd))}\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}", f"Command failed: {' '.join(map(str, cmd))}\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}"))
    return r


def probe_dur(p):
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(p)])
    return float(r.stdout.strip())


# ---------------- 台本の読み込みと検査 ----------------
EN_COLS = {
    "scene": "場面", "type": "種類", "voice": "声", "label": "札", "heading": "見出し",
    "source": "素材", "basis": "根拠", "character": "キャラ", "credit": "出典", "license": "ライセンス",
    "caption": "字幕",
}


def read_script(path, lang):
    rows = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        rd = csv.DictReader(f)
        # 英語の列名でも書ける（無料版の一式＝英語圏の人向け・2026-12-11）。日本語の列名はそのまま
        if rd.fieldnames:
            rd.fieldnames = [EN_COLS.get((c or "").strip().lower(), c) for c in rd.fieldnames]
        need = {"場面", "種類", "声"}
        if not need <= set(rd.fieldnames or []):
            raise ScriptError(T(f"列が足りません: {need - set(rd.fieldnames or [])}（必要: 場面・種類・声 / scene, type, voice）", f"Missing columns: {need - set(rd.fieldnames or [])} (required: scene, type, voice)"))
        for n, r in enumerate(rd, start=2):
            if None in r:
                raise ScriptError(T(f"{n}行目: 列の数が見出しより多い（文中のカンマは \"…\" で囲む）", f"Line {n}: more cells than column headers (wrap any text that contains a comma in \"double quotes\")"))
            r = {k: (v or "").strip() for k, v in r.items()}
            voice = r.get(f"声_{lang}") or r["声"]
            if not voice:
                raise ScriptError(T(f"{n}行目: 声が空です", f"Line {n}: the voice cell is empty"))
            if r["種類"] not in TYPES:
                raise ScriptError(T(f"{n}行目: 種類「{r['種類']}」は使えません（{', '.join(sorted(TYPES))}）", f"Line {n}: unknown scene type \"{r['種類']}\" (use one of: {', '.join(sorted(TYPES))})"))
            char_val = r.get("キャラ", "")
            if char_val and char_val not in CHARACTERS:
                raise ScriptError(T(f"{n}行目: キャラ「{char_val}」は使えません（{', '.join(sorted(CHARACTERS))}）", f"Line {n}: unknown character \"{char_val}\" (use one of: {', '.join(sorted(CHARACTERS))})"))
            v_name = r.get("声名") or r.get("voice_name") or r.get("声の種類") or ""
            if not v_name and char_val and char_val in CHAR_VOICES:
                v_name = CHAR_VOICES[char_val].get(lang, CHAR_VOICES[char_val]["ja"])[0]

            rows.append({
                "id": r["場面"],
                "type": r["種類"],
                "voice": voice,
                "voice_name": v_name,
                "lang": lang,
                "cap": r.get(f"字幕_{lang}") or r.get("字幕") or voice,
                "head": r.get(f"見出し_{lang}") or r.get("見出し", ""),
                "tag": r.get("札", "") or r["場面"],
                "src": r.get("素材", ""),
                "basis": r.get("根拠", ""),
                "char": char_val,
                "source_url": r.get("出典", ""),
                "license": r.get("ライセンス", ""),
                "line": n,
            })
    if not rows:
        raise ScriptError(T("場面が1つもありません", "The script has no scenes"))
    return rows


def check_script(rows, lang="ja"):
    """作り物を入れないための厳格検査。数字は根拠つき、言い切り禁止、実在素材、実写は出典必須。キャラと声の整合性検査。"""
    errs = []
    for r in rows:
        extra_src = []
        if r["type"] in ("numbers", "facts", "steps", "title", "statement", "bars"):
            extra_src = [r["src"]]
        elif r["type"] == "cta":
            extra_src = [" ".join(r["src"].split("｜")[:2])]
        text = " ".join([r["voice"], r["cap"], r["head"]] + extra_src)
        for w in BANNED:
            if w.lower() in text.lower():
                errs.append(T(f"{r['line']}行目: 使えない言葉「{w}」", f"Line {r['line']}: banned word \"{w}\" (an overclaim; see BANNED in factory.py)"))
        nums = re.findall(r"\d", re.sub(r"\{[^}]*\}", "", text))
        if nums and not r["basis"]:
            errs.append(T(f"{r['line']}行目: 数字があるのに「根拠」が空（測った値か出典を書く）", f"Line {r['line']}: this scene has a number but the basis cell is empty (write where the number comes from: your own measurement or a source)"))
        char_val = r.get("char", "")
        if char_val and char_val in CHAR_VOICES:
            expected_voice = CHAR_VOICES[char_val].get(lang, CHAR_VOICES[char_val]["ja"])[0]
            v_name = r.get("voice_name", "")
            if v_name and v_name != expected_voice:
                errs.append(T(f"{r['line']}行目: キャラ「{char_val}」の声は「{expected_voice}」である必要があります（指定: {v_name}）", f"Line {r['line']}: character \"{char_val}\" must use the voice \"{expected_voice}\" (you set: {v_name})"))
        if r["type"] == "code":
            try:
                path, a, lines = code_lines(r["src"])
                if not any(l.strip() for l in lines):
                    errs.append(T(f"{r['line']}行目: 見せる行が全部空（行番号がずれていないか）", f"Line {r['line']}: every line to show is empty (check the line numbers)"))
            except ScriptError as e:
                errs.append(T(f"{r['line']}行目: {e}", f"Line {r['line']}: {e}"))
        if r["type"] == "sheet":
            try:
                sheet_spec(r["src"])
            except ScriptError as e:
                errs.append(T(f"{r['line']}行目: {e}", f"Line {r['line']}: {e}"))
        if r["type"] == "bars":
            try:
                bars_spec(r["src"])
            except ScriptError as e:
                errs.append(T(f"{r['line']}行目: {e}", f"Line {r['line']}: {e}"))
        if r["type"] == "cta":
            try:
                cta_spec(r["src"])
            except ScriptError as e:
                errs.append(T(f"{r['line']}行目: {e}", f"Line {r['line']}: {e}"))
        if r["type"] in ("screen", "shot", "aiimage") and not resolve(r["src"]).exists():
            errs.append(T(f"{r['line']}行目: 素材のファイルが無い {r['src']}", f"Line {r['line']}: source file not found: {r['src']}"))
        if r["type"] in ("footage", "aivideo"):
            if not r["src"] or not resolve(r["src"]).exists():
                errs.append(T(f"{r['line']}行目: 動画素材のファイルが無い {r['src']}", f"Line {r['line']}: video file not found: {r['src']}"))
            if not r["source_url"]:
                errs.append(T(f"{r['line']}行目: footage は「出典」（URL）が必須です", f"Line {r['line']}: footage needs a credit (the URL it came from)") if r["type"] == "footage" else T(f"{r['line']}行目: aivideo は「出典」（生成ジョブID）が必須です", f"Line {r['line']}: aivideo needs a credit (the generation job ID)"))
            if not r["license"]:
                errs.append(T(f"{r['line']}行目: {r['type']} は「ライセンス」が必須です", f"Line {r['line']}: {r['type']} needs a license"))
        if r["type"] in ("numbers", "facts", "steps") and not r["src"]:
            errs.append(T(f"{r['line']}行目: {r['type']} は素材が要る", f"Line {r['line']}: {r['type']} needs a source"))
        if r["type"] == "link":
            slug = r["src"].strip().lower()
            if not slug:
                errs.append(T(f"{r['line']}行目: link は素材（短いURLの名前、例: food）が要る", f"Line {r['line']}: the link scene type only works with the author's own short links; use another scene type"))
            else:
                links = load_short_links()
                if slug not in links:
                    errs.append(T(f"{r['line']}行目: 短いURL「{r['src']}」は ai-marketing-app/lib/short-links.json に登録されていません", f"Line {r['line']}: short link \"{r['src']}\" is not registered (the link scene type only works with the author's own short links)"))
    if errs:
        raise ScriptError("\n".join(errs))


def _cells(rng):
    """A1:B3 や A1 を (列, 行) の並びに。"""
    from openpyxl.utils import range_boundaries, get_column_letter
    c1, r1, c2, r2 = range_boundaries(rng if ":" in rng else f"{rng}:{rng}")
    return [f"{get_column_letter(c)}{r}" for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)]


def bars_spec(spec):
    """bars の素材「売値=1000円｜食材=-320円｜残る粗利=680円」（2〜8個）を読む。"""
    import math
    if not isinstance(spec, str):
        raise ScriptError(T("bars の素材が不正です", "bars: the source is not valid"))
    items = [x.strip() for x in spec.split("｜") if x.strip()]
    if len(items) < 2 or len(items) > 8:
        raise ScriptError(T("bars の素材は「項目=数値｜項目=数値」（2〜8個）が要る", "bars: write the source as Item=Value｜Item=Value (2 to 8 items, separated by ｜)"))
    out = []
    for it in items:
        k, sep, v = it.partition("=")
        if not sep or not k.strip() or not v.strip():
            raise ScriptError(T(f"bars の項目「{it}」は「名前=数値」の形で書く", f"bars: write the item \"{it}\" as Name=Value"))
        m = re.fullmatch(r"([+-]?)\s*[$¥€£]?\s*(\d+(?:,\d{3})*(?:\.\d+)?)\s*([^\d]*)", v.strip())
        if not m:
            raise ScriptError(T(f"bars の値「{v}」は数値＋単位（例: 1000円, -320円, 30分）で書いてください", f"bars: write the value \"{v}\" as a number with a unit (for example 5$, -1.6$, 30min)"))
        num_val = float((m.group(1) + m.group(2)).replace(",", ""))
        if not math.isfinite(num_val) or abs(num_val) > 1_000_000_000_000:
            raise ScriptError(T(f"bars の値「{v}」が範囲外です", f"bars: the value \"{v}\" is out of range"))
        out.append((k.strip(), num_val, v.strip()))
    if all(v == 0 for _, v, _ in out):
        raise ScriptError(T("bars の値がすべて0です", "bars: every value is 0"))
    return out


def cta_spec(spec):
    """cta の素材「次回予告・シリーズ｜コメントへの問いかけ（｜短いURL名）」を読む。"""
    if not isinstance(spec, str):
        raise ScriptError(T("cta の素材が不正です", "cta: the source is not valid"))
    parts = [x.strip() for x in spec.split("｜")]
    if len(parts) < 2 or len(parts) > 3 or not parts[0] or not parts[1]:
        raise ScriptError(T("cta の素材は「次回予告・シリーズ｜コメントへの問いかけ」または「次回予告｜問いかけ｜短いURL名」が要る", "cta: write the source as Next episode｜Question for the comments (two parts separated by ｜)"))
    if len(parts) == 3 and not parts[2]:
        raise ScriptError(T("cta の3つ目の項目（短いURL名）が空です", "cta: the third part is empty; leave it out (it is only for the author's own short links)"))
    slug = parts[2].lower() if len(parts) == 3 else ""
    if slug:
        if not re.fullmatch(r"[a-z0-9_-]{1,60}", slug) or slug not in load_short_links():
            raise ScriptError(T(f"短いURL「{parts[2]}」は ai-marketing-app/lib/short-links.json に登録されていません", f"cta: short link \"{parts[2]}\" is not registered; leave the third part out (it is only for the author's own short links)"))
    return parts[0], parts[1], slug


def sheet_spec(spec):
    """sheet の素材「表.xlsx|A1:E7|focus=E2|fill=E3:E6|hide=E3:E7,B9」を読む。
    値と式は表のファイルからそのまま取る（作り物の数字を画面に描かないため）。値は計算済みの表が要る。"""
    parts = [x.strip() for x in spec.split("|") if x.strip()]
    if len(parts) < 2:
        raise ScriptError(T("sheet の素材は「表.xlsx|範囲|focus=セル|fill=範囲|hide=範囲,範囲」", "sheet: write the source as file.xlsx|range|focus=cell|fill=range|hide=range,range"))
    path, rng = parts[0], parts[1]
    p = resolve(path)
    if not p.exists():
        raise ScriptError(T(f"表のファイルが無い {path}", f"sheet: spreadsheet not found: {path}"))
    opt = {}
    for x in parts[2:]:
        k, _, v = x.partition("=")
        if k not in ("focus", "fill", "hide"):
            raise ScriptError(T(f"sheet の指定「{k}」は使えません（focus / fill / hide）", f"sheet: unknown option \"{k}\" (use focus, fill or hide)"))
        opt[k] = v.strip()
    from openpyxl import load_workbook
    try:
        ws_v = load_workbook(p, data_only=True).worksheets[0]
        ws_f = load_workbook(p).worksheets[0]
        cells = _cells(rng)
    except ScriptError:
        raise
    except Exception as e:
        raise ScriptError(T(f"表を読めません {path}: {e}", f"sheet: cannot read the spreadsheet {path}: {e}"))
    if len(cells) > 80:
        raise ScriptError(T("sheet の範囲が広すぎます（80マスまで）", "sheet: the range is too large (80 cells at most)"))
    hide = set()
    for h in [x for x in opt.get("hide", "").split(",") if x]:
        hide |= set(_cells(h))
    focus = opt.get("focus", "")
    fill_cells = _cells(opt["fill"]) if opt.get("fill") else []
    for c in ([focus] if focus else []) + fill_cells:
        if c not in cells:
            raise ScriptError(T(f"{c} が範囲 {rng} の外です", f"sheet: {c} is outside the range {rng}"))
        if not str(ws_f[c].value or "").startswith("="):
            raise ScriptError(T(f"{c} に式がありません（focus と fill は式のセル）", f"sheet: {c} has no formula (focus and fill must be formula cells)"))
        if ws_v[c].value is None:
            raise ScriptError(T(f"{c} の計算結果が空です（LibreOffice で計算して書き込んだ表を使う）", f"sheet: {c} has no calculated value (open and save the file in Excel or LibreOffice first)"))

    def show(c):
        v = ws_v[c].value
        if v is None:
            return ""
        fmt = ws_v[c].number_format or "General"
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            if "%" in fmt:
                d = len(fmt.split(".")[1].rstrip("%")) if "." in fmt else 0
                return f"{v * 100:.{d}f}%"
            if float(v).is_integer():
                return f"{int(v):,}" if "," in fmt else str(int(v))
            return f"{v:,.2f}".rstrip("0").rstrip(".") if "," in fmt else str(round(v, 4))
        return str(v)
    grid = {c: show(c) for c in cells}
    return {"path": path, "cells": cells, "grid": grid, "hide": hide, "focus": focus,
            "formula": str(ws_f[focus].value) if focus else "", "fill": fill_cells,
            "fill_formulas": {c: str(ws_f[c].value) for c in fill_cells}}


def code_lines(spec):
    m1 = re.fullmatch(r"(.+?)@(.+)\+(\d+)", spec)
    m2 = re.fullmatch(r"(.+):(\d+)-(\d+)", spec)
    if not (m1 or m2):
        raise ScriptError(T("code の素材は「ファイル@探す文字列+行数」か「ファイル:開始行-終了行」", "code: write the source as file@text-to-find+lines or file:first-last"))
    path = (m1 or m2).group(1)
    p = resolve(path)
    if not p.exists():
        raise ScriptError(T(f"ファイルが無い {path}", f"code: file not found: {path}"))
    all_lines = p.read_text(encoding="utf-8").splitlines()
    if m1:
        hits = [i for i, l in enumerate(all_lines) if m1.group(2) in l]
        if len(hits) != 1:
            raise ScriptError(T(f"「{m1.group(2)}」が {path} に {len(hits)} か所（1か所にしぼれる文字列にする）", f"code: \"{m1.group(2)}\" appears {len(hits)} times in {path} (use text that appears only once)"))
        a, n = hits[0] + 1, int(m1.group(3))
        b = a + n - 1
    else:
        a, b = int(m2.group(2)), int(m2.group(3))
    if b < a or b - a > 9:
        raise ScriptError(T("見せる行は1〜10行（スマホで読める量）", "code: show 1 to 10 lines (what fits on a phone)"))
    if len(all_lines) < b:
        raise ScriptError(T(f"{path} に {b} 行目が無い", f"code: {path} has no line {b}"))
    return path, a, all_lines[a - 1:b]


def resolve(s):
    p = Path(s)
    if p.is_absolute() and p.exists():
        return p
    for base in [ASSET_ROOT / "footage", ASSET_ROOT / "avatar", ASSET_ROOT / "bgm", REPO, FACTORY_DIR, FACTORY_DIR / "assets"]:
        cand = base / s
        if cand.exists():
            return cand
    return REPO / s


# ---------------- 声 ----------------
async def make_voices(rows, lang, adir, fills, voice_opt="edge"):
    for r in rows:
        char_val = r.get("char", "").strip()
        if char_val and char_val in CHAR_VOICES:
            v_spec = CHAR_VOICES[char_val].get(lang, CHAR_VOICES[char_val]["ja"])
            voice, rate, pitch = (v_spec[0], v_spec[1], v_spec[2]) if len(v_spec) >= 3 else (v_spec[0], v_spec[1], "+0Hz")
        else:
            v_spec = VOICES[lang]
            voice, rate, pitch = (v_spec[0], v_spec[1], v_spec[2]) if len(v_spec) >= 3 else (v_spec[0], v_spec[1], "+0Hz")
        r["voice_name"] = voice
        text = fill(r["voice"], fills)
        r["voice_filled"] = text
        r["cap_filled"] = fill(r["cap"], fills)
        mp3 = adir / f"vo_{r['id']}.mp3"
        if voice_opt == "edge":
            import edge_tts
            await edge_tts.Communicate(text, voice, rate=rate, pitch=pitch).save(str(mp3))
        else:
            raise ScriptError(T(f"未対応または枠切れの声です: {voice_opt}", f"Voice engine not supported: {voice_opt}"))
        r["dur"] = round(probe_dur(mp3), 3)


def fill(s, fills):
    for k, v in fills.items():
        s = s.replace("{" + k + "}", v)
    if re.search(r"\{[^}]+\}", s):
        raise ScriptError(T(f"埋められない差し込みがあります: {s}（前回の書き出し時間などは、記録が無いと使えません）", f"Placeholder could not be filled: {s} (values such as the last render time need an earlier render)"))
    return s


def waveform(mp3, bars=80):
    import numpy as np
    raw = subprocess.run([exe("ffmpeg"), "-v", "error", "-i", str(mp3), "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
                          env=ENV, capture_output=True, check=True).stdout
    x = np.abs(np.frombuffer(raw, np.int16).astype(np.float32))
    v = [float(c.mean()) if len(c) else 0.0 for c in np.array_split(x, bars)]
    m = max(v) or 1.0
    return [a / m for a in v]


def compute_mouth_keyframes(mp3, dur, fps=15):
    """声の振幅から3段階の口開口度（0.0: 閉じ, 0.5: 半分, 1.0: 開き）タイムラインを生成"""
    import numpy as np
    raw = subprocess.run([exe("ffmpeg"), "-v", "error", "-i", str(mp3), "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
                          env=ENV, capture_output=True, check=True).stdout
    x = np.abs(np.frombuffer(raw, np.int16).astype(np.float32))
    total_frames = int(dur * fps)
    if total_frames <= 0 or len(x) == 0:
        return []
    chunks = np.array_split(x, total_frames)
    vols = [float(c.mean()) if len(c) else 0.0 for c in chunks]
    m = max(vols) or 1.0
    vols = [v / m for v in vols]
    
    keyframes = []
    for idx, v in enumerate(vols):
        t = round(idx / fps, 3)
        op = 1.0 if v >= 0.45 else (0.5 if v >= 0.18 else 0.0)
        keyframes.append((t, op))
    return keyframes


# ---------------- 画面（場面ごとのHTML） ----------------
def theme(W, H, theme_name="light"):
    port = H > W
    s = W / 1920 if not port else W / 1080
    if theme_name == "dark":
        css_vars = """
:root{--ground:#0c1118;--panel:#17202c;--ink:#f0f5fa;--muted:#8b99ac;--line:#263242;--play:#38bdf8;
--mark:#f59e0b;--track:#1e293b;--code-bg:#080c12;--code-ink:#f8fafc;--font:"Noto Sans JP";--mono:"IBM Plex Mono";}
"""
    elif theme_name == "warm":
        css_vars = """
:root{--ground:#fbf8f3;--panel:#ffffff;--ink:#28201a;--muted:#78695d;--line:#e4ded5;--play:#d97706;
--mark:#f59e0b;--track:#ece4d8;--code-bg:#1e1814;--code-ink:#fdf8f4;--font:"Noto Sans JP";--mono:"IBM Plex Mono";}
"""
    else:  # light
        css_vars = """
:root{--ground:#e8ecf1;--panel:#ffffff;--ink:#101722;--muted:#5b6678;--line:#c9d1dc;--play:#2459ff;
--mark:#ffc23a;--track:#d5dce6;--code-bg:#141a24;--code-ink:#e6ebf3;--font:"Noto Sans JP";--mono:"IBM Plex Mono";}
"""
    return port, s, css_vars


def px(v, s):
    return f"{round(v * s)}px"


def reveal_times(n, dur, start=0.15, span=0.8):
    return [round(LEAD + dur * (start + span * i / max(n, 1)), 3) for i in range(n)]


def scene_html(r, W, H, rows, assets, theme_name="light"):
    port, s, css_root = theme(W, H, theme_name)
    cid, d, sid = r["id"], r["slot"], r["id"]
    
    # キャラクター配置の有無
    char_name = r.get("char", "")
    has_char = bool(char_name) and not HIDE_AVATAR  # --no-avatar：声はキャラのまま、絵は出さない

    # レイアウトパディング（縦動画はYouTube Shorts右側ボタン・下部タイトル帯との被りを避ける安全枠）
    if port:
        right_pad = px(160, s)
        pad = f"{px(380 if TOP_TITLE else 180, s)} {right_pad} {px(580, s)} {px(64, s)}"
    else:
        right_pad = px(140 if not has_char else 480, s)
        pad = f"{px(120, s)} {right_pad} {px(250, s)} {px(140, s)}"

    head = f'<div class="h">{html.escape(r["head"])}</div>' if r["head"] else ""
    body, js, css = "", "", ""
    T = r["type"]
    items = [x.strip() for x in r["src"].split("｜") if x.strip()]

    if T == "title" or T == "statement":
        sub = f'<div class="sub">{html.escape(r["src"])}</div>' if r["src"] and T == "title" else ""
        body = f'<div class="big" id="{sid}-big">{html.escape(r["head"] or r["cap_filled"])}</div>{sub}'
        js = f'tl.fromTo("#{sid}-big",{{opacity:0,y:30}},{{opacity:1,y:0,duration:0.5,ease:"power3.out"}},0.2);'
        css = f".big{{font-size:{px(96 if T == 'title' else 80, s)};font-weight:700;line-height:1.3;text-align:center;}}.sub{{font-size:{px(40, s)};color:var(--muted);text-align:center;margin-top:{px(24, s)}}}#w{{justify-content:center;}}"
        head = ""
    elif T == "numbers":
        rows_h = ""
        for i, it in enumerate(items):
            k, _, v = it.partition("=")
            num = re.match(r"([\d.,]+)(.*)", v)
            vv = f'{html.escape(num.group(1))}<small>{html.escape(num.group(2))}</small>' if num else html.escape(v)
            rows_h += f'<div class="nr{" hi" if i == len(items) - 1 else ""}" id="{sid}-n{i}"><span class="k">{html.escape(k)}</span><span class="v">{vv}</span></div>'
        body = rows_h
        for i, t in enumerate(reveal_times(len(items), r["dur"])):
            js += f'tl.fromTo("#{sid}-n{i}",{{opacity:0,y:30}},{{opacity:1,y:0,duration:0.45,ease:"power3.out"}},{t});'
        css = f".nr{{display:flex;align-items:baseline;justify-content:space-between;border-bottom:3px solid var(--line);padding-bottom:{px(16, s)};margin-bottom:{px(30, s)};}}.nr .k{{font-size:{px(60, s)};font-weight:700;}}.nr .v{{font-family:var(--mono);font-size:{px(110, s)};line-height:1;}}.nr small{{font-family:var(--font);font-size:{px(44, s)};color:var(--muted);margin-left:8px}}.nr.hi{{border-bottom-color:var(--play)}}.nr.hi .v{{color:var(--play)}}#w{{justify-content:center;}}"
    elif T == "steps":
        body = '<div class="steps">' + "".join(
            f'<div class="st" id="{sid}-s{i}"><b>{i + 1}</b><span>{html.escape(it)}</span></div>' for i, it in enumerate(items)) + "</div>"
        for i, t in enumerate(reveal_times(len(items), r["dur"])):
            js += f'tl.fromTo("#{sid}-s{i}",{{opacity:0,x:-30}},{{opacity:1,x:0,duration:0.4,ease:"power3.out"}},{t});'
        css = f".steps{{display:flex;flex-direction:column;gap:{px(22, s)};}}.st{{display:flex;align-items:center;gap:{px(26, s)};background:var(--panel);border:2px solid var(--line);padding:{px(22, s)} {px(28, s)};font-size:{px(44, s)};font-weight:700;}}.st b{{font-family:var(--mono);color:var(--play);font-size:{px(52, s)};min-width:{px(56, s)};}}"
    elif T == "table":
        src_rows = rows if (not r["src"] or r["src"] == "self") else list(csv.DictReader(open(resolve(r["src"]), encoding="utf-8-sig")))
        if src_rows is rows:
            data = [(x["id"], x.get("voice_filled", x["voice"])) for x in rows]
            cap = "The script of this video" if r.get("lang") == "en" else "この動画の台本そのもの"
        else:
            keys = list(src_rows[0].keys())[:2]
            data = [(x[keys[0]], x[keys[1]]) for x in src_rows][:8]
            cap = r["src"]
        trs = "".join(f'<tr id="{sid}-r{i}"><td class="n">{html.escape(a)}</td><td>{html.escape(b)}</td></tr>' for i, (a, b) in enumerate(data))
        body = f'<div class="sheet"><div class="cap">{html.escape(cap)}</div><table>{trs}</table></div>'
        for i, t in enumerate(reveal_times(len(data), r["dur"], 0.05, 0.5)):
            js += f'tl.fromTo("#{sid}-r{i}",{{opacity:0,x:-24}},{{opacity:1,x:0,duration:0.3}},{t});'
        css = f".sheet{{background:var(--panel);border:2px solid var(--line);}}.cap{{font-family:var(--mono);font-size:{px(28, s)};color:var(--muted);padding:{px(12, s)} {px(20, s)};border-bottom:2px solid var(--line);}}table{{border-collapse:collapse;width:100%;font-size:{px(30, s)};line-height:1.45;}}td{{border-bottom:1px solid var(--line);padding:{px(10, s)} {px(18, s)};vertical-align:top}}td.n{{font-family:var(--mono);color:var(--play);white-space:nowrap;width:1%;}}"
    elif T == "wave":
        wv = waveform(assets / f"vo_{r['id']}.mp3")
        bars = "".join(f'<i style="height:{max(4, int(v * 300 * s))}px"></i>' for v in wv)
        wave_note = f"Waveform of this scene's own voice ({r['dur']:.2f} sec)" if r.get("lang") == "en" else f"この場面の声そのものの波形（{r['dur']:.2f}秒）"
        body = f'<div class="quote">{html.escape(r["voice_filled"])}</div><div class="wave" id="{sid}-wave">{bars}</div><div class="note">{wave_note}</div>'
        js = f'tl.fromTo("#{sid}-wave i",{{scaleY:0.03}},{{scaleY:1,duration:0.25,ease:"power2.out",stagger:{r["dur"] / len(wv):.4f}}},{LEAD});'
        css = f".quote{{font-size:{px(42, s)};font-weight:700;background:var(--panel);border-left:10px solid var(--mark);padding:{px(20, s)} {px(26, s)};}}.wave{{height:{px(320, s)};display:flex;align-items:center;gap:4px;margin:{px(30, s)} 0;}}.wave i{{flex:1;background:var(--play);border-radius:3px;}}.note{{font-size:{px(28, s)};color:var(--muted)}}"
    elif T == "code":
        path, a, lines = code_lines(r["src"])
        lh = "".join(f'<div class="ln" id="{sid}-l{i}"><span class="no">{a + i}</span><span class="tx">{html.escape(l)}</span></div>' for i, l in enumerate(lines))
        body = f'<div class="code"><div class="cap">{html.escape(path)}（実物）</div><div class="lines">{lh}</div></div>'
        for i, t in enumerate(reveal_times(len(lines), r["dur"], 0.05, 0.6)):
            js += f'tl.fromTo("#{sid}-l{i}",{{opacity:0}},{{opacity:1,duration:0.2}},{t});'
        css = f".code{{background:var(--code-bg);color:var(--code-ink);border-radius:8px;overflow:hidden;}}.code .cap{{font-family:var(--mono);font-size:{px(28, s)};color:#9aa6b8;padding:{px(14, s)} {px(22, s)};border-bottom:1px solid #2a3240;}}.lines{{padding:{px(18, s)} {px(22, s)};}}.ln{{display:flex;gap:{px(20, s)};font-family:var(--mono);font-size:{px(32, s)};line-height:1.5;}}.no{{color:#6c7a90;min-width:{px(60, s)};text-align:right;}}.tx{{white-space:pre-wrap;word-break:break-all;flex:1;min-width:0;}}"
    elif T in ("screen", "footage", "aivideo"):
        f = resolve(r["src"])
        dest = assets / f"m_{r['id']}{f.suffix}"
        if not dest.exists():
            shutil.copy(f, dest)
        badge_label = {"footage": "実写素材", "aivideo": "AI生成"}.get(T)
        badge_html = f'<div class="badge-footage" data-layout-ignore>{badge_label}・{html.escape(r["license"])}</div>' if badge_label else ''
        if f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
            body = f'<div class="frame"><img id="{sid}-img" src="assets/{dest.name}">{badge_html}</div>'
            js = f'tl.fromTo("#{sid}-img",{{scale:1}},{{scale:1.06,duration:{d},ease:"none"}},0);'
        else:
            body = f'<div class="frame"><video id="{sid}-vid" class="clip" data-start="0" data-duration="{d}" src="assets/{dest.name}" muted playsinline></video>{badge_html}</div>'
        
        credit_txt = r["head"] or (f"{badge_label}（{r['license']}）" if badge_label else "画面録画（実物）")
        body += f'<div class="note" data-layout-allow-occlusion>{html.escape(credit_txt)}</div>'
        head = ""
        fit = "cover" if T in ("footage", "aivideo") else "contain"
        css = f".frame{{position:relative;flex:1;background:#0f141c;border-radius:12px;overflow:hidden;}}.frame video,.frame img{{position:absolute;left:0;top:0;width:100%;height:100%;object-fit:{fit};background:#0f141c;}}.badge-footage{{position:absolute;top:16px;right:16px;background:rgba(0,0,0,0.7);color:#38bdf8;font-weight:700;font-size:{px(28, s)};padding:4px 12px;border-radius:6px;border:1px solid #38bdf8;}}.note{{font-size:{px(28, s)};color:var(--muted);margin-top:{px(14, s)}}}"
    elif T == "shot":
        # 公式の画面などの実物＋大きな字（【】で囲んだ所を黄色で強める）。2026-12-01 伸びている解説ショートの作りに合わせた
        f = resolve(r["src"])
        dest = assets / f"m_{r['id']}{f.suffix}"
        if not dest.exists():
            shutil.copy(f, dest)
        tel = html.escape(r["head"] or "").replace("【", '<em>').replace("】", "</em>").replace("\\n", "<br>").replace(chr(10), "<br>")
        body = f'<div class="tel" id="{sid}-tel">{tel}</div><div class="shot"><img id="{sid}-img" src="assets/{dest.name}"></div>'
        js = f'tl.fromTo("#{sid}-tel",{{opacity:0,y:24}},{{opacity:1,y:0,duration:0.35,ease:"power3.out"}},0.1);'
        js += f'tl.fromTo("#{sid}-img",{{opacity:0,scale:0.96}},{{opacity:1,scale:1,duration:0.4,ease:"power2.out"}},0.2);tl.to("#{sid}-img",{{scale:1.04,duration:{d},ease:"none"}},0.6);'
        css = (f".tel{{font-size:{px(76, s)};font-weight:900;line-height:1.25;text-align:center;color:var(--ink);margin-bottom:{px(36, s)};}}"
               f".tel em{{font-style:normal;color:var(--play);background:linear-gradient(transparent 62%, var(--mark) 62%);}}"
               f".shot{{position:relative;border-radius:18px;overflow:hidden;background:#fff;box-shadow:0 16px 40px rgba(0,0,0,0.18);border:3px solid var(--line);}}"
               f".shot img{{display:block;width:100%;height:auto;max-height:{px(900, s)};object-fit:contain;}}#w{{justify-content:center;}}")
        head = ""
    elif T == "aiimage":
        f = resolve(r["src"])
        dest = assets / f"m_{r['id']}{f.suffix}"
        if not dest.exists():
            shutil.copy(f, dest)
        body = f'<div class="frame"><img id="{sid}-img" src="assets/{dest.name}"><div class="badge-ai">AI生成</div></div>'
        body += f'<div class="note">{html.escape(r["head"] or "画像生成AIによる背景")}</div>'
        js = f'tl.fromTo("#{sid}-img",{{scale:1}},{{scale:1.08,duration:{d},ease:"none"}},0);'
        head = ""
        css = f".frame{{position:relative;flex:1;background:#0f141c;border-radius:12px;overflow:hidden;}}.frame img{{position:absolute;left:0;top:0;width:100%;height:100%;object-fit:contain;background:#0f141c;}}.badge-ai{{position:absolute;top:16px;right:16px;background:rgba(0,0,0,0.7);color:#f59e0b;font-weight:700;font-size:{px(24, s)};padding:4px 12px;border-radius:6px;border:1px solid #f59e0b;}}.note{{font-size:{px(28, s)};color:var(--muted);margin-top:{px(14, s)}}}"
    elif T == "quiz":
        # クイズ形式: 問い ＋ 3択 ＋ カウントダウン (A10)
        q_head, _, q_opts = r["src"].partition("｜")
        opts = [o.strip() for o in q_opts.split(";") if o.strip()]
        opts_h = "".join(f'<div class="qz-opt" id="{sid}-opt{i}"><span class="qz-idx">{i+1}</span><span>{html.escape(opt)}</span></div>' for i, opt in enumerate(opts))
        body = f'<div class="quiz-box"><div class="qz-title">{html.escape(q_head)}</div><div class="qz-opts">{opts_h}</div><div class="qz-cd" id="{sid}-cd">3</div></div>'
        js = f'tl.fromTo(".qz-opt",{{opacity:0,y:20}},{{opacity:1,y:0,stagger:0.15}},0.3);'
        js += f'tl.to("#{sid}-cd",{{textContent:"2",duration:0.1}},{d*0.4:.2f});tl.to("#{sid}-cd",{{textContent:"1",duration:0.1}},{d*0.7:.2f});'
        css = f".quiz-box{{display:flex;flex-direction:column;gap:{px(24, s)};}}.qz-title{{font-size:{px(54, s)};font-weight:700;line-height:1.3;}}.qz-opts{{display:flex;flex-direction:column;gap:{px(16, s)};}}.qz-opt{{display:flex;align-items:center;gap:{px(20, s)};background:var(--panel);border:2px solid var(--line);padding:{px(20, s)} {px(24, s)};font-size:{px(42, s)};font-weight:700;border-radius:10px;}}.qz-idx{{background:var(--play);color:#fff;border-radius:50%;width:{px(52, s)};height:{px(52, s)};display:flex;align-items:center;justify-content:center;font-family:var(--mono);font-size:{px(34, s)};}}.qz-cd{{font-size:{px(72, s)};font-family:var(--mono);color:var(--mark);text-align:center;font-weight:700;margin-top:{px(12, s)}}}"
    elif T == "ng_to_ok":
        # NG → OK 比較形式 (A10)
        ng_txt, _, ok_txt = r["src"].partition("｜")
        body = f'<div class="comp-box"><div class="comp-card ng" id="{sid}-ng"><div class="comp-tag">❌ やりがちNG</div><div class="comp-body">{html.escape(ng_txt)}</div></div><div class="comp-card ok" id="{sid}-ok"><div class="comp-tag">⭕ これが正解</div><div class="comp-body">{html.escape(ok_txt)}</div></div></div>'
        js = f'tl.fromTo("#{sid}-ng",{{opacity:0,x:-30}},{{opacity:1,x:0,duration:0.4}},0.2);tl.fromTo("#{sid}-ok",{{opacity:0,x:30}},{{opacity:1,x:0,duration:0.4}},{d*0.45:.2f});'
        css = f".comp-box{{display:flex;flex-direction:column;gap:{px(32, s)};justify-content:center;}}.comp-card{{border-radius:14px;padding:{px(28, s)} {px(32, s)};display:flex;flex-direction:column;gap:{px(14, s)};border:3px solid;}}.comp-card.ng{{background:rgba(239,68,68,0.08);border-color:#ef4444;}}.comp-card.ng .comp-tag{{color:#ef4444;font-size:{px(36, s)};font-weight:700;}}.comp-card.ok{{background:rgba(34,197,94,0.08);border-color:#22c55e;}}.comp-card.ok .comp-tag{{color:#22c55e;font-size:{px(36, s)};font-weight:700;}}.comp-body{{font-size:{px(46, s)};font-weight:700;line-height:1.35;}}"
    elif T == "sheet":
        sp = sheet_spec(r["src"])
        import re as _re
        from openpyxl.utils import column_index_from_string as _ci
        cols = sorted({_re.match(r"[A-Z]+", c).group() for c in sp["cells"]}, key=_ci)
        rws = sorted({int(_re.search(r"\d+", c).group()) for c in sp["cells"]})
        refs = []
        if sp["formula"]:
            for m in _re.finditer(r"([A-Z]+\d+)(?::([A-Z]+\d+))?", sp["formula"][1:]):
                refs.append(m.group(0))
        palette = ["#2459ff", "#e8590c", "#0f9d58", "#9c27b0"]
        ref_color = {}
        for i, rf in enumerate(refs):
            for c in _cells(rf):
                ref_color.setdefault(c, palette[i % len(palette)])
        late = set(sp["fill"]) | ({sp["focus"]} if sp["focus"] else set())
        th = "<th></th>" + "".join(f"<th>{c}</th>" for c in cols)
        trs = ""
        for rr in rws:
            tds = ""
            for cc in cols:
                a = f"{cc}{rr}"
                txt = "" if a in sp["hide"] else sp["grid"].get(a, "")
                cls = "fx" if a == sp["focus"] else ("fl" if a in sp["fill"] else "")
                num = " num" if _re.fullmatch(r"[\d,.%\-]+", txt or "x") else ""
                inner = f'<span id="{sid}-v-{a}">{html.escape(txt)}</span>' if a in late else html.escape(txt)
                tds += f'<td id="{sid}-c-{a}" class="{cls}{num}">{inner}</td>'
            trs += f'<tr id="{sid}-r{rr}"><th>{rr}</th>{tds}</tr>'
        fbar = ""
        if sp["formula"]:
            chars = "".join(f'<i id="{sid}-k{i}">{html.escape(ch)}</i>' for i, ch in enumerate(sp["formula"]))
            fbar = f'<div class="fbar"><span class="fcell">{sp["focus"]}</span><span class="ftext" id="{sid}-ft">{chars}</span></div>'
        note = "図：見本の表の中身（Excel・Googleスプレッドシート共通の式）"
        body = f'{fbar}<div class="xg"><table id="{sid}-xg"><thead><tr>{th}</tr></thead><tbody>{trs}</tbody></table></div><div class="note">{note}</div>'
        js = f'tl.fromTo("#{sid}-xg tbody tr",{{opacity:0,y:12}},{{opacity:1,y:0,duration:0.25,stagger:0.05}},0.05);'
        for a in late:
            js += f'tl.set("#{sid}-v-{a}",{{opacity:0}},0);'
        if sp["formula"]:
            n = len(sp["formula"])
            t0, t1 = d * 0.15, d * 0.42
            js += f'tl.fromTo("#{sid}-ft i",{{opacity:0}},{{opacity:1,duration:0.01,stagger:{(t1 - t0) / max(n, 1):.4f}}},{t0:.3f});'
            js += f'tl.fromTo("#{sid}-c-{sp["focus"]}",{{boxShadow:"inset 0 0 0 0px #101722"}},{{boxShadow:"inset 0 0 0 4px #101722",duration:0.2}},{t0:.3f});'
            for c, col in ref_color.items():
                if c in sp["cells"]:
                    js += f'tl.to("#{sid}-c-{c}",{{boxShadow:"inset 0 0 0 4px {col}",backgroundColor:"{col}22",duration:0.25}},{t1:.3f});'
            js += f'tl.fromTo("#{sid}-v-{sp["focus"]}",{{opacity:0,scale:0.6}},{{opacity:1,scale:1,duration:0.35,ease:"back.out(2)"}},{d * 0.55:.3f});'
        for i, (a, t) in enumerate(zip(sp["fill"], reveal_times(len(sp["fill"]), d, 0.66, 0.2))):
            js += f'tl.fromTo("#{sid}-v-{a}",{{opacity:0,y:-10}},{{opacity:1,y:0,duration:0.25}},{t});'
            js += f'tl.fromTo("#{sid}-c-{a}",{{backgroundColor:"#ffc23a88"}},{{backgroundColor:"#ffffff00",duration:0.6}},{t});'
        tight = len(rws) > 6  # 7行以上は詰める（2026-12-08 A1:E7 で最後の行が字幕に隠れた）
        css = (f".fbar{{display:flex;align-items:center;gap:{px(18, s)};background:var(--panel);border:2px solid var(--line);border-radius:10px;padding:{px(12, s)} {px(20, s)};margin-bottom:{px(18, s)};font-family:var(--mono);}}"
               f".fcell{{font-weight:700;color:var(--muted);font-size:{px(30, s)};min-width:{px(70, s)};}}.ftext{{font-size:{px(46, s)};font-weight:700;}}.ftext i{{font-style:normal;}}"
               f".xg{{background:#fff;border:2px solid var(--line);border-radius:10px;overflow:hidden;}}.xg table{{border-collapse:collapse;width:100%;font-size:{px(29 if tight else 32, s)};}}"
               f".xg th{{background:#eef2f7;color:var(--muted);font-family:var(--mono);font-weight:500;font-size:{px(28, s)};padding:{px(4, s)} {px(8, s)};border:1px solid var(--line);}}"
               f".xg td{{border:1px solid var(--line);padding:{px(4 if tight else 8, s)} {px(14, s)};white-space:nowrap;color:#101722;height:{px(38 if tight else 46, s)};}}.xg td.num{{text-align:right;font-family:var(--mono);}}"
               f".xg td.fx{{font-weight:700;}}.note{{font-size:{px(28, s)};color:var(--muted);margin-top:{px(12, s)}}}")
    elif T == "slot":
        label = (r["src"] or "ここに素材が入ります").replace("\\n", "\n")
        body = f'<div class="slot"><div class="ph">{html.escape(label)}</div></div>'
        css = f".slot{{flex:1;border:4px dashed var(--play);border-radius:12px;display:flex;align-items:center;justify-content:center;}}.ph{{font-size:{px(52, s)};font-weight:700;color:var(--play);text-align:center;line-height:1.4;white-space:pre-line;}}"
    elif T == "link":
        slug = r["src"].strip().lower()
        url_text = f"growl-ai.com/go/{slug}"
        head_text = r["head"] or "詳しくはここ"
        body = f'<div class="link-wrap" id="{sid}-link"><div class="link-head">{html.escape(head_text)}</div><div class="link-card"><div class="link-prefix">URL</div><div class="link-url">{html.escape(url_text)}</div></div></div>'
        js = f'tl.fromTo("#{sid}-link",{{opacity:0,scale:0.92,y:20}},{{opacity:1,scale:1,y:0,duration:0.5,ease:"power3.out"}},0.2);'
        css = f".link-wrap{{display:flex;flex-direction:column;align-items:center;justify-content:center;width:100%;text-align:center;}}.link-head{{font-size:{px(56, s)};font-weight:700;color:var(--ink);margin-bottom:{px(40, s)};line-height:1.3;}}.link-card{{display:inline-flex;flex-direction:column;align-items:center;background:var(--panel);border:3px solid var(--play);border-radius:16px;padding:{px(36, s)} {px(48, s)};box-shadow:0 12px 32px rgba(0,0,0,0.12);max-width:100%;box-sizing:border-box;}}.link-prefix{{font-family:var(--font);font-size:{px(28, s)};font-weight:700;letter-spacing:0.1em;color:var(--muted);margin-bottom:{px(12, s)};text-transform:uppercase;}}.link-url{{font-family:var(--mono);font-size:{px(54 if port else 64, s)};font-weight:700;color:var(--play);letter-spacing:-0.01em;white-space:nowrap;}}#w{{justify-content:center;}}"
        head = ""
    elif T == "facts":
        cells = ""
        for i, it in enumerate(items):
            k, _, v = it.partition("=")
            cells += f'<div class="fc" id="{sid}-f{i}"><div class="k">{html.escape(k)}</div><div class="v">{html.escape(r["fills"].get(v.strip("{}"), v) if v.startswith("{") else v)}</div></div>'
        body = cells
        for i, t in enumerate(reveal_times(len(items), r["dur"])):
            js += f'tl.fromTo("#{sid}-f{i}",{{opacity:0,y:30}},{{opacity:1,y:0,duration:0.45}},{t});'
        css = f".fc{{border-bottom:3px solid var(--line);padding-bottom:{px(14, s)};margin-bottom:{px(36, s)};}}.fc .k{{font-size:{px(38, s)};color:var(--muted);}}.fc .v{{font-family:var(--mono);font-size:{px(100, s)};color:var(--play);line-height:1.15;}}#w{{justify-content:center;}}"
    elif T == "bars":
        parsed = bars_spec(r["src"])
        max_abs = max((abs(v) for _, v, _ in parsed), default=1.0) or 1.0
        neg_col = "#f87171" if theme_name == "dark" else "#dc2626"
        rows_h = ""
        for i, (k, v, raw_v) in enumerate(parsed):
            pct = max(6.0, min(100.0, abs(v) / max_abs * 100.0))
            cls = " neg" if v < 0 else (" hi" if i == len(parsed) - 1 else "")
            rows_h += (
                f'<div class="br{cls}" id="{sid}-b{i}">'
                f'<div class="br-top"><span class="br-k">{html.escape(k)}</span><span class="br-v">{html.escape(raw_v)}</span></div>'
                f'<div class="br-trk"><div class="br-fill" id="{sid}-bf{i}" style="width:{pct:.1f}%"></div></div>'
                f'</div>'
            )
        body = f'<div class="bars-box">{rows_h}</div>'
        for i, t in enumerate(reveal_times(len(parsed), r["dur"], 0.1, 0.72)):
            js += f'tl.fromTo("#{sid}-b{i}",{{opacity:0,y:18}},{{opacity:1,y:0,duration:0.32,ease:"power2.out"}},{t});'
            js += f'tl.fromTo("#{sid}-bf{i}",{{scaleX:0}},{{scaleX:1,duration:0.5,ease:"power3.out"}},{t + 0.08:.3f});'
        css = (
            f".bars-box{{display:flex;flex-direction:column;gap:{px(22, s)};justify-content:center;}}"
            f".br{{background:var(--panel);border:2px solid var(--line);border-radius:14px;padding:{px(18, s)} {px(24, s)};}}"
            f".br.hi{{border-color:var(--play);box-shadow:0 10px 28px rgba(0,0,0,0.10);}}"
            f".br.neg{{border-color:{neg_col};background:rgba(220,38,38,0.08);}}"
            f".br-top{{display:flex;justify-content:space-between;align-items:baseline;gap:{px(16, s)};margin-bottom:{px(12, s)};}}"
            f".br-k{{font-size:{px(38, s)};font-weight:700;}}"
            f".br-v{{font-family:var(--mono);font-size:{px(48, s)};font-weight:800;color:var(--ink);}}"
            f".br.hi .br-v{{color:var(--play);}}"
            f".br.neg .br-v{{color:{neg_col};}}"
            f".br-trk{{height:{px(22, s)};background:var(--track);border-radius:999px;overflow:hidden;}}"
            f".br-fill{{height:100%;background:var(--play);border-radius:999px;transform-origin:left center;}}"
            f".br.neg .br-fill{{background:{neg_col};}}"
            f"#w{{justify-content:center;}}"
        )
    elif T == "cta":
        nxt, question, slug = cta_spec(r["src"])
        is_en = (r.get("lang") == "en")
        ntag_col = "#fbbf24" if theme_name == "dark" else "#b45309"
        q_lbl = "Quick Question — Drop a comment" if is_en else "コメントで教えてください"
        next_lbl = "NEXT IN SERIES" if is_en else "次回の動画・シリーズ"
        sub_lbl = "Like & Subscribe so you don't miss it" if is_en else "高評価・チャンネル登録で次回を見逃さない"
        url_block = ""
        if slug:
            url_lbl = "Tool / Template" if is_en else "使っている道具・配布先"
            url_block = f'<div class="cta-url" id="{sid}-cu"><span class="cta-ulbl">{url_lbl}</span><span class="cta-utxt">growl-ai.com/go/{html.escape(slug)}</span></div>'
        body = (
            f'<div class="cta-box">'
            f'<div class="cta-q" id="{sid}-cq"><div class="cta-tag">{q_lbl}</div><div class="cta-qtxt">{html.escape(question)}</div></div>'
            f'<div class="cta-nx" id="{sid}-cn"><div class="cta-ntag">{next_lbl}</div><div class="cta-ntxt">{html.escape(nxt)}</div>'
            f'<div class="cta-pill" id="{sid}-cp">★ {sub_lbl}</div></div>'
            f'{url_block}'
            f'</div>'
        )
        js = f'tl.fromTo("#{sid}-cq",{{opacity:0,y:24}},{{opacity:1,y:0,duration:0.4,ease:"power3.out"}},0.12);'
        js += f'tl.fromTo("#{sid}-cn",{{opacity:0,scale:0.95,y:20}},{{opacity:1,scale:1,y:0,duration:0.42,ease:"back.out(1.4)"}},{min(0.45, d * 0.3):.3f});'
        if slug:
            js += f'tl.fromTo("#{sid}-cu",{{opacity:0,y:16}},{{opacity:1,y:0,duration:0.35,ease:"power2.out"}},{min(0.75, d * 0.52):.3f});'
        css = (
            f".cta-box{{display:flex;flex-direction:column;gap:{px(24, s)};justify-content:center;}}"
            f".cta-q{{background:var(--panel);border:3px solid var(--play);border-radius:18px;padding:{px(24, s)} {px(28, s)};}}"
            f".cta-tag{{font-size:{px(28, s)};font-weight:800;color:var(--play);margin-bottom:{px(10, s)};}}"
            f".cta-qtxt{{font-size:{px(44, s)};font-weight:800;line-height:1.35;}}"
            f".cta-nx{{background:var(--panel);border:3px solid #f59e0b;border-radius:18px;padding:{px(24, s)} {px(28, s)};display:flex;flex-direction:column;gap:{px(14, s)};}}"
            f".cta-ntag{{font-family:var(--mono);font-size:{px(28, s)};font-weight:800;color:{ntag_col};letter-spacing:0.05em;}}"
            f".cta-ntxt{{font-size:{px(40, s)};font-weight:700;line-height:1.35;}}"
            f".cta-pill{{align-self:flex-start;background:#ffd60a;color:#0b0f19;font-size:{px(30, s)};font-weight:900;padding:{px(10, s)} {px(24, s)};border-radius:999px;}}"
            f".cta-url{{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:{px(10, s)} {px(16, s)};background:var(--panel);border:2px solid var(--line);border-radius:14px;padding:{px(16, s)} {px(24, s)};}}"
            f".cta-ulbl{{font-size:{px(28, s)};color:var(--muted);font-weight:700;}}"
            f".cta-utxt{{font-family:var(--mono);font-size:{px(36, s)};font-weight:800;color:var(--play);white-space:nowrap;}}"
            f"#w{{justify-content:center;}}"
        )
        head = ""

    hcss = f".h{{font-size:{px(52, s)};font-weight:700;margin-bottom:{px(28, s)};line-height:1.3;}}"

    # A3 / R2: キャラクターHTMLと動き（口3段・体揺れ・まばたき・登場）
    char_html = ""
    char_css = ""
    if has_char:
        av_dir = FACTORY_DIR / "assets" / "avatar"  # 口を直した正本。外の video_assets には古い口が残っている（2026-10-30）
        for suffix in ("closed", "half", "opened", "blink"):
            src_f = av_dir / f"{char_name}_{suffix}.png"
            if src_f.exists():
                shutil.copy(src_f, assets / f"{char_name}_{suffix}.png")

        cw = px(360 if port else 440, s)
        c_bottom = px(140 if port else 60, s)
        c_right = px(30 if port else 40, s)
        char_html = f"""
<div class="char-wrap" id="{sid}-char">
  <img class="ch-img ch-base" src="assets/{char_name}_closed.png" />
  <img class="ch-img ch-layer" id="{sid}-ch-half" src="assets/{char_name}_half.png" style="opacity:0;" />
  <img class="ch-img ch-layer" id="{sid}-ch-opened" src="assets/{char_name}_opened.png" style="opacity:0;" />
  <img class="ch-img ch-layer" id="{sid}-ch-blink" src="assets/{char_name}_blink.png" style="opacity:0;" />
</div>
"""
        char_css = f"""
.char-wrap{{position:absolute;right:{c_right};bottom:{c_bottom};width:{cw};height:auto;z-index:15;pointer-events:none;}}
.ch-img{{width:100%;height:auto;display:block;filter:drop-shadow(0 12px 24px rgba(0,0,0,0.18));}}
.ch-layer{{position:absolute;left:0;top:0;}}
"""
        # 1. 登場（場面の始まりに下から50px持ち上がって入る 0.45秒）
        js += f'tl.fromTo("#{sid}-char",{{y:50,opacity:0}},{{y:0,opacity:1,duration:0.45,ease:"power2.out"}},0);'

        # 2. 体（声が鳴っている間、上下に2〜4px、1.6秒周期でゆっくり揺れる。登場完了の0.50秒後から開始）
        sway_start = max(0.50, LEAD)
        sway_dur = max(0.5, r["dur"] - (sway_start - LEAD))
        num_cycles = max(1, int(sway_dur / 1.6))
        js += f'tl.to("#{sid}-char",{{y:-3,duration:0.8,repeat:{num_cycles * 2 - 1},yoyo:true,ease:"sine.inOut"}},{sway_start:.3f});'
        js += f'tl.to("#{sid}-char",{{y:0,duration:0.25,ease:"sine.out"}},{LEAD + r["dur"]:.3f});'

        # 3. 口パク（3段切り替え: 閉じ/半分/開き）
        mouth_kfs = compute_mouth_keyframes(assets / f"vo_{r['id']}.mp3", r["dur"])
        for m_t, m_op in mouth_kfs:
            h_val = 1 if 0.3 <= m_op < 0.8 else 0
            o_val = 1 if m_op >= 0.8 else 0
            js += f'tl.to("#{sid}-ch-half",{{opacity:{h_val},duration:0.04}},{LEAD + m_t:.3f});'
            js += f'tl.to("#{sid}-ch-opened",{{opacity:{o_val},duration:0.04}},{LEAD + m_t:.3f});'
        js += f'tl.to("#{sid}-ch-half",{{opacity:0,duration:0.04}},{LEAD + r["dur"]:.3f});'
        js += f'tl.to("#{sid}-ch-opened",{{opacity:0,duration:0.04}},{LEAD + r["dur"]:.3f});'

        # 4. まばたき（2〜5秒ごとに約0.12秒閉じる。固定列）
        blink_times = [2.8, 5.9, 9.1, 12.3, 15.6, 18.9, 22.2, 25.5, 28.8, 32.1, 35.4]
        for bt in blink_times:
            if bt + 0.15 < r["slot"]:
                js += f'tl.to("#{sid}-ch-blink",{{opacity:1,duration:0.02}},{bt:.3f});'
                js += f'tl.to("#{sid}-ch-blink",{{opacity:0,duration:0.02}},{bt + 0.12:.3f});'

    return f"""<template>
<style>
{css_root}
#root{{position:absolute;inset:0;font-family:var(--font);color:var(--ink);}}
#w{{position:absolute;inset:{pad};display:flex;flex-direction:column;{"justify-content:center;" if port else ""}}}
.big,.h,.st span,.quote{{text-wrap:balance;word-break:auto-phrase;}}
{hcss}{css}{char_css}
</style>
<div id="root" data-composition-id="{cid}" data-width="{W}" data-height="{H}">
<div id="w">{head}{body}</div>
{char_html}
</div>
<script>
const tl = gsap.timeline({{ paused: true }});
{js}
window.__timelines["{cid}"] = tl;
</script>
</template>
"""


def captions_html(rows, starts, W, H, lang, theme_name="light"):
    port, s, css_root = theme(W, H, theme_name)
    groups = []
    for r in rows:
        text, d = r["cap_filled"], r["dur"]
        if lang == "ja":
            raw_parts = [p.strip() for p in re.split(r"(?<=[、。！？])|\s+/\s+|\s*(?:→|->)\s*", text) if p and p.strip()]
            parts = []
            max_ja = 24 if port else 36
            for rp in raw_parts:
                buf = rp
                while len(buf) > max_ja:
                    window = buf[:max_ja]
                    cut = -1
                    for sep_ch in ("・", "）", "」", "】", " ", "は", "を", "に", "で", "と", "が", "の"):
                        idx_sep = window.rfind(sep_ch, max_ja // 2)
                        if idx_sep > cut:
                            cut = idx_sep + 1
                    if cut <= 0:
                        cut = max_ja
                    parts.append(buf[:cut].strip())
                    buf = buf[cut:].strip()
                if buf:
                    parts.append(buf)
        else:
            words, parts, cur = text.split(), [], []
            for w in words:
                cur.append(w)
                if len(cur) >= 5 or re.search(r"[.,!?]$", w):
                    parts.append(" ".join(cur)); cur = []
            if cur:
                parts.append(" ".join(cur))
        total = sum(len(p) for p in parts) or 1
        t0 = starts[r["id"]] + LEAD
        for p in parts:
            seg = d * len(p) / total
            groups.append((p.rstrip("、"), round(t0, 3), round(t0 + seg, 3)))
            t0 += seg
    divs = "".join(f'<div class="g" id="cg{i}">{html.escape(p)}</div>' for i, (p, a, b) in enumerate(groups))
    js = "".join(f'tl.fromTo("#cg{i}",{{opacity:0}},{{opacity:1,duration:0.1}},{a});tl.to("#cg{i}",{{opacity:0,duration:0.1}},{b - 0.1:.3f});tl.set("#cg{i}",{{visibility:"hidden"}},{b:.3f});'
                 for i, (p, a, b) in enumerate(groups))
    has_char = any(bool(r.get("char")) for r in rows) and not HIDE_AVATAR
    if port:
        left_side = px(64, s)
        right_side = px(400 if has_char else 160, s)
        bottom = px(420, s)
        font_size = px(44, s)
    else:
        left_side = px(96, s)
        right_side = px(480 if has_char else 96, s)
        bottom = px(150, s)
        font_size = px(46, s)
    total = max(b for _, _, b in groups) + 2
    return f"""<template>
<style>{css_root}
#root{{position:absolute;inset:0;font-family:var(--font);}}
.g{{position:absolute;left:{left_side};right:{right_side};bottom:{bottom};text-align:center;font-size:{font_size};font-weight:700;color:var(--ink);background:var(--panel);backdrop-filter:blur(8px);border-radius:14px;padding:8px 18px;border:2px solid var(--line);box-shadow:0 8px 24px rgba(0,0,0,0.12);opacity:0;line-height:1.35;text-wrap:balance;word-break:auto-phrase;}}
</style>
<div id="root" data-composition-id="captions" data-width="{W}" data-height="{H}">
<div id="cap-box" class="clip" data-start="0" data-duration="{total:.3f}">{divs}</div>
</div>
<script>
const tl = gsap.timeline({{ paused: true }});
{js}
window.__timelines["captions"] = tl;
</script>
</template>
"""


def strip_html(rows, starts, TOTAL, W, H, theme_name="light"):
    port, s, css_root = theme(W, H, theme_name)
    has_char = any(bool(r.get("char")) for r in rows) and not HIDE_AVATAR
    if port:
        side_l = px(64, s)
        side_r = px(400 if has_char else 160, s)
        bot = px(340, s)
    else:
        side_l = px(96, s)
        side_r = px(480 if has_char else 96, s)
        bot = px(44, s)
    sc = "".join(
        f'<div class="sc" data-layout-allow-occlusion style="left:{starts[r["id"]] / TOTAL * 100:.3f}%;width:{r["slot"] / TOTAL * 100:.3f}%"><span data-layout-allow-occlusion>{html.escape(r["tag"])}</span></div>'
        for r in rows)
    left_px = int(side_l[:-2])
    right_px = int(side_r[:-2])
    width_px = W - left_px - right_px
    return f"""<template>
<style>{css_root}
#root{{position:absolute;inset:0;}}
#strip-box{{position:absolute;left:{side_l};right:{side_r};bottom:{bot};height:{px(56, s)};}}
.lane{{position:absolute;inset:0;background:var(--track);border-radius:8px;overflow:hidden;}}
.sc{{position:absolute;top:6px;bottom:6px;border-right:3px solid var(--ground);background:#b9c4d3;font-family:var(--font);font-size:{px(28, s)};color:#0f172a;padding:2px 12px;overflow:hidden;white-space:nowrap;}}
#playhead{{position:absolute;top:-12px;bottom:-12px;left:0;width:4px;background:var(--play);}}
</style>
<div id="root" data-composition-id="strip" data-width="{W}" data-height="{H}">
<div id="strip-box" class="clip" data-start="0" data-duration="{TOTAL}" data-layout-allow-overflow><div class="lane"></div>{sc}<div id="playhead" data-layout-allow-occlusion></div></div>
</div>
<script>
const tl = gsap.timeline({{ paused: true }});
tl.fromTo("#playhead",{{x:0}},{{x:{width_px - 4},duration:{TOTAL},ease:"none"}},0);
window.__timelines["strip"] = tl;
</script>
</template>
"""


def index_html(rows, starts, TOTAL, W, H, strip, bgm_file=None, sfx_events=None, theme_name="light"):
    port, s, css_root = theme(W, H, theme_name)
    hosts = "".join(
        f'<div id="{r["id"]}" data-composition-id="{r["id"]}" data-composition-src="compositions/{r["id"]}.html" data-start="{starts[r["id"]]}" '
        f'data-duration="{r["slot"]}" data-track-index="1" data-track-kind="graphics" data-width="{W}" data-height="{H}"></div>\n' for r in rows)
    audios = "".join(
        f'<audio id="vo-{r["id"]}" class="clip" data-start="{starts[r["id"]] + LEAD:.3f}" data-duration="{r["dur"]}" data-track-index="3" data-volume="1" src="assets/vo_{r["id"]}.mp3"></audio>\n'
        for r in rows)
    top_host = ""
    if TOP_TITLE:
        series, _, ttl = TOP_TITLE.partition("｜")
        if not ttl:
            series, ttl = "", series
        ser_h = f'<div class="tt-ser">{html.escape(series)}</div>' if series else ""
        top_host = (f'<div id="topt" class="clip" data-start="0" data-duration="{TOTAL}" data-track-index="7" style="position:absolute;left:0;right:0;top:0;z-index:30;'
                    f'padding:{px(70, s)} {px(60, s)} {px(30, s)};text-align:center;background:linear-gradient(var(--ground) 82%, transparent);">'
                    f'{ser_h}<div class="tt-main">{html.escape(ttl).replace(chr(92) + "n", "<br>")}</div></div>')
    strip_host = (f'<div id="strip" data-composition-id="strip" data-composition-src="compositions/strip.html" data-start="0" data-duration="{TOTAL}" '
                  f'data-track-index="4" data-track-kind="graphics" data-width="{W}" data-height="{H}" style="z-index:20"></div>') if strip else ""

    bgm_tag = ""
    if bgm_file:
        # A1: BGMダッキング（声がある間は音量 0.04、最後フェードアウト）
        bgm_tag = f'<audio id="bgm" class="clip" data-start="0" data-duration="{TOTAL}" data-track-index="5" data-volume="1" src="assets/{bgm_file.name}"></audio>\n'

    sfx_tags = ""
    if sfx_events:
        for idx, ev in enumerate(sfx_events):
            sfx_tags += f'<audio id="sfx-{idx}" class="clip" data-start="{ev["time"]:.3f}" data-duration="{ev["dur"]:.2f}" data-track-index="6" data-volume="{ev.get("vol", 0.3)}" src="assets/{ev["filename"]}"></audio>\n'

    tt_ser_fg = "#07111d" if theme_name == "dark" else "#fff"
    return f"""<!doctype html>
<html lang="ja"><head><meta charset="UTF-8" /><meta name="viewport" content="width={W}, height={H}" />
<script src="https://cdn.jsdelivr.net/npm/gsap@3.14.2/dist/gsap.min.js"></script>
<style>{css_root}
*{{margin:0;padding:0;box-sizing:border-box;}}
html,body{{width:{W}px;height:{H}px;overflow:hidden;background:var(--ground);}}
#root{{width:100%;height:100%;position:relative;}} #bg{{position:absolute;inset:0;background:var(--ground);}}
.tt-ser{{display:inline-block;font-family:var(--font);font-size:{px(34, s)};font-weight:700;color:{tt_ser_fg};background:var(--play);border-radius:999px;padding:4px {px(26, s)};margin-bottom:{px(16, s)};}}
.tt-main{{font-family:var(--font);font-size:{px(62, s)};font-weight:900;color:var(--ink);line-height:1.25;text-wrap:balance;word-break:auto-phrase;}}
</style></head><body>
<div id="root" data-composition-id="main" data-start="0" data-duration="{TOTAL}" data-width="{W}" data-height="{H}">
<div id="bg" class="clip" data-start="0" data-duration="{TOTAL}" data-track-index="0"></div>
{hosts}<div id="captions" data-composition-id="captions" data-composition-src="compositions/captions.html" data-start="0" data-duration="{TOTAL}" data-track-index="2" data-track-kind="captions" data-width="{W}" data-height="{H}"></div>
{strip_host}
{top_host}
{audios}{bgm_tag}{sfx_tags}</div>
<script>const tl = gsap.timeline({{ paused: true }}); window.__timelines["main"] = tl;</script>
</body></html>
"""


# ---------------- 全体 ----------------
def main():
    global ENV
    ap = argparse.ArgumentParser(description="動画工場：台本の表1枚から声・字幕・HyperFramesでMP4自動生成")
    ap.add_argument("script")
    ap.add_argument("--out")
    ap.add_argument("--lang", default="ja", choices=["ja", "en"])
    ap.add_argument("--vertical", action="store_true")
    ap.add_argument("--theme", default="light", choices=["light", "dark", "warm"])
    ap.add_argument("--bgm", help="BGM音声ファイルパス（指定なしでも自律生成LofiBGMを適用）")
    ap.add_argument("--no-bgm", action="store_true", help="BGMを無効化")
    ap.add_argument("--no-sfx", action="store_true", help="効果音を無効化")
    ap.add_argument("--voice", default="edge", choices=["edge", "gemini", "voicevox"])
    ap.add_argument("--premiere", action="store_true", help="Premiere XMLを書き出し")
    ap.add_argument("--no-strip", action="store_true")
    ap.add_argument("--no-render", action="store_true")
    ap.add_argument("--no-avatar", action="store_true", help="キャラの声は使い、絵は出さない（画面を実物に使う）")
    ap.add_argument("--top-title", default="", help="動画の上にずっと出す題。「シリーズ名｜題」で上に小さな札も出す")
    a = ap.parse_args()

    global TOP_TITLE, HIDE_AVATAR
    TOP_TITLE = a.top_title.strip()
    HIDE_AVATAR = a.no_avatar
    ENV = tool_env()
    script = Path(a.script).resolve()
    name = script.stem + (T("_縦", "_vertical") if a.vertical else T("_横", "_wide")) + f"_{a.lang}"  # 手元の app.py は日本語の名前を読む＝既定は変えない
    out = Path(a.out).resolve() if a.out else REPO / "output" / "videos" / name
    proj = out / "project"
    W, H = (1080, 1920) if a.vertical else (1920, 1080)

    rows = read_script(script, a.lang)
    check_script(rows, lang=a.lang)

    hist = json.loads(HISTORY.read_text(encoding="utf-8")) if HISTORY.exists() else {}
    fills = {"費用": "0円"}
    if name in hist:
        sec = hist[name]["render_seconds"]
        fills["前回の書き出し"] = f"{int(sec // 60)}分{int(sec % 60)}秒" if sec >= 60 else f"{int(sec)}秒"

    if proj.exists():
        shutil.rmtree(proj)
    (proj / "assets").mkdir(parents=True)
    (proj / "compositions").mkdir()
    (proj / "package.json").write_text(json.dumps({"name": "video", "private": True, "type": "module"}), encoding="utf-8")
    (proj / "meta.json").write_text(json.dumps({"id": name, "name": name}, ensure_ascii=False), encoding="utf-8")

    asyncio.run(make_voices(rows, a.lang, proj / "assets", fills, voice_opt=a.voice))

    starts, t = {}, 0.0
    for i, r in enumerate(rows):
        r["slot"] = round(LEAD + r["dur"] + TAIL + (END_HOLD if i == len(rows) - 1 else 0), 3)
        r["fills"] = fills
        starts[r["id"]] = round(t, 3)
        t += r["slot"]
    TOTAL = round(t, 3)
    fills["長さ"] = f"{TOTAL:.0f} sec" if a.lang == "en" else f"{TOTAL:.0f}秒"

    # A1 / R3: BGMファイルの準備（なおの3曲プリセット対応、120Hzカット、alimiter=-1.5dBTP、フェードアウト）
    bgm_dest = None
    bgm_info = None
    if not a.no_bgm:
        bgm_key = a.bgm or "clean"
        bgm_map = {
            "union": ASSET_ROOT / "bgm" / "union.m4a",
            "tropical": ASSET_ROOT / "bgm" / "tropical_sax_grove.m4a",
            "clean": ASSET_ROOT / "bgm" / "clean_tide.m4a",
        }
        if bgm_key in bgm_map:
            bgm_src = bgm_map[bgm_key]
        else:
            cand = Path(bgm_key)
            if cand.is_absolute() and cand.exists():
                bgm_src = cand
            elif (ASSET_ROOT / "bgm" / bgm_key).exists():
                bgm_src = ASSET_ROOT / "bgm" / bgm_key
            elif (ASSET_ROOT / "bgm" / f"{bgm_key}.m4a").exists():
                bgm_src = ASSET_ROOT / "bgm" / f"{bgm_key}.m4a"
            elif resolve(bgm_key).exists():
                bgm_src = resolve(bgm_key)
            else:
                bgm_src = ASSET_ROOT / "bgm" / "clean_tide.m4a"

        if bgm_src.exists():
            bgm_dest = proj / "assets" / f"bgm_{bgm_src.stem}.wav"
            fo_start = max(0.0, TOTAL - 1.2)
            voice_intervals = []
            for r in rows:
                if r.get("dur", 0) > 0:
                    v_start = round(starts[r["id"]] + LEAD, 3)
                    v_end = round(v_start + r["dur"], 3)
                    voice_intervals.append((v_start, v_end))

            duck_af = build_bgm_ducking_filter(voice_intervals, BGM_UNDER_VOICE, BGM_BETWEEN, BGM_RAMP)
            subprocess.run([
                exe("ffmpeg"), "-y", "-i", str(bgm_src),
                "-t", str(TOTAL),
                "-af", f"{duck_af},highpass=f=120,alimiter=limit=-1.5dB:level=false,afade=t=out:st={fo_start:.2f}:d=1.2",
                "-ar", "44100", "-ac", "2",
                str(bgm_dest)
            ], check=True, capture_output=True, env=ENV)

            origin_file = ASSET_ROOT / "bgm" / "出どころ.json"
            origin_data = {}
            if origin_file.exists():
                try:
                    origin_data = json.loads(origin_file.read_text(encoding="utf-8"))
                except Exception:
                    raw_txt = origin_file.read_text(encoding="utf-8")
                    origin_data = json.loads(re.sub(r'\\(?![/"\\bfnrtu])', r'\\\\', raw_txt))
            bgm_info = origin_data.get(bgm_src.name, {
                "元のファイル": str(bgm_src),
                "曲の情報": bgm_src.stem,
                "出どころ": "外部BGM",
            })
            if "測った値" in bgm_info:
                bgm_info["元の音楽ファイルの値"] = bgm_info.pop("測った値")
            import math
            bgm_info["under_voice_volume"] = BGM_UNDER_VOICE
            bgm_info["under_voice_db"] = f"{20 * math.log10(BGM_UNDER_VOICE):.1f}dB"
            bgm_info["between_volume"] = BGM_BETWEEN
            bgm_info["between_db"] = f"{20 * math.log10(BGM_BETWEEN):.1f}dB"
            bgm_info["ramp_sec"] = BGM_RAMP
            bgm_info["highpass"] = "120Hz"
            bgm_info["alimiter"] = "-1.5dBTP"
            bgm_info.pop("ducking_volume", None)
            bgm_info.pop("ducking_db", None)

    # A2 / R3: 効果音（SFX）イベントの登録（HyperFrames公式mp3のみ、1動画3回まで）
    sfx_events = []
    sfx_hashes = {}
    if not a.no_sfx and HF_SFX_DIR.exists():
        import hashlib
        sfx_copied = set()
        if len(rows) > 1:
            sfx_events.append({"time": round(starts[rows[1]["id"]], 3), "filename": "whoosh.mp3", "dur": 0.35, "vol": 0.25, "scene": rows[1]["id"], "type": "transition"})
            sfx_copied.add("whoosh.mp3")

        for idx, r in enumerate(rows):
            if r["type"] in ("numbers", "facts", "quiz", "steps", "ng_to_ok"):
                pop_t = round(starts[r["id"]] + LEAD + 0.15, 3)
                sfx_events.append({"time": pop_t, "filename": "pop.mp3", "dur": 0.15, "vol": 0.30, "scene": r["id"], "type": "pop"})
                sfx_copied.add("pop.mp3")
                break

        last_r = rows[-1]
        cl_t = round(starts[last_r["id"]] + LEAD + 0.1, 3)
        sfx_events.append({"time": cl_t, "filename": "click-soft.mp3", "dur": 0.15, "vol": 0.25, "scene": last_r["id"], "type": "click"})
        sfx_copied.add("click-soft.mp3")

        sfx_events = sfx_events[:3]

        for fn in sfx_copied:
            src_f = HF_SFX_DIR / fn
            if src_f.exists():
                shutil.copy(src_f, proj / "assets" / fn)
                data = (proj / "assets" / fn).read_bytes()
                sfx_hashes[fn] = hashlib.md5(data).hexdigest()

    # Compositions HTML 生成
    for r in rows:
        (proj / "compositions" / f"{r['id']}.html").write_text(scene_html(r, W, H, rows, proj / "assets", theme_name=a.theme), encoding="utf-8")
    (proj / "compositions" / "captions.html").write_text(captions_html(rows, starts, W, H, a.lang, theme_name=a.theme), encoding="utf-8")
    if not a.no_strip:
        (proj / "compositions" / "strip.html").write_text(strip_html(rows, starts, TOTAL, W, H, theme_name=a.theme), encoding="utf-8")
    (proj / "index.html").write_text(index_html(rows, starts, TOTAL, W, H, not a.no_strip, bgm_file=bgm_dest, sfx_events=sfx_events, theme_name=a.theme), encoding="utf-8")

    # HyperFrames 検査
    # CI=1: 画面なしで check を呼ぶと HyperFrames が project の中で5分待つ裏の処理（warmCheck）を起こし、
    # 5分以内に同じ台本を作り直すと project を消せず止まる（2026-12-05 一覧→書き出しで実測）。CI では起こさない作り
    r = run([NPX, "--yes", HF, "check", "--json"], cwd=proj, check=False, extra_env={"CI": "1"})
    j = json.loads(r.stdout[r.stdout.find("{"):])
    errors = [f"{sec}:{f['code']}:{f['message'][:140]}" for sec, v in j.items() if isinstance(v, dict) and "findings" in v
              for f in v["findings"] if f["severity"] == "error"]
    warns = [f"{sec}:{f['code']}:{f['message'][:140]}" for sec, v in j.items() if isinstance(v, dict) and "findings" in v
             for f in v["findings"] if f["severity"] == "warning"]
    if errors:
        raise SystemExit(T("HyperFrames の検査でエラー:\n", "HyperFrames check found errors:\n") + "\n".join(errors))

    # 確認用の一覧
    ats = ",".join(f"{starts[r['id']] + r['slot'] * 0.75:.2f}" for r in rows)
    snap = run([NPX, "--yes", HF, "snapshot", "--at", ats], cwd=proj)
    sheet = re.search(r"(\S+contact-sheet\.jpg)", snap.stdout)
    if sheet:
        shutil.copy(Path(sheet.group(1)) if Path(sheet.group(1)).is_absolute() else proj / sheet.group(1), out / T("確認用_一覧.jpg", "preview_all_scenes.jpg"))

    report = {
        "name": name,
        "size": f"{W}x{H}",
        "lang": a.lang,
        "theme": a.theme,
        "voice": a.voice,
        "scenes_count": len(rows),
        "video_seconds": TOTAL,
        "bgm": bgm_info,
        "sfx": {
            "count": len(sfx_events),
            "events": sfx_events,
            "hashes": sfx_hashes,
        },
        "voices": {r["id"]: r.get("voice_name", "") for r in rows},
        "scenes": [{
            "id": r["id"],
            "type": r["type"],
            "char": r["char"],
            "voice": r.get("voice_name", ""),
            "dur": r["dur"],
            "slot": r["slot"],
        } for r in rows],
        "characters_used": list({r["char"] for r in rows if r["char"]}),
        "music_credits": T("不要（なお決定 2026-10-24）", "none needed"),
        "check_warnings": warns,
        "script": str(script),
    }

    if not a.no_render:
        mp4 = out / f"{name}.mp4"
        t0 = time.time()
        run([NPX, "--yes", HF, "render", "--quality", "delivery", "--output", str(mp4)], cwd=proj)
        sec = round(time.time() - t0, 1)
        dur = probe_dur(mp4)
        streams = run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,sample_rate", "-of", "compact", str(mp4)]).stdout
        loud_res = run(["ffmpeg", "-hide_banner", "-i", str(mp4), "-af", "loudnorm=print_format=summary", "-f", "null", "-"]).stderr
        loud = re.search(r"Input Integrated:\s*(-?[\d.]+)", loud_res)
        tp_match = re.search(r"Input True Peak:\s*(-?[\d.]+)", loud_res)
        problems = []
        if abs(dur - TOTAL) > 0.6:
            problems.append(T(f"長さが合わない（想定{TOTAL:.1f}秒・実際{dur:.1f}秒）", f"Wrong length (expected {TOTAL:.1f} s, got {dur:.1f} s)"))
        if "codec_type=audio" not in streams:
            problems.append(T("音が入っていない", "No audio in the file"))
        
        # A8: Premiere XML 出力
        xml_path = None
        if a.premiere and export_silence_cut_xml is not None:
            xml_p = out / f"{name}.xml"
            try:
                export_silence_cut_xml(media_path=str(mp4), output_xml_path=str(xml_p))
                xml_path = str(xml_p)
            except Exception as e:
                problems.append(T(f"Premiere XML書き出し失敗: {e}", f"Premiere XML export failed: {e}"))

        report.update({
            "mp4": str(mp4),
            "render_seconds": sec,
            "measured_seconds": round(dur, 2),
            "loudness_lufs": float(loud.group(1)) if loud else None,
            "true_peak": float(tp_match.group(1)) if tp_match else None,
            "premiere_xml": xml_path,
            "problems": problems,
        })
        hist[name] = {"render_seconds": sec, "at": time.strftime("%Y-%m-%d %H:%M")}
        HISTORY.parent.mkdir(parents=True, exist_ok=True)
        HISTORY.write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")

    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=1))
    if report.get("problems"):
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except ScriptError as e:
        sys.exit(T(f"台本の誤り:\n{e}", f"Script error:\n{e}"))
