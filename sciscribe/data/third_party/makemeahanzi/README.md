# Make Me a Hanzi stroke medians (bundled data, Arphic Public License)

This folder is **third-party data**, not sciscribe code. It is licensed under the
**Arphic Public License** (`ARPHICPL.TXT`, upstream notice in `COPYING`); the
sciscribe source code stays MIT. Do not move these files out of this folder
without their licence files.

- File: `makemeahanzi_medians_9574.jsonl.gz` - 9,574 characters, one JSON object per
  line `{"character": "电", "medians": [[[x, y], ...], ...]}` in the upstream
  1024-unit y-up grid (y = 900 at the top of the em). Stroke order and direction
  are upstream's; only the outline field `strokes` was dropped.
- sha256: `4b8f68e773a8a4f9987cd74efc111c3d4d2bc7d96b3d1e5b15b9b4544f3a0bc3`
  (byte-identical to `projects/sciscribe/assets/fonts/makemeahanzi/` in the
  collaboration repository, delivered by FONT-010; the file has a UTF-8 BOM and
  CRLF line ends, which the loader tolerates).
- Provenance check (2026-12-22): every one of the 9,574 `medians` arrays is
  identical to `graphics.txt` on https://github.com/skishore/makemeahanzi master
  (sha256 of that graphics.txt: `a28c478b5178e98f67f510b2d52fde08a69dc664654ef43498253b9b764d46ee`);
  no extra or missing characters.
- Upstream sources of graphics.txt: Arphic PL KaitiM GB and Arphic PL UKai.

Used by `sciscribe.fonts.cjk.hanzi_cjk_set()` as the default Chinese glyph
source (glyphs normalised to the 1000-UPM grid at load time; nothing derived is
written back). Select the old Noto skeletons with `SCISCRIBE_CJK_SOURCE=noto` or
`--cjk-source noto`. Glyphs, `.slfont` files or other data derived from this
file remain under the Arphic Public License.
