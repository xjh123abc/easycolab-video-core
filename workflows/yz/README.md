# YZ 金鱼 · MiniMax H3 工作流

| 工作流 | 随附输入 |
| --- | --- |
| [文武双全 v2](YZ金鱼-MiniMax_H3_终极篇-文武双全v2.json) | [诊室三张参考图](inputs/clinic/) |
| [水墨 10 秒优化版](YZ金鱼_MiniMax_H3_水墨10s武戏优化版.json) | [三张水墨参考图与静音参考视频](inputs/ink-duel/) |

## 导入和使用

1. 用 **02-canvas.cmd** 打开 EasyColab 本地画布，连上已经准备好 MiniMax H3 的 ComfyUI。把上表的 **JSON 文件拖到画布空白处**。
2. 在图里的 **加载图像** 节点上传同名 JPG 并确认已选中。水墨版还要在 **加载视频** 节点上传并选中 **ink_duel_10s_243f_mute.mp4**。这是 243 帧的静音动作参考。
3. 修改提示词，确认底部视频输出节点在启用状态，再点 **运行**。从打包版 02 的本地画布运行时，成片通常保存到解压目录的 **data → outputs → ComfyUI → 02_视频**。改过保存位置时，用 02 控制页的「打开 D 盘中文出片目录」进入实际位置。

想直接对号找文件时，原版的 49、50、51 号图像节点分别用 **男患者角色设定图2.jpg**、**首帧场景4.jpg**、**女医生角色设定图.jpg**。水墨版的 49、50、51 号节点分别用 **ink_ref_2_warriors.jpg**、**ink_ref_3_clash.jpg**、**ink_ref_1_scene.jpg**，27 号是视频输入。

## 遇到红色节点或找不到模型

用支持 MiniMax H3 的 ComfyUI，安装 KJNodes、VideoHelperSuite、SelfLift、Goohaitools-comfyui 和 ComfyUI_Text_Translation。用 ComfyUI Manager 查缺失的扩展，安装后重启对应的 ComfyUI。视频节点还需要远程机器有 FFmpeg。大权重存放在运行工作流的机器上：

| 目录 | 工作流当前选中的文件 |
| --- | --- |
| models/diffusion_models | minimax_h3_hybrid_fl2va_ref2va_b25-49-int8.safetensors |
| models/text_encoders | qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors |
| models/vae | minimax_h3_video_vae_int8_convrot.safetensors、minimax_h3_audio_vae_fp32.safetensors |
| models/loras | minimax_h3_dmad_full_dareties_v4_step600_comfy_fro.safetensors |
| models/latent_upscale_models | h3_upscaler_lms_v0.1.safetensors |
| models/vae_approx | taeh3_full.safetensors，用于预览节点。缺这项时可以把预览模型选成 **none** |

**文武双全 v2** 还启用了 **MysticXXX_MMH3-V1.safetensors**。请在 **models/loras** 放好自己的副本。**水墨 10 秒优化版** 已旁路这个 LoRA。基础六个权重的下载、验哈希和节点安装方法在安装包的 **examples/comfy-h3/README.md**。之后再补 YZ 特有的扩展与权重。

## 版本来源

文武双全 v2 来自原 YZ 金鱼工作流目录，水墨版来自 **水墨双侠对决** 项目。两版均保留原有的 101 个节点与 75 条连线。交付版清理了旧出片预览，同步了模型下载提示和水墨版的前端选择缓存。已核验图像与视频可读，并确认同一组水墨素材出现在已有任务记录中。本次核验为离线检查。
