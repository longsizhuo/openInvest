# Changelog

## [0.7.4](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.7.3...invest-setup-skill-v0.7.4) (2027-01-02)


### Bug Fixes

* **hermes:** 用官方 SDK 注册目录插件，隔离不同配置的本地摘要 ([#719](https://github.com/longsizhuo/openInvest/issues/719)) ([bf31b5e](https://github.com/longsizhuo/openInvest/commit/bf31b5ee3f75f73fd731ef7d96b1427d5c2f855c))

## [0.7.3](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.7.2...invest-setup-skill-v0.7.3) (2027-01-02)


### Bug Fixes

* **install:** 指定 ClawHub 发布者和 MCP 发行包，修复首次配置路径 ([#724](https://github.com/longsizhuo/openInvest/issues/724)) ([24675ef](https://github.com/longsizhuo/openInvest/commit/24675ef6319f7ebc8f6abfe5e6f5e9ae52d3761b))

## [0.7.2](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.7.1...invest-setup-skill-v0.7.2) (2026-12-31)


### Bug Fixes

* **backtest:** bind historical macro freshness to the replay clock ([e57c4f0](https://github.com/longsizhuo/openInvest/commit/e57c4f07de79195ff459eb6286a500b6344ca31a))


### Docs

* **skill:** keep external market data optional and require explicit consent ([42ff97c](https://github.com/longsizhuo/openInvest/commit/42ff97c7480284c756bed6c0e3df589bbbb9d1bd))

## [0.7.1](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.7.0...invest-setup-skill-v0.7.1) (2026-12-20)


### Bug Fixes

* **import:** require model origin approval before sending holdings ([#686](https://github.com/longsizhuo/openInvest/issues/686)) ([0b69d7f](https://github.com/longsizhuo/openInvest/commit/0b69d7fa381670d1399e9eea2a26b6b2b11051d9))

## [0.7.0](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.6.0...invest-setup-skill-v0.7.0) (2026-12-07)


### Features

* **plugin:** share MCP workflows with remote-first onboarding ([2a1e7a2](https://github.com/longsizhuo/openInvest/commit/2a1e7a2cd56367497dd223447c1de42fb16d327f))


### Bug Fixes

* **plugin:** isolate Hermes digest environment and require cron opt-in ([95a516d](https://github.com/longsizhuo/openInvest/commit/95a516deb294a67ff60942eb1768edbb105020db))
* **setup:** distinguish bundled local binding from user deployment choice ([8dc68eb](https://github.com/longsizhuo/openInvest/commit/8dc68ebfd897dac15169d69631d5ece561bc734d))

## [0.6.0](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.5.4...invest-setup-skill-v0.6.0) (2026-10-27)


### Features

* **plugin:** inject a ledger digest and wire up Hermes cron at onboarding ([#562](https://github.com/longsizhuo/openInvest/issues/562)) ([b4a3602](https://github.com/longsizhuo/openInvest/commit/b4a36022e7947ca0bf8055e7756f5c4c8e299614))

## [0.5.4](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.5.3...invest-setup-skill-v0.5.4) (2026-10-13)


### Bug Fixes

* **skill:** onboarding asks 3 questions; drop answers nothing reads ([a0a03dc](https://github.com/longsizhuo/openInvest/commit/a0a03dc4d62a59c99a5c57c47ba3bc494f5c8e7b))

## [0.5.3](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.5.2...invest-setup-skill-v0.5.3) (2026-10-13)


### Bug Fixes

* **skill:** keys never go through the chat; skill-relative run.sh paths ([accc7d9](https://github.com/longsizhuo/openInvest/commit/accc7d9155388debce51be810a0e581455dfa28c))

## [0.5.2](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.5.1...invest-setup-skill-v0.5.2) (2026-10-13)


### Bug Fixes

* **plugin:** Hermes installs from plugin/, backend version pinned in run.sh; Codex/Hermes install docs ([#369](https://github.com/longsizhuo/openInvest/issues/369)) ([6153827](https://github.com/longsizhuo/openInvest/commit/61538273971a8b682761a8124e201aa2aaefc786))

## [0.5.1](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.5.0...invest-setup-skill-v0.5.1) (2026-10-10)


### Bug Fixes

* **onboarding:** init --force updates name and risk tolerance in user.md ([#338](https://github.com/longsizhuo/openInvest/issues/338)) ([81a5bdf](https://github.com/longsizhuo/openInvest/commit/81a5bdfb1aa4d6ac9c97e6890d5c936ddf470158))

## [0.5.0](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.4.0...invest-setup-skill-v0.5.0) (2026-10-09)


### Features

* **onboarding:** new installs record the cash they enter; record_existing_position for pre-held positions ([#320](https://github.com/longsizhuo/openInvest/issues/320)) ([a5e54ba](https://github.com/longsizhuo/openInvest/commit/a5e54ba9d26aa4b208b715e9614bacf79d7de954))

## [0.4.0](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.3.1...invest-setup-skill-v0.4.0) (2026-07-16)


### Features

* **invest-setup:** SKILL.md 与 README 英文化 + 修存量 YAML 解析错误 ([6e1badd](https://github.com/longsizhuo/openInvest/commit/6e1badd014a40c170b5448a72d566ae0af43edce))

## [0.3.1](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.3.0...invest-setup-skill-v0.3.1) (2026-07-06)


### Docs

* **skill:** SKILL.md 补 Hermes 原生元数据（platforms + metadata.hermes.tags）——增量字段，Claude/Codex 忽略 ([fa69fd7](https://github.com/longsizhuo/openInvest/commit/fa69fd79db744a6fdbf68fb42bd174098c06275a))

## [0.3.0](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.2.0...invest-setup-skill-v0.3.0) (2026-07-05)


### ⚠ BREAKING CHANGES

* **plugin:** skill 源文件 git 路径变更 skills/* → plugin/skills/*（根 skills/ 符号链接保持磁盘兼容）

### Features

* **plugin:** Codex plugin cache 瘦身 44MB→156KB——真身入 plugin/，marketplace source 指回 ./plugin ([c3ad092](https://github.com/longsizhuo/openInvest/commit/c3ad0929960309afc90b0d822d8a0ad9d55c6ed4))

## [0.2.0](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.1.1...invest-setup-skill-v0.2.0) (2026-07-05)


### ⚠ BREAKING CHANGES

* **gui:** run.sh gui 子命令移除；web_api 不再挂载 GUI 静态文件

### Refactor

* **gui:** GUI 壳层退役——后端不再 serve 静态文件，Web API 标记 deprecated ([390c87d](https://github.com/longsizhuo/openInvest/commit/390c87d6c43775d03abe3dfd42df10bf74cc1679))

## [0.1.1](https://github.com/longsizhuo/openInvest/compare/invest-setup-skill-v0.1.0...invest-setup-skill-v0.1.1) (2026-06-13)


### Docs

* **setup-skill:** 新增'连接已有 hub'onboarding 路径 ([7ef9b8b](https://github.com/longsizhuo/openInvest/commit/7ef9b8b6bb8baf5222d320c508b35e458bfa1065))
