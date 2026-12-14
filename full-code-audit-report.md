# K10 Pro Studio & CLI 工具三视角正式代码审计报告

- **审计对象**：`k10pro-studio/`（`server.py`、`index.html`、`k10_proto.py`、`decoders.py`、`sat_tracker.py`）与根目录 CLI 工具（`k10_backup.py`、`k10_dfu_flash.py`、`k10_install_apps.py`）及测试套件（`tests/test_k10_suite.py`）
- **审计方法**：`full-code-audit` 三路并行独立只读审查（Whitebox Security Scan + Adversarial Review + Defect-First Review）并经源码逐行交叉核验去重。
- **审计日期**：2026-12-13
- **审计前发布裁决**：`NO-SHIP`（以下全部 18 项已于 K10 Pro Studio v4.0 迭代中逐项修复并通过离线自动化单测 + 实机验收）

---

## 一、P0 阻断级问题

1. **`[Adversarial + Security + Review]` 刷机/装 App 脚本缺串口独占锁、全链路接收端丢弃 CRC-16、回包字段校验缺失**
   - **原位置**：`k10_dfu_flash.py:66-88, 111-130, 159-166, 230-237`、`k10_install_apps.py:68-89, 155-212`、`server.py:262-283, 1256-1267`
   - **根因**：3 个 CLI 脚本未设置 `exclusive=True` 与 `write_timeout`，可能与后台 `server.py` 并发抢占 `/dev/ttyACM0`；所有 `FrameBuffer.fetch()` 均未核对尾 CRC-16；BLE `_handle_notify()` 明文校验失败后无条件进入 XOR 回退且不检任何 CRC；`k10_install_apps.py` 对 `ID_AP_IREP/EREP/WREP/VREP` 未先判长和槽位回显；`k10_dfu_flash.py` 剥离 FWAT 后未复检 `len(img) >= 256`、`ID_PAGE_ACK` 未核对会话号 `x4`。
   - **v4.0 修复状态**：已全部修复（见三脚本及 `k10pro-studio/k10_proto.py`、`server.py`）；实机联调补充：针对泉盛/F4HWN 设备→主机回包按协议填充 `0xFFFF` 尾 CRC 的硬件行为，所有串口 `FrameBuffer.fetch()` 在支持 `0xFFFF` 尾 CRC 的同时强制校验内部消息长度不变量 `4 + plen in (n, n - 1)`，防止伪造帧头/长度越界。

---

## 二、P1 / High 高危项

2. **`[Security + Adversarial + Review]` 空口 APRS 报文、BLE 设备名与 `/api/tune` 字段直拼 `innerHTML`（存储型/DOM XSS）**
   - **原位置**：`index.html:477, 616, 770-780, 943-953`、`server.py:458, 1348, 1530-1552`
   - **v4.0 修复状态**：前端全面引入 `escapeHtml()` 与事件委托，消除内联 `onclick` 拼接；后端对 `mode` 白名单校验、`name` 限长清洗，并下发严格浏览器安全头与 CSP。

3. **`[Security]` 全站无鉴权写接口 + 跨站 CSRF / DNS Rebinding 可绕过 UFW**
   - **原位置**：`server.py:1633-1636, 1669-1671, 1801-1913`
   - **v4.0 修复状态**：增加 `Host` 头白名单校验（仅放行本机及局域网自身 IP）；全部写接口验证 `Origin`/`Sec-Fetch-Site` 同源和 `Content-Type: application/json`；新增 `POST /api/aprs/sync` 替代带写副作用的 GET；支持可选 `K10_API_TOKEN`。

4. **`[Adversarial + Review]` `BleAudioManager` 生命周期状态机多处崩溃与永久死锁**
   - **原位置**：`server.py:913-915, 1304-1328, 1393-1408`
   - **v4.0 修复状态**：引入 `_lifecycle_lock` + 代际号 `_gen`；`finally` 中 `try/except` 保护落盘并无条件清空 `loop`/`stop_event`/`connected`/`connecting`；`_async_worker` 入口先检查 `_stop_requested`；`SingleFreqWatcher` 同样保护 `_flush_active()` 并确保复位 `running`。

5. **`[Adversarial + Security]` 持续收听导致 `_rec_buf` 无限增长直至 OOM + 磁盘无配额 + BlueZ 残留 `Connected: yes` 无法自愈**
   - **原位置**：`server.py:730-731, 1212-1236, 1299-1302, 1336-1382, 1737`
   - **v4.0 修复状态**：单段录音上限 5 分钟（4.8 MB）自动切片落盘、`RECORDINGS_DIR` FIFO 上限清理、分块/Range 流式下载；持久化已连接 MAC，扫描不到时检查 `bluetoothctl devices Connected` 并自动清理残留连接后重试。

6. **`[Adversarial + Review]` 并发与状态协同缺陷：`RadarScanner` 无锁迭代 500、复用 `stop_event` 制造僵尸线程、串口缺 `write_timeout` 死锁、`test_squelch`/`scan` 状态漂移**
   - **原位置**：`server.py:592, 804-846, 937-992, 1444-1479, 1567-1584`
   - **v4.0 修复状态**：各后台子系统独立 `_data_lock` + 每代新建 `threading.Event()` + `RadioState._mode_lock` 串行协同；串口统一 `write_timeout=1.5`；`test_squelch()` 仅在调频成功后置状态且恢复前检查雷达/多普勒状态；`scan()` 用 `try/finally` 恢复原频点。

7. **`[Review]` `SingleFreqWatcher._flush_active()` 将 2.5 秒静默尾拖计入持续时长导致 `< 0.6s` 短毛刺过滤失效**
   - **原位置**：`server.py:826-846, 901-905`
   - **v4.0 修复状态**：记录 `last_active_t`，用 `last_active_t - t0` 准确计算真实活动时长，并对 `_flush_active()` 加锁保证幂等。

8. **`[Adversarial + Review]` 持久化文件非原子写入，且 `rf_activity_log.jsonl` 单行损坏静默丢失后续历史**
   - **原位置**：`server.py:717-725, 1219, 1486, 1601-1607`
   - **v4.0 修复状态**：所有 JSON/WAV 改用「临时文件 + `fsync` + `os.replace`」原子替换并加锁；JSONL 加载逐行容错且超过 2000 行自动轮转。

9. **`[Review + Adversarial]` `k10_backup.py` 错误路径必崩 `NameError` + 假帧头超时 + 稀疏备份同名误导**
   - **原位置**：`k10_backup.py:75-87, 145-153, 261-263, 319-354`
   - **v4.0 修复状态**：修复 `info['params_version']`；改用强校验滑动 `FrameBuffer` 并核对响应长度；区分稀疏备份文件名 `codeplug_sparse_0xD7000.img` 与截断文件 `flash_0x000000_0x1FF000.bin`。

---

## 三、P2 / Medium 中危项

10. **`[Security + Adversarial]` HTTP 服务抗 DoS 弱点**（`_read_json()` 限 64 KB、socket `settimeout(15.0)`、总连接信号量上限、音频订阅者上限 8、捕获全部 `OSError`）。
11. **`[Adversarial + Review]` 前端 PCM 播放器重入竞态、`AudioContext` 后台挂起堆积与定时器塞爆连接池**（局部 `ctrl` 引用、`running` 校验、`src.onended` 断连、自动重连与串行 `setTimeout` 轮询）。
12. **`[Review]` 前端状态联动与高德地图边界 Bug**（刷新重启 Watcher/Doppler/Decoder 轮询、不覆写聚焦输入框、雷达停止恢复原频点、高德 Canvas/CSS 拖拽比例、纬度钳制 `[-85.0511, 85.0511]`、初始化同步家坐标）。
13. **`[Review]` Mic-E APRS 目的地址与经度字节未验范围**（`k10_proto._parse_mice_aprs` 严格校验编码字表及范围，非法包返回 `None`）。
14. **`[Adversarial]` 串口枚举硬编码 `/dev/ttyACM0` 与单机序列号**（改为按 USB VID/PID `36b7:ffff` 及描述动态识别，支持环境变量/`--port`）。

---

## 四、P3 / Low 低危项

15. **`[Security]` CSV 导出公式注入**（`sanitize_csv_cell()` 中和 `= + - @ \t \r` 前缀）。
16. **`[Security]` 文件与目录权限收敛及 DFU 资产解包防符号链接**（目录 `0o700`、敏感文件 `0o600`、`O_NOFOLLOW`）。
17. **`[Security]` 浏览器安全响应头与高德瓦片 `no-referrer`**（`X-Frame-Options: DENY`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`CSP`）。
18. **`[Review]` 串口应答先判长再索引与 APRS 240 槽地址/长度校验**。

---

## 五、已核查通过的核心约束与测试缺口收敛

- **纯接收零发射约束**：全库指令集仅包含 RX/读取命令，无任何 PTT/TX 触发；电台保持 `F Lock = DISABLE ALL`。
- **校准区 `0x020000` 保护**：备份纯只读、DFU 限定内部 Flash `0x08002000..0x0801FFFF`、App 安装走槽位抽象接口 `0..63`。
- **单元测试补全**：v4.0 新增 `tests/test_k10_suite.py` 自动化单测套件覆盖上述修复与核心算法。

---

## 六、v4.0 开源发布前二次三视角增量审计与修复（最终裁决：`SHIP`）

19. **`[Adversarial + Review]` `SstvEngine` 全整段 float64 双工 FFT 内存峰值过高 + 扫描线全量下标搜索退化**
    - **原位置**：`k10pro-studio/decoders.py`
    - **修复**：改用 `float32` 分块重叠保留（Overlap-Save）FFT（`block=61440, pad=2048`），内存峰值压降至 `<30 MB`；`_sample_scanline` 改为数学截断均值计算；WAV 解码增加 180 秒时长与 6–48 kHz 采样率校验及并发信号量上限；补充 VIS 缺失 WAV 的 1200->1500 Hz 同步沿精对齐与唯一 `_selftest_` 文件名。
20. **`[Review]` `DigitalDecoderManager` reader 异常导致 `sox` 僵尸进程泄漏 + `AprsIsWatcher` 行缓冲与退避缺陷 + `SondeHubClient` `None` 值崩溃**
    - **原位置**：`k10pro-studio/decoders.py`、`k10pro-studio/k10_proto.py`
    - **修复**：统一 `utf-8/replace` 解码与逐行异常隔离；检查 `sox` 存活状态并在 `finally` 中回收两个子进程；`AprsIsWatcher` 改用 64 KB 有界 `bytearray` 缓冲、90s 心跳超时与指数退避；`SondeHubClient` 增加 4 MB 上限与 `_safe_float`；`k10_proto._encode_dest_raw_from_call` 拦截非 ASCII 呼号。
21. **`[Adversarial + Review]` `TleStore` 刷新惊群 / `predict_passes` 跨窗口截断 / Worker 跨代 `stop()` 与 `_tune_gen` 竞态**
    - **原位置**：`k10pro-studio/sat_tracker.py`、`k10pro-studio/server.py`
    - **修复**：`TleStore` 加入单飞 `_fetch_lock`、180 秒失败冷却期及 2 MB 读限；`predict_passes` 在 `end_ts` 处继续追踪未结束过境至 LOS（+1800s）；`SingleFreqWatcher`、`RadarScanner`、`SatelliteDopplerTracker` 全量采用 `_gen` 与 `_tune_gen` 保护 `stop(restore=...)` 与 `restore_if_idle()`；`start_doppler` 在获取 `_mode_lock` 前预加载星历。
22. **`[Security + Review]` `GET` 写副作用 / `Sec-Fetch-Site` 与空体 `Content-Type` 绕过 / `API_TOKEN` 锁死首页 / 前端 XSS 与错误处理**
    - **原位置**：`k10pro-studio/server.py`、`k10pro-studio/index.html`、`k10_backup.py`
    - **修复**：`GET /api/aprs` 与 `/api/aprs/map` 强制 `refresh=False`；`POST` 先验 `Content-Type: application/json`；`Sec-Fetch-Site` 仅放行 `same-origin`/`none`；`API_TOKEN` 改用 `hmac.compare_digest` 并放行静态壳 `/`；清理 `temp_c` XSS 渲染，补全 7 个停止/清空按钮 `try/catch` 及多普勒/TLE 错误提示；清理全部个人路径、LAN IP 与硬件序列号，默认监听 `127.0.0.1`。
