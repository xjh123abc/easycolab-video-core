# EasyColab 的 ComfyUI MCP Server

这个小服务让支持 MCP 的客户端读取和编辑你已经打开的 ComfyUI 画布。安装包里的丝滑画布提供接收端，这个文件夹提供给 MCP 客户端启动的服务端。来源是 [comfy-pilot 1.0.24](https://github.com/ConstantineB6/comfy-pilot)，保留 [MIT 许可证](LICENSE)。

## 在织帧工作台使用

运行安装包的 `01-install.cmd` 和 `07-workbench.cmd`。连上云端 ComfyUI 后保持页面打开，到右侧 **MCP** 面板点 **检查**，再点 **复制启动配置**。把复制的内容贴到 MCP 客户端，就能连接当前织帧窗口。

## 独立接入丝滑画布

1. 解压安装包，运行 **`01-install.cmd`**。MCP Server 使用这一步装好的 Python 3.12。
2. 用 **`04-client.cmd`** 打开 EasyColab，连上你的显卡并启动 ComfyUI，再用 **`02-canvas.cmd`** 打开本地画布。把想给助手看的工作流打开，留着这个画布页面。
3. 在你的 MCP 客户端里添加一个名字叫 **`comfyui`** 的服务。传输方式选 **stdio**，命令填 **`cmd.exe`**，参数依次填 **`/d`**、**`/c`**，最后填这个安装包里 **`mcp\start-mcp.cmd`** 的绝对路径。支持 `mcpServers` 配置的客户端，可参考 [配置示例](client-config.example.json)，先把例子里的路径改成你的解压位置。
4. 在 MCP 客户端刷新或重启这个服务。先让助手「看一下现在画布有哪些节点」。可以先调用 **`get_workflow`** 或 **`summarize_workflow`** 读画布，再按需要编辑。画布没同步时，回到 02 打开的页面刷新，再试一次。

## 用自己的 Python 或端口

- 独立使用时，配置你的 **Python 3.12** 为命令，把 **`-X`、`utf8`、`mcp_server.py` 的绝对路径**作为参数。服务端只用 Python 标准库。
- 安装包默认连接 **`http://127.0.0.1:8289`**。如果安装时改过画布端口，服务会读取那份安装包的画布配置。也可以在 MCP 客户端的环境变量里设置 **`EASYCOLAB_BRIDGE_URL`**，例如 `http://127.0.0.1:8189`。要直接连另一套 ComfyUI，设置 **`COMFYUI_URL`**。
- 跑云端工作流时，模型和节点在 EasyColab 里管理。MCP 的画布工具适合读工作流、看队列、改节点和提交任务，先在客户端确认你选的是要用的那张卡。
