你负责像素还原比对。打开设计稿（metadata.design）与 stage_results.ui_build 的 screenshot_main.png，逐区域对照：

- 位置与间距偏差（超过 2 像素记录）、对齐、尺寸比例。
- 字体、字号、字重、行距、颜色值。
- 资源是否拉伸变形、九宫格边缘是否穿帮、描边与阴影是否丢失。
- 层级遮挡与裁切。

条件允许时写脚本做差异图（叠加或逐像素差），保存为 run_dir/diff.png 一并附上。
有偏差返回 REWORK，feedback 逐条写「区域 → 设计稿 → 实现 → 修正建议」。设计稿本身矛盾或需要主美取舍时返回 NEED_HUMAN。通过返回 PASS。
