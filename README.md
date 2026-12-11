# Claude Reels Skill - Free Reel Factory

**Free AI reel generator from text. No watermark. No sign-up. Runs on your computer.**
A Claude Code skill that turns one idea into a vertical reel (Instagram Reels, TikTok, YouTube Shorts).

- $0 a month. No weekly video cap.
- A 23-second vertical reel rendered in 86 seconds on an ordinary laptop (our test, Dec 2026).
- 1 CSV in, 1 MP4 out. No editing app.

**Watch a sample reel made with it:** https://huggingface.co/spaces/nao1026/claude-reels-skill

**How it works, step by step, and its limits:** https://growl-ai.com/guides/claude-reels-skill


Write one CSV. Get a vertical reel (or a 16:9 video) with voice, captions, motion graphics and a time bar.
Runs on your own computer. No subscription, no API bill, no upload of your footage to anyone.

It is a free, do-it-yourself alternative to paid "AI reel studio" services that plug into Claude.
You write (or ask Claude to write) the script table; the factory renders it the same way every time.

## What makes it different: it refuses to ship made-up numbers

Before it renders anything, it checks the script and stops when:

- a scene has a number but the `basis` column is empty -> **render stops**
- absolute claims (any word in the `BANNED` list in factory.py; add your own) -> **render stops**
- stock or AI footage without `credit` and `license` -> **render stops**
- AI-generated images and clips get an "AI generated" badge automatically
- the finished file is measured: wrong length (off by 0.6 s+) or no audio -> **marked failed**

## Quick start

Needs: Python 3.11+, Node.js 22+, FFmpeg/ffprobe, `pip install edge-tts numpy`.

Install it as a Claude Code plugin:

```
/plugin marketplace add naoanao/claude-reels-skill
/plugin install free-reel-factory@claude-reels-skill
```

Or with the skills CLI: `npx skills add naoanao/claude-reels-skill`

Or run it by hand:

```bash
git clone https://github.com/naoanao/claude-reels-skill
cd claude-reels-skill/skills/free-reel-factory
python factory.py sample_reel_en.csv --vertical --lang en --no-render   # check only (fast)
python factory.py sample_reel_en.csv --vertical --lang en               # render the MP4
```

Output (in the folder you run it from): `output/videos/<name>_vertical_en/`
- `<name>.mp4` - the reel
- `preview_all_scenes.jpg` - one frame per scene; look at it before you post
- `report.json` - length, render time, loudness (LUFS), warnings

## The script table

| column | required | what goes in it |
|---|---|---|
| scene | yes | short id (s1, s2 ...) |
| type | yes | one of the scene types below |
| voice | yes | the line the narrator reads |
| heading | | big text on screen |
| source | | content for the scene type |
| basis | if there is a number | where the number comes from. **Empty = stop.** |
| label | | name shown on the time bar |
| credit / license | for footage | where the clip came from and its license |

Scene types: `title`, `numbers`, `bars`, `steps`, `statement`, `cta`, `quiz`, `ng_to_ok`, `table`,
`code`, `screen`, `shot`, `footage`, `aivideo`, `aiimage`, `slot`, `facts`, `wave`, `sheet`.
Examples: `bars` -> `Price=5$｜Milk=-1.6$｜Left=3.1$` ; `steps` -> `Check｜Cut｜Change` ;
`cta` -> `Next: croissant｜Which drink next?`

## Use it from Claude Code

After installing (above), ask:
"Make a 30-second reel explaining why our latte price went up." Claude writes the CSV,
leaves `basis` empty for you to fill, runs the check, and renders after you fill it.

## Honest limits (this version)

- Voices use free Microsoft Edge TTS (needs internet). No voice cloning, no avatars of you.
- It does not post anywhere. You post the MP4 yourself.
- Skip the `link` scene type and the third (URL) part of `cta`: they point to the author's own short links.
- Character avatars (`character` column) are not included in this kit.

## Made by

Keitom, who runs small-business tools at growl-ai.com.
The sample reel is a cafe price-change explainer; the cost numbers behind videos like it come from
our food-cost kits: https://growl-ai.com/store/en?ref=gh-reel

License: MIT.
