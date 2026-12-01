# YunTrail

这是一个面向 Windows x64 的云运动本地网页端工具。

纯 vibe coding 产物，作者非计算机专业学生。项目以简洁化为主，砍掉了很多繁琐配置，但也因此可能会对其他学校不适配。

> 目前仅测试过合肥大学 3.6.7 客户端配置，其他学校或版本请自行确认兼容性。

## 界面预览

首页（切换轨迹 / 地图视图，查看任务规则与打卡点）：

![YunTrail 首页的路线预览与任务面板](docs/images/home.png)

路线管理（按学期查看并一键导入历史路线）：

![YunTrail 路线管理页的历史记录和导入入口](docs/images/history-import.png)

*截图中的学校和路线均为离线示例。*

## 使用方式

1. 将文件完整解压到同一个文件夹，双击运行 `start.cmd`。
2. 如未安装兼容 Python，会自动弹出环境配置窗口，点「下载并启动」即可（也可指定本机已有 Python）。
3. 浏览器打开后按引导填入账号、选择任务与路线。正式运行前建议先点一次「离线检查」（不上传数据）。

详细说明见界面右上角「使用教程」或 [USAGE.md](USAGE.md)。

## 协议与免责声明

- **开源协议**：[PolyForm Noncommercial License 1.0.0](LICENSE)。允许自由学习、修改与分享，**严禁任何形式的商业化使用**（包括但不限于倒卖源码或打包程序、有偿代跑、嵌入收费服务等）。
- **第三方组件**：[Leaflet](launcher/assets/leaflet/LICENSE) · [YuNet](launcher/models/LICENSE)
- **免责声明**：仅供个人学习研究与交流，请遵守学校及平台规则，详见 [免责声明](USAGE.md#8-免责声明)。

## 致谢

设计与交互流程受 Zirconium233 及各位贡献者维护的 [yunForNewVersion](https://github.com/Zirconium233/yunForNewVersion/tree/develop) 启发，如果你追求更丰富、更精细的定制功能，推荐直接使用该项目。
