# Snowfall for Windows

A festive desktop overlay for Windows 11. Snow falls over your wallpaper and
your apps, and gently piles up on the taskbar and on the top edge of your open
windows. A small control hub lets you tune everything live.

## Features

- Click-through, always-on-top snow overlay (it never blocks your mouse or keyboard)
- Snow accumulates on the taskbar and on non-maximized, non-fullscreen windows
- Piles follow windows as you move them, and are hidden where another window is in front
- Overlay hides automatically while a fullscreen app (game, video) is in front
- Control hub: pause/resume, Light / Medium / Blizzard presets, flake count,
  fall speed, wind, pile build-up speed, max pile height, frame rate
- Appears on the taskbar like a normal app; closing the hub quits everything
- Optimized: numpy physics, cached pile rendering, pre-rendered flake sprites

## Requirements

- Windows 11 (other Windows versions are untested)
- Python 3.10 or newer
- Packages in `requirements.txt` (PySide6, numpy)

## Installation

```powershell
git clone https://github.com/H1t-ansh/Snowfall.git
cd <your-repo>

python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

## Usage

```powershell
python snowfall_win.py
```

The hub window opens and the snow starts. Use **Quit** (or close the hub
window, or press `Ctrl+C` in the terminal) to exit.

| Control | What it does |
| --- | --- |
| Snow overlay ON | Master on/off switch |
| Amount + presets | Number of falling flakes |
| Fall speed / Wind | How fast and how sideways the snow moves |
| Snow on windows / taskbar | Choose where piles form |
| Build-up speed / Max pile height | How quickly and how high piles grow |
| Frame rate | Lower it to use less CPU |
| Clear snow | Removes all piles |

Settings are not saved between runs.

## How it works

1. A frameless, transparent, click-through Qt window covers the primary screen.
2. Every 150 ms the app lists top-level windows through the Win32 API
   (`EnumWindows` and the DWM API for accurate bounds), filters out hidden,
   minimized, cloaked, tool and maximized windows, and works out which parts of
   each window's top edge are not covered by windows in front.
3. Each ledge keeps a height map. Landing flakes raise it, and steep spots
   slump sideways so piles look rounded.
4. Flakes are simulated with numpy and drawn from pre-rendered sprites; piles
   are cached as small images and only re-rendered a few times per second.

## Performance tips

- The biggest cost is Windows compositing a full-screen transparent window.
  If the overlay feels laggy, **raise** the frame rate a little; if CPU use is
  high, lower it, or reduce the amount of snow.
- The hub shows per-frame physics and paint time to help with tuning.

## Known limitations

- Primary monitor only
- Only a bottom taskbar that is not set to auto-hide gets snow
- Invisible full-screen overlay windows from other apps (some GPU/recording
  overlays) may hide snow behind them
- Windows 10 and older are untested

## Troubleshooting

- **No snow after launching:** make sure the hub's "Snow overlay ON" box is checked.
- **Can't find the app:** it has a taskbar button; the overlay itself has none.
- **Stuck process:** end `python.exe` in Task Manager.

## Roadmap

- [ ] Multi-monitor support
- [ ] Save settings to a config file
- [ ] Start with Windows option
- [ ] Packaged `.exe` release

## License

MIT, see [LICENSE](LICENSE).

## Disclaimer

An independent, fan-made project inspired by festive desktop snow apps. It is
not affiliated with any other app or company.
