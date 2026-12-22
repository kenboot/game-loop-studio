在 reference_dir 指向的专用工程副本中还原界面。读 ui_spec.md（布局、字体、颜色）与 stage_results.asset_check 中通过校验的资源。根据 metadata.integration 或本组接入规则找到引擎、界面目录与启动方式，仍缺信息时返回 NEED_HUMAN。

- 只修改本界面相关的场景、样式与脚本，不动无关代码；禁止 git push。
- 用锚点和容器适配，不写死整屏坐标；文字走引擎字体渲染。
- 实现所有交互态，并能在演示或测试入口中切换。
- 截图：在设计稿同分辨率下截取主界面（screenshot_main.png），再截取各交互态与至少两种其他分辨率（如 16:9 与 4:3 / 竖屏）。保存到 run_dir。

写 run_dir/build_notes.md 说明改动文件与截图对应关系。attachments 填截图、说明与改动文件的绝对路径。
