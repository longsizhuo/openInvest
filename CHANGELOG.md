# Changelog

## [0.79.3](https://github.com/longsizhuo/openInvest/compare/v0.79.2...v0.79.3) (2027-01-02)


### Bug Fixes

* **clawhub:** 分别核对插件包和独立技能的版本再补发 ([#723](https://github.com/longsizhuo/openInvest/issues/723)) ([4315423](https://github.com/longsizhuo/openInvest/commit/43154238170769957de4dca8f78e1d9a842554a3))
* **hermes:** 用官方 SDK 注册目录插件，隔离不同配置的本地摘要 ([#719](https://github.com/longsizhuo/openInvest/issues/719)) ([bf31b5e](https://github.com/longsizhuo/openInvest/commit/bf31b5ee3f75f73fd731ef7d96b1427d5c2f855c))


### Docs

* **mcp:** 补齐 Cline 远程接入和只读状态核对步骤 ([#718](https://github.com/longsizhuo/openInvest/issues/718)) ([1621b84](https://github.com/longsizhuo/openInvest/commit/1621b84ed423bb48ec93275524c33f95bc67c7fc))

## [0.79.2](https://github.com/longsizhuo/openInvest/compare/v0.79.1...v0.79.2) (2027-01-02)


### Bug Fixes

* **cache:** 修复 Windows 深目录下行情回补无法加锁的问题 ([#721](https://github.com/longsizhuo/openInvest/issues/721)) ([9ddc4d1](https://github.com/longsizhuo/openInvest/commit/9ddc4d1514a8293bbd2e4fff8f082e7399242d5a))
* **deps:** 更新冷静期演示的 Vite 与 semver 补丁版本 ([#717](https://github.com/longsizhuo/openInvest/issues/717)) ([3100e19](https://github.com/longsizhuo/openInvest/commit/3100e19077d270bf2662d549f62011b247a96bc3))
* **install:** 指定 ClawHub 发布者和 MCP 发行包，修复首次配置路径 ([#724](https://github.com/longsizhuo/openInvest/issues/724)) ([24675ef](https://github.com/longsizhuo/openInvest/commit/24675ef6319f7ebc8f6abfe5e6f5e9ae52d3761b))

## [0.79.1](https://github.com/longsizhuo/openInvest/compare/v0.79.0...v0.79.1) (2027-01-01)


### Bug Fixes

* **holdings:** distinguish omitted cash from confirmed zero on onboarding ([601c4a5](https://github.com/longsizhuo/openInvest/commit/601c4a57e75257d6f4c40db0738776178894fa52))
* **holdings:** make imported currency aliases readable and reject ambiguous balances ([a122a6b](https://github.com/longsizhuo/openInvest/commit/a122a6bd7df8a69d97964055bf53caf6e350d7a8))
* **holdings:** prevent zero-unit imports and preserve cash on retry ([#712](https://github.com/longsizhuo/openInvest/issues/712)) ([44a92df](https://github.com/longsizhuo/openInvest/commit/44a92dfac88d1762cf08af4bd43a5d21bf30f871))
* **holdings:** recheck initialization under lock and preserve balances and receipts ([3939a03](https://github.com/longsizhuo/openInvest/commit/3939a038ad7b22c2755db9c37e9dc1f84fe897fb))
* **holdings:** reject missing and non-positive position quantities on import ([77fe786](https://github.com/longsizhuo/openInvest/commit/77fe7865cdd5ab3d449e29a4840409c2072e8ef0))

## [0.79.0](https://github.com/longsizhuo/openInvest/compare/v0.78.4...v0.79.0) (2026-12-31)


### Features

* **mcp:** add built-in interactive MCP App dashboard (open_dashboard) ([56e7e9c](https://github.com/longsizhuo/openInvest/commit/56e7e9c60ed3f01ba5f68bb33caf2f54e9de95a5))
* **regime:** 补充均线价差变化，正确标记持平和无效值 ([f186911](https://github.com/longsizhuo/openInvest/commit/f186911cbde80405b4515e8e7247466b0d1e178f))


### Bug Fixes

* **backtest:** bind historical macro freshness to the replay clock ([e57c4f0](https://github.com/longsizhuo/openInvest/commit/e57c4f07de79195ff459eb6286a500b6344ca31a))
* **backtest:** isolate replay state and fill orders at the next eligible quote ([d7f3c1a](https://github.com/longsizhuo/openInvest/commit/d7f3c1ae02794e03018b5801f282c73050a2491b))
* **backtest:** 按每日持仓估值，隔离回测数据并延后到可成交报价执行 ([9a077da](https://github.com/longsizhuo/openInvest/commit/9a077da7fcc0ce8bf5150c39ba7342cd344b8e94))
* **backtest:** 用历史决议时间评估宏观快照 ([8eb0d4d](https://github.com/longsizhuo/openInvest/commit/8eb0d4ddb5c23f3e5b30970a2ab4e2f5551a79c7))
* **cli:** preserve write keys and report uncertain ledger receipts ([2a7dfab](https://github.com/longsizhuo/openInvest/commit/2a7dfab198cddcf93ec6cf33f4f208676d729749))
* **cli:** 核验远程账本回执，结果未知时保留幂等键 ([5654a0b](https://github.com/longsizhuo/openInvest/commit/5654a0bf02ae9e5191425d0cb865372b9c7fde4d))
* **discovery:** keep current account data out of historical SEC screens ([6c2c540](https://github.com/longsizhuo/openInvest/commit/6c2c540ac53eca0caaec543f0579f0c5af00d78c))
* **qmuse:** use the React plugin version compatible with Vite 8 ([2075375](https://github.com/longsizhuo/openInvest/commit/2075375bde41adf83a8e7d2b0836e9109113dacb))
* **snapshot:** validate ledger archives and preserve originals on restore failure ([24ed20e](https://github.com/longsizhuo/openInvest/commit/24ed20e8c2bd7054a590aa75923abb6399cae5cb))


### Docs

* **cli:** explain how to reconcile uncertain remote ledger writes ([e6bd02d](https://github.com/longsizhuo/openInvest/commit/e6bd02dd08cf5e5cc11e9fe1126dd119ed360789))
* **skill:** keep external market data optional and require explicit consent ([42ff97c](https://github.com/longsizhuo/openInvest/commit/42ff97c7480284c756bed6c0e3df589bbbb9d1bd))
* **snapshot:** explain offline v2 recovery and interrupted restores ([7e8d2dd](https://github.com/longsizhuo/openInvest/commit/7e8d2ddda10c925321e849ba30eb0e6bf6faf0d3))
* **tests:** describe isolated and point-in-time replay coverage ([a3a2741](https://github.com/longsizhuo/openInvest/commit/a3a2741756b80f1d863a3430bd47f24992c72cba))

## [0.78.4](https://github.com/longsizhuo/openInvest/compare/v0.78.3...v0.78.4) (2026-12-28)


### Bug Fixes

* **news:** use current AKShare feeds and install dev dependencies in fresh CI ([c2fd498](https://github.com/longsizhuo/openInvest/commit/c2fd498a1c5b3d9433c150eea38d3dbf1dd45d7a))

## [0.78.3](https://github.com/longsizhuo/openInvest/compare/v0.78.2...v0.78.3) (2026-12-28)


### Bug Fixes

* **committee:** separate external CIO evidence and validate Jawz snapshots ([#699](https://github.com/longsizhuo/openInvest/issues/699)) ([0d90144](https://github.com/longsizhuo/openInvest/commit/0d901440e1e00f83ae15afad764ecf5fa63f0269))

## [0.78.2](https://github.com/longsizhuo/openInvest/compare/v0.78.1...v0.78.2) (2026-12-24)


### Bug Fixes

* **monitoring:** recover public feeds and deliver reviewed outcomes independently ([0ef3aa2](https://github.com/longsizhuo/openInvest/commit/0ef3aa2259ad59c04072e761c0c7bb137d748722))

## [0.78.1](https://github.com/longsizhuo/openInvest/compare/v0.78.0...v0.78.1) (2026-12-24)


### Bug Fixes

* **llm+watchdog:** add Gemini backend support, 402 circuit breaker, expired news disposition, and governance read retry ([339707b](https://github.com/longsizhuo/openInvest/commit/339707b8fe786d289036be986f710e51cd96fc36))
* **sentinel:** defer fixed jobs when governance changes during admission ([525ef87](https://github.com/longsizhuo/openInvest/commit/525ef876205928171ccd6683cfb7eb3fb84096a6))

## [0.78.0](https://github.com/longsizhuo/openInvest/compare/v0.77.2...v0.78.0) (2026-12-20)


### Features

* **discovery:** add SEC EDGAR supply-chain bottleneck discovery ([#681](https://github.com/longsizhuo/openInvest/issues/681)) ([ada0d0a](https://github.com/longsizhuo/openInvest/commit/ada0d0a098102189c33b5830a0f647125256a9f3))


### Bug Fixes

* **backup:** keep new archives private and protect legacy backup destinations ([#685](https://github.com/longsizhuo/openInvest/issues/685)) ([e6c8847](https://github.com/longsizhuo/openInvest/commit/e6c8847eb5a3067354568d80b3d008d2f5a58320))
* **import:** require model origin approval before sending holdings ([#686](https://github.com/longsizhuo/openInvest/issues/686)) ([0b69d7f](https://github.com/longsizhuo/openInvest/commit/0b69d7fa381670d1399e9eea2a26b6b2b11051d9))
* **plugin:** restrict automatic ledger digests to local Hermes CLI sessions ([#684](https://github.com/longsizhuo/openInvest/issues/684)) ([64cd1d2](https://github.com/longsizhuo/openInvest/commit/64cd1d24d7568743a9a054b74021e6808601533f))

## [0.77.2](https://github.com/longsizhuo/openInvest/compare/v0.77.1...v0.77.2) (2026-12-20)


### Bug Fixes

* **ledger:** return the persisted balance after deposits and withdrawals ([#657](https://github.com/longsizhuo/openInvest/issues/657)) ([c014633](https://github.com/longsizhuo/openInvest/commit/c014633c28e8a4d1b2266a2a4a1ce74c18e35ec7))

## [0.77.1](https://github.com/longsizhuo/openInvest/compare/v0.77.0...v0.77.1) (2026-12-15)


### Docs

* use the light and dark roundtable owl in both READMEs ([1a417b1](https://github.com/longsizhuo/openInvest/commit/1a417b10c194282eb187562a35bb200a8a6219b0))

## [0.77.0](https://github.com/longsizhuo/openInvest/compare/v0.76.0...v0.77.0) (2026-12-15)


### Features

* **intel:** add OKF KB wiki, TrendRadar adapter, 4-role isolation and kb_and_radar default ([1bb84a3](https://github.com/longsizhuo/openInvest/commit/1bb84a3d59306c7718ec347dda690c941f1344a0))
* **intel:** OKF KB Wiki + TrendRadar adapter + 4-role isolation ([ed123c6](https://github.com/longsizhuo/openInvest/commit/ed123c68b6dd52a4b79206edd5a450b0bc9c5b47))
* **research-cache:** add GPU Chronos support, holiday-bar fix, and atomic export/merge ([#675](https://github.com/longsizhuo/openInvest/issues/675)) ([3530186](https://github.com/longsizhuo/openInvest/commit/353018613c9e8c2a7b122cff2b4202f800558ba4))
* **research:** add expanded multi-market GPU price benchmark ([#676](https://github.com/longsizhuo/openInvest/issues/676)) ([9d9f2d4](https://github.com/longsizhuo/openInvest/commit/9d9f2d47331bc6c677af8a741d92966af780ba11))


### Bug Fixes

* **intel:** preserve bound pending/release events under kb_and_radar and align CI contracts ([10c0d1e](https://github.com/longsizhuo/openInvest/commit/10c0d1ee80ccabd46afd15f1885d311094d41bc3))

## [0.76.0](https://github.com/longsizhuo/openInvest/compare/v0.75.1...v0.76.0) (2026-12-14)


### Features

* **colab:** add Drive SHA-256 sync and --drive-dataset pull ([#672](https://github.com/longsizhuo/openInvest/issues/672)) ([fc9987c](https://github.com/longsizhuo/openInvest/commit/fc9987c314abe06f724a1e992ce2311ec73651af))

## [0.75.1](https://github.com/longsizhuo/openInvest/compare/v0.75.0...v0.75.1) (2026-12-14)


### Bug Fixes

* **mcp:** use the roundtable owl across server tools and plugin surfaces ([d41c42f](https://github.com/longsizhuo/openInvest/commit/d41c42fcae4965ac3c6f3155b8cb6a8d6cf66d93))

## [0.75.0](https://github.com/longsizhuo/openInvest/compare/v0.74.1...v0.75.0) (2026-12-14)


### Features

* **colab:** add Colab runner, Drive v3 backup, and MCP stdio bridge ([#664](https://github.com/longsizhuo/openInvest/issues/664)) ([255ff31](https://github.com/longsizhuo/openInvest/commit/255ff31a1c78fffdbe8093f23e83f545ae112c91))

## [0.74.1](https://github.com/longsizhuo/openInvest/compare/v0.74.0...v0.74.1) (2026-12-12)


### Bug Fixes

* **monitoring:** batch evidence checks and report timeouts by job ([82bacc0](https://github.com/longsizhuo/openInvest/commit/82bacc0268b2c825e15db67047f010269df26039))
* **monitoring:** batch evidence checks and report timeouts by job ([432a17c](https://github.com/longsizhuo/openInvest/commit/432a17cb0188c1a39b7c4620f75b1abc2fab7f3b))

## [0.74.0](https://github.com/longsizhuo/openInvest/compare/v0.73.1...v0.74.0) (2026-12-12)


### Features

* **colab:** add Google Colab and Drive quant workbench notebook ([94fde3a](https://github.com/longsizhuo/openInvest/commit/94fde3a0850b19e088bb3a81e943775ba748cf1f))

## [0.73.1](https://github.com/longsizhuo/openInvest/compare/v0.73.0...v0.73.1) (2026-12-10)


### Docs

* **readme:** mark 5 P0 MCP tools live on Hosted MCP ([d7d38f7](https://github.com/longsizhuo/openInvest/commit/d7d38f7106948c2fdca117320ccf44c98e4cd05c))

## [0.73.0](https://github.com/longsizhuo/openInvest/compare/v0.72.0...v0.73.0) (2026-12-10)


### Features

* **mcp:** add portfolio analytics and holding corrections ([4298ac5](https://github.com/longsizhuo/openInvest/commit/4298ac5dbb7258b08b4d3743afc3955d39142f8e))


### Bug Fixes

* **mcp:** avoid SQLite sidecars for checkpointed caches ([0f56d62](https://github.com/longsizhuo/openInvest/commit/0f56d62f2a1ad5c767c793ecb51ed723d674e7bb))
* **mcp:** preserve SQLite snapshots with concurrent writers ([d6bfb7a](https://github.com/longsizhuo/openInvest/commit/d6bfb7a28b612f35ca87582bf76c932e6a5ffc4b))
* **mcp:** protect read-only analysis and deletion audits ([20f5d07](https://github.com/longsizhuo/openInvest/commit/20f5d07c1f75d19189e4c30b52426065ba7dfce0))
* **mcp:** read committed SQLite WAL data in analytics ([ab56bf1](https://github.com/longsizhuo/openInvest/commit/ab56bf17c37536c64054d6598ca279be0f752795))

## [0.72.0](https://github.com/longsizhuo/openInvest/compare/v0.71.2...v0.72.0) (2026-12-10)


### Features

* **llm:** support custom HTTP headers via LLM_EXTRA_HEADERS ([#646](https://github.com/longsizhuo/openInvest/issues/646)) ([64064c4](https://github.com/longsizhuo/openInvest/commit/64064c46fe7657420c60a59fca01157150e5a9c4))


### Bug Fixes

* harden empty target_assets, class-share quotes, and cash valuation keys ([#648](https://github.com/longsizhuo/openInvest/issues/648)) ([e401df8](https://github.com/longsizhuo/openInvest/commit/e401df84c17179ca7cbe4883a7bb804da297a088))

## [0.71.2](https://github.com/longsizhuo/openInvest/compare/v0.71.1...v0.71.2) (2026-12-10)


### Bug Fixes

* **quotes:** 修复类别股取价并披露总资产估值缺口 ([#640](https://github.com/longsizhuo/openInvest/issues/640)) ([97e55f2](https://github.com/longsizhuo/openInvest/commit/97e55f2fb0f07cf0f0b7bdeef2250fb646195fc8))
* **strategy:** allow empty target_assets in StrategyData to avoid deadlock ([#614](https://github.com/longsizhuo/openInvest/issues/614)) ([6886c0d](https://github.com/longsizhuo/openInvest/commit/6886c0dccd2760d1f64149d4763e28e2f044ac5f))


### Docs

* update latest ([ceb8281](https://github.com/longsizhuo/openInvest/commit/ceb82815cb2003f7e9206e27df638eb11ec80066))

## [0.71.1](https://github.com/longsizhuo/openInvest/compare/v0.71.0...v0.71.1) (2026-12-10)


### Docs

* **readme:** add CLI vs Local MCP vs Hosted MCP comparison table ([12e8bbc](https://github.com/longsizhuo/openInvest/commit/12e8bbc3eb843428d0a06e0a5889885781382cd9))

## [0.71.0](https://github.com/longsizhuo/openInvest/compare/v0.70.1...v0.71.0) (2026-12-09)


### Features

* **market-cache:** share source reads and attach Chronos risk ([c5f027b](https://github.com/longsizhuo/openInvest/commit/c5f027b7605a2d1e0fc054ad5a46b2f427624113))


### Bug Fixes

* **market-cache:** retain Chronos history and validate Equibles closes ([baa431d](https://github.com/longsizhuo/openInvest/commit/baa431d4b712955ba1ddf05132893120622cffb9))

## [0.70.1](https://github.com/longsizhuo/openInvest/compare/v0.70.0...v0.70.1) (2026-12-08)


### Bug Fixes

* **registry:** shorten MCP server description ([18ce6bd](https://github.com/longsizhuo/openInvest/commit/18ce6bdd0b93203e979ae4b2e349e5b6969ebd01))

## [0.70.0](https://github.com/longsizhuo/openInvest/compare/v0.69.2...v0.70.0) (2026-12-08)


### Features

* **plugin:** switch plugin .mcp.json and PyPI/marketplace manifests to Hosted MCP ([620d6bb](https://github.com/longsizhuo/openInvest/commit/620d6bbfca0f7ed385c1c6cc24dd50cf68ae5d32))

## [0.69.2](https://github.com/longsizhuo/openInvest/compare/v0.69.1...v0.69.2) (2026-12-08)


### Docs

* prioritize Hosted MCP in README/llms-install and add server.json icon/websiteUrl ([8f47063](https://github.com/longsizhuo/openInvest/commit/8f4706391d421313685b76e9fe68c91b7db25550))

## [0.69.1](https://github.com/longsizhuo/openInvest/compare/v0.69.0...v0.69.1) (2026-12-07)


### Bug Fixes

* **cio,research:** align CIO JSON schema contract and enable read-only Chronos risk display ([c8de814](https://github.com/longsizhuo/openInvest/commit/c8de8141604cf9a8edaeb95504e5155b37f0bd41))

## [0.69.0](https://github.com/longsizhuo/openInvest/compare/v0.68.10...v0.69.0) (2026-12-07)


### Features

* **calc,committee:** unify per-leg cashflow math and six-stage decision clock ([e5959c3](https://github.com/longsizhuo/openInvest/commit/e5959c34d8d8231e56dd48c5b727a97e92307a8e))
* **calc,research:** add multi-horizon counterfactual regret scorer and rescore archived traces ([6ca9016](https://github.com/longsizhuo/openInvest/commit/6ca9016c9882b0c406158b6de3e868392db2c260))
* **calc,research:** derive endogenous friction and regime horizons for regret scoring ([9941caf](https://github.com/longsizhuo/openInvest/commit/9941cafad4d1a924f96ce4bf5fcb205afd4c53f3))
* **calc,services:** add portfolio risk, risk budget, and target-vol rebalance ([1b16b51](https://github.com/longsizhuo/openInvest/commit/1b16b51b2156de915b8f908adec162146121db87))
* **committee,calc:** add contrarian news-reaction evidence and symmetric regret calibration ([19b7420](https://github.com/longsizhuo/openInvest/commit/19b7420dc5e07248d42d6aa51757ed610032b035))
* **committee:** bind decisions and review plans to verified evidence ([c657164](https://github.com/longsizhuo/openInvest/commit/c65716493295ea5d1bb0b3b2c11975cf4e5f5696))
* **committee:** distinguish unknown account facts and scope claim citations ([fba919c](https://github.com/longsizhuo/openInvest/commit/fba919c3a8a3092dd1926708645828d27f5b9ec6))
* **events,calc:** add bilingual FinBERT news sentiment scorer and contrarian replay benchmark ([c0075ef](https://github.com/longsizhuo/openInvest/commit/c0075efa424b28e8e8aaa1ef7676e0b2fb871a78))
* **ledger,mcp:** separate decision feedback from execution evidence with immutable decision_id ([946e127](https://github.com/longsizhuo/openInvest/commit/946e12778299964ec3a30e7f9e9b6c3042d8e42c))
* **market:** qualify price feeds and propagate source failures ([fc3659f](https://github.com/longsizhuo/openInvest/commit/fc3659f417d532802dbf5716e51601edb08bb906))
* **research:** add Chronos-Bolt and Alpha158/LightGBM price models with OOS benchmark ([070ddbc](https://github.com/longsizhuo/openInvest/commit/070ddbcadf787d1d367b8af0a59a3334d7020ebd))
* **research:** add point-in-time quant distribution publisher for signed research bundles ([0eb3536](https://github.com/longsizhuo/openInvest/commit/0eb35364b2b6c00f21688bfa3afc2d056046ba69))
* **research:** add signed research bundle delivery, dual-entry resolver, and constrained plan ([b94d3fb](https://github.com/longsizhuo/openInvest/commit/b94d3fbd39b4ba77770b1dd7654c1a25f3e04356))
* **research:** unify internal quant trio with external open-source models and statistical gates ([bf87749](https://github.com/longsizhuo/openInvest/commit/bf8774927762f05c08d956e9f9cd9c360fb5f367))
* **services,committee:** add read-only Jawz macro/health committee sample ([b8bd254](https://github.com/longsizhuo/openInvest/commit/b8bd2549af7a62a44da711acec4c386c05ef87a1))
* **user-alpha,action-plan:** add beginner action plan and behavior-gap scoreboard across CLI, MCP, and Web API ([f5c9582](https://github.com/longsizhuo/openInvest/commit/f5c95820ca5696f9c29c6ea9d88da19bb9bbefef))


### Bug Fixes

* **api:** expose qualified decisions across MCP and web clients ([51ffe30](https://github.com/longsizhuo/openInvest/commit/51ffe300c7346e25d9c25ff73138f7d12c7e32f1))
* **ci:** update moved wiki links to openInvest-docs and run fresh-deps in isolation ([cfd90f0](https://github.com/longsizhuo/openInvest/commit/cfd90f0372f034e59bc6aacd9195fda949148f70))
* **market:** preserve gold quote units and price observation windows ([af9f818](https://github.com/longsizhuo/openInvest/commit/af9f818898796c57dca0a6445503fbe1d0ded234))
* **notifications:** preserve signal delivery state across failures and retries ([3578349](https://github.com/longsizhuo/openInvest/commit/3578349300f1a875f435177321b70aa71f6f2203))
* **plugin:** isolate Hermes digest environment and require cron opt-in ([95a516d](https://github.com/longsizhuo/openInvest/commit/95a516deb294a67ff60942eb1768edbb105020db))
* **plugin:** retain a private temp directory in Windows digest launches ([8083a1d](https://github.com/longsizhuo/openInvest/commit/8083a1d97e26c9c089fd931102a2ec2f226b5890))


### Docs

* mount openInvest-docs as optional git submodule ([#621](https://github.com/longsizhuo/openInvest/issues/621)) ([b67d4d9](https://github.com/longsizhuo/openInvest/commit/b67d4d9ed5aa3c9023c372b2dafbe2ea2485cc1b))
* simplify READMEs and split heavy docs to openInvest-docs ([#620](https://github.com/longsizhuo/openInvest/issues/620)) ([7115c41](https://github.com/longsizhuo/openInvest/commit/7115c41b3eb35aa0f19dcc563fd9255a1a458525))
* surface public website & docs repo in READMEs and sync submodule ([#622](https://github.com/longsizhuo/openInvest/issues/622)) ([d98ee17](https://github.com/longsizhuo/openInvest/commit/d98ee17afeb6721fa9ec03e429ed147fba616482))

## [0.68.10](https://github.com/longsizhuo/openInvest/compare/v0.68.9...v0.68.10) (2026-11-09)


### Bug Fixes

* **alerts:** preserve independent market observations and material risk notices ([38fb2ce](https://github.com/longsizhuo/openInvest/commit/38fb2cef37369a40f5dd192f0115634da2e31341))
* **cli:** keep review-required proposals out of order guidance ([cfabce8](https://github.com/longsizhuo/openInvest/commit/cfabce80ef66b7445a596b84e58164b7cdc79fb5))
* **committee:** accept emphasized risk fields without changing source text ([3823904](https://github.com/longsizhuo/openInvest/commit/38239042e8d3e396e954c631bd2cf0ce0142d81b))
* **committee:** avoid reading compound noun dates as currency amounts ([f9b4533](https://github.com/longsizhuo/openInvest/commit/f9b4533687954ae3a182d20fe1fc52e04d754f34))
* **committee:** bind market citations without granting account authority ([f7ec6fb](https://github.com/longsizhuo/openInvest/commit/f7ec6fb848c01eb05dff2856fc330483b1c48a6d))
* **committee:** bind market references and distinguish non-defect review notes ([8f9adcb](https://github.com/longsizhuo/openInvest/commit/8f9adcbd5a4d942cf7eb8ee4c4b245911a31ed13))
* **committee:** compute scenario amounts and reject ambiguous financial output ([79ecfd4](https://github.com/longsizhuo/openInvest/commit/79ecfd43fce0b6c79a946efe2a375547eda7eb86))
* **committee:** distinguish qualitative nonzero costs from account amounts ([9f81619](https://github.com/longsizhuo/openInvest/commit/9f816191753bc0ae322703f8f1f4e174599f8b0a))
* **committee:** preserve citation value relationships across narrative layouts ([75c7572](https://github.com/longsizhuo/openInvest/commit/75c7572e4083a004025ce933d665ffc38f00778b))
* **committee:** scan citation value links without exponential backtracking ([78c1e78](https://github.com/longsizhuo/openInvest/commit/78c1e7836106a492e012d28f6a0285c88c627356))
* **committee:** separate comparative market risk from account uncertainty ([0a99ca1](https://github.com/longsizhuo/openInvest/commit/0a99ca17dea1c933509767f73ef8733759fba434))
* **data:** preserve macro tool measurement types and observation times ([034317c](https://github.com/longsizhuo/openInvest/commit/034317c9c0b3de83369a4f64441ee11ff0f37325))
* **evidence:** bind future event audit hashes to canonical stored facts ([29b69e4](https://github.com/longsizhuo/openInvest/commit/29b69e4f3b769135ccaee57bdb2a4aa2039e73b8))
* **evidence:** seal typed position facts before committee analysis ([cb614e9](https://github.com/longsizhuo/openInvest/commit/cb614e942bea8b148d7fb574f5b30c157b8e66ad))
* **integrity:** bind advice to source authority and role output qualification ([b9b889f](https://github.com/longsizhuo/openInvest/commit/b9b889f2c30c8304645c5b7f0246e0cca6c0273f))
* **llm:** bind verifier limits and stop paid output failures from retrying ([d269ba1](https://github.com/longsizhuo/openInvest/commit/d269ba18c7dc06a4c2640f4595b23743efbc0771))
* **llm:** retain billed output failures without implicit synthesis retries ([439e322](https://github.com/longsizhuo/openInvest/commit/439e32294d27c2e842bbf7bd2e0a395a22584098))
* **market-data:** bind native quotes to provider observations across processes ([2d3096c](https://github.com/longsizhuo/openInvest/commit/2d3096c22fd77f39a290b7148905cf1ddb3d35d4))
* **performance:** reuse current permission snapshots and serialize public sync ([31100d7](https://github.com/longsizhuo/openInvest/commit/31100d7f32865208617bf13e736e197c814ec456))
* **review:** require factual witnesses and separate investment judgments ([86a9e8a](https://github.com/longsizhuo/openInvest/commit/86a9e8ae69b1700e275d60a011efea9ea4d37b97))
* **scheduler:** reuse current governance views across source batches ([d126d23](https://github.com/longsizhuo/openInvest/commit/d126d230e365907c7abc69cc8db0c1edb44d0298))
* 分离市场风险与账户约束，修复报价及通知盲区 ([4a7f1b9](https://github.com/longsizhuo/openInvest/commit/4a7f1b93a68071409e3484d37d2f51ee17ad749f))


### Docs

* **integrity:** document report citations and legacy audit hash scope ([3f1dd15](https://github.com/longsizhuo/openInvest/commit/3f1dd15cfab1691d62ae4c44d2341961ea5e38bb))

## [0.68.9](https://github.com/longsizhuo/openInvest/compare/v0.68.8...v0.68.9) (2026-11-08)


### Bug Fixes

* **dispatch:** prepare legacy receipts before taking the outbox write lock ([82d0e74](https://github.com/longsizhuo/openInvest/commit/82d0e742b1a5f37da9e64988019064dd3ae52647))
* keep historical receipt checks outside the notification writer lock ([#611](https://github.com/longsizhuo/openInvest/issues/611)) ([fcd08be](https://github.com/longsizhuo/openInvest/commit/fcd08be2a3bd5df5b436b9cb455cc7f2f877a880))
* keep legacy receipt verification outside the notification writer lock ([fcd08be](https://github.com/longsizhuo/openInvest/commit/fcd08be2a3bd5df5b436b9cb455cc7f2f877a880))

## [0.68.8](https://github.com/longsizhuo/openInvest/compare/v0.68.7...v0.68.8) (2026-11-08)


### Bug Fixes

* close repeated analysis and misleading operational incidents ([7c16684](https://github.com/longsizhuo/openInvest/commit/7c16684645a5715388d80a9d1f4ab54861d071e1))
* close repeated analysis and misleading operational incidents ([#607](https://github.com/longsizhuo/openInvest/issues/607)) ([7c16684](https://github.com/longsizhuo/openInvest/commit/7c16684645a5715388d80a9d1f4ab54861d071e1))
* **dispatch:** share qualified causes and preserve honest task outcomes ([29a1b8e](https://github.com/longsizhuo/openInvest/commit/29a1b8ef8b7e5f689369b682ff9f2e8fbc9efadc))
* **news:** reuse qualified retained input across metadata revisions ([58615b1](https://github.com/longsizhuo/openInvest/commit/58615b155c22d7d50cc6f63d38cecf450c29a1a2))
* **recovery:** reconcile historical incidents against preserved evidence ([2408ea6](https://github.com/longsizhuo/openInvest/commit/2408ea620df0119cd5386b3eb51b277e8584dcb3))

## [0.68.7](https://github.com/longsizhuo/openInvest/compare/v0.68.6...v0.68.7) (2026-11-08)


### Bug Fixes

* **notifications:** aggregate maintenance alerts and bound email delivery ([9768ba0](https://github.com/longsizhuo/openInvest/commit/9768ba0609cf3ceafe834b8c072aff0721d34094))

## [0.68.6](https://github.com/longsizhuo/openInvest/compare/v0.68.5...v0.68.6) (2026-11-08)


### Bug Fixes

* **ledger:** separate estimates from confirmed execution evidence ([#601](https://github.com/longsizhuo/openInvest/issues/601)) ([34604ce](https://github.com/longsizhuo/openInvest/commit/34604ce0eeb8ea31552c34854b39cc92a1f566ee))

## [0.68.5](https://github.com/longsizhuo/openInvest/compare/v0.68.4...v0.68.5) (2026-11-08)


### Bug Fixes

* **integrity:** bind proposals to evidence and preserve alert delivery receipts ([85fa706](https://github.com/longsizhuo/openInvest/commit/85fa70609d4bbbd60578a3a8aa6552890b43685c))

## [0.68.4](https://github.com/longsizhuo/openInvest/compare/v0.68.3...v0.68.4) (2026-11-06)


### Docs

* **readme:** 补齐 Jawz、Tencent Cloud 与 Xiaomi 致谢 ([#586](https://github.com/longsizhuo/openInvest/issues/586)) ([8b35bcd](https://github.com/longsizhuo/openInvest/commit/8b35bcdb405515ea7fb691a329d45ac4b7b0e601))

## [0.68.3](https://github.com/longsizhuo/openInvest/compare/v0.68.2...v0.68.3) (2026-11-06)


### Bug Fixes

* **integrity:** validate review-plan units and exclude private state ([01ec3be](https://github.com/longsizhuo/openInvest/commit/01ec3be6ace44310535ba1de2d4e31388544dd7e))

## [0.68.2](https://github.com/longsizhuo/openInvest/compare/v0.68.1...v0.68.2) (2026-11-06)


### Bug Fixes

* **integrity:** prevent HOLD lock-in and unqualified evidence feedback ([897897d](https://github.com/longsizhuo/openInvest/commit/897897d2e15a9351149844ff023292a0bfceed5b))

## [0.68.1](https://github.com/longsizhuo/openInvest/compare/v0.68.0...v0.68.1) (2026-10-29)


### Bug Fixes

* **committee:** spell out symbol formats so agents can fix bare 6-digit codes ([#556](https://github.com/longsizhuo/openInvest/issues/556)) ([8f2c988](https://github.com/longsizhuo/openInvest/commit/8f2c988af6890ec1bcbea2845fd610f7c1efcb8d))
* **core:** run natively on Windows with byte-identical output ([#557](https://github.com/longsizhuo/openInvest/issues/557)) ([f36e97e](https://github.com/longsizhuo/openInvest/commit/f36e97e1bca9174bf08ddd3f1c06466da7fa9645))

## [0.68.0](https://github.com/longsizhuo/openInvest/compare/v0.67.0...v0.68.0) (2026-10-27)


### Features

* **cli:** offline ledger brief for host-agent hooks ([#560](https://github.com/longsizhuo/openInvest/issues/560)) ([d0da6ff](https://github.com/longsizhuo/openInvest/commit/d0da6ff2726027e86c29baa270c9d45c3f1dd943))
* **plugin:** inject a ledger digest and wire up Hermes cron at onboarding ([#562](https://github.com/longsizhuo/openInvest/issues/562)) ([b4a3602](https://github.com/longsizhuo/openInvest/commit/b4a36022e7947ca0bf8055e7756f5c4c8e299614))
* **scheduler:** keep the scheduler running for plugin installs ([#559](https://github.com/longsizhuo/openInvest/issues/559)) ([086abde](https://github.com/longsizhuo/openInvest/commit/086abde21e74ef7895685ad5704cd281a2beed6a))


### Bug Fixes

* **portfolio:** A 股裸码入账自动补 .SS / .SZ 后缀 ([#561](https://github.com/longsizhuo/openInvest/issues/561)) ([237bea1](https://github.com/longsizhuo/openInvest/commit/237bea1b05e32de3112b75feb3161b9bf39ab30d))

## [0.67.0](https://github.com/longsizhuo/openInvest/compare/v0.66.0...v0.67.0) (2026-10-20)


### Features

* **prices:** Equibles daily-price fallback for A-share / HK when Yahoo fails ([#548](https://github.com/longsizhuo/openInvest/issues/548)) ([e44d522](https://github.com/longsizhuo/openInvest/commit/e44d522c16add54492c11d0c3f18f13985f9230c))

## [0.66.0](https://github.com/longsizhuo/openInvest/compare/v0.65.0...v0.66.0) (2026-10-20)


### Features

* **valuation:** optional Equibles provider for A-share / HK fundamentals ([#547](https://github.com/longsizhuo/openInvest/issues/547)) ([31bf5ea](https://github.com/longsizhuo/openInvest/commit/31bf5ea8fbb4d89f49b9acd9d66ae535cae412ad))


### Bug Fixes

* **metrics:** sortino 删除「亏损日 &lt; 5 返 0」下限，少亏损日给真实值 ([46ba1ea](https://github.com/longsizhuo/openInvest/commit/46ba1eaff8091fceb788cac6fdbc997f9c12bbfc))
* **metrics:** sortino 超剪裁线截到 ±100、没亏过给 100，不再返 0 ([1427b8c](https://github.com/longsizhuo/openInvest/commit/1427b8c95c959956e4cbff7fb5d4c6de6cc35e5a))

## [0.65.0](https://github.com/longsizhuo/openInvest/compare/v0.64.0...v0.65.0) (2026-10-20)


### Features

* **ibkr:** configurable gateway port (ibkr.port) for a parallel paper account ([#545](https://github.com/longsizhuo/openInvest/issues/545)) ([e40370a](https://github.com/longsizhuo/openInvest/commit/e40370a889c609f51da093a9e9e23ac1309376e1))


### Bug Fixes

* **metrics:** sortino 下行偏差改用相对 MAR 的均方根 ([#544](https://github.com/longsizhuo/openInvest/issues/544)) ([09e90f2](https://github.com/longsizhuo/openInvest/commit/09e90f278321cd4b210f0e41c5dc659758bbae56))

## [0.64.0](https://github.com/longsizhuo/openInvest/compare/v0.63.0...v0.64.0) (2026-10-19)


### Features

* **ibkr-skill:** add BETA invest-ibkr operator skill — not recommended for anyone ([#527](https://github.com/longsizhuo/openInvest/issues/527)) ([2419fcb](https://github.com/longsizhuo/openInvest/commit/2419fcb40bc113cec6064c362cf1f8af925fb747))

## [0.63.0](https://github.com/longsizhuo/openInvest/compare/v0.62.1...v0.63.0) (2026-10-19)


### Features

* **ibkr:** route autopilot notifications through ibkr.notify_cmd ([#531](https://github.com/longsizhuo/openInvest/issues/531)) ([c155b12](https://github.com/longsizhuo/openInvest/commit/c155b1237d7ac822e6a88753ef9973fae721d9bc))

## [0.62.1](https://github.com/longsizhuo/openInvest/compare/v0.62.0...v0.62.1) (2026-10-19)


### Bug Fixes

* **autopilot:** IBKR cash-account FX — no pre-conversion, broker-confirmed negative cash ([#530](https://github.com/longsizhuo/openInvest/issues/530)) ([f714453](https://github.com/longsizhuo/openInvest/commit/f714453dd82d05d2d800f3ebcb841ece1ef8aae0))

## [0.62.0](https://github.com/longsizhuo/openInvest/compare/v0.61.0...v0.62.0) (2026-10-19)


### Features

* **autopilot:** IBKR via IB Gateway — whole shares, resident-session driver, IBKR news ([#526](https://github.com/longsizhuo/openInvest/issues/526)) ([b719dc2](https://github.com/longsizhuo/openInvest/commit/b719dc2787a5dae254749ce123c0483c35f91aae))

## [0.61.0](https://github.com/longsizhuo/openInvest/compare/v0.60.0...v0.61.0) (2026-10-19)


### Features

* **autopilot:** IBKR live autopilot — LLM picks and trades US stocks/ETFs via Web API OAuth under hard caps ([#522](https://github.com/longsizhuo/openInvest/issues/522)) ([348998e](https://github.com/longsizhuo/openInvest/commit/348998e3a85d2c3675355333b5b42268c8d9513e))

## [0.60.0](https://github.com/longsizhuo/openInvest/compare/v0.59.1...v0.60.0) (2026-10-19)


### Features

* **autopilot:** paper autopilot — fill the day's verdicts in an opt-in INVEST_HOME ledger ([#520](https://github.com/longsizhuo/openInvest/issues/520)) ([29b4497](https://github.com/longsizhuo/openInvest/commit/29b44978f871ca6a6f989cd09979acd7f3c80705))


### Bug Fixes

* **committee:** currency-formatted CIO amounts and the gold defense DCA gate ([#434](https://github.com/longsizhuo/openInvest/issues/434)) ([96b53e8](https://github.com/longsizhuo/openInvest/commit/96b53e882bc886393a43a75582617cc731162466))
* **daily_report:** keep the report when one asset's committee fails ([#435](https://github.com/longsizhuo/openInvest/issues/435)) ([5c4d9f3](https://github.com/longsizhuo/openInvest/commit/5c4d9f3a89d6e2d4d8f51137043f9277327eda01))
* **ledger,history:** reject non-finite amounts; read history from memory/.committee ([#436](https://github.com/longsizhuo/openInvest/issues/436)) ([dafbbae](https://github.com/longsizhuo/openInvest/commit/dafbbae5fcb5b4fa00528060ef8e003417997e3f))
* **market-data:** refresh today's intraday bar and rebuild NaN-close days ([#437](https://github.com/longsizhuo/openInvest/issues/437)) ([83ca446](https://github.com/longsizhuo/openInvest/commit/83ca446c52ef1a37fbd44134abe9e68041047f5b))

## [0.59.1](https://github.com/longsizhuo/openInvest/compare/v0.59.0...v0.59.1) (2026-10-19)


### Performance

* **committee:** send the prepare_committee brief once, without backend-only fields ([#517](https://github.com/longsizhuo/openInvest/issues/517)) ([eba1b24](https://github.com/longsizhuo/openInvest/commit/eba1b247c50294f0e77e3ee7b453fc3b2870cd78))

## [0.59.0](https://github.com/longsizhuo/openInvest/compare/v0.58.0...v0.59.0) (2026-10-19)


### Features

* **fleet:** Sonnet model arm for the paper fleet (--sonnet-arm) ([#498](https://github.com/longsizhuo/openInvest/issues/498)) ([cd12eed](https://github.com/longsizhuo/openInvest/commit/cd12eed7a4671b614024f644a2ecfa3ac2ae2371))
* **report:** agent-mode daily report built from submitted verdicts ([#510](https://github.com/longsizhuo/openInvest/issues/510)) ([5dc8823](https://github.com/longsizhuo/openInvest/commit/5dc8823a4d7680bee5e3384d6d188ddd73e03544))


### Bug Fixes

* **init:** onboarding gold rows go through gold_booking; USD/oz is rejected without failing init ([#514](https://github.com/longsizhuo/openInvest/issues/514)) ([6ad98a6](https://github.com/longsizhuo/openInvest/commit/6ad98a62998bba519a047e12bdfbc95e6f051c38)), closes [#501](https://github.com/longsizhuo/openInvest/issues/501)
* **what_if:** point the missing-holding hint at buy --existing-position, not the retired GUI ([#512](https://github.com/longsizhuo/openInvest/issues/512)) ([38e5325](https://github.com/longsizhuo/openInvest/commit/38e5325a51ebd1074ce86cf8737e0ed47b216859))

## [0.58.0](https://github.com/longsizhuo/openInvest/compare/v0.57.1...v0.58.0) (2026-10-18)


### Features

* **events:** agent mode — queue model work for the host agent ([#505](https://github.com/longsizhuo/openInvest/issues/505)) ([ed8727c](https://github.com/longsizhuo/openInvest/commit/ed8727ce4e00a6c0faff28237c597864b00580ef))
* **review:** split scorecard by model era (Sonnet 5.5 vs DeepSeek) + Coordinator records model ([#497](https://github.com/longsizhuo/openInvest/issues/497)) ([be74cd7](https://github.com/longsizhuo/openInvest/commit/be74cd7317002addb32993345ab6344bcd64b872))

## [0.57.1](https://github.com/longsizhuo/openInvest/compare/v0.57.0...v0.57.1) (2026-10-18)


### Bug Fixes

* **committee:** stop telling Risk Officer to call tools it does not have ([#500](https://github.com/longsizhuo/openInvest/issues/500)) ([6965016](https://github.com/longsizhuo/openInvest/commit/6965016a4de42f1b9a01ea4a81001276b7332f65)), closes [#476](https://github.com/longsizhuo/openInvest/issues/476)
* **import:** reuse buy's gold booking check in import --commit ([#499](https://github.com/longsizhuo/openInvest/issues/499)) ([48cd9ae](https://github.com/longsizhuo/openInvest/commit/48cd9aecb7ca0017ec8a0492f8f324880e94308f)), closes [#462](https://github.com/longsizhuo/openInvest/issues/462)

## [0.57.0](https://github.com/longsizhuo/openInvest/compare/v0.56.1...v0.57.0) (2026-10-18)


### Features

* **committee:** agent-run committee over MCP with backend-held facts ([#495](https://github.com/longsizhuo/openInvest/issues/495)) ([164e5d2](https://github.com/longsizhuo/openInvest/commit/164e5d2e63980a0ae17f280ce1be549f821ed5e8))

## [0.56.1](https://github.com/longsizhuo/openInvest/compare/v0.56.0...v0.56.1) (2026-10-18)


### Bug Fixes

* make LLM failures loud instead of silent successes ([#489](https://github.com/longsizhuo/openInvest/issues/489)) ([4c96774](https://github.com/longsizhuo/openInvest/commit/4c96774c1c5be19056cbdf5cc7e83f7b7a9bc989))

## [0.56.0](https://github.com/longsizhuo/openInvest/compare/v0.55.0...v0.56.0) (2026-10-18)


### Features

* **fund:** 场外基金两段式——下单扣现金记在途，确认日按净值到账（ADR-027 PR3） ([#490](https://github.com/longsizhuo/openInvest/issues/490)) ([36e9e32](https://github.com/longsizhuo/openInvest/commit/36e9e32db2ecb25a7c0430df2c97c17427acdd13))

## [0.55.0](https://github.com/longsizhuo/openInvest/compare/v0.54.1...v0.55.0) (2026-10-18)


### Features

* **ledger:** 账本活动类型 + 原始价估值（ADR-027 PR2） ([#482](https://github.com/longsizhuo/openInvest/issues/482)) ([e3bc54a](https://github.com/longsizhuo/openInvest/commit/e3bc54aef53b86fd50c98505f452f782b5d8d518))

## [0.54.1](https://github.com/longsizhuo/openInvest/compare/v0.54.0...v0.54.1) (2026-10-18)


### Bug Fixes

* **llm:** omit temperature and json_object for Claude models ([#483](https://github.com/longsizhuo/openInvest/issues/483)) ([cafdfb8](https://github.com/longsizhuo/openInvest/commit/cafdfb89a9627baded01ef13152a1f18fa1902f7))

## [0.54.0](https://github.com/longsizhuo/openInvest/compare/v0.53.1...v0.54.0) (2026-10-18)


### Features

* **events:** cap same-thesis reprints in the event brief and EVENT_STANCE ([9ba7b56](https://github.com/longsizhuo/openInvest/commit/9ba7b5639fa750810c89a6955ae80182c8d866f4))


### Bug Fixes

* **committee:** stop telling Quant to call tools it does not have ([9a4b549](https://github.com/longsizhuo/openInvest/commit/9a4b54957173c3c64fc2372710c40fb3f86f7dd5))


### Refactor

* **ledger:** 账本流水统一 Activity schema + replay_ledger 唯一读法（ADR-027 PR1） ([#479](https://github.com/longsizhuo/openInvest/issues/479)) ([c9db696](https://github.com/longsizhuo/openInvest/commit/c9db6964a4742af8a45a27eba55928647a1a23d5))


### Docs

* **skill:** point screeners / options / earnings calls / SEC filings at hosted MCPs ([46e0c55](https://github.com/longsizhuo/openInvest/commit/46e0c559f9ff2166f306c96d59f9012063cd8e1b))

## [0.53.1](https://github.com/longsizhuo/openInvest/compare/v0.53.0...v0.53.1) (2026-10-18)


### Docs

* **adr:** ADR-027 账本活动类型（分红/利息/费用/税/拆股/场外基金两段式确认）——设计提案 ([#472](https://github.com/longsizhuo/openInvest/issues/472)) ([101ea98](https://github.com/longsizhuo/openInvest/commit/101ea9881fadb1b27c72cbe69642632d52f37907))

## [0.53.0](https://github.com/longsizhuo/openInvest/compare/v0.52.0...v0.53.0) (2026-10-18)


### Features

* **sentinel:** per-symbol alert lines (price / daily move / drawdown from cost) ([#469](https://github.com/longsizhuo/openInvest/issues/469)) ([c460c47](https://github.com/longsizhuo/openInvest/commit/c460c4779f02c3d48b994973b2af1e62373ade8d))

## [0.52.0](https://github.com/longsizhuo/openInvest/compare/v0.51.1...v0.52.0) (2026-10-18)


### Features

* **daily_report:** 日报新增"今日持仓归因"段（C5） ([#468](https://github.com/longsizhuo/openInvest/issues/468)) ([8ef850b](https://github.com/longsizhuo/openInvest/commit/8ef850bcaf7d13a0db5860db9e894b4a03e7ef87))

## [0.51.1](https://github.com/longsizhuo/openInvest/compare/v0.51.0...v0.51.1) (2026-10-18)


### Bug Fixes

* **ops:** 运维加固 D3 超时+心跳 / D6 部署守卫 / D7 锁·jsonl·bak·scheduler unit ([#459](https://github.com/longsizhuo/openInvest/issues/459)) ([3149869](https://github.com/longsizhuo/openInvest/commit/3149869c89193f7afe334872faeeef2bf26723df))

## [0.51.0](https://github.com/longsizhuo/openInvest/compare/v0.50.0...v0.51.0) (2026-10-18)


### Features

* **review:** B4 四臂 A/B（舰队 --sealed-arm / --debate-arm / --macro-soft-arm + 独立复盘），live 裁决不变 ([#460](https://github.com/longsizhuo/openInvest/issues/460)) ([5a197d3](https://github.com/longsizhuo/openInvest/commit/5a197d3f47652aaf148f7c26556d6876a81837f2))


### Bug Fixes

* **portfolio:** gold booked per gram in CNY, MCP doctor + optional checks, target_pct writable ([#443](https://github.com/longsizhuo/openInvest/issues/443) [#444](https://github.com/longsizhuo/openInvest/issues/444) [#449](https://github.com/longsizhuo/openInvest/issues/449)) ([#457](https://github.com/longsizhuo/openInvest/issues/457)) ([30f120d](https://github.com/longsizhuo/openInvest/commit/30f120d2f582c2d90a4a4f7237b39b12a5075ea4))


### Refactor

* 去重 + 删死代码 + 文档漂移修正（[#236](https://github.com/longsizhuo/openInvest/issues/236) / 评审 D8） ([#458](https://github.com/longsizhuo/openInvest/issues/458)) ([a84632e](https://github.com/longsizhuo/openInvest/commit/a84632e1d103c58b51fbb63105a83fcd41f23159))

## [0.50.0](https://github.com/longsizhuo/openInvest/compare/v0.49.0...v0.50.0) (2026-10-18)


### Features

* **review:** 自报置信度校准 + 裁决中性度 + 同输入方差研究（Sprint 2 A5/A4） ([#455](https://github.com/longsizhuo/openInvest/issues/455)) ([2dd9229](https://github.com/longsizhuo/openInvest/commit/2dd922941a3bc25a1cdf1a4ef8c31338e7bc8a3d))

## [0.49.0](https://github.com/longsizhuo/openInvest/compare/v0.48.0...v0.49.0) (2026-10-17)


### Features

* **portfolio:** rebalance_plan turns strategy targets into a buy/sell list ([#447](https://github.com/longsizhuo/openInvest/issues/447)) ([3425844](https://github.com/longsizhuo/openInvest/commit/3425844a19e2242600b00df760722e9af2e1757e))


### Bug Fixes

* **pnl,portfolio:** public PnL chart and status stop assuming the author's assets (C4) ([#448](https://github.com/longsizhuo/openInvest/issues/448)) ([c5a774b](https://github.com/longsizhuo/openInvest/commit/c5a774b229890c584beb07b976d27142561afead))

## [0.48.0](https://github.com/longsizhuo/openInvest/compare/v0.47.0...v0.48.0) (2026-10-17)


### Features

* **jobs:** scheduled backup with WAL checkpoint ([#446](https://github.com/longsizhuo/openInvest/issues/446)) ([9d3f1bc](https://github.com/longsizhuo/openInvest/commit/9d3f1bc38773c1f70b229b3804f3aca34b9e682d))
* **review:** 反事实账本——每条裁决配同窗口基准超额与照做净损益 ([#442](https://github.com/longsizhuo/openInvest/issues/442)) ([ea19e06](https://github.com/longsizhuo/openInvest/commit/ea19e06d40603073fa41a0c45e9d24488142639f))


### Bug Fixes

* **committee:** Sprint 1 端到端跟进——成交匹配起点、单次上限措辞与守卫、缓存路径、performance 提示 ([#445](https://github.com/longsizhuo/openInvest/issues/445)) ([f02b3b2](https://github.com/longsizhuo/openInvest/commit/f02b3b29f39c6aa39825a60c87a8efbcfdab54b6))

## [0.47.0](https://github.com/longsizhuo/openInvest/compare/v0.46.0...v0.47.0) (2026-10-17)


### Features

* **committee:** Sanity 6 单次入场上限 + 删无出处 77% 规则 + 新闻注入防护 ([#430](https://github.com/longsizhuo/openInvest/issues/430)) ([81da569](https://github.com/longsizhuo/openInvest/commit/81da569837b624363a4b394addcfae3e7e08f55e))
* **portfolio:** real-account TWR/XIRR/drawdown/benchmark in status and daily report ([#433](https://github.com/longsizhuo/openInvest/issues/433)) ([74dac7b](https://github.com/longsizhuo/openInvest/commit/74dac7b1a1e50cbab66ae4e263180746eaa33480))

## [0.46.0](https://github.com/longsizhuo/openInvest/compare/v0.45.0...v0.46.0) (2026-10-17)


### Features

* **review:** 计分板诚实化——UNCLEAR 单列、同尺子基率/提升/区间 + transcript Input Health 块与同日重跑归档 ([#431](https://github.com/longsizhuo/openInvest/issues/431)) ([a76fcba](https://github.com/longsizhuo/openInvest/commit/a76fcbaf0cb8222dacbbc5128456dd23a5c63538))


### Bug Fixes

* **ledger:** idempotency key for money paths, agent-path decision matching, no bare load_dotenv ([#432](https://github.com/longsizhuo/openInvest/issues/432)) ([9df549d](https://github.com/longsizhuo/openInvest/commit/9df549d36543f7e98726cc6a2393223f23f9915f))

## [0.45.0](https://github.com/longsizhuo/openInvest/compare/v0.44.1...v0.45.0) (2026-10-17)


### Features

* **committee:** base currency for committee amounts, thresholds and portfolio summary ([#426](https://github.com/longsizhuo/openInvest/issues/426)) ([7b1519a](https://github.com/longsizhuo/openInvest/commit/7b1519a894e53aab4fa2a3cbba8789482a0917da))

## [0.44.1](https://github.com/longsizhuo/openInvest/compare/v0.44.0...v0.44.1) (2026-10-15)


### Bug Fixes

* **experiments:** demo chart labels and install commands on narrow screens ([#422](https://github.com/longsizhuo/openInvest/issues/422)) ([c26ebb5](https://github.com/longsizhuo/openInvest/commit/c26ebb5168f694541a0242791d7c57d5c4d56e51))


### Performance

* **valuation:** skip the yfinance lookup for off-exchange fund symbols ([#420](https://github.com/longsizhuo/openInvest/issues/420)) ([f0e7711](https://github.com/longsizhuo/openInvest/commit/f0e77110464d5dc4a9cae0e949541b035480ebaf))

## [0.44.0](https://github.com/longsizhuo/openInvest/compare/v0.43.0...v0.44.0) (2026-10-15)


### Features

* **portfolio:** count foreign cash in dry powder; one total-asset implementation ([#417](https://github.com/longsizhuo/openInvest/issues/417)) ([7802b71](https://github.com/longsizhuo/openInvest/commit/7802b7141e91a13b90b90d9a67f6c573c09a3190))


### Bug Fixes

* **experiments:** don't cache fund-lookup misses in the demo ([#418](https://github.com/longsizhuo/openInvest/issues/418)) ([1b601b4](https://github.com/longsizhuo/openInvest/commit/1b601b458e1b38c2c9eec2b5acb2da779bec3f9b))

## [0.43.0](https://github.com/longsizhuo/openInvest/compare/v0.42.4...v0.43.0) (2026-10-15)


### Features

* **cli:** add explain_decision subcommand for MCP parity ([#414](https://github.com/longsizhuo/openInvest/issues/414)) ([fea2c64](https://github.com/longsizhuo/openInvest/commit/fea2c64ad53ddc1270cfbd3f65d940a4185b66d2))


### Bug Fixes

* run.sh hints only on silent failures; JSON error for an uninitialized data dir ([#413](https://github.com/longsizhuo/openInvest/issues/413)) ([eb71140](https://github.com/longsizhuo/openInvest/commit/eb71140d0a2655f44d613dacd1fa75c6d446dd73))


### Docs

* install the Hermes plugin from the official catalog ([#415](https://github.com/longsizhuo/openInvest/issues/415)) ([694493b](https://github.com/longsizhuo/openInvest/commit/694493bca02904d3cb3549b27a15acb9d8fff445))

## [0.42.4](https://github.com/longsizhuo/openInvest/compare/v0.42.3...v0.42.4) (2026-10-15)


### Bug Fixes

* **committee:** load event brief in Coordinator prepare_committee_brief ([#404](https://github.com/longsizhuo/openInvest/issues/404)) ([e745ab5](https://github.com/longsizhuo/openInvest/commit/e745ab584f0a36a3dc7d10169f4d73f2fe713d13))

## [0.42.3](https://github.com/longsizhuo/openInvest/compare/v0.42.2...v0.42.3) (2026-10-15)


### Bug Fixes

* **prices:** skip half-formed NaN bars where we read yfinance directly ([#406](https://github.com/longsizhuo/openInvest/issues/406)) ([55863a9](https://github.com/longsizhuo/openInvest/commit/55863a9a57d0fa1413275e1c48fa93a42e0c6879))
* **web-api:** accept a missing buy currency, so remote buy works again ([#407](https://github.com/longsizhuo/openInvest/issues/407)) ([a7e9e38](https://github.com/longsizhuo/openInvest/commit/a7e9e38ad9ad4b1e3b2ec1f71d58a39f7cb2d00a))

## [0.42.2](https://github.com/longsizhuo/openInvest/compare/v0.42.1...v0.42.2) (2026-10-14)


### Bug Fixes

* **multi-currency:** quote-currency reentry, same-currency buys, no made-up FX ([#402](https://github.com/longsizhuo/openInvest/issues/402)) ([2d7d327](https://github.com/longsizhuo/openInvest/commit/2d7d327bd15ae93b554ad2b39fac12a922452b44))

## [0.42.1](https://github.com/longsizhuo/openInvest/compare/v0.42.0...v0.42.1) (2026-10-14)


### Bug Fixes

* **strategy:** default a new tracked asset's cap from the strategy instead of a raw schema error ([#363](https://github.com/longsizhuo/openInvest/issues/363)) ([b3d3da1](https://github.com/longsizhuo/openInvest/commit/b3d3da15586ba71b4718688dadd2daeebd5d5c03))

## [0.42.0](https://github.com/longsizhuo/openInvest/compare/v0.41.8...v0.42.0) (2026-10-13)


### Features

* **watchdog:** alert when a single news source goes silent for 24h ([#398](https://github.com/longsizhuo/openInvest/issues/398)) ([a793d3d](https://github.com/longsizhuo/openInvest/commit/a793d3ddf49a3ef6164442fc8063d13c9cd3524e))

## [0.41.8](https://github.com/longsizhuo/openInvest/compare/v0.41.7...v0.41.8) (2026-10-13)


### Bug Fixes

* **news:** fetch yfinance news via Search; Ticker.news endpoint 404s ([#393](https://github.com/longsizhuo/openInvest/issues/393)) ([c18fce5](https://github.com/longsizhuo/openInvest/commit/c18fce5c70b96bb94eb00d7ea19fe15cdc19da53))

## [0.41.7](https://github.com/longsizhuo/openInvest/compare/v0.41.6...v0.41.7) (2026-10-13)


### Bug Fixes

* **deps:** allow yfinance 1.x; lock 1.7.0 ([#392](https://github.com/longsizhuo/openInvest/issues/392)) ([abb76e4](https://github.com/longsizhuo/openInvest/commit/abb76e479ee6acbaebfea48de65cbd77adab3174))
* **deps:** drop the unused direct websockets dependency ([2ef7e1a](https://github.com/longsizhuo/openInvest/commit/2ef7e1a1c7d06deca4bcd9abb0e3ece9aa3eb313))


### Docs

* onboarding is 3 questions; keys go in .env, not the chat ([238e8e8](https://github.com/longsizhuo/openInvest/commit/238e8e81b14dd903c7ba23b9db0c532b5dbd1911))

## [0.41.6](https://github.com/longsizhuo/openInvest/compare/v0.41.5...v0.41.6) (2026-10-13)


### Bug Fixes

* **deps:** upper-bound the eight dependencies [#384](https://github.com/longsizhuo/openInvest/issues/384) missed ([#387](https://github.com/longsizhuo/openInvest/issues/387)) ([de8b802](https://github.com/longsizhuo/openInvest/commit/de8b80203b0c60faad1c1d576ef3ca2e49e45df7))

## [0.41.5](https://github.com/longsizhuo/openInvest/compare/v0.41.4...v0.41.5) (2026-10-13)


### Bug Fixes

* **deps:** upper-bound the backend dependencies ([#384](https://github.com/longsizhuo/openInvest/issues/384)) ([004f9b3](https://github.com/longsizhuo/openInvest/commit/004f9b37a21a6b56d78ab81349c21a9dace27eae))

## [0.41.4](https://github.com/longsizhuo/openInvest/compare/v0.41.3...v0.41.4) (2026-10-13)


### Bug Fixes

* **hermes:** MCP server via the plugin's pinned run.sh, trust untrusted ([3e1a9d7](https://github.com/longsizhuo/openInvest/commit/3e1a9d73d44aa38bc1a637f124e766ad70adcb2a))
* **init:** use the LLM key already in .env; doctor hints keep keys out of the chat ([8f151ba](https://github.com/longsizhuo/openInvest/commit/8f151ba9ffcd33553f726afee9c6b613ed401b79))

## [0.41.3](https://github.com/longsizhuo/openInvest/compare/v0.41.2...v0.41.3) (2026-10-13)


### Bug Fixes

* **plugin:** Hermes installs from plugin/, backend version pinned in run.sh; Codex/Hermes install docs ([#369](https://github.com/longsizhuo/openInvest/issues/369)) ([6153827](https://github.com/longsizhuo/openInvest/commit/61538273971a8b682761a8124e201aa2aaefc786))

## [0.41.2](https://github.com/longsizhuo/openInvest/compare/v0.41.1...v0.41.2) (2026-10-11)


### Bug Fixes

* **committee:** lens-off stress test in absolute CNY; drop concentration rules from prompts instead of hiding them ([3ac0ef2](https://github.com/longsizhuo/openInvest/commit/3ac0ef2edfb65015f812dd882d0890b573b9cc14))

## [0.41.1](https://github.com/longsizhuo/openInvest/compare/v0.41.0...v0.41.1) (2026-10-11)


### Bug Fixes

* **fund:** fall back to pingzhongdata NAV when lsjz fails; name unconverted funds on import ([f08b947](https://github.com/longsizhuo/openInvest/commit/f08b9470c86ffed4b2eed7d268bd2cd3a7cbc233))

## [0.41.0](https://github.com/longsizhuo/openInvest/compare/v0.40.4...v0.41.0) (2026-10-11)


### Features

* **committee:** run the committee on Chinese off-exchange funds (FUND:&lt;code&gt;) ([#349](https://github.com/longsizhuo/openInvest/issues/349)) ([a8b85d1](https://github.com/longsizhuo/openInvest/commit/a8b85d18d35ccb40c49710a0afc149a011c03d2a))

## [0.40.4](https://github.com/longsizhuo/openInvest/compare/v0.40.3...v0.40.4) (2026-10-10)


### Bug Fixes

* **onboarding:** init --force updates name and risk tolerance in user.md ([#338](https://github.com/longsizhuo/openInvest/issues/338)) ([81a5bdf](https://github.com/longsizhuo/openInvest/commit/81a5bdfb1aa4d6ac9c97e6890d5c936ddf470158))

## [0.40.3](https://github.com/longsizhuo/openInvest/compare/v0.40.2...v0.40.3) (2026-10-10)


### Bug Fixes

* **committee:** keep the blocked TRIM amount when Sanity 5 forces HOLD ([#343](https://github.com/longsizhuo/openInvest/issues/343)) ([c888c4f](https://github.com/longsizhuo/openInvest/commit/c888c4fe452af9710f62fe852bc66aa014949b24))
* **pnl:** stop writing the outperform feed into README ([#342](https://github.com/longsizhuo/openInvest/issues/342)) ([16d09d3](https://github.com/longsizhuo/openInvest/commit/16d09d3f94bf52afa9652acc697b30611d1cf00b))

## [0.40.2](https://github.com/longsizhuo/openInvest/compare/v0.40.1...v0.40.2) (2026-10-10)


### Bug Fixes

* **committee:** restrict CIO JSON verdict to the five-value enum ([#337](https://github.com/longsizhuo/openInvest/issues/337)) ([f66ba12](https://github.com/longsizhuo/openInvest/commit/f66ba120cf5b935d5cc119650eaae798ab4327e0))
* **mcp:** disable ingest_event in advisory mode ([#339](https://github.com/longsizhuo/openInvest/issues/339)) ([0d52d1e](https://github.com/longsizhuo/openInvest/commit/0d52d1e762b436bdbe4c96772eb5d490e7c97da4))
* **status:** only fetch and show ndq/gold/AUD sections when the user holds them ([#335](https://github.com/longsizhuo/openInvest/issues/335)) ([1b98c17](https://github.com/longsizhuo/openInvest/commit/1b98c17897a82fd017ddc51aecb84e4ff6e8b186))


### Docs

* **mcp:** stop hard-coding the MCP tool count; list every tool in the invest skill ([#336](https://github.com/longsizhuo/openInvest/issues/336)) ([3017df5](https://github.com/longsizhuo/openInvest/commit/3017df5c136e97cb1dc077b65546d3ae9817630a))

## [0.40.1](https://github.com/longsizhuo/openInvest/compare/v0.40.0...v0.40.1) (2026-10-09)


### Bug Fixes

* **mcp:** stream progress and offload blocking tool calls (port of [#325](https://github.com/longsizhuo/openInvest/issues/325)) ([#332](https://github.com/longsizhuo/openInvest/issues/332)) ([3ec76c3](https://github.com/longsizhuo/openInvest/commit/3ec76c3d8b1643b767c7bde9ebf3aefc225951c3))

## [0.40.0](https://github.com/longsizhuo/openInvest/compare/v0.39.4...v0.40.0) (2026-10-09)


### Features

* **onboarding:** new installs record the cash they enter; record_existing_position for pre-held positions ([#320](https://github.com/longsizhuo/openInvest/issues/320)) ([a5e54ba](https://github.com/longsizhuo/openInvest/commit/a5e54ba9d26aa4b208b715e9614bacf79d7de954))

## [0.39.4](https://github.com/longsizhuo/openInvest/compare/v0.39.3...v0.39.4) (2026-10-09)


### Bug Fixes

* **deps:** pin mcp below 2 so fresh installs don't crash on import ([#326](https://github.com/longsizhuo/openInvest/issues/326)) ([7acc3a9](https://github.com/longsizhuo/openInvest/commit/7acc3a99c17c97133ba8c1731c25042e6ee39477))

## [0.39.3](https://github.com/longsizhuo/openInvest/compare/v0.39.2...v0.39.3) (2026-10-09)


### Docs

* **mcp:** mark the issue [#191](https://github.com/longsizhuo/openInvest/issues/191) reports as based on unmerged local changes; 21 tools; Access-only Host note ([#319](https://github.com/longsizhuo/openInvest/issues/319)) ([a1a1088](https://github.com/longsizhuo/openInvest/commit/a1a1088cbe852ece091c16abbe880765b983e089))

## [0.39.2](https://github.com/longsizhuo/openInvest/compare/v0.39.1...v0.39.2) (2026-10-09)


### Docs

* **mcp:** record cross-machine testing for issue [#191](https://github.com/longsizhuo/openInvest/issues/191) ([#313](https://github.com/longsizhuo/openInvest/issues/313)) ([a9d2902](https://github.com/longsizhuo/openInvest/commit/a9d2902e24eea0d295c7be9969712b5dd18da500))

## [0.39.1](https://github.com/longsizhuo/openInvest/compare/v0.39.0...v0.39.1) (2026-10-09)


### Bug Fixes

* **benchmarks:** label Eastmoney fund NAV dates in China time via the shared fetcher ([2d5057c](https://github.com/longsizhuo/openInvest/commit/2d5057c43be4b72fe4db0036859372886b941198))
* **committee:** value off-exchange fund holdings at Eastmoney NAV in committee and daily report ([524f6bc](https://github.com/longsizhuo/openInvest/commit/524f6bcbc61c50dac69eb35f0b4db03429747329))
* **import:** derive fund cost basis from holding P&L, not cumulative return ([1c2c8e9](https://github.com/longsizhuo/openInvest/commit/1c2c8e971bfe53be3ad3a081589af46bb49c0131))
* **quotes:** refetch fund NAV after failures and read it from Eastmoney's f10 NAV endpoint ([82dd609](https://github.com/longsizhuo/openInvest/commit/82dd609bc435d845ae554ef033f9f160aeab1679))

## [0.39.0](https://github.com/longsizhuo/openInvest/compare/v0.38.1...v0.39.0) (2026-10-08)


### Features

* **mcp:** run_committee 上报辩论进度、decisions 支持过滤与截断（[#133](https://github.com/longsizhuo/openInvest/issues/133)） ([#309](https://github.com/longsizhuo/openInvest/issues/309)) ([447ab58](https://github.com/longsizhuo/openInvest/commit/447ab58a7d5875346f4bc92d45fde4640c630d92))


### Bug Fixes

* **pnl:** outperform 事件 label 只写方向，不量化不可比差值（[#234](https://github.com/longsizhuo/openInvest/issues/234)-3） ([#308](https://github.com/longsizhuo/openInvest/issues/308)) ([a3476ff](https://github.com/longsizhuo/openInvest/commit/a3476ffc0e1a4eeef7ff961e4b882058ff295714))

## [0.38.1](https://github.com/longsizhuo/openInvest/compare/v0.38.0...v0.38.1) (2026-10-08)


### Bug Fixes

* **events:** only target_assets start event-triggered committees; holdings-only symbols alert only ([#306](https://github.com/longsizhuo/openInvest/issues/306)) ([d189552](https://github.com/longsizhuo/openInvest/commit/d189552a3b569ef5b124e07d8ba887c5b7e2a510))

## [0.38.0](https://github.com/longsizhuo/openInvest/compare/v0.37.2...v0.38.0) (2026-10-08)


### Features

* **display:** show a deterministic same-kind lookup (live + paper fleet) next to verdicts instead of the CIO's self-reported confidence ([#296](https://github.com/longsizhuo/openInvest/issues/296)) ([aee3ad7](https://github.com/longsizhuo/openInvest/commit/aee3ad76bec62c2fd2f68c608b506e4209d9f699))
* **paper-fleet:** add a T2-CONFIDENCE CIO trial arm behind --t2-confidence-arm ([#293](https://github.com/longsizhuo/openInvest/issues/293)) ([6349beb](https://github.com/longsizhuo/openInvest/commit/6349beba20617ea8fa31e10707fab38ddba3d074))
* **report:** list recent asset-specific events next to single-stock verdicts in the daily email ([#289](https://github.com/longsizhuo/openInvest/issues/289)) ([a49f09d](https://github.com/longsizhuo/openInvest/commit/a49f09d5915cca2f3357b42374b21e456a434e51))
* **review:** unified weekend rule + re-export public accuracy summary ([#291](https://github.com/longsizhuo/openInvest/issues/291)) ([88ce9ff](https://github.com/longsizhuo/openInvest/commit/88ce9ffd1b48037244999af6f01ac97b4822c7d0))


### Bug Fixes

* **committee:** note that EVENT_STANCE is composition, not direction ([#286](https://github.com/longsizhuo/openInvest/issues/286)) ([bd8b2e5](https://github.com/longsizhuo/openInvest/commit/bd8b2e541adea8fb064f3322f4d40dc13de637c5))
* **events:** map HK names' US ADR/OTC tickers and common CSI 300 ETFs ([#288](https://github.com/longsizhuo/openInvest/issues/288)) ([39fdf07](https://github.com/longsizhuo/openInvest/commit/39fdf070d60ab18647993af6252193ba9a9005f4))
* **gold:** key spot-cache rows by bar date and write High/Low ([#287](https://github.com/longsizhuo/openInvest/issues/287)) ([482d17e](https://github.com/longsizhuo/openInvest/commit/482d17eb25123205e7d9a074e8360e939d166654))

## [0.37.2](https://github.com/longsizhuo/openInvest/compare/v0.37.1...v0.37.2) (2026-10-08)


### Bug Fixes

* **email:** render-time HTML allowlist for emails and the committee view ([#299](https://github.com/longsizhuo/openInvest/issues/299)) ([f073676](https://github.com/longsizhuo/openInvest/commit/f0736765f043d88b7dc0d867819aa53ed9aec260))

## [0.37.1](https://github.com/longsizhuo/openInvest/compare/v0.37.0...v0.37.1) (2026-10-08)


### Bug Fixes

* **email:** escape untrusted news text before it enters email markdown ([#290](https://github.com/longsizhuo/openInvest/issues/290)) ([9ef3d11](https://github.com/longsizhuo/openInvest/commit/9ef3d11e9ca71a95186c3d7f360db8e1f4a07b3b))

## [0.37.0](https://github.com/longsizhuo/openInvest/compare/v0.36.4...v0.37.0) (2026-10-08)


### Features

* **path-review:** write live results to path_review_live.jsonl and enable the weekly job ([#278](https://github.com/longsizhuo/openInvest/issues/278)) ([70f4d4b](https://github.com/longsizhuo/openInvest/commit/70f4d4bcd35802363b577c5eef548c138c81a419))
* **verdict-review:** live-only daily review, DB-only prices, summary split by source ([#279](https://github.com/longsizhuo/openInvest/issues/279)) ([4382f7e](https://github.com/longsizhuo/openInvest/commit/4382f7e0b1045e2fea2285d84c4c7982879685e8))


### Bug Fixes

* **sentiment:** update the opportunity caveat to the re-run evidence (−0.48%, not significant) ([#280](https://github.com/longsizhuo/openInvest/issues/280)) ([f2171bc](https://github.com/longsizhuo/openInvest/commit/f2171bc0272806f272e31f5333280f2c42f0b7a3))

## [0.36.4](https://github.com/longsizhuo/openInvest/compare/v0.36.3...v0.36.4) (2026-10-08)


### Bug Fixes

* **metrics:** ATR skips close-only rows instead of degrading the whole series to |ΔClose| ([#281](https://github.com/longsizhuo/openInvest/issues/281)) ([126305f](https://github.com/longsizhuo/openInvest/commit/126305f91621b7684cc495e7231069d559fe0dd5))

## [0.36.3](https://github.com/longsizhuo/openInvest/compare/v0.36.2...v0.36.3) (2026-10-08)


### Bug Fixes

* **committee:** stop forcing HOLD when CIO merely mentions [WORKER_UNAVAILABLE] ([#275](https://github.com/longsizhuo/openInvest/issues/275)) ([33db1d4](https://github.com/longsizhuo/openInvest/commit/33db1d4fdf3107e43512a7e9d83c0c9cdd74a8e3))
* **watchdog:** move SCHEDULED_SINCE to scheduler.cron so the watchdog sees the __main__ runner's registrations ([#274](https://github.com/longsizhuo/openInvest/issues/274)) ([5c8ef9c](https://github.com/longsizhuo/openInvest/commit/5c8ef9c03d112253683b9d3591af0f8d5559ad63))

## [0.36.2](https://github.com/longsizhuo/openInvest/compare/v0.36.1...v0.36.2) (2026-10-08)


### Bug Fixes

* **events:** 事件召回先按标的过滤再截断，按真实时刻取最新——低频持仓不再被挤成 0 条 ([#271](https://github.com/longsizhuo/openInvest/issues/271)) ([3842221](https://github.com/longsizhuo/openInvest/commit/3842221663fb190649a8034c49084415d68c477e))
* **market-data:** 今天的 close-only 行缺 H/L 时仍补刷一次 OHLCV ([#270](https://github.com/longsizhuo/openInvest/issues/270)) ([9eb3f72](https://github.com/longsizhuo/openInvest/commit/9eb3f72a5d2a02a9d707d99deba61c88875bd426))
* **watchdog:** 改排程后不再拿新 cron 套旧运行误报停摆 ([#272](https://github.com/longsizhuo/openInvest/issues/272)) ([5153b7c](https://github.com/longsizhuo/openInvest/commit/5153b7c4b3e661ec05b5f2d56bc50ef2f60ec2f2))

## [0.36.1](https://github.com/longsizhuo/openInvest/compare/v0.36.0...v0.36.1) (2026-10-08)


### Bug Fixes

* 计算口径一致性（[#234](https://github.com/longsizhuo/openInvest/issues/234)-2/5/6）——hit-rate 基准价统一、Quant 提示与 CIO 同一校准、Coordinator 补齐后处理 ([#263](https://github.com/longsizhuo/openInvest/issues/263)) ([9d75684](https://github.com/longsizhuo/openInvest/commit/9d75684fbaf96687f5be302de305e06ab00b4e1e))

## [0.36.0](https://github.com/longsizhuo/openInvest/compare/v0.35.0...v0.36.0) (2026-10-08)


### Features

* **event:** 事件召回支持 as-of-D 截断——回测零前视前置（[#196](https://github.com/longsizhuo/openInvest/issues/196)） ([#255](https://github.com/longsizhuo/openInvest/issues/255)) ([e83b0fb](https://github.com/longsizhuo/openInvest/commit/e83b0fb40c6f5b154f6149f2391397d74f158227))
* **scheduler:** job_watchdog 巡检停摆/卡死/零抓取 + pnl-data 推送失败如实上报（[#232](https://github.com/longsizhuo/openInvest/issues/232)-5） ([#259](https://github.com/longsizhuo/openInvest/issues/259)) ([c73a6c2](https://github.com/longsizhuo/openInvest/commit/c73a6c21c5a6a3149398c18cf022eebc69d1c9cb))


### Bug Fixes

* **data:** get_history_data 按 period 真截断——宏观 MoM 与 Macro 工具 3mo/6mo 实为 ~3 年涨跌 ([#256](https://github.com/longsizhuo/openInvest/issues/256)) ([8e130bc](https://github.com/longsizhuo/openInvest/commit/8e130bca36141d67c5e60810e58fa29be2b4d43c))
* **events:** 触发闸提成共享 service——Hermes 投喂的事件接上委员会触发，两门共享冷却/日上限 ([#261](https://github.com/longsizhuo/openInvest/issues/261)) ([b633cf2](https://github.com/longsizhuo/openInvest/commit/b633cf20f88e3969117013719586fdd6bd5b0eb5))
* **news:** RSS 抓取加整次总时限与地址校验，add_news_source 只收公网源且不阻塞 MCP ([#262](https://github.com/longsizhuo/openInvest/issues/262)) ([566538f](https://github.com/longsizhuo/openInvest/commit/566538fd1973ab3f19e032ff55452f2fa676f7e2))
* **web:** 阻塞 IO 端点改走线程池，补齐去掉隐式串行后暴露的并发写（[#233](https://github.com/longsizhuo/openInvest/issues/233)-3） ([#258](https://github.com/longsizhuo/openInvest/issues/258)) ([069c0d3](https://github.com/longsizhuo/openInvest/commit/069c0d3024e10b21b2c95daefc99640d19aa0612))
* 定时任务星期错位（1-5 实跑周二到周六）+ 定投休市日不记账 + 存量对账脚本 ([#260](https://github.com/longsizhuo/openInvest/issues/260)) ([83b722d](https://github.com/longsizhuo/openInvest/commit/83b722de5967c6dde7bf070d83a2690caad0cc92))
* 账本/持久化残留窗口三处（[#231](https://github.com/longsizhuo/openInvest/issues/231)）——CommSec 去重键、PATCH executed 崩溃窗、OHLCV 被冲 ([#257](https://github.com/longsizhuo/openInvest/issues/257)) ([8312d66](https://github.com/longsizhuo/openInvest/commit/8312d66c39bf35ded2f6d55453829bfba6ea898a))

## [0.35.0](https://github.com/longsizhuo/openInvest/compare/v0.34.1...v0.35.0) (2026-10-07)


### Features

* **web:** 委员会详情 HTML 页 + 前瞻舰队只用当日 bar（收编生产未提交改动） ([#251](https://github.com/longsizhuo/openInvest/issues/251)) ([0c9ac63](https://github.com/longsizhuo/openInvest/commit/0c9ac63a765855dda260f5e889e1d0bae1bbe07b))

## [0.34.1](https://github.com/longsizhuo/openInvest/compare/v0.34.0...v0.34.1) (2026-10-07)


### Bug Fixes

* 修好事件信号管道两处断点（新闻哨兵卡死 21 天 / 港股 ticker 漏召回） ([#250](https://github.com/longsizhuo/openInvest/issues/250)) ([9f9a8b9](https://github.com/longsizhuo/openInvest/commit/9f9a8b992ab9b5ce8058b6a9ad9a42a5a9b94064))

## [0.34.0](https://github.com/longsizhuo/openInvest/compare/v0.33.1...v0.34.0) (2026-07-24)


### Features

* **backtest:** --prospective 前瞻纸面模式——方案二每日舰队入口 ([4a690e8](https://github.com/longsizhuo/openInvest/commit/4a690e86334f46ecf9e91ac65f026f386da9221d))

## [0.33.1](https://github.com/longsizhuo/openInvest/compare/v0.33.0...v0.33.1) (2026-07-23)


### Bug Fixes

* **review:** 污染 cutoff 上调 2025-05-31——实测运行时模型已是 deepseek-v4-flash ([5dbc4e0](https://github.com/longsizhuo/openInvest/commit/5dbc4e03c10c08f6e95d421e5d0ab125bc846548))

## [0.33.0](https://github.com/longsizhuo/openInvest/compare/v0.32.1...v0.33.0) (2026-07-21)


### Features

* **mcp:** user-managed news sources (news_sources / add_news_source / remove_news_source) ([a4b4509](https://github.com/longsizhuo/openInvest/commit/a4b4509ed9057926825912677101c76eafca307c))

## [0.32.1](https://github.com/longsizhuo/openInvest/compare/v0.32.0...v0.32.1) (2026-07-21)


### Bug Fixes

* **cli:** strip mcp subcommand token from argv before dispatching to mcp_server ([0513d27](https://github.com/longsizhuo/openInvest/commit/0513d27928f03c8247fc358fa50b4b63a7493d9e))

## [0.32.0](https://github.com/longsizhuo/openInvest/compare/v0.31.7...v0.32.0) (2026-07-20)


### Features

* add INVEST_ADVISORY_MODE for guest/advisory committee access ([9aa75af](https://github.com/longsizhuo/openInvest/commit/9aa75af91295879528adf13346fb20c246887431))
* INVEST_ADVISORY_MODE — 顾问模式群聊部署 ([05b8fec](https://github.com/longsizhuo/openInvest/commit/05b8fec010e40a5becd68d9268d62a53c1eb5c22))


### Bug Fixes

* **mcp:** close advisory-mode isolation gaps, tighten allowed tools ([82ac796](https://github.com/longsizhuo/openInvest/commit/82ac796af074382f30a3a321312f6db8cbc1a224))
* **mcp:** restore params and docstrings broken by advisory-mode guard ([22193c7](https://github.com/longsizhuo/openInvest/commit/22193c7eb6a3d6c8daab3db95897f4167d8de547))

## [0.31.7](https://github.com/longsizhuo/openInvest/compare/v0.31.6...v0.31.7) (2026-07-18)


### Bug Fixes

* **cr:** 依次修复 CR issue 第二批——8 处（[#231](https://github.com/longsizhuo/openInvest/issues/231)-[#234](https://github.com/longsizhuo/openInvest/issues/234) 中数据实锤与小 diff 项） ([0f42a68](https://github.com/longsizhuo/openInvest/commit/0f42a68dffb49975189460a787adfc146978009d))

## [0.31.6](https://github.com/longsizhuo/openInvest/compare/v0.31.5...v0.31.6) (2026-07-17)


### Bug Fixes

* **committee:** Sanity5 force-HOLD 漏归零 alloc + provider 硬编码 + insight slug 漂移 ([8629ede](https://github.com/longsizhuo/openInvest/commit/8629ede762be0c45d7f1788239e31fda94a17dc0))
* **infra:** sentinel_schedule env 强转 + insights UTC 存储 + Docker 泄漏账本 ([c2a74ff](https://github.com/longsizhuo/openInvest/commit/c2a74ff3a62953f7d9685d294aa4b06ed0a056d3))
* **ledger:** 堵住 PATCH 交易状态的双记账窗口（ADR-016 红线，CR 双 agent 命中） ([33a1595](https://github.com/longsizhuo/openInvest/commit/33a1595e2937ed77e25327e4eb4aa317257121c9))
* **valuation:** 0.0 价污染 total + what_if 缺 symbol 静默 + 2Y 窗高估 + pnl 标签 ([444423f](https://github.com/longsizhuo/openInvest/commit/444423fa32aa4c6544678dec8fd000806cf1d5ef))

## [0.31.5](https://github.com/longsizhuo/openInvest/compare/v0.31.4...v0.31.5) (2026-07-17)


### Bug Fixes

* **plugin:** logo 换回真实猫头鹰品牌图 + 发布脚本补 ClawHub 分类 ([0beba28](https://github.com/longsizhuo/openInvest/commit/0beba28fc1cba7d625547cc5789543012ee9da16))

## [0.31.4](https://github.com/longsizhuo/openInvest/compare/v0.31.3...v0.31.4) (2026-07-17)


### Bug Fixes

* **mcp:** 全部工具参数补 schema 级 description + 数值边界约束 ([a5acbf6](https://github.com/longsizhuo/openInvest/commit/a5acbf6843db188323e52771eb1377a48ff5e97e))

## [0.31.3](https://github.com/longsizhuo/openInvest/compare/v0.31.2...v0.31.3) (2026-07-17)


### Bug Fixes

* **mcp:** 18 个工具 description 全量英文化重写——用途/时机/Args/Returns 齐备 ([dcf2699](https://github.com/longsizhuo/openInvest/commit/dcf2699799ff39393a5528b0eaeafaf9edcf0fe0))

## [0.31.2](https://github.com/longsizhuo/openInvest/compare/v0.31.1...v0.31.2) (2026-07-17)


### Docs

* **glama:** README（en/zh）加 Glama 评分徽章 + 补 glama.json maintainer 声明 ([1b4fa83](https://github.com/longsizhuo/openInvest/commit/1b4fa83e7292740b7b8a916bb1ea7ed15a5a3a9a))

## [0.31.1](https://github.com/longsizhuo/openInvest/compare/v0.31.0...v0.31.1) (2026-07-17)


### Docs

* **readme:** add Research & Falsification section, slim config, merge philosophy ([dd03af8](https://github.com/longsizhuo/openInvest/commit/dd03af8ff238f942f8254ad0e5483302e8bde54c))
* **readme:** add Research & Falsification section, slim config, merge philosophy ([c41aec6](https://github.com/longsizhuo/openInvest/commit/c41aec6938d6fe454ed566ca6021b486f5ee537f))

## [0.31.0](https://github.com/longsizhuo/openInvest/compare/v0.30.5...v0.31.0) (2026-07-16)


### Features

* **invest-setup:** SKILL.md 与 README 英文化 + 修存量 YAML 解析错误 ([6e1badd](https://github.com/longsizhuo/openInvest/commit/6e1badd014a40c170b5448a72d566ae0af43edce))
* **skill:** SKILL.md 与全部 references 英文化——正文英文 + 双语触发短语 ([83b6e59](https://github.com/longsizhuo/openInvest/commit/83b6e59a4cca8ecdb65214c4381b04faa336f87f))

## [0.30.5](https://github.com/longsizhuo/openInvest/compare/v0.30.4...v0.30.5) (2026-07-16)


### Docs

* **agents:** OpenClaw 安装改一键 clawhub 命令 + 澄清两个 OpenClaw ([449c0df](https://github.com/longsizhuo/openInvest/commit/449c0dff26c516cb41907c3d2f30ab1039b77b17))

## [0.30.4](https://github.com/longsizhuo/openInvest/compare/v0.30.3...v0.30.4) (2026-07-15)


### Bug Fixes

* **event-watch:** 宏观关键词轮换，别只靠单条 Fed 兜底查询 ([41e2565](https://github.com/longsizhuo/openInvest/commit/41e25655a91dc1cd2c9388f4122eb45650fafd57))

## [0.30.3](https://github.com/longsizhuo/openInvest/compare/v0.30.2...v0.30.3) (2026-07-15)


### Docs

* **research:** 固化 issue [#210](https://github.com/longsizhuo/openInvest/issues/210) 事件研究脚本进 experiments/ ([50aac1d](https://github.com/longsizhuo/openInvest/commit/50aac1de3d240bf439af078fdd2a61be91f5c585))

## [0.30.2](https://github.com/longsizhuo/openInvest/compare/v0.30.1...v0.30.2) (2026-07-15)


### Bug Fixes

* **sentiment:** opportunity stance 别再暗示方向性利好 ([4040f71](https://github.com/longsizhuo/openInvest/commit/4040f719615ccf1915f937884ef9fcb8da4d4ebe))

## [0.30.1](https://github.com/longsizhuo/openInvest/compare/v0.30.0...v0.30.1) (2026-07-15)


### Bug Fixes

* **pnl:** outperform feed 静默失效——get_all_series 补 start_date + series.key ([f20e3e6](https://github.com/longsizhuo/openInvest/commit/f20e3e61a41848a6be757e9c94078dabedbd8072)), closes [#197](https://github.com/longsizhuo/openInvest/issues/197)

## [0.30.0](https://github.com/longsizhuo/openInvest/compare/v0.29.0...v0.30.0) (2026-07-15)


### Features

* **news:** searxng 元搜索接入 event_watch 新闻源 ([1089fe9](https://github.com/longsizhuo/openInvest/commit/1089fe90883cbc32a4594fe7a1405619b01e480f))
* **news:** searxng 元搜索接入 event_watch 新闻源（第 5 源） ([fab57ec](https://github.com/longsizhuo/openInvest/commit/fab57ecee011e18d1173b3d09d5987a99e8af702))
* **skill:** 新闻投喂补「情报哨兵」定时主动喂料指引 ([6123b9e](https://github.com/longsizhuo/openInvest/commit/6123b9e15101df3b44a86f01eaf8c6b41b070474))


### Docs

* **news:** searxng 模块补定位说明——与特定 agent 无关、本身即引擎抽象层 ([cb4eb04](https://github.com/longsizhuo/openInvest/commit/cb4eb047179056df63e4b870b009dd0f8def5ed5))
* **wiki:** 21 章情报哨兵——三层情报架构与 agent 定时喂料标准配方 ([ae5b527](https://github.com/longsizhuo/openInvest/commit/ae5b5274ddfe493e6f97e63cf2dfeb2fd9a943fe))
* 情报哨兵产品化——SKILL.md 指引 + wiki 21 章 ([97989d8](https://github.com/longsizhuo/openInvest/commit/97989d813cd205f2558766e35a1d596f11790b83))

## [0.29.0](https://github.com/longsizhuo/openInvest/compare/v0.28.1...v0.29.0) (2026-07-14)


### Features

* **daily-report:** chat cron 渲染优化——去 HTML div 包裹 + 置顶速览 ([ffbc6f1](https://github.com/longsizhuo/openInvest/commit/ffbc6f1b8447110ccc4a86079a69be938a5b206f))
* **services:** 事件/verdict 报警实时推送 Discord DM ([a2851e4](https://github.com/longsizhuo/openInvest/commit/a2851e4bc1db036529a32a50991afeed89f20c66))
* **services:** 事件/verdict 报警实时推送 Discord DM（经 ChatBot 转发） ([d0b558b](https://github.com/longsizhuo/openInvest/commit/d0b558b05b100f938c0a0e4df3d75fe32bf02ccb))


### Bug Fixes

* **committee:** save_committee 落盘 Provider 标注可配置，不再硬编码 claude ([2138d2f](https://github.com/longsizhuo/openInvest/commit/2138d2f41f1428502b01c37484c6223b2d7928bd))
* **committee:** SDKAgent 缺 LLM key 时抛清晰可操作错误，不再裸抛 OpenAIError ([c387f51](https://github.com/longsizhuo/openInvest/commit/c387f5117ecc4f2111a75166be5aa14d70a74a53))
* **daily-report:** 第二意见 CLI 从 gemini 迁移到 agy（原环境已切换命令） ([012e2c9](https://github.com/longsizhuo/openInvest/commit/012e2c912f16b81d92113bbd66b464049d23b76f))


### Docs

* **skill:** Hermes Coordinator 协议 + 路由表改按交互/无人值守分轴 ([27d06ee](https://github.com/longsizhuo/openInvest/commit/27d06ee63b23e645210339a905b0fde6475f6dbb))
* wiki 同步——Coordinator 路由改按交互/无人值守分轴，cron 教程改 provider-agnostic key ([a7748c7](https://github.com/longsizhuo/openInvest/commit/a7748c7e84a001a5857786b08d6fd84d87cbbb8c))

## [0.28.1](https://github.com/longsizhuo/openInvest/compare/v0.28.0...v0.28.1) (2026-07-12)


### Docs

* **wiki:** schema_source 锚点跟随 calc 搬迁——OKF frontmatter lint 修红 ([2b55367](https://github.com/longsizhuo/openInvest/commit/2b55367761f3fda39599c71102fa7fbf43d46c6a))

## [0.28.0](https://github.com/longsizhuo/openInvest/compare/v0.27.0...v0.28.0) (2026-07-12)


### Features

* **events:** 事件账本 ingested_by 溯源字段——坏 verdict 可反查坏输入是谁喂的 ([71b31cb](https://github.com/longsizhuo/openInvest/commit/71b31cb126e8e010445b55e57f05c71c556b803d))


### Refactor

* **calc:** core/benchmarks 纯核 → calc/series（BenchmarkSeries/to_pct_series/_generate_constant_apr） ([c21bf66](https://github.com/longsizhuo/openInvest/commit/c21bf66c6c5effa583e5ee70018f3e024c0ba2e5))
* **calc:** core/regime_probability 纯核 → calc/regime_probability ([d1602d9](https://github.com/longsizhuo/openInvest/commit/d1602d9064a7bf2581a852527fd05d394adf0ae5))
* **calc:** sentiment/gold 纯核 → calc/sentiment + calc/gold ([383218e](https://github.com/longsizhuo/openInvest/commit/383218e1e8c0af16349aafcc91796d04e9b382e1))
* **calc:** utils/exchange_fee 拆 calc/transaction_costs + calc/timeframe_analysis ([20eed24](https://github.com/longsizhuo/openInvest/commit/20eed24f58467206cc0c31338837f0b07a686b04))
* **calc:** 新建 openinvest.calc 计算层——regime/market_metrics/strategy_metrics/backtest_reward/symbols 五整模块搬迁 ([3e11882](https://github.com/longsizhuo/openInvest/commit/3e118824482310ae96f4f6eed768fec5d885261f))
* **core:** debate_calc + intervention_rules + event_format + decision_calc 拆分；daily_report_builder 删死 import ([e465783](https://github.com/longsizhuo/openInvest/commit/e4657834ec62198a14b2ca2b49222fa247251b35))
* **jobs:** pnl_snapshot 渲染纯核 → jobs/pnl_render ([f8e5561](https://github.com/longsizhuo/openInvest/commit/f8e5561381772d3cbf69af0d963705b1f29b2118))
* **jobs:** verdict/path review 统计纯核 → jobs/review_calc；dreaming 聚合纯核 → jobs/dreaming_calc ([f1da2fd](https://github.com/longsizhuo/openInvest/commit/f1da2fdfae8345b0c8dfadb46e35a91da6662b64))


### Docs

* **adr:** ADR-026 决策核心三层纯度契约 + wiki/CLAUDE.md 同步 ([028d64e](https://github.com/longsizhuo/openInvest/commit/028d64e655f566af5262f6391223752ededc0fb0))

## [0.27.0](https://github.com/longsizhuo/openInvest/compare/v0.26.2...v0.27.0) (2026-07-12)


### Features

* **cli:** daily_report 子命令——邮件同款日报走 stdout，宿主 agent cron 原样投递 ([cd75be6](https://github.com/longsizhuo/openInvest/commit/cd75be6220fad5905430d9a82018d87f545bf66f))


### Docs

* **skill:** daily_report 子命令指引——日报格式后端统一，cron 投递归宿主 agent ([7f78c68](https://github.com/longsizhuo/openInvest/commit/7f78c684bec7d88a9cf4f7ba1fdf0db2968ee072))
* 日报 cron 教程改 --no-agent 脚本方案（prompt 归零）+ AGENTS.md 固化 Hermes 测试路径 ([ae1e4b3](https://github.com/longsizhuo/openInvest/commit/ae1e4b32f537c5b43a2706b87653da212b8966d4))

## [0.26.2](https://github.com/longsizhuo/openInvest/compare/v0.26.1...v0.26.2) (2026-07-12)


### Docs

* 宿主 agent 侧日报 cron 教程（Hermes 示例 + 推荐 prompt）；PYPI/jobs README 同步 agent 口径 ([244093a](https://github.com/longsizhuo/openInvest/commit/244093a314c0059e1e8d44a4060e02a74d0ad736))

## [0.26.1](https://github.com/longsizhuo/openInvest/compare/v0.26.0...v0.26.1) (2026-07-12)


### Docs

* **skill:** Direct 路径 agent 示例补 Hermes / OpenClaw，与市场用户构成对齐 ([077c266](https://github.com/longsizhuo/openInvest/commit/077c26624d6e1f2472ac57bc1597d19baf3338b6))
* 文案去 Claude 中心化——README/wiki 四 agent 并列 + OpenClaw 改 MCP 声明式接入 ([6c7cbef](https://github.com/longsizhuo/openInvest/commit/6c7cbefe91c4f764ef7702ac707ce0499c16cf0c))

## [0.26.0](https://github.com/longsizhuo/openInvest/compare/v0.25.0...v0.26.0) (2026-07-12)


### Features

* **mcp:** streamable-HTTP transport（--http）——remote MCP，REST 退役路线 A ([f0ef9e7](https://github.com/longsizhuo/openInvest/commit/f0ef9e7f679e6a5d451e59d90f79c70a8cd3d407))


### Docs

* **deploy:** remote MCP 部署链路（invest-mcp.service + Caddy /mcp + spoke 注册） ([a1f7541](https://github.com/longsizhuo/openInvest/commit/a1f7541071969318d626fd1dd51b5f2111723d76))
* **mcp:** remote MCP 标注 BETA——作者未在真实多设备环境实测 ([e6cc184](https://github.com/longsizhuo/openInvest/commit/e6cc1844d2bb0a2b36a8a7ca125d871afbb912d9))
* **skill:** remote MCP spoke 直连指引 ([a8c36a3](https://github.com/longsizhuo/openInvest/commit/a8c36a36d9f4c2581b3f32ec0c4955badf4f4eb0))
* **skill:** remote MCP 指引同步 BETA 标注 ([67d584c](https://github.com/longsizhuo/openInvest/commit/67d584c8a49b06f9132b54f50e38aba311df4cea))

## [0.25.0](https://github.com/longsizhuo/openInvest/compare/v0.24.5...v0.25.0) (2026-07-11)


### Features

* **strategy:** strategy 写操作补齐 CLI + MCP——agent 读写对等 ([eb1bdf6](https://github.com/longsizhuo/openInvest/commit/eb1bdf635d487f5bc964fb8085794d66dc18a646))


### Docs

* **hermes:** 注册器提示的 MCP 工具数漏改 15→18 ([6ba36f8](https://github.com/longsizhuo/openInvest/commit/6ba36f82a1f5932c0330c383942c1f0970ad39e8))
* **skill:** strategy 写工具注册进 agent 指引 ([5c0d9e4](https://github.com/longsizhuo/openInvest/commit/5c0d9e4c8850667cde3962763647570a6e7224a6))

## [0.24.5](https://github.com/longsizhuo/openInvest/compare/v0.24.4...v0.24.5) (2026-07-10)


### Bug Fixes

* **p2:** issue [#179](https://github.com/longsizhuo/openInvest/issues/179) P2 批量清理——安全小修 + 文档对齐 + CI 防线补齐 ([6dc76cd](https://github.com/longsizhuo/openInvest/commit/6dc76cd15a34e4c28b53d26953b3b8a2fe8050d6))


### Refactor

* **core:** safe_symbol 收敛到中立层 utils.symbols 单一可信源 ([4ffee50](https://github.com/longsizhuo/openInvest/commit/4ffee50d1a65d9c7fb1b027e0507d3b90a167291))


### Docs

* **mcp:** MCP 工具数 14→15 全仓对齐 + 枚举补 ingest_event ([0d7fdcd](https://github.com/longsizhuo/openInvest/commit/0d7fdcd837f5b332e46dcbd6eba0ba2215fe69a5))

## [0.24.4](https://github.com/longsizhuo/openInvest/compare/v0.24.3...v0.24.4) (2026-07-10)


### Bug Fixes

* **data:** 行情增量缓存加复权拼接哨兵 ([67f46a6](https://github.com/longsizhuo/openInvest/commit/67f46a635608585388a53cd3ab9f736992e66edb))
* **research:** backtest_eval 组合对比两处偏置 ([15f1043](https://github.com/longsizhuo/openInvest/commit/15f1043b637a6e61cb19cc42083bb078c5cb3d2b))


### Docs

* **regime:** 买回点/概率提示统一标注'期末'口径 ([4946cb4](https://github.com/longsizhuo/openInvest/commit/4946cb44c60ca693688098dc6970c90d404d355c))

## [0.24.3](https://github.com/longsizhuo/openInvest/compare/v0.24.2...v0.24.3) (2026-07-10)


### Bug Fixes

* **review:** verdict_review 决议锚点过去侧护栏 + flat band 改 as-of ATR ([5f7e2f7](https://github.com/longsizhuo/openInvest/commit/5f7e2f72fe18e862c60ca9fd0c81cc01312a043c))

## [0.24.2](https://github.com/longsizhuo/openInvest/compare/v0.24.1...v0.24.2) (2026-07-10)


### Bug Fixes

* **accuracy:** 公开命中率固定单一 horizon + 同样本市场基率 ([dc2bfcf](https://github.com/longsizhuo/openInvest/commit/dc2bfcf9148435b510d7821e4c13cfbd04cfdbfa))
* **backtest:** PaperTradeSimulator 黄金腿补 USDCNY 汇率 ([d1975a4](https://github.com/longsizhuo/openInvest/commit/d1975a4e997c915811993d02994f6f17e4ca0e4c))
* **pnl:** 公开 PnL 图口径脚注 + 图例去持仓 symbol ([b20abe7](https://github.com/longsizhuo/openInvest/commit/b20abe77ebd468a61d55b34c7fb23993e83c73de))

## [0.24.1](https://github.com/longsizhuo/openInvest/compare/v0.24.0...v0.24.1) (2026-07-10)


### Bug Fixes

* **deploy:** 修复 src-layout 迁移后整体失效的 Docker 部署面 ([1f8d833](https://github.com/longsizhuo/openInvest/commit/1f8d833544269d3cfbd54a49d6fc43be9b304cf8))
* **privacy:** 红线[#2](https://github.com/longsizhuo/openInvest/issues/2) 补漏——小样本桶 hit 一并抑制 + 堵减法逆算通道 ([4907692](https://github.com/longsizhuo/openInvest/commit/4907692c8980be60521e8f13ab2bfc9591f0b4e9))


### Docs

* **wiki:** 12-verification 加 ADR-022 污染桶标注 + 修反向免责声明 ([b36d243](https://github.com/longsizhuo/openInvest/commit/b36d243653b5788b093c9bc3c3c16b6d1f694f50))

## [0.24.0](https://github.com/longsizhuo/openInvest/compare/v0.23.0...v0.24.0) (2026-07-09)


### ⚠ BREAKING CHANGES

* **committee:** 移除 web API 端点 PUT /api/user/wealth_context 和 WealthContextRequest 模型；GET /api/user 不再返回 wealth_context / exchange_buffer_cny / last_payday 字段；UserData schema 去掉这些字段 （extra="allow" 下旧 user.md 里的残留字段不报错，但不再被任何代码消费）； 删除 payday_check job（自动月度入账，改手动 /deposit）。

### Bug Fixes

* **committee:** 修 full_validation.py 残留 wealth_view_override 调用 ([2f3e7ef](https://github.com/longsizhuo/openInvest/commit/2f3e7eff9ab49d6b2982f2649cab9d6d30e2d319))


### Refactor

* **committee:** 删除 WealthContextOfficer 角色 + user.md 死字段 ([a425e9d](https://github.com/longsizhuo/openInvest/commit/a425e9deafc02d1fcdbacd7b2c3798ab0c68fd76))

## [0.23.0](https://github.com/longsizhuo/openInvest/compare/v0.22.1...v0.23.0) (2026-07-08)


### Features

* **committee:** localize committee outputs ([723be05](https://github.com/longsizhuo/openInvest/commit/723be05f4b579b4a6a79a3e352598a639ab5297e))
* **config:** add invest language setting ([18b094e](https://github.com/longsizhuo/openInvest/commit/18b094e7d03db5803a691ccaa9905122271aefec))
* **skill:** 新增 invest-backup skill，备份/恢复不入 git 的关键数据 ([6c06dbc](https://github.com/longsizhuo/openInvest/commit/6c06dbc54a41c8c468a862ed82b8df74afa1439a))


### Bug Fixes

* **committee:** 补上语言覆盖面里剩余的早退分支 + zh-CN 配置一致性 ([5659588](https://github.com/longsizhuo/openInvest/commit/56595887c89427147544ef6937a9266e9175c0cc))
* **committee:** 补全委员会语言覆盖面，修正 rebuttal 字数约束误删 ([f1af463](https://github.com/longsizhuo/openInvest/commit/f1af463f0b00f82b660e7d167ad901d4e2d2ceb3))
* **migrate:** 给 migrate_profile.py 补 safety guard，防止误跑清空真实数据 ([588df10](https://github.com/longsizhuo/openInvest/commit/588df1059800b3b73a1d9e6279940948797376b1))
* **skill:** dev-mode 分支保留真实退出码，不再吞掉非零状态 ([4052078](https://github.com/longsizhuo/openInvest/commit/4052078d0b07f8be8d4a25ec43e9a1b4dbc2405b))
* **skill:** 修正 plugin/ 重排后 REPO_ROOT 相对路径少跳一层 ([48b9b20](https://github.com/longsizhuo/openInvest/commit/48b9b2077453dd0e2be1caecf6a60927eb582c17))


### Docs

* add issue 132 i18n implementation note ([de68f87](https://github.com/longsizhuo/openInvest/commit/de68f87d230e652310e4f6c5baf7c916d2cca5eb))

## [0.22.1](https://github.com/longsizhuo/openInvest/compare/v0.22.0...v0.22.1) (2026-07-07)


### Docs

* **agents:** wiki 20 补 OpenClaw 接入（workspace skills 拷贝；plugins install 是 stub 勿用） ([05581e7](https://github.com/longsizhuo/openInvest/commit/05581e7264725304037e73cc8dc7fa5c780cb4ac))

## [0.22.0](https://github.com/longsizhuo/openInvest/compare/v0.21.2...v0.22.0) (2026-07-06)


### Features

* **hermes:** 仓库根 plugin manifest——hermes plugins install longsizhuo/openInvest 一键装 skills ([957952c](https://github.com/longsizhuo/openInvest/commit/957952c094fe237f4071bd5cd1be6d29d4349a22))

## [0.21.2](https://github.com/longsizhuo/openInvest/compare/v0.21.1...v0.21.2) (2026-07-06)


### Docs

* **skill:** SKILL.md 补 Hermes 原生元数据（platforms + metadata.hermes.tags）——增量字段，Claude/Codex 忽略 ([fa69fd7](https://github.com/longsizhuo/openInvest/commit/fa69fd79db744a6fdbf68fb42bd174098c06275a))

## [0.21.1](https://github.com/longsizhuo/openInvest/compare/v0.21.0...v0.21.1) (2026-07-06)


### Docs

* **agents:** Hermes 接入指南（config.yaml MCP + agentskills 拷入）+ 行情 skill 联动投喂；uv.lock 版本号同步 ([999214b](https://github.com/longsizhuo/openInvest/commit/999214bf6fde44fa03a030efead4387317975c72))

## [0.21.0](https://github.com/longsizhuo/openInvest/compare/v0.20.0...v0.21.0) (2026-07-06)


### Features

* **events:** ingest_event agent 投喂 + RSS 泛头条预过滤（[#153](https://github.com/longsizhuo/openInvest/issues/153) 方案①②） ([c4c9c34](https://github.com/longsizhuo/openInvest/commit/c4c9c34229126e7c43829b53186370e766c60888))
* **events:** ingest_event agent 投喂 + RSS 预过滤（[#153](https://github.com/longsizhuo/openInvest/issues/153) ①②） ([2740707](https://github.com/longsizhuo/openInvest/commit/2740707b1058824a53b81b8281d24d7c1446b79d))
* **events:** 中文快讯 wire（akshare 东财+新浪7×24）——A 股 symbol 自动激活（[#153](https://github.com/longsizhuo/openInvest/issues/153)） ([f7857f3](https://github.com/longsizhuo/openInvest/commit/f7857f3fb73b17c67026b5d4540175f99933c9f0))
* **events:** 中文快讯 wire（akshare）——A 股 symbol 自动激活（[#153](https://github.com/longsizhuo/openInvest/issues/153) ③） ([40831fe](https://github.com/longsizhuo/openInvest/commit/40831fee9a0957d1293eb7e6f3c399b599ccdbfb))

## [0.20.0](https://github.com/longsizhuo/openInvest/compare/v0.19.1...v0.20.0) (2026-07-05)


### ⚠ BREAKING CHANGES

* **plugin:** skill 源文件 git 路径变更 skills/* → plugin/skills/*（根 skills/ 符号链接保持磁盘兼容）

### Features

* **plugin:** Codex plugin cache 瘦身 44MB→156KB——真身入 plugin/，marketplace source 指回 ./plugin ([c3ad092](https://github.com/longsizhuo/openInvest/commit/c3ad0929960309afc90b0d822d8a0ad9d55c6ed4))

## [0.19.1](https://github.com/longsizhuo/openInvest/compare/v0.19.0...v0.19.1) (2026-07-05)


### Bug Fixes

* **db:** WAL 膨胀治理——启动 checkpoint(TRUNCATE) + 读路径 rollback + 回填收尾截断 ([5e900e0](https://github.com/longsizhuo/openInvest/commit/5e900e03f9f3f5057f3e558e460ad5bd10339464)), closes [#104](https://github.com/longsizhuo/openInvest/issues/104)

## [0.19.0](https://github.com/longsizhuo/openInvest/compare/v0.18.1...v0.19.0) (2026-07-05)


### ⚠ BREAKING CHANGES

* **security:** 设置 INVEST_API_TOKEN 后 loopback 请求也需要 Bearer token

### Bug Fixes

* **security:** INVEST_API_TOKEN 全域强制——删 loopback 豁免（[#106](https://github.com/longsizhuo/openInvest/issues/106)） ([76d4d8e](https://github.com/longsizhuo/openInvest/commit/76d4d8e376a5c6d99fd9d5dd8fdad5cea9919c75))

## [0.18.1](https://github.com/longsizhuo/openInvest/compare/v0.18.0...v0.18.1) (2026-07-05)


### Bug Fixes

* **mcp:** server.json description 压到 registry 100 字符上限内 ([d323020](https://github.com/longsizhuo/openInvest/commit/d323020e04a1ba20633a9c71d7bfb710ab126469))

## [0.18.0](https://github.com/longsizhuo/openInvest/compare/v0.17.1...v0.18.0) (2026-07-05)


### Features

* **mcp:** openinvest mcp 子命令 + 官方 MCP Registry 自动发布（issue [#133](https://github.com/longsizhuo/openInvest/issues/133) P0） ([256573e](https://github.com/longsizhuo/openInvest/commit/256573e1125244cba4225e868264144b54029bca))

## [0.17.1](https://github.com/longsizhuo/openInvest/compare/v0.17.0...v0.17.1) (2026-07-05)


### Docs

* 全量文档对齐 2026-07-05 现实——GUI/NapCat 退役、PyPI+uvx 分发、Web API deprecated ([f828195](https://github.com/longsizhuo/openInvest/commit/f8281951fd270d844c0986e28a34995b758b1ce3))

## [0.17.0](https://github.com/longsizhuo/openInvest/compare/v0.16.0...v0.17.0) (2026-07-05)


### ⚠ BREAKING CHANGES

* **gui:** run.sh gui 子命令移除；web_api 不再挂载 GUI 静态文件

### Bug Fixes

* **build:** 回滚 [#143](https://github.com/longsizhuo/openInvest/issues/143) 误捎带的 uv.lock 全量重解析 ([2cd2e3e](https://github.com/longsizhuo/openInvest/commit/2cd2e3e08311519f36decbec812bafb5c3e47d26))
* **build:** 回滚误重解析的 uv.lock——元数据 commit 不该捎带依赖全量升级 ([ed53a0f](https://github.com/longsizhuo/openInvest/commit/ed53a0f2cbecbcda201730d9d8f071949b69c78e))


### Refactor

* **gui:** GUI 壳层退役——后端不再 serve 静态文件，Web API 标记 deprecated ([390c87d](https://github.com/longsizhuo/openInvest/commit/390c87d6c43775d03abe3dfd42df10bf74cc1679))

## [0.16.0](https://github.com/longsizhuo/openInvest/compare/v0.15.0...v0.16.0) (2026-07-05)


### ⚠ BREAKING CHANGES

* **dist:** run.sh 不再 clone/更新后端仓库，后端版本由 PyPI 管理
* **pkg:** Python 包名 core/db/utils/... → openinvest.*；直接 import 老包名的外部脚本需改 openinvest.<pkg> 或走根目录 shim

### Features

* add anonymous installation telemetry and wiki documentation ([#130](https://github.com/longsizhuo/openInvest/issues/130)) ([0a79e71](https://github.com/longsizhuo/openInvest/commit/0a79e718fefcdfae338fdbea3c056dcdff83de71))
* **decisions:** decision accounting 闭环——决议↔执行↔结果读时 join (issue [#133](https://github.com/longsizhuo/openInvest/issues/133) Decision 9) ([8860e2f](https://github.com/longsizhuo/openInvest/commit/8860e2fbe020e2dce8c196f1bd05b6da22b4518d))
* **dist:** run.sh 收敛为 uvx 薄转发——退役 clone/uv sync/自愈 180 行 bash ([c64ba2a](https://github.com/longsizhuo/openInvest/commit/c64ba2ab5280ff9a297859d9cef38924463e8d77))
* **event-watch:** 扫描窗口修正为北京 8:00-次日2:30 并进 config 白名单 ([#128](https://github.com/longsizhuo/openInvest/issues/128)) ([54ad4e0](https://github.com/longsizhuo/openInvest/commit/54ad4e0e38c7afe23b8b40be32266cf0d1ef59fe))
* **mcp:** 14 工具全量打 tool annotations——status 和 sell 不再同级 ([6d8b334](https://github.com/longsizhuo/openInvest/commit/6d8b3345264b7fd1e8869f025f3dd32b1fb6b00f))
* **mcp:** MCP 工具危险等级标注（readOnly/destructive/idempotent hints） ([d3d82a3](https://github.com/longsizhuo/openInvest/commit/d3d82a34fdba0c90a041ae40ae3723ee32f510b0))
* **mcp:** stdio MCP adapter——14 工具复用 service 层 (issue [#133](https://github.com/longsizhuo/openInvest/issues/133) Phase 3) ([13e48d5](https://github.com/longsizhuo/openInvest/commit/13e48d55b80fa7fc689e07aec9aa1decb80391a2))
* **plugin:** Codex plugin.json 声明 mcpServers——装 plugin 即自动注册 MCP（与 Claude 对齐） ([fe54e28](https://github.com/longsizhuo/openInvest/commit/fe54e28209552eef5ce83e627450ce269d3ae0bf))
* **plugin:** 捆绑 MCP server——装 plugin 即得 14 工具零配置 (issue [#133](https://github.com/longsizhuo/openInvest/issues/133) Phase 4) ([d046d7c](https://github.com/longsizhuo/openInvest/commit/d046d7c6a00fa12c0bdfb05f388335dfb0289e0e))
* **sentinel:** 价格异动哨兵——垂直线先报警后触发委员会 (ADR-025) ([#129](https://github.com/longsizhuo/openInvest/issues/129)) ([b9ef160](https://github.com/longsizhuo/openInvest/commit/b9ef160e9f50ca1531579ec13004bf37413c2df1))
* **skill:** run.sh 加 mcp 子命令——plugin .mcp.json 的 stdio 启动入口 ([e0b27c9](https://github.com/longsizhuo/openInvest/commit/e0b27c9847ad1ae0fa30ab27f039e5028ac751fe))
* **verdict:** 现金机会成本规则改 opt-in,默认 OFF (ADR-024) ([5320926](https://github.com/longsizhuo/openInvest/commit/532092615a33bc263e9040e32c56f9f928edd42b))
* **verdict:** 现金机会成本规则改 opt-in,默认 OFF(ADR-024) ([8ea8a73](https://github.com/longsizhuo/openInvest/commit/8ea8a731087ee16827e92a1c0458fea1caaa5edc))


### Bug Fixes

* add missing __init__.py files for capabilities/ packages ([4af6d03](https://github.com/longsizhuo/openInvest/commit/4af6d03b2c56ff880adefde0391df6cdd2a3f259))
* **decisions:** 修复 code review 全部 10 项发现 ([81822d5](https://github.com/longsizhuo/openInvest/commit/81822d52cec924cb1476b07089795a497daf5300))
* **dist:** code review [#139](https://github.com/longsizhuo/openInvest/issues/139) 全部 10 项发现——uvx 纯数据目录形态的 onboarding/.env/提示链 ([41b6054](https://github.com/longsizhuo/openInvest/commit/41b6054eb16bf06ea1e29a56c13ec4040a0c39ab))
* **pkg:** __version__ 从包元数据读——不再与 release-please 管的 pyproject 双源 ([441555e](https://github.com/longsizhuo/openInvest/commit/441555e81081970a4881c2c37821bf8b2f23695c))
* **pkg:** 重排收尾——补 __init__.py / yml entry 路径 / JOBS_DIR 包内解析 / CI smoke+lint 更新 ([d3f05fd](https://github.com/longsizhuo/openInvest/commit/d3f05fd41972f7d1ab5e821e4eb5bad6147d2214))
* **plugin:** Codex 安装 skills 为空——marketplace source 改指仓库根 ([28e61d2](https://github.com/longsizhuo/openInvest/commit/28e61d26b001446337e28b327827b5f35e0bede7))
* remove eager import cascade in committee __init__.py + stale doc paths ([b8e84ab](https://github.com/longsizhuo/openInvest/commit/b8e84ab1a147c94ad7297bd9181c405c29938892))
* 修复优先级最高的三个真 bug([#105](https://github.com/longsizhuo/openInvest/issues/105) 假死 / [#108](https://github.com/longsizhuo/openInvest/issues/108) 现金穿透 / [#109](https://github.com/longsizhuo/openInvest/issues/109) 并发重复入账) ([#127](https://github.com/longsizhuo/openInvest/issues/127)) ([6ec98a9](https://github.com/longsizhuo/openInvest/commit/6ec98a9c2d75a523c67df478645b1380310b9b00))


### Refactor

* agents/skills/ → capabilities/committee/&lt;role&gt;/ (co-located .py + .md) ([838a834](https://github.com/longsizhuo/openInvest/commit/838a8347fdb0f2ab472b546d265ac331aa0ccd5f))
* agents/skills/ → capabilities/committee/&lt;role&gt;/ (co-located .py + .md) ([#135](https://github.com/longsizhuo/openInvest/issues/135)) ([a4b6465](https://github.com/longsizhuo/openInvest/commit/a4b6465b593718af3f78f093ec829edc07e6303d))
* **pkg:** src/openinvest 布局——8 顶层包收进命名空间，PyPI 可发布 ([052aff7](https://github.com/longsizhuo/openInvest/commit/052aff71565735d766f229d9eb61e37d4c66306a))
* **skill:** SKILL.md 收缩为 workflow——工具表移交 references/tools.md (issue [#133](https://github.com/longsizhuo/openInvest/issues/133) Decision 6) ([23eb04c](https://github.com/longsizhuo/openInvest/commit/23eb04c05eb94740e31f7c9bb0ed7eae3eae5c38))


### Docs

* address Copilot code review comments on README and README_zh ([21185db](https://github.com/longsizhuo/openInvest/commit/21185db260abc5e10771b97b7a2d58b0a822dfa4))
* **okf:** frontmatter schema_source 路径跟随 src/ 搬迁（41 处 dangling 修复） ([72c8273](https://github.com/longsizhuo/openInvest/commit/72c8273249f36a67c4a523cd1d52be0892af18a0))
* **pkg:** CLAUDE.md 关键文件速查换 src/ 布局 + INVEST_ROOT 纪律；dist/ 入 gitignore ([5235250](https://github.com/longsizhuo/openInvest/commit/523525049d359cf0905bee9fe8b0e0f18d7d8c68))
* **plugin:** Codex 安装命令改为实测通过的两步式 + codex mcp add 注册说明 ([92d6794](https://github.com/longsizhuo/openInvest/commit/92d6794dd134d3bdd1d28b3665451b87ac83439d))
* refactor README and add README_zh.md for double-language support ([#131](https://github.com/longsizhuo/openInvest/issues/131)) ([ff08e46](https://github.com/longsizhuo/openInvest/commit/ff08e4695b7d66245bb9ae1a3e53864cf3727321))
* **skill:** B2 截图持仓导入(agent-OCR 路径) ([2e4c83a](https://github.com/longsizhuo/openInvest/commit/2e4c83a2ce547e7b4ef3eb5b3a9a7e5ce3a44a8b))
* **skill:** config 子命令列出 cash_opportunity_cost_rule(ADR-024) ([5288dc5](https://github.com/longsizhuo/openInvest/commit/5288dc58edfcaadf7ae0abcb8622c50b42569c27))
* **skill:** decisions / record_execution 子命令 + /api/decisions 端点进 SKILL.md ([800ab61](https://github.com/longsizhuo/openInvest/commit/800ab6115f40df810e457e6c24853eb97138e11a))
* **skill:** 截图持仓导入走 agent-OCR(你读图→转文字→import) ([d294fbf](https://github.com/longsizhuo/openInvest/commit/d294fbf101f86bf2e0ebf52095eba667aa6f5e0d))
* **wiki:** 第 20 章使用教程——安装(plugin/MCP)→onboarding→日常→决策闭环 ([258bbc2](https://github.com/longsizhuo/openInvest/commit/258bbc275786be6c98d8c1e762333014dad7d903))

## [0.15.0](https://github.com/longsizhuo/openInvest/compare/v0.14.1...v0.15.0) (2026-06-30)


### Features

* **deploy:** GitHub Actions 零成本自托管——fork+secrets 每日委员会邮件 ([155a13b](https://github.com/longsizhuo/openInvest/commit/155a13b5d2591280328e452106054bd2cf2ea94b))
* **deploy:** GitHub Actions 零成本自托管(fork+secrets 每日委员会邮件) ([f240e78](https://github.com/longsizhuo/openInvest/commit/f240e78657a59ce9657b3425db42993d8b7a5bc9))
* **discipline:** 纪律台账——委员会可证价值(不作为+拦冲动)落邮件/CLI/API ([80f9a08](https://github.com/longsizhuo/openInvest/commit/80f9a08a9e45d38d08acf88cde4dcb720e0e2438))
* **discipline:** 纪律台账——委员会可证价值(不作为+拦冲动)落邮件/CLI/API ([1bd8c0f](https://github.com/longsizhuo/openInvest/commit/1bd8c0f26caf0a449bc3209e0aad3e437abdddae))
* **holdings:** 自由文本/CSV 持仓导入 (POST /api/holdings/import + CLI import) ([a7ce60c](https://github.com/longsizhuo/openInvest/commit/a7ce60cd8481d031fbdecf199bd72cbf47a9ac37))
* **holdings:** 自由文本/CSV 持仓导入(POST /api/holdings/import + CLI import) ([b3edddd](https://github.com/longsizhuo/openInvest/commit/b3eddddd4735d73992f16bc3167c50eda240a6d6))


### Bug Fixes

* **docs:** ADR-023 schema_source 置空(定位 ADR 不绑代码符号)——修 OKF lint CI 红 ([44bc434](https://github.com/longsizhuo/openInvest/commit/44bc434d4da7f914ff3e2a21ca168b6dd01689ab))
* **eval:** 处理 [#112](https://github.com/longsizhuo/openInvest/issues/112) 自审 review——修 DCA tilt 暖机 bug + 可复现 + 去陈旧数字 ([4386ef6](https://github.com/longsizhuo/openInvest/commit/4386ef61665ea2247f054fc8357b97b279831c8c))
* **ledger:** intervention.jsonl 同日重跑幂等 (closes [#118](https://github.com/longsizhuo/openInvest/issues/118)) ([d8d4dc3](https://github.com/longsizhuo/openInvest/commit/d8d4dc371558095d04a87bd6dbdfddacfcd91b41))
* **ledger:** intervention.jsonl 同日重跑幂等(closes [#118](https://github.com/longsizhuo/openInvest/issues/118)) ([404d686](https://github.com/longsizhuo/openInvest/commit/404d686290234f3bdd8ddf958f6e3d407f7a412e))


### Docs

* **deploy:** 补 GitHub Actions 自托管手把手详细教程 ([0dc9c35](https://github.com/longsizhuo/openInvest/commit/0dc9c352ed5ec8733841ebbd6795eb95bbe343ec))
* **positioning:** ADR-023 诚实定位(非 alpha 机器)+ README 首屏去 alpha 措辞 ([83f6af1](https://github.com/longsizhuo/openInvest/commit/83f6af100809cffe6d0f8e79f3b14a99bef48c58))
* **skill:** SKILL.md 加 import 子命令 + POST /api/holdings/import ([1c01391](https://github.com/longsizhuo/openInvest/commit/1c0139141a68ec3fb4b55c479ef7d456296c47ef))
* **skill:** SKILL.md 补 discipline 子命令 + GET /api/discipline ([3fa643d](https://github.com/longsizhuo/openInvest/commit/3fa643d2e748253abf78478df0dfc8a8e8705925))
* **wiki:** API 参考补 /api/holdings/import + /api/discipline ([29852f7](https://github.com/longsizhuo/openInvest/commit/29852f7239c031dd212c0ec72acc920567e5f7a6))
* **wiki:** API 参考补 /api/holdings/import + /api/discipline ([3ef21d2](https://github.com/longsizhuo/openInvest/commit/3ef21d20f6f3823f69e2ea59d9d40b627cc92dd6))

## [0.14.1](https://github.com/longsizhuo/openInvest/compare/v0.14.0...v0.14.1) (2026-06-28)


### Bug Fixes

* **committee:** 处理 [#110](https://github.com/longsizhuo/openInvest/issues/110) CR 建议 ([d3f2a38](https://github.com/longsizhuo/openInvest/commit/d3f2a380de018cbe611cdd60839959976d3ae8c9))
* **pnl:** 修复基准柱全部消失与正向满宽标签溢出问题 ([#92](https://github.com/longsizhuo/openInvest/issues/92)) ([70c9473](https://github.com/longsizhuo/openInvest/commit/70c9473aba6b845eda41d3ad09ea591f9c4bfc06))
* **pnl:** 基准柱全部消失 + 正向满宽条标签溢出 (openInvest[#92](https://github.com/longsizhuo/openInvest/issues/92)) ([ceab622](https://github.com/longsizhuo/openInvest/commit/ceab62259052ea9fe0ba54163ff08e6594088c98))

## [0.14.0](https://github.com/longsizhuo/openInvest/compare/v0.13.0...v0.14.0) (2026-06-27)


### Features

* **api:** committee prepare/save 端点 + run summary 附 cio_memo ([857acff](https://github.com/longsizhuo/openInvest/commit/857acff396492ed19d6a678d35754399a3adb07a))
* **api:** skill-parity 端点（doctor/status/strategy/history/what_if/buy/sell） ([988fdd2](https://github.com/longsizhuo/openInvest/commit/988fdd21d831d78d74359bd6ea9a7b86db06a799))
* **api:** 可选 bearer token 鉴权（INVEST_API_TOKEN） ([a3ad41b](https://github.com/longsizhuo/openInvest/commit/a3ad41bb6e7f43078a04e9e79418231452852d63))
* **audit:** 委员会审计 trail — meta.json + GET /api/committee/{id}/audit ([f31d19a](https://github.com/longsizhuo/openInvest/commit/f31d19acd1ab0976c0176b312ab01baa8b3a3058))
* backlog 清理 — Hero 重写 + O_EXCL 锁 + doctor 实测 + 32 unit test + CI ([ffe5f3f](https://github.com/longsizhuo/openInvest/commit/ffe5f3f9e4b51e18502acf2ea20e96b1e805cd05))
* **backtest+rl:** 修穿越漏洞 + workspace 隔离 + paper trading + Optuna RL 训练 ([3f21691](https://github.com/longsizhuo/openInvest/commit/3f21691c5cc28145ca738589992b65f5163c5dbc))
* **backup:** hub 权威状态 snapshot/restore + 修复账本备份缺口 ([#51](https://github.com/longsizhuo/openInvest/issues/51)) ([137ffde](https://github.com/longsizhuo/openInvest/commit/137ffded79295081a2c0fb4f4d0e05f40af4cc58))
* **brand:** 加 logo.svg，README 用 &lt;img&gt; 引用（GitHub 不渲染 inline SVG） ([5ac4806](https://github.com/longsizhuo/openInvest/commit/5ac480690856a99291b280d2170a2f93a466dbaf))
* **cli:** correlate 跨资产关联分析（"btw"附带查询，不落记忆） ([6fa72cf](https://github.com/longsizhuo/openInvest/commit/6fa72cfab5afa6510d2b57dd356bb3a29e9873b5))
* **cli:** INVEST_API_BASE 远端模式（hub-and-spoke 客户端） ([855f4fb](https://github.com/longsizhuo/openInvest/commit/855f4fbe412b14097057f9356e3274dc720d3e2f))
* **cli:** 加 deposit/withdraw/buy/sell/delete_holding 5 个写操作子命令 ([b6aaa8b](https://github.com/longsizhuo/openInvest/commit/b6aaa8bd7bb795c5755ee8581f333928817692c2))
* **committee:** add run_committee_session orchestrator + 4 契约测试 ([edefe95](https://github.com/longsizhuo/openInvest/commit/edefe95b77061aedec4efb6d157e51e01b1d2958))
* **committee:** event_brief 注入 Macro + RAG feature flag ([6f2314f](https://github.com/longsizhuo/openInvest/commit/6f2314f984b5ffb3970ba98cd6f52fb7fcd75ca5))
* **committee:** path-profile 按持仓币种自适应 —— 汇率卷积 (ADR-021) ([#95](https://github.com/longsizhuo/openInvest/issues/95)) ([2e33de7](https://github.com/longsizhuo/openInvest/commit/2e33de7f7d9571c22601d51cee502d9dd1bd5611))
* **committee:** replace Bull/Bear/Judge with Investment Committee (Quant/Macro/Risk/CIO) ([851fa71](https://github.com/longsizhuo/openInvest/commit/851fa71db7a3660faeaaeb9b2ca65af187c301c6))
* **committee:** SOLVENCY=strong 时集中度不触发 TRIM（确定性后处理） ([82a2ec1](https://github.com/longsizhuo/openInvest/commit/82a2ec153d9888251e742699f325fec2754ee8f9))
* **committee:** TRIM 路径化 — 卖出后路径 + 买回点，给不出更低买回点则降级 HOLD ([dcbaa74](https://github.com/longsizhuo/openInvest/commit/dcbaa7419d96df49f9200d3c1db44ab7c8b3cfa8))
* **committee:** uptrend 杠杆做成显式 risk_profile 风险档（默认 steady） ([3a4db47](https://github.com/longsizhuo/openInvest/commit/3a4db47cddfea1054f47a9df9b4b016c1f25f7bb))
* **committee:** 反事实记账——确定性拦截落 interventions.jsonl + 钱口径复盘 job ([#36](https://github.com/longsizhuo/openInvest/issues/36)) ([ee96225](https://github.com/longsizhuo/openInvest/commit/ee962254f23971be2c30cf923c973b42dc414167))
* **committee:** 干预账本历史回填 + 未结算浮动预览 ([#37](https://github.com/longsizhuo/openInvest/issues/37)) ([05fe18a](https://github.com/longsizhuo/openInvest/commit/05fe18acb2b8f223e11e93267e82b98a31d40d8c))
* **committee:** 指标修正 + regime 双触发器/recovery + dreaming lift-based caution + backtest 防穿越修复 ([88700fa](https://github.com/longsizhuo/openInvest/commit/88700fadf92e6fc641ea1179cfc93a04c509b861))
* **committee:** 独立快崩防御——VIX/ATR 任一触发，确定性降级买侧 verdict ([b12c691](https://github.com/longsizhuo/openInvest/commit/b12c691479c34844aeb56084e81c34b5fd01f3b4))
* **committee:** 补基本面/情绪维度对齐 TradingAgents（确定性事实块） ([22f0be9](https://github.com/longsizhuo/openInvest/commit/22f0be93e74f12b8d4e7fc2ed088701ec7e472ce))
* **committee:** 通用历史回填 backfill_history + 黄金长历史(去偏 path-profile) ([#94](https://github.com/longsizhuo/openInvest/issues/94)) ([ddf0196](https://github.com/longsizhuo/openInvest/commit/ddf01962e919a79df7555f933b4028873055ec93))
* **committee:** 防御 ATR 腿改通用口径——波动突变比，删 per-asset 绝对线 ([b16c952](https://github.com/longsizhuo/openInvest/commit/b16c9520fa394b4ef06e0e0edaa0498551605d51))
* **committee:** 黄金高VIX/ATR防御 全拦→强制分批DCA（用户裁决 wiki18 §5） ([#46](https://github.com/longsizhuo/openInvest/issues/46)) ([6f1cc19](https://github.com/longsizhuo/openInvest/commit/6f1cc190f46077729e6b98f7e8dee66aed7e5930))
* **config:** 50+ 参数 config 化，sweep runner + ADR-010 ([6a65680](https://github.com/longsizhuo/openInvest/commit/6a6568044788d1582b63d0a491bfef75b8404a46))
* **config:** 运行时 config-via-API + 集中度 lens 开关（ADR-017） ([#71](https://github.com/longsizhuo/openInvest/issues/71)) ([981a0e2](https://github.com/longsizhuo/openInvest/commit/981a0e2cb8cf6cf8b7849c4401c8d2a310295bd6))
* **connectors:** NapCat private-chat command interface ([e1589ed](https://github.com/longsizhuo/openInvest/commit/e1589ed7f81d5e81af5b9ebd53f4f1829c18d8d1))
* **debate:** Bull vs Bear vs Judge multi-agent debate (P6) ([79e6b3e](https://github.com/longsizhuo/openInvest/commit/79e6b3e1b7d008895ccd09ecc9e02493c01babdd))
* **dreaming:** OpenClaw-style 3-stage memory consolidation ([e867b60](https://github.com/longsizhuo/openInvest/commit/e867b60b0baa3ffd1348cba7ad46933a3d330fc9))
* **dspy:** DSPy scaffold + smoke test 实测 +10pp 改善 ([49a37e7](https://github.com/longsizhuo/openInvest/commit/49a37e76978b046b459171f12267747c39e0ddc1))
* **event-normalizer:** flash 批量归一化 + digest 邮件 ([cb714b2](https://github.com/longsizhuo/openInvest/commit/cb714b2da5346a4f6799ff452e5e0b7c870f570c))
* **event-store:** sqlite WAL + sqlite-vec 事件存储 + 可插拔 embedding ([8c160db](https://github.com/longsizhuo/openInvest/commit/8c160db2c26edd98dcde5146d307d5ada341b9ce))
* **event-watch:** 盘中事件 cron + 触发委员会 ([72baed8](https://github.com/longsizhuo/openInvest/commit/72baed847757ad4f5894ad57cc31a7fedd43ad7d))
* **events:** GET /api/events/recent + POST /api/events/check + SKILL.md 同步 ([23324ae](https://github.com/longsizhuo/openInvest/commit/23324ae9a19b600695ae6b1796275ae79267a23e))
* **events:** 指数→代理标的确定性映射层（closes [#26](https://github.com/longsizhuo/openInvest/issues/26)） ([5fba6a0](https://github.com/longsizhuo/openInvest/commit/5fba6a0cf44b8e1e9736e941db57de4ab76fb7da))
* **events:** 黄金事件覆盖——entity→GC=F 确定性兜底 + 持金常驻 gold queries ([54e5fa6](https://github.com/longsizhuo/openInvest/commit/54e5fa62b03a098a60c3e302ab47f3d26d4f34f4))
* experiment CLAUDE.md ([4730c59](https://github.com/longsizhuo/openInvest/commit/4730c5921acdadecc3976fc0a897f9107377ca6d))
* **experiments:** DSPy v2/v3 训练框架 + sandbox A/B + audits（trainset 不进 git） ([7609925](https://github.com/longsizhuo/openInvest/commit/7609925333a07f756bcdaa3166cdea8bf58a4652))
* **finance:** trades.db ↔ portfolio.md 同步 + intended_date schema（金融视角红线） ([794b43b](https://github.com/longsizhuo/openInvest/commit/794b43bb810a457ed840688e21232a23e1978bed))
* **fx:** utils.fx.total_portfolio_value_cny + portfolio_manager 通用化任意币种 ([8595230](https://github.com/longsizhuo/openInvest/commit/85952300b41c0cce27efe55f696649690b7e9b90))
* **fx:** 多币种 → CNY 汇率折算工具 + Web 总市值端点 ([cef9b31](https://github.com/longsizhuo/openInvest/commit/cef9b318e3122c6753e639bc0b370e35b81b01dc))
* **gold:** get_gold_snapshot 加 DB 兜底 + 7 个测试 (audit algo M7) ([0a1eefb](https://github.com/longsizhuo/openInvest/commit/0a1eefb39f3ada10950bb65c55963f543f460b44))
* **growth:** outperform feed 自动滚 README + 金融视角 survivorship 修复 ([b033779](https://github.com/longsizhuo/openInvest/commit/b0337797451823eccc3af58595430f74627e1768))
* **growth:** P2 增长杠杆 — outperform 事件 + fresh insights + reengagement nudge ([0e563db](https://github.com/longsizhuo/openInvest/commit/0e563db9a17d7e4ce159ee15415cf032dd98d28d))
* **gui:** 后端自带 GUI mount + scripts/sync_gui_dist 一键拉前端 dist (B 方案) ([45f8efa](https://github.com/longsizhuo/openInvest/commit/45f8efa98b0b8c7e4c68ef3abbfe1713898530e2))
* integration of market database, betashares scraper, and stooq fallback with gemini internet search capabilities ([d688c3b](https://github.com/longsizhuo/openInvest/commit/d688c3b10245b1a804096d1e95f3edaf20814cc2))
* **jobs:** multi-asset daily_report (NDQ + Gold via 浙商积存金) ([bf68476](https://github.com/longsizhuo/openInvest/commit/bf684761624b03cc23e4c9dbea46fae0f5ed1341))
* **llm:** 通用 LLM provider helper (DeepSeek/MiMo/千问/智谱) + sdk_agent reasoning carry response-driven ([a5066e7](https://github.com/longsizhuo/openInvest/commit/a5066e7f88b027cdbc2f611fcb1cdacf0fa7523c))
* **logging:** ADR-014 生产代码 print→log 迁移 + RotatingFileHandler ([#21](https://github.com/longsizhuo/openInvest/issues/21)) ([63b8a8a](https://github.com/longsizhuo/openInvest/commit/63b8a8a8bc2f64df4b7da2e50c4326e31e341791))
* macro分析 ([5ecbbd5](https://github.com/longsizhuo/openInvest/commit/5ecbbd5647dec86794e8970fa497ebe7a3f1cbb1))
* **memory:** OpenClaw-style markdown memory store ([e31afbd](https://github.com/longsizhuo/openInvest/commit/e31afbd0c33e57c6b3349d6a258670862870e808))
* **napcat:** 11 命令切 v2 数据模型 + 18 fixture 测试 ([4cc1db3](https://github.com/longsizhuo/openInvest/commit/4cc1db359fe19c497c7fbd6b2c0f6d94b83fe8f0))
* **news-sources:** 多源 fetcher (DDGS / RSS / yfinance) 统一入口 ([03be0d5](https://github.com/longsizhuo/openInvest/commit/03be0d5cabc9b41d84bb7fbf21d4c3e39500d3a9))
* **onboarding:** one-shot AI-driven setup via Claude Code Skill ([ac16907](https://github.com/longsizhuo/openInvest/commit/ac16907f5909b5fe26df9d724ed2040c045217c0))
* open-pot 月度补充模型（wealth_context.monthly_contribution_cny） ([#81](https://github.com/longsizhuo/openInvest/issues/81)) ([57898f3](https://github.com/longsizhuo/openInvest/commit/57898f37ad41e8f6b600fb246ec217536eae7d32))
* **openinvest:** 去"我的专属工具"感 + skill 双路径开放给非 Claude agent ([8848a65](https://github.com/longsizhuo/openInvest/commit/8848a65ffaeaf91ea9b8b1e3b8627d48bd0c99f1))
* **plugin:** add Codex plugin manifest (.codex-plugin) + Codex repo marketplace (.agents/plugins); README codex install ([9f4d4d2](https://github.com/longsizhuo/openInvest/commit/9f4d4d2f2863c5ce00a5bd846a4fc080fd64d049))
* **pnl:** backfill 60 天历史 PnL 数据让 SVG 一开图就有完整曲线 ([0e4fff3](https://github.com/longsizhuo/openInvest/commit/0e4fff38c316e5319abd31abab2e4ef0e0fac580))
* **pnl:** optional auto-push svg via INVEST_PNL_AUTOPUSH + GITHUB_TOKEN ([d337ce5](https://github.com/longsizhuo/openInvest/commit/d337ce572a89724da6e3d07bab13b427f9f15869))
* **pnl:** vs 11 个基准对比 — Phase 1 + 2 + 3 全部上线 ([0ef32d4](https://github.com/longsizhuo/openInvest/commit/0ef32d479103386686c7a59f739f81b253a6824c))
* **pnl:** 切到 orphan pnl-data 分支模式 → 主分支历史干净 ([7e926f2](https://github.com/longsizhuo/openInvest/commit/7e926f27490546a2d0eb4911c22f6940bd7558b4))
* **pnl:** 时区 bug 修复 + clean/freshness 工具脚本 ([0988f1f](https://github.com/longsizhuo/openInvest/commit/0988f1f4fdc701064aa7be6f0a740f648cac2232))
* **pnl:** 柱状图重设计 + 删自相关基准 + 频率改 2h 工作日 ([96b63c9](https://github.com/longsizhuo/openInvest/commit/96b63c922726b8110035d1a866a446fa7159358c))
* **pnl:** 隐私优先的实时 PnL 折线图嵌入 README ([cb0eefb](https://github.com/longsizhuo/openInvest/commit/cb0eefbd3474d5461d15cdcc071fe7b035f7a84d))
* **probability:** regime 概率表 — 按 (asset, regime) 给历史 forward return 分布 ([5f209de](https://github.com/longsizhuo/openInvest/commit/5f209de2c7f122db3dab51361df4d7ef1cbcc7ef))
* **probability:** 概率表路径化——30/60/90 多窗分布 + 路径形状 ([1db0f8d](https://github.com/longsizhuo/openInvest/commit/1db0f8de15ec4d34b7680c10b0a981c511caeb8d))
* **probability:** 路径形状三类→四类（加 max 轴）+ regime 持续中位标注 + 算法落 wiki ([46799a5](https://github.com/longsizhuo/openInvest/commit/46799a5871d2b60c49be8fe35e27e6de41c5abb7))
* **probability:** 路径校准层 + walk-forward 闭环 + TA 实验结论（ADR-009） ([#31](https://github.com/longsizhuo/openInvest/issues/31)) ([c705eb1](https://github.com/longsizhuo/openInvest/commit/c705eb17d9b174d73da569a20342233e370a2113))
* **prompt:** CIO 加现金机会成本规则，HOLD 100% → 44%，reward 0 → 0.3978 ([2b69c83](https://github.com/longsizhuo/openInvest/commit/2b69c83dbde4eea2b4a710e0ee13085009b50b63))
* **prompts:** force Chinese output and hard-cap token verbosity ([4e2cfc1](https://github.com/longsizhuo/openInvest/commit/4e2cfc1536add0f625ad270e8ba86f2a1efb921e))
* **regime+dreaming:** per-asset 阈值 + Deep Sleep LLM 验伪 ([4eb78dd](https://github.com/longsizhuo/openInvest/commit/4eb78dd744b3e1ec42a8d44c54153916af1aed33))
* **regime:** OHLC 直算概率表源 + sweep 全量历史 → main ([400944a](https://github.com/longsizhuo/openInvest/commit/400944a84660c62dd20c56558d9720f0445edf98))
* **regime:** 拆 regime 方向锁层，STRATEGY_HINT 改中性 OHLC 概率口径 ([8de64e5](https://github.com/longsizhuo/openInvest/commit/8de64e5ed0780a2feff9677c7a8aade1e1e12e4f))
* **regime:** 概率表/买回点数据源换成几十年 OHLC 直算（替代 verdict_review 276 条） ([1e5dffc](https://github.com/longsizhuo/openInvest/commit/1e5dffcdea9da6085ae4e18e2ab0547350885a11))
* **regime:** 概率表/买回点数据源换成几十年 OHLC 直算（替代 verdict_review 276 条） ([40d5588](https://github.com/longsizhuo/openInvest/commit/40d558853dcf3f6da5f9d8f31ebcb8f275edb58b))
* **regime:** 防御 ATR 线与 crash 分类解耦——新增 defense_atr_pct_min ([a521d04](https://github.com/longsizhuo/openInvest/commit/a521d040b35f50b54685225a3ec7464efde1e3d2))
* **regime:** 防御 ATR 线按确定性 sweep 调优 NDQ/GC → 2.0 ([e3ffad3](https://github.com/longsizhuo/openInvest/commit/e3ffad3d14ab67bd541aff7440611c2a1de995cc))
* **report:** 路径概率渲染进日报邮件——与 CIO 看到的同一份分布 ([#32](https://github.com/longsizhuo/openInvest/issues/32)) ([abc50aa](https://github.com/longsizhuo/openInvest/commit/abc50aa036863d8de4caa0755a59fa07743abb7c))
* **rl:** 加 trainset 生成器 + hold-out 验证 script，为 DSPy / 训练报告做准备 ([91dc0fd](https://github.com/longsizhuo/openInvest/commit/91dc0fd34903704a1261bf54011e33e944f87a73))
* **scheduler:** APScheduler runner replacing while-true loop ([723868f](https://github.com/longsizhuo/openInvest/commit/723868fb15a3e00882f8303d759181ba576b7d88))
* **scheduler:** 补 verdict_review.yml 让 Phase 3 自学习闭环可被发现（enabled=false） ([#58](https://github.com/longsizhuo/openInvest/issues/58)) ([50763db](https://github.com/longsizhuo/openInvest/commit/50763db1a3a693715e7d3d8fd23393d4aab8e0f6))
* **scripts:** event_check CLI + 根因标注助手 ([6899c51](https://github.com/longsizhuo/openInvest/commit/6899c514fe40218d34d149d43d7ba480a5f56441))
* **sentiment:** EVENT_STANCE 机制升级——per-asset 行 + 加权公式（默认禁用） ([e83685f](https://github.com/longsizhuo/openInvest/commit/e83685ff574279f9acd93cb9447f71ecf0cd3fb3))
* **skill:** expose invest data as Claude Code Skill (P5) ([0ce05e0](https://github.com/longsizhuo/openInvest/commit/0ce05e065911b6a614d2349ebd89cba9cbea39ea))
* **skill:** okf-frontmatter — OKF 文档维护 skill + frontmatter 迁移 ([#72](https://github.com/longsizhuo/openInvest/issues/72)) ([091a4b2](https://github.com/longsizhuo/openInvest/commit/091a4b2086150be642b0667fbc07e03bc5885c61))
* **skill:** run.sh 远端模式适配 ([86eeac2](https://github.com/longsizhuo/openInvest/commit/86eeac297b038feff26c10ce5d52ea5bb14518c3))
* **skill:** version-control SKILL.md + run.sh in repo via skill/install.sh ([4c05c61](https://github.com/longsizhuo/openInvest/commit/4c05c61983f6a9edf8a5f71bb163589c689d9e32))
* **skill:** 按 OpenClaw 模式拆 invest + invest-setup 两个 skill ([e83d3ea](https://github.com/longsizhuo/openInvest/commit/e83d3ea9d0fd36f59f9984a05a97168dd839a449))
* **sprint1-backend:** 一键记账 + state_bus 单例 + 脱敏聚合 + reengagement ([b6f127b](https://github.com/longsizhuo/openInvest/commit/b6f127b2a1d52c6d9d94ac09bc87d6270fbe7779))
* sqlite market data persistence with automated scraping and robust fallback ([18d14fa](https://github.com/longsizhuo/openInvest/commit/18d14fad4032606ce233dd82737f923da2d680af))
* Thread 避免竞争 ([310f067](https://github.com/longsizhuo/openInvest/commit/310f067b4fae79a8322fc7d9b6a35c8a540a17fa))
* uv.lock ([0aaccff](https://github.com/longsizhuo/openInvest/commit/0aaccff351ba4948a7a8a2bca73c7a3f4c90be01))
* uv.lock ([44b39b2](https://github.com/longsizhuo/openInvest/commit/44b39b203a2b6b74c9b796ace2e5c9119974f26b))
* v2 通用化数据模型 + v3 透明化 + live 多轮真辩论 + 18 README ([3353d65](https://github.com/longsizhuo/openInvest/commit/3353d650b927338a42d1b2b7345d1d4e361b8ce9))
* Web API + invest-gui 完整接入 + v2 多资产通用 + v3 透明化 ([a9e4c5e](https://github.com/longsizhuo/openInvest/commit/a9e4c5e40d5c68e5d098eb0bcadc3d49d6b94476))
* **web-api:** 新增 FastAPI 只读 REST 层（invest-gui 前端入口） ([6d9313b](https://github.com/longsizhuo/openInvest/commit/6d9313b3920fe7834e288becb62ce5765733afc0))
* 优化prompt ([09b6e9b](https://github.com/longsizhuo/openInvest/commit/09b6e9b50d1b90bb1d1007579069fa2a61fae493))
* 优化prompt ([43558f6](https://github.com/longsizhuo/openInvest/commit/43558f6199f7b06cfcec7120ac2b3f1bb160aaa0))
* 优化prompt ([e9d1f75](https://github.com/longsizhuo/openInvest/commit/e9d1f752781ddb1c88c1f584969a17f84f7ad827))
* 初始化开放脚本 ([138cf76](https://github.com/longsizhuo/openInvest/commit/138cf760898ba24680d55b33360999c8a965f4bd))
* 年华利润 ([14c177f](https://github.com/longsizhuo/openInvest/commit/14c177f527cc11183d6b457d639b105c669cfe94))
* 年华利润 ([86b058a](https://github.com/longsizhuo/openInvest/commit/86b058a93369f6187cf22335e7b440ad69911161))
* 抽出NDQ.AX参数 ([f28fce2](https://github.com/longsizhuo/openInvest/commit/f28fce20d8a7ab9d8919cb90fc8df0fdfdc074d1))
* 新闻 ([c4a9ebf](https://github.com/longsizhuo/openInvest/commit/c4a9ebf9c5bd486dbd6d78838dfe47619b108c76))
* 新闻 ([2d2b83b](https://github.com/longsizhuo/openInvest/commit/2d2b83b116d5b7efce566d0791806957a8df3fd5))
* 更新一下工具链，init ([f8217e2](https://github.com/longsizhuo/openInvest/commit/f8217e274a81c3b79a195486e381cd33b0a861bb))
* 添加邮箱获取购买的NDX股票数量 ([e9ebb10](https://github.com/longsizhuo/openInvest/commit/e9ebb1084d622747e7fb3fdc8282ed8c2bb64f69))
* 自动定投 + 子弹池现金语义（DCA / dip-reserve）+ 修数据深度 bug ([#78](https://github.com/longsizhuo/openInvest/issues/78)) ([e07076e](https://github.com/longsizhuo/openInvest/commit/e07076ea455dede38b81bb72385cd197fbd860e7))
* 重构文件结构 ([f119c4a](https://github.com/longsizhuo/openInvest/commit/f119c4a16228f7b90bb0ef9bc22770946b817c03))
* 重试逻辑 ([68b3bf0](https://github.com/longsizhuo/openInvest/commit/68b3bf04e847d96f1a815139eef87bf8565f0e32))


### Bug Fixes

* address Copilot CR (PR [#3](https://github.com/longsizhuo/openInvest/issues/3)) — 5 valid issues from 4e2cfc1 ([52f45c4](https://github.com/longsizhuo/openInvest/commit/52f45c49bb522ca2b2c0be61546144864528ecc9))
* **backtest+llm:** 切 deepseek-v4-flash + 10y 预热修空数据 + 数值稳定 ([867db9b](https://github.com/longsizhuo/openInvest/commit/867db9bd17dabe7fc610614db34b14cf872ce2ea))
* **backtest:** warmup 写全 OHLC（修被预热资产路径表样本不足） ([#86](https://github.com/longsizhuo/openInvest/issues/86)) ([1c8091c](https://github.com/longsizhuo/openInvest/commit/1c8091c6f263de5c3fa6c2f95a2ed28417fed939))
* **cio:** TRIM 约束字段名对齐 + 明确覆盖通用 TRIM 规则 ([305b162](https://github.com/longsizhuo/openInvest/commit/305b162e46548a85da902fc0ee420c7f8968e5b8))
* **cio:** TRIM 阈值改走 config 注入，消除魔法数字 ([a8578c3](https://github.com/longsizhuo/openInvest/commit/a8578c31e5fc23f9597e297ffe3bd7b386797835))
* **cio:** 零花钱账户小幅浮亏禁止 TRIM ([560fb6a](https://github.com/longsizhuo/openInvest/commit/560fb6a680df593221e601a16ba70175b892f74b))
* **ci:** smoke import 修正 state_bus 导出名（_write→write） ([b066bce](https://github.com/longsizhuo/openInvest/commit/b066bcec285871c9701bf0d2be25abe902ed30fb))
* **committee:** _persist 落盘 wealth_context_view 段，GUI 才能 parse 展示 ([9ffbe09](https://github.com/longsizhuo/openInvest/commit/9ffbe09d6459d1dea01a2e49e63e05ad62667b04))
* **committee:** backup_cny 读对 key + 抽 load_backup_cny 单一可信源 + force-HOLD 归零 alloc ([70e9ea6](https://github.com/longsizhuo/openInvest/commit/70e9ea6c9e54d235440a04ea2a5502a750eb8911))
* **committee:** coordinator 路径补确定性事实块——防御链失效修复 ([8110904](https://github.com/longsizhuo/openInvest/commit/81109048c3fb220b319c33d37a20e1c27b604590))
* **committee:** hardcoded 阈值集中化 + None sentinel + 数据陈旧硬熔断 ([7c86743](https://github.com/longsizhuo/openInvest/commit/7c86743a5caef9267394ad70bd7efdf985004d93))
* **committee:** NDQ 集中度错算 / Risk R2 越位 / CIO tool_call 漂移 / Direct 路径 portfolio_summary 统一 ([0fa05b4](https://github.com/longsizhuo/openInvest/commit/0fa05b45070cb9b1690890222afabe2abfe83069))
* **committee:** review fixes — store 未定义、solvency 拼写、Sanity4 confidence/alloc ([2888c44](https://github.com/longsizhuo/openInvest/commit/2888c440afa911c42712e6bb157f31f567a9edca))
* **committee:** show live prices + PnL%, ban tool-error complaints in agent output ([13ce175](https://github.com/longsizhuo/openInvest/commit/13ce175e24bef0270f9b23e282a51eb97bbe2d01))
* **committee:** 停止把 MiMo 调用误标成 deepseek（provider 标签从 LLM_PROVIDER 读） ([#48](https://github.com/longsizhuo/openInvest/issues/48)) ([30e1a8f](https://github.com/longsizhuo/openInvest/commit/30e1a8f4a7e46d1cf28f1ef2785b75ff760a9795))
* **committee:** 移除 solvency 集中度自动兜底，集中度只由 lens 控制 ([#84](https://github.com/longsizhuo/openInvest/issues/84)) ([0726b2c](https://github.com/longsizhuo/openInvest/commit/0726b2cba6dfaf4918b1b1dcaeb594bf2c5cee54))
* **committee:** 集中度 lens 默认 OFF —— concentration 改 opt-in (ADR-020) ([#93](https://github.com/longsizhuo/openInvest/issues/93)) ([cfe21de](https://github.com/longsizhuo/openInvest/commit/cfe21de6136f67e17e23cd436b485fc40e778ef1))
* **config:** env override 多词 section 解析 + per-asset 支持 + CR 修复 ([52392de](https://github.com/longsizhuo/openInvest/commit/52392de1196b04ce4dbd7c55d3500dc2b401e813))
* container entry + email failure raise + README sync ([c97616f](https://github.com/longsizhuo/openInvest/commit/c97616fb5083446ba9ec9f0ba943719e02a6ebfb))
* **core:** atomic writes + LLM retry — 2 production hardening from full audit ([aa7e1a4](https://github.com/longsizhuo/openInvest/commit/aa7e1a4bf34bb59d05c8bfda341959b9331f1e46))
* **core:** kill TOCTOU / Lost Update in concurrent portfolio writes ([5cdd9e3](https://github.com/longsizhuo/openInvest/commit/5cdd9e3249f568144df76ed950b5a212d1ab972a))
* **data:** kill price-fetch silent corruption (A+B+C+D from audit) ([3113000](https://github.com/longsizhuo/openInvest/commit/3113000cbc3b4f69f13555389b6b94e912f465e1))
* **dreaming:** LLM REJECT 从 candidates.json 移除 + prompt 加 uptrend 怀疑清单 ([958430d](https://github.com/longsizhuo/openInvest/commit/958430d4a95fae3959bc904f5be175e8c7f6a06e))
* **dreaming:** LLM 验伪构造 payload 用 c["action"] 崩溃 ([ad9d964](https://github.com/longsizhuo/openInvest/commit/ad9d964ac8daccbcecd4f76bc8124c6f75c8f23c))
* **email-render:** assemble_full_report 渲染 wealth_view section (第 6 层防漂移) ([ad04192](https://github.com/longsizhuo/openInvest/commit/ad041924f9d280939a09acf268ca543d9eab79f2))
* **email:** 修复分析师原文以代码块泄露 + 重设计邮件版式 ([#75](https://github.com/longsizhuo/openInvest/issues/75)) ([99bb2fb](https://github.com/longsizhuo/openInvest/commit/99bb2fb7c896307f49d2a36a42dcd66d7a4291d2))
* **event-rag:** daily_report cron 路径 event_brief 漂移修复 (4 处) ([137b429](https://github.com/longsizhuo/openInvest/commit/137b429b2833e26d5227f3e98f2f89417591af3a))
* **event-watch:** _run_committee_task 跑完补发 verdict 邮件 ([02362c1](https://github.com/longsizhuo/openInvest/commit/02362c1acdc618ceb7400a58378357595a5d86e1))
* **events+contract:** wealth_context 漂移修复 + PR [#5](https://github.com/longsizhuo/openInvest/issues/5) Copilot CR 全部处理 ([5549cab](https://github.com/longsizhuo/openInvest/commit/5549caba978e0c36699445395dda80de4087d1cf))
* full multi-agent CR pass — 5 critical + 8 major audit findings ([3c11d6d](https://github.com/longsizhuo/openInvest/commit/3c11d6d38ef4990df1729e507407828dfc8b775a))
* **fx:** NaN 价不再污染总资产/集中度，单坏腿不静默关闭风控 ([#89](https://github.com/longsizhuo/openInvest/issues/89)) ([ce49782](https://github.com/longsizhuo/openInvest/commit/ce497825ec07cdf1b0664c67406cc37ff075eef2))
* ignore ([12d1c32](https://github.com/longsizhuo/openInvest/commit/12d1c32a2f3b170b4794f8485cf5161fb747c406))
* **infra:** SQLite WAL 并发 + 删 process-global socket timeout ([70e610f](https://github.com/longsizhuo/openInvest/commit/70e610f8588d5421220213ca5e8965528d65d977))
* **lint:** skill.py 通过 committee_runner re-export 拿 load_wealth_context_view ([763e62c](https://github.com/longsizhuo/openInvest/commit/763e62c6690eb5a36958277b7f54a8bde41bbe1e))
* **metrics:** 生产 VIX/price 分位口径 730→504，强制生产与回测同源 ([#45](https://github.com/longsizhuo/openInvest/issues/45)) ([0a656b7](https://github.com/longsizhuo/openInvest/commit/0a656b7847bfe4d9eaf5692f9114992a5c389eea))
* **openinvest:** 6-agent 团队扫到的痛点 P0+P1 后端批次修 ([676af27](https://github.com/longsizhuo/openInvest/commit/676af27992a87810c039618af40c5f15a8bed366))
* **openinvest:** PM-1 v2 + Tester v2 闭环验证后的剩余痛点 ([fd7da6d](https://github.com/longsizhuo/openInvest/commit/fd7da6de54d7e78f1944978ca7bfe4205919970b))
* **payday:** atomic month-claim to prevent concurrent double-credit ([365e79d](https://github.com/longsizhuo/openInvest/commit/365e79d5c36a7f0a3bd6703c329a9f010e80b48e))
* **pnl:** redact token in generic except branch + harden fx/export public-data guards ([#57](https://github.com/longsizhuo/openInvest/issues/57)) ([c5dc4d1](https://github.com/longsizhuo/openInvest/commit/c5dc4d122c5b1fe189690b7e47cc7bf68f097c7f))
* **pnl:** 满宽负条 % 标签翻入条内,不再压住左侧基准名 (openInvest[#92](https://github.com/longsizhuo/openInvest/issues/92)) ([#96](https://github.com/longsizhuo/openInvest/issues/96)) ([a628549](https://github.com/longsizhuo/openInvest/commit/a62854989197eb69717ce5319573e8e9523a3926))
* **portfolio:** make CommSec record_external_trade idempotent ([#62](https://github.com/longsizhuo/openInvest/issues/62)) ([a1dd2d6](https://github.com/longsizhuo/openInvest/commit/a1dd2d6b173f6f200ae2578eed4e5ad5f64f9635))
* **post-e2e:** Fresh Claude 端到端测试找的 3 处问题 + 加 CLAUDE.md ([bbef961](https://github.com/longsizhuo/openInvest/commit/bbef961f4aee5c50b32f4f5f00a99e1c7e7cb945))
* **probability:** forward-return 单一可信源/日历天口径 + 干预 rule 并桶（漂移审计） ([#41](https://github.com/longsizhuo/openInvest/issues/41)) ([bb8a280](https://github.com/longsizhuo/openInvest/commit/bb8a280bbbd274f11f87ab36b1825ecc382b1051))
* **regime:** 重叠窗口用 effective_n 判 low_confidence + forward-return correctness 测试 ([7e064c3](https://github.com/longsizhuo/openInvest/commit/7e064c3272b96da7252955bc7a35c191a7745daf))
* resolve agent initialization errors and ensure robust fallback to web search ([39ee489](https://github.com/longsizhuo/openInvest/commit/39ee4892c3d890e6b729fa7965c90d06a366c4fc))
* **rl:** 修 Optuna 参数空间两个 placebo bug ([6fb038c](https://github.com/longsizhuo/openInvest/commit/6fb038c8689127e6da9070b6d1ed77522c70d699))
* **rl:** 补全 max_rounds / cio_confidence_cap 的消费代码 + walk-forward 周末 start bug ([a06730b](https://github.com/longsizhuo/openInvest/commit/a06730b8a7b659442b6c9e9459b477ffa06b5dfb))
* **safety:** cmd_init 拒绝覆盖已有真实持仓（事故防御） ([5ddb487](https://github.com/longsizhuo/openInvest/commit/5ddb4876b905a5ea8629a383e173c9377424a733))
* **self-host:** 默认值加固 — INVEST_HOME 统一 ~/openInvest + PnL 署名按 remote + 去硬编码路径 ([#74](https://github.com/longsizhuo/openInvest/issues/74)) ([f31899f](https://github.com/longsizhuo/openInvest/commit/f31899fe471efaa63ddc934a2fe8a54cbe103ab2))
* **skill+web-api:** scripts.skill 全面通用化（货币/LLM provider/集中度）+ GUI cache header 测试 ([a18d1e4](https://github.com/longsizhuo/openInvest/commit/a18d1e478402ebee297b54e8091f904421fa75a9))
* **skill:** DeepSeek 静默降级强制话术 + 部署细节 agnostic 化 ([a30b2f0](https://github.com/longsizhuo/openInvest/commit/a30b2f04f3a539fe72800fe23c0c5374b0015828))
* **skill:** GUI 不再主动推销 — fork 用户被反复告知"还有 Web GUI"是噪音 ([6daebd4](https://github.com/longsizhuo/openInvest/commit/6daebd40a2436bf1c6e78ecd2a96ec87e8d9c947))
* **skill:** GUI 是小白主入口 — 必须主动告知 + dist 缺失时直接帮用户装 ([ee43932](https://github.com/longsizhuo/openInvest/commit/ee439324b5bda2b7adbed6226410f59108c3c0c0))
* **skill:** redirect stdout to stderr so JSON output isn't polluted by utils noise ([a20be20](https://github.com/longsizhuo/openInvest/commit/a20be20f7e54a62c98edc8a610577d45c7f60c12))
* **skill:** 加 wealth_context 必读规则，防 agent 用 PWM 老逻辑误判超配 ([e2ed158](https://github.com/longsizhuo/openInvest/commit/e2ed158b9cd5ed95ab4f6e1301252143653a2606))
* **sweep:** regime 阈值验证读全量历史，去掉 get_history_data 730 天 cap ([874f443](https://github.com/longsizhuo/openInvest/commit/874f44358b17a7d45f7d99117e69c25eb9e989c1))
* **tests:** 修 CI 失败 — backtest yfinance 语义 + v4-flash pricing 同步 ([4634375](https://github.com/longsizhuo/openInvest/commit/463437586b6ce916be38ec34c2ba59ef8dc67e4c))
* token-leak redaction, public n&lt;30 suppression, backtest FX lookahead ([#53](https://github.com/longsizhuo/openInvest/issues/53)) ([1b69ada](https://github.com/longsizhuo/openInvest/commit/1b69ada17450a5d9901361228d4dd918677b55bb))
* **web-api:** make patch_trade_status idempotent on repeated executed PATCH ([fe3f5ff](https://github.com/longsizhuo/openInvest/commit/fe3f5ff0e1cb98377cd5384d3a1fef9fd11e4d6d))
* **web-api:** serve GUI in container — correct _STATIC_DIR + compose web service ([#68](https://github.com/longsizhuo/openInvest/issues/68)) ([c481a01](https://github.com/longsizhuo/openInvest/commit/c481a01decaf31fb0c34ed6e9fdc3a9fb03071bf))
* **web-api:** 修复 3 个生产风险：非原子交易、DB crash-loop、取款竞态 ([596590e](https://github.com/longsizhuo/openInvest/commit/596590ed3b8fb01d796ce79acc019d50f8171c0d))


### Refactor

* **cio:** TRIM 约束阈值默认 0（禁用），等 sweep OOS 验证后再启用 ([f7313e1](https://github.com/longsizhuo/openInvest/commit/f7313e128e00f580518e7832e13860c493124c83))
* **committee:** committee_runner.py 拆成 core/runner/ 包 + façade ([#56](https://github.com/longsizhuo/openInvest/issues/56)) ([87a16f3](https://github.com/longsizhuo/openInvest/commit/87a16f33996781b4db574b3aecdd983dd5a4bc4a))
* **committee:** core/committee.py 拆成 core/committee/ 包 + 薄壳 façade ([#59](https://github.com/longsizhuo/openInvest/issues/59)) ([90c323b](https://github.com/longsizhuo/openInvest/commit/90c323b5cc3f4db9a6e905d3da928ad48aa6c122))
* **commsec:** cron 改手动导入模式 ([2a2adaa](https://github.com/longsizhuo/openInvest/commit/2a2adaa437dfdaa1cb6ad39ffa9c37aa3a01f751))
* **config:** 情绪/估值 magic number 迁入 tunable config 统一维护 ([adbea49](https://github.com/longsizhuo/openInvest/commit/adbea4948786fc807c211bbec15079454575f5a5))
* **core:** 提取 skill 视图与委员会 prepare/save 到 service 层 ([08b90c6](https://github.com/longsizhuo/openInvest/commit/08b90c615ba5130d33fbedbb3ae12871514e123b))
* **cron:** daily_report.run 改用 run_committee_session + 删旧测试 + 收紧 lint ([7041241](https://github.com/longsizhuo/openInvest/commit/70412416b1c0cecbc6cf84c7984522d446a5e04e))
* **prompts+wealth:** SKILL.md 模式 + WealthContextOfficer 新角色 + GET/PUT /api/user ([d5b1e9f](https://github.com/longsizhuo/openInvest/commit/d5b1e9fff9293b4eb2bd6af701c66718276dc701))
* **rl:** 训练参数集中到 experiments/train_config.py 单一可信源 ([95f4cd7](https://github.com/longsizhuo/openInvest/commit/95f4cd777a27ed3ae155559193662a4f4c373543))
* **scripts:** 把 skill.py 拆成 skill_cmds 包 + 薄壳 façade ([#61](https://github.com/longsizhuo/openInvest/issues/61)) ([984da2b](https://github.com/longsizhuo/openInvest/commit/984da2b86e3fd5a94930e9cf33f25beb1bfeae0d))
* **skill:** cmd_run_committee 改用 run_committee_session ([73bc175](https://github.com/longsizhuo/openInvest/commit/73bc17541c4f31057996e649f446f5386799be23))
* **skill:** single entry that REUSES native agents/core, swaps LLM to Claude ([967c9ae](https://github.com/longsizhuo/openInvest/commit/967c9aee64e0236c1b3831e7864ab4194a1ddbfc))
* **skills:** 重组到 skills/ 父目录 + 完全重写 invest README ([1a89ad9](https://github.com/longsizhuo/openInvest/commit/1a89ad9c66763bb31a5b41c8972ffdc178600341))
* **skill:** v0.5 → v0.6 — 中文化 + progressive disclosure 重构 ([12464b5](https://github.com/longsizhuo/openInvest/commit/12464b58ac7098c8d5599982b3c25daa8f173e84))
* **sprint2-backend:** v1 fallback 退场 + dreaming SQLite + daily_report 拆分 + 冒烟脚本 ([6885265](https://github.com/longsizhuo/openInvest/commit/688526532f407bca907016586fb8ec46ee881d43))
* **web-api:** _run_committee_task 改用 run_committee_session ([d38230e](https://github.com/longsizhuo/openInvest/commit/d38230eb637e222470d728aa79f2e14977ac8824))
* **web-api:** system.py 按域拆成 6 个 router 子模块 ([#60](https://github.com/longsizhuo/openInvest/issues/60)) ([02b1d5e](https://github.com/longsizhuo/openInvest/commit/02b1d5e1a6cae318dd975335fe68f489f7936609))
* **web-api:** web_api.py 拆成 router 包 + Depends(get_pm) ([#55](https://github.com/longsizhuo/openInvest/issues/55)) ([333b345](https://github.com/longsizhuo/openInvest/commit/333b34599841db24375b0c78207e6e014b7d5ed2))


### Docs

* 30 分钟 fork 上手指南 ([5c264bd](https://github.com/longsizhuo/openInvest/commit/5c264bd10465f9770eedb312c228a816424054da))
* **adr:** ADR-011 HOLD Oracle 语义——hold_wrong 只判下跌方向 ([4201273](https://github.com/longsizhuo/openInvest/commit/4201273deb7ad9972a98e227e49a573a57a545cb))
* **adr:** record ledger-mutation idempotency invariant and audit ([d1996a3](https://github.com/longsizhuo/openInvest/commit/d1996a3537f7a247f1b6307881f64de3ef5a8dbb))
* **adr:** 新增 ADR 009 用户纪律承诺模板（理由段待本人填） ([e505c7c](https://github.com/longsizhuo/openInvest/commit/e505c7c1e21f81b330aa148d72f2615b084e85c2))
* **deploy:** document container self-host + compose pulls GHCR image ([#69](https://github.com/longsizhuo/openInvest/issues/69)) ([773f3ca](https://github.com/longsizhuo/openInvest/commit/773f3ca2e1f50c1bf79346fde6c925d8fe8daff1))
* **dspy:** 正式 DSPy run 完成，baseline 0.725 → optimized 0.825 (+10pp) ([3915d82](https://github.com/longsizhuo/openInvest/commit/3915d82cb6cdb032efa69771e199440423451e30))
* **event-layer:** ADR-006 + README + CI smoke import ([f41b95e](https://github.com/longsizhuo/openInvest/commit/f41b95ec01db5b70d0805460839ab88d658dccc6))
* fork user 提示（GUI beta / git pull / 多 LLM provider 配置 / 常见问题） ([8ac4159](https://github.com/longsizhuo/openInvest/commit/8ac41591349b2d4623493a5fbf3a007517db1900))
* **governance:** 治理章程（三原则+口径单源+否决权）——独立于代码，待用户签字 ([#43](https://github.com/longsizhuo/openInvest/issues/43)) ([929c64a](https://github.com/longsizhuo/openInvest/commit/929c64aade05107c05277aaff15bb7e79379bd5d))
* **napcat:** docstring 同步 WHITELIST_QQ 默认 0 (终审 CR M2) ([c3b494a](https://github.com/longsizhuo/openInvest/commit/c3b494a4c8710cdcc12763c066c214a8d8cdc5c1))
* README + memory_layout 同步到 v2/v3 + 修 CI smoke import ([201581a](https://github.com/longsizhuo/openInvest/commit/201581ae034f411f8a9d2d2b5dbf6b20c3f6fb76))
* README 大改 — hype 风营销文案 + Hero 区 + 卖点 grid ([6b81ecc](https://github.com/longsizhuo/openInvest/commit/6b81eccecbc3617e2195a87640faa80ec6d61d79))
* **readme:** 致谢 MiMo 赠予 token Plan(支撑 1966–2026 回测) ([fa804f5](https://github.com/longsizhuo/openInvest/commit/fa804f5fdd367b72eb2df7a12172f9331992d3cd))
* **rl:** 完整训练报告 + Optuna 30-trial + hold-out 验证数据 archive ([42437bc](https://github.com/longsizhuo/openInvest/commit/42437bca15f6f214d1808db11f9a5c9ccfa56a8f))
* **roadmap:** 加 PnL vs 基准 对比 TODO ([3ed3f3c](https://github.com/longsizhuo/openInvest/commit/3ed3f3c1d80352919afaa58adcd4f609e7c0b8ce))
* **services:** 修正 news.py 过时孤儿注释——ddgs 已经事件层接入 production ([81b8853](https://github.com/longsizhuo/openInvest/commit/81b8853eaaf79bac4f3626364e5aac3970c9051a))
* **setup-skill:** 新增'连接已有 hub'onboarding 路径 ([e8c76ae](https://github.com/longsizhuo/openInvest/commit/e8c76aef5cbe89df95b05f62086cb59df5e8140e))
* **skill:** coordinator 指引对齐 v0.6——确定性事实块粘贴义务 ([dbf8878](https://github.com/longsizhuo/openInvest/commit/dbf8878d6cc6a71e399c546abf3a3ec44df6e9a2))
* **skill:** 加防 hallucination 提示 — agent 不要脑补不存在的命令名 ([3169bf3](https://github.com/longsizhuo/openInvest/commit/3169bf371cb9a84b1afd2be6e4afa4844696adc4))
* **skill:** 远端模式（hub-and-spoke）使用说明 ([24cfb45](https://github.com/longsizhuo/openInvest/commit/24cfb45f182a43db4bec1af57a16bdd653fef7fc))
* **wiki:** combined 联合分析师补测——'直接加三个'两窗口均 FAIL 且劣于单独 ([#35](https://github.com/longsizhuo/openInvest/issues/35)) ([f248326](https://github.com/longsizhuo/openInvest/commit/f248326057121526413c5fb7bbc57b8760c63e00))
* **wiki:** hub-and-spoke 部署拓扑 + skill-parity/committee RPC 端点参考 ([1094fdb](https://github.com/longsizhuo/openInvest/commit/1094fdb9721b80522b8186fcab64f159ca8611de))
* **wiki:** Skill/Web 双路径改名 → Coordinator/Direct，对齐 skill 文案 ([52f17e6](https://github.com/longsizhuo/openInvest/commit/52f17e62578737ba345f80a6c5f00e9ff923b584))
* **wiki:** TA 实验复测矩阵——ADR-009 经 2 窗口×3 模型×ensemble 复测维持原判 ([#33](https://github.com/longsizhuo/openInvest/issues/33)) ([9af83bf](https://github.com/longsizhuo/openInvest/commit/9af83bfc1f2845cecc09b957d17f359f67f1c12a))
* **wiki:** 加 12-verification 科学证据章 + 11 末尾补 SKILL.md 模式对比 ([e6c0cd9](https://github.com/longsizhuo/openInvest/commit/e6c0cd9411d727196e15e459c172912fa301b6c2))
* **wiki:** 加章节 11 - RL 训练 / Backtest，澄清"不是 ML 训练" ([e7a64ac](https://github.com/longsizhuo/openInvest/commit/e7a64ac2c5b087ec247de105f7c14a3c0460406a))
* **wiki:** 拆方向锁后的文档对齐——硬约束→中性概率口径 ([88fc761](https://github.com/longsizhuo/openInvest/commit/88fc76186e06da539ddd4787d7538aa0b07fb600))
* 写清委员会双执行路径（Skill 真 Agent Teams vs Web 多线程） ([57a612e](https://github.com/longsizhuo/openInvest/commit/57a612e1946d74bbd5d5b1fcdf14e99449579c7d))
* 加 CONTRIBUTING.md — 完整贡献指南 ([5c9f8ee](https://github.com/longsizhuo/openInvest/commit/5c9f8ee6ab32b74bc8a56b1b802742902b0f5757))
* 加 docs/wiki/ 完整文档站 — 11 页 + 3 ADR ([a04937c](https://github.com/longsizhuo/openInvest/commit/a04937c6d07e6c3b2c20f282df6aea9dff54f362))
* 加 examples/sample_memo.md 修 README Hero 死链 (PM Critical 改动 [#2](https://github.com/longsizhuo/openInvest/issues/2)) ([dbb21ce](https://github.com/longsizhuo/openInvest/commit/dbb21cee63073940d2777aa5d65d529f186b4b6c))
* 澄清 Web vs Skill 路径的 LLM 调用数差异 ([7bc4883](https://github.com/longsizhuo/openInvest/commit/7bc4883b3e04e092de1054bc45e4a059728c7152))

## [0.13.0](https://github.com/longsizhuo/openInvest/compare/v0.12.1...v0.13.0) (2026-06-25)


### Features

* **committee:** path-profile 按持仓币种自适应 —— 汇率卷积 (ADR-021) ([#95](https://github.com/longsizhuo/openInvest/issues/95)) ([7d36e57](https://github.com/longsizhuo/openInvest/commit/7d36e57e07067e9dd7621eab73444101f6095787))
* **committee:** 通用历史回填 backfill_history + 黄金长历史(去偏 path-profile) ([#94](https://github.com/longsizhuo/openInvest/issues/94)) ([79cd0a2](https://github.com/longsizhuo/openInvest/commit/79cd0a21ccfa6ab4805ab6d8bd2ba0dd22ba12e1))
* **plugin:** add Codex plugin manifest (.codex-plugin) + Codex repo marketplace (.agents/plugins); README codex install ([c7c08c6](https://github.com/longsizhuo/openInvest/commit/c7c08c6dfde878b73526626b27b31444c32e2e39))


### Bug Fixes

* **backtest:** warmup 写全 OHLC（修被预热资产路径表样本不足） ([#86](https://github.com/longsizhuo/openInvest/issues/86)) ([29fec85](https://github.com/longsizhuo/openInvest/commit/29fec854583daf85b7f955036ed3efa78098f6d9))
* **committee:** 集中度 lens 默认 OFF —— concentration 改 opt-in (ADR-020) ([#93](https://github.com/longsizhuo/openInvest/issues/93)) ([54b1603](https://github.com/longsizhuo/openInvest/commit/54b16032c9770447bd49e9255043d8ab8cfd8e5e))
* **fx:** NaN 价不再污染总资产/集中度，单坏腿不静默关闭风控 ([#89](https://github.com/longsizhuo/openInvest/issues/89)) ([1877992](https://github.com/longsizhuo/openInvest/commit/1877992e0e8722923ef80a32b75fe1242f237716))
* **pnl:** 满宽负条 % 标签翻入条内,不再压住左侧基准名 (openInvest[#92](https://github.com/longsizhuo/openInvest/issues/92)) ([#96](https://github.com/longsizhuo/openInvest/issues/96)) ([95e543f](https://github.com/longsizhuo/openInvest/commit/95e543f4199e08c2f96958b7975cf33b76f28274))

## [0.12.1](https://github.com/longsizhuo/openInvest/compare/v0.12.0...v0.12.1) (2026-06-23)


### Bug Fixes

* **committee:** 移除 solvency 集中度自动兜底，集中度只由 lens 控制 ([#84](https://github.com/longsizhuo/openInvest/issues/84)) ([3f963c0](https://github.com/longsizhuo/openInvest/commit/3f963c0c38008f986b5fb3d82c48ad65815c1e49))

## [0.12.0](https://github.com/longsizhuo/openInvest/compare/v0.11.0...v0.12.0) (2026-06-22)


### Features

* open-pot 月度补充模型（wealth_context.monthly_contribution_cny） ([#81](https://github.com/longsizhuo/openInvest/issues/81)) ([a295f80](https://github.com/longsizhuo/openInvest/commit/a295f803c0e4519f706fb514c56ca0352ecff059))
* 自动定投 + 子弹池现金语义（DCA / dip-reserve）+ 修数据深度 bug ([#78](https://github.com/longsizhuo/openInvest/issues/78)) ([a94c912](https://github.com/longsizhuo/openInvest/commit/a94c912ae8d1326a8900ee2c290a2db4ad235e9f))

## [0.11.0](https://github.com/longsizhuo/openInvest/compare/v0.10.0...v0.11.0) (2026-06-20)


### Features

* **config:** 运行时 config-via-API + 集中度 lens 开关（ADR-017） ([#71](https://github.com/longsizhuo/openInvest/issues/71)) ([7f812b6](https://github.com/longsizhuo/openInvest/commit/7f812b62685a12fa7f918317d15830f506a8e4f0))
* **skill:** okf-frontmatter — OKF 文档维护 skill + frontmatter 迁移 ([#72](https://github.com/longsizhuo/openInvest/issues/72)) ([b4a4548](https://github.com/longsizhuo/openInvest/commit/b4a45485ee323e341704b799bec148151d2e209c))


### Bug Fixes

* **email:** 修复分析师原文以代码块泄露 + 重设计邮件版式 ([#75](https://github.com/longsizhuo/openInvest/issues/75)) ([406a805](https://github.com/longsizhuo/openInvest/commit/406a8055b3f6f4312a2537a96246e1a8e06653e0))
* **payday:** atomic month-claim to prevent concurrent double-credit ([ce1331c](https://github.com/longsizhuo/openInvest/commit/ce1331c46fd866d72466fd13986f7be631fab5ec))
* **portfolio:** make CommSec record_external_trade idempotent ([#62](https://github.com/longsizhuo/openInvest/issues/62)) ([8a00733](https://github.com/longsizhuo/openInvest/commit/8a00733f98a3356c1a046367c182ec41f0ba07a0))
* **self-host:** 默认值加固 — INVEST_HOME 统一 ~/openInvest + PnL 署名按 remote + 去硬编码路径 ([#74](https://github.com/longsizhuo/openInvest/issues/74)) ([930c0e4](https://github.com/longsizhuo/openInvest/commit/930c0e4ba1bb1b83c0c67915671e1c4170fa11cf))
* **web-api:** make patch_trade_status idempotent on repeated executed PATCH ([dbcee52](https://github.com/longsizhuo/openInvest/commit/dbcee523e0aee371bf953357efecd7ba462f0e34))
* **web-api:** serve GUI in container — correct _STATIC_DIR + compose web service ([#68](https://github.com/longsizhuo/openInvest/issues/68)) ([4c2ff71](https://github.com/longsizhuo/openInvest/commit/4c2ff71cf0337fdfbf91a5f3b692498fe6884441))


### Docs

* **adr:** record ledger-mutation idempotency invariant and audit ([3d7e7ca](https://github.com/longsizhuo/openInvest/commit/3d7e7caaab0ce341e8a7fbfda3b7b528e0afca08))
* **deploy:** document container self-host + compose pulls GHCR image ([#69](https://github.com/longsizhuo/openInvest/issues/69)) ([2ad9b88](https://github.com/longsizhuo/openInvest/commit/2ad9b8812c38d45112eb50c965d1987f5a314ab5))

## [0.10.0](https://github.com/longsizhuo/openInvest/compare/v0.9.1...v0.10.0) (2026-06-16)


### Features

* **backup:** hub 权威状态 snapshot/restore + 修复账本备份缺口 ([#51](https://github.com/longsizhuo/openInvest/issues/51)) ([1b01324](https://github.com/longsizhuo/openInvest/commit/1b0132434fca99fd0bc783ce6a9c144207ac6cbe))
* **scheduler:** 补 verdict_review.yml 让 Phase 3 自学习闭环可被发现（enabled=false） ([#58](https://github.com/longsizhuo/openInvest/issues/58)) ([c31078a](https://github.com/longsizhuo/openInvest/commit/c31078a18bb7328fa03fb06d6dfbece1ed37381e))


### Bug Fixes

* **pnl:** redact token in generic except branch + harden fx/export public-data guards ([#57](https://github.com/longsizhuo/openInvest/issues/57)) ([bf8b3e0](https://github.com/longsizhuo/openInvest/commit/bf8b3e08bdd9f9f83668d4f92a3fa9bbf1ded206))
* token-leak redaction, public n&lt;30 suppression, backtest FX lookahead ([#53](https://github.com/longsizhuo/openInvest/issues/53)) ([7ddab07](https://github.com/longsizhuo/openInvest/commit/7ddab073d729290fe53b082e00520a337308b788))


### Refactor

* **committee:** committee_runner.py 拆成 core/runner/ 包 + façade ([#56](https://github.com/longsizhuo/openInvest/issues/56)) ([b5d7083](https://github.com/longsizhuo/openInvest/commit/b5d7083758a16cb9ea5c35e4c35de6fabfc2967b))
* **committee:** core/committee.py 拆成 core/committee/ 包 + 薄壳 façade ([#59](https://github.com/longsizhuo/openInvest/issues/59)) ([124c67f](https://github.com/longsizhuo/openInvest/commit/124c67f3b06d333f98ef76dbc8e2cc131b8a21b9))
* **scripts:** 把 skill.py 拆成 skill_cmds 包 + 薄壳 façade ([#61](https://github.com/longsizhuo/openInvest/issues/61)) ([04eb155](https://github.com/longsizhuo/openInvest/commit/04eb155b133a54e609bed23411b27787e80934f2))
* **web-api:** system.py 按域拆成 6 个 router 子模块 ([#60](https://github.com/longsizhuo/openInvest/issues/60)) ([9fb31b6](https://github.com/longsizhuo/openInvest/commit/9fb31b6a48962aaae2bb6c0065f181707b975790))
* **web-api:** web_api.py 拆成 router 包 + Depends(get_pm) ([#55](https://github.com/longsizhuo/openInvest/issues/55)) ([65e9b6c](https://github.com/longsizhuo/openInvest/commit/65e9b6c953b56fcae85540a49bbb98a68c3ee054))

## [0.9.1](https://github.com/longsizhuo/openInvest/compare/v0.9.0...v0.9.1) (2026-06-14)


### Bug Fixes

* **committee:** 停止把 MiMo 调用误标成 deepseek（provider 标签从 LLM_PROVIDER 读） ([#48](https://github.com/longsizhuo/openInvest/issues/48)) ([0eb5783](https://github.com/longsizhuo/openInvest/commit/0eb5783830a9d555ad8805f4e6e2b3d991953b25))

## [0.9.0](https://github.com/longsizhuo/openInvest/compare/v0.8.0...v0.9.0) (2026-06-14)


### Features

* **committee:** 黄金高VIX/ATR防御 全拦→强制分批DCA（用户裁决 wiki18 §5） ([#46](https://github.com/longsizhuo/openInvest/issues/46)) ([6d007ff](https://github.com/longsizhuo/openInvest/commit/6d007ff96dafd3c88158cf451e61fcda61027d4e))
* experiment CLAUDE.md ([991fcce](https://github.com/longsizhuo/openInvest/commit/991fcce6fb00c8607fa68ea58a78552c761515bd))


### Bug Fixes

* **metrics:** 生产 VIX/price 分位口径 730→504，强制生产与回测同源 ([#45](https://github.com/longsizhuo/openInvest/issues/45)) ([12b574a](https://github.com/longsizhuo/openInvest/commit/12b574a6ed4615464086642b12c1f7df971bf201))
* **probability:** forward-return 单一可信源/日历天口径 + 干预 rule 并桶（漂移审计） ([#41](https://github.com/longsizhuo/openInvest/issues/41)) ([f19b415](https://github.com/longsizhuo/openInvest/commit/f19b415f3ec6bae9db8df6e8789bc99462d145fb))


### Docs

* **governance:** 治理章程（三原则+口径单源+否决权）——独立于代码，待用户签字 ([#43](https://github.com/longsizhuo/openInvest/issues/43)) ([4540538](https://github.com/longsizhuo/openInvest/commit/45405383264bf30fc98bc9309403cd64bc477666))

## [0.8.0](https://github.com/longsizhuo/openInvest/compare/v0.7.0...v0.8.0) (2026-06-13)


### Features

* **api:** committee prepare/save 端点 + run summary 附 cio_memo ([0a552a3](https://github.com/longsizhuo/openInvest/commit/0a552a3c60ba49a30cd5208665dd81ba92bf992a))
* **api:** skill-parity 端点（doctor/status/strategy/history/what_if/buy/sell） ([6d975fa](https://github.com/longsizhuo/openInvest/commit/6d975fa738324664c8ec278082f26462edb1f4a1))
* **api:** 可选 bearer token 鉴权（INVEST_API_TOKEN） ([6229bff](https://github.com/longsizhuo/openInvest/commit/6229bff1d2cd63ec3f4d4a0f3268cc63a5397906))
* **cli:** INVEST_API_BASE 远端模式（hub-and-spoke 客户端） ([2136260](https://github.com/longsizhuo/openInvest/commit/213626061e4ea98c3d54feedc016595793d08044))
* **committee:** 反事实记账——确定性拦截落 interventions.jsonl + 钱口径复盘 job ([#36](https://github.com/longsizhuo/openInvest/issues/36)) ([bff20d8](https://github.com/longsizhuo/openInvest/commit/bff20d81bb0104ccf631ffe403490c69aa1280f5))
* **committee:** 干预账本历史回填 + 未结算浮动预览 ([#37](https://github.com/longsizhuo/openInvest/issues/37)) ([d7d561a](https://github.com/longsizhuo/openInvest/commit/d7d561aadbc53f79f069fdb4dbb5cde7d65339f7))
* **events:** 指数→代理标的确定性映射层（closes [#26](https://github.com/longsizhuo/openInvest/issues/26)） ([830c25a](https://github.com/longsizhuo/openInvest/commit/830c25ad0ba24bcf8176adab3b3d42384162e33e))
* **probability:** 路径校准层 + walk-forward 闭环 + TA 实验结论（ADR-009） ([#31](https://github.com/longsizhuo/openInvest/issues/31)) ([e333076](https://github.com/longsizhuo/openInvest/commit/e333076cc2df03cfd1ba052aa8fdfa095a0b2791))
* **report:** 路径概率渲染进日报邮件——与 CIO 看到的同一份分布 ([#32](https://github.com/longsizhuo/openInvest/issues/32)) ([4f00f46](https://github.com/longsizhuo/openInvest/commit/4f00f46628400a9adb88b79f7edf79fa44901037))
* **skill:** run.sh 远端模式适配 ([c4e31eb](https://github.com/longsizhuo/openInvest/commit/c4e31eba1baa101c758d7a0b3c5761296c944b71))


### Bug Fixes

* **committee:** coordinator 路径补确定性事实块——防御链失效修复 ([1dc3e0b](https://github.com/longsizhuo/openInvest/commit/1dc3e0bc128c8ccdb534948ee1d43b023793d55f))


### Refactor

* **core:** 提取 skill 视图与委员会 prepare/save 到 service 层 ([8c104a7](https://github.com/longsizhuo/openInvest/commit/8c104a79118ce7622e27a427c884f1b69bb68392))


### Docs

* **setup-skill:** 新增'连接已有 hub'onboarding 路径 ([7ef9b8b](https://github.com/longsizhuo/openInvest/commit/7ef9b8b6bb8baf5222d320c508b35e458bfa1065))
* **skill:** coordinator 指引对齐 v0.6——确定性事实块粘贴义务 ([2a690d0](https://github.com/longsizhuo/openInvest/commit/2a690d088ff932887a291b1a4e1f771da36cc993))
* **skill:** 远端模式（hub-and-spoke）使用说明 ([bd92abc](https://github.com/longsizhuo/openInvest/commit/bd92abc91439497f6913133a181cd1fc59e92fc0))
* **wiki:** combined 联合分析师补测——'直接加三个'两窗口均 FAIL 且劣于单独 ([#35](https://github.com/longsizhuo/openInvest/issues/35)) ([57467a1](https://github.com/longsizhuo/openInvest/commit/57467a15a301b8b76f4fd1fc30ca49d93f995277))
* **wiki:** hub-and-spoke 部署拓扑 + skill-parity/committee RPC 端点参考 ([a4528c0](https://github.com/longsizhuo/openInvest/commit/a4528c04b979a8e1195c1e1ec44ead196218a053))
* **wiki:** TA 实验复测矩阵——ADR-009 经 2 窗口×3 模型×ensemble 复测维持原判 ([#33](https://github.com/longsizhuo/openInvest/issues/33)) ([76a4084](https://github.com/longsizhuo/openInvest/commit/76a4084290f17b8f93ac008c260c90586910abd8))
* **wiki:** 拆方向锁后的文档对齐——硬约束→中性概率口径 ([8d9fcd1](https://github.com/longsizhuo/openInvest/commit/8d9fcd1fa7fa4aa7028141a2dc981a5a90b0309b))

## [0.7.0](https://github.com/longsizhuo/openInvest/compare/v0.6.0...v0.7.0) (2026-06-10)


### Features

* **probability:** 路径形状三类→四类（加 max 轴）+ regime 持续中位标注 + 算法落 wiki ([641eb1e](https://github.com/longsizhuo/openInvest/commit/641eb1eccf26b36b3a3c43845d4e0deb87149cda))

## [0.6.0](https://github.com/longsizhuo/openInvest/compare/v0.5.0...v0.6.0) (2026-06-10)


### Features

* **committee:** uptrend 杠杆做成显式 risk_profile 风险档（默认 steady） ([a45e791](https://github.com/longsizhuo/openInvest/commit/a45e7910513eb4f097127847fa39527cdd0f4a66))
* **committee:** 独立快崩防御——VIX/ATR 任一触发，确定性降级买侧 verdict ([eb10a4e](https://github.com/longsizhuo/openInvest/commit/eb10a4e25d2deea8c4293a813f85e6d607548228))
* **committee:** 补基本面/情绪维度对齐 TradingAgents（确定性事实块） ([6c076a1](https://github.com/longsizhuo/openInvest/commit/6c076a1145280a01e21a811990a8eff73227f847))
* **committee:** 防御 ATR 腿改通用口径——波动突变比，删 per-asset 绝对线 ([3c53b54](https://github.com/longsizhuo/openInvest/commit/3c53b543f33b59237794d5b59a573ba3b5f1f87e))
* **events:** 黄金事件覆盖——entity→GC=F 确定性兜底 + 持金常驻 gold queries ([51686e0](https://github.com/longsizhuo/openInvest/commit/51686e064ee7ee17ae41ef7697168e483c31664c))
* **probability:** 概率表路径化——30/60/90 多窗分布 + 路径形状 ([824c4cd](https://github.com/longsizhuo/openInvest/commit/824c4cd1d7f03742d394e370f63a2885e2b385f4))
* **regime:** 拆 regime 方向锁层，STRATEGY_HINT 改中性 OHLC 概率口径 ([90e0b41](https://github.com/longsizhuo/openInvest/commit/90e0b41ba9cc1719669c5c358b9c9e148ae838e7))
* **regime:** 防御 ATR 线与 crash 分类解耦——新增 defense_atr_pct_min ([7c95950](https://github.com/longsizhuo/openInvest/commit/7c9595078e4cca5f1cf7db90daa45b2d350912df))
* **regime:** 防御 ATR 线按确定性 sweep 调优 NDQ/GC → 2.0 ([5180928](https://github.com/longsizhuo/openInvest/commit/5180928e663ba1c08d46ff7f482a4fee8013ba3a))
* **sentiment:** EVENT_STANCE 机制升级——per-asset 行 + 加权公式（默认禁用） ([7683c07](https://github.com/longsizhuo/openInvest/commit/7683c079eace5c4524377530ab9a4bea74e2adb7))


### Refactor

* **config:** 情绪/估值 magic number 迁入 tunable config 统一维护 ([7acf9e1](https://github.com/longsizhuo/openInvest/commit/7acf9e125968a299c503d4eacba3e4baf5f5d8e5))


### Docs

* **services:** 修正 news.py 过时孤儿注释——ddgs 已经事件层接入 production ([a6311a7](https://github.com/longsizhuo/openInvest/commit/a6311a73196f45fc494cb7af30e93b36a6819fef))

## [0.5.0](https://github.com/longsizhuo/openInvest/compare/v0.4.0...v0.5.0) (2026-05-30)


### Features

* **logging:** ADR-014 生产代码 print→log 迁移 + RotatingFileHandler ([#21](https://github.com/longsizhuo/openInvest/issues/21)) ([b93a42c](https://github.com/longsizhuo/openInvest/commit/b93a42cd5eab758af80cb0f24efab056fc0d15cc))
* **regime:** 概率表/买回点数据源换成几十年 OHLC 直算（替代 verdict_review 276 条） ([d187faf](https://github.com/longsizhuo/openInvest/commit/d187fafe5dc233cb66e20f96572f71e6b2792884))


### Bug Fixes

* **committee:** backup_cny 读对 key + 抽 load_backup_cny 单一可信源 + force-HOLD 归零 alloc ([1e96d3e](https://github.com/longsizhuo/openInvest/commit/1e96d3ea103d59d69250f284cc44be49507954ac))
* **committee:** review fixes — store 未定义、solvency 拼写、Sanity4 confidence/alloc ([2888c44](https://github.com/longsizhuo/openInvest/commit/2888c440afa911c42712e6bb157f31f567a9edca))
* **regime:** 重叠窗口用 effective_n 判 low_confidence + forward-return correctness 测试 ([94c32d3](https://github.com/longsizhuo/openInvest/commit/94c32d361388bfd0c5ccf4e34c30d3ea079f4ec0))
* **sweep:** regime 阈值验证读全量历史，去掉 get_history_data 730 天 cap ([9fbf9b7](https://github.com/longsizhuo/openInvest/commit/9fbf9b7e8fe0cfcc9c961f8ff7d1f2bcdeab5665))

## [0.4.0](https://github.com/longsizhuo/openInvest/compare/v0.3.0...v0.4.0) (2026-05-28)


### Features

* **committee:** SOLVENCY=strong 时集中度不触发 TRIM（确定性后处理） ([82a2ec1](https://github.com/longsizhuo/openInvest/commit/82a2ec153d9888251e742699f325fec2754ee8f9))
* **committee:** TRIM 路径化 — 卖出后路径 + 买回点，给不出更低买回点则降级 HOLD ([dcbaa74](https://github.com/longsizhuo/openInvest/commit/dcbaa7419d96df49f9200d3c1db44ab7c8b3cfa8))
* **probability:** regime 概率表 — 按 (asset, regime) 给历史 forward return 分布 ([5f209de](https://github.com/longsizhuo/openInvest/commit/5f209de2c7f122db3dab51361df4d7ef1cbcc7ef))


### Bug Fixes

* **cio:** TRIM 约束字段名对齐 + 明确覆盖通用 TRIM 规则 ([305b162](https://github.com/longsizhuo/openInvest/commit/305b162e46548a85da902fc0ee420c7f8968e5b8))
* **cio:** TRIM 阈值改走 config 注入，消除魔法数字 ([a8578c3](https://github.com/longsizhuo/openInvest/commit/a8578c31e5fc23f9597e297ffe3bd7b386797835))
* **cio:** 零花钱账户小幅浮亏禁止 TRIM ([560fb6a](https://github.com/longsizhuo/openInvest/commit/560fb6a680df593221e601a16ba70175b892f74b))
* **config:** env override 多词 section 解析 + per-asset 支持 + CR 修复 ([52392de](https://github.com/longsizhuo/openInvest/commit/52392de1196b04ce4dbd7c55d3500dc2b401e813))
* **dreaming:** LLM REJECT 从 candidates.json 移除 + prompt 加 uptrend 怀疑清单 ([958430d](https://github.com/longsizhuo/openInvest/commit/958430d4a95fae3959bc904f5be175e8c7f6a06e))


### Refactor

* **cio:** TRIM 约束阈值默认 0（禁用），等 sweep OOS 验证后再启用 ([f7313e1](https://github.com/longsizhuo/openInvest/commit/f7313e128e00f580518e7832e13860c493124c83))


### Docs

* **adr:** ADR-011 HOLD Oracle 语义——hold_wrong 只判下跌方向 ([4201273](https://github.com/longsizhuo/openInvest/commit/4201273deb7ad9972a98e227e49a573a57a545cb))

## [0.3.0](https://github.com/longsizhuo/openInvest/compare/v0.2.0...v0.3.0) (2026-05-27)


### Features

* **config:** 50+ 参数 config 化，sweep runner + ADR-010 ([6a65680](https://github.com/longsizhuo/openInvest/commit/6a6568044788d1582b63d0a491bfef75b8404a46))


### Bug Fixes

* **web-api:** 修复 3 个生产风险：非原子交易、DB crash-loop、取款竞态 ([596590e](https://github.com/longsizhuo/openInvest/commit/596590ed3b8fb01d796ce79acc019d50f8171c0d))


### Docs

* **adr:** 新增 ADR 009 用户纪律承诺模板（理由段待本人填） ([e505c7c](https://github.com/longsizhuo/openInvest/commit/e505c7c1e21f81b330aa148d72f2615b084e85c2))

## [0.2.0](https://github.com/longsizhuo/openInvest/compare/v0.1.0...v0.2.0) (2026-05-27)


### Features

* **committee:** 指标修正 + regime 双触发器/recovery + dreaming lift-based caution + backtest 防穿越修复 ([88700fa](https://github.com/longsizhuo/openInvest/commit/88700fadf92e6fc641ea1179cfc93a04c509b861))


### Bug Fixes

* **dreaming:** LLM 验伪构造 payload 用 c["action"] 崩溃 ([ad9d964](https://github.com/longsizhuo/openInvest/commit/ad9d964ac8daccbcecd4f76bc8124c6f75c8f23c))
* **event-watch:** _run_committee_task 跑完补发 verdict 邮件 ([02362c1](https://github.com/longsizhuo/openInvest/commit/02362c1acdc618ceb7400a58378357595a5d86e1))
