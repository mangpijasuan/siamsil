# Siamsil master brand

The approved direction is a monochrome four-tile S emblem paired with the angular SIAMSIL wordmark. The emblem is preserved from the previous header; the wordmark is reconstructed as vector paths from the owner's reference. There is no `TECHNOLOGIES` subtitle or multicolored lettering.

## Vector masters

| File | Purpose |
|---|---|
| `public/siamsil-s-emblem.svg` | Standalone French Navy S mark; also usable as an alpha mask |
| `public/siamsil-wordmark.svg` | Angular SIAMSIL letterforms |
| `public/siamsil-lockup-white.svg` | Horizontal transparent logo for navy or dark surfaces |
| `public/siamsil-lockup-navy.svg` | Horizontal transparent logo for light surfaces |
| `public/siamsil-mark.svg` | White emblem on French Navy app-icon tile |

Use French Navy `#183153` and white `#FFFFFF` for the logo. Gold `#D4AF37` remains an interface accent, not a color inside the logo. Keep the emblem and wordmark proportions as supplied in the lockup; use the standalone emblem when space is limited. Do not add shadows, gradients, or a tagline to the master lockup.

## Rebuild assets

With Python Pillow and the frontend's optional `sharp` dependency installed, run from `frontend/`:

```bash
python3 scripts/build-brand.py
```

The script generates both vector lockups, the app icon vector, `public/logo-lockup.png`, `public/logo-lockup-light.png`, the 1200 × 630 social preview `public/logo-og.png`, the 512 × 512 touch icon `public/logo.png`, and `app/favicon.ico` at 16, 32, 48 and 64 pixels.

The older source PNGs and old wordmark files are retained for historical reference, but are no longer used by the header or generated assets. Update the vector masters, not generated files, when the owner approves a future brand revision.
