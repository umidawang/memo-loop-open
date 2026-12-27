# 本文件给 AI Agent 看，人不用看

人请看 [README.md](README.md)。下面的「你」指 Agent，「用户」指让你干活的人。

**English summary for agents:** Unofficial, noncommercial toolkit for the XGIMI Memo Loop recording wristband (model MP001). An iPhone app pulls recordings from the band over Bluetooth, sends them over pinned TLS to a local Mac service, which transcribes, categorizes, summarizes and writes a diary. This file tells you how to set it up for your user, how to verify each step, which steps only a human can do, and where the protocol notes are. No band is needed to build or run the tests.

## 什么时候用得上

用户有极米（XGIMI）Memo Loop 手环，并且想要下面任何一样：

- 把手环里的录音导出来，存到自己的 iPhone 或 Mac。
- 用自己的语音识别和 AI 模型处理录音，不走官方云端。
- 照着手环的蓝牙协议写自己的程序。直接看 [docs/PROTOCOL.md](docs/PROTOCOL.md)。

用不上的情况：没有 Mac（服务端只在 macOS 上跑，数据处理都在 Mac）；要做收费产品（许可证禁止商用）。

## 动手前先告诉用户

1. **录音完整传完，手环就会删掉自己那份。** 固件写死的，没有只读不删的命令。第一次先拿不重要的录音试。
2. 手环同一时间只能连一台设备。官方 App 连着时，这个 App 连不上。
3. 只在 MP001、固件 1.0.1.264 上试过。
4. 现成的 IPA 没有签名，用户要自己找签名办法。免费 Apple 账号装的 App 7 天过期。
5. 界面粗糙，bug 不少。

## 哪些事只能用户自己做

别替用户做，也别假装做完了。走到这一步就停下来，说清楚要点什么：

- 登录 Apple 账号，给 App 签名，在手机上信任开发者。
- 在 iPhone 蓝牙设置里跟手环配对。
- 用 iPhone 相机扫连接码，在 App 里点「连接」，允许蓝牙和本地网络权限。
- 提供 AI 模型的 Key。让用户自己填进网页「设置」，不要让他发在对话里。

## 搭起来

### 1. 环境

```bash
sw_vers -productVersion                       # 要 macOS
python3 --version                             # 要 3.11 以上，没有就 brew install python
command -v ffmpeg || brew install ffmpeg
```

只有要自己编译 App 才需要完整的 Xcode 和 `brew install xcodegen`。

### 2. Mac 服务

```bash
git clone https://github.com/umidawang/memo-loop-open.git
cd memo-loop-open
server/start.command                          # 前台常驻，放到后台任务里跑；第一次会自己建 .venv、装依赖
```

验证：

```bash
curl -s http://127.0.0.1:8765/api/state | python3 -c "
import json, sys
s = json.load(sys.stdin)
print('手机同步已启动:', s['phone'] is not None)
print('语音识别可用:', s['vokie']['available'], s['vokie']['message'])"
```

第一行要是 `True`。端口：8765 是网页，只给本机；8766 给手机，TLS 加密钥。端口被占用时，先查清是谁在用，不要直接杀掉。网页端口用 `start.command --port` 改，手机端口用 `PHONE_PORT` 改。

### 3. 语音识别（二选一，不配就只存录音，不出文字）

- **Vokie 桌面版**：装好并启用它的命令行，服务会自己找到。
- **自己的识别程序**：在 `~/Library/Application Support/MemoLoopOpen/.env` 写 `ASR_COMMAND=/绝对路径/程序`，重启服务。

`ASR_COMMAND` 的约定：收到两个参数，wav 路径和语言（如 `zh`）；往标准输出打一行 JSON；失败时退出码非 0。时间单位是秒。

```json
{"text": "全文", "segments": [{"startTime": 0, "endTime": 1.5, "text": "一句话"}]}
```

用户已经装了 whisper 一类的工具，就写个小脚本把输出转成这个格式。脚本放在仓库外面。

### 4. 分类、日记、AI 模型

默认用本地关键词规则，不联网。要改就让用户在网页「设置」里填，也可以调接口：

- `GET /api/tabs` 看现有分类，`POST /api/tabs` 保存。格式照 GET 返回的来。
- 接口不接受别的网站带来的 `Origin`，直接用 `curl` 就行。

### 5. iPhone App

**A. 用现成的包：** <https://github.com/umidawang/memo-loop-open/releases/latest/download/MemoLoop.ipa>。没签名，交给用户自己签。

**B. 自己编译：** 问用户要团队 ID，写 `ios/Local.xcconfig`（已被 `.gitignore` 挡住）：

```
DEVELOPMENT_TEAM = 用户的团队 ID
APP_ID = com.用户自己定.memoloop
```

```bash
cd ios && xcodegen generate && open MemoLoop.xcodeproj     # 让用户在 Xcode 里选手机运行
ios/tools/make_ipa.sh                                      # 或者在仓库根目录打一个没签名的包，成品在 ios/build/MemoLoop.ipa
```

### 6. 手机连 Mac

让用户打开 <http://127.0.0.1:8765> 的「手环同步」，点「连接手机」，用 iPhone 相机扫码。

**连接码里有密钥，等于用户这台 Mac 的钥匙。** 别把它打印到对话里，别写进日志、截图或提交。

验证（用户在 App 里点了「连接」之后）：

```bash
curl -s http://127.0.0.1:8765/api/state | python3 -c "
import json, sys
p = json.load(sys.stdin)['phone']
print('手机连过了' if p.get('seenAt') else '还没连上')"
```

### 7. 拉第一段录音

让用户断开官方 App，手环放在手机旁边，在 App 的「手环」页先点「只试连接」，成功后再点「拉取录音」。想让官方 App 之后还能同步，先打开「给官方 App 留一份」，并告诉用户：不保证每次留得住，末尾会少几秒。

再查一次上面的接口，`phone.recent` 里出现录音就通了。

## 连不上时

| 现象 | 先查 |
|---|---|
| App 说连不上 Mac | 服务开着没有；两台设备是不是同一个 Wi-Fi 或热点；iPhone 的「本地网络」权限；路由器有没有隔离设备 |
| 换过 `phone_sync` 目录或 `PUBLIC_URL` | 要重新扫码 |
| 找不到手环 | 官方 App 有没有断开；蓝牙权限；iPhone 蓝牙设置里有没有配对；手环有没有电 |
| 重新签名后连不上手环，或后台不同步 | 签名工具有没有删掉 `Info.plist` 里的 `UISupportedExternalAccessoryProtocols`、`UIBackgroundModes` |
| 一直排队不出文字 | `/api/state` 里 `vokie.available` 是不是 `true` |
| 没有二维码，只有连接码 | 旧的 `.venv` 缺依赖：`server/.venv/bin/pip install -r server/requirements.txt` |

## 改代码

```
server/  web_app.py 网页和接口 · phone_sync.py 手机同步 · memo_store.py 数据和识别队列
         tabs.py 选项卡 · diary.py 日记 · ai_engine.py 模型接口 · band_service.py 和 bt_*.py Mac 直连手环
ios/     Sources/Band/ 蓝牙和协议 · Sources/Sync.swift 跟 Mac 同步 · Sources/Auto.swift 后台自动拉取
```

改完跑测试。素材都是现编的，不用真手环，也不碰用户的数据：

```bash
(cd server/tests && ../.venv/bin/python -m unittest)       # 服务端
ios/tools/bandtest/run.sh                                  # 手环协议和拉取流程，要有 swiftc
```

- 手环测试按真实时间走，要几分钟。同一时间只跑一份，两份会互相影响。
- 手动试服务时，设 `MEMOLOOP_HOME` 指到临时目录，别用用户的正式数据。

## 不要做

- 不要提交 `.env`、录音、`Local.xcconfig`、`phone_sync/` 里的任何东西。
- 不要把 8765 转到公网或局域网，它没有密码。出门同步只转 8766，做法见 README。
- 不要为了测试去拉用户真手环里的重要录音。
- 不要拿去商用。许可证是 [PolyForm Noncommercial 1.0.0](LICENSE)。
