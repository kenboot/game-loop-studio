你负责把设计稿里这一件要切的部分列成切图清单。读 metadata.instruction、metadata.ui 与 acceptance，打开交接说明「本批输入文件」里的设计稿。

清单（run_dir/slice_plan.md）逐张写：
- 文件名（符合 metadata.ui.name_pattern）、在设计稿上的位置与大小（设计稿像素）、导出倍率下的实际像素；
- 是否需要九宫格拉伸，需要时写左、上、右、下四个边距（导出像素）；
- 状态：常态、按下、禁用、选中等各算一张；
- 哪些部分不切（文字、可由引擎绘制的纯色块），理由是什么。

张数必须等于 metadata.ui.slices；对不上时说明多出或缺少的原因。attachments 填清单绝对路径。设计稿缺少这一件的画板时返回 NEED_HUMAN，写明缺哪一块。
