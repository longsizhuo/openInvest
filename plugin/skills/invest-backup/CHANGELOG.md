# Changelog

## [0.3.4](https://github.com/longsizhuo/openInvest/compare/invest-backup-skill-v0.3.3...invest-backup-skill-v0.3.4) (2026-12-31)


### Bug Fixes

* **backtest:** bind historical macro freshness to the replay clock ([e57c4f0](https://github.com/longsizhuo/openInvest/commit/e57c4f07de79195ff459eb6286a500b6344ca31a))


### Docs

* **skill:** keep external market data optional and require explicit consent ([42ff97c](https://github.com/longsizhuo/openInvest/commit/42ff97c7480284c756bed6c0e3df589bbbb9d1bd))

## [0.3.3](https://github.com/longsizhuo/openInvest/compare/invest-backup-skill-v0.3.2...invest-backup-skill-v0.3.3) (2026-12-20)


### Bug Fixes

* **backup:** keep new archives private and protect legacy backup destinations ([#685](https://github.com/longsizhuo/openInvest/issues/685)) ([e6c8847](https://github.com/longsizhuo/openInvest/commit/e6c8847eb5a3067354568d80b3d008d2f5a58320))

## [0.3.2](https://github.com/longsizhuo/openInvest/compare/invest-backup-skill-v0.3.1...invest-backup-skill-v0.3.2) (2026-11-07)


### Bug Fixes

* **integrity:** bind proposals to evidence and preserve alert delivery receipts ([85fa706](https://github.com/longsizhuo/openInvest/commit/85fa70609d4bbbd60578a3a8aa6552890b43685c))

## [0.3.1](https://github.com/longsizhuo/openInvest/compare/invest-backup-skill-v0.3.0...invest-backup-skill-v0.3.1) (2026-11-06)


### Bug Fixes

* **integrity:** prevent HOLD lock-in and unqualified evidence feedback ([897897d](https://github.com/longsizhuo/openInvest/commit/897897d2e15a9351149844ff023292a0bfceed5b))

## [0.3.0](https://github.com/longsizhuo/openInvest/compare/invest-backup-skill-v0.2.3...invest-backup-skill-v0.3.0) (2026-10-17)


### Features

* **jobs:** scheduled backup with WAL checkpoint ([#446](https://github.com/longsizhuo/openInvest/issues/446)) ([9d3f1bc](https://github.com/longsizhuo/openInvest/commit/9d3f1bc38773c1f70b229b3804f3aca34b9e682d))

## [0.2.3](https://github.com/longsizhuo/openInvest/compare/invest-backup-skill-v0.2.2...invest-backup-skill-v0.2.3) (2026-10-13)


### Bug Fixes

* **skill:** keys never go through the chat; skill-relative run.sh paths ([accc7d9](https://github.com/longsizhuo/openInvest/commit/accc7d9155388debce51be810a0e581455dfa28c))

## [0.2.2](https://github.com/longsizhuo/openInvest/compare/invest-backup-skill-v0.2.1...invest-backup-skill-v0.2.2) (2026-10-13)


### Bug Fixes

* **plugin:** Hermes installs from plugin/, backend version pinned in run.sh; Codex/Hermes install docs ([#369](https://github.com/longsizhuo/openInvest/issues/369)) ([6153827](https://github.com/longsizhuo/openInvest/commit/61538273971a8b682761a8124e201aa2aaefc786))

## [0.2.1](https://github.com/longsizhuo/openInvest/compare/invest-backup-skill-v0.2.0...invest-backup-skill-v0.2.1) (2026-07-18)


### Bug Fixes

* **cr:** 依次修复 CR issue 第二批——8 处（[#231](https://github.com/longsizhuo/openInvest/issues/231)-[#234](https://github.com/longsizhuo/openInvest/issues/234) 中数据实锤与小 diff 项） ([0f42a68](https://github.com/longsizhuo/openInvest/commit/0f42a68dffb49975189460a787adfc146978009d))

## [0.2.0](https://github.com/longsizhuo/openInvest/compare/invest-backup-skill-v0.1.0...invest-backup-skill-v0.2.0) (2026-07-17)


### Features

* **skill:** 新增 invest-backup skill，备份/恢复不入 git 的关键数据 ([6c06dbc](https://github.com/longsizhuo/openInvest/commit/6c06dbc54a41c8c468a862ed82b8df74afa1439a))
