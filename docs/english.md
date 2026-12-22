# Game Loop Studio

A Windows desktop workbench for batch game development tasks. Define a workflow on a canvas or in YAML. Assign stages to scripts and AI workers, route failed checks back to production, and review the items that need a human decision. The interface and built-in guides are in Simplified Chinese.

[Download the Windows x64 installer](https://github.com/kenboot/game-loop-studio/releases/download/v0.2.0/Game-Loop-Studio-0.2.0-win-x64-setup.exe) · [Releases and checksums](https://github.com/kenboot/game-loop-studio/releases/latest) · [中文首页](../README.md)

## Run the offline demo

1. On Windows 10 or 11 x64, download the setup EXE. It includes Python and the Qt runtime. This build is unsigned. Verify the source and compare `Get-FileHash` with `SHA256SUMS.txt` before running it.
2. Open Game Loop Studio. Click **打开演练任务板** (open demo), then **开始派单** (start dispatch). This demo runs locally without credentials or model calls.
3. One item passes, one fails a size check and is automatically corrected, and the last one waits for approval. At 2 of 3, click **开始集中处理** (review pending items) and **批准进入下一阶段** (approve).
4. Run `Check-Installation.cmd` from the installation folder for an isolated check. Expect three completed items and one rework.

![The demo waits for a human decision after two completed items.](images/demo-board.png)

## Use your own workflow

Under **流程编排** (workflow editor), choose a template, inspect the stages and click **用这个流程新建任务组** to create a group. Review the example brief and change the input and output paths. Configure workers under **工人与额度** before starting a real job.

The nine templates cover audio, UI slicing, UI art delivery, interaction design, numerical balancing, level layout, branching dialogue, localization and fiction. Audio and UI slicing have a simplified delivery mode and offline replays. Production workflows may require external tools or paid services. Verify the final result in your game.

Only use trusted workflows and adapters. They can execute local commands. External model services may receive prompts, files or diagnostics depending on your settings. Review access and cost before enabling workers. Workbench data defaults to `%LOCALAPPDATA%\Game Loop Studio\data`. Exit the workbench and scheduler before backing up or upgrading.

## Run from source

Extract the [source ZIP](https://github.com/kenboot/game-loop-studio/archive/refs/tags/v0.2.0.zip) to a writable folder. Install standard 64-bit CPython 3.12–3.14. Run `.\start.cmd --doctor` in PowerShell. This creates a local virtual environment, installs pinned dependencies and checks the offline demo. Double-click `start.cmd` to open the workbench. Source checkout data defaults to the local `data` folder.

[MIT license](../LICENSE) · [Third-party notices](../THIRD_PARTY_NOTICES.md) · [Contributing](../CONTRIBUTING.md)
