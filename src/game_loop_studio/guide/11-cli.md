# 命令行参考

在安装目录运行 `.\game-loop-studio.cmd`，或在源码仓库根目录用 `.venv\Scripts\game-loop-studio.exe` 运行；`--data-dir <目录>` 可指定独立的数据目录，便于测试数据与正式数据并存。凡是要编号的参数都写在参数名里：`任务组编号` 指任务组（`status` 按项目列出），`工作项编号`、`任务书编号`、`调查编号` 同理。命令输出为 UTF-8，方便外部 Agent 读取。

先用 doctor 检查安装。simulate 默认在副本中运行，不调用模型。加 --preflight 会真实调用已启用的工人。

```powershell
game-loop-studio doctor
game-loop-studio status
game-loop-studio simulate
game-loop-studio guide briefs
game-loop-studio submit-brief <任务组编号> brief.json --source my-agent
game-loop-studio show-brief <任务书编号> --json
game-loop-studio insights <任务组编号> --scope done --json
game-loop-studio daemon --drain
```

下面的命令清单由程序自动生成，始终与当前版本一致。
