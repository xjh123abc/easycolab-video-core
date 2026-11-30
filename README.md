# 织帧工作台

织帧是一个本机运行的 Windows 视频工作台。你用原生 ComfyUI 搭工作流，EasyColab 云显卡负责渲染。Google Colab 登录、云卡申请、算力卡保护、运行队列、成片目录和 ComfyUI MCP 都在同一个窗口。

[下载项目源码 ZIP](https://github.com/xjh123abc/easycolab-video-core/archive/refs/heads/main.zip) · [YZ 工作流](workflows/yz/README.md) · [ComfyUI MCP](mcp/README.md)

<img src="docs/images/zhizhen-workbench.png" width="900" alt="织帧工作台。中间是画布，右上是 Google 登录，右侧是自动跑卡和申请四卡按钮。">

## 安装和启动

需要 Windows 64 位、Python 3.12。第一次安装需联网。

1. 在此页上方点绿色「Code」→「Download ZIP」，在 Windows 里右键 ZIP，选「全部解压缩」。也可以用 Git 获取项目。

   ```powershell
   git clone https://github.com/xjh123abc/easycolab-video-core.git
   cd easycolab-video-core
   ```

2. 在项目根目录双击 **`01-install.cmd`**，等安装窗口显示 `Installed.`。这个脚本会安装依赖和官方 ComfyUI 前端。用织帧搭画布时，运行它准备的前端即可。
3. 双击 **`07-workbench.cmd`**。看到「织帧工作台」就可以开始。如果系统隐藏了扩展名，认开头的 `01-install` 和 `07-workbench` 即可。

## 从登录到出片

1. **登录。** 右上角点「Google 登录」→「打开 Google 授权页」。在 Google 页面选账号并确认授权，把显示的授权码粘贴回织帧，点「确认登录」。电脑上已有有效的 Colab 登录时会直接识别。
2. **连云卡。** 云端 ComfyUI 已经在运行时，点画布中的「连接已有云端」。想找卡或开卡时，点右侧「一键自动跑卡」。等右上角显示云卡已连接，原生节点画布就会出现。首次准备云端 ComfyUI 或缺模型时需要等待。
3. **搭或导入工作流。** 画布里可以添加节点、连线，也可以点「导入工作流」选择自己的 JSON。项目里带有 [YZ 原版和水墨 10 秒版](workflows/yz/README.md)，所需模型、插件和素材写在工作流说明里。
4. **运行。** 把图片、提示词等输入放好，点右上角「运行工作流」。底部「运行队列」显示这张卡上的任务。
5. **找成片。** 出片后点底部「本机成片」→「打开出片目录」。成片和工作流备份通常在项目的 `data/outputs/Zhizhen/`。如果你的工作流只做预览，需要接上保存视频的节点。

<img src="docs/images/zhizhen-google-login.png" width="440" alt="织帧内的 Google Colab 登录窗口，点击打开 Google 授权页。">

### 四卡申请、保护中心和 MCP

- **一键申请 4 张卡。** 按 G4、H100、A100、L4 循环申请，在右侧「保护中心」看进度。当前画布绑定一张渲染卡。申请到卡后，要等该卡的云端 ComfyUI 就绪才能用来生成。
- **算力卡保护中心。** 在这里管理心跳保活、停止循环申请或释放卡。关工作台窗口后，云卡仍可能在线。需要释放时，先确认该账号里的任务已经结束，作品已经保存。
- **ComfyUI MCP。** 打开原生画布后，点右侧「MCP」→「检查」→「复制启动配置」，把配置放进支持 MCP 的客户端。接好后先让它读取当前画布，确认已连上。[查看 MCP Server 说明](mcp/README.md)

## 项目结构

| 路径 | 负责什么 |
| --- | --- |
| `client/workbench/` | 织帧的页面、Google Colab 登录、云卡和队列接口 |
| `client/本地中转桥/` | 加载本机 ComfyUI 前端、把任务发往云端、回传成片、连接画布 MCP |
| `client/colab_bridge.py` 和 `client/scripts/` | EasyColab 云端连接、云卡申请和保护 |
| `tools/` | Windows 安装脚本和依赖版本 |
| `mcp/` | ComfyUI MCP Server、启动文件和配置示例 |
| `workflows/yz/` | YZ 工作流及配套输入 |

云端功能使用用户自己的 Google Colab 账号与可用云端资源。Windows 启动、本机原生画布、登录交互和 MCP 已做隔离验收。本次没有实际申请云卡或在云端生成视频。

## 旧版安装包和示例

原来的安装包链接仍可以使用，里面有离线《使用手册》、本机音画示例和旧入口。织帧的当前代码从仓库首页获取。

[旧版 Windows 核心包](https://github.com/xjh123abc/easycolab-video-core/raw/main/downloads/EasyColab-Video-Core-20261130.zip) · [SHA-256 校验](https://github.com/xjh123abc/easycolab-video-core/raw/main/downloads/EasyColab-Video-Core-20261130.zip.sha256) · [旧版图文说明](https://github.com/xjh123abc/easycolab-video-core/blob/098fc5cfb4670b8509f27459ed0de7b653fda167/README.md)
