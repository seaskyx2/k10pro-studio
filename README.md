# K10 Pro Studio v4.0

面向泉盛 **UV-K10 Pro**（F4HWN 固件）的一体化 **纯接收（Zero-TX）** Web 无线电工作台与 CLI 工具套件。

> **安全边界声明**：本项目严格遵循 **零发射（Zero-TX / Receive-Only）** 设计原则。所有串口控制指令仅执行调频、RSSI/噪声测量、Flash/APRS 读取，不包含任何 PTT/TX 触发逻辑，亦不解除固件的 `18–1300 MHz` / `F Lock` 发射禁令。请勿在未经授权的频段进行发射操作。

---

## 核心特性

### 1. K10 Pro Studio v4.0 (`k10pro-studio/`)
- **实时电台控制台与预设直达**：通过 USB CDC 串口自动识别设备（`36b7:ffff`），支持民航 ATIS/进近/塔台、铁路/海事/业余中继及自定义频率秒切（带模式白名单与名称清洗）。
- **原生 BLE 低功耗蓝牙无线监听与分段录音** (`BleAudioManager`)：
  - 基于 `bleak` 自动扫描/重连 `UV-K10` GATT 服务，内置帧序校验、CRC-16/XMODEM & CCITT 校验、IMA-ADPCM 实时解码与 Web Audio PCM 流广播。
  - 自动清理 BlueZ 残留连接；静噪开启录音自动按 5 分钟（4.8 MB）分段原子写入 WAV，支持 HTTP `Range` 拖拽回放与磁盘 FIFO 配额清理。
- **自适应频谱雷达与单频挂机审计**：
  - **信号侦测雷达 (`RadarScanner`)**：多波段快速扫频、动态底噪估计、瀑布图渲染、活跃频点自动驻留监听（停止后自动恢复原频点）。
  - **单频挂机审计 (`SingleFreqWatcher`)**：RSSI + Noise 双门限联合静噪判定，剥离 2.5s 静默尾拖精确统计真实通联时长，崩溃容错 JSONL 日志与防公式注入 CSV 导出。
- **过境卫星预报与实时多普勒追星 (`sat_tracker.py`)**：
  - 集成 CelesTrak TLE（单飞拉取 + 180s 失败冷却 + 2 MB 限制）与 `sgp4` 轨道传播，预报未来过境并绘制极坐标天空图（Skyplot）。
  - 支持 ISS、SO-50、AO-91、NOAA 气象卫星自动实时多普勒频偏修正追星，停止后校验 `_tune_gen` 安全恢复原频点。
- **空口数字解码、SSTV 慢扫描电视与气象探空 (`decoders.py`)**：
  - **数字解码 (`DigitalDecoderManager`)**：对接 `multimon-ng` + `sox`，实时监听 BLE 音频流或离线 WAV，解析 **APRS (AFSK1200)**、**DTMF**、**POCSAG**，并支持只读 **APRS-IS** 地平线盲区对比。
  - **SSTV 画廊 (`SstvEngine`)**：低内存分块 Overlap-Save FFT 调频解调，支持 **Robot36** 与 **PD120**（含 VIS 头识别、无 VIS 同步沿精对齐与内置自检 WAV 生成）。
  - **高空气象探空 (`SondeHubClient`)**：查询周边 500 km 在空无线电探空仪（RS41 等）并支持一键切频追踪。
- **纵深防御 HTTP 服务 (`server.py`)**：
  - 默认监听 `127.0.0.1:8765`；支持 `Host` 头白名单、写接口同源校验（`Origin` + `Sec-Fetch-Site` + 强制 `Content-Type: application/json`）、可选 `K10_API_TOKEN`（常量时间比对 `hmac.compare_digest`）、动态 CSP SHA-256 与安全响应头、连接数与上传大小限制。

### 2. CLI 工具集（根目录）
- [`k10_backup.py`](k10_backup.py)：严格只读备份工具（完整 2 MB 内部/外部 Flash 分块校验读取 + 稀疏代码插件导出）。
- [`k10_dfu_flash.py`](k10_dfu_flash.py)：USB DFU 固件刷写工具（校验栈顶/ResetVector Thumb 位，严格锁定 `0x08002000..0x0801FFFF`，保护校准区）。
- [`k10_install_apps.py`](k10_install_apps.py)：F4HWN App 槽位安装工具（先判长后解包、核对槽位回显）。

---

## 环境要求与安装

- **Python**：3.10+
- **系统可选依赖**（Linux 主机启用对应模块时需要）：
  - `bluez` / `bluetoothctl`（BLE 蓝牙音频接收）
  - `multimon-ng` 与 `sox`（数字报文实时/离线解码）
- **Python 依赖**：

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

---

## 快速启动

```bash
# 仅本机回环访问（默认）
python3 k10pro-studio/server.py

# 局域网访问并指定数据目录
K10_DATA_ROOT="$HOME/.local/share/k10pro-studio" \
  python3 k10pro-studio/server.py --host 0.0.0.0 --port 8765
```

### 常用环境变量

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `K10_DATA_ROOT` | `~/.local/share/k10pro-studio` | 录音、SSTV 图库、RF 审计日志与缓存根目录（权限 `0o700`） |
| `K10_PORT` | 自动探测 (`36b7:ffff`) | 强制指定对讲机串口路径（如 `/dev/ttyACM0`） |
| `K10_API_TOKEN` | 空（关闭） | 开启后 `/api/*` 请求须携带 `X-K10-Token` 请求头 |
| `K10_ALLOWED_HOSTS` | 本机及私有网段 | 逗号分隔的额外允许 `Host` 白名单 |

---

## 离线测试

测试套件全程模拟串口/HTTP/网络响应，无需连接实体电台或外网即可运行：

```bash
python3 -m unittest discover -s tests -v
```

详细的三视角安全与可靠性审计修复记录见 [`full-code-audit-report.md`](full-code-audit-report.md)。

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
