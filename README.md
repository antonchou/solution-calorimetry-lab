# 溶解热实验 · Solution Calorimetry Lab

树莓派接收 ESP32-S3 上报的电压、电流和温度，网页记录补偿加热、断电余温和同杯热容标定过程，按单次吸热溶解流程估算摩尔溶解焓。

**协作起点为 [baseline-v0.3.0](https://github.com/antonchou/solution-calorimetry-lab/tree/baseline-v0.3.0)。** 该标签保留原发布包的 23 个文件。各组从最新 `main` 建分支，用标签做对照。当前版本已通过软件测试，装置精度和实测流程仍待验证。

[基线与待验证问题](docs/baseline.md) · [协作流程](CONTRIBUTING.md) · [平台操作手册](docs/operation.md) · [历史验收记录](VALIDATION.md)

## 先跑演示

在 Linux、树莓派或 WSL 中使用 Python 3.13。演示无需连接设备。

```bash
git clone https://github.com/antonchou/solution-calorimetry-lab.git
cd solution-calorimetry-lab
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m heater_monitor --mode demo --http-port 8766 --db data/demo.sqlite3
```

打开 [监测页面](http://127.0.0.1:8766) 和 [分步说明](http://127.0.0.1:8766/guide)。确认页面显示演示模式。使用 Ctrl+C 退出。旧手册里的 8765 是程序默认端口，此处显式选择 8766 避免冲突。

## 准备实测

- **平台只监测。停止记录、退出网页或关闭程序都不会断开加热电源。**
- 先核对固件版本、采样电阻、分压倍率、参考温度计和线损校准。参考固件写有 0.100 Ω，历史配置还有 0.116 Ω、0.122 Ω。不要仅凭文件名选择参数或覆盖板端程序。
- 串口和数据库各自只允许一个采集实例使用。演示与实测分库，原始数据按组内约定备份。服务默认仅本机访问，未提供用户认证。

## 协作入口

| 方向 | 入口 | 重点核对 |
| --- | --- | --- |
| 仪器与固件 | [参考固件](firmware_reference/current_main.py) | 设备参数、单位、转换时间和质量标志 |
| 采集与存储 | [monitor.py](heater_monitor/monitor.py)、[core.py](heater_monitor/core.py) | 连续性、积分和数据库兼容 |
| 量热与校准 | [dissolution.py](heater_monitor/dissolution.py)、[measurement.py](heater_monitor/measurement.py) | 补偿、峰值、热容和不确定度 |
| 页面与接口 | [app.py](heater_monitor/app.py)、[静态页面](heater_monitor/static) | 阶段提示、历史记录和 CSV |
| 验证 | [测试](tests)、[演示样本](samples/demo.jsonl) | 样本文件仅用于电功回放，分步流程使用 demo 模式 |
