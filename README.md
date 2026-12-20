# 溶解热实验 · Solution Calorimetry Lab

树莓派接收 ESP32-S3 上报的电压、电流和温度，网页记录补偿加热、断电余温和同杯热容标定过程，支持单次和同杯连续多批加样，逐批估算摩尔溶解焓。

**协作起点为 [baseline-v0.3.0](https://github.com/antonchou/solution-calorimetry-lab/tree/baseline-v0.3.0)。** 该标签保留原发布包的 23 个文件。各组从最新 `main` 建分支，用标签做对照。历史软件测试见验收记录，装置精度和实测流程仍待验证。

[基线与待验证问题](docs/baseline.md) · [协作流程](CONTRIBUTING.md) · [平台操作手册](docs/operation.md) · [历史验收记录](VALIDATION.md)

## 连续量热与复核

- 手填本轮基准温度（℃），取接近实测起温的绝对读数。无需预热，不加 0.5 ℃，程序不会自动归零。预填每份质量，溶剂容积和 K 标定提醒温升可留空。
- 正式通电即开始积分，迅速投首份并确认。每批有效降温后首次回升穿过基准时，平台插值记录累计时间和电功。中间不断电，按提示投下一份并确认。末批回温时立即手动断电，测余温，再用同杯溶液标定 K。
- 每个累计回温点的电功减去同一份余热修正，得到截至该批的净吸热量。修正时剔除末批回温至实际断电的额外电功，详见[操作与质量判据](heater_monitor/static/dissolution-guide.html)。
- 完整 CSV 末行的 `dissolution_summary_json` 保存结果及质量标志。另可用 `/api/sessions/{id}/batches.csv` 导出逐批表，`{id}` 换成记录编号。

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

打开 [监测页面](http://127.0.0.1:8766) 和 [分步说明](http://127.0.0.1:8766/guide)。确认处于演示模式。按当前模拟液温填写基准，先用两份样品练习连续加样。手动模拟开启电源，逐份确认投料，在末批回温和同杯标定达标时分别模拟断电。等待两次断电后的峰值判定，再保存并检查两份 CSV。演示数据仅用于检查流程。使用 Ctrl+C 退出。此处用 8766 避开默认端口 8765。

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
