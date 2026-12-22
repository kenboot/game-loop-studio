你负责拆解界面设计稿并写切图规范。读 metadata.design（设计稿图片或目录）、metadata.instruction、acceptance，用看图工具打开设计稿。

产出 run_dir/ui_spec.json（供机械校验读取）：
```json
{"assets":[{"name":"btn_confirm_normal.png","width":240,"height":72,"alpha":true,"nine_slice":[24,24,24,24],"state_of":"btn_confirm"}],
 "states":{"btn_confirm":["normal","pressed","disabled"]},
 "naming":"^[a-z0-9_]+\\.png$","max_bytes":1048576,"scale":1}
```
- 每个需要切出的资源一条：尺寸为 1 倍图像素；可拉伸背景写 nine_slice（左上右下）；文字不切图，交给引擎渲染。
- states 列出每个控件需要的交互态。
- 另写 run_dir/ui_spec.md：布局网格、间距、字体字号与颜色值、层级与动效说明。

attachments 填两个文件的绝对路径。设计稿缺少交互态或标注不清时返回 NEED_HUMAN 列出缺失项。
