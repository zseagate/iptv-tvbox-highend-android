# IPTV 高配机顶盒：直播(TiviMate) + 点播(TVBox4.1+)

面向**高配安卓盒子**（Android 7+/9，如创维 E900V22C，SDK 28）的一键直播 + 点播方案。
低配（Android 4.4 / API 19）见姊妹仓库 **iptv-tvbox-lowend-android**。

| 用途 | App | 包名 | 关键点 |
|---|---|---|---|
| **直播** | **TiviMate** 2.1.5 | `ar.tvplayer.tv` | 读盒内本地服务 `http://127.0.0.1:8099/iptv.m3u`，不依赖主机 IP |
| **点播** | **TVBox4.1+** 0.0.7 | `com.tvbox.android44` | 自带较新 SSL，HTTPS MacCMS 源可用（暴风资源 首选） |

核心思路：**能本地化就本地化**。直播源由主机侧脚本从 `zseagate/hypnotix` 拉取、合并、
按仓库分组/排列规则重分类，推送到盒子 `/sdcard/iptv.m3u`；盒内 `nc`(toybox) 服务 8099 直接
供 TiviMate 读取。点播走 TVBox4.1+ 扫码/API 添加 MacCMS 源。

## 目录

```
apk/           TiviMate 2.1.5 + TVBox4.1+ 0.0.7 (manifest.tsv / checksums.sha256)
playlist/
  merge_playlists.py  原仓库完整规则管线: 提取(jsDelivr+iptv-org+fnos)
                      +按URL/频道名去重+探活+死链过滤+黑名单+重分类+排序+校验
  filter_playlist.py  探活/过滤引擎(probe/reachable/缓存/黑名单)
  verify_playlist.py  ParserException 校验剔除
  check_live.py check_loop.py check_content.py remove_loop.py
                      录播/循环频道检测与剔除(媒体序号+分片滚动+内容哈希)
  merge_rules.py      分组/排列规则(央视数字序 -> 分组顺序 -> 组内字母序)
  box-dead.env        死源/黑名单(IPTV_SKIP_HOSTS)
  gen_live.py         快速合并 hypnotix 的简易入口(不带探活, 调试用)
deploy/
  iptv-push-box.sh      推送 + 起盒内 httpd + 强制 TiviMate 重载
  install-httpd.sh      安装盒内 httpd(8099, /system 开机自启)
  iptv-refresh.sh       定时刷新(完整管线: 提取+探活+剔除循环 -> push)
  tvbox-vod-setup.sh    装 TVBox4.1+ + 添加/切换 MacCMS 源
  iptv_serve_one.sh     盒内 HTTP 应答(8099, 单连接)
  iptv_httpd.rc         盒内 init 开机自启
systemd/      iptv-live-refresh.{service,timer}  每4h 自动刷新(本地)
.github/workflows/iptv-live-refresh.yml  GitHub Actions 每日 03:00 UTC 定时刷新
             (线上提取+探活+去重+过滤, 产物 playlists/merged.m3u 提交仓库;
              raw 直链: https://raw.githubusercontent.com/zseagate/iptv-tvbox-highend-android/master/playlists/merged.m3u)
configs/      macms_sources.md(源选型) + sources.env(盒 IP/ADB)
install.sh    一键安装
```

## 快速开始（主机侧）

```bash
# 0. 连接盒子(需在盒子开 ADB/网络调试); 默认 192.168.10.165:60001, 可用 BOX 覆盖
export BOX=192.168.10.165:60001

# 1. 一键安装: APK + 盒内 httpd + 直播源 + 定时更新
bash install.sh

# 1b. 含点播源(MacCMS)。token 从电视"扫码添加接口"页读取, 或 --token 提供
bash install.sh --vod
bash install.sh --vod --token <token>

# 2. 只刷新直播源
bash deploy/iptv-refresh.sh
```

## 节目源规则（从原仓库 iptv-tivimate 同步）

`iptv-refresh.sh` 依次执行（与 iptv-tivimate 一致的规则）：

1. **提取**（`merge_playlists.py`）：基线(上次 merged.m3u，防上游抽风丢好源) 最高优先，
   再按 `jsDelivr Collect-IPTV(best_sorted) > iptv-org(news/cn/hk/tw/zh/movies/sports/ent) > fnos(BBC/CNN) > TVBox4.1+ 内置直播源(tvbox-builtin)` 合并；TVBox 补源为 `#genre#` txt 格式，自动剥离行尾 `$LR•...` 线路标签，仅用于补齐缺失的 CCTV/卫视/少儿等频道。
   上游 jsDelivr best_sorted 的 metshop 流媒体测试源（「名侦探柯南」等动漫/剧集轮播）由 `TEST_SOURCE_NAMES` 精确剔除，电影频道保留；CCTV 台标统一为 `CCTV-1综合` 格式。
2. **去重**：先按 URL 去重，再按**归一化频道名**去重（`norm_name`，如 CCTV-13/CCTV13 视为同一），
   高优先级源胜出。
3. **去不可播放**：`filter_playlist.probe` 逐流探活（HLS 分段真实可播、非 HTML/YouTube、码率达标），
   死链剔除；跟随重定向后的最终地址命中广告跳转农场（`mkt.m3u8`、`jsbt/jsbk` 签名跳转等）直接判死；DRM 加密流（`ARCVIDEO-PROTECTED`）判死；
   `box-dead.env` 死源黑名单(`IPTV_SKIP_HOSTS`)跳过；`verify_playlist` 剔除 ExoPlayer 解析失败条目。 高并发探活失败的 URL 自动以 ≤8 并发复测一次，避免瞬时 SSL/超时误杀。
4. **录播/循环剔除**：`check_live` 对所有 http(s) 地址（含 `iptv.php?id=...` 非 `.m3u8` 入口，先解析主播放列表）
   做媒体序号/分片滚动检测 -> `check_loop`(30s 复核) -> `check_content`(分片内容 MD5 确认) -> `remove_loop`，剔除录播/循环频道（`remove_loop.py` 内置「春晚」白名单/`IPTV_KEEP_NAMES`，春晚系列保留）。
5. **分组/排列**（`merge_rules`）：央视/CGTN -> 央视频道；凤凰/TVB/東森/中天/三立/民视 -> 港澳台频道；
   电影 -> 电影频道；体育 -> 体育频道；新闻 -> 新闻频道；国际公共 -> 海外频道·地区；其余按关键字归中文分类。
   排序：CCTV-1..17 数字序最前，再按 `电影频道/少儿动漫/新闻频道/...` 分组顺序，组内按英文名字母序。

## TiviMate 重载要点

TiviMate 会把列表缓存在 `TvPlayer.db`，**仅推送文件不会重载**。`iptv-push-box.sh` 在
`force-stop` 后给 playlist URL 加 `?ts=<时间戳>` 缓存破坏参数，使 TiviMate 下次启动即重新拉取
`http://127.0.0.1:8099/iptv.m3u`。

## App 自动更新检查（GitHub Actions）

`.github/workflows/app-update.yml` 每天 09:00（北京时间）检查 `configs/app-updates.json` 里登记的 App 上游 Release（与 `iptv-tivimate` 仓库同款机制）：

- 有新版本且 SHA256 校验通过 → 自动下载，更新 `apk/`、`manifest.tsv`、`checksums.sha256` 并提交回本仓库；
- 失败（如上游挂了/校验不通过）→ 开 Issue 提醒；
- 也可手动触发：Actions → App Update Check → Run workflow。

新增 App：在 `configs/app-updates.json` 的 `apps` 里加一项（package / upstream / info_asset / file_pattern）即可，
要求上游 Release 里有带 `versionCode` / `apkSha256` 的 JSON（本仓库按 `apk-info.json` 约定）。

> 盒子更新：仓库更新后，从 `apk/` 取新 APK，用 `adb install -r` 覆盖安装（签名不变可覆盖）。

## 安全与合规

仅整理开源壳 + 配置脚本，不内置、不转载、不提供任何片源/接口清单。请仅播放你自有或已授权内容。
