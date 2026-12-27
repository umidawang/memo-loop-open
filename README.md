# Memo Loop Open

> **给 AI Agent：** 请读 [AGENTS.md](AGENTS.md)，那份是专门写给你的。
>
> **给人：** 看这一页就够了。不想自己动手，就把这句话发给你的 Agent：「照 https://github.com/umidawang/memo-loop-open 里的 AGENTS.md，帮我把这个装起来」。

极米（XGIMI）的 Memo Loop 手环是个很好用的产品。只是有时候有自己的需求，会想把里面的音频拿出来，自己识别、自己整理。这里提供一个方案：把手环里的录音拉到自己的 iPhone 和 Mac 上，识别成文字，再自动分类、写摘要、记待办、写日记。

**先说清楚：**

- **只供个人自己用，不要商用。**
- 现在的界面只是粗粗搓出来的，还有很多 bug，大家体验一下就行。
- 这不是官方项目，跟极米没有关系。只在 MP001（固件 1.0.1.264）上试过，换型号或换固件可能不能用。
- **录音同步完，手环就会自己删掉**（原因见下面），先拿不重要的录音试。

## 为什么要做手机 App

这个手环同一时间只能连一台设备。如果只用电脑端，手机想连手环，就得先在电脑上忽略这个设备、断开，再重新连接，来回切很麻烦。所以平时让手机连手环、拉录音，再传给电脑处理，电脑不去抢。

## 同步完就删，怎么给官方 App 留一份

录音同步过以后就从手环上自动删除，这是固件里写死的，改不了。

我的办法是：同步到接近 99% 的时候断开，手环会觉得这段还没传完，就不删。然后可以在官方 App 里再同步一次，用他们的云端处理。App 里的开关叫「给官方 App 留一份」，默认关着。

用之前要知道：

- 手机上这份的末尾会少几秒，头一次可能少十几秒。
- 手环只从最早的一段开始给，所以一次只能留一段，要等官方 App 同步走了才轮到下一段。
- 十秒左右的短录音来不及断，会直接取走。
- 不保证每次都留得住。断晚了手环还是会删，这时手机上的那份是完整或接近完整的。

## 它怎么工作

```
手环 ──蓝牙──▶ iPhone App ──加密直连 / 你自己的域名──▶ Mac 服务 ──▶ 识别、分类、摘要、日记
                    ◀────────────── 纪要取回手机 ──────────────
```

- **手环归手机用**：App 手动拉，或者隔 30 / 60 / 120 分钟在后台自动拉一次。也可以在网页里改成由 Mac 直接连手环。
- **Mac 负责重活**：排队识别、分类、写摘要；网页在 `http://127.0.0.1:8765`。
- **手机不囤录音**：Mac 识别完 24 小时后，手机上的声音自动删掉，点了星标的留下。没留的在 Mac 上，点播放会现取。
- 播放时能看出哪段有人声，也能只听人声。

## 要准备什么

| | |
|---|---|
| Mac | macOS，Python 3.11 以上，`brew install ffmpeg` |
| iPhone | iOS 17 以上；编译要 Xcode 和 `brew install xcodegen` |
| 语音识别 | 二选一：Vokie 桌面版并装好它的命令行，或者你自己的识别程序（见 `.env.example` 的 `ASR_COMMAND`） |
| AI 模型 | 可以不配。不配就用本地关键词规则分类和摘句子，不联网 |

## 第一步：Mac

双击 `server/start.command`。第一次会装依赖，然后打开 <http://127.0.0.1:8765>。

进「设置」填自己的东西：

- **选项卡**：录音分成哪几类。每一类有名字、颜色、说明（给 AI 看）和关键词（没配 AI 时靠它分类），最多 8 类。改名后旧录音跟着改；删掉的分类，里面的录音变成「未分类」。
- **日记**：把其中一类自动写成日记。可以改名字、改存放位置，写上你的背景和要求，还有语音识别老听错的词。不想要就关掉。
- **AI 模型**：OpenAI 兼容接口、Gemini、Vertex AI，填你自己的 Key。

数据都在 `~/Library/Application Support/MemoLoopOpen`，跟代码分开。想换地方就设环境变量 `MEMOLOOP_HOME`。

## 第二步：iPhone

### 装 App

两种办法选一种：

**下载现成的。** 到 [Releases](https://github.com/umidawang/memo-loop-open/releases/latest) 下载 `MemoLoop.ipa`。它没有签名，不能直接装，要先用签名软件签名。淘宝上可以看看，具体哪家就不推荐了。

**自己编译。** 新建 `ios/Local.xcconfig`，写上你自己的团队和 App ID：

```
DEVELOPMENT_TEAM = 你的团队 ID
APP_ID = com.你的名字.memoloop
```

再生成工程，用 Xcode 打开，选自己的手机运行：

```bash
cd ios && xcodegen generate && open MemoLoop.xcodeproj
```

用免费的 Apple 账号这样装，7 天就会过期，要重装。想长期用还是得找签名软件。自己打包用 `ios/tools/make_ipa.sh`。

有的签名方式会改 App ID 或去掉后台权限，可能影响连手环和自动同步。

### 连上 Mac

让 Mac 服务开着，手机和 Mac 在同一个 Wi-Fi 或热点。

1. 在 Mac 的网页里打开「手环同步」，点「连接手机」。
2. 用 iPhone 自带的相机扫那个码，在 App 里点「连接」。扫不了就复制连接码，到 App 的「手环」页点「粘贴连接码」。

**这个码就是连你 Mac 的钥匙，别截图发给别人。** 泄露了就删掉数据目录里的 `phone_sync` 文件夹，重启服务，再重新扫码，旧的就作废了。App 安装包里没有任何人的密钥。

### 连上手环

在 iPhone 的蓝牙设置里跟手环配对。官方 App 连着手环时这边连不上，要先让它断开。

## 出门也想同步（可选）

不设的话，手机和 Mac 在同一个 Wi-Fi 或热点里才同步。想随时同步，要有一个 https 地址能转到 Mac 的 8766 端口，比如用自己的域名开 Cloudflare 隧道：

```yaml
# cloudflared 配置
ingress:
  - hostname: memo.example.com
    service: https://127.0.0.1:8766
    originRequest: { noTLSVerify: true }     # 本机用的是自签证书
  - service: http_status:404
```

把地址写进 `.env` 的 `PUBLIC_URL`，重启服务，手机再扫一次码。

**只转 8766，不要转 8765。** 8766 每次请求都要密钥；8765 的网页没有密码，只给本机用。

## 你的数据去了哪里

- 录音、文字、纪要存在你的 Mac 和手机上，本项目没有服务器。
- 用 Vokie 识别时，声音怎么处理以 Vokie 的说明为准，它可能会上传到云端。
- 配了云端 AI 模型，录音的**文字**会发给你选的服务商。不想发就用「本地规则」。
- 打开云端归档（默认关），文件会传到你自己的 Google Cloud Storage。

录别人说话前先问一声。有些地方，没经过同意录音是违法的。

## 开发

```bash
cd server/tests && ../.venv/bin/python -m unittest      # 服务端
ios/tools/bandtest/run.sh                               # 手环协议和拉取流程，用模拟手环
```

测试素材都是现编的，不用真手环。手环的蓝牙协议见 [docs/PROTOCOL.md](docs/PROTOCOL.md)。

```
server/  web_app.py 网页和接口 · phone_sync.py 手机同步 · memo_store.py 数据和识别队列
         tabs.py 选项卡 · diary.py 日记 · ai_engine.py 模型接口 · band_service.py 和 bt_*.py Mac 直连手环
ios/     Sources/Band/ 蓝牙和协议 · Sources/Sync.swift 跟 Mac 同步 · Sources/Auto.swift 后台自动拉取
```

## 许可证

[PolyForm Noncommercial 1.0.0](LICENSE)：可以自己用、自己改，也可以分享给别人，**不可以商用**。
