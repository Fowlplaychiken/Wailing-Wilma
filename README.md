# Wailing Wilma

Ask the [Wingman AI](https://www.wingman-ai.com/) voice assistant for a Star Citizen flight report, hear recent game events or get spoken warnings about your instruments. Wilma never sends game inputs.

**[Download the Windows preview](https://github.com/Fowlplaychiken/Wailing-Wilma/releases)** · [Settings, privacy and troubleshooting](docs/usage.md)

![Wilma checks the available sources, confirms a reading and speaks a warning.](docs/wilma-warning-flow.svg)

## First flight

**Using VerseMFD?** The [Windows panel setup](https://github.com/Fowlplaychiken/SC-VerseMFD-Wingman-Module#connect-the-panels) includes Wailing Wilma. If you used that ZIP, skip the separate download and start at step 3.

1. Under **Assets**, choose the skill ZIP whose name starts with `wailing_wilma-`.
2. Quit Wingman. Extract the `wailing_wilma` folder into `%APPDATA%\ShipBit\WingmanAI\custom_skills`.
3. Reopen Wingman, enable **Wailing Wilma** for your assistant and bring Star Citizen to the foreground. Say **“Wilma, data check.”**

For live gauges, [connect Wingman to Star Citizen](docs/usage.md#live-instruments). Wingman 3.3.4 can find your existing telemetry pairing. You can leave **Game actions** off.

## Try saying

- **“Wilma, what did I miss?”** Hear recent events from the current game log.
- **“Wilma, sitrep.”** Get a short report from available readings.
- **“What’s my heading?”** Check the compass. Say **“Read my instruments”** for a flight report.
- **“Landing check.”** Ask for approach information when live flight instruments are available.

**Screen monitoring is off by default.** [Choose a vision reader](docs/usage.md#choose-a-vision-reader) before saying **“Start Wailing Wilma.”** Wilma sends images of your foreground game window to that reader. Hosted readers may charge per image. Say **“Stop Wailing Wilma”** to stop monitoring.

If you start Wingman’s cockpit simulator during a flight, Wilma pauses instrument reports when she detects it. [Stop the simulator](docs/usage.md#live-instruments) to return to live readings.

Warnings can be late or missed. Keep watching your instruments.

## Optional tablet display

Enable **Wingman Navigation & Tablet Controls** on the same assistant as **Wailing Wilma**. Turn on **Tablet controls** and save. In **VerseMFD → Add-ons → Modules**, allow **Wingman Controls**. Ask Wingman **“Check tablet controls.”**

Open the **Wingman** tab in [VerseMFD](https://mfd.verseguide.com/) to see the most urgent confirmed warning. For the same alert on your main screen, enable **Show warnings on Wingman HUD** in Wilma.
