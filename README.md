# EasyColab 视频生成核心包

**[下载最新版 Windows 安装包 ZIP](https://github.com/xjh123abc/easycolab-video-core/raw/main/downloads/EasyColab-Video-Core-20261130.zip)** · [首版发布记录](https://github.com/xjh123abc/easycolab-video-core/releases/tag/v2026.11.30) · [SHA-256 校验文件](https://github.com/xjh123abc/easycolab-video-core/raw/main/downloads/EasyColab-Video-Core-20261130.zip.sha256)

**第一次用，按这个顺序双击文件。** `01 安装` → `05 做个样片` → `04 连云显卡` → `02 开本地画布`

安装包用于 Windows，首次安装需要联网。**01 会把官方 ComfyUI 画布装到电脑上。** 用云显卡时，这份画布已经够用，可以直接从 02 打开。拖节点、写提示词都在这张本地画布上做，生成交给 EasyColab 的云显卡。

## 1. 解压、安装，先做出一个 MP4

1. 下载上面的 **Windows 安装包 ZIP**。右键点 **「全部解压缩」**，打开解压出来的文件夹。Windows 有时会藏起 `.cmd` 后缀，认开头的数字即可。
2. 双击 **`01-install.cmd`**，等黑窗口安装完。看到 `Installed.` 表示安装好了，窗口也可能自动关闭。
3. 双击 **`05-rebuild-audio-example.cmd`**。这是在本机把演唱会原声贴回已有画面，用这一步可以确认安装成功，也无需登录 Google。
4. 看到 `Rebuilt MJ V4 video with original audio` 后，回到解压目录，打开 **data → outputs → mj-v4**，双击 **`v4-original-audio-rebuilt.mp4`**。能看到约 9 秒的画面并听见原声，就可以往下走了。

<img src="docs/images/local-sample.png" width="600" alt="05 本机试片生成的演唱会 MP4 画面">

*图 1。运行 05 后打开的新视频。你会听到重新贴回去的演唱会原声。*

## 2. 打开 EasyColab，连接云显卡

1. 双击 **`04-client.cmd`**。在左边 **「Colab 算力实例」** 卡片里找到 **「Google 账号」**，点右边的 **「绑定」**。
2. 在弹出的浏览器里用自己的 Google 账号授权。如果浏览器给你授权码，把它复制回 EasyColab 的授权码输入框，点 **「确认」**。
3. 绑定后，左上方会出现显卡下拉框和 **「唤醒实例并部署」**。需要开新卡时，先确认同账号里的其他任务已结束，再选显卡，例如 G4，点这个按钮。手里已有可用实例时，填它的服务地址和管理密码，点 **「连接」**。
4. 左边显示具体显卡型号，就接好了。暂时申请不到卡时，可以先用第 1 步练习。云端生成需要可用的 Colab 算力。

| 首次打开，点「绑定」 | 绑定后，选卡并点「唤醒实例并部署」 |
| --- | --- |
| <img src="docs/images/easycolab-connect.png" width="320" alt="EasyColab 左上角 Colab 算力实例区，蓝色绑定按钮"> | <img src="docs/images/easycolab-wake.png" width="320" alt="EasyColab 左侧显示显卡选择和蓝色唤醒实例并部署按钮，画面为演示状态"> |

*图 2。两个画面都在 EasyColab 左上角。右图演示的是已绑定、还没开卡的状态。*

## 3. 启动远程 ComfyUI，从 02 打开本地画布

1. 在 EasyColab 左栏找到 **「ComfyUI 节点工作台」**，点它，再点下面的 **「启动 ComfyUI 画布」**。按钮变成 **「打开画布」** 就说明云端程序已启动。有时软件会自动弹出公网画布，那张网页加载容易卡，可以关掉它。
2. 回到解压文件夹，双击 **`02-canvas.cmd`**。看到网格和节点，就进到画布了。地址栏以 **`http://127.0.0.1:8289`** 开头，是这份包默认的本地入口。
3. 如果开出来的是连接页，点 **「自动搜索 EasyColab 云端」**。还没找到就回 EasyColab 点 **「复制画布链接」**，粘贴到连接页下面的地址框。需要密码时，用 EasyColab 左栏的 **「复制密码」**，再点 **「立即连接」**。

<img src="docs/images/easycolab-workbench.png" width="310" alt="EasyColab 左栏的 ComfyUI 节点工作台和下方蓝色启动 ComfyUI 画布按钮">

*图 3。在 EasyColab 里启动云端 ComfyUI。随后回解压目录双击 02。*

<img src="docs/images/local-bridge.png" width="880" alt="本地丝滑画布控制页，左侧显示已在线，右侧显示 ComfyUI 画布已安装在本机">

*图 4。连接演示。看到左边「已在线」和右边「ComfyUI 画布已安装在本机」，点蓝色「进入丝滑 ComfyUI 画布」。你会看到自己实际使用的显卡。*

## 4. 用现成模板生成第一条视频

画布里一个个用线连起来的小框叫节点。模板把线都接好了，第一次只需选图、写一句话、点运行。

1. 回 **EasyColab 软件** 的 ComfyUI 工作台，找到 **「MiniMax-H3 Turbo · 图生有声视频 + 首尾帧双工作流」**，点这一行的 **「一键配齐模型与工作流」**。第一次会在云端下载约 39 GB 的模型。
2. 等按钮变成 **「打开画布直接使用」**，回到 **02 打开的本地画布**，按 **Ctrl+R** 刷新。
3. 点画布左边的 **「工作流」**，双击以 **`03_MiniMax-H3_极速图生有声视频`** 开头的模板。
4. 在 **「① 点击上传起始首帧图片」** 选一张图。可以用包里的 `examples/nba-h3/first.png`。在 **「② 填写画面动作 + 音效配乐描述」** 写一句你想看到、想听到的内容。比如「镜头缓慢向前，树叶随风轻动，能听到风吹树叶声。」
5. 确认那张卡上没有其他任务，再点画布右上角 **「运行」**。

<img src="docs/images/easycolab-templates.png" width="740" alt="MiniMax-H3 Turbo 模板行，右侧蓝色一键配齐模型与工作流按钮">

*图 5。第一次选这套模板。蓝色按钮在 EasyColab 软件里，选图和点运行在 02 打开的本地画布里。*

## 5. 去哪找视频，用完怎么关卡

下面的路径都从 **解压后的文件夹** 算起。

| 你刚完成的操作 | 去哪里找 |
| --- | --- |
| 05 本机试片 | `data/outputs/mj-v4/v4-original-audio-rebuilt.mp4` |
| 本地画布刚生成的视频 | `data/outputs/ComfyUI/02_视频/` |
| 同一次生成用的工作流 | `data/outputs/ComfyUI/04_工作流备份/` |

也可以在 02 的连接页点 **「打开 D 盘中文出片目录」**。这个按钮会打开实际的保存位置，电脑只有 C 盘时也能用。

全部任务跑完、视频已保存后，双击 **`03-protection-center.cmd`**。想关掉这个账号名下的全部实例，再点 **「一键释放全部实例并停止保活」**。最后点 **「立即刷新」**，确认在线 **0 张**、扣费 **0**。关浏览器后，云显卡仍可能在线。

## 进阶。导入 YZ 工作流，或者用 MCP 控制画布

这两项都放进了新版 ZIP。先按第 3 步连好本地画布，再按你想做的事走。

- **想用 YZ 工作流。** 在解压目录打开 **workflows → yz**，把原版或水墨 10 秒版的 JSON 拖进 02 打开的画布。[查看 YZ 工作流、示例素材和准备步骤](workflows/yz/README.md)
- **想让支持 MCP 的客户端操作画布。** 先开 02，再按 mcp 目录里的说明，把随包的 comfy-pilot Server 加到客户端。连好后，先让助手读取当前画布上的节点，确认它操作的是这张画布。[查看 MCP Server 的接法](mcp/README.md)

## 卡住时先看这几项

| 遇到的情况 | 先试什么 |
| --- | --- |
| 02 或 05 提示要先安装 | 回解压目录双击 01，等安装结束再试。若明确提示缺 Python，先安装 Windows 64 位 Python 3.12。 |
| 打开的画布地址是公网网址，操作很卡 | 双击 02，从 `127.0.0.1:8289` 的本地入口进去。 |
| 画布左边找不到模板 | 看 EasyColab 的模板行是否已显示「打开画布直接使用」，再回 02 按 Ctrl+R。 |
| 画布弹出 Claude Code 小窗口 | 点小窗口右上角的 ×，回到下面的画布。 |
| 想重跑包里以前做过的水墨补镜 | 打开包内 **`00-使用手册.html`**，看「进阶」一节。06 复现旧片用的是另一套模型。 |

包里的 **`00-使用手册.html`** 还能离线打开，里面有《老詹三国》图生视频、四卡循环和历史样片的详细步骤。
