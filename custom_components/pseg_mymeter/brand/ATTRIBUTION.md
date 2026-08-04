# Brand image attribution

These icons are original compositions: a rounded-square background with a
glyph from **[Material Design Icons](https://pictogrammers.com/library/mdi/)**
(the `meter-electric` glyph), the same icon set Home Assistant itself ships.

- **Glyph source:** Material Design Icons by Pictogrammers
- **License:** Apache License 2.0 —
  <https://github.com/Templarian/MaterialDesign/blob/master/LICENSE>
- **Modifications:** recoloured white and placed on a slate gradient
  background; rendered to PNG at 256×256 and 512×512.

No PSE&G, Public Service Enterprise Group, Sensus, Xylem or Accelerated
Innovations trademark, logo or brand asset is used here, and none should be
added. This is an unofficial, community-built integration; using the utility's
own mark could imply endorsement it does not have, and Home Assistant's brand
guidelines separately forbid custom integrations from using Home Assistant
branding for the same reason.

## Files

| File | Size | Used when |
|---|---|---|
| `icon.png` | 256×256 | Default / light theme |
| `icon@2x.png` | 512×512 | Default, hDPI displays |
| `dark_icon.png` | 256×256 | Dark theme (lighter background so it does not sink into the page) |
| `dark_icon@2x.png` | 512×512 | Dark theme, hDPI displays |

Home Assistant 2026.3+ serves brand images straight from this folder, taking
priority over the brands CDN — so no submission to `home-assistant/brands` is
required, and the icons work offline. See the
[Brands Proxy API announcement](https://developers.home-assistant.io/blog/2026/02/24/brands-proxy-api).

## Regenerating

The source SVGs and the render script live outside this repo. To rebuild:
fetch the glyph path from
`https://raw.githubusercontent.com/Templarian/MaterialDesign/master/svg/meter-electric.svg`,
place it on a `rx=7` rounded rect in a `0 0 32 32` viewBox with the glyph
translated by `(4, 4)`, and render with `cairosvg` at 256 and 512 px.
Backgrounds: light `#334E68 → #1F3446`, dark `#5B7FA6 → #3E5F80`.
