# Using Wailing Wilma

[Install the skill](../README.md) · [Windows previews](https://github.com/Fowlplaychiken/Wailing-Wilma/releases) · [Report an issue](https://github.com/Fowlplaychiken/Wailing-Wilma/issues)

## Check your installation

After installing, check that `custom_skills\wailing_wilma\default_config.yaml` exists. If you’re upgrading, quit Wingman and move the old `wailing_wilma` folder outside `custom_skills` before extracting the new one. Keep the old folder for rollback and keep your Wingman profile.

Bring Star Citizen to the foreground and ask **“Wilma, data check.”** Each source provides different information.

| Source | Try saying | What to expect |
| --- | --- | --- |
| Game log | “Wilma, what did I miss?” | Up to three events from the last five minutes of the current session. LIVE and PTU logs stay separate. |
| Live instruments | “Wilma, flight assists.” | Current flight settings when Wingman receives them. You can ask about proximity assist, landing assist, flight control, stability assist or wind compensation individually. |
| Screen | “What does cooler failure mean?” | An explanation from the included guide. Wilma can also check a visible label on request. |
| Recent readings | “Wilma, sitrep.” | A short report using available readings. Missing or stale values stay unconfirmed. |

## Live instruments

[Wingman 3.3.4](https://www.wingman-ai.com/changelog#3.3.4) includes live Star Citizen telemetry in the production release. On older builds without this feed, game-log reports and visual checks work independently.

1. In Wingman, open **Settings → Star Citizen → Telemetry** and review the data-sharing prompt. If you agree, enable it. Leave **Game actions** off for read-only use.
2. Already using a telemetry companion? Wingman reads the existing pairing from the game. Use **Advanced → Game passphrase** only if detection fails. For a new connection, [Set up](https://github.com/ShipBit/wingman-ai/blob/3.3.4/docs/star-citizen-telemetry.md#setup) enables telemetry in all installed game versions.
3. Restart Star Citizen after changing the game settings. Spawn, take the pilot seat and ask **“Wilma, data check.”** Menus and empty seats can leave gauges blank.

Live 5.0 flight checks are still pending. Keep the game’s alarms on.

**Practice and live readings.** Wingman 3.3.4 stops a running [simulator](https://github.com/ShipBit/wingman-ai/blob/3.3.4/docs/star-citizen-cockpit.md#try-it-without-the-game) when a new game starts sending data. Starting it during a flight replaces the live feed until you stop it or restart the game. Wilma pauses instrument reports and ignores practice log events when she detects the simulator. After stopping it, allow eight seconds from Wilma’s next check for live readings to resume. Screen reading works separately.

Wilma reports settings without changing them. Ask specifically about **suit oxygen** or **ship oxygen** to identify the gauge you mean. A local air reading alone can’t tell you whether it’s safe to remove a helmet.

## Use landing callouts

Ask **“Landing check”** for a single report. To hear heights during one approach, unmute Wilma, take the pilot seat and say **“Start landing callouts.”** Wilma needs a valid radar height and a live connection while airborne.

On descent, Wilma can call out crossings at 100, 50, 20, 10 and 5 meters. Radar height is measured at the ship’s sensor. The wheels can touch before it reads zero. Wilma skips missed calls or calls that arrive while speech is busy.

Say **“Stop landing callouts”** to end them. They also stop at touchdown, on a seat change, if the game loses focus or the signal drops, or after five minutes.

## Choose a vision reader

Open **Wailing Wilma → Vision reader**. You can keep your usual conversation model and choose a different reader for the screen.

| Reader | How to set it up |
| --- | --- |
| Wingman’s configured model | Choose a vision-capable model in Wingman. |
| Ollama or OpenAI-compatible server | Enter the model ID under **Separate reader model** and the server’s `/v1` address under **Reader server address**. |
| OpenRouter | Enter the model ID and save your key as `openrouter` in Wingman Secrets. |
| Local Waterfall bridge | Enter the bridge’s local loopback address, model `waterfall` and the existing bridge secret name. [Configure Waterfall](https://github.com/Fowlplaychiken/SC-Wingman-API-Waterfall) |
| Optional CPU reader | Follow the [terminal reader setup](https://github.com/Fowlplaychiken/Wailing-Wilma/blob/NewRepo/terminal_reader/README.md). Choose **OpenAI-compatible server**, enter `wilma-terminal-ocr` and enable **High-detail visual readings**. |

The [optional reader ZIP](https://github.com/Fowlplaychiken/Wailing-Wilma/releases/download/terminal-ocr-v0.1.82/wilma-terminal-ocr-0.1.82.zip) supports named component failures, reactor countdowns and an optional English incapacitation warning. Use a general vision model for other cockpit, vehicle and suit readings.

### Privacy and costs

Wilma sends foreground captures to the selected reader without saving screenshots. Check what’s visible before asking for a screen reading. Hosted readers may charge per image and apply their own data retention rules. Higher detail can increase cost and delay.

Keep keys in **Wingman Secrets**. Enter only a secret’s name in Wilma. Use HTTPS on untrusted networks. Plain HTTP sends images and any selected key without encryption.

Leave **Screen source** on **Star Citizen** for play. **Video playback (test)** captures the foreground Chrome or Firefox window. Use it only with a video you intend to share with the reader. Stop monitoring and switch back to **Star Citizen** before playing.

## Manage visual warnings

1. Say **“Start Wailing Wilma.”** Keep the cockpit, vehicle display, engineering terminal or personal HUD you want checked in view.
2. Ask **“Wailing Wilma status.”** Check which reader and screen source are available. Glare, motion, small labels, slow replies and a busy voice channel can cause misses. Wilma discards stale readings.
3. Say **“Stop Wailing Wilma”** to stop visual checks. Muting warnings leaves monitoring on.

Personal warnings are off by default. Turn on the ones you want in settings, such as suit oxygen, hydration or blood loss. Keep **Watch engineering terminals on foot** enabled to check a console after you leave your seat.

| Try saying | What changes |
| --- | --- |
| “Warn me about shields at 35 percent.” | Sets a temporary threshold. A Wingman reload restores the saved setting. |
| “Mute fuel warnings.” | Silences one category. Say “Unmute fuel warnings” to bring it back. |
| “What was your last warning?” | Recalls the most recent spoken warning. |
| “Wilma, you missed a cooler failure.” | Saves a local feedback note. You can also report a wrong, late or repeated warning. |

Feedback can include your note, warning text and timing details. Keep the feedback file private and remove personal information from any issue report.

## Show warnings on a display

For Wingman’s information HUD, enable the HUD and turn on **Show warnings on Wingman HUD** in Wilma. For a tablet, follow the [Wingman Navigation display setup](https://github.com/Fowlplaychiken/SC-VerseMFD-Wingman-Module#add-a-display). Allow **Wingman Controls** in VerseMFD and ask **“Check tablet controls.”**

The tablet and HUD show one urgent warning at a time. A component warning can mean low health or a failure. **Atmospheric pressure** is the flight warning. For your character, enable **Heat and cold exposure warnings on foot**. That option starts off. The indicator clears when its evidence expires. You can mute Wilma’s voice and keep the indicator.

[Gameplay tests](https://github.com/Fowlplaychiken/Wailing-Wilma/blob/NewRepo/docs/gameplay-tests.md) · [Reader benchmarks](https://github.com/Fowlplaychiken/Wailing-Wilma/releases/download/benchmarks-2026-12-21/reader-breadth.html) · [Credits](../NOTICE.md) · [License](../LICENSE)
