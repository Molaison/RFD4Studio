# RFD4 Studio

这里同时维护 PyMOL 客户端和网页版服务。使用已有 Studio 服务时，只安装客户端即可。两者各自安装和配置。

## 安装 PyMOL 客户端

在仓库根目录执行以下命令。构建 ZIP 只使用 Python 标准库。

```console
python scripts/package_plugin.py
```

1. 如果已安装集成 RFD4 的 PymolPlugins，先将其升级到 0.27.0 或停用该旧版本。
2. 在带 Qt 的 PyMOL 中打开 **Plugin → Plugin Manager → Install New Plugin**，选择 `dist/rfd4_pymol.zip`，完全退出并重启。
3. 打开 **Plugin → RFD4 · Proteina → 节点与连接**，填写服务根地址和访问令牌。默认地址为 `http://127.0.0.1:17865`。

单独安装提供面板、预览、测量和服务端功能。配色、光照、分链表面、Contacts 和按序列选择使用另装的 PymolPlugins。地址、令牌生命周期、独立 INI 文件及日常操作见[客户端指南](rfd4_pymol/README.md)。

## 安装网页服务

在 Linux 上使用独立的 Python 3.12 环境。在仓库根目录运行以下命令。这个环境内只应有一个 AtomWorks Studio 注释提供器，本包已包含适配版本。

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install ./server
.venv/bin/rfd4-studio init
.venv/bin/rfd4-studio serve
```

有构建好的 wheel 时，安装命令也可用 `.venv/bin/python -m pip install dist/rfd4_studio-0.3.0-py3-none-any.whl`。从源码构建 wheel 可运行 `.venv/bin/python -m pip wheel --no-deps -w dist ./server`。

浏览器打开 `http://127.0.0.1:17865/design/`，使用服务账户的 `~/.rfd4/access-token` 内容登录。PyMOL 连接同一端口的根地址。服务只监听回环地址，远程使用 SSH 本地转发或已有 HTTPS 反向代理。反向代理须转发整个站点根路径，包括 WebSocket。

可在 `init` 和 `serve` 前指定相同的 `--home /absolute/path`。例如启动第二个实例时，先运行 `rfd4-studio --home /path/to/instance init`，再运行 `rfd4-studio --home /path/to/instance serve --port 17866`。

| 默认目录中的文件 | 作用 |
| --- | --- |
| `access-token` | 浏览器和 PyMOL 共用的访问令牌 |
| `session-secret` | 服务端签署浏览器会话的密钥 |
| `backends.json` | 已配置计算服务的列表及默认项 |
| `sessions/`、`workspaces/` | 会话和工作区数据 |

`init` 仅补齐缺失文件，重新执行会保留已有配置和密钥。已有部署可通过 `RFD4_BACKENDS_FILE`、`RFD4_ACCESS_TOKEN_FILE`、`RFD4_SESSION_SECRET_FILE`、`ANNOTATION_STUDIO_SESSION_DIR`、`ANNOTATION_STUDIO_WORKSPACE_DIR` 分别指定路径。`serve --port` 优先于 `GRADIO_SERVER_PORT`。

### 接入现有计算服务

网页和 PyMOL API 可以独立启动、登录并导入结构。计算使用外部服务。初始 `backends.json` 中的 `local` 是配置名称，页面列出该项只表示配置已加载。初始配置面向同机已运行的兼容 HTTP 服务，`worker-token` 由该服务提供，与网页登录令牌分开保管。模型、权重和集群调度环境由计算服务管理。

迁移已有部署时，使用部署方管理的后端配置。检查 `default_backend` 对应已配置的 ID，以及每个执行节点的 Python、worker、配置文件、任务目录的绝对路径。更换虚拟环境路径后也需更新这些字段。运行时配置和凭据放在仓库外。

## 代码来源

- 客户端来自 PymolPlugins 0.26.0（`331fc2d`）。原生菜单与依赖已拆分，宿主验收位于 `tests/host/19_rfd4_integration.py`。
- 服务来自 f102 上 2026-12-08 的 Studio 网关发布版 `7938227d4436a87a`，包含网关、编辑器、PyMOL API、worker 适配器、随包文档与已构建网页资源。网页资源版本路径通过应用挂载提供。
- 随附 [AtomWorks Studio 0.0.6 许可](server/LICENSE.atomworks-studio.md) 和 [RFD4 上游文件信息](server/src/atomworks_studio_rfd4/_upstream/UPSTREAM.toml)及其[许可](server/src/atomworks_studio_rfd4/_upstream/LICENSE)。
