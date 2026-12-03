# ZD-WRJ 无人机诊断

[![CI](https://github.com/Gezeow/ZD-WRJ/actions/workflows/ci.yml/badge.svg)](https://github.com/Gezeow/ZD-WRJ/actions/workflows/ci.yml)

通过 USB 或 WiFi 连接无人机，自动判断飞机哪里出了问题、依据是什么、该怎么修。

- 支持 ArduPilot（4.3+）、PX4（1.13+）及其衍生固件
- 同时依据**当前状态**和**飞机上保存的飞行日志**进行诊断
- 每个结论都附带证据和修复建议，并标明本次诊断的覆盖范围
- 标准 Windows 安装包，可自选安装位置，软件内自动更新

> 当前处于测试阶段（0.x 版本）。

## 下载安装

到 [Releases](../../releases) 页面下载最新的 `ZD-WRJ-Setup-<版本>.exe`，运行安装向导即可。

首次运行时，Windows 可能提示“已保护你的电脑”（安装包暂未签名），点击“更多信息 → 仍要运行”。

## 遇到问题

在软件中点击 **帮助 → 导出诊断包**，把生成的 zip 文件附在问题反馈里。诊断包包含本次诊断的完整记录，可用于离线复现问题。

## 文档

- [实现方案](docs/实现方案.md)
- [设计方案](docs/无人机自动诊断系统%20设计与实现方案.md)
- [决策记录](docs/决策记录.md)

## 许可证

[MIT](LICENSE)
