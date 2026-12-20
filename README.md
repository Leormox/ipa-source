# Leormox IPA Source

全自动聚合多个 GitHub 项目最新 Release `.ipa` 的 SideStore / LiveContainer / AltStore / Feather 订阅源（每 6 小时自动更新，免服务器、免维护）。

## 订阅地址

- **SideStore / LiveContainer（纯 IPA，推荐）**：`https://leormox.github.io/ipa-source/source.json`
- **TrollStore / TrollStore Lite / TrollApps（含 `.tipa`，如 Reynard）**：`https://leormox.github.io/ipa-source/trollstore.json`
- **备用 Raw 地址（兼容旧链接）**：`https://raw.githubusercontent.com/Leormox/ipa-source/main/apps.json`
- **网页预览 / 一键添加**：https://leormox.github.io/ipa-source/

## 如何使用（LiveContainer + SideStore）

1. 打开手机浏览器访问 https://leormox.github.io/ipa-source/ ，点击 **「添加到 SideStore」**；
2. 或者在 SideStore / LiveContainer 的「Sources / 软件源」中手动添加：
   `https://leormox.github.io/ipa-source/source.json`
3. 之后每当原项目发布新版本，GitHub Actions 会在 6 小时内自动检测并更新版本号、权限描述、更新日志、图标与直链（也可在本仓库 Actions 页面手动点击 `Run workflow` 立即同步）。

## 自动化原理

- 通过 `sources.json` 声明每个应用的来源（GitHub Release 或外部 AltStore JSON 源）。
- 脚本 `scripts/update_source.py` 在检测到新版本时，临时读取 `.ipa` 内的 `Info.plist` 自动提取真实 `CFBundleIdentifier`、`CFBundleShortVersionString`、`CFBundleVersion`、`MinimumOSVersion` 与隐私权限描述，并解码提取高分辨率 App 图标保存到 `docs/icons/`（**仓库不保存任何 `.ipa` 安装包**）。
- 使用 `state/cache.json` 做增量缓存：未更新的应用不会重复下载检查，整体同步非常快。
- 单个上游临时异常时自动保留上一次有效条目，不会破坏整个源。

## 如何增删应用

只需直接在 GitHub 网页编辑 [`sources.json`](sources.json) 并提交，Workflow 会自动重新构建更新。

```json
{
  "id": "my-app",
  "name": "My App",
  "type": "github",
  "repo": "owner/repo",
  "include_prereleases": false,
  "asset_regex": "\\.ipa$",
  "developer": "Author",
  "subtitle": "Short description",
  "category": "utilities",
  "tintColor": "#4F46E5"
}
```
