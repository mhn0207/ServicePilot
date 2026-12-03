# 三分钟体验客服工作台

[播放工作台演示](servicepilot.webm)

[![客户收到登录排查与两笔流水的答复，右侧显示分流与回执](workbench.png)](servicepilot.webm)

客户报告“登录 401，同时订单疑似重复扣款”。视频里，技术分支查认证资料，账单分支从 SQLite 读取两笔 199 元流水，一笔已入账，另一笔仍为预授权冻结。浏览器模拟丢失最后一帧，点击重试后用原请求编号取回答复。客户随后提交核验单，管理员查证据、写决定，客户切回自己的身份读到审核原因。

演示使用仓库的 Vue 工作台、FastAPI 聊天接口、路由编排、SQLite 和人工复核接口。模型输出、意图识别及一段认证资料固定，Redis 由内存替身提供。这样可以在本机复现同一个案例。想看真实模型对新问题的表现，可查看[成对评测报告](../evaluation/README.md)。

## 自己操作

准备 64 位 Python 3.12、Node.js 22 和浏览器。首次安装依赖需要联网。在仓库根目录打开 PowerShell。下面只安装演示依赖，固定检索直接提供示例资料，Windows 可以完全使用预编译的 Python 包。已有完整后端开发环境时可直接沿用。

```powershell
python -m venv backend/.venv
backend/.venv/Scripts/python.exe -X utf8 -m pip install --only-binary=:all: -r docs/demo/requirements.txt
cd frontend
npm ci
npm run build
cd ..
```

启动演示。macOS/Linux 将解释器路径替换为 `backend/.venv/bin/python`。

```powershell
backend/.venv/Scripts/python.exe -X utf8 docs/demo/serve.py
```

1. 打开终端给出的本机地址。点「连接配置」，以用户 `u1001` 填入终端给出的客户临时令牌。点「支付争议」示例并发送，查看答复中的两笔流水与右侧处理分支。
2. 发送 `确认提交退款核验 ORD-20261024`，复制返回的 `RFD-` 核验单号。手动演示默认正常交付答复，视频录制脚本会额外模拟断流与重试。
3. 在「连接配置」切换为 `demo-reviewer` 并使用管理员临时令牌。打开「人工复核 → 管理员队列」，选中这张单，检查两笔流水，选择决定并填写客户可见的原因。
4. 切回 `u1001` 与客户令牌，在「人工复核 → 查询我的核验单」输入核验单号。看到刚才的决定与原因即完成。终端按 Ctrl+C 退出，本次临时数据库随演示结束清理。

## 重新录制

完成前端构建后，在仓库根目录准备录制专用的 Playwright 及 Chromium，再运行脚本。它会自动创建临时身份、驱动浏览器并写入本目录中的视频与截图。

```powershell
cd docs/demo
npm install --no-save --package-lock=false playwright
npx playwright install chromium
cd ../..
backend/.venv/Scripts/python.exe -X utf8 docs/demo/serve.py --record
```

录制脚本断言两种角色与工具均参与、两笔流水状态正确、两次请求使用同一编号、历史只有一问一答，并验证审核后客户能读到决定。初次使用真实模型与完整存储时，按[后端运行说明](../../backend/README.md#账单沙盒演示)配置。
