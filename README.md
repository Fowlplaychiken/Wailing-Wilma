# Wailing Wilma

![Wilma checks available game data and your display before speaking a warning.](docs/wilma-warning-flow.svg)

Get spoken Star Citizen warnings, ask for a quick flight report or catch up on recent events. Wilma runs as a Wingman AI skill on Windows. No tablet, second PC or game modifications required.

**[Download the Windows skill ZIP](https://github.com/Fowlplaychiken/Wailing-Wilma/releases/download/v0.1.175/wailing_wilma-0.1.175.zip)** · [All releases](https://github.com/Fowlplaychiken/Wailing-Wilma/releases) · [Gameplay tests](https://github.com/Fowlplaychiken/Wailing-Wilma/blob/NewRepo/docs/gameplay-tests.md) · [Reader benchmarks](https://github.com/Fowlplaychiken/Wailing-Wilma/releases/download/benchmarks-2026-11-22.2/reader-breadth.html)

## First flight

1. Quit Wingman AI. If upgrading, move your old `wailing_wilma` folder outside `custom_skills`. Keep your Wingman profile.
2. Extract the **skill ZIP** into `%APPDATA%\ShipBit\WingmanAI\custom_skills`. Check that you have `custom_skills\wailing_wilma\default_config.yaml`, with no extra folder in between.
3. Open Wingman, enable **Wailing Wilma** on your Wingman and bring Star Citizen to the foreground. Ask **“Wilma, data check.”** You’ll hear which sources are available.

**Passive flight settings.** Ask “Wilma, flight assists” for a short report, or ask about proximity assist, landing assist, flight control, stability assist or wind compensation individually. These reports use the current Wingman telemetry facade when available. Missing settings remain unconfirmed. Wilma cannot change the settings or dispatch game actions.

**5.0 preview.** Game-log reports and visual warnings can work independently of live telemetry. Flight instruments, settings and landing callouts need both a game session sending data and a Wingman build that supports the public telemetry facade. Stable Wingman 3.2.16 does not expose that feed. Installing the PTU alone does not enable those readings. This preview has not been qualified in live 5.0 gameplay.

## Try these by voice

| Say | You’ll get |
| --- | --- |
| “Wilma, what did I miss?” | Up to three events from the last five minutes of the current game log. Wilma keeps PTU and LIVE logs separate. |
| “Wilma, sitrep.” | A short report from available instruments and recent readings. |
| “Landing check.” / “Start landing callouts.” | A one-time check or spoken height calls for one approach. Callouts use radar height, in meters, from a live pilot seat. |
| “What does armor mean?” / “What does cooler failure mean?” | An explanation from the included display guide. Wilma can check a visible label on request. |
| “Start Wailing Wilma.” / “Stop Wailing Wilma.” | Turn visual monitoring on or off. It starts off by default. |
| “Warn me about shields at 35 percent.” / “Mute fuel warnings.” | Change one threshold or silence one warning category for this session. |
| “What was your last warning?” / “Wilma, you missed a cooler failure.” | Recall an alert or save a private report for later review. |

Wilma can watch your cockpit, an engineering terminal, a vehicle you’re driving or your personal HUD. Enable the personal warnings you want in settings. **Watch engineering terminals on foot** lets you keep checking a console when you leave your seat. Wilma doesn’t send game inputs.

**On approach** you can ask for callouts at 100, 50, 20, 10 and 5 meters. Radar measures height at the ship’s sensor. The wheels can touch before the gauge reads zero. Wilma skips busy or missed calls and stops at touchdown, a seat change, loss of focus or signal, or after five minutes. Say **“Stop landing callouts”** to end them sooner.

**See warnings at a glance.** Enable Wingman’s information HUD and **Show warnings on Wingman HUD** in Wilma. For a tablet, enable **Tablet controls** in [Wingman Navigation](https://github.com/Fowlplaychiken/SC-VerseMFD-Wingman-Module) 0.1.8 or later on the same pilot. Open **Wingman** on the Starbuck display. The most urgent confirmed visual warning clears automatically when its evidence expires. Muting callouts keeps these indicators visible.

## Set up visual warnings

Use Wingman’s configured vision model or select a separate **Vision reader** in Wilma’s settings. Your conversation model can stay the same.

| Reader | What to set |
| --- | --- |
| **Wingman’s configured model** | Choose a vision-capable model in Wingman. |
| **Ollama** or **OpenAI-compatible server** | Enter the vision model ID and the server’s `/v1` address. A second PC can run the model. |
| **OpenRouter** | Enter the model ID and save your key as `openrouter` in Wingman Secrets. |
| **Local Waterfall bridge** | Enter your same-PC bridge address, model `waterfall` and bridge secret name. [Configure routes](https://github.com/Fowlplaychiken/SC-Wingman-API-Waterfall) |
| **Optional CPU reader** | Choose **OpenAI-compatible server** and model `wilma-terminal-ocr` for named component failures, reactor countdowns and the optional English incapacitation warning. [Download](https://github.com/Fowlplaychiken/Wailing-Wilma/releases/download/terminal-ocr-v0.1.82/wilma-terminal-ocr-0.1.82.zip) · [Setup](https://github.com/Fowlplaychiken/Wailing-Wilma/blob/NewRepo/terminal_reader/README.md) |

Wilma sends foreground captures to your selected reader without saving screenshots. Hosted readers may charge per image. Use HTTPS on untrusted networks and keep keys in Wingman Secrets. **Video playback (test)** reads the foreground Chrome or Firefox window. Switch back to **Star Citizen** before playing.

**Missing a warning?** Ask **“Wailing Wilma status.”** Glare, camera motion, small labels, slow readers and busy voice channels can cause misses. Keep an eye on the in-game instruments. Wilma discards stale readings.

[Source](https://github.com/Fowlplaychiken/Wailing-Wilma) · [Credits](NOTICE.md) · [License](LICENSE)
