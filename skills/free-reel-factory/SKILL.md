---
name: free-reel-factory
description: Turn an idea into a vertical reel or 16:9 video with the local Free Reel Factory (CSV script -> voice, captions, motion graphics, MP4). Use when the user asks for a reel, short, TikTok, YouTube Short or explainer video for their business.
---

# Free Reel Factory

1. Ask (or infer) the one thing the video must say and who watches it. Keep it to 4-7 scenes, 20-45 seconds.
2. Write `<name>.csv` with columns `scene,type,label,heading,voice,source,basis`.
   - Use only facts the user gave you. Do not add numbers, names or tools they did not mention.
   - **Leave `basis` empty.** If a scene has a number, tell the user which row needs its source.
   - Wrap any cell that contains a comma in double quotes.
3. `factory.py` sits in the same folder as this SKILL.md. Run it from the user's project folder (the video goes to `output/videos/` there):
   `python <this skill folder>/factory.py <name>.csv --vertical --lang en --no-render` and fix what it reports.
4. Show the user `preview_all_scenes.jpg` (one frame per scene). Render only after they fill every `basis` and say go:
   `python <this skill folder>/factory.py <name>.csv --vertical --lang en`
5. Report the MP4 path and the length/loudness from `report.json`. Never post it yourself.

Scene types and their `source` format are in README.md.
