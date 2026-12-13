# 组间协作

在 [Issues](https://github.com/antonchou/solution-calorimetry-lab/issues) 中提出任务或认领[基线问题](docs/baseline.md)，写明涉及模块、负责人、复现条件与验收方法。表中的 CAL 编号是文档索引。涉及多个组时，先对齐串口字段、单位、缺失值含义、API 和 CSV 兼容方案。

## 提交一个改动

在仓库根目录执行。把示例分支名换成本次任务的名称。

```bash
git switch main
git pull --ff-only
git switch -c analysis/cal-03-peak
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pytest -q
node --check heater_monitor/static/app.js
```

修改后重新运行检查，用 `git add <文件路径>` 逐项暂存，检查 `git diff --cached` 后提交。用 `git push -u origin HEAD` 推送并向 `main` 发起 PR。没有写权限时可以从自己的 fork 发起 PR。建议由受影响的另一组复核，合并后保留原基线标签。

## 可复核的实验变更

- 算法改动提供合成输入、原版结果、新版结果、单位、容差和异常分支。可用 `git worktree add --detach ../calorimetry-baseline baseline-v0.3.0` 建独立工作目录。
- 固件改动说明设备版本、标定来源、字段变化和兼容性。两个同版参考文件原始内容相同，更新时注明是否同步。
- 页面改动给出演示模式操作步骤或脱敏截图。涉及导出时，核对原始 JSON、计算摘要、单位和历史兼容性。
- 原始实验库、串口日志、设备序列号、个人信息和凭据留在受控存储。仓库使用合成或经过审查的匿名样本。实测材料用组内记录编号关联提交、固件和校准快照。
